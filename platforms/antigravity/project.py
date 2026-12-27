"""Generate and merge only Antigravity's project hook entry."""
from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
import sys

from _shared.antigravity_observation import SUPPORTED_EVENTS

NAME = "ghost-alice"


def _hook_definitions():
    try:
        import hook_definitions
        return hook_definitions
    except ImportError:
        shared_dir = Path(__file__).resolve().parents[2] / "_shared"
        if shared_dir.is_dir():
            shared_str = str(shared_dir)
            if shared_str not in sys.path:
                sys.path.insert(0, shared_str)
            import hook_definitions
            return hook_definitions
        raise


def handler(
    script: Path,
    *,
    python_executable: str | Path | None = None,
    extra_args: Sequence[str] = (),
    os_name: str | None = None,
) -> dict:
    if isinstance(extra_args, (str, bytes)):
        raise TypeError("extra_args must be a sequence of strings, not str or bytes")
    arg_tuple = tuple(extra_args)
    for item in arg_tuple:
        if not isinstance(item, str):
            raise TypeError(f"extra_args entries must be str, got {type(item).__name__}")
    interpreter = str(sys.executable if python_executable is None else python_executable)
    hd = _hook_definitions()
    spec = hd.ExecutionSpec(
        interpreter=interpreter,
        flags=hd.ISOLATED_PYTHON_FLAGS,
        script=str(script),
        arguments=arg_tuple,
    )
    command = hd.serialize_host_command(spec, os_name=os.name if os_name is None else os_name)
    return {"type": "command", "command": command, "timeout": 5}


def configuration(
    observer: Path | None,
    intent: Path | None = None,
    *,
    python_executable: str | Path | None = None,
    extra_args: Sequence[str] = (),
    os_name: str | None = None,
) -> dict | None:
    entries = {}
    if observer:
        sample = handler(observer, python_executable=python_executable, os_name=os_name)
        for event in SUPPORTED_EVENTS:
            entries[event] = [{"matcher": "*", "hooks": [sample]}] if event.endswith("ToolUse") else [sample]
    if intent:
        intent_entry = handler(intent, python_executable=python_executable, extra_args=extra_args, os_name=os_name)
        for event in ("SessionStart", "PreInvocation", "Stop"):
            entries.setdefault(event, []).append(dict(intent_entry))
    return entries or None


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def fingerprint(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


def merge(raw: bytes | None, previous: str | None, desired: dict | None, created: bool) -> bytes | None:
    """Splice in a single named entry. Preserve sibling formatting on an unchanged round trip."""
    text = raw.decode("utf-8") if raw is not None else "{}\n"
    entries = json.loads(text.removeprefix("\ufeff"), object_pairs_hook=unique_object)
    if not isinstance(entries, dict):
        raise ValueError("Expected an object in .agents/hooks.json")
    if previous:
        if NAME not in entries or fingerprint(entries[NAME]) != previous:
            raise ValueError("Missing or edited Ghost-ALICE hook")
        old = entries.pop(NAME)
        if old == desired:
            return raw
        if not entries and created and desired is None:
            return None
        prefix, end = text.rsplit("}", 1)
        suffix = ("," if entries else "") + json.dumps(NAME) + ":" + json.dumps(old)
        if prefix.endswith(suffix):
            text = prefix.removesuffix(suffix) + "}" + end
        else:
            # Another editor reformatted the object or added entries.
            text = json.dumps(entries, indent=2, ensure_ascii=False) + "\n"
    elif NAME in entries:
        raise ValueError("Unowned ghost-alice entry in .agents/hooks.json")
    if desired is not None:
        prefix, end = text.rsplit("}", 1)
        entry = ("," if entries else "") + json.dumps(NAME) + ":" + json.dumps(desired)
        text = prefix + entry + "}" + end
    return text.encode("utf-8")
