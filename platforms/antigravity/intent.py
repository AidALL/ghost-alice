"""Map verified Antigravity user steps to the Core installed beside this hook."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from typing import Any


PLATFORM = "antigravity"
APPS = ("antigravity", "antigravity-ide", "antigravity-cli")
TRANSCRIPT_NAMES = ("transcript.jsonl", "transcript_full.jsonl")
MAX_TRANSCRIPT_WAIT_MS = 400
TRANSCRIPT_POLL_INTERVAL_S = 0.015
RECEIPT_DELIVERY_PREFIX = "antigravity:receipt-delivery:"
TURN_DISPOSITION_PREFIX = "antigravity:turn-disposition:"
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _is_real_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    return not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)


def _bootstrap_shared_path(script_file: str | Path = __file__) -> Path:
    """Resolve and register the verified package-local `_shared` folder without using CWD or PYTHONPATH."""
    script_path = Path(script_file).resolve()
    folder = script_path.parent
    installed_shared = folder.parent / "skills" / "_shared"
    if _is_real_dir(installed_shared):
        resolved = installed_shared.resolve()
    elif folder.name == "antigravity" and folder.parent.name == "platforms":
        repo_shared = folder.parent.parent / "_shared"
        if not _is_real_dir(repo_shared):
            raise FileNotFoundError(f"Verified _shared directory not found: {repo_shared}")
        resolved = repo_shared.resolve()
    else:
        raise FileNotFoundError(f"Verified _shared directory not found: {installed_shared}")
    shared_str = str(resolved)
    if shared_str not in sys.path:
        sys.path.insert(0, shared_str)
    return resolved


try:
    _bootstrap_shared_path()
except FileNotFoundError:
    # Keep import-time fail-open intact; `main()` re-runs bootstrap inside its error boundary.
    pass


@dataclass(frozen=True)
class _TranscriptScan:
    step: int
    completed: list[tuple[int, str, int, str]]
    truncated_in_turn: bool
    max_step: int
    has_post_user_step: bool


def _audit_event(
    *,
    event: str,
    status: str,
    session_id: str | None = None,
    detail_fields: Mapping[str, Any] | None = None,
) -> None:
    """Emit structured metadata-only adapter audit events without exposing raw prompts or replies."""
    try:
        import strict_session_log

        sid = session_id if isinstance(session_id, str) and session_id.strip() else "unknown"
        strict_session_log.append_adapter_audit(
            None,
            PLATFORM,
            sid,
            hook_id="antigravity-intent",
            event=event or "unknown",
            status=status,
            detail_fields=detail_fields or {},
        )
    except Exception:
        return


def _transcript_wait_budget_ms(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = str(source.get("GHOST_ALICE_TRANSCRIPT_WAIT_MS") or "").strip()
    if not raw or not (raw.isascii() and raw.isdigit()):
        return 0
    return min(int(raw), MAX_TRANSCRIPT_WAIT_MS)


def _user_text(row: dict, expected: str | None = None) -> str | None:
    """Preserve the exact user text, excluding the host's metadata."""
    content = row.get("content")
    if (row.get("source") != "USER_EXPLICIT" or row.get("status") != "DONE"
            or row.get("truncated_fields") or not isinstance(content, str) or not content.strip()):
        return None
    if not content.startswith("<USER_REQUEST>"):
        return content
    if expected is None:
        # Recover an earlier prompt only when its boundary is unambiguous.
        if content.count("\n</USER_REQUEST>") != 1:
            return None
        expected = content.removeprefix("<USER_REQUEST>\n").partition("\n</USER_REQUEST>")[0]
    wrapper = "<USER_REQUEST>\n" + expected + "\n</USER_REQUEST>"
    if content == wrapper or content.startswith(wrapper + "\n<ADDITIONAL_METADATA>"):
        return expected
    return None


def _scan_transcript(path: Path, prompt: str, stopped: bool) -> _TranscriptScan | None:
    """Only a complete terminal row for this Stop's user step can supply a reply."""
    from source_reference import io_path

    if _is_symlink_or_reparse(path):
        return None
    latest = None
    candidate = None
    completed: list[tuple[int, str, int, str]] = []
    previous = -1
    truncated_in_turn = False
    has_post_user_step = False
    try:
        with io_path(path).open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    return None
                row = json.loads(line)
                if not isinstance(row, dict):
                    return None
                step = row.get("step_index")
                if type(step) is not int or step <= previous:
                    return None
                previous = step
                if row.get("type") == "USER_INPUT":
                    latest = row
                    truncated_in_turn = bool(row.get("truncated_fields"))
                    has_post_user_step = False
                elif latest is not None:
                    has_post_user_step = True
                    if row.get("truncated_fields"):
                        truncated_in_turn = True
                candidate = None
                body = row.get("content")
                if (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                        and row.get("status") == "DONE" and not row.get("truncated_fields")
                        and not row.get("tool_calls") and isinstance(body, str) and body.strip()):
                    candidate = (step, body)
    except (OSError, ValueError, UnicodeError):
        return None
    if not latest or _user_text(latest, prompt) != prompt:
        return None
    if stopped and candidate and not truncated_in_turn:
        completed.append((latest["step_index"], prompt, *candidate))
    return _TranscriptScan(
        step=latest["step_index"],
        completed=completed,
        truncated_in_turn=truncated_in_turn,
        max_step=previous,
        has_post_user_step=has_post_user_step,
    )


