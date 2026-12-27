"""Definitions that the installer and the hook runtime read together.

One owner for supported hosts, hook ids, host event names, runner command encoding,
structured v2 hook payloads, direct Python serialization (D-5), and the gateway provider
name. Standard library only; nothing here imports an installer or runtime module, so
neither layer has to import the other to read a definition.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path
import posixpath
import shlex
from typing import Any

SUPPORTED_PLATFORMS = ("claude", "codex")
NATIVE_HOOK_PLATFORMS = SUPPORTED_PLATFORMS
ALL_HOSTS = ("claude", "codex", "antigravity", "aside")
ISOLATED_PYTHON_FLAGS = ("-I", "-B", "-X", "utf8")

HOOK_INVOCATION_SCHEMA_V2 = "ghost-alice-hook-invocation.v2"
HOOK_INVOCATION_RUNTIMES = frozenset({"python", "node"})
_STRUCTURED_V2_KEYS = frozenset(
    {"schema_version", "runtime", "script_id", "script_path", "arguments", "non_blocking"}
)

RUNNER_FORMAT_LEGACY_SHELL_V1 = "legacy_shell_v1"
RUNNER_FORMAT_LEGACY_DIRECT_V1 = "legacy_direct_python_v1"
RUNNER_FORMAT_DIRECT_ISOLATED_V2 = "direct_python_isolated_v2"

_ASCII_LETTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_ASCII_DIGITS = frozenset("0123456789")
_LOWER_ASCII = frozenset("abcdefghijklmnopqrstuvwxyz")
_SAFE_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_HOOK_ID_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_ENV_NAME_START = _ASCII_LETTERS | frozenset({"_"})
_ENV_NAME_CHARS = _ENV_NAME_START | _ASCII_DIGITS
_WIN_UNQUOTED_SAFE_CHARS = _ASCII_LETTERS | _ASCII_DIGITS | frozenset("_-=.")
_WIN_UNSAFE_CMD_CHARS = frozenset('"%!\r\n\x00')
_WIN_UNSAFE_COMMENT_CHARS = _WIN_UNSAFE_CMD_CHARS | frozenset("&|<>")
_DISALLOWED_INTERPRETER_BASENAMES = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "ash",
    "cmd", "cmd.exe", "pwsh", "pwsh.exe", "powershell", "powershell.exe",
    "env", "sudo", "su", "xargs", "nohup", "exec", "eval",
    "node", "node.exe", "perl", "ruby", "awk", "sed",
})


def read_platform(value: object, *, reject_unknown: bool = False) -> str:
    """Read a supported host name; callers retain command-form and authority checks."""
    platform = value.strip().lower() if isinstance(value, str) else ""
    if platform in SUPPORTED_PLATFORMS:
        return platform
    if reject_unknown:
        raise ValueError(f"unsupported hook platform: {value!r}")
    return "unknown"


# Retained strictly for read-only legacy recognition (D-2) and transitional callers.
PYTHON_VERSION_CHECK_CODE = (
    "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
)
POSIX_HOOK_PYTHON_LAUNCHER = (
    'for py in "${GHOST_ALICE_PYTHON:-}" python3 python '
    "/opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 /bin/python3 "
    "/opt/homebrew/bin/python3.[0-9]* /usr/local/bin/python3.[0-9]* "
    "/usr/bin/python3.[0-9]* /bin/python3.[0-9]* __GHOST_ALICE_INSTALL_PYTHON__; do "
    '[ -n "$py" ] || continue; '
    'if command -v "$py" >/dev/null 2>&1 || [ -x "$py" ]; then '
    f'"$py" -c "{PYTHON_VERSION_CHECK_CODE}" >/dev/null 2>&1 && exec "$py" "$@"; '
    "fi; "
    "done; "
    'echo "Ghost-ALICE hook requires Python 3.11+" >&2; exit 127'
)


def is_safe_id(value: object) -> bool:
    """Return True when value matches the shared addon/hook identifier grammar (`[a-z][a-z0-9-]*`)."""
    if not isinstance(value, str) or not value:
        return False
    return value[0] in _LOWER_ASCII and all(ch in _SAFE_ID_CHARS for ch in value[1:])


@dataclass(frozen=True)
class _SafeIdMatch:
    """Minimal non-regex match object for SAFE_ID_RE compatibility callers."""

    value: str

    def group(self, index: int = 0) -> str:
        if index != 0:
            raise IndexError("no such group")
        return self.value


class _SafeIdMatcher:
    """Non-regex compatibility shim preserving SAFE_ID_RE.fullmatch() and .pattern."""

    pattern = "^[a-z][a-z0-9-]*$"

    def fullmatch(self, value: object) -> _SafeIdMatch | None:
        return _SafeIdMatch(value) if is_safe_id(value) else None


# Addon ids and hook ids share one safe-name rule.
SAFE_ID_RE = _SafeIdMatcher()


def is_env_assignment(token: object) -> bool:
    """Return True for a POSIX `KEY=VALUE` environment assignment token (any value, including newlines)."""
    if not isinstance(token, str) or "=" not in token:
        return False
    name, _ = token.split("=", 1)
    if not name or name[0] not in _ENV_NAME_START:
        return False
    return all(ch in _ENV_NAME_CHARS for ch in name[1:])


def is_python_executable_name(name: object) -> bool:
    """Return True for python, python3, python3.<digits> with optional case-insensitive `.exe` suffix."""
    if not isinstance(name, str) or not name:
        return False
    stem = name[:-4] if len(name) > 4 and name[-4:].lower() == ".exe" else name
    if stem in ("python", "python3"):
        return True
    if stem.startswith("python3."):
        minor = stem[len("python3."):]
        return bool(minor) and all(ch in _ASCII_DIGITS for ch in minor)
    return False


def _is_disallowed_custom_interpreter(name: object) -> bool:
    """Return True for shell or non-Python launcher basenames disallowed as direct v2 interpreters."""
    if not isinstance(name, str) or not name:
        return True
    lowered = name.lower()
    if lowered in _DISALLOWED_INTERPRETER_BASENAMES:
        return True
    if lowered.endswith(".exe") and lowered[:-4] in _DISALLOWED_INTERPRETER_BASENAMES:
        return True
    return False


def _is_posix_absolute(value: str) -> bool:
    return value.startswith("/")


def _is_windows_drive_absolute(value: str) -> bool:
    return len(value) >= 3 and value[0] in _ASCII_LETTERS and value[1] == ":" and value[2] in ("/", "\\")


def _is_windows_unc_path(value: str) -> bool:
    return value.startswith("\\\\") and len(value) > 2 and not value[2:].startswith("\\")


def _has_line_or_nul(value: str) -> bool:
    return "\x00" in value or "\r" in value or "\n" in value


def is_absolute_path(value: object) -> bool:
    """Return True for a POSIX absolute, Windows drive-absolute, or Windows UNC path without NUL/CR/LF."""
    if not isinstance(value, str) or not value or _has_line_or_nul(value):
        return False
    return _is_posix_absolute(value) or _is_windows_drive_absolute(value) or _is_windows_unc_path(value)


def _path_basename(value: str) -> str:
    if _is_windows_drive_absolute(value) or _is_windows_unc_path(value) or os.name == "nt":
        return ntpath.basename(value)
    return posixpath.basename(value)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def encode_structured_hook_payload(
    *,
    runtime: str,
    script_path: str,
    arguments: Sequence[str] = (),
    script_id: str = "",
    non_blocking: bool = False,
) -> str:
    """Encode a canonical structured v2 internal hook invocation payload (F-01, PX-13)."""
    if not isinstance(runtime, str) or runtime not in HOOK_INVOCATION_RUNTIMES:
        raise ValueError(f"unsupported structured hook runtime: {runtime!r}")
    if (
        not isinstance(script_path, str)
        or not script_path
        or script_path.startswith("-")
        or _has_line_or_nul(script_path)
        or not is_absolute_path(script_path)
    ):
        raise ValueError(f"invalid structured hook script_path: {script_path!r}")
    if isinstance(arguments, (str, bytes)):
        raise ValueError("structured hook arguments must be a sequence of strings")
    arg_list: list[str] = []
    for item in arguments:
        if not isinstance(item, str) or "\x00" in item:
            raise ValueError(f"invalid structured hook argument: {item!r}")
        arg_list.append(item)
    if not isinstance(script_id, str) or _has_line_or_nul(script_id):
        raise ValueError(f"invalid structured hook script_id: {script_id!r}")
    if type(non_blocking) is not bool:
        raise ValueError(f"structured hook non_blocking must be a bool: {non_blocking!r}")
    payload = {
        "schema_version": HOOK_INVOCATION_SCHEMA_V2,
        "runtime": runtime,
        "script_id": script_id,
        "script_path": script_path,
        "arguments": arg_list,
        "non_blocking": non_blocking,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def parse_structured_hook_payload(decoded: str) -> dict[str, Any] | None:
    """Parse and validate a structured v2 hook payload; return None for legacy string payloads (D-2)."""
    if not isinstance(decoded, str) or not decoded.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(decoded, object_pairs_hook=_unique_json_object)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or set(data.keys()) != _STRUCTURED_V2_KEYS:
        return None
    if data["schema_version"] != HOOK_INVOCATION_SCHEMA_V2:
        return None
    runtime = data["runtime"]
    script_id = data["script_id"]
    script_path = data["script_path"]
    arguments = data["arguments"]
    non_blocking = data["non_blocking"]
    if not isinstance(runtime, str) or runtime not in HOOK_INVOCATION_RUNTIMES:
        return None
    if not isinstance(script_id, str) or _has_line_or_nul(script_id):
        return None
    if (
        not isinstance(script_path, str)
        or not script_path
        or script_path.startswith("-")
        or _has_line_or_nul(script_path)
        or not is_absolute_path(script_path)
    ):
        return None
    if not isinstance(arguments, list) or not all(
        isinstance(arg, str) and "\x00" not in arg for arg in arguments
    ):
        return None
    if type(non_blocking) is not bool:
        return None
    return data


@dataclass(frozen=True)
class ExecutionSpec:
    """Structured direct-execution specification before final host string serialization (D-5)."""

    interpreter: str
    script: str
    arguments: tuple[str, ...] = ()
    flags: tuple[str, ...] = ISOLATED_PYTHON_FLAGS


def _has_windows_unsafe_char(value: str, *, disallowed: frozenset[str] = _WIN_UNSAFE_CMD_CHARS) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in disallowed:
            return True
    return False


def _quote_windows_arg(value: str, *, force_quote: bool = False) -> str:
    if _has_windows_unsafe_char(value):
        raise ValueError(f"Windows command argument contains unsafe cmd.exe character: {value!r}")
    if not force_quote and value and all(ch in _WIN_UNQUOTED_SAFE_CHARS for ch in value):
        return value
    # Double any trailing backslashes so CommandLineToArgvW does not escape the closing quote.
    trailing = len(value) - len(value.rstrip("\\"))
    escaped = value + ("\\" * trailing) if trailing else value
    return f'"{escaped}"'


def serialize_host_command(
    spec: ExecutionSpec,
    *,
    os_name: str | None = None,
    comment: str = "",
) -> str:
    """Serialize a direct Python ExecutionSpec to a POSIX or Windows host command string (D-5, PX-06)."""
    if not isinstance(spec, ExecutionSpec):
        raise ValueError("spec must be an ExecutionSpec")
    if not is_absolute_path(spec.interpreter):
        raise ValueError(f"ExecutionSpec interpreter must be an absolute path: {spec.interpreter!r}")
    if not is_absolute_path(spec.script):
        raise ValueError(f"ExecutionSpec script must be an absolute path: {spec.script!r}")
    if isinstance(spec.flags, (str, bytes)):
        raise ValueError("ExecutionSpec flags must be a sequence of strings")
    if isinstance(spec.arguments, (str, bytes)):
        raise ValueError("ExecutionSpec arguments must be a sequence of strings")
    flags = list(spec.flags)
    arguments = list(spec.arguments)
    for token in (*flags, *arguments):
        if not isinstance(token, str) or _has_line_or_nul(token):
            raise ValueError(f"ExecutionSpec token contains NUL or newline: {token!r}")
    if not isinstance(comment, str) or _has_line_or_nul(comment):
        raise ValueError(f"invalid command comment: {comment!r}")

    target_os = os.name if os_name is None else os_name
    clean_comment = comment.strip()
    if target_os == "nt":
        if clean_comment and _has_windows_unsafe_char(clean_comment, disallowed=_WIN_UNSAFE_COMMENT_CHARS):
            raise ValueError(f"Windows command comment contains unsafe cmd.exe character: {clean_comment!r}")
        parts = [
            _quote_windows_arg(spec.interpreter, force_quote=True),
            *(_quote_windows_arg(flag) for flag in flags),
            _quote_windows_arg(spec.script, force_quote=True),
            *(_quote_windows_arg(arg) for arg in arguments),
        ]
        rendered = " ".join(parts)
    else:
        rendered = shlex.join([spec.interpreter, *flags, spec.script, *arguments])

    if clean_comment:
        return f"{rendered} # {clean_comment}"
    return rendered


def encode_hook_runner_args(hook_id: str, command: str, platform: str | None, binding: str) -> list[str]:
    """Build the runner arguments that the installer places after the Python script."""
    args = ["run", normalize_hook_id(hook_id)]
    if platform is not None:
        platform = platform.strip().lower()
        if platform not in SUPPORTED_PLATFORMS:
            raise ValueError(f"unsupported hook runner platform: {platform}")
        args.append(platform)
    args.extend([base64.urlsafe_b64encode(command.encode("utf-8")).decode("ascii"), "--binding-b64", binding])
    return args


def decode_hook_payload(payload: str) -> str:
    return base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")


def _looks_like_windows_command(command: str) -> bool:
    stripped = command.lstrip()
    if stripped.startswith('"'):
        inner = stripped[1:]
        return _is_windows_drive_absolute(inner) or _is_windows_unc_path(inner)
    return _is_windows_drive_absolute(stripped) or _is_windows_unc_path(stripped)


def _split_windows_command(command: str) -> list[str] | None:
    """Tokenize a Windows command line with optional unquoted trailing `#` comment."""
    tokens: list[str] = []
    current: list[str] = []
    has_token = False
    in_quote = False
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if ch in ("\x00", "\r", "\n"):
            return None
        if not in_quote:
            if ch in (" ", "\t"):
                if has_token:
                    tokens.append("".join(current))
                    current = []
                    has_token = False
                index += 1
                continue
            if ch == "#" and not has_token:
                break
            if ch == '"':
                in_quote = True
                has_token = True
                index += 1
                continue
            current.append(ch)
            has_token = True
            index += 1
        else:
            if ch == "\\":
                start = index
                while index < length and command[index] == "\\":
                    index += 1
                count = index - start
                if index < length and command[index] == '"':
                    current.append("\\" * (count // 2))
                    if count % 2 == 1:
                        current.append('"')
                    else:
                        in_quote = False
                    index += 1
                else:
                    current.append("\\" * count)
            elif ch == '"':
                in_quote = False
                index += 1
            else:
                current.append(ch)
                index += 1
    if in_quote:
        return None
    if has_token:
        tokens.append("".join(current))
    return tokens


def parse_hook_runner_argv(
    argv: Sequence[str],
    *,
    inspect_environment: bool = False,
) -> dict[str, Any] | None:
    """Parse pre-split runner argv across all 3 formats without re-joining via shlex (F-03)."""
    if isinstance(argv, (str, bytes)):
        return None
    tokens = list(argv)
    if not tokens or not all(isinstance(token, str) for token in tokens):
        return None
    try:
        if inspect_environment:
            if tokens and tokens[0] in ("env", "/usr/bin/env"):
                tokens = tokens[1:]
            while tokens and is_env_assignment(tokens[0]):
                tokens = tokens[1:]
        if not tokens:
            return None

        if tokens[:2] == ["/bin/sh", "-c"]:
            if len(tokens) < 8 or tokens[3] != "ghost-alice-python":
                return None
            prefix, suffix = POSIX_HOOK_PYTHON_LAUNCHER.split("__GHOST_ALICE_INSTALL_PYTHON__")
            if not tokens[2].startswith(prefix) or not tokens[2].endswith(suffix):
                return None
            runtime = shlex.split(tokens[2][len(prefix):-len(suffix)])
            if len(runtime) != 1 or not _is_posix_absolute(runtime[0]) or _has_line_or_nul(runtime[0]):
                return None
            runner_format = RUNNER_FORMAT_LEGACY_SHELL_V1
            interpreter = runtime[0]
            script_index = 4
        else:
            if len(tokens) < 5:
                return None
            interpreter = tokens[0]
            if not interpreter or _has_line_or_nul(interpreter):
                return None
            exe_name = _path_basename(interpreter)
            isolated_script_index = 1 + len(ISOLATED_PYTHON_FLAGS)
            is_isolated_v2 = tuple(tokens[1:isolated_script_index]) == ISOLATED_PYTHON_FLAGS
            if is_python_executable_name(exe_name):
                if not (is_absolute_path(interpreter) or (exe_name == interpreter and "/" not in interpreter and "\\" not in interpreter)):
                    return None
                if is_isolated_v2:
                    runner_format = RUNNER_FORMAT_DIRECT_ISOLATED_V2
                    script_index = isolated_script_index
                elif len(tokens) >= 6 and tokens[1] == "-B":
                    runner_format = RUNNER_FORMAT_LEGACY_DIRECT_V1
                    script_index = 2
                else:
                    runner_format = RUNNER_FORMAT_LEGACY_DIRECT_V1
                    script_index = 1
            elif (
                is_isolated_v2
                and is_absolute_path(interpreter)
                and not _is_disallowed_custom_interpreter(exe_name)
                and len(tokens) > isolated_script_index + 1
                and is_absolute_path(tokens[isolated_script_index])
                and _path_basename(tokens[isolated_script_index]) == "hook_profile_gate.py"
                and tokens[isolated_script_index + 1] == "run"
            ):
                runner_format = RUNNER_FORMAT_DIRECT_ISOLATED_V2
                script_index = isolated_script_index
            else:
                return None

        if script_index >= len(tokens):
            return None
        raw_script = tokens[script_index]
        if not is_absolute_path(raw_script) or raw_script.endswith(("/", "\\")):
            return None
        if _path_basename(raw_script) != "hook_profile_gate.py":
            return None

        args = tokens[script_index + 1:]
        if "#" in args:
            args = args[:args.index("#")]
        binding = None
        if len(args) in {5, 6} and args[-2] == "--binding-b64":
            binding = args[-1]
            args = args[:-2]
        if len(args) not in {3, 4} or args[0] != "run":
            return None

        decoded = decode_hook_payload(args[-1])
        payload_version = "v2" if parse_structured_hook_payload(decoded) is not None else "v1"
        return {
            "script": str(Path(raw_script)),
            "hook_id": args[1],
            "platform": args[2] if len(args) == 4 else None,
            "command": decoded,
            "binding": binding,
            "format": runner_format,
            "interpreter": interpreter,
            "payload_version": payload_version,
        }
    except (ValueError, UnicodeError, IndexError):
        return None


def parse_hook_runner_command(command: str, *, inspect_environment: bool = False) -> dict[str, Any] | None:
    """Read the current or legacy runner command string; callers separately validate binding authority."""
    if not isinstance(command, str) or not command.strip():
        return None
    if _looks_like_windows_command(command):
        win_argv = _split_windows_command(command)
        if win_argv is not None:
            parsed = parse_hook_runner_argv(win_argv, inspect_environment=inspect_environment)
            if parsed is not None:
                return parsed
    try:
        argv = shlex.split(command, comments=True)
    except ValueError:
        return None
    parsed = parse_hook_runner_argv(argv, inspect_environment=inspect_environment)
    if parsed is not None:
        return parsed
    if "\\" in command:
        win_argv = _split_windows_command(command)
        if win_argv is not None:
            return parse_hook_runner_argv(win_argv, inspect_environment=inspect_environment)
    return None


def rewrite_hook_runner_command(command: str, *, binding: str, payload: str) -> str:
    """Replace parsed transport tokens while preserving the launcher's spelling, format, and comment."""
    parsed = parse_hook_runner_command(command)
    if parsed is None or parsed["binding"] is None:
        raise ValueError("Ledger relocation requires a parsed bound hook runner")
    changes = (
        (parsed["binding"], binding),
        (
            base64.urlsafe_b64encode(parsed["command"].encode("utf-8")).decode("ascii"),
            base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii"),
        ),
    )
    for original, replacement in changes:
        if original == replacement:
            continue
        if command.count(original) != 1:
            raise ValueError("Hook runner transport token is not unique")
        command = command.replace(original, replacement, 1)
    revised = parse_hook_runner_command(command)
    if (
        revised is None
        or revised["binding"] != binding
        or revised["command"] != payload
        or revised["format"] != parsed["format"]
    ):
        raise ValueError("Rewritten hook runner does not preserve its transport")
    return command


