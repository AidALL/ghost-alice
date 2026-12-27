"""Session identity from a host payload and the environment, and the file-name form of an identity.

Dependencies: Python 3.11+ standard library.
"""
from __future__ import annotations

from collections.abc import Sequence

_SAFE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.=-")
MAX_LENGTH = 120
# Every key a host writes its session under, in the order the first match wins.
PAYLOAD_KEYS = ("session_id", "sessionId", "conversation_id", "thread_id", "threadId")


def _replace_unsafe_runs(text: str) -> str:
    out: list[str] = []
    in_unsafe = False
    for ch in text:
        if ch in _SAFE_CHARS:
            out.append(ch)
            in_unsafe = False
        elif not in_unsafe:
            out.append("-")
            in_unsafe = True
    return "".join(out)


def safe_component(value, fallback: str = "unknown") -> str:
    """`value` as a file or folder name: unsafe runs become `-`, edge dots and dashes go, at most MAX_LENGTH characters."""
    text = str(value or "").strip()
    if not text:
        return fallback
    cleaned = _replace_unsafe_runs(text).strip(".-")
    return cleaned[:MAX_LENGTH] or fallback


def is_exact(value) -> bool:
    """An identity Core may write under: non-empty text that safe_component leaves unchanged, within MAX_LENGTH."""
    return (isinstance(value, str) and bool(value) and len(value) <= MAX_LENGTH
            and safe_component(value, "") == value)


def session_candidates(platform, payload, env=None, *, extra_candidates: Sequence[object] = ()) -> list:
    """Every non-empty session value the payload, host-supplied candidates, and then the environment offer."""
    if isinstance(extra_candidates, (str, bytes)):
        raise TypeError("extra_candidates must be a sequence of candidate values, not str or bytes")
    environment = {} if env is None else env
    values = [payload.get(key) for key in PAYLOAD_KEYS]
    values.extend(extra_candidates)
    values.append(environment.get("CODEX_THREAD_ID") if platform == "codex" else None)
    values.append(environment.get("GHOST_ALICE_SESSION_ID"))
    return [value for value in values if value not in (None, "")]


def bound_session(platform, payload, env=None, *, extra_candidates: Sequence[object] = ()) -> str | None:
    """The exact session the host binds; None when it offers none, or offers one Core may not write under."""
    candidates = session_candidates(platform, payload, env, extra_candidates=extra_candidates)
    return candidates[0] if candidates and is_exact(candidates[0]) else None


def host_bound_session(platform, env) -> str:
    """The session the host environment binds a command to: the Codex thread on Codex, else GHOST_ALICE_SESSION_ID; empty when none."""
    bound = env.get("CODEX_THREAD_ID", "") if platform == "codex" else ""
    return bound or env.get("GHOST_ALICE_SESSION_ID", "")
