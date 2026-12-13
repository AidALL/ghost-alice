#!/usr/bin/env python3
"""Read-only installer status and doctor diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import codex_config_toml as tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

import addon_registry
import hash_utils
from project_runtime import project_runtime
import runtime_config
from encoding_guard import validate_repo
from global_rule_blocks import codex_requires_governance_companion
from hook_definitions import SUPPORTED_PLATFORMS
from install_transaction import (
    EXCLUDED_COPY_DIR_NAMES, EXCLUDED_COPY_FILE_NAMES, EXCLUDED_COPY_FILE_SUFFIXES,
)
from installer_assets import (
    OWNERSHIP_ABSENT,
    OWNERSHIP_GHOST_ALICE_MANAGED,
    OWNERSHIP_CONFLICT,
    OWNERSHIP_LEGACY_NO_BASELINE,
    OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED,
    OWNERSHIP_UNCLAIMED,
    AssetClassification,
    classify_global_rule_file,
    classify_skill_root,
)

import install_destination
import ledger_access
import state_retention
from text_lines import committed_byte_lines, committed_lines


STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_ERROR = "error"
STATUS_RANK = {
    STATUS_OK: 0,
    STATUS_WARNING: 1,
    STATUS_ERROR: 2,
}
CODE_OWNER_ROOT = Path(__file__).resolve().parents[1]
NODE_JS_DOWNLOAD_URL = "https://nodejs.org/en/download"
RUNTIME_SHARED_FILES = (
    "hook_profile_gate.py",
    "fresh_agent_session.py",
    "project_runtime.py",
    "agent_visibility_policy.py",
    "runtime_config.py",
    "work_impact_projection.py",
    "strict_session_log.py",
    "claude_stop_verification_hook.py",
    "completion_check_validator.py",
    "io_trace_hook.py",
    "pending_merge_precheck_hook.py",
    "merge_companion_messages.py",
    "session_intent_analyzer_hook.py",
    "text_lines.py",
    "hook_definitions.py",
)


def _max_status(statuses: Sequence[str]) -> str:
    if not statuses:
        return STATUS_OK
    return max(statuses, key=lambda status: STATUS_RANK[status])


def _addon_registry_audit(ghost_alice_root: Path, platform: str) -> tuple[str, list[dict[str, str]]]:
    """Verify each addon sidecar's recorded content_hash against the live target.

    Read-only integrity check for addon registry entries. A target whose live hash
    differs from the recorded hash is a content_hash mismatch (tamper /
    bit-rot, ERROR); an absent target is a WARNING; an unreadable sidecar (corrupt
    / future major) is an ERROR so a dropped record is never mistaken for absence.
    The platform-scoped addons dir keeps each platform's registry independent.
    """
    addons_dir = ghost_alice_root / "addons" / platform
    records, skipped = addon_registry.scan_records(addons_dir=addons_dir)
    findings: list[dict[str, str]] = []
    for name, reason in skipped:
        findings.append({"status": STATUS_ERROR, "addon_id": name, "name": name,
                         "kind": "sidecar", "reason": f"unreadable-sidecar:{reason}"})
    for record in records:
        addon_id = str(record.get("addon_id"))
        for entry in record.get("provided", []):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name"))
            kind = str(entry.get("kind") or "skill")
            target = entry.get("target")
            mode = entry.get("install_mode") or "missing"
            recorded = entry.get("content_hash")
            base = {"addon_id": addon_id, "name": name, "kind": kind}
            if not isinstance(target, str) or mode == "missing" or not os.path.lexists(target):
                findings.append({**base, "status": STATUS_WARNING, "reason": "target-absent"})
                continue
            if not recorded:
                findings.append({**base, "status": STATUS_WARNING, "reason": "no-recorded-content_hash"})
                continue
            try:
                live = hash_utils.hash_target(target, mode, recorded_hash=recorded)
            except Exception as exc:  # never let a hashing error crash the read-only doctor
                findings.append({**base, "status": STATUS_ERROR, "reason": f"hash-error:{exc.__class__.__name__}"})
                continue
            if live == recorded:
                findings.append({**base, "status": STATUS_OK, "reason": "content_hash-match"})
            else:
                findings.append({**base, "status": STATUS_ERROR, "reason": "content_hash-mismatch"})
    return _max_status([f["status"] for f in findings]), findings


def _live_dir_ownership(skills_root: Path, core_names: set[str], addons_dir: Path) -> list[dict[str, str]]:
    """Classify each live skills-dir entry as core / addon / domain / unclaimed.

    Read-only management view. ``core`` = a core skill name; ``addon`` = a dest
    recorded in an addon sidecar; ``domain`` = an unmanaged skill placed directly in the dir (has SKILL.md; the doctor does not check its writer); ``unclaimed`` = any other entry. The ``_shared``
    support dir and dotfiles are excluded. This management view never mutates.
    """
    skills_root = Path(skills_root)
    if not skills_root.is_dir():
        return []

    def _norm(path_value: str | Path) -> str:
        candidate = Path(path_value)
        try:
            return str(candidate.parent.resolve() / candidate.name)
        except OSError:
            return str(candidate)

    addon_targets: set[str] = set()
    for record in addon_registry.read_all(addons_dir=addons_dir):
        for entry in record.get("provided", []):
            if isinstance(entry, dict) and isinstance(entry.get("target"), str):
                addon_targets.add(_norm(entry["target"]))

    findings: list[dict[str, str]] = []
    for child in sorted(skills_root.iterdir(), key=lambda p: p.name):
        name = child.name
        if name == "_shared" or name.startswith("."):
            continue
        if name in core_names:
            owner = "core"
        elif _norm(child) in addon_targets:
            owner = "addon"
        elif (child / "SKILL.md").exists():
            owner = "domain"
        else:
            owner = "unclaimed"
        findings.append({"name": name, "owner": owner})
    return findings


def _ownership_status(item: AssetClassification) -> str:
    if item.ownership == OWNERSHIP_GHOST_ALICE_MANAGED:
        return STATUS_OK
    if item.ownership in {
        OWNERSHIP_LEGACY_NO_BASELINE,
        OWNERSHIP_EXTERNALLY_MODIFIED_MANAGED,
        OWNERSHIP_UNCLAIMED,
    }:
        return STATUS_WARNING
    if item.ownership in {OWNERSHIP_ABSENT, OWNERSHIP_CONFLICT}:
        return STATUS_ERROR
    return STATUS_WARNING


def _pending_manifest_status(manifest: Path) -> tuple[str, str, int]:
    if not manifest.exists():
        return STATUS_OK, "clean", 0
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return STATUS_ERROR, f"invalid-manifest ({exc.__class__.__name__})", 0

    if not isinstance(data, dict):
        return STATUS_ERROR, "invalid-manifest (not-object)", 0
    entries = data.get("entries", [])
    if not isinstance(entries, list):
        return STATUS_ERROR, "invalid-manifest (entries-not-list)", 0
    undecided = [entry for entry in entries if isinstance(entry, dict) and not entry.get("decided", False)]
    if undecided:
        return STATUS_WARNING, f"pending ({len(undecided)} undecided)", len(undecided)
    return STATUS_OK, "clean", 0


def _retention_failure_line(record: Path) -> str:
    """The retention failure record `state_retention` writes, as one informational doctor line: ok without a
    failure, else the count and the last failure's time, entry and error type. A retention failure is Ghost-ALICE's
    own and stops no work, so the line never changes doctor's overall status."""
    try:
        lines = committed_lines(record.read_bytes().decode("utf-8", errors="replace"))
    except FileNotFoundError:
        return "ok"
    except OSError:
        return "record unreadable"
    rows = []
    for line in lines.values():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass  # a row a full disk cut; the rows around it stay readable
    if not rows:
        return "record unreadable" if lines else "ok"
    last = rows[-1] if isinstance(rows[-1], dict) else {}
    return f"{len(rows)} failures; last {last.get('ts')} {last.get('policy')} {last.get('error_type')}"


