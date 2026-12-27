"""Transactional adapter applicator with mode-preserving rollback (PX-10) and project-adapter execution."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import atomic_write
import binding_validation
from installer import adapter_inventory, adapter_platform, runner, selection
from installer.adapter_model import (
    PROJECT_AGENTS as AGENTS,
    PROJECT_ASIDE_SYNC as ASIDE_SYNC,
    PROJECT_BEGIN as BEGIN,
    PROJECT_COMMON as COMMON,
    PROJECT_END as END,
    PROJECT_HOOKS as HOOKS,
    PROJECT_HOSTS as HOSTS,
    PROJECT_INTENT as INTENT,
    PROJECT_MANIFEST as MANIFEST,
    PROJECT_OBSERVER as OBSERVER,
    PROJECT_PRIVATE as PRIVATE,
    PROJECT_SAMPLES as SAMPLES,
    AdapterPlan,
)
from installer_assets import path_entry_kind

ROOT = runner.REPO_ROOT


def _repo_root(repo_root: Path | None = None) -> Path:
    return runner.REPO_ROOT if repo_root is None else Path(repo_root)


def _antigravity_project_modules(repo_root: Path | None = None):
    root = str(_repo_root(repo_root))
    if root not in sys.path:
        sys.path.insert(0, root)
    from _shared import antigravity_observation as ag_observe
    from platforms.antigravity import project as ag_hooks
    return ag_hooks, ag_observe


def _get_hooks():
    ag_hooks, _ = _antigravity_project_modules()
    return ag_hooks


def __getattr__(name: str) -> Any:
    if name == "hooks":
        return _get_hooks()
    if name == "ROOT":
        return runner.REPO_ROOT
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_local(path: Path, root: Path) -> bytes | None:
    return adapter_inventory.read_local(path, root)


def write(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink()
    else:
        atomic_write.write_bytes(path, content, follow_symlinks=False)


def cleanup(root: Path, folders: set[str] | frozenset[str]) -> None:
    for name in sorted(folders, key=len, reverse=True):
        with suppress(OSError):
            (root / name).rmdir()


def apply(
    root: Path,
    changes: Mapping[Path, tuple[bytes | None, bytes | None]],
    new_dirs: set[str] | frozenset[str],
    *,
    executables: set[Path] | frozenset[Path] = frozenset(),
    path_roots: Mapping[Path, Path] | None = None,
    write_fn: Callable[[Path, bytes | None], None] | None = None,
) -> None:
    """Re-verify concurrent edits, write atomically with executable modes, and roll back on failure (PX-10)."""
    writer = write if write_fn is None else write_fn
    written: list[Path] = []
    original_modes: dict[Path, int] = {}
    external_roots_created: list[Path] = []
    handles = ExitStack()
    pinned: set[Path] = set()

    def _local_root(target: Path) -> Path:
        return path_roots[target] if path_roots and target in path_roots else root

    def _read_for(target: Path) -> bytes | None:
        local_root = _local_root(target)
        if local_root == root:
            return read_local(target, root)
        return adapter_inventory.read_external_local(target, local_root)

    try:
        for path, (before, after) in changes.items():
            local_root = _local_root(path)
            if not path.is_relative_to(local_root) or ".." in path.parts:
                raise ValueError(f"Invalid adapter path: {path}")
            adapter_platform.hold_write_parent(path, handles, pinned, create=False)
            if _read_for(path) != before:
                raise ValueError(f"Concurrent edit at {path}")
            if local_root != root and after is not None and path_entry_kind(local_root) == "absent":
                external_roots_created.append(local_root)
            if after is not None and path.parent not in pinned:
                adapter_platform.hold_write_parent(path, handles, pinned, create=True)
                if path.parent in pinned and _read_for(path) != before:
                    raise ValueError(f"Concurrent edit at {path}")
            if path in executables and before is not None:
                original_modes[path] = stat.S_IMODE(path.stat().st_mode)
            if path in executables and after is not None:
                atomic_write.write_bytes(path, after, mode=0o700, follow_symlinks=False)
            else:
                writer(path, after)
            written.append(path)
    except BaseException as error:
        for path in reversed(written):
            before, after = changes[path]
            try:
                if _read_for(path) != after:
                    raise ValueError("concurrent edit")
                if path in original_modes:
                    atomic_write.write_bytes(path, before, mode=original_modes[path], follow_symlinks=False)  # type: ignore[arg-type]
                else:
                    writer(path, before)
            except (OSError, ValueError) as failure:
                error.add_note(f"Could not restore {path}: {failure}")
        handles.close()
        cleanup(root, new_dirs)
        for ext_dir in reversed(external_roots_created):
            with suppress(OSError):
                ext_dir.rmdir()
        raise
    finally:
        handles.close()


def apply_plan(root: Path, plan: AdapterPlan) -> None:
    """Execute an AdapterPlan transactionally and remove obsolete empty directories."""
    changes: dict[Path, tuple[bytes | None, bytes | None]] = {}
    path_roots: dict[Path, Path] = {}
    for change in plan.changes:
        changes[change.path] = (change.before, change.after)
        path_roots[change.path] = change.root
    apply(root, changes, plan.new_dirs, executables=plan.executables, path_roots=path_roots)
    cleanup(root, plan.remove_dirs)


def _is_packaged_root(root: Path) -> bool:
    """Return True when `root` is an installed/saved Core package rather than a Git checkout."""
    from installer import source

    resolved = root.resolve()
    if source.saved_package(resolved):
        return True
    if (resolved / ".git").exists():
        return False
    return True


def _packaged_source_files(root: Path) -> list[str]:
    """Verify the catalog before classifying missing project files as retired."""
    from installer import source

    return source.verified_saved_package_files(root)


def payload(*, packaged: bool | None = None, repo_root: Path | None = None) -> dict[str, Path]:
    """Use Core's leaf names and ship tracked + unignored skills plus adapter runtime files."""
    root = _repo_root(repo_root)
    targets = selection.iter_install_targets(list(selection.ALL_SKILLS), source_root=root)
    roots = {t.path.relative_to(root).as_posix(): t.name for t in targets}
    roots["_shared"] = "_shared"
    use_packaged = _is_packaged_root(root) if packaged is None else packaged
    if use_packaged:
        names = _packaged_source_files(root)
    else:
        output = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *roots],
            cwd=root,
            check=True,
            stdout=subprocess.PIPE,
        ).stdout
        names = output.decode("utf-8").split("\0")
    files = {
        COMMON: root / "platforms/common-governance.md",
        OBSERVER: root / "platforms/antigravity/observe.py",
        INTENT: root / "platforms/antigravity/intent.py",
        ASIDE_SYNC: root / "platforms/aside/sync.py",
        ".agents/skills/_shared/reply_traces.py": root / "_shared/reply_traces.py",
        ".agents/skills/_shared/claude_reply.py": root / "_shared/claude_reply.py",
        ".agents/skills/_shared/codex_delegation.py": root / "_shared/codex_delegation.py",
    }
    for name in names:
        if not name:
            continue
        path = Path(name)
        if (
            "tests" in path.parts
            or "__pycache__" in path.parts
            or path.suffix == ".pyc"
            or path.name.startswith("test_")
        ):
            continue
        full = root / path
        if not full.is_file():
            if use_packaged:
                raise ValueError(f"Missing packaged adapter source: {name}")
            continue
        for source_prefix, leaf in roots.items():
            if name.startswith(source_prefix + "/"):
                relative = name[len(source_prefix) + 1:]
                files[f".agents/skills/{leaf}/{relative}"] = full
                break
    if not targets or any(f".agents/skills/{t.name}/SKILL.md" not in files for t in targets):
        raise ValueError("Expected a complete Ghost-ALICE package or Git checkout")
    return files


