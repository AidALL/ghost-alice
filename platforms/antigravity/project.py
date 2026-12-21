"""Generate and merge only Antigravity's project hook entry."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys

from .observe import SUPPORTED_EVENTS

NAME = "ghost-alice"


def configuration(observer: Path) -> dict:
    args = [sys.executable, "-I", "-B", str(observer)]
    if os.name == "nt":
        # cmd expands variables even in quoted paths.
        if any(c in arg for arg in args for c in '"%!\r\n'):
            raise ValueError("Unsafe Windows command path for the optional hook")
        command = f'"{args[0]}" -I -B "{observer}"'
    else:
        command = shlex.join(args)
    handler = {"type": "command", "command": command, "timeout": 5}
    return {
        event: [{"matcher": "*", "hooks": [handler]}] if event.endswith("ToolUse") else [handler]
        for event in SUPPORTED_EVENTS
    }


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
