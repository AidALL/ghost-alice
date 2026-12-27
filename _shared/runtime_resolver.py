#!/usr/bin/env python3
"""Unified host-isolated Python and Node runtime resolution for Ghost-ALICE.

Dependencies: Python 3.11+ standard library, `install_destination`, and
`codex_config_toml`. Contains zero regular expressions.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import codex_config_toml as tomllib
import install_destination

CONSUMER_REQUIREMENTS: dict[str, tuple[int, int]] = {
    "core": (3, 11),
    "hooks": (3, 11),
    "aside": (3, 11),
    "antigravity": (3, 11),
    "gateway": (3, 14),
}

WINDOWS_EXEC_CLASSES: frozenset[str] = frozenset(
    {
        "regular_executable",
        "app_execution_alias",
        "store_redirector",
        "registered_provider",
        "unknown",
    }
)

IO_REPARSE_TAG_APPEXECLINK = 0x8000001B

_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_TAG_INFO_CLASS = 9

_NODE_EXECUTABLE_NAMES = frozenset({"node", "node.exe"})
_HOMEBREW_PARENTS = frozenset({"homebrew", "local", ".linuxbrew", "linuxbrew"})
_VENV_DIR_NAMES = frozenset({".venv", "venv", "virtualenv"})
_NATIVE_HOOK_PLATFORMS = frozenset({"claude", "codex"})

_PROBE_CORE_CODE = (
    "import json, sys; "
    "v = sys.version_info; "
    "print(json.dumps({'version': [v.major, v.minor, v.micro], "
    "'isolated': bool(sys.flags.isolated), 'utf8': bool(sys.flags.utf8_mode)}))"
)

_PROBE_GATEWAY_CODE = (
    "import json, sys\n"
    "v = sys.version_info\n"
    "ok = False\n"
    "err = ''\n"
    "try:\n"
    "    from compression import zstd\n"
    "    probe = b'Ghost-ALICE gateway request codec'\n"
    "    ok = zstd.decompress(zstd.compress(probe)) == probe\n"
    "    if not ok:\n"
    "        err = 'zstd_roundtrip_failed'\n"
    "except Exception as exc:\n"
    "    err = type(exc).__name__\n"
    "print(json.dumps({'version': [v.major, v.minor, v.micro], "
    "'isolated': bool(sys.flags.isolated), 'utf8': bool(sys.flags.utf8_mode), "
    "'zstd': ok, 'zstd_error': err}))\n"
)


@dataclass(frozen=True)
class PythonRuntimeBinding:
    consumer: str
    launch_path: str | None
    resolved_path: str | None
    version: tuple[int, int, int] | None
    provider: str
    executable_identity: str
    selection_source: str
    registered_status: str
    detail: str = ""


@dataclass(frozen=True)
class NodeRuntimeBinding:
    platform: str
    launch_path: str | None
    resolved_path: str | None
    provider: str
    selection_source: str
    registered_status: str
    registered_missing: bool = False
    fallback_available: bool = False
    selected_provider: str = ""
    detail: str = ""


class _FileAttributeTagInfo(ctypes.Structure):
    _fields_ = [
        ("FileAttributes", ctypes.c_uint32),
        ("ReparseTag", ctypes.c_uint32),
    ]


def _path_parts_lower(path: str | Path) -> tuple[str, ...]:
    raw = str(path).replace("\\", "/")
    return tuple(part.lower() for part in raw.split("/") if part and part != ".")


def _is_dotted_version_token(token: str) -> bool:
    if not token or "." not in token:
        return False
    segments = token.split(".")
    return all(seg.isascii() and seg.isdigit() for seg in segments)


def _is_windows_apps_package_parts(parts: tuple[str, ...]) -> bool:
    for index, part in enumerate(parts):
        if part == "windowsapps" and index + 2 < len(parts):
            pkg = parts[index + 1]
            tokens = pkg.split("_")
            if len(tokens) >= 2 and any(_is_dotted_version_token(tok) for tok in tokens[1:]):
                return True
    return False


def _is_microsoft_windows_apps_alias_parts(parts: tuple[str, ...]) -> bool:
    if len(parts) < 3:
        return False
    return parts[-3] == "microsoft" and parts[-2] == "windowsapps"


def _win32_file_attribute_tag(path: Path) -> tuple[int, int] | None:
    """Query FileAttributes and ReparseTag without opening or executing the target."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except AttributeError:
        return None

    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p

    get_info = kernel32.GetFileInformationByHandleEx
    get_info.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    get_info.restype = ctypes.c_int

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    invalid_handle = ctypes.c_void_p(-1).value
    handle = create_file(
        str(path),
        0,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle is None or handle == invalid_handle:
        return None
    try:
        info = _FileAttributeTagInfo()
        ok = get_info(handle, _FILE_ATTRIBUTE_TAG_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            return None
        return (int(info.FileAttributes), int(info.ReparseTag))
    finally:
        close_handle(handle)


_FSCTL_GET_REPARSE_POINT = 0x000900A8
_STORE_REDIRECTOR_PROVIDER_TOKENS = (
    "desktopappinstaller",
    "pythonredirector",
    "appinstallerpythonredirector",
)


def _is_store_redirector_provider(provider_lower: str) -> bool:
    return any(token in provider_lower for token in _STORE_REDIRECTOR_PROVIDER_TOKENS)


def _parse_appexec_link_reparse_buffer(raw: bytes) -> str | None:
    """Parse PackageId/TargetExecutable strings from an IO_REPARSE_TAG_APPEXECLINK reparse buffer."""
    if len(raw) < 12:
        return None
    tag = int.from_bytes(raw[0:4], "little")
    data_len = int.from_bytes(raw[4:6], "little")
    if tag != IO_REPARSE_TAG_APPEXECLINK or len(raw) < 8 + data_len or data_len < 4:
        return None
    body = raw[8 : 8 + data_len]
    # Header: 4-byte version (typically 3) followed by NUL-terminated UTF-16LE strings:
    # PackageId, AppUserModelId, TargetExecutable (and optional AppType).
    text_bytes = body[4:]
    if len(text_bytes) % 2:
        text_bytes = text_bytes[:-1]
    try:
        decoded = text_bytes.decode("utf-16le", errors="strict")
    except UnicodeDecodeError:
        return None
    fields = [part.strip() for part in decoded.split("\x00") if part.strip()]
    return " | ".join(fields) if fields else None


def _win32_appexec_link_provider(path: Path) -> str | None:
    """Read IO_REPARSE_TAG_APPEXECLINK provider strings via DeviceIoControl without executing the alias."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except AttributeError:
        return None

    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p

    device_io = kernel32.DeviceIoControl
    device_io.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    device_io.restype = ctypes.c_int

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    invalid_handle = ctypes.c_void_p(-1).value
    handle = create_file(
        str(path),
        0,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle is None or handle == invalid_handle:
        return None
    try:
        buf = ctypes.create_string_buffer(16384)
        returned = ctypes.c_uint32(0)
        ok = device_io(
            handle,
            _FSCTL_GET_REPARSE_POINT,
            None,
            0,
            buf,
            len(buf),
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value < 12:
            return None
        return _parse_appexec_link_reparse_buffer(buf.raw[: returned.value])
    finally:
        close_handle(handle)


def _unpack_tag_info(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, int):
        return (_FILE_ATTRIBUTE_REPARSE_POINT if raw else 0, int(raw))
    if isinstance(raw, tuple) and len(raw) == 2:
        return (int(raw[0]), int(raw[1]))
    return None


def classify_windows_executable(
    path: Path,
    *,
    platform_name: str | None = None,
    lstat_fn: Callable[[Path], Any] | None = None,
    win32_tag_fn: Callable[[Path], Any] | None = None,
    appx_provider_fn: Callable[[Path], str | None] | None = None,
) -> str:
    """Classify a Windows executable path into one of WINDOWS_EXEC_CLASSES without running it."""
    candidate = Path(path)
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    is_windows = plat in {"win32", "nt", "windows"}

    stat_reader = os.lstat if lstat_fn is None else lstat_fn
    try:
        st = stat_reader(candidate)
    except OSError:
        st = None

    if not is_windows:
        if st is not None:
            st_mode = getattr(st, "st_mode", None)
            if st_mode is not None and stat.S_ISDIR(st_mode):
                return "unknown"
            if st_mode is None or stat.S_ISREG(st_mode) or stat.S_ISLNK(st_mode):
                return "regular_executable"
        return "unknown"

    parts = _path_parts_lower(candidate)
    name_lower = parts[-1] if parts else ""
    in_windows_apps = "windowsapps" in parts[:-1]
    in_ms_windows_apps = _is_microsoft_windows_apps_alias_parts(parts)
    in_versioned_pkg = _is_windows_apps_package_parts(parts)

    file_attrs = int(getattr(st, "st_file_attributes", 0) or 0) if st is not None else 0
    reparse_tag = int(getattr(st, "st_reparse_tag", 0) or 0) if st is not None else 0
    st_size = getattr(st, "st_size", None) if st is not None else None
    st_mode = getattr(st, "st_mode", None) if st is not None else None

    tag_reader = win32_tag_fn if win32_tag_fn is not None else (_win32_file_attribute_tag if sys.platform == "win32" else None)
    if tag_reader is not None:
        try:
            tag_info = _unpack_tag_info(tag_reader(candidate))
        except OSError:
            tag_info = None
        if tag_info is not None:
            file_attrs, reparse_tag = tag_info

    is_reparse = bool(file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT) or (reparse_tag != 0)
    if st_mode is not None and stat.S_ISDIR(st_mode) and not is_reparse:
        return "unknown"

    python_alias = name_lower.startswith("python") and name_lower.endswith(".exe")
    is_appexec_link = (reparse_tag == IO_REPARSE_TAG_APPEXECLINK) or (in_ms_windows_apps and python_alias) or (
        in_ms_windows_apps
        and st is not None
        and st_size == 0
        and (is_reparse or name_lower.endswith(".exe"))
    )

    provider_reader = (
        appx_provider_fn
        if appx_provider_fn is not None
        else (_win32_appexec_link_provider if (sys.platform == "win32" and is_appexec_link) else None)
    )
    provider_lower = ""
    if provider_reader is not None:
        try:
            raw_provider = provider_reader(candidate)
        except OSError:
            raw_provider = None
        if isinstance(raw_provider, str) and raw_provider.strip():
            provider_lower = raw_provider.strip().lower()

    if is_appexec_link:
        if _is_store_redirector_provider(provider_lower):
            return "store_redirector"
        if not provider_lower or (python_alias and not provider_lower.startswith("pythonsoftwarefoundation.python")):
            return "unknown"
        return "app_execution_alias"

    if provider_lower:
        if _is_store_redirector_provider(provider_lower):
            return "store_redirector"
        if st is not None or in_windows_apps:
            return "registered_provider"

    if st is not None and (st_mode is None or stat.S_ISREG(st_mode) or stat.S_ISLNK(st_mode)):
        if in_versioned_pkg:
            return "registered_provider"
        return "regular_executable"

    return "unknown"


def _is_under_temp_dir(path: Path, parts: tuple[str, ...]) -> bool:
    if any(part in {"tmp", "temp"} for part in parts[:-1]):
        return True
    for index in range(len(parts) - 2):
        if parts[index] == "var" and parts[index + 1] == "folders":
            return True
    try:
        temp_root = Path(tempfile.gettempdir()).resolve()
        candidate = path.expanduser()
        if candidate.is_absolute():
            candidate_norm = candidate.resolve() if candidate.exists() else candidate
            candidate_norm.relative_to(temp_root)
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    return False


def is_ephemeral_versioned_path(path: Path) -> bool:
    """Return True for patch-versioned Cellar/WindowsApps paths, pyenv shims, or temp venvs."""
    candidate = Path(path)
    parts = _path_parts_lower(candidate)
    if not parts:
        return False

    # 1. macOS / Linux Homebrew Cellar paths
    for index, part in enumerate(parts[:-1]):
        if part == "cellar" and index >= 1 and parts[index - 1] in _HOMEBREW_PARENTS:
            return True

    # 2. Windows Store versioned package directory: WindowsApps\<Pkg>_<ver>_...\...
    if _is_windows_apps_package_parts(parts):
        return True

    # 3. pyenv shims
    for index in range(len(parts) - 2):
        if parts[index] == ".pyenv" and parts[index + 1] == "shims":
            return True

    # 4. Temporary virtual environments
    if _is_under_temp_dir(candidate, parts):
        if any(part in _VENV_DIR_NAMES for part in parts[:-1]):
            return True
        if len(parts) >= 3 and parts[-2] in {"bin", "scripts"}:
            try:
                if (candidate.parent.parent / "pyvenv.cfg").is_file():
                    return True
            except OSError:
                pass

    return False


def _cellar_stable_candidates(path: Path) -> list[Path]:
    parts = path.parts
    lower_parts = tuple(part.lower() for part in parts)
    candidates: list[Path] = []
    for index, part in enumerate(lower_parts[:-1]):
        if part == "cellar" and index >= 1 and lower_parts[index - 1] in _HOMEBREW_PARENTS:
            prefix = Path(*parts[:index])
            candidates.append(prefix / "bin" / path.name)
            if index + 1 < len(parts):
                formula = parts[index + 1]
                candidates.append(prefix / "opt" / formula / "bin" / path.name)
            break
    return candidates


def stable_launch_path(candidate: Path) -> Path:
    """Preserve a stable symlink path or upgrade a Cellar path to its matching stable link."""
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        try:
            path = Path(os.path.abspath(str(path)))
        except OSError:
            return path

    if not is_ephemeral_versioned_path(path):
        return path

    for stable_candidate in _cellar_stable_candidates(path):
        try:
            if stable_candidate.exists() and path.exists() and stable_candidate.samefile(path):
                return stable_candidate
        except OSError:
            continue
    return path


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.expanduser().resolve()
    except OSError:
        return None


def _executable_identity(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        if not path.is_file():
            return ""
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return f"sha256:{digest.hexdigest()}"
    except OSError:
        return ""


def _provider_for_python(launch: Path, resolved: Path | None) -> str:
    combined = _path_parts_lower(launch) + (_path_parts_lower(resolved) if resolved else ())
    if "homebrew" in combined or "cellar" in combined or ".linuxbrew" in combined or "linuxbrew" in combined:
        return "homebrew"
    if "windowsapps" in combined:
        return "windows_store"
    if any("anaconda" in p or "miniconda" in p or p == "conda" for p in combined):
        return "conda"
    if ".pyenv" in combined:
        return "pyenv"
    if "python.framework" in combined or ("programs" in combined and "python" in combined):
        return "python_org"
    launch_parts = _path_parts_lower(launch)
    if len(launch_parts) >= 2 and launch_parts[-2] == "bin" and launch_parts[0] in {"usr", "bin"}:
        return "system"
    return "custom"


def _provider_for_node(launch: Path, resolved: Path | None, source: str) -> str:
    if source in {"codex_config", "codex_env"}:
        return source
    combined = _path_parts_lower(launch) + (_path_parts_lower(resolved) if resolved else ())
    if "homebrew" in combined or "cellar" in combined or ".linuxbrew" in combined or "linuxbrew" in combined:
        return "homebrew"
    if "windowsapps" in combined:
        return "windows_store"
    if "nodejs" in combined:
        return "nodejs_org"
    if source in {"explicit_user", "explicit_env", "registered", "system_path"}:
        return source
    return "system_path"


def _require_consumer(consumer: str) -> tuple[int, int]:
    if consumer not in CONSUMER_REQUIREMENTS:
        raise ValueError(f"Unknown Python consumer: {consumer!r}")
    return CONSUMER_REQUIREMENTS[consumer]


def probe_python_capability(
    executable: Path,
    *,
    consumer: str = "core",
) -> tuple[bool, tuple[int, int, int] | None, str]:
    """Verify isolated `-I -B -X utf8` execution and consumer capability (`3.11+` or Gateway `3.14+ zstd`)."""
    min_version = _require_consumer(consumer)
    exe = Path(executable).expanduser()

    classification = classify_windows_executable(exe)
    if classification == "store_redirector":
        return (False, None, classification)
    try:
        if not exe.is_file():
            return (False, None, "missing")
    except OSError as exc:
        return (False, None, f"stat_error:{type(exc).__name__}")
    if classification == "unknown":
        return (False, None, classification)
    if os.name != "nt" and not os.access(exe, os.X_OK):
        return (False, None, "not_executable")

    probe_code = _PROBE_GATEWAY_CODE if consumer == "gateway" else _PROBE_CORE_CODE
    try:
        result = subprocess.run(
            [str(exe), "-I", "-B", "-X", "utf8", "-c", probe_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (False, None, f"exec_error:{type(exc).__name__}")

    if result.returncode != 0:
        return (False, None, f"probe_failed:{result.returncode}")

    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return (False, None, "invalid_probe_output")
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError:
        return (False, None, "invalid_probe_output")
    if not isinstance(payload, dict):
        return (False, None, "invalid_probe_output")

    raw_ver = payload.get("version")
    if (
        not isinstance(raw_ver, list)
        or len(raw_ver) != 3
        or any(type(part) is not int for part in raw_ver)
    ):
        return (False, None, "invalid_probe_version")

    version = (raw_ver[0], raw_ver[1], raw_ver[2])
    if version[:2] < min_version:
        return (
            False,
            version,
            f"version_too_old:{version[0]}.{version[1]}.{version[2]}<{min_version[0]}.{min_version[1]}",
        )
    if not payload.get("isolated"):
        return (False, version, "isolated_mode_unavailable")
    if not payload.get("utf8"):
        return (False, version, "utf8_mode_unavailable")
    if consumer == "gateway" and not payload.get("zstd"):
        detail = payload.get("zstd_error") or "failed"
        return (False, version, f"zstd_unavailable:{detail}")
    return (True, version, "ok")


def _parse_versioned_python_name(name: str) -> tuple[int, int] | None:
    lower = name.lower()
    if lower.endswith(".exe"):
        lower = lower[:-4]
    if not lower.startswith("python3."):
        return None
    minor_text = lower[len("python3.") :]
    if not minor_text or not minor_text.isascii() or not minor_text.isdigit():
        return None
    return (3, int(minor_text))


def _scan_dir_for_pythons(directory: Path, *, min_version: tuple[int, int]) -> list[Path]:
    if not directory.is_dir():
        return []
    found: list[tuple[tuple[int, int], Path]] = []
    generic: list[Path] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        lower = entry.name.lower()
        if lower in {"python3", "python", "python3.exe", "python.exe"}:
            generic.append(entry)
            continue
        parsed = _parse_versioned_python_name(entry.name)
        if parsed is not None and parsed >= min_version:
            found.append((parsed, entry))
    # Higher versioned executables first, then generic python3 / python
    found.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in found] + generic


def _system_python_provider_candidates(
    env: Mapping[str, str],
    *,
    min_version: tuple[int, int],
) -> list[Path]:
    candidates: list[Path] = []
    if os.name == "nt":
        roots: list[Path] = []
        for var in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            raw = env.get(var)
            if not raw:
                continue
            base = Path(raw)
            if var == "LOCALAPPDATA":
                roots.append(base / "Programs" / "Python")
            else:
                roots.append(base)
        for root in roots:
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir(), key=lambda p: p.name, reverse=True)
            except OSError:
                continue
            for child in children:
                if child.is_dir() and child.name.lower().startswith("python"):
                    exe = child / "python.exe"
                    if exe.is_file():
                        candidates.append(exe)
    else:
        provider_dirs = [
            Path("/opt/homebrew/opt/python@3.14/bin"),
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            Path("/usr/bin"),
            Path("/bin"),
        ]
        for directory in provider_dirs:
            candidates.extend(_scan_dir_for_pythons(directory, min_version=min_version))
    if sys.executable:
        candidates.append(Path(sys.executable))
    return candidates


def resolve_python_runtime(
    *,
    consumer: str = "core",
    explicit_path: str | Path | None = None,
    registered_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    probe_fn: Callable[..., tuple[bool, tuple[int, int, int] | None, str]] | None = None,
    search_system_paths: bool | None = None,
) -> PythonRuntimeBinding:
    """Resolve a Python runtime for `consumer` with strict priority and explicit-failure preservation."""
    min_version = _require_consumer(consumer)
    source_env = os.environ if env is None else env
    probe = probe_python_capability if probe_fn is None else probe_fn

    # Priority 1: explicit user selection (`explicit_path` or `GHOST_ALICE_PYTHON`)
    raw_explicit = explicit_path if explicit_path is not None and str(explicit_path).strip() else source_env.get("GHOST_ALICE_PYTHON")
    if raw_explicit is not None and str(raw_explicit).strip():
        candidate = Path(str(raw_explicit).strip().strip('"')).expanduser()
        classification = classify_windows_executable(candidate)
        if classification == "store_redirector" or (classification == "unknown" and candidate.is_file()):
            return PythonRuntimeBinding(
                consumer=consumer,
                launch_path=str(candidate),
                resolved_path=None,
                version=None,
                provider=classification,
                executable_identity="",
                selection_source="explicit_user",
                registered_status="incompatible",
                detail=f"explicit Python executable classification: {classification}",
            )
        if not candidate.exists():
            return PythonRuntimeBinding(
                consumer=consumer,
                launch_path=str(candidate),
                resolved_path=None,
                version=None,
                provider=_provider_for_python(candidate, None),
                executable_identity="",
                selection_source="explicit_user",
                registered_status="missing",
                detail=f"explicit Python path is missing: {candidate}",
            )
        if not candidate.is_file():
            return PythonRuntimeBinding(
                consumer=consumer,
                launch_path=str(candidate),
                resolved_path=None,
                version=None,
                provider=_provider_for_python(candidate, None),
                executable_identity="",
                selection_source="explicit_user",
                registered_status="incompatible",
                detail=f"explicit Python path is not a file: {candidate}",
            )
        ok, version, detail = probe(candidate, consumer=consumer)
        resolved = _safe_resolve(candidate)
        launch = stable_launch_path(candidate)
        if ok:
            return PythonRuntimeBinding(
                consumer=consumer,
                launch_path=str(launch),
                resolved_path=str(resolved) if resolved else None,
                version=version,
                provider=_provider_for_python(launch, resolved),
                executable_identity=_executable_identity(resolved),
                selection_source="explicit_user",
                registered_status="valid",
                detail=detail,
            )
        status = "missing" if detail == "missing" else "incompatible"
        return PythonRuntimeBinding(
            consumer=consumer,
            launch_path=str(candidate),
            resolved_path=str(resolved) if resolved else None,
            version=version,
            provider=_provider_for_python(candidate, resolved),
            executable_identity=_executable_identity(resolved) if resolved else "",
            selection_source="explicit_user",
            registered_status=status,
            detail=detail,
        )

    # Priority 2: verified registered runtime
    registered_status = "absent"
    registered_detail = ""
    if registered_path is not None and str(registered_path).strip():
        reg_candidate = Path(str(registered_path).strip().strip('"')).expanduser()
        classification = classify_windows_executable(reg_candidate)
        if classification == "store_redirector" or (classification == "unknown" and reg_candidate.is_file()):
            registered_status = "incompatible"
            registered_detail = f"registered Python executable classification: {classification}"
        elif not reg_candidate.exists():
            registered_status = "missing"
            registered_detail = f"registered Python path is missing: {reg_candidate}"
        elif not reg_candidate.is_file():
            registered_status = "incompatible"
            registered_detail = f"registered Python path is not a file: {reg_candidate}"
        else:
            ok, version, detail = probe(reg_candidate, consumer=consumer)
            if ok:
                launch = stable_launch_path(reg_candidate)
                resolved = _safe_resolve(reg_candidate)
                reg_state = "ephemeral" if is_ephemeral_versioned_path(reg_candidate) else "valid"
                return PythonRuntimeBinding(
                    consumer=consumer,
                    launch_path=str(launch),
                    resolved_path=str(resolved) if resolved else None,
                    version=version,
                    provider=_provider_for_python(launch, resolved),
                    executable_identity=_executable_identity(resolved),
                    selection_source="registered",
                    registered_status=reg_state,
                    detail=detail,
                )
            registered_status = "missing" if detail == "missing" else "incompatible"
            registered_detail = detail

    # Priority 3: verified stable system PATH runtime -> approved dynamic provider
    seen_resolved: set[str] = set()

    def _try_candidates(candidates: list[Path], source: str) -> PythonRuntimeBinding | None:
        for raw_candidate in candidates:
            if classify_windows_executable(raw_candidate) in {"store_redirector", "unknown"}:
                continue
            launch = stable_launch_path(raw_candidate)
            if is_ephemeral_versioned_path(launch):
                continue
            try:
                if not launch.is_file():
                    continue
            except OSError:
                continue
            resolved = _safe_resolve(launch)
            key = str(resolved) if resolved is not None else str(launch)
            if key in seen_resolved:
                continue
            seen_resolved.add(key)
            ok, version, detail = probe(launch, consumer=consumer)
            if ok:
                return PythonRuntimeBinding(
                    consumer=consumer,
                    launch_path=str(launch),
                    resolved_path=str(resolved) if resolved else None,
                    version=version,
                    provider=_provider_for_python(launch, resolved),
                    executable_identity=_executable_identity(resolved),
                    selection_source=source,
                    registered_status=registered_status,
                    detail=detail,
                )
        return None

    path_env = source_env.get("PATH")
    path_candidates: list[Path] = []
    if path_env:
        for entry in path_env.split(os.pathsep):
            if not entry:
                continue
            path_candidates.extend(_scan_dir_for_pythons(Path(entry), min_version=min_version))
    matched_path = _try_candidates(path_candidates, "system_path")
    if matched_path is not None:
        return matched_path

    if search_system_paths is None:
        allow_system = (
            source_env.get("GHOST_ALICE_TEST_SKIP_COMMON_PYTHON_PATHS") != "1"
            and source_env.get("PATH") != ""
        )
    else:
        allow_system = search_system_paths

    if allow_system:
        provider_candidates = _system_python_provider_candidates(source_env, min_version=min_version)
        matched_provider = _try_candidates(provider_candidates, "dynamic_provider")
        if matched_provider is not None:
            return matched_provider

    return PythonRuntimeBinding(
        consumer=consumer,
        launch_path=None,
        resolved_path=None,
        version=None,
        provider="",
        executable_identity="",
        selection_source="unavailable",
        registered_status=registered_status,
        detail=registered_detail
        or f"no compatible Python {min_version[0]}.{min_version[1]}+ runtime found for {consumer}",
    )


def is_node_executable_name(path: Path) -> bool:
    return Path(path).name.lower() in _NODE_EXECUTABLE_NAMES


def is_usable_node_executable(
    path: Path,
    *,
    platform_name: str | None = None,
    access_fn: Callable[[Path, int], bool] | None = None,
    x_ok: int = os.X_OK,
    lstat_fn: Callable[[Path], Any] | None = None,
    win32_tag_fn: Callable[[Path], Any] | None = None,
    appx_provider_fn: Callable[[Path], str | None] | None = None,
) -> bool:
    """Return whether a Node path is an existing usable file (never unconditional True on Windows)."""
    candidate = Path(path)
    plat = (platform_name if platform_name is not None else os.name).lower()
    is_windows = plat in {"nt", "win32", "windows"}

    try:
        if not candidate.is_file():
            return False
    except OSError:
        return False

    if is_windows:
        exec_class = classify_windows_executable(
            candidate,
            platform_name="win32",
            lstat_fn=lstat_fn,
            win32_tag_fn=win32_tag_fn,
            appx_provider_fn=appx_provider_fn,
        )
        return exec_class not in {"store_redirector", "unknown"}

    checker = os.access if access_fn is None else access_fn
    return bool(checker(candidate, x_ok))


def codex_config_toml_path(
    env: Mapping[str, str],
    *,
    codex_config_path: Path | None = None,
) -> Path:
    if codex_config_path is not None:
        return Path(codex_config_path).expanduser()
    if env.get("GHOST_ALICE_PLATFORM_DIR") and env.get("GHOST_ALICE_PLATFORM") == "codex":
        return Path(env["GHOST_ALICE_PLATFORM_DIR"]) / "config.toml"
    explicit = env.get("GHOST_ALICE_CODEX_DIR") or env.get("CODEX_HOME")
    if explicit:
        return Path(explicit).expanduser() / "config.toml"
    return install_destination.home_directory(env) / ".codex" / "config.toml"


def _read_codex_node_path_value(config_file: Path) -> str | None:
    try:
        with config_file.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    mcp_servers = data.get("mcp_servers")
    if not isinstance(mcp_servers, Mapping):
        return None
    node_repl = mcp_servers.get("node_repl")
    if not isinstance(node_repl, Mapping):
        return None
    env_config = node_repl.get("env")
    if not isinstance(env_config, Mapping):
        return None
    value = env_config.get("NODE_REPL_NODE_PATH")
    return value if isinstance(value, str) and value.strip() else None


def _read_registered_node_from_config(env: Mapping[str, str], platform: str) -> str | None:
    if platform not in _NATIVE_HOOK_PLATFORMS:
        return None
    try:
        config_file = install_destination.ghost_root(env=env) / "config.json"
        data = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    hook_runtime = data.get("hook_runtime")
    if not isinstance(hook_runtime, dict):
        return None
    nodes = hook_runtime.get("node")
    if not isinstance(nodes, dict):
        return None
    value = nodes.get(platform)
    return value if isinstance(value, str) and value.strip() else None


def _evaluate_node_value(
    value: str | Path | None,
    *,
    platform_name: str | None = None,
    access_fn: Callable[[Path, int], bool] | None = None,
    x_ok: int = os.X_OK,
) -> tuple[Path | None, Path | None, str]:
    if value is None:
        return (None, None, "absent")
    text = str(value).strip().strip('"')
    if not text:
        return (None, None, "absent")
    try:
        candidate = Path(text).expanduser()
        exists = candidate.exists()
    except (OSError, RuntimeError, ValueError):
        return (None, None, "incompatible")
    if not exists:
        return (candidate, None, "missing")
    if not is_node_executable_name(candidate):
        return (candidate, _safe_resolve(candidate), "incompatible")
    if not is_usable_node_executable(
        candidate,
        platform_name=platform_name,
        access_fn=access_fn,
        x_ok=x_ok,
    ):
        return (candidate, _safe_resolve(candidate), "incompatible")
    launch = stable_launch_path(candidate)
    resolved = _safe_resolve(candidate)
    if resolved is None:
        return (candidate, None, "incompatible")
    status = "ephemeral" if is_ephemeral_versioned_path(candidate) else "valid"
    return (launch, resolved, status)


def _find_path_node(
    env: Mapping[str, str],
    *,
    platform_name: str | None = None,
    access_fn: Callable[[Path, int], bool] | None = None,
    x_ok: int = os.X_OK,
) -> tuple[Path, Path] | None:
    search_path = env.get("PATH")
    for executable in ("node", "node.exe"):
        found = shutil.which(executable, path=search_path)
        if not found:
            continue
        launch, resolved, status = _evaluate_node_value(
            found,
            platform_name=platform_name,
            access_fn=access_fn,
            x_ok=x_ok,
        )
        if status in {"valid", "ephemeral"} and launch is not None and resolved is not None:
            return (launch, resolved)
    return None


def resolve_node_runtime(
    *,
    platform: str,
    env: Mapping[str, str] | None = None,
    explicit_path: str | Path | None = None,
    registered_path: str | Path | None = None,
    read_registration: bool = True,
    codex_config_path: Path | None = None,
    platform_name: str | None = None,
) -> NodeRuntimeBinding:
    """Resolve a host-isolated Node runtime for `platform` (Codex config never leaks to other hosts)."""
    norm_platform = str(platform or "").strip().lower()
    source_env = os.environ if env is None else env
    is_codex = norm_platform == "codex"

    # A current Codex configuration takes precedence over ambient PATH after registration drift.
    fallbacks: list[tuple[Path, Path, str, str]] = []
    path_hit = _find_path_node(source_env, platform_name=platform_name)
    if path_hit is not None:
        fb_launch, fb_resolved = path_hit
        fallbacks.append((fb_launch, fb_resolved, "system_path", _provider_for_node(fb_launch, fb_resolved, "system_path")))

    if is_codex:
        cfg_file = codex_config_toml_path(source_env, codex_config_path=codex_config_path)
        raw_codex = _read_codex_node_path_value(cfg_file)
        c_launch, c_resolved, c_status = _evaluate_node_value(raw_codex, platform_name=platform_name)
        if c_status in {"valid", "ephemeral"} and c_launch is not None and c_resolved is not None:
            fallbacks.insert(0, (c_launch, c_resolved, "codex_config", "codex_config"))

    # Priority 1: explicit selection (`explicit_path` -> `GHOST_ALICE_NODE` -> codex-only `NODE_REPL_NODE_PATH`)
    explicit_sources: list[tuple[str | Path | None, str]] = [
        (explicit_path, "explicit_user"),
        (source_env.get("GHOST_ALICE_NODE"), "explicit_env"),
    ]
    if is_codex:
        explicit_sources.append((source_env.get("NODE_REPL_NODE_PATH"), "codex_env"))

    for raw_value, source_name in explicit_sources:
        if raw_value is None or not str(raw_value).strip():
            continue
        launch, resolved, status = _evaluate_node_value(raw_value, platform_name=platform_name)
        if status in {"valid", "ephemeral"} and launch is not None and resolved is not None:
            provider = _provider_for_node(launch, resolved, source_name)
            return NodeRuntimeBinding(
                platform=norm_platform,
                launch_path=str(launch),
                resolved_path=str(resolved),
                provider=provider,
                selection_source=source_name,
                registered_status=status,
                registered_missing=False,
                fallback_available=bool(fallbacks),
                selected_provider=provider,
                detail="ok",
            )
        if source_name in {"explicit_user", "explicit_env"}:
            return NodeRuntimeBinding(
                platform=norm_platform,
                launch_path=str(launch) if launch is not None else str(raw_value),
                resolved_path=str(resolved) if resolved is not None else None,
                provider="",
                selection_source=source_name,
                registered_status=status,
                registered_missing=(status == "missing"),
                fallback_available=bool(fallbacks),
                selected_provider="",
                detail=f"{source_name} Node path is {status}: {raw_value}",
            )

    # Priority 2: registered runtime (`registered_path` or `config.json` `hook_runtime.node[platform]`)
    raw_registered = (
        registered_path
        if registered_path is not None and str(registered_path).strip()
        else (_read_registered_node_from_config(source_env, norm_platform) if read_registration else None)
    )
    if raw_registered is not None and str(raw_registered).strip():
        r_launch, r_resolved, r_status = _evaluate_node_value(raw_registered, platform_name=platform_name)
        if r_launch is not None and not Path(str(raw_registered).strip().strip('"')).is_absolute():
            r_status = "incompatible"
        if r_status in {"valid", "ephemeral"} and r_launch is not None and r_resolved is not None:
            provider = _provider_for_node(r_launch, r_resolved, "registered")
            detail = (
                "ok"
                if r_status == "valid"
                else f"registered path is ephemeral ({raw_registered}); launch path: {r_launch}"
            )
            return NodeRuntimeBinding(
                platform=norm_platform,
                launch_path=str(r_launch),
                resolved_path=str(r_resolved),
                provider=provider,
                selection_source="registered",
                registered_status=r_status,
                registered_missing=False,
                fallback_available=bool(fallbacks),
                selected_provider=provider,
                detail=detail,
            )
        reg_missing = r_status == "missing"
        if fallbacks:
            fb_launch, fb_resolved, fb_source, fb_provider = fallbacks[0]
            return NodeRuntimeBinding(
                platform=norm_platform,
                launch_path=str(fb_launch),
                resolved_path=str(fb_resolved),
                provider=fb_provider,
                selection_source=fb_source,
                registered_status=r_status,
                registered_missing=reg_missing,
                fallback_available=True,
                selected_provider=fb_provider,
                detail=f"registered Node {r_status} ({raw_registered}); fallback available via {fb_provider}",
            )
        return NodeRuntimeBinding(
            platform=norm_platform,
            launch_path=None,
            resolved_path=None,
            provider="",
            selection_source="unavailable",
            registered_status=r_status,
            registered_missing=reg_missing,
            fallback_available=False,
            selected_provider="",
            detail=f"registered Node {r_status} ({raw_registered}); no fallback available",
        )

    # Priority 3 (Codex config.toml for Codex only) -> Priority 4 (PATH)
    if fallbacks:
        fb_launch, fb_resolved, fb_source, fb_provider = fallbacks[0]
        detail = (
            "ephemeral versioned provider path (do not pin)"
            if is_ephemeral_versioned_path(fb_launch)
            else "ok"
        )
        return NodeRuntimeBinding(
            platform=norm_platform,
            launch_path=str(fb_launch),
            resolved_path=str(fb_resolved),
            provider=fb_provider,
            selection_source=fb_source,
            registered_status="absent",
            registered_missing=False,
            fallback_available=True,
            selected_provider=fb_provider,
            detail=detail,
        )

    return NodeRuntimeBinding(
        platform=norm_platform,
        launch_path=None,
        resolved_path=None,
        provider="",
        selection_source="unavailable",
        registered_status="absent",
        registered_missing=False,
        fallback_available=False,
        selected_provider="",
        detail=f"no usable Node runtime found for {norm_platform}",
    )


def node_runtime_candidates(
    env: Mapping[str, str],
    active_platform: str | None,
    *,
    registered_path: Path | None = None,
    platform_name: str | None = None,
    access_fn: Callable[[Path, int], bool] | None = None,
    x_ok: int = os.X_OK,
) -> list[Path]:
    """Return host-isolated usable Node candidates in launch order (no Codex->Claude bleed)."""
    outer_platform = str(env.get("GHOST_ALICE_PLATFORM") or "").strip().lower()
    is_codex = active_platform == "codex" or (active_platform is None and outer_platform == "codex")

    candidates: list[Path | None] = []

    def _usable_resolved(value: str | Path | None) -> Path | None:
        _launch, resolved, status = _evaluate_node_value(
            value,
            platform_name=platform_name,
            access_fn=access_fn,
            x_ok=x_ok,
        )
        return resolved if status in {"valid", "ephemeral"} else None

    override = env.get("GHOST_ALICE_NODE")
    if override and override.strip():
        selected = _usable_resolved(override)
        if selected is None:
            return []
        candidates.append(selected)
    if is_codex:
        candidates.append(_usable_resolved(env.get("NODE_REPL_NODE_PATH")))
        cfg_file = codex_config_toml_path(env)
        candidates.append(_usable_resolved(_read_codex_node_path_value(cfg_file)))

    if registered_path is not None:
        candidates.append(registered_path)
    elif active_platform in _NATIVE_HOOK_PLATFORMS:
        candidates.append(_usable_resolved(_read_registered_node_from_config(env, active_platform)))

    path_hit = _find_path_node(
        env,
        platform_name=platform_name,
        access_fn=access_fn,
        x_ok=x_ok,
    )
    if path_hit is not None:
        candidates.append(path_hit[1])

    return [candidate for candidate in candidates if candidate is not None]
