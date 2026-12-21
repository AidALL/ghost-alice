"""Passive Antigravity project hook. Keep only the latest sample per event."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


INVOCATION_EVENTS = ("PreInvocation", "PostInvocation")
SUPPORTED_EVENTS = ("SessionStart", *INVOCATION_EVENTS, "PreToolUse", "PostToolUse", "Stop")
STOP_REASONS = frozenset({
    "NO_TOOL_CALL", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED",
    "ERROR", "USER_CANCELED", "TERMINAL_STEP_TYPE", "TERMINAL_CUSTOM_HOOK", "INJECTED_RESPONSE",
})
MAX_INPUT = 1024 * 1024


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
        return data == json.dumps(normalized).encode("ascii") + b"\n"
    except (ValueError, RecursionError):
        return False


def save(record: dict) -> None:
    # Never take a path from the hook payload. Replace the sample atomically across concurrent calls.
    base = Path(__file__).absolute().parent
    folder = base / "observations"
    for path in (base.parent, base, folder):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path != folder:
                return
            folder.mkdir(mode=0o700)
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return
    target = folder / (record["event"] + ".json")
    try:
        info = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return
        if not is_sample(target.read_bytes(), record["event"]):
            return
    handle = tempfile.NamedTemporaryFile(dir=folder, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(json.dumps(record).encode("ascii") + b"\n")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def main() -> None:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) <= MAX_INPUT:
            record = normalize_event(json.loads(raw))
            if record:
                save(record)
    except (OSError, ValueError, RecursionError):
        # Diagnostics must never interrupt a tool or request another invocation.
        pass
    print("{}")


if __name__ == "__main__":
    main()
