"""Passive Antigravity project hook. Keep only the latest sample per event."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


MAX_INPUT = 1024 * 1024


def _local_schema_dir() -> Path:
    """Find the shipped schema under isolated Python, independent of the working directory."""
    base = Path(__file__).absolute().parent
    if base.name == "antigravity" and base.parent.name == "platforms":
        root = base.parent.parent
    else:
        root = base.parent / "skills"
    shared = root / "_shared"
    for folder in (base.parent, base, root, shared):
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ImportError("Invalid observation schema directory")
    info = (shared / "antigravity_observation.py").lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ImportError("Invalid observation schema")
    return shared


if __name__ == "__main__":
    try:
        sys.path.insert(0, str(_local_schema_dir()))
        from antigravity_observation import encode_sample, is_sample, normalize_event
    except (ImportError, OSError, SyntaxError):
        # An incomplete project installation must not interrupt the host.
        print("{}")
        raise SystemExit(0)
else:
    from _shared.antigravity_observation import encode_sample, is_sample, normalize_event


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
            handle.write(encode_sample(record))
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
