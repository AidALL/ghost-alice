"""Install, inspect or remove Ghost-ALICE adapters in one explicit project."""
from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "_shared"), str(ROOT)]

import atomic_write
import install_destination
from installer import selection
from installer_assets import path_entry_kind
from platforms.antigravity import project as hooks
from platforms.antigravity.observe import SUPPORTED_EVENTS, is_sample

HOSTS = ("aside", "antigravity")
AGENTS = "AGENTS.md"
PRIVATE = ".agents/ghost-alice"
MANIFEST = f"{PRIVATE}/manifest.json"
COMMON = f"{PRIVATE}/common-governance.md"
OBSERVER = f"{PRIVATE}/observe.py"
INTENT = f"{PRIVATE}/intent.py"
ASIDE_SYNC = f"{PRIVATE}/aside_sync.py"
HOOKS = ".agents/hooks.json"
SAMPLES = f"{PRIVATE}/observations"
BEGIN = b"<!-- Ghost-ALICE project adapters begin -->"
END = b"<!-- Ghost-ALICE project adapters end -->"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def payload(*, packaged: bool = False) -> dict[str, Path]:
    """Use Core's leaf names and ship tracked skills plus the named adapter runtime files."""
    targets = selection.iter_install_targets(list(selection.ALL_SKILLS), source_root=ROOT)
    roots = {t.path.relative_to(ROOT).as_posix(): t.name for t in targets}
    roots["_shared"] = "_shared"
    if packaged:
        from installer.source import _version_source_files
        names = _version_source_files(ROOT)
    else:
        output = subprocess.run(
            ["git", "ls-files", "-z", "--", *roots], cwd=ROOT, check=True, stdout=subprocess.PIPE,
        ).stdout
        names = output.decode("utf-8").split("\0")
    files = {
        COMMON: ROOT / "platforms/common-governance.md",
        OBSERVER: ROOT / "platforms/antigravity/observe.py",
        INTENT: ROOT / "platforms/antigravity/intent.py",
        ASIDE_SYNC: ROOT / "platforms/aside/sync.py",
        ".agents/skills/_shared/reply_traces.py": ROOT / "_shared/reply_traces.py",
        ".agents/skills/_shared/claude_reply.py": ROOT / "_shared/claude_reply.py",
        ".agents/skills/_shared/codex_delegation.py": ROOT / "_shared/codex_delegation.py",
    }
    for name in names:
        if not name:
            continue
        path = Path(name)
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        for source, leaf in roots.items():
            if name.startswith(source + "/"):
                relative = name[len(source) + 1:]
                files[f".agents/skills/{leaf}/{relative}"] = ROOT / path
                break
    if not targets or any(f".agents/skills/{t.name}/SKILL.md" not in files for t in targets):
        raise ValueError("Expected a complete Ghost-ALICE Git checkout")
    return files


def instructions(hosts: list[str]) -> bytes:
    parts = [(ROOT / "platforms" / host / AGENTS).read_bytes().strip() for host in hosts]
    return b"\n\n" + BEGIN + b"\n" + b"\n\n".join(parts) + b"\n" + END + b"\n"


def split_instructions(raw: bytes, previous: str | None) -> tuple[bytes, bytes]:
    if not previous:
        if BEGIN in raw or END in raw:
            raise ValueError("Unowned project adapter block in AGENTS.md")
        return raw, b""
    if raw.count(BEGIN) != 1 or raw.count(END) != 1:
        raise ValueError("Missing or duplicate project adapter block in AGENTS.md")
    start = raw.index(BEGIN) - 2
    end = raw.index(END) + len(END) + 1
    if start < 0 or digest(raw[start:end]) != previous:
        raise ValueError("Edited project adapter block in AGENTS.md")
    return raw[:start], raw[end:]


def directories(files) -> set[str]:
    result = {parent.as_posix() for name in files for parent in Path(name).parents if parent != Path(".")}
    if OBSERVER in files:
        result.add(SAMPLES)
    return result


