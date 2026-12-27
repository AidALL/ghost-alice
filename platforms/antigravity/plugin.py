"""Render and validate the global Antigravity 1A plugin without mutating user config.json.

Dependencies: Python 3.11+ standard library, `platforms.antigravity.project`, and
shared `hook_definitions`. Contains zero regular expressions and imports no installer modules.
"""
from __future__ import annotations

import json
import ntpath
import os
from pathlib import Path, PurePath
import posixpath
import shlex
import shutil
import stat
import subprocess
import sys
from typing import Any

from . import project

PLUGIN_NAME = "ghost-alice"
PLUGIN_REL_ROOT = ".gemini/config/plugins/ghost-alice"
PLUGIN_HOOK_EVENTS = ("SessionStart", "PreInvocation", "Stop")

_PLUGIN_MANIFEST_REL = f"{PLUGIN_REL_ROOT}/plugin.json"
_PLUGIN_SKILL_REL = f"{PLUGIN_REL_ROOT}/skills/ghost-alice/SKILL.md"
_PLUGIN_RULE_REL = f"{PLUGIN_REL_ROOT}/rules/ghost-alice.md"
_PLUGIN_HOOKS_REL = f"{PLUGIN_REL_ROOT}/hooks.json"
REQUIRED_PLUGIN_FILES = (
    _PLUGIN_MANIFEST_REL,
    _PLUGIN_SKILL_REL,
    _PLUGIN_RULE_REL,
    _PLUGIN_HOOKS_REL,
)

_SHELL_LAUNCHERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _hook_definitions():
    return project._hook_definitions()


def _has_line_or_nul(value: str) -> bool:
    return "\x00" in value or "\r" in value or "\n" in value


def _display_path(home: PurePath, target: PurePath) -> str:
    try:
        rel = target.relative_to(home)
    except ValueError:
        try:
            if isinstance(home, Path) and isinstance(target, Path):
                rel = target.resolve().relative_to(home.resolve())
            else:
                return str(target)
        except (OSError, ValueError):
            return str(target)
    return "~/" + rel.as_posix()