def instructions(hosts: list[str], *, repo_root: Path | None = None) -> bytes:
    root = _repo_root(repo_root)
    parts = [(root / "platforms" / host / AGENTS).read_bytes().strip() for host in hosts]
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


def _is_valid_project_manifest_file(
    name: object,
    file_hash: object,
    allowed: Mapping[str, Path],
) -> bool:
    """Accept current payload keys and retired safe `.agents/` managed files for forward-compatible removal."""
    if not adapter_inventory.is_safe_rel_path(name) or not isinstance(name, str):
        return False
    if name == MANIFEST:
        return False
    if not (
        name in allowed
        or name.startswith(".agents/skills/")
        or name.startswith(f"{PRIVATE}/")
    ):
        return False
    return binding_validation.is_sha256_hex(file_hash)


def load_project_manifest(raw: bytes | None, allowed: dict[str, Path]) -> dict[str, Any]:
    if raw is None:
        return {"hosts": [], "files": {}, "block": None, "hook": None, "created_dirs": []}
    data = json.loads(raw, object_pairs_hook=binding_validation.unique_json_object)
    if (
        not isinstance(data, dict)
        or data.get("schema") != 1
        or not isinstance(data.get("hosts"), list)
        or not data["hosts"]
        or any(h not in HOSTS for h in data["hosts"])
        or not isinstance(data.get("files"), dict)
        or not all(_is_valid_project_manifest_file(k, v, allowed) for k, v in data["files"].items())
        or COMMON not in data["files"]
        or not isinstance(data.get("created_dirs"), list)
        or any(not isinstance(d, str) for d in data["created_dirs"])
        or not set(data["created_dirs"]) <= directories(data["files"])
        or not isinstance(data.get("block"), str)
        or not data["block"]
        or not isinstance(data.get("agents_created"), bool)
        or not isinstance(data.get("hooks_created"), bool)
        or "hook" not in data
        or bool(data["hook"]) != bool({OBSERVER, INTENT} & data["files"].keys())
        or (data["hook"] and "antigravity" not in data["hosts"])
    ):
        raise ValueError(f"Invalid or incompatible {MANIFEST}")
    return data