def load_manifest(raw: bytes | None, allowed: dict[str, Path]) -> dict:
    if raw is None:
        return {"hosts": [], "files": {}, "block": None, "hook": None, "created_dirs": []}
    data = json.loads(raw, object_pairs_hook=hooks.unique_object)
    if (not isinstance(data, dict) or data.get("schema") != 1
            or not isinstance(data.get("hosts"), list) or not data["hosts"]
            or any(h not in HOSTS for h in data["hosts"])
            or not isinstance(data.get("files"), dict)
            or not set(data["files"]) <= allowed.keys()
            or COMMON not in data["files"]
            or not isinstance(data.get("created_dirs"), list)
            or any(not isinstance(d, str) for d in data["created_dirs"])
            or not set(data["created_dirs"]) <= directories(data["files"])
            or not isinstance(data.get("block"), str) or not data["block"]
            or not isinstance(data.get("agents_created"), bool)
            or not isinstance(data.get("hooks_created"), bool)
            or "hook" not in data or bool(data["hook"]) != bool({OBSERVER, INTENT} & data["files"].keys())
            or (data["hook"] and "antigravity" not in data["hosts"])):
        raise ValueError(f"Invalid or incompatible {MANIFEST}")
    return data


def read_local(path: Path, project: Path) -> bytes | None:
    """Check each entry before reading through it, including Windows junctions."""
    current = project
    for part in path.relative_to(project).parts:
        current /= part
        kind = path_entry_kind(current)
        if kind == "absent":
            return None
        if current == path and kind == "non-directory" and current.is_file():
            return current.read_bytes()
        if kind != "directory" or current == path:
            raise ValueError(f"Unexpected {kind} at {current}")
    raise ValueError("Expected a file below the project root")