# The Codex model provider name the context gateway registers and the hooks look for.
PROVIDER = "ghost_alice_context"

# Semantic hook intent -> concrete host event name.
#   - claude/codex: UserPromptSubmit fires when the host submits a prompt under the user role; the sender may be the human user or a script.
HOOK_EVENT_MAP: dict[str, dict[str, str]] = {
    "on_prompt_submit": {
        "claude": "UserPromptSubmit",
        "codex": "UserPromptSubmit",
    },
    "pre_tool_use": {
        "claude": "PreToolUse",
        "codex": "PreToolUse",
    },
    "post_tool_use": {
        "claude": "PostToolUse",
        "codex": "PostToolUse",
    },
    # Claude Code runs PostToolUse only after a successful tool call and this event after a call that started and failed.
    # Codex has no such event; its PostToolUse also runs after a shell command that exits non-zero.
    "post_tool_use_failure": {
        "claude": "PostToolUseFailure",
    },
    "on_agent_stop": {
        "claude": "Stop",
        "codex": "Stop",
    },
    "on_session_start": {
        "claude": "SessionStart",
        "codex": "SessionStart",
    },
}

# Core hooks the installer registers on every host, in report order.
CORE_HOOK_IDS = ("session-intent", "tool-checkpoint", "completion", "session-start", "session-receipt", "io-trace")
# Core hooks an older installer registered and Core no longer has. The installer removes a
# registration with one of these runner ids at every install; an addon hook may not take one.
RETIRED_CORE_HOOK_IDS = ("prompt", "pending-merge-prompt", "web-search-first")


def resolve_hook_event(intent: str, platform: str) -> str:
    """Convert a semantic intent to the concrete event name for a platform."""
    if intent == "on_user_prompt":
        intent = "on_prompt_submit"
    try:
        return HOOK_EVENT_MAP[intent][platform]
    except KeyError:
        raise ValueError(
            f"Unknown hook intent '{intent}' or platform '{platform}'. "
            f"Add the required mapping to HOOK_EVENT_MAP."
        )


def normalize_hook_id(value: str) -> str:
    text = (value or "").strip().lower()
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    parts: list[str] = []
    prev_dash = True
    for ch in text:
        if ch in _HOOK_ID_ALNUM:
            parts.append(ch)
            prev_dash = False
        elif not prev_dash:
            parts.append("-")
            prev_dash = True
    if parts and parts[-1] == "-":
        parts.pop()
    return "".join(parts)


class AddonManifestError(Exception):
    """Raised when an addon manifest cannot be safely used."""


def read_json_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AddonManifestError(f"manifest not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise AddonManifestError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AddonManifestError(f"manifest must be an object: {path}")
    return data
