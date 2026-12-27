"""Antigravity observation events and the exact sample format shared by the installer and hook."""
import json


INVOCATION_EVENTS = ("PreInvocation", "PostInvocation")
SUPPORTED_EVENTS = ("SessionStart", *INVOCATION_EVENTS, "PreToolUse", "PostToolUse", "Stop")
STOP_REASONS = frozenset({
    "NO_TOOL_CALL", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED",
    "ERROR", "USER_CANCELED", "TERMINAL_STEP_TYPE", "TERMINAL_CUSTOM_HOOK", "INJECTED_RESPONSE",
})


def normalize_event(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    event = payload.get("hookEventName")
    if not isinstance(event, str) or event not in SUPPORTED_EVENTS:
        return None
    record = {"event": event}
    if event in INVOCATION_EVENTS:
        invocation = payload.get("invocationNum")
        if type(invocation) is int and invocation >= 0:
            record["invocation"] = invocation
    elif event == "Stop":
        reason = payload.get("terminationReason")
        record["reason"] = reason if isinstance(reason, str) and reason in STOP_REASONS else "UNKNOWN"
        if isinstance(payload.get("fullyIdle"), bool):
            record["fullyIdle"] = payload["fullyIdle"]
    return record


def encode_sample(record: dict) -> bytes:
    return json.dumps(record).encode("ascii") + b"\n"


def is_sample(data: bytes, event: str) -> bool:
    """Recognize only the exact output of this observer before replacing or cleaning up a file."""
    try:
        sample = json.loads(data)
        if not isinstance(sample, dict):
            return False
        normalized = normalize_event({
            "hookEventName": event,
            "terminationReason": sample.get("reason"),
            "invocationNum": sample.get("invocation"),
            "fullyIdle": sample.get("fullyIdle"),
        })
        return normalized is not None and data == encode_sample(normalized)
    except (ValueError, RecursionError):
        return False
