"""Named launchd executables for the gateway and per-profile Aside readers."""
from __future__ import annotations

from pathlib import Path
import shlex


GATEWAY_NAME = "Ghost-ALICE Context Gateway"


def python_launcher(interpreter: str) -> bytes:
    """Keep the selected Python path (including venv links) and the job's PID and arguments."""
    if not Path(interpreter).is_absolute() or not interpreter.isprintable():
        raise ValueError("A macOS launcher needs an absolute Python path without control characters")
    return f'#!/bin/sh\nexec {shlex.quote(interpreter)} "$@"\n'.encode()


def parse_launcher_interpreter(raw: bytes | None) -> str | None:
    """Extract the absolute Python interpreter path from a managed macOS launcher script."""
    if not isinstance(raw, (bytes, bytearray)):
        return None
    try:
        text = bytes(raw).decode('utf-8')
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if len(lines) != 2 or lines[0] != '#!/bin/sh' or not lines[1].startswith('exec ') or not lines[1].endswith(' "$@"'):
        return None
    try:
        tokens = shlex.split(lines[1], posix=True)
    except ValueError:
        return None
    if len(tokens) != 3 or tokens[0] != 'exec' or tokens[2] != '$@':
        return None
    candidate = tokens[1]
    if not candidate or not candidate.isprintable() or not Path(candidate).is_absolute():
        return None
    return candidate
