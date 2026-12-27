"""Shared zero-regex validation primitives, isolated `_shared` bootstrap, and pre-write binding checks.

Dependencies: Python 3.11+ standard library and `install_destination`.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sys
from typing import Any
import uuid

import install_destination

_ASCII_DIGITS = frozenset("0123456789")
_ASCII_NONZERO_DIGITS = frozenset("123456789")
_HEX_LOWER = frozenset("0123456789abcdef")
_ASCII_LOWER = frozenset("abcdefghijklmnopqrstuvwxyz")
_SAFE_ID_REST = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_ASCII_ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
_TOKEN_REST = _ASCII_ALNUM | frozenset("_.-")


def is_non_bool_int(value: object) -> bool:
    """True only for exact int instances, rejecting bool."""
    return type(value) is int


def is_valid_profile_id(value: object) -> bool:
    """Accept '0' or non-zero ASCII decimal digits without leading zeros."""
    if not isinstance(value, str) or not value:
        return False
    if value == "0":
        return True
    return value[0] in _ASCII_NONZERO_DIGITS and all(ch in _ASCII_DIGITS for ch in value[1:])


def parse_profile_id(value: object) -> str:
    """Validate and return a canonical decimal profile identifier."""
    if not is_valid_profile_id(value):
        raise ValueError(f"Invalid profile id: {value!r}")
    return value


def is_sha256_hex(value: object) -> bool:
    """True only for an exact 64-character lowercase ASCII hexadecimal digest."""
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_LOWER for ch in value)


def is_safe_id(value: object) -> bool:
    """True when `value` starts with ASCII a-z and continues with a-z, 0-9, or '-'."""
    return (
        isinstance(value, str)
        and bool(value)
        and value[0] in _ASCII_LOWER
        and all(ch in _SAFE_ID_REST for ch in value[1:])
    )


def is_valid_token(value: object) -> bool:
    """True when `value` starts with ASCII alnum and continues with A-Za-z0-9_.-."""
    return (
        isinstance(value, str)
        and bool(value)
        and value[0] in _ASCII_ALNUM
        and all(ch in _TOKEN_REST for ch in value[1:])
    )


def is_canonical_uuid(value: object) -> bool:
    """True only for a canonical lowercase hyphenated UUID string."""
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def has_lone_surrogate(value: str) -> bool:
    """True when `value` contains any UTF-16 surrogate code point (U+D800..U+DFFF)."""
    if not isinstance(value, str):
        raise TypeError(f"Expected str, got {type(value).__name__}")
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def unique_json_object(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object_pairs_hook that rejects duplicate object keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def ensure_isolated_shared_path(script_file: str | Path, *, relative_shared: str = ".") -> Path:
    """Verify the package-local `_shared` directory without searching CWD or PYTHONPATH and register it at `sys.path[0]`."""
    rel = Path(relative_shared)
    if rel.is_absolute():
        raise ValueError(f"relative_shared must be a relative path: {relative_shared!r}")
    shared_dir = (Path(script_file).resolve().parent / rel).resolve()
    if not shared_dir.is_dir():
        raise FileNotFoundError(f"Isolated shared directory not found: {shared_dir}")
    shared_str = str(shared_dir)
    if shared_str not in sys.path:
        sys.path.insert(0, shared_str)
    return shared_dir


def _parse_abs_path(label: str, raw: str | Path, conflicts: list[str]) -> Path | None:
    text = str(raw)
    if "\x00" in text:
        conflicts.append(f"{label} contains an embedded NUL byte")
        return None
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        conflicts.append(f"{label} must be an absolute path: {text}")
        return None
    try:
        return candidate.resolve()
    except (OSError, RuntimeError) as error:
        conflicts.append(f"{label} could not be resolved: {error}")
        return None


def _check_within_owned(label: str, target: Path | None, owned_root: Path, conflicts: list[str]) -> None:
    if target is None:
        return
    if not target.is_relative_to(owned_root):
        conflicts.append(f"{label} ({target}) escapes GHOST_ALICE_OWNED_ROOT ({owned_root})")


def validate_binding_conflicts(
    env: Mapping[str, str],
    *,
    expected_ghost_root: Path | str | None = None,
    expected_ledger_root: Path | str | None = None,
    expected_platform: str | None = None,
    expected_home: Path | str | None = None,
) -> list[str]:
    """Detect binding conflicts in `env` before any environment rebase or write.

    Checks `GHOST_ALICE_GHOST_ROOT`, `GHOST_ALICE_SESSION_INTENT_ROOT`, `GHOST_ALICE_PLATFORM`,
    `GHOST_ALICE_OWNED_ROOT`, and `HOME`/`USERPROFILE` mismatches without mutating `env`.
    Returns human-readable conflict descriptions (`[]` when clean).
    """
    conflicts: list[str] = []

    exp_ghost = _parse_abs_path("expected_ghost_root", expected_ghost_root, conflicts) if expected_ghost_root is not None else None
    exp_ledger = _parse_abs_path("expected_ledger_root", expected_ledger_root, conflicts) if expected_ledger_root is not None else None
    exp_home = _parse_abs_path("expected_home", expected_home, conflicts) if expected_home is not None else None

    # install_destination.ghost_root consumes the literal value, including spaces and "~".
    raw_ghost = str(env.get("GHOST_ALICE_GHOST_ROOT") or "")
    if raw_ghost and (not Path(raw_ghost).is_absolute() or raw_ghost != raw_ghost.strip()):
        conflicts.append("GHOST_ALICE_GHOST_ROOT must be a literal absolute path")
    if os.name == "nt" and any(part.endswith((" ", ".")) for part in Path(raw_ghost).parts):
        conflicts.append("GHOST_ALICE_GHOST_ROOT contains an ambiguous Windows path component")
    env_ghost = _parse_abs_path("GHOST_ALICE_GHOST_ROOT", raw_ghost, conflicts) if raw_ghost else None
    if env_ghost is not None and exp_ghost is not None and env_ghost != exp_ghost:
        conflicts.append(f"GHOST_ALICE_GHOST_ROOT ({env_ghost}) conflicts with expected ghost root ({exp_ghost})")

    raw_ledger = str(env.get("GHOST_ALICE_SESSION_INTENT_ROOT") or "").strip()
    env_ledger = _parse_abs_path("GHOST_ALICE_SESSION_INTENT_ROOT", raw_ledger, conflicts) if raw_ledger else None
    if env_ledger is not None and exp_ledger is not None and env_ledger != exp_ledger:
        conflicts.append(
            f"GHOST_ALICE_SESSION_INTENT_ROOT ({env_ledger}) conflicts with expected ledger root ({exp_ledger})"
        )

    raw_platform = str(env.get("GHOST_ALICE_PLATFORM") or "").strip()
    if raw_platform:
        normalized_env_platform = raw_platform.casefold()
        if not is_safe_id(normalized_env_platform):
            conflicts.append(f"GHOST_ALICE_PLATFORM has invalid value: {raw_platform!r}")
        elif expected_platform is not None:
            normalized_expected = str(expected_platform).strip().casefold()
            if normalized_env_platform != normalized_expected:
                conflicts.append(
                    f"GHOST_ALICE_PLATFORM ({raw_platform!r}) conflicts with expected platform ({expected_platform!r})"
                )

    raw_home = str(env.get("HOME") or "").strip()
    env_home = _parse_abs_path("HOME", raw_home, conflicts) if raw_home else None
    raw_userprofile = str(env.get("USERPROFILE") or "").strip()
    env_userprofile = _parse_abs_path("USERPROFILE", raw_userprofile, conflicts) if raw_userprofile else None

    if env_home is not None and env_userprofile is not None and env_home != env_userprofile:
        conflicts.append(f"HOME ({env_home}) conflicts with USERPROFILE ({env_userprofile})")
    if env_home is not None and exp_home is not None and env_home != exp_home:
        conflicts.append(f"HOME ({env_home}) conflicts with expected home ({exp_home})")
    if env_userprofile is not None and exp_home is not None and env_userprofile != exp_home:
        conflicts.append(f"USERPROFILE ({env_userprofile}) conflicts with expected home ({exp_home})")

    env_drive_home: Path | None = None
    if (
        not raw_home
        and not raw_userprofile
        and str(env.get("HOMEDRIVE") or "").strip()
        and str(env.get("HOMEPATH") or "").strip()
    ):
        try:
            derived_home = install_destination.home_directory(env)
        except ValueError as error:
            conflicts.append(f"HOMEDRIVE/HOMEPATH invalid: {error}")
        else:
            env_drive_home = _parse_abs_path("HOMEDRIVE/HOMEPATH", derived_home, conflicts)
            if env_drive_home is not None and exp_home is not None and env_drive_home != exp_home:
                conflicts.append(f"HOMEDRIVE/HOMEPATH ({env_drive_home}) conflicts with expected home ({exp_home})")

    raw_owned = str(env.get("GHOST_ALICE_OWNED_ROOT") or "").strip()
    owned_root = _parse_abs_path("GHOST_ALICE_OWNED_ROOT", raw_owned, conflicts) if raw_owned else None
    if owned_root is not None:
        _check_within_owned("GHOST_ALICE_GHOST_ROOT", env_ghost, owned_root, conflicts)
        if exp_ghost is not None and exp_ghost != env_ghost:
            _check_within_owned("expected_ghost_root", exp_ghost, owned_root, conflicts)
        _check_within_owned("GHOST_ALICE_SESSION_INTENT_ROOT", env_ledger, owned_root, conflicts)
        if exp_ledger is not None and exp_ledger != env_ledger:
            _check_within_owned("expected_ledger_root", exp_ledger, owned_root, conflicts)
        if env_ghost is None and exp_ghost is None:
            implicit_home = env_home or env_userprofile or env_drive_home or exp_home
            if implicit_home is not None:
                _check_within_owned("implicit ghost root", (implicit_home / ".ghost-alice").resolve(), owned_root, conflicts)

    return conflicts
