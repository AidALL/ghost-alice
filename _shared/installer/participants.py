"""Composite publish participant selector and journal recovery factory across Gateway and Aside (ARCH-3)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from installer import aside_participant, gateway_participant
from installer.participant import PublishContext


def all_participants(
    ghost_root: Path | str,
    *,
    effects=None,
    aside_effects=None,
    platform: str | None = None,
    runtime_root: Path | None = None,
) -> list[Any]:
    """Return every active publish participant (Gateway + per-profile Aside watchers)."""
    gateway_list = gateway_participant.participants(
        ghost_root, effects=effects, platform=platform, runtime_root=runtime_root
    )
    aside_list = aside_participant.participants(
        ghost_root, effects=aside_effects, platform=platform, runtime_root=runtime_root
    )
    return [*gateway_list, *aside_list]


def recovery_participants(
    ctx: PublishContext,
    states: dict | None,
    original_record: dict | None,
    *,
    aside_effects=None,
    platform: str | None = None,
) -> list[Any]:
    """Reconstruct BOTH Gateway and every `aside:<profile>` participant from journal checkpoints (ARCH-3)."""
    gateway_list = gateway_participant.recovery_participants(ctx, states, original_record)
    aside_list = aside_participant.recovery_participants(
        ctx, states, original_record, effects=aside_effects, platform=platform
    )
    return [*gateway_list, *aside_list]


def ledger_migration_participants(
    ghost_root: Path | str,
    old_root: Path,
    new_root: Path,
    *,
    effects=None,
    aside_effects=None,
    platform: str | None = None,
) -> tuple[list[Any], str | None]:
    """Collect Gateway and Aside participants for 4-host ledger migration, returning a hold reason if blocked."""
    gw_participants, gw_blocked = gateway_participant.ledger_migration_participants(
        ghost_root, old_root, new_root, effects=effects, platform=platform
    )
    if gw_blocked is not None:
        return [], gw_blocked
    aside_list, aside_blocked = aside_participant.ledger_migration_participants(
        ghost_root, old_root, new_root, effects=aside_effects, platform=platform
    )
    if aside_blocked is not None:
        return [], aside_blocked
    return [*gw_participants, *aside_list], None