# Candidate marks only; the decoded fields below determine what the runner actually recorded.
HOOK_DIAGNOSTIC_MARKS = (b'"value_key": "hook-command-rejection"', b'"native_intake_failure"',
                         b'"launch_failure"', b'"stop_notice_failure"', b'file_error')
HOOK_DIAGNOSTIC_DAYS = state_retention.POLICIES["session-logs"].limit
HOOK_DIAGNOSTIC_SESSIONS_SHOWN = 5


def _recent_session_logs(session_logs: Path, cutoff: datetime) -> list[tuple[str, Path]]:
    """The strict logs of every host folder whose last change is within the window, as (host/session, log). A log
    whose time cannot be read stays in the list so the read reports it."""
    found: list[tuple[str, Path]] = []
    if session_logs.is_symlink() or not session_logs.is_dir():
        return found
    for host in sorted(session_logs.iterdir()):
        if host.is_symlink() or not host.is_dir():
            continue
        for folder in sorted(host.iterdir()):
            log = folder / "strict-hook-output.jsonl"
            if folder.is_symlink() or not folder.is_dir() or log.is_symlink():
                continue
            try:
                if log.stat().st_mtime < cutoff.timestamp():
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            found.append((f"{host.name}/{folder.name}", log))
    return found


def _hook_diagnostic_rows(log: Path) -> list[dict]:
    """Read committed diagnostic candidates in one pass, without parsing every ordinary hook output."""
    rows: list[dict] = []

    with log.open("rb") as handle:
        rest = b""
        while chunk := handle.read(1 << 20):
            content = rest + chunk
            end = 0
            for _start, end, line in committed_byte_lines(content):
                if not any(mark in line for mark in HOOK_DIAGNOSTIC_MARKS):
                    continue
                row = json.loads(line.decode("utf-8", errors="replace"))
                item = row.get("surface_item") if isinstance(row, dict) else None
                if isinstance(item, dict):
                    rows.append(row)
            rest = content[end:]
    return rows


def _rejection_reason(row: dict) -> str:
    """The first sentence of the runner's refusal, without its prefix; the whole message stays in the log."""
    text = " ".join(str(row.get("stderr") or "").split())
    prefix = "hook command rejected: "
    if text.startswith(prefix):
        text = text[len(prefix):]
    return (text.split(". ")[0] or "unknown")[:100]


def _hook_failure_reason(row: dict) -> str:
    """Decode explicit own-failure fields; neither child exit codes nor Stop's work judgments are failures here."""
    item = row["surface_item"]
    reasons = []
    intake = item.get("native_intake_failure")
    if isinstance(intake, dict) and intake.get("recorded") == "hook-log":
        reasons.append(f"intake fallback: {intake.get('error')}: {intake.get('detail')}")
    launch = item.get("launch_failure")
    if isinstance(launch, dict):
        reasons.append(f"launch: {launch.get('error')}: {launch.get('detail')}")
    notice_failure = item.get("stop_notice_failure")
    if isinstance(notice_failure, str) and notice_failure.strip():
        reasons.append(f"hook runner Stop notice: {notice_failure}")
    if row.get("event") == "Stop" and isinstance(row.get("stdout"), str):
        try:
            output = json.loads(row["stdout"])
        except ValueError:
            output = None
        notice = output.get("stop_notice") if isinstance(output, dict) else None
        if isinstance(notice, dict) and notice.get("schema_version") == "stop-notice.v1":
            error = notice.get("file_error")
            if isinstance(error, str) and error.strip():
                reasons.append(f"Stop notice file: {error}")
    return "; ".join(" ".join(reason.split())[:200] for reason in reasons)