def write(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink()
    else:
        atomic_write.write_bytes(path, content)


def cleanup(project: Path, folders: set[str]) -> None:
    for name in sorted(folders, key=len, reverse=True):
        with suppress(OSError):
            (project / name).rmdir()


def apply(project: Path, changes: dict[Path, tuple[bytes | None, bytes | None]], new_dirs: set[str],
          *, executables: set[Path] | frozenset[Path] = frozenset()) -> None:
    """Check again for concurrent edits, and undo completed writes if a later one fails."""
    written = []
    original_modes = {}
    try:
        for path, (before, after) in changes.items():
            if read_local(path, project) != before:
                raise ValueError(f"Concurrent edit at {path}")
            if path in executables and before is not None:
                original_modes[path] = stat.S_IMODE(path.stat().st_mode)
            if path in executables and after is not None:
                atomic_write.write_bytes(path, after, mode=0o700)
            else:
                write(path, after)
            written.append(path)
    except BaseException as error:
        for path in reversed(written):
            before, after = changes[path]
            try:
                if read_local(path, project) != after:
                    raise ValueError("concurrent edit")
                if path in original_modes:
                    atomic_write.write_bytes(path, before, mode=original_modes[path])
                else:
                    write(path, before)
            except (OSError, ValueError) as failure:
                error.add_note(f"Could not restore {path}: {failure}")
        cleanup(project, new_dirs)
        raise


def run(project: Path, action: str, requested: set[str], observe: bool | None, intent: bool | None = None) -> None:
    sources = payload()
    changes = {}

    def read(name):
        return read_local(project / name, project)

    def plan(name, before, after):
        if before != after:
            changes[project / name] = (before, after)

    raw = read(MANIFEST)
    old = load_manifest(raw, sources)
    active = set(old["hosts"])
    if action == "doctor" and not requested <= active:
        raise ValueError("Missing adapters: " + ", ".join(sorted(requested - active)))
    if action == "uninstall" and not requested & active:
        print("Already absent")
        return
    selected = active - requested if action == "uninstall" else active | requested
    hosts = sorted(selected)
    observing = "antigravity" in selected and (OBSERVER in old["files"] if observe is None else observe)
    recording = "antigravity" in selected and (INTENT in old["files"] if intent is None else intent)
    agents = read(AGENTS)
    prefix, suffix = split_instructions(agents or b"", old["block"])
    block = instructions(hosts) if hosts else b""
    created = old.get("agents_created", agents is None)
    updated = prefix + block + suffix
    plan(AGENTS, agents, None if created and not updated else updated)

    hook_hash = None
    hooks_created = False
    samples = []
    if OBSERVER in old["files"] or observing:
        for event in SUPPORTED_EVENTS:
            name = f"{SAMPLES}/{event}.json"
            sample = read(name)
            if sample is None:
                continue
            if OBSERVER not in old["files"]:
                raise ValueError(f"Unowned observation file: {name}")
            if is_sample(sample, event):
                samples.append(event)
                if not observing:
                    plan(name, sample, None)
    if old["hook"] or observing or recording:
        existing = read(HOOKS)
        entry = hooks.configuration(project / OBSERVER if observing else None, project / INTENT if recording else None)
        hooks_created = old["hooks_created"] if old["hook"] else existing is None
        merged = hooks.merge(existing, old["hook"], entry, hooks_created)
        if entry:
            hook_hash = hooks.fingerprint(entry)
        if not entry:
            plan(HOOKS, existing, merged)

    files = {}
    for name, source in sources.items():
        keep = (bool(hosts) and (name != OBSERVER or observing) and (name != INTENT or recording)
                and (name != ASIDE_SYNC or "aside" in selected))
        if name not in old["files"] and (not keep or action == "uninstall"):
            continue
        before = read(name)
        if name in old["files"]:
            if before is None or digest(before) != old["files"][name]:
                raise ValueError(f"Missing or edited managed file: {name}")
        elif before is not None:
            raise ValueError(f"Refusing to overwrite an unowned file: {name}")
        if keep and action == "uninstall":
            # Only install can refresh the remaining host's shared payload.
            files[name] = old["files"][name]
            continue
        if keep:
            if not source.resolve(strict=True).is_relative_to(ROOT) or source.is_symlink():
                raise ValueError(f"Unsafe source file: {source}")
            after = source.read_bytes()
            files[name] = digest(after)
        else:
            after = None
        plan(name, before, after)

    if hook_hash:
        plan(HOOKS, existing, merged)
    needed = directories(files)
    owned = set(old["created_dirs"])
    new_dirs = {d for d in needed - owned if path_entry_kind(project / d) == "absent"}
    manifest = {
        "schema": 1, "hosts": hosts, "files": files, "block": digest(block),
        "agents_created": created, "hook": hook_hash, "hooks_created": bool(hook_hash) and hooks_created,
        "created_dirs": sorted((owned & needed) | new_dirs),
    }
    plan(MANIFEST, raw, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode() if hosts else None)
    if action == "doctor":
        if changes:
            raise ValueError("Update available. Run install for this project.")
    else:
        apply(project, changes, new_dirs)
        cleanup(project, owned - needed)
    print("Project adapters:", ", ".join(hosts) or "none")
    if "aside" in hosts:
        print("Aside input and reply recording: opt-in via", ASIDE_SYNC)
    if "antigravity" in hosts:
        print("Antigravity observation:", "configured" if observing else "off")
        print("Antigravity input and reply recording:", "configured" if recording else "off")
    if action == "doctor":
        if observing:
            print("Local samples:", ", ".join(samples) or "none")
        print("Project files match. Host adoption is unverified.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "doctor", "uninstall"))
    parser.add_argument("hosts", nargs="+", choices=HOSTS)
    parser.add_argument("--project", type=Path, required=True, help="Existing project directory")
    parser.add_argument("--observe", action=argparse.BooleanOptionalAction,
                        help="Enable or disable passive Antigravity hooks")
    parser.add_argument("--intent", action=argparse.BooleanOptionalAction,
                        help="Record verified Antigravity user prompts in the Core ledger")
    args = parser.parse_args()
    if (args.observe is not None or args.intent is not None) and (
            args.action != "install" or "antigravity" not in args.hosts):
        parser.error("Changing hooks requires install antigravity")
    try:
        project = args.project.resolve(strict=True)
        if not project.is_dir() or project in (Path.home().resolve(), project.parent):
            raise ValueError("Choose a project directory other than home or a filesystem root")
        if args.action == "doctor":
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
