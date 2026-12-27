#!/usr/bin/env python3
"""Strict hook output session log helpers for Ghost-ALICE."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import install_destination
from session_identity import session_candidates
import state_retention
from source_reference import text_digest
from timestamps import utc_now
from agent_visibility_policy import VISIBLE_DECISIONS
from runtime_config import canonical_agent_visibility_profile as agent_visibility_profile
from typing import Any

_SAFE_COMPONENT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
OBSERVED_DURATION_SOURCES = {"hook-runner", "tool-wrapper", "ledger", "agent-reported"}
_SECRET_TOKENS = frozenset({
    "secret", "secrets", "token", "tokens", "password", "passwords", "passwd",
    "authorization", "cookie", "cookies", "credential", "credentials", "apikey",
    "bearer", "passphrase",
})
_SECRET_BIGRAMS = frozenset({
    ("api", "key"), ("private", "key"), ("access", "key"), ("auth", "header"), ("auth", "token"),
})
_CONTENT_TOKENS = frozenset({
    "prompt", "prompts", "reply", "replies", "response", "responses",
    "message", "messages", "content", "contents", "body", "bodies",
    "stdin", "stdout", "stderr", "text", "transcript",
})
_CONTENT_BIGRAMS = frozenset({
    ("raw", "input"), ("user", "input"), ("assistant", "output"), ("model", "output"),
})
_SAFE_METADATA_SUFFIXES = frozenset({
    "id", "ids", "digest", "hash", "sha256", "count", "len", "length",
    "bytes", "size", "status", "state", "reason", "present", "complete",
    "valid", "ms", "s", "at", "path", "kind", "type", "source", "version",
    "mode", "index",
})


def _safe_text(value: Any) -> str:
    text = str(value or "")
    return "".join(
        f"\\u{ord(character):04x}" if 0xD800 <= ord(character) <= 0xDFFF else character
        for character in text
    )


def _safe_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, dict):
        return {_safe_text(key): _safe_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_safe_json_value(item) for item in value]
    return value


def _replace_unsafe_runs(text: str) -> str:
    out: list[str] = []
    in_unsafe = False
    for ch in text:
        if ch in _SAFE_COMPONENT_CHARS:
            out.append(ch)
            in_unsafe = False
        elif not in_unsafe:
            out.append("-")
            in_unsafe = True
    return "".join(out)


def safe_component(value: str | None, fallback: str = "unknown") -> str:
    text = str(value or "").strip()
    if not text:
        text = fallback
    text = _replace_unsafe_runs(text).strip(".-")
    return text or fallback


def log_path(home: Path | None, platform: str, session_id: str) -> Path:
    base = Path(home) if home is not None else install_destination.home_directory()
    return (
        install_destination.ghost_root(base)
        / "session-logs"
        / safe_component(platform)
        / safe_component(session_id)
        / "strict-hook-output.jsonl"
    )


def session_id_from_payload(
    payload: dict[str, Any], env: dict[str, str] | None = None, *, platform: str | None = None,
) -> str:
    source_env = env or {}
    candidates = session_candidates(platform or source_env.get("GHOST_ALICE_PLATFORM"), payload, source_env)
    return safe_component(str(candidates[0]) if candidates else None)


def _payload_digest(event: dict[str, Any]) -> str:
    if "stdin" in event:
        source = _safe_text(event.get("stdin") or "")
    else:
        safe_event = {key: value for key, value in event.items() if key != "stdin"}
        source = json.dumps(_safe_json_value(safe_event), ensure_ascii=False, sort_keys=True)
    return text_digest(source)


def visible_decision(value: str | None) -> str:
    decision = str(value or "").strip().lower()
    if decision in VISIBLE_DECISIONS:
        return decision
    return "show"


def observed_duration_s(value: Any) -> float | None:
    if value is None:
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    if duration < 0:
        duration = 0.0
    return round(duration, 2)


def observed_duration_source(value: Any) -> str:
    source = str(value or "").strip().lower().replace("_", "-")
    if source in OBSERVED_DURATION_SOURCES:
        return source
    return "agent-reported"


def append_event(home: Path | None, platform: str, session_id: str, event: dict[str, Any]) -> Path:
    safe_platform = safe_component(platform)
    safe_session_id = safe_component(session_id)
    path = log_path(home=home, platform=safe_platform, session_id=safe_session_id)
    first_row = not os.path.exists(path)

    row = {
        "schema_version": "strict-hook-output.v1",
        "ts": utc_now(microseconds=True),
        "platform": safe_platform,
        "session_id": safe_session_id,
        "hook_id": safe_component(str(event.get("hook_id") or event.get("hook") or "unknown")),
        "event": _safe_text(event.get("event") or event.get("hook_event_name") or ""),
        "agent_visibility_profile": agent_visibility_profile(event.get("agent_visibility_profile")),
        "visible_decision": visible_decision(event.get("visible_decision")),
        "exit_code": None if event.get("exit_code", 0) is None else int(event.get("exit_code", 0) or 0),
        "stdout": _safe_text(event.get("stdout") or ""),
        "stderr": _safe_text(event.get("stderr") or ""),
        "payload_digest": _payload_digest(event),
    }
    duration = observed_duration_s(event.get("observed_duration_s"))
    if duration is not None:
        row["observed_duration_s"] = duration
        row["observed_duration_source"] = observed_duration_source(event.get("observed_duration_source"))
    for optional_key in ("surface_item", "model_surface_output", "user_surface_output"):
        if optional_key in event:
            row[optional_key] = _safe_json_value(event[optional_key])
    line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    # This log's retention rule runs on the sessions folder at a session's first row, below, so the append skips it.
    state_retention.append("session-logs", path, line, apply_rule=False)
    if first_row:
        # A new session removes the session folders of every host whose log has been idle for 14 days.
        state_retention.apply("session-logs", path.parents[2], protect=[path.parent])
    return path


def _split_key_tokens(key: str) -> tuple[str, ...]:
    tokens: list[str] = []
    current: list[str] = []
    for ch in key:
        if ch in "_-./: \t":
            if current:
                tokens.append("".join(current).lower())
                current = []
        elif ch.isupper() and current and current[-1].islower():
            tokens.append("".join(current).lower())
            current = [ch]
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current).lower())
    return tuple(tokens)


def _is_forbidden_audit_key(key: str) -> bool:
    tokens = _split_key_tokens(key)
    if not tokens:
        return False
    bigrams = set(zip(tokens, tokens[1:]))
    if any(token in _SECRET_TOKENS for token in tokens) or (bigrams & _SECRET_BIGRAMS):
        return True
    if (any(token in _CONTENT_TOKENS for token in tokens) or (bigrams & _CONTENT_BIGRAMS)):
        return tokens[-1] not in _SAFE_METADATA_SUFFIXES
    return False


def _sanitize_audit_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, Path):
        return _safe_text(str(value))
    if isinstance(value, Mapping):
        return _sanitize_audit_details(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_audit_value(item) for item in value]
    return _safe_text(str(value))


def _sanitize_audit_details(detail_fields: Mapping[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for raw_key, value in detail_fields.items():
        key = _safe_text(raw_key)
        if _is_forbidden_audit_key(key):
            continue
        sanitized[key] = _sanitize_audit_value(value)
    return sanitized


def append_adapter_audit(
    home: Path | None,
    platform: str,
    session_id: str,
    *,
    hook_id: str,
    event: str,
    status: str,
    detail_fields: Mapping[str, Any] | None = None,
) -> Path:
    """Append a structured metadata-only adapter audit record, never storing raw prompts, replies, or secrets."""
    safe_platform = safe_component(platform)
    safe_session_id = safe_component(session_id)
    path = log_path(home=home, platform=safe_platform, session_id=safe_session_id)
    first_row = not os.path.exists(path)

    row: dict[str, Any] = {
        "schema_version": "adapter-audit.v1",
        "ts": utc_now(microseconds=True),
        "platform": safe_platform,
        "session_id": safe_session_id,
        "hook_id": safe_component(hook_id),
        "event": _safe_text(event),
        "status": _safe_text(status),
        "details": _sanitize_audit_details(detail_fields) if detail_fields is not None else {},
    }
    line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    state_retention.append("session-logs", path, line, apply_rule=False)
    if first_row:
        state_retention.apply("session-logs", path.parents[2], protect=[path.parent])
    return path
