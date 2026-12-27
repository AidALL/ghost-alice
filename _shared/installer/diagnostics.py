"""`--status` and `--doctor`: read-only 4-host inspection of an installation.

Doctor no longer resumes an interrupted addon uninstall: it reports the leftover marker, and the next
install or uninstall command resumes the removal. Both commands report the
install record and how the installed targets differ from it; the record does
not change their result. Antigravity 1A plugin verification and Aside profile/login
inspection are strictly read-only and never mutate `~/.gemini/config/config.json`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path, PurePath
import sys
from typing import TYPE_CHECKING, Any

import content_digest
import installed_payload
from installer_assets import is_link_or_reparse_point
from installer import (
    adapter_inventory,
    adapter_platform,
    aside_login,
    aside_participant,
    gateway_participant,
    hosts,
    locations,
    record_move,
    report,
    runner,
    source,
)
from installer.adapter_model import BASE, HOOKS, MANIFEST, READER

if TYPE_CHECKING:
    from installer.cli import Context

_GREEN, _YELLOW, _RED, _RESET = "\033[0;32m", "\033[0;33m", "\033[0;31m", "\033[0m"


def _mark(symbol: str, color: str) -> str:
    return f"{color}{symbol}{_RESET}" if report.colors_enabled() else symbol


def print_target_status(label: str, install_path: Path, indent: str = "  ") -> None:
    """`●` link with its target, `■` copied, `○` not installed."""
    path = Path(install_path)
    if path.is_symlink():
        try:
            target = os.readlink(path)
        except OSError:
            target = "?"
        report.emit(f"{indent}{_mark('●', _GREEN)} {label}  →  {target}")
    elif path.is_dir():
        report.emit(f"{indent}{_mark('■', _YELLOW)} {label}  (copied)")
    else:
        report.emit(f"{indent}{_mark('○', _RED)} {label}  (not installed)")


def _load_antigravity_plugin_module():
    repo = str(runner.REPO_ROOT)
    if repo not in sys.path:
        sys.path.insert(0, repo)
    try:
        from platforms.antigravity import plugin as ag_plugin  # type: ignore[import-not-found]
        return ag_plugin
    except ImportError:
        return None


def inspect_antigravity_host(home: Path | None = None, *, check_agy: bool = False) -> dict[str, Any]:
    """Read-only Antigravity 1A plugin 6-stage & 5-state summary without mutating config.json."""
    base_home = locations.home() if home is None else Path(home)
    ag_plugin = _load_antigravity_plugin_module()
    if ag_plugin is not None and callable(getattr(ag_plugin, "validate_plugin", None)):
        plugin_report = ag_plugin.validate_plugin(base_home, check_agy=check_agy)
    else:
        plugin_root = locations.antigravity_plugin_dir(base_home)
        req = (
            plugin_root / "plugin.json",
            plugin_root / "skills" / "ghost-alice" / "SKILL.md",
            plugin_root / "rules" / "ghost-alice.md",
            plugin_root / "hooks.json",
        )
        missing = [str(p.relative_to(base_home).as_posix()) for p in req if not os.path.lexists(p)]
        plugin_report = {
            "plugin_name": "ghost-alice",
            "plugin_root": str(plugin_root),
            "files_present": not missing,
            "missing_files": missing,
            "structure_valid": False,
            "structure_errors": ["validator_unavailable", *(f"missing:{rel}" for rel in missing)],
            "config_registered": "unknown",
            "user_enabled": "unknown",
            "surface_loaded": "unknown",
            "hook_executed": "unknown",
            "agy_cli": "skipped",
        }

    legacy_hooks_present = (base_home / HOOKS).is_file()
    if plugin_report["files_present"] and plugin_report["structure_valid"]:
        installed = "verified"
    elif plugin_report["files_present"] or legacy_hooks_present:
        installed = "partial"
    else:
        installed = "missing"

    if plugin_report["config_registered"] == "registered" and plugin_report["user_enabled"] == "enabled":
        configured = "verified"
    elif plugin_report["files_present"] or legacy_hooks_present:
        configured = "partial"
    else:
        configured = "missing"

    return {
        "host": "antigravity",
        "installed": installed,
        "configured": configured,
        "runtime_started": "not_applicable",
        "host_adopted": plugin_report.get("surface_loaded", "unknown"),
        "recording_verified": plugin_report.get("hook_executed", "unknown"),
        "plugin": plugin_report,
        "legacy_hooks_present": legacy_hooks_present,
    }


def inspect_aside_host(
    home: Path | None = None,
    *,
    platform: str | None = None,
    watcher_effects: aside_participant.AsideWatcherEffects | None = None,
    check_schema: bool = False,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> dict[str, Any]:
    """Read-only Aside profile/login health and 5-state summary using live process observation."""
    base_home = locations.home() if home is None else Path(home)
    ghost = base_home / ".ghost-alice"
    plat = sys.platform if platform is None else platform
    discovered = sorted(p.split(":", 1)[1] for p in adapter_inventory.discover(base_home) if p.startswith("aside:"))
    manifest_file = base_home / MANIFEST

    manifest: dict[str, Any] | None = None
    manifest_error = ""
    try:
        raw = adapter_inventory.read_external_local(manifest_file, ghost)
        if raw is not None:
            manifest = adapter_inventory.load_manifest(
                raw, base_home, platform=plat, env=env, known_folder_fn=known_folder_fn
            )
    except (OSError, ValueError) as exc:
        manifest_error = str(exc)

    if manifest_error:
        return {
            "host": "aside",
            "installed": "error",
            "configured": "error",
            "runtime_started": "unknown",
            "host_adopted": "unknown",
            "recording_verified": "unknown",
            "discovered_profiles": tuple(discovered),
            "managed_profiles": (),
            "login_profiles": (),
            "schema_valid": False if check_schema else None,
            "schema_errors": (manifest_error,) if check_schema else (),
            "detail": manifest_error,
        }

    managed_profiles = sorted(
        p.split(":", 1)[1] for p in (manifest or {}).get("profiles", ()) if isinstance(p, str) and p.startswith("aside:")
    )
    login_map = dict((manifest or {}).get("login", {}))
    login_roots = dict((manifest or {}).get("login_roots", {}))

    if not managed_profiles:
        return {
            "host": "aside",
            "installed": "missing",
            "configured": "missing",
            "runtime_started": "not_applicable",
            "host_adopted": "unknown",
            "recording_verified": "unknown",
            "discovered_profiles": tuple(discovered),
            "managed_profiles": (),
            "login_profiles": (),
            "schema_valid": None,
            "schema_errors": (),
            "detail": "",
        }

    py_map = (manifest or {}).get("python_executables")
    manifest_python = (
        py_map.get("aside", (manifest or {}).get("python_executable"))
        if isinstance(py_map, Mapping)
        else (manifest or {}).get("python_executable")
    )
    schema_python = manifest_python if isinstance(manifest_python, str) and manifest_python else None
    effects = (
        aside_participant.DefaultAsideWatcherEffects(registered_python=schema_python)
        if watcher_effects is None
        else watcher_effects
    )
    script = base_home / READER
    missing_files: list[str] = []
    missing_logins: list[str] = []
    running_profiles: list[str] = []
    observe_errors: list[str] = []
    schema_errors: list[str] = []
    for number in managed_profiles:
        profile_py = py_map.get(f"aside:{number}") if isinstance(py_map, Mapping) else None
        effective_py = profile_py if isinstance(profile_py, str) and profile_py else schema_python
        for rel_file in (f".aside/u/{number}/skills/ghost-alice/SKILL.md", f".aside/u/{number}/AGENTS.md"):
            try:
                present = adapter_inventory.read_local(base_home / rel_file, base_home) is not None
            except (OSError, ValueError):
                present = False
            if not present:
                missing_files.append(rel_file)
        entry = login_roots.get(number)
        if isinstance(entry, Mapping) and "root_path" in entry and "rel_path" in entry:
            login_root = Path(entry["root_path"])
            login_path = login_root / entry["rel_path"]
        else:
            _, login_dir = aside_login.resolve_login_root(
                base_home, platform=plat, env=env, known_folder_fn=known_folder_fn
            )
            login_root = Path(login_dir)
            login_path = login_root / aside_login.expected_filename(number, platform=plat)
        try:
            login_present = adapter_inventory.read_external_local(login_path, login_root) is not None
        except (OSError, ValueError):
            login_present = False
        if not login_present:
            missing_logins.append(str(login_path))
        lifetime = base_home / BASE / f"aside-{number}.enabled"
        token = login_map.get(number, "")
        try:
            live = bool(effects.observe_running(number, lifetime, token, script))
        except (aside_participant.AsideParticipantError, OSError, ValueError) as exc:
            observe_errors.append(f"aside:{number} observation unavailable ({exc})")
        else:
            if live:
                try:
                    raw_lifetime = adapter_inventory.read_local(lifetime, base_home)
                    token_ok = (
                        bool(token)
                        and raw_lifetime is not None
                        and raw_lifetime.decode("utf-8").rstrip("\r\n") == token
                    )
                except (OSError, ValueError, UnicodeDecodeError):
                    token_ok = False
                if token_ok:
                    running_profiles.append(number)
                else:
                    observe_errors.append(f"aside:{number} running without matching lifetime token")
        if check_schema:
            try:
                if adapter_inventory.read_local(script, base_home) is None:
                    raise ValueError(f"Aside reader is missing or not a regular file: {script}")
                adapter_platform.check_profile(base_home, number, python_executable=effective_py)
            except (OSError, ValueError) as exc:
                schema_errors.append(f"aside:{number} schema check failed: {exc}")

    installed = "verified" if not missing_files else "partial"
    configured = "verified" if not missing_files and not missing_logins and set(managed_profiles) <= set(login_map) else "partial"
    if observe_errors:
        runtime_started = "unknown"
    elif len(running_profiles) == len(managed_profiles):
        runtime_started = "verified"
    else:
        runtime_started = "not_running"
    detail_parts = []
    if missing_files:
        detail_parts.append("missing files: " + ", ".join(missing_files))
    if missing_logins:
        detail_parts.append("missing login items: " + ", ".join(missing_logins))
    if observe_errors:
        detail_parts.append("watcher state: " + ", ".join(observe_errors))
    if schema_errors:
        detail_parts.append("schema: " + ", ".join(schema_errors))

    return {
        "host": "aside",
        "installed": installed,
        "configured": configured,
        "runtime_started": runtime_started,
        "host_adopted": "unknown",
        "recording_verified": "unknown",
        "discovered_profiles": tuple(discovered),
        "managed_profiles": tuple(managed_profiles),
        "login_profiles": tuple(sorted(login_map)),
        "schema_valid": (not schema_errors) if check_schema else None,
        "schema_errors": tuple(schema_errors),
        "detail": "; ".join(detail_parts),
    }


def inspect_native_host(host: str, home: Path | None = None) -> dict[str, Any]:
    """Read-only 5-state summary for a native-hook host (`claude` or `codex`)."""
    base_home = locations.home() if home is None else Path(home)
    ghost = base_home / ".ghost-alice"
    host_dir = base_home / (".claude" if host == "claude" else ".codex")
    hook_file = host_dir / ("settings.json" if host == "claude" else "hooks.json")
    rule_file = host_dir / ("CLAUDE.md" if host == "claude" else "AGENTS.md")
    state_file = ghost / "install-state" / f"{host}.json"

    installed = "missing"
    try:
        record = installed_payload.read(ghost)
    except installed_payload.RecordError:
        record = None
        installed = "error"
    if record is not None:
        has_targets = any(
            isinstance(entry, dict) and host in (entry.get("used_by") or [])
            for entry in record.get("targets", {}).values()
        )
        if has_targets:
            installed = "verified"
    elif installed != "error" and state_file.is_file():
        installed = "partial"

    configured = "verified" if hook_file.is_file() and rule_file.is_file() else (
        "partial" if hook_file.is_file() or rule_file.is_file() else "missing"
    )

    runtime_started = "not_applicable"
    if host == "codex" and isinstance((record or {}).get("service"), dict):
        seen = gateway_participant.loaded_service()
        if seen.state == "loaded" and seen.pid is not None:
            runtime_started = "verified"
        elif seen.state == "absent":
            runtime_started = "not_running"
        else:
            runtime_started = "unknown"

    return {
        "host": host,
        "installed": installed,
        "configured": configured,
        "runtime_started": runtime_started,
        "host_adopted": "unknown",
        "recording_verified": "unknown",
    }


def inspect_all_hosts(home: Path | None = None, *, check_agy: bool = False) -> dict[str, dict[str, Any]]:
    """Return symmetric read-only 5-state summaries for all 4 equal hosts."""
    return {
        "claude": inspect_native_host("claude", home),
        "codex": inspect_native_host("codex", home),
        "antigravity": inspect_antigravity_host(home, check_agy=check_agy),
        "aside": inspect_aside_host(home),
    }


def format_five_state_line(summary: Mapping[str, Any]) -> str:
    return (
        f"Five-state summary ({summary['host']}): "
        f"installed={summary['installed']}, "
        f"configured={summary['configured']}, "
        f"runtime_started={summary['runtime_started']}, "
        f"host_adopted={summary['host_adopted']}, "
        f"recording_verified={summary['recording_verified']}"
    )


def run_install_doctor(ctx: "Context", mode: str, skills_dir: Path) -> int:
    """`install_doctor.py` with the platform's hook config, global rule and every
    core target; `--strict` in doctor mode."""
    from installer import selection

    skills_dir = Path(skills_dir)
    ghost = locations.record_root()
    args = ["--platform", ctx.platform, "--repo-root", str(source.resolve_source().root),
            "--encoding-root", str(runner.REPO_ROOT), "--encoding-root", str(skills_dir),
            "--ghost-alice-root", str(ghost),
            "--install-state-manifest", str(locations.install_state_path(ctx.platform)),
            "--runtime-shared", str(locations.runtime_shared_dir()), "--skills-root", str(skills_dir)]
    if mode == "doctor":
        args.append("--strict")
    if ctx.platform == "codex":
        codex_home = locations.codex_home()
        args.extend(["--hook-config", str(codex_home / "hooks.json"),
                     "--global-rule", "codex-bootstrap", str(codex_home / "AGENTS.md"),
                     hosts.CODEX_BOOTSTRAP_MARKER, hosts.CODEX_MANAGED_BLOCK_BEGIN, hosts.CODEX_MANAGED_BLOCK_END])
    elif ctx.platform == "claude":
        claude_home = locations.claude_home()
        args.extend(["--hook-config", str(claude_home / "settings.json"),
                     "--global-rule", "claude-bootstrap", str(claude_home / "CLAUDE.md"),
                     hosts.CLAUDE_BOOTSTRAP_MARKER, hosts.CLAUDE_MANAGED_BLOCK_BEGIN, hosts.CLAUDE_MANAGED_BLOCK_END])
    if (runner.REPO_ROOT / "_shared").is_dir():
        args.extend(["--target", "_shared", str(skills_dir / "_shared")])
    for skill in selection.ALL_SKILLS:
        for target in selection.expand_skill_targets(skill):
            args.extend(["--target", target.name, str(skills_dir / target.name)])
    report.emit("")
    report.info("Running installer doctor diagnostics...")
    return runner.run_tool("_shared/install_doctor.py", *args).returncode


def _names(label: str, names: list[str], limit: int = 3) -> str:
    shown = ", ".join(names[:limit])
    more = f" +{len(names) - limit} more" if len(names) > limit else ""
    return f"{label} {shown}{more}"


def report_install_record(ctx: "Context") -> None:
    """One summary line for this platform's targets in the install record, then one line per target
    that differs from it. Targets without a baseline are counted, not compared, and a match is
    reported only for the targets that were compared. Read-only."""
    root = locations.record_root()
    record_path = installed_payload.read_path(root)
    try:
        record = installed_payload.read(root)
    except installed_payload.RecordError as exc:
        report.warn(f"Install record unreadable ({record_path}): {exc}")
        return
    if record is None:
        report.info(f"Install record: none yet; the next install writes {installed_payload.path(root)}")
        return
    entries = {dest: entry for dest, entry in sorted(record.get("targets", {}).items())
               if isinstance(entry, dict) and ctx.platform in (entry.get("used_by") or [])}
    modes = [entry.get("mode") for entry in entries.values()]
    baselines = [entry.get("baseline") for entry in entries.values()]
    last = (record.get("last_transaction") or {}).get("id") or "none"
    report.info(f"Install record ({record_path}): {len(entries)} {ctx.platform} targets (link {modes.count('link')}, "
                f"copy {modes.count('copy')}; baseline recorded {baselines.count('recorded')}, migrated "
                f"{baselines.count('migrated')}, unknown {baselines.count('unknown')}); last publish {last}")
    differing = compared = unknown = 0
    for dest, entry in entries.items():
        if entry.get("baseline") == "unknown":
            unknown += 1
            continue
        compared += 1
        try:
            diff = content_digest.compare(entry, Path(dest))
        except OSError as exc:
            differing += 1
            report.warn(f"Install record comparison failed for {dest}: {exc}")
            continue
        if diff["link_target_differs"]:
            details = "link target differs"
        else:
            details = "; ".join(_names(label, diff[label]) for label in ("missing", "changed", "extra") if diff[label])
        if details:
            differing += 1
            report.warn(f"Differs from the install record: {dest} ({details})")
    if unknown:
        report.info(f"Not compared, no baseline in the install record: {report.count_label(unknown, 'target', 'targets')}")
    if differing or not compared:
        return
    if unknown:
        report.ok(f"Compared targets match the install record: {report.count_label(compared, 'target', 'targets')}")
    else:
        report.ok("Installed targets match the install record")


def report_record_cleanup() -> int:
    """Report remaining sources in completed journals without judging or executing cleanup."""
    import install_transaction

    ghost = locations.record_root()
    root = install_transaction.rollbacks_root(ghost)
    try:
        if is_link_or_reparse_point(root):
            raise ValueError('Journal root is a linked path')
        if not root.exists():
            return 0
        folders = sorted(root.iterdir())
    except (OSError, ValueError) as exc:
        report.warn(report.message('move_cleanup_journal_unreadable', journal_path=root, cause=exc))
        return 1
    rc = 0
    for folder in folders:
        journal_path = folder / install_transaction.JOURNAL_FILENAME
        try:
            if not install_transaction.is_journal_candidate(folder):
                continue
            journal = install_transaction.Journal.load(ghost, folder.name)
            if journal.phase != 'done' or 'source_cleanup' not in journal.data:
                continue
            removal = journal.data['source_cleanup']
            if (not isinstance(removal, dict) or not isinstance(removal.get('baseline'), dict)
                    or any(not isinstance(removal.get(key), str) or not Path(removal[key]).is_absolute()
                           for key in ('path', 'destination'))):
                raise ValueError('Completed journal has an invalid source cleanup record')
            try:
                Path(removal['path']).lstat()
            except FileNotFoundError:
                continue
        except (OSError, ValueError, install_transaction.InstallTransactionError) as exc:
            report.warn(report.message('move_cleanup_journal_unreadable', journal_path=journal_path, cause=exc))
            rc = 1
            continue
        report.warn(report.message('move_cleanup_pending', current_path=removal['path'],
                                   new_path=removal['destination'], journal_path=journal_path))
        rc = 1
    return rc


def _emit_antigravity_report(summary: Mapping[str, Any], *, strict: bool) -> int:
    plugin = summary["plugin"]
    report.emit(f"Antigravity 1A plugin ({plugin['plugin_root']}):")
    report.info(
        "Plugin 6-stage check: "
        f"files_present={plugin['files_present']}, "
        f"structure_valid={plugin['structure_valid']}, "
        f"config_registered={plugin['config_registered']}, "
        f"user_enabled={plugin['user_enabled']}, "
        f"surface_loaded={plugin['surface_loaded']}, "
        f"hook_executed={plugin['hook_executed']}"
    )
    for err in plugin.get("structure_errors", ()):
        report.warn(f"Antigravity plugin structure issue: {err}")
    report.info(format_five_state_line(summary))
    if strict and not (plugin["files_present"] and plugin["structure_valid"]):
        return 1
    return 0


def _emit_aside_report(summary: Mapping[str, Any], *, strict: bool) -> int:
    report.emit(f"Aside adapter status ({locations.aside_root()}):")
    report.info(
        f"Aside profiles: discovered={', '.join(summary['discovered_profiles']) or 'none'}; "
        f"managed={', '.join(summary['managed_profiles']) or 'none'}; "
        f"login={', '.join(summary['login_profiles']) or 'off'}"
    )
    if summary.get("detail"):
        report.warn(f"Aside health detail: {summary['detail']}")
    report.info(format_five_state_line(summary))
    if strict and (
        summary["installed"] in ("error", "partial", "missing")
        or summary["configured"] in ("error", "partial")
        or summary.get("schema_valid") is False
    ):
        return 1
    return 0


def check_status(ctx: "Context") -> int:
    """Target listing, doctor in status mode, hook status (symmetric across all 4 hosts)."""
    if ctx.platform == "antigravity":
        summary = inspect_antigravity_host(check_agy=False)
        rc = _emit_antigravity_report(summary, strict=False)
        report_record_cleanup()
        return rc
    if ctx.platform == "aside":
        summary = inspect_aside_host()
        rc = _emit_aside_report(summary, strict=False)
        report_record_cleanup()
        return rc

    from installer import selection

    skills_dir = Path(ctx.skills_dir)
    report.emit(f"Install status ({skills_dir}):")
    report.emit("")
    print_target_status("_shared", skills_dir / "_shared")
    for skill in selection.ALL_SKILLS:
        targets = selection.expand_skill_targets(skill)
        if not targets:
            report.emit(f"  {_mark('○', _RED)} {skill}  (source missing)")
            continue
        if targets[0].name == skill and len(targets) == 1:
            print_target_status(skill, skills_dir / skill)
            continue
        report.emit(f"  {skill} (family)")
        for target in targets:
            print_target_status(target.name, skills_dir / target.name, "    ")
    report_install_record(ctx)
    report_record_cleanup()
    run_install_doctor(ctx, "status", skills_dir)
    report.info(format_five_state_line(inspect_native_host(ctx.platform)))
    return 1 if hosts.install_hooks(ctx, "status", ctx.platform).legacy_status == 'error' else 0


def run_doctor(ctx: "Context") -> int:
    """Pending cleanup and `.removing` markers → rc 1; then strict doctor and hook status, without resuming."""
    if ctx.platform == "antigravity":
        report.emit(f"Installer doctor ({locations.antigravity_plugin_dir()}):")
        rc = report_record_cleanup()
        observed = record_move.read_locations()
        for root, value in (observed.roots if observed is not None else {}).items():
            if value['state'] in ('fixed', 'retired'):
                continue
            key = ('move_location_unconfirmed' if value['state'] == 'unconfirmed' else
                   'move_doctor' if value['state'] == 'source-bound' else 'move_relation_unknown')
            report.emit(report.message(key, current_path=root, entry_command=locations.management_command()))
        summary = inspect_antigravity_host(check_agy=True)
        if _emit_antigravity_report(summary, strict=True) != 0:
            rc = 1
        return rc

    if ctx.platform == "aside":
        report.emit(f"Installer doctor ({locations.aside_root()}):")
        rc = report_record_cleanup()
        observed = record_move.read_locations()
        for root, value in (observed.roots if observed is not None else {}).items():
            if value['state'] in ('fixed', 'retired'):
                continue
            key = ('move_location_unconfirmed' if value['state'] == 'unconfirmed' else
                   'move_doctor' if value['state'] == 'source-bound' else 'move_relation_unknown')
            report.emit(report.message(key, current_path=root, entry_command=locations.management_command()))
        summary = inspect_aside_host(check_schema=True)
        if _emit_aside_report(summary, strict=True) != 0:
            rc = 1
        return rc

    skills_dir = Path(ctx.skills_dir)
    report.emit(f"Installer doctor ({skills_dir}):")
    report_install_record(ctx)
    rc = report_record_cleanup()
    observed = record_move.read_locations()
    for root, value in (observed.roots if observed is not None else {}).items():
        if value['state'] in ('fixed', 'retired'):
            continue
        key = ('move_location_unconfirmed' if value['state'] == 'unconfirmed' else
               'move_doctor' if value['state'] == 'source-bound' else 'move_relation_unknown')
        report.emit(report.message(key,
                                   current_path=root, entry_command=locations.management_command()))
    addons_dir = locations.addons_dir(ctx.platform)
    if addons_dir.is_dir() and any(addons_dir.glob("*.json.removing")):
        report.warn("A pending addon uninstall could not complete (the human user must review the kept items); see .removing markers "
                    "under ~/.ghost-alice/addons")
        rc = 1
    doctor_rc = run_install_doctor(ctx, "doctor", skills_dir)
    if doctor_rc != 0:
        rc = doctor_rc
    report.info(format_five_state_line(inspect_native_host(ctx.platform)))
    if hosts.install_hooks(ctx, "status", ctx.platform).legacy_status == 'error':
        rc = 1
    return rc
