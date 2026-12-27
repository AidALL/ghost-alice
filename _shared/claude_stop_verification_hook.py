#!/usr/bin/env python3
"""Report the Stop observation to the host without requesting another answer."""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_SHARED_DIR = str(Path(__file__).resolve().parent)
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)
from stop_notice import ENV_FILE, build_stop_notice, record_notice
from hook_input import parse_json_object, read_stdin_utf8
from hook_definitions import SUPPORTED_PLATFORMS


def _read_hook_input() -> dict[str, Any]:
    try:
        raw = read_stdin_utf8()
    except Exception:
        return {}
    try:
        return parse_json_object(raw)
    except json.JSONDecodeError:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--platform', choices=SUPPORTED_PLATFORMS, default='claude')
    args = parser.parse_args()
    message = build_stop_notice(args.platform, _read_hook_input(), os.environ)
    if path := os.environ.get(ENV_FILE):
        # Only standalone callers can request a file. The native runner clears this variable.
        message = record_notice(message, path, os.environ)
    output: dict[str, Any] = {'continue': True, 'stop_notice': message}
    if message['state'] == 'notice':
        output['systemMessage'] = message['text']
    # The runner sends the host only continue and systemMessage, and keeps this whole output in the hook log.
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
