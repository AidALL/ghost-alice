"""Install, inspect, update, repair, or remove Ghost-ALICE adapters in one explicit project.

Thin CLI wrapper delegating all adapter logic to `_shared/installer/adapter_install.py`
and `_shared/installer/adapter_transaction.py` (ARCH-2).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "_shared") not in sys.path:
    sys.path.insert(0, str(ROOT / "_shared"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import install_destination  # noqa: E402
from installer import adapter_install, adapter_transaction  # noqa: E402
from platforms.antigravity import project as hooks  # noqa: E402

HOSTS = adapter_transaction.HOSTS
AGENTS = adapter_transaction.AGENTS
PRIVATE = adapter_transaction.PRIVATE
MANIFEST = adapter_transaction.MANIFEST
COMMON = adapter_transaction.COMMON
OBSERVER = adapter_transaction.OBSERVER
INTENT = adapter_transaction.INTENT
ASIDE_SYNC = adapter_transaction.ASIDE_SYNC
HOOKS = adapter_transaction.HOOKS
SAMPLES = adapter_transaction.SAMPLES
BEGIN = adapter_transaction.BEGIN
END = adapter_transaction.END

digest = adapter_transaction.digest
payload = adapter_transaction.payload
instructions = adapter_transaction.instructions
split_instructions = adapter_transaction.split_instructions
directories = adapter_transaction.directories
load_manifest = adapter_transaction.load_project_manifest
read_local = adapter_transaction.read_local
write = adapter_transaction.write
cleanup = adapter_transaction.cleanup
apply = adapter_transaction.apply


def run(project: Path, action: str, requested: set[str], observe: bool | None, intent: bool | None = None) -> None:
    """Delegate project adapter execution while forwarding module-level `payload` and `write` hooks."""
    adapter_install.run_project(
        project,
        action,
        requested,
        observe,
        intent,
        payload_fn=payload,
        write_fn=write,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "doctor", "update", "repair", "uninstall"))
    parser.add_argument("hosts", nargs="+", choices=HOSTS)
    parser.add_argument("--project", type=Path, required=True, help="Existing project directory")
    parser.add_argument(
        "--observe",
        action=argparse.BooleanOptionalAction,
        help="Enable or disable passive Antigravity hooks",
    )
    parser.add_argument(
        "--intent",
        action=argparse.BooleanOptionalAction,
        help="Record verified Antigravity user prompts in the Core ledger",
    )
    args = parser.parse_args()
    if (args.observe is not None or args.intent is not None) and (
        args.action not in ("install", "update") or "antigravity" not in args.hosts
    ):
        parser.error("Changing hooks requires install antigravity")
    try:
        project = args.project.resolve(strict=True)
        if not project.is_dir() or project in (Path.home().resolve(), project.parent):
            raise ValueError("Choose a project directory other than home or a filesystem root")
        if args.action in ("status", "doctor"):
            run(project, args.action, set(args.hosts), args.observe, args.intent)
        else:
            lock = install_destination.assert_mutation_path(project / ".ghost-alice-adapter.lock")
            lock.mkdir()
            try:
                run(project, args.action, set(args.hosts), args.observe, args.intent)
            finally:
                lock.rmdir()
    except (OSError, ValueError, subprocess.CalledProcessError, RecursionError) as error:
        print(f"Project adapters: {error}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            print(note, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