def render_plugin_files(
    home: Path | PurePath,
    *,
    intent_script: Path | PurePath,
    common_governance_path: Path | PurePath,
    version: str,
    python_executable: str | Path | PurePath | None = None,
    platform: str | None = None,
) -> dict[str, bytes]:
    """Render the home-relative POSIX file map for the Antigravity 1A global plugin."""
    if not isinstance(version, str) or not version.strip() or _has_line_or_nul(version):
        raise ValueError(f"Plugin version must be a non-empty single-line string: {version!r}")
    home_path = home if isinstance(home, PurePath) else Path(home)
    intent_path = intent_script if isinstance(intent_script, PurePath) else Path(intent_script)
    gov_path = common_governance_path if isinstance(common_governance_path, PurePath) else Path(common_governance_path)
    if _has_line_or_nul(str(gov_path)):
        raise ValueError("common_governance_path must not contain NUL or newline characters")

    gov_ref = _display_path(home_path, gov_path)
    skills_ref = _display_path(home_path, gov_path.parent / "skills")

    manifest = {
        "name": PLUGIN_NAME,
        "version": version.strip(),
        "description": "Ghost-ALICE global governance contract pointer, skills pointer, and lifecycle hooks for Antigravity.",
    }

    skill_md = (
        "---\n"
        f"name: {PLUGIN_NAME}\n"
        "description: Locate the Ghost-ALICE common contract and Core skills for Antigravity.\n"
        "---\n\n"
        "Use this skill only when the active host is Antigravity.\n\n"
        f"- Read the installed Ghost-ALICE common contract at `{gov_ref}`.\n"
        f"- Load required Core skills from `{skills_ref}/<name>/SKILL.md` when host skill discovery does not surface them.\n"
        "- Antigravity delivers `[session-intent-receipt]` metadata through hook `injectSteps`; `PreInvocation` may fire more than once in one turn, and `Stop` signals the end of an execution loop.\n"
    )

    rule_md = (
        "---\n"
        "trigger: always_on\n"
        "description: Locate the Ghost-ALICE common contract and Core skills for Antigravity.\n"
        "---\n\n"
        "# Ghost-ALICE for Antigravity\n\n"
        "Apply this rule only when the active host is Antigravity.\n\n"
        f"- Read the installed Ghost-ALICE common contract at `{gov_ref}`.\n"
        f"- Resolve required Core skills from `{skills_ref}/<name>/SKILL.md`.\n"
        "- Keep workspace and user rules outside this file intact; Antigravity hooks deliver `[session-intent-receipt]` metadata through `injectSteps`.\n"
    )

    os_name = None if platform is None else ("nt" if platform == "win32" else "posix")
    handler_entry = project.handler(
        intent_path,
        python_executable=python_executable,
        extra_args=("--global",),
        os_name=os_name,
    )
    hooks_doc = {
        PLUGIN_NAME: {
            event: [dict(handler_entry)]
            for event in PLUGIN_HOOK_EVENTS
        }
    }

    return {
        _PLUGIN_MANIFEST_REL: (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        _PLUGIN_SKILL_REL: skill_md.encode("utf-8"),
        _PLUGIN_RULE_REL: rule_md.encode("utf-8"),
        _PLUGIN_HOOKS_REL: (json.dumps(hooks_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    }


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)


def _is_regular_non_symlink(home: Path, rel_posix: str) -> tuple[bool, str | None]:
    current = home
    parts = rel_posix.split("/")
    for idx, part in enumerate(parts):
        current = current / part
        if not os.path.lexists(current):
            return False, f"missing:{rel_posix}"
        if _is_reparse_or_symlink(current):
            return False, f"symlink_or_reparse:{'/'.join(parts[:idx + 1])}"
        try:
            info = current.lstat()
        except OSError as exc:
            return False, f"stat_error:{rel_posix}:{type(exc).__name__}"
        if idx < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                return False, f"not_directory:{'/'.join(parts[:idx + 1])}"
        else:
            if not stat.S_ISREG(info.st_mode):
                return False, f"not_regular_file:{rel_posix}"
    return True, None


def _parse_frontmatter(text: str) -> dict[str, str] | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if ":" in line:
            key, _, val = line.partition(":")
            fields[key.strip()] = val.strip()
    return None


def _tokenize_hook_command(command: str) -> list[str] | None:
    if not isinstance(command, str) or not command.strip() or _has_line_or_nul(command):
        return None
    hd = _hook_definitions()
    if hd._looks_like_windows_command(command):
        return hd._split_windows_command(command)
    try:
        tokens = shlex.split(command, comments=False)
    except ValueError:
        return None
    return tokens


def _path_basename(raw: str) -> str:
    if len(raw) >= 3 and raw[0].isascii() and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("/", "\\"):
        return ntpath.basename(raw)
    if raw.startswith("\\\\"):
        return ntpath.basename(raw)
    return posixpath.basename(raw)


def _validate_hook_command(command: object, event: str, errors: list[str]) -> None:
    if not isinstance(command, str) or not command.strip():
        errors.append(f"hooks:{event}:missing_command")
        return
    tokens = _tokenize_hook_command(command)
    if not tokens or len(tokens) < 7:
        errors.append(f"hooks:{event}:invalid_command_tokens")
        return
    hd = _hook_definitions()
    exe = tokens[0]
    exe_base = _path_basename(exe).lower()
    if exe_base in _SHELL_LAUNCHERS:
        errors.append(f"hooks:{event}:forbidden_shell_launcher:{exe_base}")
        return
    if not hd.is_absolute_path(exe) or not hd.is_python_executable_name(_path_basename(exe)):
        errors.append(f"hooks:{event}:invalid_python_executable")
        return
    if tuple(tokens[1:5]) != hd.ISOLATED_PYTHON_FLAGS:
        errors.append(f"hooks:{event}:missing_isolated_utf8_flags")
        return
    script_arg = tokens[5]
    if not hd.is_absolute_path(script_arg) or _path_basename(script_arg) != "intent.py":
        errors.append(f"hooks:{event}:invalid_intent_script")
        return
    if tokens[6:] != ["--global"]:
        errors.append(f"hooks:{event}:missing_global_flag")


def _inspect_user_config_readonly(home: Path) -> tuple[str, str]:
    """Strictly read-only inspection of `~/.gemini/config/config.json` (W-REQ-4)."""
    config_path = home / ".gemini" / "config" / "config.json"
    if not os.path.lexists(config_path):
        return "config_missing", "unknown"
    if _is_reparse_or_symlink(config_path):
        return "config_unreadable", "unknown"
    try:
        info = config_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return "config_unreadable", "unknown"
        raw = config_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw, object_pairs_hook=project.unique_object)
    except (OSError, UnicodeDecodeError, ValueError):
        return "config_unreadable", "unknown"
    if not isinstance(data, dict):
        return "config_unreadable", "unknown"

    plugins = data.get("plugins")
    if not isinstance(plugins, dict) or PLUGIN_NAME not in plugins:
        return "unregistered", "unregistered"

    entry = plugins[PLUGIN_NAME]
    if type(entry) is bool:
        return "registered", ("enabled" if entry else "disabled")
    if isinstance(entry, dict):
        enabled = entry.get("enabled")
        if type(enabled) is bool:
            return "registered", ("enabled" if enabled else "disabled")
    return "registered", "unknown"


def _run_optional_agy_cli(plugin_root: Path) -> str | dict[str, Any]:
    agy_bin = shutil.which("agy")
    if agy_bin is None:
        return "not_installed"
    if not os.path.lexists(plugin_root) or _is_reparse_or_symlink(plugin_root) or not plugin_root.is_dir():
        return {"status": "missing_target", "executable": agy_bin}
    try:
        proc = subprocess.run(
            [agy_bin, "plugin", "validate", str(plugin_root), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "executable": agy_bin, "error": type(exc).__name__}

    parsed_report: Any = None
    if proc.stdout.strip():
        try:
            parsed_report = json.loads(proc.stdout)
        except ValueError:
            parsed_report = None
    return {
        "status": "passed" if proc.returncode == 0 else "failed",
        "executable": agy_bin,
        "returncode": proc.returncode,
        "report": parsed_report,
        "stderr": proc.stderr.strip(),
    }


def validate_plugin(home: Path, *, check_agy: bool = True) -> dict[str, Any]:
    """Pure-Python 6-stage validator for the Antigravity 1A plugin; never mutates config.json."""
    home_path = Path(home)
    plugin_root = home_path / PLUGIN_REL_ROOT

    # Stage 1: files_present
    missing_files: list[str] = []
    for rel in REQUIRED_PLUGIN_FILES:
        if not os.path.lexists(home_path / rel):
            missing_files.append(rel)
    files_present = len(missing_files) == 0

    # Stage 2: structure_valid
    structure_errors: list[str] = []
    if not files_present:
        structure_errors.extend(f"missing:{rel}" for rel in missing_files)
    else:
        for rel in REQUIRED_PLUGIN_FILES:
            ok, err = _is_regular_non_symlink(home_path, rel)
            if not ok and err:
                structure_errors.append(err)

        if not structure_errors:
            parse_failed = object()  # JSON null parses successfully and still needs the object check.
            # Validate plugin.json
            manifest_path = home_path / _PLUGIN_MANIFEST_REL
            try:
                manifest = json.loads(
                    manifest_path.read_text(encoding="utf-8"),
                    object_pairs_hook=project.unique_object,
                )
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                structure_errors.append(f"plugin.json:invalid:{type(exc).__name__}")
                manifest = parse_failed

            if isinstance(manifest, dict):
                if manifest.get("name") != PLUGIN_NAME:
                    structure_errors.append("plugin.json:invalid_name")
                version = manifest.get("version")
                if not isinstance(version, str) or not version.strip():
                    structure_errors.append("plugin.json:invalid_version")
                description = manifest.get("description")
                if not isinstance(description, str) or not description.strip():
                    structure_errors.append("plugin.json:invalid_description")
                # Native Antigravity plugins auto-discover root hooks.json, rules/, and skills/;
                # extension-style manifest pointers ("hooks", "rules", "skills") are ignored by runtime discovery.
                for ignored_key in ("hooks", "rules", "skills"):
                    if ignored_key in manifest:
                        structure_errors.append(f"plugin.json:unsupported_native_field:{ignored_key}")
            elif manifest is not parse_failed:
                structure_errors.append("plugin.json:not_object")

            # Reject misplaced legacy nested hooks/hooks.json that native discovery ignores.
            if os.path.lexists(home_path / PLUGIN_REL_ROOT / "hooks" / "hooks.json"):
                structure_errors.append("hooks:misplaced_nested_hooks_json")

            # Validate SKILL.md and rules/ghost-alice.md
            try:
                skill_text = (home_path / _PLUGIN_SKILL_REL).read_text(encoding="utf-8")
                fm = _parse_frontmatter(skill_text)
                if not skill_text.strip() or fm is None or fm.get("name") != PLUGIN_NAME:
                    structure_errors.append("skill:invalid_frontmatter")
            except (OSError, UnicodeDecodeError) as exc:
                structure_errors.append(f"skill:unreadable:{type(exc).__name__}")

            try:
                rule_text = (home_path / _PLUGIN_RULE_REL).read_text(encoding="utf-8")
                rule_fm = _parse_frontmatter(rule_text)
                if (
                    not rule_text.strip()
                    or rule_fm is None
                    or rule_fm.get("trigger") not in {"always_on", "model_decision", "glob", "manual"}
                ):
                    structure_errors.append("rule:invalid_frontmatter")
            except (OSError, UnicodeDecodeError) as exc:
                structure_errors.append(f"rule:unreadable:{type(exc).__name__}")

            # Validate root hooks.json
            hooks_path = home_path / _PLUGIN_HOOKS_REL
            try:
                hooks_doc = json.loads(
                    hooks_path.read_text(encoding="utf-8"),
                    object_pairs_hook=project.unique_object,
                )
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                structure_errors.append(f"hooks.json:invalid:{type(exc).__name__}")
                hooks_doc = parse_failed

            if isinstance(hooks_doc, dict):
                entry = hooks_doc.get(PLUGIN_NAME)
                if not isinstance(entry, dict):
                    structure_errors.append("hooks.json:missing_ghost_alice_entry")
                else:
                    for event in PLUGIN_HOOK_EVENTS:
                        handlers = entry.get(event)
                        if not isinstance(handlers, list) or not handlers:
                            structure_errors.append(f"hooks.json:missing_event:{event}")
                            continue
                        for handler in handlers:
                            if not isinstance(handler, dict):
                                structure_errors.append(f"hooks.json:invalid_handler:{event}")
                                continue
                            if handler.get("type", "command") != "command":
                                structure_errors.append(f"hooks.json:invalid_type:{event}")
                                continue
                            timeout = handler.get("timeout")
                            if timeout is not None and (type(timeout) is not int or timeout <= 0):
                                structure_errors.append(f"hooks.json:invalid_timeout:{event}")
                                continue
                            _validate_hook_command(handler.get("command"), event, structure_errors)
            elif hooks_doc is not parse_failed:
                structure_errors.append("hooks.json:not_object")

    structure_valid = files_present and not structure_errors

    # Stages 3 & 4: read-only config.json inspection
    config_registered, user_enabled = _inspect_user_config_readonly(home_path)

    # Stages 5 & 6: never fabricated without live host evidence
    surface_loaded = "unknown"
    hook_executed = "unknown"

    # Optional read-only agy CLI check
    agy_cli: str | dict[str, Any] = _run_optional_agy_cli(plugin_root) if check_agy else "skipped"

    return {
        "plugin_name": PLUGIN_NAME,
        "plugin_root": str(plugin_root),
        "files_present": files_present,
        "missing_files": missing_files,
        "structure_valid": structure_valid,
        "structure_errors": structure_errors,
        "config_registered": config_registered,
        "user_enabled": user_enabled,
        "surface_loaded": surface_loaded,
        "hook_executed": hook_executed,
        "agy_cli": agy_cli,
    }
