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