def _hook_diagnostic_lines(session_logs: Path, *, now: datetime | None = None) -> list[str]:
    """Status-neutral strict-log counts and latest details, separately for rejections and own failures.

    A row with multiple failure fields counts once. All host folders are read because the runner can record
    platform `unknown`; each section shows the newest five sessions within the existing retention window.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=HOOK_DIAGNOSTIC_DAYS)
    sessions: dict[str, list[tuple[datetime, str, int, dict, str]]] = {
        "hook-rejections": [], "hook-failures": []}
    try:
        logs = _recent_session_logs(session_logs, cutoff)
    except OSError as error:
        return [f"{label}: unavailable ({type(error).__name__})" for label in sessions]
    unreadable: list[str] = []
    for name, log in logs:
        try:
            rows = _hook_diagnostic_rows(log)
        except (OSError, ValueError) as error:
            unreadable.append(f"{type(error).__name__} {name}")
            continue
        recent: dict[str, list[tuple[datetime, dict, str]]] = {label: [] for label in sessions}
        for row in rows:
            stamp = _parse_timestamp(row.get("ts"))
            if stamp is not None and stamp >= cutoff:
                if row["surface_item"].get("value_key") == "hook-command-rejection":
                    recent["hook-rejections"].append((stamp, row, _rejection_reason(row)))
                reason = _hook_failure_reason(row)
                if reason:
                    recent["hook-failures"].append((stamp, row, reason))
        for label, entries in recent.items():
            if entries:
                last_stamp, last_row, reason = max(entries, key=lambda entry: entry[0])
                sessions[label].append((last_stamp, name, len(entries), last_row, reason))
    if unreadable and len(unreadable) == len(logs):
        return [f"{label}: unavailable ({unreadable[0]})" for label in sessions]
    lines = []
    for label, entries in sessions.items():
        notes = []
        if entries:
            shown = f", newest {HOOK_DIAGNOSTIC_SESSIONS_SHOWN} shown" if len(entries) > HOOK_DIAGNOSTIC_SESSIONS_SHOWN else ""
            notes.append(f"{len(entries)} sessions{shown}")
        if unreadable:
            notes.append(f"{len(unreadable)} logs unreadable: {unreadable[0]}")
        header = f"{label}: {sum(count for _, _, count, _, _ in entries)} in {HOOK_DIAGNOSTIC_DAYS} days"
        if notes:
            header += f" ({'; '.join(notes)})"
        entries.sort(key=lambda entry: (-entry[0].timestamp(), entry[1]))
        lines.extend([header, *(
            f"  {name}: {count}, last {stamp.strftime('%Y-%m-%dT%H:%M:%SZ')} {row.get('hook_id') or 'unknown'}: "
            f"{reason}" for stamp, name, count, row, reason in entries[:HOOK_DIAGNOSTIC_SESSIONS_SHOWN])])
    return lines


def _pending_merge_status(ghost_alice_root: Path, platform: str) -> tuple[str, str]:
    manifest = ghost_alice_root / "pending-merges" / platform / "manifest.json"
    status, detail, _undecided_count = _pending_manifest_status(manifest)
    return status, detail


def _cross_platform_pending_merge_advisories(
    ghost_alice_root: Path,
    *,
    current_platform: str,
    current_detail: str,
) -> list[str]:
    advisories: list[str] = []
    pending_root = ghost_alice_root / "pending-merges"
    for platform in SUPPORTED_PLATFORMS:
        if platform == current_platform:
            continue
        manifest = pending_root / platform / "manifest.json"
        _status, _detail, undecided_count = _pending_manifest_status(manifest)
        if undecided_count <= 0:
            continue
        entry_word = "entry" if undecided_count == 1 else "entries"
        advisories.append(
            "merge-companion cross-platform advisory: "
            f"{platform} has {undecided_count} undecided {entry_word}; "
            f"current platform {current_platform} is {current_detail}."
        )
    return advisories


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _latest_install_marker_time(
    items: Sequence[AssetClassification],
    *,
    platform: str | None = None,
) -> datetime | None:
    times = [
        parsed
        for item in items
        if isinstance(item.marker, dict)
        if platform is None or item.marker.get("platform") in (None, platform)
        for parsed in [_parse_timestamp(item.marker.get("installed_at"))]
        if parsed is not None
    ]
    return max(times) if times else None


def _snapshot_status(
    ghost_alice_root: Path,
    platform: str,
    *,
    latest_install_at: datetime | None = None,
) -> tuple[str, str]:
    snapshot = ghost_alice_root / "pending-merges" / platform / "snapshot.json"
    if not snapshot.exists():
        return STATUS_WARNING, "missing"

    try:
        data = json.loads(snapshot.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return STATUS_ERROR, f"invalid ({exc.__class__.__name__})"
    if not isinstance(data, dict):
        return STATUS_ERROR, "invalid (not-object)"
    if latest_install_at is None:
        return STATUS_OK, "present"

    captured_at = _parse_timestamp(data.get("captured_at"))
    if captured_at is None:
        return STATUS_WARNING, "stale (captured-at-missing)"
    if captured_at < latest_install_at:
        return STATUS_WARNING, "stale (captured-before-latest-install)"
    return STATUS_OK, "present"


def _encoding_roots(raw_roots: Sequence[Path] | None, repo_root: Path) -> list[Path]:
    roots = list(raw_roots) if raw_roots else [repo_root]
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        resolved = Path(root).resolve()
        key = resolved.as_posix()
        if key in seen:
            continue
        seen.add(key)
        unique.append(resolved)
    return unique


def _install_state_target_names(manifest_path: Path | None) -> tuple[str | None, str | None, set[str] | None]:
    if manifest_path is None:
        return None, None, None

    manifest = manifest_path.expanduser()
    if not manifest.exists():
        return STATUS_WARNING, "missing (legacy target fallback)", None

    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return STATUS_ERROR, f"invalid ({exc.__class__.__name__})", None
    if not isinstance(data, dict):
        return STATUS_ERROR, "invalid (not-object)", None

    targets = data.get("targets")
    if not isinstance(targets, list):
        return STATUS_ERROR, "invalid (targets-not-list)", None

    names: set[str] = set()
    for entry in targets:
        if not isinstance(entry, dict):
            return STATUS_ERROR, "invalid (target-not-object)", None
        target_name = entry.get("target_name")
        if not isinstance(target_name, str) or not target_name.strip():
            return STATUS_ERROR, "invalid (target-name-missing)", None
        names.add(target_name.strip())

    return STATUS_OK, f"present ({len(names)} targets)", names


def _repo_direct_skill_names(repo_root: Path) -> set[str]:
    names: set[str] = set()
    try:
        entries = list(repo_root.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        if (entry / "SKILL.md").is_file():
            names.add(entry.name)
    return names


def _skill_layout_audit(skills_root: Path, repo_root: Path) -> list[dict[str, str]]:
    root = skills_root.expanduser()
    if not root.exists():
        return []
    repo_skill_names = _repo_direct_skill_names(repo_root)
    findings: list[dict[str, str]] = []
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        return [
            {
                "status": STATUS_ERROR,
                "skill": "<skills-root>",
                "layout": "unreadable",
                "path": str(root),
                "reason": exc.__class__.__name__,
            }
        ]
    for entry in entries:
        skill_md = entry / "SKILL.md"
        if not skill_md.exists():
            continue
        if entry.is_symlink():
            findings.append(
                {
                    "status": STATUS_OK,
                    "skill": entry.name,
                    "layout": "symlink",
                    "path": str(entry),
                    "reason": "repo-managed symlink style",
                }
            )
            continue
        reason = "repo skill installed as direct directory" if entry.name in repo_skill_names else "unmanaged direct directory"
        findings.append(
            {
                "status": STATUS_WARNING,
                "skill": entry.name,
                "layout": "direct-directory",
                "path": str(entry),
                "reason": reason,
            }
        )
    return findings


def _normalized_node_runtime(
    value: str | Path | None,
    *,
    require_input_absolute: bool = False,
) -> Path | None:
    if not isinstance(value, (str, Path)):
        return None
    text = str(value).strip().strip('"')
    if not text:
        return None
    try:
        candidate = Path(text).expanduser()
        if require_input_absolute and not candidate.is_absolute():
            return None
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not resolved.is_absolute() or not resolved.is_file():
        return None
    if resolved.name.lower() not in {"node", "node.exe"}:
        return None
    if not runtime_config.is_usable_node_runtime(resolved):
        return None
    return resolved


def _configured_node_runtime_from_env() -> Path | None:
    for env_name in ("GHOST_ALICE_NODE", "NODE_REPL_NODE_PATH"):
        candidate = _normalized_node_runtime(os.environ.get(env_name))
        if candidate is not None:
            return candidate
    return None


def _codex_config_path(codex_config: Path | None = None) -> Path:
    if codex_config is not None:
        return codex_config
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def _configured_node_runtime_from_codex_config(codex_config: Path | None = None) -> Path | None:
    config = _codex_config_path(codex_config)
    if not config.exists():
        return None
    try:
        with config.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    mcp_servers = data.get("mcp_servers")
    if not isinstance(mcp_servers, dict):
        return None
    node_repl = mcp_servers.get("node_repl")
    if not isinstance(node_repl, dict):
        return None
    env = node_repl.get("env")
    if not isinstance(env, dict):
        return None
    return _normalized_node_runtime(env.get("NODE_REPL_NODE_PATH"))


def _registered_node_runtime_status(
    platform: str,
    ghost_alice_root: Path | None = None,
) -> tuple[str, Path | None]:
    if platform not in SUPPORTED_PLATFORMS:
        return "registration-absent", None
    root = ghost_alice_root or (Path.home() / ".ghost-alice")
    try:
        config_path = root.expanduser() / "config.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "config-absent", None
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return "config-invalid", None
    if not isinstance(data, dict):
        return "config-invalid", None

    if "hook_runtime" not in data:
        return "registration-absent", None
    hook_runtime = data["hook_runtime"]
    if not isinstance(hook_runtime, dict):
        return "config-invalid", None
    if "node" not in hook_runtime:
        return "registration-absent", None
    node_registrations = hook_runtime["node"]
    if not isinstance(node_registrations, dict):
        return "config-invalid", None
    if platform not in node_registrations:
        return "registration-absent", None

    resolved = _normalized_node_runtime(
        node_registrations[platform],
        require_input_absolute=True,
    )
    if resolved is None:
        return "registration-invalid", None
    return "registration-valid", resolved


def _node_full_capability_guidance() -> str:
    return (
        f"For full capability, install Node.js: {NODE_JS_DOWNLOAD_URL} "
        "and ensure node is available on PATH"
    )


def _node_runtime_status(
    strict: bool,
    codex_config: Path | None = None,
    *,
    platform: str | None = None,
    ghost_alice_root: Path | None = None,
) -> tuple[str, str]:
    """Report whether the node runtime needed by the tool-checkpoint dispatcher exists.

    The PreToolUse gate runs the configured Node runtime with ghost-alice-hook.mjs.
    The installer blocks hook install when no usable node runtime is available, but
    that runtime can be removed afterward. A missing Node runtime prevents the checkpoint from executing; native
    tool permission remains the host’s responsibility. Doctor reports the missing
    runtime and treats it as an error under --strict.
    """
    registration_state, registered_node = (
        _registered_node_runtime_status(platform, ghost_alice_root)
        if platform is not None
        else ("registration-absent", None)
    )
    if registration_state == "registration-valid" and registered_node is not None:
        return (
            STATUS_OK,
            f"ok (runtime-config:{platform}:{registered_node}; {_node_full_capability_guidance()})",
        )
    if registration_state in {"registration-invalid", "config-invalid"}:
        status = STATUS_ERROR if strict else STATUS_WARNING
        source = platform if registration_state == "registration-invalid" else "config"
        return (
            status,
            f"invalid (runtime-config:{source}; {_node_full_capability_guidance()})",
        )

    for executable_name in ("node", "node.exe"):
        path_node = _normalized_node_runtime(shutil.which(executable_name))
        if path_node is not None:
            return STATUS_OK, "ok"
    env_node = _configured_node_runtime_from_env()
    if env_node:
        return STATUS_OK, f"ok (env:{env_node}; {_node_full_capability_guidance()})"
    config_node = _configured_node_runtime_from_codex_config(codex_config)
    if config_node:
        return STATUS_OK, f"ok (codex-config:{config_node}; {_node_full_capability_guidance()})"
    status = STATUS_ERROR if strict else STATUS_WARNING
    return (
        status,
        "missing (required for tool-checkpoint hook dispatcher; "
        f"checkpoint cannot execute without it; {_node_full_capability_guidance()})",
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _path_token(path: Path) -> str:
    return path.expanduser().as_posix()


def _runtime_shared_file_audit(source_shared: Path, runtime_shared: Path) -> list[dict[str, str]]:
    # The publisher copies the source tree, including new dependencies. Keep the
    # entrypoint list as a source-presence check, not as the complete inventory.
    names = set(RUNTIME_SHARED_FILES)
    for source in source_shared.rglob("*"):
        relative = source.relative_to(source_shared)
        if (any(part in EXCLUDED_COPY_DIR_NAMES or part in EXCLUDED_COPY_FILE_NAMES
                or Path(part).suffix in EXCLUDED_COPY_FILE_SUFFIXES for part in relative.parts)
                or not source.is_file()):
            continue
        names.add(relative.as_posix())
    findings: list[dict[str, str]] = []
    for name in sorted(names):
        source = source_shared / name
        runtime = runtime_shared / name
        base = {"name": name, "kind": "runtime-file"}
        if not source.exists():
            findings.append({**base, "status": STATUS_ERROR, "reason": "source-missing"})
            continue
        if not runtime.exists():
            findings.append({**base, "status": STATUS_ERROR, "reason": "runtime-missing"})
            continue
        try:
            if _sha256_file(source) == _sha256_file(runtime):
                findings.append({**base, "status": STATUS_OK, "reason": "hash-match"})
            else:
                findings.append({**base, "status": STATUS_ERROR, "reason": "hash-mismatch"})
        except OSError as exc:
            findings.append({**base, "status": STATUS_ERROR, "reason": f"hash-error:{exc.__class__.__name__}"})
    return findings


def _walk_hook_commands(value: object) -> list[str]:
    commands: list[str] = []
    if isinstance(value, dict):
        command = value.get("command")
        if isinstance(command, str):
            commands.append(command)
        for child in value.values():
            commands.extend(_walk_hook_commands(child))
    elif isinstance(value, list):
        for child in value:
            commands.extend(_walk_hook_commands(child))
    return commands


def _hook_config_commands(hook_config: Path | None) -> tuple[str, list[str]]:
    if hook_config is None:
        return STATUS_WARNING, []
    if not hook_config.exists():
        return STATUS_ERROR, []
    try:
        data = json.loads(hook_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return STATUS_ERROR, []
    if not isinstance(data, dict):
        return STATUS_ERROR, []
    return STATUS_OK, _walk_hook_commands(data.get("hooks", data))


def _expanded_hook_command_text(command: str) -> str:
    from hook_definitions import parse_hook_runner_command

    runner = parse_hook_runner_command(command)
    return command if runner is None else command + "\n" + runner["command"]


def _norm_for_compare(text: str) -> str:
    """Case-fold paths for comparison on case-insensitive filesystems.

    On Windows a drive-letter or path-segment case difference between
    settings.json and Path.home() refers to the same file, so a case-sensitive
    substring test would otherwise flag a correctly-installed runtime as drifted.
    """
    return text.casefold() if os.name == "nt" else text


def _runtime_hook_config_audit(commands: list[str], runtime_shared: Path) -> list[dict[str, str]]:
    from install_hooks import GHOST_ALICE_HOOK_MARKERS

    findings: list[dict[str, str]] = []
    runtime_runner = _path_token(runtime_shared / "hook_profile_gate.py")
    managed = [
        command for command in commands
        if any(marker in command for marker in GHOST_ALICE_HOOK_MARKERS)
    ]
    if not managed:
        return [{"status": STATUS_ERROR, "name": "managed-hooks", "kind": "hook-config", "reason": "none-found"}]

    for index, command in enumerate(managed):
        expanded = _expanded_hook_command_text(command).replace("\\", "/")
        expanded_cmp = _norm_for_compare(expanded)
        name = f"managed-hook-{index + 1}"
        if _norm_for_compare(runtime_runner) not in expanded_cmp:
            findings.append({
                "status": STATUS_ERROR,
                "name": name,
                "kind": "hook-config",
                "reason": "runner-not-runtime-core",
            })
            continue
        drifted_script = None
        for script_name in RUNTIME_SHARED_FILES:
            if _norm_for_compare(script_name) in expanded_cmp and _norm_for_compare(_path_token(runtime_shared / script_name)) not in expanded_cmp:
                drifted_script = script_name
                break
        if drifted_script:
            findings.append({
                "status": STATUS_ERROR,
                "name": name,
                "kind": "hook-config",
                "reason": f"script-not-runtime-core:{drifted_script}",
            })
            continue
        findings.append({
            "status": STATUS_OK,
            "name": name,
            "kind": "hook-config",
            "reason": "runtime-core-referenced",
        })
    return findings


def _runtime_validator_golden_status(runtime_shared: Path) -> tuple[str, str]:
    validator = runtime_shared / "completion_check_validator.py"
    if not validator.exists():
        return STATUS_ERROR, "validator-missing"
    try:
        spec = importlib.util.spec_from_file_location("_ghost_alice_runtime_completion_validator", validator)
        if spec is None or spec.loader is None:
            return STATUS_ERROR, "validator-load-spec-missing"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sample = (
            "[completion-check]\n"
            "- acceptance-criteria:\n"
            "  - crit-a: golden sample [source: system-doc]\n"
            "- claim-evidence-map:\n"
            "  - claim: golden validation passed\n"
            "    criterion: crit-a\n"
            "    evidence: install_doctor runtime validator golden sample\n"
            "    verdict: pass\n"
            "- unverified:\n"
            "  - none\n"
        )
        reason = module.validate_completion_text(sample, require_completion_check=True)
    except Exception as exc:
        return STATUS_ERROR, f"validator-exception:{exc.__class__.__name__}"
    if reason:
        return STATUS_ERROR, f"validator-denied:{reason}"
    return STATUS_OK, "golden-pass"


def _runtime_session_intent_golden_status(
    runtime_shared: Path,
    platform: str,
    *,
    repo_root: Path | str | None = None,
    hook_commands: list[str] | None = None,
) -> tuple[str, str]:
    hook = runtime_shared / "session_intent_analyzer_hook.py"
    if not hook.exists():
        return STATUS_ERROR, "hook-missing"
    owning_root = Path(repo_root).resolve() if repo_root else CODE_OWNER_ROOT
    destination = None
    if hook_commands is not None:
        import install_destination
        from hook_definitions import parse_hook_runner_command
        from install_hooks import _managed_session_intent_options

        destinations = {}
        for command in hook_commands:
            if _managed_session_intent_options(command) is None:
                continue
            runner = parse_hook_runner_command(command)
            binding = install_destination.decode_binding(runner["binding"])
            candidate = install_destination.InstallDestination.parse(binding["destination"])
            if (runner["platform"] != platform
                    or Path(candidate.runtime_shared_dir).resolve() != runtime_shared.resolve()
                    or Path(candidate.core_source_root).resolve() != owning_root):
                return STATUS_ERROR, "session-intent-binding-mismatch"
            destinations[json.dumps(binding, sort_keys=True)] = candidate
        if len(destinations) != 1:
            return STATUS_ERROR, "session-intent-binding-missing-or-ambiguous"
        destination = next(iter(destinations.values()))
    scratch_owner = Path(destination.owned_root) if destination and destination.mode == "isolated" else owning_root
    with project_runtime(scratch_owner, "install-doctor-session-intent") as runtime:
        root = runtime.work_dir / "session-intent"
        child_env = (install_destination.binding_environment(destination, os.environ)
                     if destination else dict(os.environ))
        # Preserve the installed provider binding while keeping golden input
        # outside the live session ledger.
        child_env["GHOST_ALICE_SESSION_INTENT_ROOT"] = str(root)
        transcript = runtime.work_dir / 'native-intake.jsonl'
        transcript.write_text('', encoding='utf-8')
        prompt = 'runtime session intent golden'
        payload = json.dumps({
            "hook_event_name": "UserPromptSubmit", "session_id": "doctor-runtime-golden",
            "prompt": prompt, "prompt_id": "doctor-runtime-prompt", "transcript_path": str(transcript),
        })
        proc = runtime.run(
            [
                sys.executable,
                str(hook),
                "--platform",
                platform,
                "--context",
                "prompt_submit",
                "--format",
                "json",
                "--root",
                str(root),
            ],
            cwd=owning_root,
            runner=subprocess.run,
            env=child_env,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.strip().splitlines()
            detail = stderr[-1] if stderr else f"rc={proc.returncode}"
            return STATUS_ERROR, f"hook-exit:{detail}"
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return STATUS_ERROR, "hook-output-invalid-json"
        if data.get("continue") is not True:
            return STATUS_ERROR, "hook-output-not-continue"
        # Read through the installed provider too: a module cached by doctor's
        # own process must not substitute for the hook's bound ledger module.
        read_material = textwrap.dedent('''\
            import json, sys
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            import ledger_access
            import session_intent_analyzer_hook as hook
            if getattr(hook, "_LEDGER_IMPORT_BROKEN", True):
                result = {"dependency": "broken"}
            elif not all(callable(getattr(hook, name, None)) for name in
                         ("resolve_session_id", "build_input_observation", "record_turn")):
                result = {"dependency": "unavailable"}
            else:
                import session_intent_ledger as ledger
                root, platform, session = Path(sys.argv[2]), sys.argv[3], "doctor-runtime-golden"
                def material():
                    return {"state": ledger.read_session_state(root=root, platform=platform, session_id=session,
                                                               recover_audit=False),
                            "degraded": (root / platform / session / ledger_access.DEGRADE_MARKER_FILE).exists()}
                observed = material()
                if platform == "claude" and observed["state"].get("pending_native_inputs"):
                    # The doctor writes the host's human-origin markers on its own scratch transcript row so Core records the golden prompt in the scratch ledger.
                    Path(sys.argv[4]).write_text(json.dumps(dict(type="user",
                        sessionId=session, promptId="doctor-runtime-prompt",
                        origin=dict(kind="human"), promptSource="sdk", turnOrigin="human",
                        message=dict(role="user", content=sys.argv[5]))) + "\\n", encoding="utf-8")
                    ledger.reconcile_native_inputs(root=root, platform=platform, session_id=session)
                    observed = material()
                result = {"dependency": "available", "material": observed}
            print(json.dumps(result))
        ''')
        observed = runtime.run([sys.executable, "-c", read_material, str(runtime_shared),
            str(root), platform, str(transcript), prompt], cwd=owning_root,
            runner=subprocess.run, env=child_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False)
        if observed.returncode != 0:
            return STATUS_ERROR, "session-intent-reconciliation-failed"
        try:
            observation = json.loads(observed.stdout)
        except json.JSONDecodeError:
            return STATUS_ERROR, "session-intent-observation-invalid-json"
        if observation.get("dependency") == "unavailable":
            return STATUS_WARNING, "ledger-unavailable-degraded"
        if observation.get("dependency") != "available":
            return STATUS_ERROR, "ledger-dependency-broken"
        material = observation["material"]
        state = material["state"]
        if (material["degraded"] or state.get("pending_native_inputs")
                or state.get("latest_input_digest") != "sha256:" + hashlib.sha256(prompt.encode()).hexdigest()):
            return STATUS_ERROR, "session-intent-not-committed"
    return STATUS_OK, "golden-pass"


def _configured_ledger_root(ghost_alice_root: Path, platform: str) -> Path | None:
    """Only the selected installation's configured root identifies the ledger doctor may read."""
    try:
        data = json.loads((ghost_alice_root.expanduser() / "config.json").read_text(encoding="utf-8"))
        ledger_root = data["install_locations"][platform]["ledger_root"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        ledger_root = None
    return Path(ledger_root) if isinstance(ledger_root, str) and Path(ledger_root).is_absolute() else None


def _native_intake_listing(ghost_alice_root: Path, platform: str, flag: str) -> list | str:
    """One Core ledger listing for doctor, or why it is unavailable; Core writes the records, doctor reads them."""
    ledger_root = _configured_ledger_root(ghost_alice_root, platform)
    if ledger_root is None:
        return "no installed ledger root"
    # The installer layer runs Core's ledger as a child process and imports none of the runtime.
    ledger = Path(__file__).resolve().parents[1] / "session-intent-analyzer" / "scripts" / "session_intent_ledger.py"
    try:
        listed = subprocess.run([sys.executable, str(ledger), "--root", ledger_root, "--platform", platform, flag],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return type(error).__name__
    try:
        records = json.loads(listed.stdout) if listed.returncode == 0 else None
    except json.JSONDecodeError:
        records = None
    if not isinstance(records, list):
        return (listed.stderr.strip().splitlines() or [f"rc={listed.returncode}"])[-1][:160]
    return records


def _native_intake_wait_lines(ghost_alice_root: Path, platform: str) -> list[str]:
    """Status-neutral list of current native intake waits."""
    waits = _native_intake_listing(ghost_alice_root, platform, "--list-native-waits")
    if isinstance(waits, str):
        return [f"native-intake-waits: unavailable ({waits})"]
    return [f"native-intake-waits: {len(waits)}", *(
        f"  {wait['platform']}/{wait['session_id']}: {wait['cause']} since {wait['since']}, "
        f"{wait['pending_count']} pending" for wait in waits)]


def _native_intake_failure_lines(ghost_alice_root: Path, platform: str) -> list[str]:
    """Status-neutral list of recorded native intake failures; the hook continued past each one."""
    failures = _native_intake_listing(ghost_alice_root, platform, "--list-native-failures")
    if isinstance(failures, str):
        return [f"native-intake-failures: unavailable ({failures})"]
    return [f"native-intake-failures: {len(failures)}", *(
        f"  {failure['platform']}/{failure['session_id']}: {failure['error']} x{failure['count']}, "
        f"last {failure['last_at']}: {failure['detail']}" for failure in failures)]


def _intake_hook_degraded_lines(ghost_alice_root: Path, platform: str) -> list[str]:
    """Report existing hook degradation markers, not whether an input reached the ledger. Read-only and status-neutral."""
    ledger_root = _configured_ledger_root(ghost_alice_root, platform)
    if ledger_root is None:
        return ["intake-hook-degraded: unavailable (no installed ledger root)"]
    platform_root = ledger_root / platform
    if platform_root.is_symlink():
        return ["intake-hook-degraded: unavailable (platform directory is a symlink)"]
    try:
        folders = sorted(platform_root.iterdir())
    except FileNotFoundError:
        return ["intake-hook-degraded: 0"]
    except OSError as error:
        return [f"intake-hook-degraded: unavailable ({type(error).__name__})"]
    records = []
    unreadable = []
    for folder in folders:
        marker = folder / ledger_access.DEGRADE_MARKER_FILE
        if folder.is_symlink() or not folder.is_dir() or marker.is_symlink():
            continue
        name = f"{platform}/{folder.name}"
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("schema_version") != ledger_access.DEGRADE_MARKER_SCHEMA
                    or not isinstance(data.get("reason"), str) or not data["reason"].strip()
                    or _parse_timestamp(data.get("ts")) is None):
                raise ValueError("invalid degradation marker")
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            unreadable.append(f"  {name}: unreadable ({type(error).__name__})")
            continue
        records.append(f"  {name}: {' '.join(data['reason'].split())} at {data['ts']}")
    suffix = f" ({len(unreadable)} markers unreadable)" if unreadable else ""
    return [f"intake-hook-degraded: {len(records)}{suffix}", *records, *unreadable]


def _runtime_core_audit(
    source_shared: Path,
    runtime_shared: Path | None,
    hook_config: Path | None,
    platform: str,
    *, record_root: Path | None = None,
) -> tuple[str, list[dict[str, str]]]:
    if runtime_shared is None:
        return STATUS_OK, [{
            "status": STATUS_OK,
            "name": "runtime-shared",
            "kind": "runtime-core",
            "reason": "not-requested",
        }]

    runtime_shared = runtime_shared.expanduser()
    hook_source_root = source_shared.parent
    if record_root is not None:
        import installed_payload
        import install_destination
        import runtime_config
        try:
            targets = (installed_payload.read(record_root) or {}).get('targets', {})
            target = targets.get(installed_payload.target_key(runtime_shared, targets))
            if target is not None:
                if target.get('kind') != 'runtime' or not isinstance(target.get('source'), str):
                    raise installed_payload.RecordError('Runtime target does not name its source')
                source_shared = Path(target['source'])
            location = runtime_config.load_config(env={'GHOST_ALICE_GHOST_ROOT': str(record_root)}, strict=True).get(
                'install_locations', {}).get(platform)
            if location is not None:
                hook_source_root = Path(install_destination.InstallDestination.parse(location).core_source_root)
        except ValueError as exc:
            return STATUS_ERROR, [dict(status=STATUS_ERROR, name='install-record', kind='runtime-core', reason=str(exc))]
    findings = _runtime_shared_file_audit(source_shared, runtime_shared)
    config_status, commands = _hook_config_commands(hook_config)
    if config_status != STATUS_OK:
        findings.append({
            "status": config_status,
            "name": "hook-config",
            "kind": "hook-config",
            "reason": "missing-or-invalid",
        })
    else:
        findings.extend(_runtime_hook_config_audit(commands, runtime_shared))

    golden_status, golden_detail = _runtime_validator_golden_status(runtime_shared)
    findings.append({
        "status": golden_status,
        "name": "completion-validator",
        "kind": "golden-hook-test",
        "reason": golden_detail,
    })
    session_status, session_detail = _runtime_session_intent_golden_status(
        runtime_shared,
        platform,
        repo_root=hook_source_root,
        hook_commands=commands,
    )
    findings.append({
        "status": session_status,
        "name": "session-intent",
        "kind": "golden-hook-test",
        "reason": session_detail,
    })
    return _max_status([finding["status"] for finding in findings]), findings


def run(args: argparse.Namespace) -> int:
    repo_root = args.repo_root.resolve()
    ghost_alice_root = args.ghost_alice_root.expanduser()
    encoding_roots = _encoding_roots(args.encoding_root, repo_root)

    statuses: list[str] = []
    print(f"doctor: platform={args.platform}")

    install_state_status, install_state_detail, install_state_targets = _install_state_target_names(
        args.install_state_manifest
    )
    if install_state_status is not None and install_state_detail is not None:
        statuses.append(install_state_status)
        print(f"install-state: {install_state_detail}")

    target_args = args.target
    if install_state_targets is not None:
        target_args = [target for target in args.target if target[0] in install_state_targets]

    ownership_results = [
        classify_skill_root(Path(dest), expected_asset_id=asset_id, repo_root=repo_root)
        for asset_id, dest in target_args
    ]
    ownership_statuses = [_ownership_status(item) for item in ownership_results]
    ownership_overall = _max_status(ownership_statuses)
    statuses.append(ownership_overall)
    print(f"ownership: {ownership_overall}")
    for item, status in zip(ownership_results, ownership_statuses, strict=True):
        print(f"  {status} {item.asset_id}: {item.ownership} {item.reason}")

    addon_status, addon_findings = _addon_registry_audit(ghost_alice_root, args.platform)
    statuses.append(addon_status)
    print(f"addon-registry: {addon_status}")
    for finding in addon_findings:
        print(f"  {finding['status']} {finding['addon_id']}/{finding['name']} "
              f"({finding['kind']}): {finding['reason']}")

    if args.skills_root is not None:
        # Informational management view: classify every live skills-dir entry. Read-only and status-neutral (it does not change overall health).
        core_names = {asset_id for asset_id, _ in args.target if asset_id != "_shared"}
        live_owners = _live_dir_ownership(args.skills_root, core_names, ghost_alice_root / "addons" / args.platform)
        print(f"live-dir: {len(live_owners)} entries")
        for entry in live_owners:
            print(f"  {entry['owner']} {entry['name']}")

    global_rules = list(args.global_rule)
    for asset_id, rule_path, marker, begin, end in args.global_rule:
        if asset_id != "codex-bootstrap":
            continue
        try:
            body = Path(rule_path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue  # Existing ownership diagnostics handle the primary.
        # The managed loader declares its sibling dependency; text outside the managed block
        # and section-heading edits do not define installation ownership, whoever wrote them.
        if codex_requires_governance_companion(body):
            global_rules.append(("codex-governance", str(Path(rule_path).with_name("ghost-alice-governance.md")), marker, begin, end))
    global_rule_results = [
        (
            asset_id,
            classify_global_rule_file(
                Path(rule_path),
                full_file_marker=full_file_marker,
                managed_block_begin=managed_block_begin,
                managed_block_end=managed_block_end,
                reject_symlinks=asset_id == "codex-governance",
            ),
        )
        for asset_id, rule_path, full_file_marker, managed_block_begin, managed_block_end in global_rules
    ]
    global_rule_statuses = [_ownership_status(item) for _, item in global_rule_results]
    global_rule_overall = _max_status(global_rule_statuses)
    statuses.append(global_rule_overall)
    print(f"global-rule: {global_rule_overall}")
    for (asset_id, item), status in zip(global_rule_results, global_rule_statuses, strict=True):
        print(f"  {status} {asset_id}: {item.ownership} {item.reason}")

    pending_status, pending_detail = _pending_merge_status(ghost_alice_root, args.platform)
    statuses.append(pending_status)
    print(f"pending-merge: {pending_detail}")
    cross_platform_advisories = _cross_platform_pending_merge_advisories(
        ghost_alice_root,
        current_platform=args.platform,
        current_detail=pending_detail,
    )
    if cross_platform_advisories:
        statuses.append(STATUS_WARNING)
        for advisory in cross_platform_advisories:
            print(advisory)

    snapshot_status, snapshot_detail = _snapshot_status(
        ghost_alice_root,
        args.platform,
        latest_install_at=_latest_install_marker_time(ownership_results, platform=args.platform),
    )
    statuses.append(snapshot_status)
    print(f"snapshot: {snapshot_detail}")

    # Informational: a retention failure stops no work, so the line never changes overall.
    print(f"state-retention: {_retention_failure_line(state_retention.failure_record_path())}")

    # Informational: the runner's refusals and own failures share one strict-log scan.
    for line in _hook_diagnostic_lines(install_destination.ghost_root() / "session-logs"):
        print(line)

    for skill_root in args.skill_root:
        layout_findings = _skill_layout_audit(skill_root, repo_root)
        layout_status = _max_status([finding["status"] for finding in layout_findings])
        statuses.append(layout_status)
        print(f"skill-layout: {layout_status} {skill_root}")
        for finding in layout_findings:
            print(
                f"  {finding['status']} {finding['skill']}: {finding['layout']} {finding['reason']}"
            )

    encoding_issues = [
        (encoding_root, issue)
        for encoding_root in encoding_roots
        for issue in validate_repo(encoding_root)
    ]
    if encoding_issues:
        statuses.append(STATUS_ERROR)
        print("encoding: error")
        for encoding_root, issue in encoding_issues:
            print(f"  {issue.format(root=encoding_root)}")
    else:
        statuses.append(STATUS_OK)
        print("encoding: ok")

    node_status, node_detail = _node_runtime_status(
        args.strict,
        platform=args.platform,
        ghost_alice_root=ghost_alice_root,
    )
    statuses.append(node_status)
    print(f"node-runtime: {node_detail}")

    runtime_status, runtime_findings = _runtime_core_audit(
        repo_root / "_shared",
        args.runtime_shared,
        args.hook_config,
        args.platform,
        record_root=ghost_alice_root,
    )
    statuses.append(runtime_status)
    print(f"runtime-core: {runtime_status}")
    for finding in runtime_findings:
        print(
            f"  {finding['status']} {finding['kind']}/{finding['name']}: "
            f"{finding['reason']}"
        )

    # Informational: a wait needs no repair, the user's next typed input clears it, and the hook
    # continued past each recorded intake failure.
    for line in (*_native_intake_wait_lines(ghost_alice_root, args.platform),
                 *_native_intake_failure_lines(ghost_alice_root, args.platform),
                 *_intake_hook_degraded_lines(ghost_alice_root, args.platform)):
        print(line)

    overall = _max_status(statuses)
    print(f"overall: {overall}")
    if args.strict and overall == STATUS_ERROR:
        return 1
    return 0


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run read-only Ghost-ALICE installer diagnostics.")
    parser.add_argument("--platform", required=True, choices=SUPPORTED_PLATFORMS)
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--encoding-root", action="append", type=Path, default=None)
    parser.add_argument("--ghost-alice-root", type=Path, default=Path.home() / ".ghost-alice")
    parser.add_argument("--install-state-manifest", type=Path, default=None)
    parser.add_argument("--runtime-shared", type=Path, default=None)
    parser.add_argument("--hook-config", type=Path, default=None)
    parser.add_argument("--target", action="append", nargs=2, default=[], metavar=("ASSET_ID", "DEST_PATH"))
    parser.add_argument("--skill-root", action="append", type=Path, default=[])
    parser.add_argument("--skills-root", type=Path, default=None,
                        help="live skills dir for the core/addon/domain/unclaimed management view")
    parser.add_argument(
        "--global-rule",
        action="append",
        nargs=5,
        default=[],
        metavar=("ASSET_ID", "RULE_PATH", "FULL_FILE_MARKER", "BLOCK_BEGIN", "BLOCK_END"),
    )
    parser.add_argument("--strict", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    return run(_parse_args(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