def _transcript(path: Path, prompt: str, stopped: bool) -> tuple[int, list[tuple[int, str, int, str]]] | None:
    scan = _scan_transcript(path, prompt, stopped)
    if scan is None:
        return None
    return scan.step, scan.completed


def _latest_user_step_for_disposition(path: Path, prompt: str) -> int | None:
    """Identify the current turn step on USER_CANCELED/ERROR stops even if a trailing non-user row was cut."""
    from source_reference import io_path

    latest = None
    previous = -1
    try:
        with io_path(path).open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                row = json.loads(line)
                if not isinstance(row, dict):
                    return None
                step = row.get("step_index")
                if type(step) is not int or step <= previous:
                    return None
                previous = step
                if row.get("type") == "USER_INPUT":
                    latest = row
    except (OSError, ValueError, UnicodeError):
        return None
    if not latest or _user_text(latest, prompt) != prompt:
        return None
    return latest["step_index"]


def _scan_matches_invocation(
    scan: _TranscriptScan | None,
    *,
    stopped: bool,
    invocation_num: int | None,
    initial_num_steps: int | None,
) -> bool:
    if scan is None:
        return False
    if stopped:
        # B-10 / AG-5: Stop must wait until a complete final reply for the current user step is present.
        return any(user_step == scan.step for user_step, _, _, _ in scan.completed)
    # P0-1: Prevent stale prior-turn binding when invocationNum==0 or transcript lags initialNumSteps.
    if invocation_num == 0 and scan.has_post_user_step:
        return False
    if isinstance(initial_num_steps, int) and initial_num_steps > 0 and scan.max_step < initial_num_steps - 1:
        return False
    return True


def _scan_transcript_with_deadline(
    path: Path,
    prompt: str,
    stopped: bool,
    *,
    invocation_num: int | None = None,
    initial_num_steps: int | None = None,
    dispositions: Mapping[int, dict] | None = None,
) -> _TranscriptScan | None:
    """Bounded monotonic deadline re-check when transcript creation or flush lags behind hook (AG-5, P0-1, B-10)."""
    import source_reference

    deadline = time.monotonic() + _transcript_wait_budget_ms() / 1000
    while True:
        scan = _scan_transcript(path, prompt, stopped)
        if scan and stopped and dispositions:
            # An already visible partial response is not evidence that the final row has flushed.
            prior = dispositions.get(scan.step, {})
            if prior.get("disposition") == "UNRESOLVED" and prior.get("candidate_step") is not None:
                scan.completed[:] = [
                    row for row in scan.completed
                    if row[0] != scan.step or row[2] > prior["candidate_step"]
                    or (row[2] == prior["candidate_step"] and source_reference.text_digest(row[3]) != prior["candidate_digest"])
                ]
        if _scan_matches_invocation(scan, stopped=stopped, invocation_num=invocation_num, initial_num_steps=initial_num_steps):
            return scan
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return scan if stopped else None
        time.sleep(min(TRANSCRIPT_POLL_INTERVAL_S, remaining))


def _is_windows_drive_path(raw: str) -> bool:
    return (
        len(raw) >= 3
        and raw[0].isascii()
        and raw[0].isalpha()
        and raw[1] == ":"
        and raw[2] in ("/", "\\")
    )


def _split_windows_drive_parts(raw: str) -> tuple[str, tuple[str, ...]] | None:
    if "\0" in raw or not _is_windows_drive_path(raw):
        return None
    drive = raw[0].upper() + ":"
    rest = raw[3:].replace("\\", "/")
    raw_parts = rest.split("/")
    parts: list[str] = []
    for part in raw_parts:
        if part == "":
            continue
        if part in (".", ".."):
            return None
        parts.append(part)
    if not parts:
        return None
    return drive, tuple(parts)


def _logical_same_named_path(
    candidate: str,
    expected: Path,
    *,
    windows_semantics: bool | None = None,
) -> bool:
    """Compare logical path identity, normalizing Windows drive case and slash mix without sibling substitution."""
    if not isinstance(candidate, str) or not candidate or "\0" in candidate:
        return False
    expected_str = str(expected)
    use_windows = (os.name == "nt") if windows_semantics is None else windows_semantics
    if use_windows or (_is_windows_drive_path(candidate) and _is_windows_drive_path(expected_str)):
        cand_split = _split_windows_drive_parts(candidate)
        exp_split = _split_windows_drive_parts(expected_str)
        if cand_split is None or exp_split is None:
            return False
        cand_drive, cand_parts = cand_split
        exp_drive, exp_parts = exp_split
        if cand_drive != exp_drive or len(cand_parts) != len(exp_parts):
            return False
        # Strict exact filename equality prevents sibling substitution (transcript.jsonl vs transcript_full.jsonl).
        if cand_parts[-1] != exp_parts[-1]:
            return False
        return all(c.casefold() == e.casefold() for c, e in zip(cand_parts[:-1], exp_parts[:-1]))
    if ".." in Path(candidate).parts:
        return False
    return Path(candidate) == expected


