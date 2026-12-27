"""Immutable data models, path constants, and effect protocol for user and project adapters.

Dependencies: Python standard library only.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

# Global user-adapter paths (relative to user home).
BASE = ".ghost-alice/adapters"
MANIFEST = f"{BASE}/manifest.json"
READER = f"{BASE}/bin/aside_sync.py"
INTENT = f"{BASE}/bin/intent.py"
CONFIG = ".gemini/config"
HOOKS = f"{CONFIG}/hooks.json"
PLUGIN_NAME = "ghost-alice"
PLUGIN_REL_ROOT = f"{CONFIG}/plugins/{PLUGIN_NAME}"
BEGIN = b"<!-- Ghost-ALICE user adapter begin -->"
END = b"<!-- Ghost-ALICE user adapter end -->"

LOGIN_ROOT_IDS = frozenset({"home", "launch_agents", "xdg_config", "windows_startup"})

# Project-adapter paths (relative to project root).
PROJECT_HOSTS = ("aside", "antigravity")
PROJECT_AGENTS = "AGENTS.md"
PROJECT_PRIVATE = ".agents/ghost-alice"
PROJECT_MANIFEST = f"{PROJECT_PRIVATE}/manifest.json"
PROJECT_COMMON = f"{PROJECT_PRIVATE}/common-governance.md"
PROJECT_OBSERVER = f"{PROJECT_PRIVATE}/observe.py"
PROJECT_INTENT = f"{PROJECT_PRIVATE}/intent.py"
PROJECT_ASIDE_SYNC = f"{PROJECT_PRIVATE}/aside_sync.py"
PROJECT_HOOKS = ".agents/hooks.json"
PROJECT_SAMPLES = f"{PROJECT_PRIVATE}/observations"
PROJECT_BEGIN = b"<!-- Ghost-ALICE project adapters begin -->"
PROJECT_END = b"<!-- Ghost-ALICE project adapters end -->"


@dataclass(frozen=True)
class LoginRootRef:
    """Reference to an OS-approved Aside login file, inside or outside the user home (FS-2)."""

    root_id: str
    root_path: Path
    rel_path: str

    @property
    def full_path(self) -> Path:
        return self.root_path / self.rel_path

    def to_manifest_dict(self, *, home_rel: str | None = None, file_hash: str | None = None) -> dict[str, str]:
        entry: dict[str, str] = {
            "root_id": self.root_id,
            "root_path": str(self.root_path),
            "rel_path": self.rel_path,
        }
        if home_rel is not None:
            entry["home_rel"] = home_rel
        if file_hash is not None:
            entry["hash"] = file_hash
        return entry


@dataclass(frozen=True)
class LoginItemSpec:
    """Planned Aside login item and lifetime token for a single profile."""

    profile: str
    token: str
    lifetime_rel: str
    root_ref: LoginRootRef
    content: bytes
    home_rel: str | None = None


@dataclass(frozen=True)
class AdapterChange:
    """One atomic file creation, update, or removal under a validated root."""

    path: Path
    root: Path
    before: bytes | None
    after: bytes | None
    executable: bool = False


@dataclass(frozen=True)
class AdapterManifest:
    """Validated user-adapter manifest (schema v1 or v2)."""

    schema: int
    profiles: tuple[str, ...]
    files: Mapping[str, str]
    rules: Mapping[str, Mapping[str, Any]]
    login: Mapping[str, str]
    hook: Mapping[str, Any] | None
    created_dirs: tuple[str, ...]
    launchers: Mapping[str, str] = field(default_factory=dict)
    login_roots: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    python_executable: str | None = None
    python_executables: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterInventory:
    """Read-only snapshot of installed user adapters before planning."""

    home: Path
    platform: str
    discovered_profiles: frozenset[str]
    manifest_raw: bytes | None
    manifest: Mapping[str, Any]
    current_files: Mapping[str, bytes | None]
    current_modes: Mapping[str, int | None]
    current_external_login: Mapping[str, bytes | None]
    current_rules: Mapping[str, bytes | None]
    current_hooks: bytes | None
    dir_kinds: Mapping[str, str]
    python_executable: str


@dataclass(frozen=True)
class AdapterPlan:
    """Purely computed installation, repair, update, or removal plan."""

    action: str
    hosts: frozenset[str]
    changes: tuple[AdapterChange, ...]
    new_dirs: frozenset[str]
    remove_dirs: frozenset[str]
    executables: frozenset[Path]
    manifest_data: Mapping[str, Any] | None
    manifest_bytes: bytes | None
    login_tokens: Mapping[str, str]
    rules_profiles: frozenset[str]
    start_profiles: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdapterResult:
    """Summary returned by adapter_install operations."""

    action: str
    hosts: tuple[str, ...]
    login_profiles: tuple[str, ...] = ()
    changed_paths: tuple[Path, ...] = ()
    started_pids: Mapping[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@runtime_checkable
class AdapterEffects(Protocol):
    """OS effect boundary injected into adapter_install."""

    def read_local(self, path: Path, root: Path) -> bytes | None: ...

    def read_external_local(self, path: Path, root: Path) -> bytes | None: ...

    def path_kind(self, path: Path) -> str: ...

    def file_mode(self, path: Path) -> int | None: ...

    def resolve_login_root(self, home: Path, *, platform: str | None = None) -> tuple[str, Path]: ...

    def render_login_entry(
        self,
        home: Path,
        profile: str,
        script: Path,
        lifetime: Path,
        token: str,
        *,
        platform: str | None = None,
        python_executable: str | None = None,
    ) -> tuple[str, Path, bytes]: ...

    def render_macos_launcher(self, interpreter: str) -> bytes: ...

    def check_profile(self, home: Path, profile: str, *, python_executable: str | None = None) -> None: ...

    def start_watcher(
        self,
        home: Path,
        profile: str,
        token: str,
        *,
        python_executable: str | None = None,
    ) -> int: ...
