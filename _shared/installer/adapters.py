"""Backward-compatible façade delegating user-wide desktop integrations to the 6 SRP adapter modules."""
from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

from installer import (
    adapter_install,
    adapter_plan,
    adapter_platform,
    adapter_transaction,
)
from installer.adapter_model import (
    BASE,
    BEGIN,
    CONFIG,
    END,
    HOOKS,
    INTENT,
    MANIFEST,
    PLUGIN_REL_ROOT,
    READER,
)

__all__ = [
    "BASE",
    "BEGIN",
    "CONFIG",
    "END",
    "HOOKS",
    "INTENT",
    "MANIFEST",
    "PLUGIN_REL_ROOT",
    "READER",
    "discover",
    "managed",
    "sync",
    "install",
    "uninstall",
    "_instructions",
    "_shared",
    "_start",
]


def _shared():
    """Return the installer-layer transactional writer module (never imports `scripts`)."""
    return adapter_transaction


def discover() -> set[str]:
    return adapter_install.discover()


def managed() -> bool:
    return adapter_install.managed()


def _instructions(host: str) -> bytes:
    return adapter_plan.instructions(host)


def sync(action: str, *, start: bool = False, target_hosts: Collection[str] | None = None) -> None:
    adapter_install.sync(action, start=start, target_hosts=target_hosts)


def _start(home: Path, number: str, token: str) -> int:
    return adapter_platform.start_watcher(Path(home), number, token)


def install(ctx, *, target_hosts: Collection[str] | None = None) -> None:
    adapter_install.install(ctx, target_hosts=target_hosts)


def uninstall(*, target_hosts: Collection[str] | None = None) -> int:
    return adapter_install.uninstall(target_hosts=target_hosts)
