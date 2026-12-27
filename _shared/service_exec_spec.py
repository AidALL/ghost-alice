"""Versioned execution specifications for macOS managed services (Gateway and Aside).

Dependencies: Python 3.11+ standard library only. Contains zero regular expressions.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

GATEWAY_FLAGS_V1: tuple[str, ...] = ("-B",)
GATEWAY_FLAGS_V2: tuple[str, ...] = ("-I", "-B", "-X", "utf8")
ASIDE_FLAGS_V1: tuple[str, ...] = ("-I", "-B")
ASIDE_FLAGS_V2: tuple[str, ...] = ("-I", "-B", "-X", "utf8")

_GATEWAY_FLAG_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("v1", GATEWAY_FLAGS_V1),
    ("v2", GATEWAY_FLAGS_V2),
)
_GATEWAY_FLAGS_BY_VERSION: dict[str, tuple[str, ...]] = {
    "v1": GATEWAY_FLAGS_V1,
    "v2": GATEWAY_FLAGS_V2,
}


@dataclass(frozen=True)
class GatewayArgv:
    """Parsed Context Gateway launchd ProgramArguments matching v1 or v2."""

    executable: str
    version: str
    flags: tuple[str, ...]
    program: Path
    state_path: Path


def _is_absolute_path_str(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and Path(value).is_absolute()


def _require_absolute_path_str(value: object, label: str) -> str:
    if isinstance(value, Path):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"{label} must be an absolute path")
    if not _is_absolute_path_str(text):
        raise ValueError(f"{label} must be a non-empty printable absolute path")
    return text


def build_gateway_argv(
    executable: str | Path,
    program: str | Path,
    state_path: str | Path,
    *,
    version: str = "v2",
) -> list[str]:
    """Build exact Context Gateway ProgramArguments for spec version `'v1'` or `'v2'`."""
    if version not in _GATEWAY_FLAGS_BY_VERSION:
        raise ValueError(f"Unsupported gateway execution spec version: {version!r}")
    exe = _require_absolute_path_str(executable, "executable")
    prog = _require_absolute_path_str(program, "program")
    state = _require_absolute_path_str(state_path, "state_path")
    return [exe, *_GATEWAY_FLAGS_BY_VERSION[version], prog, "--config", state]


def parse_gateway_argv(argv: object) -> GatewayArgv | None:
    """Parse exact Context Gateway ProgramArguments (`v1` 5-arg `-B` or `v2` 8-arg `-I -B -X utf8`).

    Strictly rejects Aside legacy `-I -B` (6 args), reordered flags, extra arguments,
    non-`--config` flags, and relative or non-printable paths.
    """
    if not isinstance(argv, (list, tuple)) or any(not isinstance(item, str) for item in argv):
        return None
    for version, flags in _GATEWAY_FLAG_SPECS:
        expected_len = 1 + len(flags) + 3
        if len(argv) != expected_len:
            continue
        flag_end = 1 + len(flags)
        if tuple(argv[1:flag_end]) != flags:
            continue
        exe = argv[0]
        program = argv[flag_end]
        config_flag = argv[flag_end + 1]
        state_path = argv[flag_end + 2]
        if (
            config_flag == "--config"
            and _is_absolute_path_str(exe)
            and _is_absolute_path_str(program)
            and _is_absolute_path_str(state_path)
        ):
            return GatewayArgv(
                executable=exe,
                version=version,
                flags=flags,
                program=Path(program),
                state_path=Path(state_path),
            )
    return None


def parse_gateway_program(argv: object) -> Path | None:
    """Extract an absolute program path only from recognized Gateway `v1` (5-arg) or `v2` (8-arg) flag shapes."""
    if not isinstance(argv, (list, tuple)) or any(not isinstance(item, str) for item in argv):
        return None
    for _version, flags in _GATEWAY_FLAG_SPECS:
        expected_len = 1 + len(flags) + 3
        if len(argv) != expected_len:
            continue
        flag_end = 1 + len(flags)
        if tuple(argv[1:flag_end]) != flags:
            continue
        if _is_absolute_path_str(argv[0]) and _is_absolute_path_str(argv[flag_end]):
            return Path(argv[flag_end])
    return None


def is_current_gateway_spec(parsed: GatewayArgv) -> bool:
    """Return True only when `parsed` matches the current `v2` (`-I -B -X utf8`) gateway spec."""
    return isinstance(parsed, GatewayArgv) and parsed.version == "v2" and parsed.flags == GATEWAY_FLAGS_V2