load_manifest = load_project_manifest


def run_project(
    project: Path,
    action: str,
    requested: set[str],
    observe: bool | None = None,
    intent: bool | None = None,
    *,
    payload_fn: Callable[[], dict[str, Path]] | None = None,
    write_fn: Callable[[Path, bytes | None], None] | None = None,
    repo_root: Path | None = None,
) -> None:
    """Install, inspect, diagnose, update, repair, or remove Ghost-ALICE project adapters."""
    if action not in ("install", "status", "doctor", "update", "repair", "uninstall"):
        raise ValueError(f"Unsupported project adapter action: {action}")
    root = _repo_root(repo_root)
    ag_hooks, ag_observe = _antigravity_project_modules(root)
    sources = payload(repo_root=root) if payload_fn is None else payload_fn()
    changes: dict[Path, tuple[bytes | None, bytes | None]] = {}

    def read(name: str) -> bytes | None:
        return read_local(project / name, project)

    def plan(name: str, before: bytes | None, after: bytes | None) -> None:
        if before != after:
            changes[project / name] = (before, after)

    raw = read(MANIFEST)
    old = load_project_manifest(raw, sources)
    active = set(old["hosts"])

    if action == "status":
        print("Project adapters:", ", ".join(sorted(active)) or "none")
        if "aside" in active:
            print("Aside input and reply recording: opt-in via", ASIDE_SYNC)
        if "antigravity" in active:
            print("Antigravity observation:", "configured" if OBSERVER in old["files"] else "off")
            print("Antigravity input and reply recording:", "configured" if INTENT in old["files"] else "off")
        return

    if action == "doctor" and not requested <= active:
        raise ValueError("Missing adapters: " + ", ".join(sorted(requested - active)))
    if action == "uninstall" and not requested & active:
        print("Already absent")
        return
    if action in ("update", "repair") and not active and not requested:
        raise ValueError("No project adapters installed")

    selected = active - requested if action == "uninstall" else active | requested
    hosts = sorted(selected)
    untouched = active - requested if requested else set()
    keep_ag = "antigravity" in untouched
    if keep_ag:
        observe = intent = None
    observing = "antigravity" in selected and (OBSERVER in old["files"] if observe is None else observe)
    recording = "antigravity" in selected and (INTENT in old["files"] if intent is None else intent)
    agents = read(AGENTS)
    if action == "repair" and old["block"] and (agents is None or (BEGIN not in agents and END not in agents)):
        prefix, suffix = agents or b"", b""
    else:
        prefix, suffix = split_instructions(agents or b"", old["block"])
    block = instructions(hosts, repo_root=root) if hosts else b""
    created = old.get("agents_created", agents is None)
    updated = prefix + block + suffix
    plan(AGENTS, agents, None if created and not updated else updated)

    hook_hash = None
    hooks_created = False
    samples: list[str] = []
    if not keep_ag and (OBSERVER in old["files"] or observing):
        for event in ag_observe.SUPPORTED_EVENTS:
            name = f"{SAMPLES}/{event}.json"
            sample = read(name)
            if sample is None:
                continue
            if OBSERVER not in old["files"]:
                raise ValueError(f"Unowned observation file: {name}")
            if ag_observe.is_sample(sample, event):
                samples.append(event)
                if not observing:
                    plan(name, sample, None)
    existing_hooks = None
    merged_hooks = None
    if keep_ag:
        hook_hash = old["hook"]
        hooks_created = old["hooks_created"]
    elif old["hook"] or observing or recording:
        existing_hooks = read(HOOKS)
        entry = ag_hooks.configuration(
            project / OBSERVER if observing else None,
            project / INTENT if recording else None,
        )
        hooks_created = old["hooks_created"] if old["hook"] else existing_hooks is None
        prev_hook = old["hook"]
        if action == "repair" and prev_hook and (
            existing_hooks is None
            or ag_hooks.NAME not in json.loads(
                existing_hooks.decode("utf-8-sig"),
                object_pairs_hook=binding_validation.unique_json_object,
            )
        ):
            prev_hook = None
        merged_hooks = ag_hooks.merge(existing_hooks, prev_hook, entry, hooks_created)
        if entry:
            hook_hash = ag_hooks.fingerprint(entry)
        if not entry:
            plan(HOOKS, existing_hooks, merged_hooks)

    resolved_root = root.resolve()
    files: dict[str, str] = {}
    frozen = ({OBSERVER, INTENT} if keep_ag else set()) | ({ASIDE_SYNC} if "aside" in untouched else set())
    files.update({name: old["files"][name] for name in frozen if name in old["files"]})
    for name, source in sources.items():
        if name in frozen:
            continue
        keep = (
            bool(hosts)
            and (name != OBSERVER or observing)
            and (name != INTENT or recording)
            and (name != ASIDE_SYNC or "aside" in selected)
        )
        if name not in old["files"] and (not keep or action == "uninstall"):
            continue
        before = read(name)
        if name in old["files"]:
            if before is None:
                if action != "repair":
                    raise ValueError(f"Missing or edited managed file: {name}")
            elif digest(before) != old["files"][name]:
                raise ValueError(f"Missing or edited managed file: {name}")
        elif before is not None:
            raise ValueError(f"Refusing to overwrite an unowned file: {name}")
        if keep and action == "uninstall":
            # Only install/update/repair can refresh the remaining host's shared payload.
            files[name] = old["files"][name]
            continue
        if keep:
            if not source.resolve(strict=True).is_relative_to(resolved_root) or source.is_symlink():
                raise ValueError(f"Unsafe source file: {source}")
            after = source.read_bytes()
            files[name] = digest(after)
        else:
            after = None
        plan(name, before, after)

    for name in sorted(set(old["files"]) - set(sources) - frozen):
        before = read(name)
        if before is None:
            if action != "repair":
                raise ValueError(f"Missing or edited managed file: {name}")
        elif digest(before) != old["files"][name]:
            raise ValueError(f"Missing or edited managed file: {name}")
        if hosts and action == "uninstall":
            files[name] = old["files"][name]
            continue
        plan(name, before, None)

    if hook_hash and not keep_ag:
        plan(HOOKS, existing_hooks, merged_hooks)
    needed = directories(files)
    owned = set(old["created_dirs"])
    new_dirs = {d for d in needed - owned if path_entry_kind(project / d) == "absent"}
    manifest = {
        "schema": 1,
        "hosts": hosts,
        "files": files,
        "block": digest(block),
        "agents_created": created,
        "hook": hook_hash,
        "hooks_created": bool(hook_hash) and hooks_created,
        "created_dirs": sorted((owned & needed) | new_dirs),
    }
    plan(MANIFEST, raw, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode() if hosts else None)
    if action == "doctor":
        if changes:
            raise ValueError("Update available. Run install for this project.")
    else:
        apply(project, changes, new_dirs, write_fn=write_fn)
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