def _no_reparse_below(base: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(base)
    except ValueError:
        return False
    current = base
    for part in rel.parts:
        current = current / part
        if os.path.lexists(current) and _is_symlink_or_reparse(current):
            return False
    return True


def _workspace_entry_matches(raw_path: str, project: Path) -> bool:
    candidate = Path(raw_path)
    try:
        if candidate.exists() and project.exists() and candidate.samefile(project):
            return True
    except OSError:
        pass
    try:
        return candidate.resolve() == project.resolve()
    except OSError:
        return False


def _workspace_matches(payload: dict, project: Path | None) -> bool:
    paths = payload.get("workspacePaths")
    if not isinstance(paths, list):
        return False
    if not paths:
        return project is None and payload.get("cwd") == ""
    # A global hook need not access any workspace, even to resolve its path.
    if not all(isinstance(p, str) and "\0" not in p and Path(p).is_absolute() for p in paths):
        return False
    return project is None or any(_workspace_entry_matches(p, project) for p in paths)


def _transcript_path(path: object, sid: str) -> Path | None:
    import install_destination

    if not isinstance(path, str) or not path or "\0" in path:
        return None
    transcript = Path(path)
    if ".." in transcript.parts or _is_symlink_or_reparse(transcript):
        return None
    home = install_destination.home_directory().resolve() / ".gemini"
    if _is_symlink_or_reparse(home):
        return None
    logs = Path("brain") / sid / ".system_generated/logs"
    # Follow only the exact file named by the host. Never substitute its sibling.
    for app in APPS:
        for name in TRANSCRIPT_NAMES:
            expected = home / app / logs / name
            if not _logical_same_named_path(path, expected):
                continue
            if not _no_reparse_below(home, expected):
                return None
            if os.path.lexists(transcript):
                if _is_symlink_or_reparse(transcript):
                    return None
                if not os.path.lexists(expected) or _is_symlink_or_reparse(expected):
                    return None
                try:
                    if not transcript.samefile(expected):
                        return None
                    if transcript.name != name:
                        return None
                except OSError:
                    return None
            else:
                if not _logical_same_named_path(str(transcript.resolve()), expected):
                    return None
            return expected
    return None


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_receipt_state(
    root: Path,
    session_id: str,
    delivery_key: str,
    *,
    state: str,
    event: str,
    receipt_digest: str,
    input_event_id: str | None = None,
) -> bool:
    import session_check_cache

    key = RECEIPT_DELIVERY_PREFIX + delivery_key
    recorded_at = _utc_iso_now()
    stamp = json.dumps(["sha256", receipt_digest])
    value = json.dumps(
        {
            "state": state,
            "event": event,
            "delivery_key": delivery_key,
            "input_event_id": input_event_id,
            "receipt_digest": receipt_digest,
        },
        sort_keys=True,
    )
    with closing(session_check_cache._connect(root, create=True)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT value FROM checks WHERE platform=? AND session=? AND key=?",
                                     (PLATFORM, session_id, key)).fetchone()
        if current and json.loads(current[0]).get("state") == "emitted":
            return False
        connection.execute(
            "INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?,?,?)",
            (PLATFORM, session_id, key, "", stamp, value, recorded_at),
        )
        connection.execute(
            "INSERT INTO check_events VALUES (?,?,?,?,?)",
            (PLATFORM, session_id, key, state, recorded_at),
        )
        connection.commit()
        return True


def _read_receipt_delivery_state_checked(
    root: Path,
    session_id: str,
    delivery_key: str,
) -> tuple[str, dict[str, Any] | None]:
    """Read persisted receipt delivery state, distinguishing genuine absence from lookup/store error (B-09)."""
    store = Path(root) / "session-checks.sqlite3"
    if not os.path.lexists(store):
        return "absent", None
    if not store.is_file():
        return "error", None
    key = RECEIPT_DELIVERY_PREFIX + delivery_key
    try:
        with closing(sqlite3.connect(store.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            has_checks = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checks' LIMIT 1"
            ).fetchone()
            if not has_checks:
                return "absent", None
            row = connection.execute(
                "SELECT value FROM checks WHERE platform=? AND session=? AND key=?",
                (PLATFORM, session_id, key),
            ).fetchone()
        if not row:
            return "absent", None
        parsed = json.loads(row[0])
        if not isinstance(parsed, dict):
            return "error", None
        return "found", parsed
    except (sqlite3.Error, OSError, ValueError):
        return "error", None


def read_receipt_delivery_state(root: Path, session_id: str, delivery_key: str) -> dict[str, Any] | None:
    """Read persisted receipt delivery state (`pending` or `emitted`) without mutating the store."""
    status, parsed = _read_receipt_delivery_state_checked(root, session_id, delivery_key)
    return parsed if status == "found" else None


_TERMINAL_DISPOSITIONS = frozenset({"CANCELED", "FAILED", "RESOLVED"})


def _persist_turn_disposition_for_stop(
    root: Path,
    ledger: Any,
    coords: dict[str, Any],
    transcript: Path,
    prompt: str,
    *,
    disposition: str,
    termination_reason: str,
    step_hint: int | None = None,
) -> int | None:
    """Persist CANCELED/FAILED/UNRESOLVED for an already-observed turn without downgrading terminal states."""
    prefix = "antigravity:user:"
    turn_step = step_hint
    if turn_step is None:
        scan_disp = _scan_transcript(transcript, prompt, stopped=False)
        turn_step = scan_disp.step if scan_disp is not None else _latest_user_step_for_disposition(transcript, prompt)
    if not (root / "ghost-state.sqlite3").is_file():
        return None
    sid = coords["session_id"]
    if turn_step is None:
        events = ledger.read_session_events(**coords)
        # Only use the latest verified input if the designated transcript is unavailable.
        latest = next((e for e in reversed(events) if e.get("event") == "input-observed"), None)
        if not latest:
            return None
        key = latest.get("link_key", "")
        suffix = key.removeprefix(prefix) if isinstance(key, str) and key.startswith(prefix) else ""
        if not (suffix.isascii() and suffix.isdigit()):
            return None
        observed = ledger.read_input_text(**coords, input_event_id=latest.get("input_event_id"))
        if not observed or observed.get("text") != prompt:
            return None
        turn_step = int(suffix)
    candidate = None
    if disposition == "UNRESOLVED":
        current = _scan_transcript(transcript, prompt, stopped=True)
        if current and current.step == turn_step:
            candidate = next((row[2:] for row in current.completed if row[0] == turn_step), None)
    # Terminal markers and replies use separate stores. Serialize both decisions on Core's writer lock.
    with ledger.storage_transaction(root) as connection:
        events = ledger.read_session_events(**coords, transaction=connection)
        matched = next((item for item in reversed(events) if item.get("event") == "input-observed"), None)
        if not matched or matched.get("link_key") != prefix + str(turn_step):
            return None
        input_id = matched.get("input_event_id")
        if not input_id or ledger.host_reply_recorded(
            transaction=connection, platform=PLATFORM, session_id=sid, input_event_id=input_id,
        ):
            return None
        dispositions = read_turn_dispositions(root, sid)
        if dispositions is None or dispositions.get(turn_step, {}).get("disposition") in _TERMINAL_DISPOSITIONS:
            return None
        _record_turn_disposition(
            root, sid, turn_step, disposition=disposition, termination_reason=termination_reason,
            input_event_id=input_id, candidate=candidate,
        )
    return turn_step


def _record_turn_disposition(
    root: Path,
    session_id: str,
    user_step: int,
    *,
    disposition: str,
    termination_reason: str,
    input_event_id: str | None = None,
    candidate: tuple[int, str] | None = None,
) -> None:
    import session_check_cache
    import source_reference

    key = f"{TURN_DISPOSITION_PREFIX}{user_step}"
    recorded_at = _utc_iso_now()
    stamp = json.dumps(["disposition", disposition])
    value = json.dumps(
        {
            "disposition": disposition,
            "turn_step": user_step,
            "candidate_step": candidate[0] if candidate else None,
            "candidate_digest": source_reference.text_digest(candidate[1]) if candidate else None,
            "link_key": f"antigravity:user:{user_step}",
            "termination_reason": termination_reason,
            "input_event_id": input_event_id,
        },
        sort_keys=True,
    )
    with closing(session_check_cache._connect(root, create=True)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT value FROM checks WHERE platform=? AND session=? AND key=?",
                                     (PLATFORM, session_id, key)).fetchone()
        if current:
            prior = json.loads(current[0])
            if prior["disposition"] in _TERMINAL_DISPOSITIONS:
                return
            if disposition == "UNRESOLVED" and not candidate and prior.get("candidate_step") is not None:
                return
        connection.execute(
            "INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?,?,?)",
            (PLATFORM, session_id, key, "", stamp, value, recorded_at),
        )
        connection.execute(
            "INSERT INTO check_events VALUES (?,?,?,?,?)",
            (PLATFORM, session_id, key, disposition.lower(), recorded_at),
        )
        connection.commit()


def read_turn_dispositions(root: Path, session_id: str) -> dict[int, dict[str, Any]] | None:
    """Return an empty map for absence, None for unverifiable history."""
    store = Path(root) / "session-checks.sqlite3"
    try:
        store.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    if not store.is_file() or _is_symlink_or_reparse(store):
        return None
    result: dict[int, dict[str, Any]] = {}
    try:
        with closing(sqlite3.connect(store.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            rows = connection.execute(
                "SELECT key, value FROM checks WHERE platform=? AND session=? AND key LIKE ?",
                (PLATFORM, session_id, TURN_DISPOSITION_PREFIX + "%"),
            ).fetchall()
        for key, raw_value in rows:
            suffix = key[len(TURN_DISPOSITION_PREFIX):]
            if not (suffix.isascii() and suffix.isdigit()):
                return None
            parsed = json.loads(raw_value)
            if (not isinstance(parsed, dict) or parsed.get("turn_step") != int(suffix)
                    or parsed.get("link_key") != f"antigravity:user:{suffix}"
                    or parsed.get("disposition") not in (*_TERMINAL_DISPOSITIONS, "UNRESOLVED")
                    or (parsed.get("candidate_step") is not None and (
                        type(parsed["candidate_step"]) is not int or not isinstance(parsed.get("candidate_digest"), str)))):
                return None
            result[int(suffix)] = parsed
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None
    return result


def _has_session_receipt_record(root: Path, session_id: str, key: str) -> bool:
    store = Path(root) / "session-checks.sqlite3"
    if not store.is_file():
        return False
    try:
        with closing(sqlite3.connect(store.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            row = connection.execute(
                "SELECT 1 FROM checks WHERE platform=? AND session=? AND key=? LIMIT 1",
                (PLATFORM, session_id, key),
            ).fetchone()
        return row is not None
    except (sqlite3.Error, OSError):
        return False


def _mark_receipt_emitted(receipt_ctx: dict[str, Any], *, committed: bool = False) -> None:
    """Record `emitted` ONLY after `sys.stdout.write` + `sys.stdout.flush()` succeeds (AG-6)."""
    try:
        import session_check_cache

        root = receipt_ctx["root"]
        sid = receipt_ctx["session_id"]
        if not committed:
            _record_receipt_state(
                root, sid, receipt_ctx["delivery_key"], state="emitted", event=receipt_ctx["event"],
                receipt_digest=receipt_ctx["receipt_digest"], input_event_id=receipt_ctx.get("input_event_id"),
            )
        session_key = receipt_ctx.get("session_receipt_key")
        if session_key:
            session_check_cache.record_delivery(
                root,
                PLATFORM,
                sid,
                session_key,
                receipt_ctx["message"],
                create=bool(receipt_ctx.get("session_receipt_create")),
            )
        _audit_event(
            event=receipt_ctx["event"],
            status="receipt_emitted",
            session_id=sid,
            detail_fields={
                "delivery_key": receipt_ctx["delivery_key"],
                "receipt_digest": receipt_ctx["receipt_digest"],
                "input_event_id": receipt_ctx.get("input_event_id"),
            },
        )
    except Exception:
        return


def _receive_with_context(payload: dict, project: Path | None) -> tuple[str, dict[str, Any] | None]:
    import binding_validation
    import ledger_access
    import session_check_cache
    import session_identity
    import session_intent_analyzer_hook as hook
    import source_reference

    event = payload.get("hookEventName")
    sid = payload.get("conversationId")
    stopped = event == "Stop"

    # Only legacy project hooks accept a missing root ID before Stop.
    root_id = payload.get("rootConversationId", sid if project is not None and not stopped else None)
    if event not in ("SessionStart", "PreInvocation", "Stop") or not isinstance(sid, str) or root_id != sid:
        return "", None
    if not binding_validation.is_canonical_uuid(sid):
        return "", None

    # Pre-validate environment binding conflicts BEFORE any ledger or state write (ARCH-6).
    script = Path(__file__).resolve()
    managed = script.parts[-4:] == (".ghost-alice", "adapters", "bin", "intent.py")
    ghost = script.parents[2] if managed else None
    expected_root = ledger_access.managed_adapter_root(ghost, PLATFORM)
    conflicts = binding_validation.validate_binding_conflicts(
        os.environ,
        expected_home=ghost.parent if ghost else None,
        expected_ghost_root=ghost,
        expected_ledger_root=expected_root,
        expected_platform=PLATFORM,
    )
    if conflicts:
        _audit_event(
            event=event,
            status="binding_conflict",
            session_id=sid,
            detail_fields={"conflict_count": len(conflicts), "reason": conflicts[0]},
        )
        return "", None

    # Validate host-scoped session identity without adding conversationId globally to PAYLOAD_KEYS (F-07).
    if session_identity.bound_session(PLATFORM, payload, os.environ, extra_candidates=(sid,)) != sid:
        _audit_event(
            event=event,
            status="session_identity_conflict",
            session_id=sid,
            detail_fields={"reason": "bound_session_mismatch"},
        )
        return "", None

    if not _workspace_matches(payload, project):
        return "", None

    # Validate PreInvocation integer counters when present (WP-03, P0-1).
    invocation_num: int | None = None
    initial_num_steps: int | None = None
    if event == "PreInvocation":
        for field in ("invocationNum", "initialNumSteps"):
            if field in payload:
                val = payload[field]
                if not binding_validation.is_non_bool_int(val) or val < 0:
                    return "", None
        if "invocationNum" in payload:
            invocation_num = payload["invocationNum"]
        if "initialNumSteps" in payload:
            initial_num_steps = payload["initialNumSteps"]

    ledger = ledger_access.load_ledger()
    root = expected_root or ledger.default_root()
    if not root.is_absolute():
        return "", None

    # Cooperate with the 9-step ledger migration barrier and retired root checks (R6-01).
    try:
        ledger_access.require_writable_root(root)
    except ledger_access.MigrationBarrierActive:
        _audit_event(
            event=event,
            status="migration_barrier_active",
            session_id=sid,
            detail_fields={"reason": "migration_barrier_active"},
        )
        return "", None
    except ledger_access.RetiredLedgerRoot:
        _audit_event(
            event=event,
            status="retired_ledger_root",
            session_id=sid,
            detail_fields={"reason": "retired_ledger_root"},
        )
        return "", None

    if event == "SessionStart":
        # The first receipt can precede the transcript. Reject a conflicting locator.
        if (project is None and "transcriptPath" in payload
                and _transcript_path(payload["transcriptPath"], sid) is None):
            return "", None
        try:
            coordinates = ledger.session_coordinates(root, PLATFORM, sid)
            message = hook.session_receipt(coordinates)
        except (TypeError, ValueError, OSError):
            return "", None
        if session_check_cache.delivered(root, PLATFORM, sid, hook.SESSION_RECEIPT_KEY, message):
            return "", None
        receipt_digest = source_reference.text_digest(message)
        delivery_key = "session-start"
        if not _record_receipt_state(
            root,
            sid,
            delivery_key,
            state="pending",
            event=event,
            receipt_digest=receipt_digest,
            input_event_id=None,
        ):
            return "", None
        _audit_event(
            event=event,
            status="receipt_pending",
            session_id=sid,
            detail_fields={"delivery_key": delivery_key, "receipt_digest": receipt_digest},
        )
        return message, {
            "root": root,
            "session_id": sid,
            "delivery_key": delivery_key,
            "event": event,
            "receipt_digest": receipt_digest,
            "input_event_id": None,
            "message": message,
            "session_receipt_key": hook.SESSION_RECEIPT_KEY,
            "session_receipt_create": True,
        }

    prompt = payload.get("lastUserInput")
    transcript = _transcript_path(payload.get("transcriptPath"), sid)
    if not isinstance(prompt, str) or not prompt.strip() or transcript is None:
        return "", None

    coords = dict(root=root, platform=PLATFORM, session_id=sid)
    prefix = "antigravity:user:"

    if stopped:
        termination_reason = payload.get("terminationReason")
        fully_idle = payload.get("fullyIdle")
        continuation_active = payload.get("continuationActive")
        reason_label = (
            termination_reason
            if isinstance(termination_reason, str) and termination_reason.strip()
            else "MISSING"
        )

        # P0-2: USER_CANCELED or ERROR marks terminal turn disposition so next PreInvocation cannot mis-recover.
        if termination_reason in ("USER_CANCELED", "ERROR"):
            disposition = "CANCELED" if termination_reason == "USER_CANCELED" else "FAILED"
            cancel_step = _persist_turn_disposition_for_stop(
                root,
                ledger,
                coords,
                transcript,
                prompt,
                disposition=disposition,
                termination_reason=termination_reason,
            )
            if cancel_step is not None:
                _audit_event(
                    event=event,
                    status="turn_canceled" if disposition == "CANCELED" else "turn_failed",
                    session_id=sid,
                    detail_fields={
                        "turn_step": cancel_step,
                        "disposition": disposition,
                        "termination_reason": termination_reason,
                    },
                )
            return "", None

        # R6-02 / B-02: continuationActive=True persists UNRESOLVED — NEVER finalize AND NEVER blanket-cancel!
        if continuation_active is True or type(continuation_active) is not bool:
            unresolved_step = _persist_turn_disposition_for_stop(
                root,
                ledger,
                coords,
                transcript,
                prompt,
                disposition="UNRESOLVED",
                termination_reason=reason_label,
            )
            _audit_event(
                event=event,
                status="continuation_active_unresolved",
                session_id=sid,
                detail_fields={
                    "turn_step": unresolved_step,
                    "continuation_active": bool(continuation_active) if type(continuation_active) is bool else None,
                    "termination_reason": termination_reason if isinstance(termination_reason, str) else None,
                    "fully_idle": fully_idle if type(fully_idle) is bool else None,
                },
            )
            return "", None

        if termination_reason != "NO_TOOL_CALL" or fully_idle is not True:
            unresolved_step = _persist_turn_disposition_for_stop(
                root,
                ledger,
                coords,
                transcript,
                prompt,
                disposition="UNRESOLVED",
                termination_reason=reason_label,
            )
            _audit_event(
                event=event,
                status="stop_unresolved",
                session_id=sid,
                detail_fields={
                    "turn_step": unresolved_step,
                    "termination_reason": termination_reason if isinstance(termination_reason, str) else None,
                    "fully_idle": fully_idle if type(fully_idle) is bool else None,
                },
            )
            return "", None

    dispositions = read_turn_dispositions(root, sid)
    if dispositions is None:
        _audit_event(event=event, status="disposition_lookup_failed", session_id=sid)
        if stopped:
            return "", None
    scan = _scan_transcript_with_deadline(
        transcript,
        prompt,
        stopped,
        dispositions=dispositions,
        invocation_num=invocation_num,
        initial_num_steps=initial_num_steps,
    )
    if scan is None:
        if stopped:
            unresolved_step = _persist_turn_disposition_for_stop(
                root,
                ledger,
                coords,
                transcript,
                prompt,
                disposition="UNRESOLVED",
                termination_reason="TRANSCRIPT_INCOMPLETE",
            )
            _audit_event(
                event=event,
                status="transcript_incomplete_unresolved",
                session_id=sid,
                detail_fields={"turn_step": unresolved_step, "reason": "transcript_incomplete"},
            )
        return "", None

    step = scan.step
    completed = scan.completed if dispositions is not None else []
    if stopped and not any(user_step == step for user_step, _, _, _ in completed):
        unresolved_reason = "TRANSCRIPT_TRUNCATED" if scan.truncated_in_turn else "NO_FINAL_REPLY"
        _persist_turn_disposition_for_stop(
            root,
            ledger,
            coords,
            transcript,
            prompt,
            disposition="UNRESOLVED",
            termination_reason=unresolved_reason,
            step_hint=step,
        )
        _audit_event(
            event=event,
            status="transcript_truncated_unresolved" if scan.truncated_in_turn else "stop_no_final_reply_unresolved",
            session_id=sid,
            detail_fields={"turn_step": step, "truncated_in_turn": scan.truncated_in_turn},
        )
        return "", None

    reemit_existing_id: str | None = None
    observation: dict[str, Any] | None = None
    resolved_turn_input_id: str | None = None
    resolved_current_step = False
    with ledger.storage_transaction(root) as connection:
        events = ledger.read_session_events(**coords, transaction=connection)
        if stopped:
            latest = next((item for item in reversed(events) if item["event"] == "input-observed"), None)
            if latest is None or latest.get("link_key") != prefix + str(step):
                return "", None
            resolved_turn_input_id = latest.get("input_event_id")
            if not resolved_turn_input_id:
                return "", None
        else:
            # Serialize the identity check and intake, including recovery of an unemitted receipt.
            for item in reversed(events):
                if item["event"] == "input-observed":
                    key = item.get("link_key", "")
                    suffix = key[len(prefix):] if key.startswith(prefix) else ""
                    if not (suffix.isascii() and suffix.isdigit()):
                        return "", None
                    recorded_step = int(suffix)
                    if recorded_step > step:
                        return "", None
                    if recorded_step < step and dispositions:
                        state = dispositions.get(recorded_step, {}).get("disposition")
                        if state in ("UNRESOLVED", "CANCELED", "FAILED"):
                            _audit_event(
                                event=event,
                                status=("skipped_unresolved_turn_recovery" if state == "UNRESOLVED"
                                        else "skipped_canceled_turn_recovery"),
                                session_id=sid,
                                detail_fields={"turn_step": recorded_step, "disposition": state},
                            )
                    if recorded_step == step:
                        existing_id = item.get("input_event_id")
                        if not isinstance(existing_id, str) or not existing_id:
                            return "", None
                        state_status, prior_state = _read_receipt_delivery_state_checked(root, sid, existing_id)
                        if state_status == "error":
                            _audit_event(
                                event=event,
                                status="receipt_state_lookup_failed",
                                session_id=sid,
                                detail_fields={"input_event_id": existing_id},
                            )
                            return "", None
                        if state_status == "found":
                            if prior_state is None or prior_state.get("state") != "pending":
                                return "", None
                        # state_status == "absent" (crash window after record_turn before pending write)
                        # or state == "pending" (crash/pipe failure before stdout flush): recover below.
                        reemit_existing_id = existing_id
                    break
        if stopped:
            # A competing hook may have canceled the turn or identified a partial row during the wait.
            current = read_turn_dispositions(root, sid)
            if current is None or current.get(step) != dispositions.get(step):
                return "", None
            prior_disp = current.get(step, {})
            if (prior_disp.get("disposition") in _TERMINAL_DISPOSITIONS
                    or prior_disp.get("input_event_id") not in (None, resolved_turn_input_id)):
                return "", None
            _, text, reply_step, body = completed[0]
            resolved_current_step = ledger.record_host_reply(
                **coords,
                transaction=connection,
                link_key=prefix + str(step),
                prompt=text,
                turn_id=str(step),
                response_id="antigravity:reply:" + str(reply_step),
                text=body,
            )
        elif reemit_existing_id is None:
            observation = ledger.build_input_observation(platform=PLATFORM, session_id=sid, raw_input=prompt)
            ledger.record_turn(
                **coords,
                transaction=connection,
                raw_input=prompt,
                recording_path="hook",
                observation=observation,
                link_key=prefix + str(step),
            )

    if stopped:
        if resolved_current_step:
            _record_turn_disposition(
                root,
                sid,
                step,
                disposition="RESOLVED",
                termination_reason="NO_TOOL_CALL",
                input_event_id=resolved_turn_input_id,
            )
        return "", None

    if reemit_existing_id is not None:
        try:
            recorded_input = ledger.read_input_text(**coords, input_event_id=reemit_existing_id)
        except Exception:
            return "", None
        if not isinstance(recorded_input, dict) or recorded_input.get("text") != prompt:
            return "", None
        observation = {"input_event_id": reemit_existing_id}

    assert observation is not None
    # AG-6: prepare receipt and persist `pending` before stdout; `main()` marks `emitted` after flush.
    coordinates = ledger.session_coordinates(root, PLATFORM, sid)
    sess_receipt = hook.session_receipt(coordinates)
    if session_check_cache.delivered(root, PLATFORM, sid, hook.SESSION_RECEIPT_KEY, sess_receipt):
        return "", None

    update_session_receipt = _has_session_receipt_record(root, sid, hook.SESSION_RECEIPT_KEY)
    message = sess_receipt if update_session_receipt else hook.observation_receipt(coordinates, observation)
    input_event_id = observation["input_event_id"]
    receipt_digest = source_reference.text_digest(message)
    if not _record_receipt_state(
        root,
        sid,
        input_event_id,
        state="pending",
        event=event,
        receipt_digest=receipt_digest,
        input_event_id=input_event_id,
    ):
        return "", None
    _audit_event(
        event=event,
        status="receipt_pending",
        session_id=sid,
        detail_fields={
            "delivery_key": input_event_id,
            "receipt_digest": receipt_digest,
            "input_event_id": input_event_id,
        },
    )
    return message, {
        "root": root,
        "session_id": sid,
        "delivery_key": input_event_id,
        "event": event,
        "receipt_digest": receipt_digest,
        "input_event_id": input_event_id,
        "message": message,
        "session_receipt_key": hook.SESSION_RECEIPT_KEY if update_session_receipt else None,
        "session_receipt_create": False,
    }


def receive(payload: dict, project: Path | None) -> str:
    message, _ = _receive_with_context(payload, project)
    return message


def _emit_pending(ctx: dict[str, Any], result: dict) -> None:
    """Serialize overlapping project/global deliveries. A failed flush rolls back to pending."""
    import session_check_cache

    sid = ctx["session_id"]
    identity = (PLATFORM, sid, RECEIPT_DELIVERY_PREFIX + ctx["delivery_key"])
    output_started = False
    try:
        with closing(session_check_cache._connect(ctx["root"], create=False)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM checks WHERE platform=? AND session=? AND key=?", identity).fetchone()
            pending = json.loads(row[0]) if row else {}
            if (not isinstance(pending, dict) or pending.get("state") != "pending"
                    or pending.get("delivery_key") != ctx["delivery_key"]
                    or pending.get("receipt_digest") != ctx["receipt_digest"]
                    or pending.get("input_event_id") != ctx.get("input_event_id")):
                raise ValueError("Receipt no longer pending")
            pending["state"] = "emitted"
            now = _utc_iso_now()
            db.execute("UPDATE checks SET value=?, checked_at=? WHERE platform=? AND session=? AND key=?",
                       (json.dumps(pending, sort_keys=True), now, *identity))
            db.execute("INSERT INTO check_events VALUES (?,?,?,?,?)", (*identity, "emitted", now))
            output_started = True
            sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
            sys.stdout.flush()
            db.commit()
    except (sqlite3.Error, ValueError, TypeError, OSError) as error:
        if output_started:
            if isinstance(error, OSError):
                raise
            _audit_event(event=ctx["event"], status="receipt_commit_unconfirmed", session_id=sid)
        else:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        return
    _mark_receipt_emitted(ctx, committed=True)


def main() -> None:
    folder = Path(__file__).resolve().parent
    result: dict[str, Any] = {}
    receipt_ctx: dict[str, Any] | None = None
    try:
        _bootstrap_shared_path(__file__)
        payload = json.load(sys.stdin.buffer)
        args = sys.argv[1:]
        if isinstance(payload, dict) and args in ([], ["--global"]):
            project = None if args else folder.parent.parent
            message, receipt_ctx = _receive_with_context(payload, project)
            if message:
                result["injectSteps"] = [{"systemMessage": {"systemMessage": message}}]
    except Exception as error:
        # Neither expose the payload in a traceback nor interrupt the host.
        print("Ghost-ALICE intent hook:", type(error).__name__, file=sys.stderr)
        receipt_ctx = None
    if receipt_ctx is not None:
        _emit_pending(receipt_ctx, result)
    else:
        sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
