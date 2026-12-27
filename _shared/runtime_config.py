#!/usr/bin/env python3
"""Runtime preference config for Ghost-ALICE hooks."""

from __future__ import annotations

import copy
import json
import os
import codex_config_toml as tomllib
from pathlib import Path
import atomic_write
import install_destination
import runtime_resolver
from hook_definitions import SUPPORTED_PLATFORMS
from typing import Any

VALID_AGENT_VISIBILITY_PROFILES = {"strict", "dynamic", "minimal"}
HOOK_NODE_SENTINEL = "__GHOST_ALICE_HOOK_NODE__"
DEFAULT_CONFIG = {
    "schema_version": "ghost-alice-config.v1",
    "agent_visibility": {"profile": "dynamic"},
    "hook_runtime": {"node": {}},
    "strict_session_log": {"mode": "always"},
}


def config_path(home: Path | None = None, *, env=None) -> Path:
    return install_destination.ghost_root(home, env=env) / "config.json"


def canonical_agent_visibility_profile(value: str | None) -> str:
    if value is None:
        return "strict"
    profile = str(value).strip().lower().replace("_", "-")
    if profile in VALID_AGENT_VISIBILITY_PROFILES:
        return profile
    return "strict"


def _default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def _normalized_node_registrations(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        platform: path
        for platform, path in value.items()
        if isinstance(platform, str)
        and platform.strip()
        and isinstance(path, str)
        and path.strip()
    }


def _normalized_python_registrations(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, Any] = {}
    for key, entry in value.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(entry, str) and entry.strip():
            normalized[key] = entry
        elif isinstance(entry, dict) and entry:
            normalized[key] = copy.deepcopy(entry)
    return normalized


def is_usable_node_runtime(resolved: Path) -> bool:
    """Return whether an already-resolved Node candidate can be launched."""
    return runtime_resolver.is_usable_node_executable(
        resolved,
        platform_name=os.name,
        access_fn=os.access,
        x_ok=os.X_OK,
    )


def is_node_executable(path: Path) -> bool:
    return runtime_resolver.is_node_executable_name(path)


def _configured_node_runtime_from_value(value: str | None) -> Path | None:
    text = (value or "").strip().strip('"')
    if not text:
        return None
    candidate = Path(text).expanduser()
    if not is_node_executable(candidate) or not candidate.is_file():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    return resolved if is_usable_node_runtime(resolved) else None


def _registered_node_runtime_path(env: dict[str, str], active_platform: str | None) -> Path | None:
    if active_platform not in SUPPORTED_PLATFORMS:
        return None
    config = load_config(env=env, home=install_destination.home_directory(env))
    hook_runtime = config.get("hook_runtime")
    if not isinstance(hook_runtime, dict):
        return None
    registrations = hook_runtime.get("node")
    if not isinstance(registrations, dict):
        return None
    value = registrations.get(active_platform)
    return _configured_node_runtime_from_value(value if isinstance(value, str) else None)


def node_runtime_candidates(env: dict[str, str], active_platform: str | None) -> list[Path]:
    """Return host-isolated configured runtimes and the first usable PATH runtime in launch order.

    The runner separately authorizes exact paths found under either PATH name;
    only the selected PATH runtime supplies same-file trust to other paths.
    """
    return runtime_resolver.node_runtime_candidates(
        env,
        active_platform,
        registered_path=_registered_node_runtime_path(env, active_platform),
        platform_name=os.name,
        access_fn=os.access,
        x_ok=os.X_OK,
    )


def _codex_configured_node_runtime_paths(env: dict[str, str] | None = None) -> list[Path]:
    """Return usable Node paths configured in Codex `config.toml` (Codex-only, never Claude)."""
    source_env = dict(os.environ if env is None else env)
    cfg_path = runtime_resolver.codex_config_toml_path(source_env)
    raw = runtime_resolver._read_codex_node_path_value(cfg_path)
    if not raw:
        return []
    candidate = Path(raw).expanduser()
    if not is_usable_node_runtime(candidate):
        return []
    try:
        return [candidate.resolve()]
    except OSError:
        return [candidate]


def _apply_env_overrides(config: dict[str, Any], env: dict[str, str]) -> None:
    profile = env.get("GHOST_ALICE_AGENT_VISIBILITY")
    if profile is not None and profile.strip():
        config["agent_visibility"]["profile"] = canonical_agent_visibility_profile(profile)


def _retired_ledger_roots(value: Any, path: Path) -> list[str]:
    if (not isinstance(value, list) or any(not isinstance(root, str) or '\0' in root
            or not Path(root).is_absolute() for root in value)):
        raise ValueError(f'Installation config retired_ledger_roots must be a list of absolute path strings: {path}')
    return list(value)


