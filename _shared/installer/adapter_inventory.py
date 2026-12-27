"""Read-only discovery, safe local file reads, and manifest v1/v2 validation for user adapters."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import json
from pathlib import Path, PurePath, PureWindowsPath
import sys
from typing import Any

import binding_validation
from installer import aside_login, locations
from installer.adapter_model import (
    BASE,
    CONFIG,
    INTENT,
    LOGIN_ROOT_IDS,
    MANIFEST,
    PLUGIN_REL_ROOT,
    READER,
    AdapterManifest,
)
from installer_assets import path_entry_kind

_FORBIDDEN_REL_CHARS = frozenset(":\\\x00")
_PLATFORM_LOGIN_ROOT_IDS: Mapping[str, frozenset[str]] = {
    "darwin": frozenset({"launch_agents"}),
    "linux": frozenset({"home", "xdg_config"}),
    "win32": frozenset({"windows_startup"}),
}
_IN_HOME_ONLY_ROOT_IDS = frozenset({"home", "launch_agents"})


def is_local_directory(root: Path, rel_name: str) -> bool:
    """Return True only when every segment from `root` to `rel_name` is a real directory."""
    path = root
    for part in Path(rel_name).parts:
        path = path / part
        if path_entry_kind(path) != "directory":
            return False
    return True


def read_local(path: Path, root: Path) -> bytes | None:
    """Check each directory entry from `root` down to `path` before reading, rejecting links/junctions."""
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        kind = path_entry_kind(current)
        if kind == "absent":
            return None
        if current == path and kind == "non-directory" and current.is_file():
            return current.read_bytes()
        if kind != "directory" or current == path:
            raise ValueError(f"Unexpected {kind} at {current}")
    raise ValueError("Expected a file below the root directory")


def read_external_local(path: Path, root: Path) -> bytes | None:
    """Safely read a login file under an OS-approved root outside `home` (FS-2)."""
    if not root.is_absolute() or ".." in root.parts or ".." in path.parts or not path.is_relative_to(root):
        raise ValueError(f"Invalid external login path: {path}")
    if isinstance(root, PureWindowsPath):
        # Missing Startup folders can still be reached through a redirected ancestor.
        for parent in reversed(root.parents):
            kind = path_entry_kind(parent)
            if kind == "absent":
                return None
            if kind != "directory":
                raise ValueError(f"Unexpected {kind} at {parent}")
    root_kind = path_entry_kind(root)
    if root_kind == "absent":
        return None
    if root_kind != "directory":
        raise ValueError(f"Unexpected {root_kind} at {root}")
    return read_local(path, root)


def is_safe_rel_path(name: object) -> bool:
    """Validate a POSIX-style relative manifest path with zero regular expressions."""
    if not isinstance(name, str) or not name:
        return False
    for part in name.split("/"):
        if part in ("", ".", ".."):
            return False
        if any(ch in _FORBIDDEN_REL_CHARS for ch in part):
            return False
    return True


def is_valid_host_profile(host: object) -> bool:
    """Accept 'antigravity' or 'aside:<canonical ProfileId>'."""
    if host == "antigravity":
        return True
    if not isinstance(host, str) or not host.startswith("aside:"):
        return False
    return binding_validation.is_valid_profile_id(host[len("aside:"):])


def discover(home: Path | None = None) -> set[str]:
    """Discover installed Antigravity and Aside Tasks profiles without counting Browser User Data."""
    base_home = locations.home() if home is None else Path(home)
    profiles: set[str] = set()
    if any(
        is_local_directory(base_home, ".gemini/" + name)
        for name in ("antigravity", "antigravity-ide", "antigravity-cli")
    ):
        profiles.add("antigravity")
    if is_local_directory(base_home, ".aside/u"):
        for entry in (base_home / ".aside/u").iterdir():
            if binding_validation.is_valid_profile_id(entry.name) and path_entry_kind(entry) == "directory":
                profiles.add("aside:" + entry.name)
    return profiles


def expected_launchers(numbers: Iterable[str], *, platform: str | None = None) -> set[str]:
    """Return expected macOS named launcher relative paths for the given Aside profile IDs."""
    plat = sys.platform if platform is None else platform
    if plat != "darwin":
        return set()
    return {aside_login.launcher(Path(READER), number).as_posix() for number in numbers}


def expected_login_filename(number: str, *, platform: str | None = None) -> str:
    """Return the canonical Aside login item filename for one validated profile."""
    return aside_login.expected_filename(number, platform=platform)


def directories(files: Iterable[str], *, extra: Iterable[str] = ()) -> set[str]:
    """Collect every non-root parent directory of POSIX relative paths."""
    result = {parent.as_posix() for name in files for parent in Path(name).parents if parent != Path(".")}
    result.update(extra)
    return result


def _validate_login_root_entry(
    number: str,
    entry: object,
    home: Path,
    *,
    platform: str,
) -> tuple[str | None, str | None]:
    """Validate one `login_roots[number]` manifest v2 entry.

    Returns `(home_rel, external_hash)`. Exactly one of the two is non-None.
    """
    if not isinstance(entry, dict):
        raise ValueError("Invalid login_roots entry")
    root_id = entry.get("root_id")
    root_path_raw = entry.get("root_path")
    rel_path = entry.get("rel_path")
    if root_id not in LOGIN_ROOT_IDS:
        raise ValueError("Invalid login root_id")
    allowed_root_ids = _PLATFORM_LOGIN_ROOT_IDS.get(platform)
    if allowed_root_ids is None or root_id not in allowed_root_ids:
        raise ValueError(f"Login root_id {root_id!r} is incompatible with platform {platform!r}")
    if not isinstance(root_path_raw, str) or not root_path_raw or not root_path_raw.isprintable():
        raise ValueError("Invalid login root_path")
    root_path = Path(root_path_raw)
    if not root_path.is_absolute() or ".." in root_path.parts:
        raise ValueError("Login root_path must be absolute without traversal")
    if not isinstance(rel_path, str) or "/" in rel_path or "\\" in rel_path or not is_safe_rel_path(rel_path):
        raise ValueError("Invalid login rel_path")
    expected_name = aside_login.expected_filename(number, platform=platform)
    if rel_path != expected_name:
        raise ValueError("Unexpected login filename for profile")

    has_home_rel = "home_rel" in entry
    has_hash = "hash" in entry
    if has_home_rel == has_hash:
        raise ValueError("login_roots entry must specify either home_rel or hash")
    if has_hash and root_id in _IN_HOME_ONLY_ROOT_IDS:
        raise ValueError(f"Login root_id {root_id!r} cannot reference an external path")
    if has_home_rel:
        home_rel = entry["home_rel"]
        if not is_safe_rel_path(home_rel):
            raise ValueError("Invalid login home_rel")
        expected_full = root_path / rel_path
        if not expected_full.is_relative_to(home) or expected_full.relative_to(home).as_posix() != home_rel:
            raise ValueError("login_roots home_rel mismatch")
        return home_rel, None

    digest = entry["hash"]
    if not binding_validation.is_sha256_hex(digest):
        raise ValueError("Invalid external login file hash")
    return None, digest


def load_manifest(
    raw: bytes | None,
    home: Path,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> dict[str, Any]:
    """Parse and validate a user-adapter manifest (schema 1 or 2) with zero regular expressions."""
    if raw is None:
        return {
            "schema": 2,
            "profiles": [],
            "files": {},
            "rules": {},
            "login": {},
            "login_roots": {},
            "hook": None,
            "created_dirs": [],
        }
    plat = sys.platform if platform is None else platform
    try:
        data = json.loads(raw, object_pairs_hook=binding_validation.unique_json_object)
        if not isinstance(data, dict):
            raise ValueError("Manifest must be a JSON object")
        schema = data.get("schema")
        if type(schema) is not int or schema not in (1, 2):
            raise ValueError("Unsupported manifest schema")
        raw_profiles = data["profiles"]
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ValueError("Manifest profiles must be a non-empty list")
        hosts = set(raw_profiles)
        if len(hosts) != len(raw_profiles) or not all(is_valid_host_profile(h) for h in hosts):
            raise ValueError("Invalid profile entry in manifest")
        numbers = {h.split(":", 1)[1] for h in hosts if h != "antigravity"}

        rules = data["rules"]
        login = data["login"]
        if not isinstance(rules, dict) or not isinstance(login, dict):
            raise ValueError("Invalid rules or login table")
        if set(rules.keys()) != numbers or set(login.keys()) != numbers:
            raise ValueError("Rules or login keys mismatch profiles")
        for token in login.values():
            if not binding_validation.is_valid_token(token):
                raise ValueError("Invalid login token in manifest")

        raw_login_roots = data.get("login_roots", {})
        if not isinstance(raw_login_roots, dict) or not set(raw_login_roots.keys()) <= numbers:
            raise ValueError("Invalid login_roots table")

        files = data["files"]
        if not isinstance(files, dict):
            raise ValueError("Invalid files table")

        allowed: set[str] = {f"{BASE}/common-governance.md"}
        if "antigravity" in hosts:
            allowed.update(
                {
                    INTENT,
                    f"{CONFIG}/skills/ghost-alice/SKILL.md",
                    f"{CONFIG}/rules/ghost-alice.md",
                }
            )
        if numbers:
            allowed.add(READER)
            for number in numbers:
                allowed.add(f".aside/u/{number}/skills/ghost-alice/SKILL.md")
                allowed.add(f"{BASE}/aside-{number}.enabled")

        for number, token in login.items():
            if number in raw_login_roots:
                home_rel, _ = _validate_login_root_entry(
                    number, raw_login_roots[number], home, platform=plat
                )
                if home_rel is not None:
                    allowed.add(home_rel)
            else:
                _, login_path, _ = aside_login.entry_with_root(
                    home,
                    number,
                    home / READER,
                    home / f"{BASE}/aside-{number}.enabled",
                    token,
                    platform=plat,
                    env=env,
                    known_folder_fn=known_folder_fn,
                )
                if login_path.is_relative_to(home):
                    allowed.add(login_path.relative_to(home).as_posix())

        if not allowed <= files.keys():
            raise ValueError("Manifest is missing required adapter files")

        # Validate the macOS launchers extension before merging for uniform ownership checks.
        launchers = data.pop("launchers", {})
        expected = expected_launchers(numbers, platform=plat)
        if (
            not isinstance(launchers, dict)
            or not launchers.keys() <= expected
            or not launchers.keys().isdisjoint(files)
        ):
            raise ValueError("Invalid launchers inventory")
        files.update(launchers)
        allowed.update(expected)

        for name, digest in files.items():
            allowed_plugin = "antigravity" in hosts and isinstance(name, str) and name.startswith(PLUGIN_REL_ROOT + "/")
            allowed_skill = isinstance(name, str) and name.startswith(BASE + "/skills/")
            if (
                (name not in allowed and not allowed_skill and not allowed_plugin)
                or not is_safe_rel_path(name)
                or not binding_validation.is_sha256_hex(digest)
            ):
                raise ValueError(f"Invalid file entry in manifest: {name}")

        hook = data["hook"]
        if bool(hook) != ("antigravity" in hosts):
            raise ValueError("Manifest hook state mismatches Antigravity profile")
        checked_items = [*rules.values(), *([hook] if hook else [])]
        for item in checked_items:
            if (
                not isinstance(item, dict)
                or type(item.get("created")) is not bool
                or not binding_validation.is_sha256_hex(item.get("hash"))
            ):
                raise ValueError("Invalid rule or hook metadata in manifest")

        created_dirs = data["created_dirs"]
        if (
            not isinstance(created_dirs, list)
            or any(not isinstance(d, str) for d in created_dirs)
            or not set(created_dirs) <= directories([MANIFEST, *files])
        ):
            raise ValueError("Invalid created_dirs in manifest")

        py_exe = data.get("python_executable")
        if py_exe is not None and (not isinstance(py_exe, str) or not Path(py_exe).is_absolute()):
            raise ValueError("Invalid python_executable in manifest")
        bindings = data.get("python_executables", {})
        families = {host.partition(":")[0] for host in hosts}
        if (not isinstance(bindings, dict) or not set(bindings) <= families
                or any(not isinstance(value, str) or not Path(value).is_absolute() or "\x00" in value
                       for value in bindings.values())):
            raise ValueError("Invalid host Python bindings in manifest")

        data["login_roots"] = dict(raw_login_roots)
        return data
    except (KeyError, AttributeError, ValueError, TypeError) as exc:
        raise ValueError("Invalid user adapter manifest") from exc


def manifest_to_model(data: Mapping[str, Any], *, platform: str | None = None) -> AdapterManifest:
    """Convert a validated manifest dict to an immutable AdapterManifest."""
    numbers = {h.split(":", 1)[1] for h in data.get("profiles", ()) if h != "antigravity"}
    launcher_keys = expected_launchers(numbers, platform=platform)
    all_files = dict(data.get("files", {}))
    launchers = {k: all_files[k] for k in launcher_keys if k in all_files}
    return AdapterManifest(
        schema=int(data.get("schema", 2)),
        profiles=tuple(data.get("profiles", ())),
        files=all_files,
        rules=dict(data.get("rules", {})),
        login=dict(data.get("login", {})),
        hook=dict(data["hook"]) if data.get("hook") else None,
        created_dirs=tuple(data.get("created_dirs", ())),
        launchers=launchers,
        login_roots=dict(data.get("login_roots", {})),
        python_executable=data.get("python_executable"),
        python_executables=dict(data.get("python_executables", {})),
    )