def load_config(env: dict[str, str] | None = None, home: Path | None = None, *, strict: bool = False) -> dict[str, Any]:
    source_env = env if env is not None else os.environ
    path = config_path(home, env=source_env)
    if not path.exists():
        config = _default_config()
        _apply_env_overrides(config, source_env)
        return config
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        if strict:
            raise
        loaded = {}
    if not isinstance(loaded, dict):
        if strict:
            raise ValueError(f'Installation config is not an object: {path}')
        loaded = {}
    config = _default_config()
    agent_visibility = loaded.get("agent_visibility")
    if isinstance(agent_visibility, dict):
        config["agent_visibility"].update(agent_visibility)
    strict_session_log = loaded.get("strict_session_log")
    if isinstance(strict_session_log, dict):
        config["strict_session_log"].update(strict_session_log)
    hook_runtime = loaded.get("hook_runtime")
    if isinstance(hook_runtime, dict):
        config["hook_runtime"]["node"] = _normalized_node_registrations(
            hook_runtime.get("node")
        )
        if "python" in hook_runtime:
            if isinstance(hook_runtime.get("python"), dict):
                config["hook_runtime"]["python"] = _normalized_python_registrations(
                    hook_runtime.get("python")
                )
            elif strict:
                raise ValueError(f'Installation config hook_runtime.python must be an object: {path}')
    if isinstance(loaded.get("install_locations"), dict):
        config["install_locations"] = loaded["install_locations"]
    elif strict and "install_locations" in loaded:
        raise ValueError(f'Installation config install_locations must be an object: {path}')
    if 'retired_ledger_roots' in loaded:
        try:
            config['retired_ledger_roots'] = _retired_ledger_roots(loaded['retired_ledger_roots'], path)
        except ValueError:
            if strict:
                raise
    if "ledger_migration_barrier" in loaded:
        barrier = loaded["ledger_migration_barrier"]
        if isinstance(barrier, dict):
            config["ledger_migration_barrier"] = copy.deepcopy(barrier)
        elif barrier is not None and strict:
            raise ValueError(f'Installation config ledger_migration_barrier must be an object: {path}')
    config["schema_version"] = "ghost-alice-config.v1"
    config["agent_visibility"]["profile"] = canonical_agent_visibility_profile(
        config["agent_visibility"].get("profile")
    )
    config["agent_visibility"].pop("enabled", None)
    config["strict_session_log"] = {"mode": "always"}
    _apply_env_overrides(config, source_env)
    return config


# The installer's hook writer calls these four names; each calls `atomic_write` when it runs.
def _resolve_symlink_target(path: Path) -> Path:
    return atomic_write.link_target(path)


def _atomic_write_destination(path: Path) -> Path:
    return atomic_write.destination(path)


def _atomic_write_bytes(path: Path, contents: bytes) -> None:
    atomic_write.write_bytes(path, contents)


def _atomic_write_json(path: Path, data: Any) -> None:
    atomic_write.write_json(path, data)


def prepare_config(config: dict[str, Any], path: Path) -> dict[str, Any]:
    """Merge and normalize settings for this exact file without writing it."""
    normalized = load_config(env={'GHOST_ALICE_GHOST_ROOT': str(path.parent)}, strict=True)
    if isinstance(config.get("install_locations"),dict):
        normalized.setdefault("install_locations",{}).update(config["install_locations"])
    if 'retired_ledger_roots' in config:
        normalized['retired_ledger_roots'] = _retired_ledger_roots(config['retired_ledger_roots'], path)
    if "ledger_migration_barrier" in config:
        barrier = config["ledger_migration_barrier"]
        if barrier is None:
            normalized.pop("ledger_migration_barrier", None)
        elif isinstance(barrier, dict):
            normalized["ledger_migration_barrier"] = copy.deepcopy(barrier)
        else:
            raise ValueError(f'Installation config ledger_migration_barrier must be an object: {path}')
    agent_visibility = config.get("agent_visibility")
    if isinstance(agent_visibility, dict):
        normalized["agent_visibility"].update(agent_visibility)
    strict_session_log = config.get("strict_session_log")
    if isinstance(strict_session_log, dict):
        normalized["strict_session_log"].update(strict_session_log)
    hook_runtime = config.get("hook_runtime")
    if isinstance(hook_runtime, dict):
        if isinstance(hook_runtime.get("node"), dict):
            normalized["hook_runtime"]["node"].update(
                _normalized_node_registrations(hook_runtime["node"])
            )
        if isinstance(hook_runtime.get("python"), dict):
            existing_python = normalized["hook_runtime"].get("python")
            merged_python = dict(existing_python) if isinstance(existing_python, dict) else {}
            merged_python.update(_normalized_python_registrations(hook_runtime["python"]))
            normalized["hook_runtime"]["python"] = merged_python
    normalized["agent_visibility"]["profile"] = canonical_agent_visibility_profile(
        normalized["agent_visibility"].get("profile")
    )
    normalized["agent_visibility"].pop("enabled", None)
    normalized["strict_session_log"] = {"mode": "always"}
    return normalized


def save_config(config: dict[str, Any], home: Path | None = None) -> Path:
    path = config_path(home)
    install_destination.assert_mutation_path(path)
    normalized = prepare_config(config, path)
    atomic_write.write_json(path, normalized)
    return path
