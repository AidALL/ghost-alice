"""Pure planning logic for global user adapters (Antigravity 1A plugin + Aside profiles).

PURE MODULE: performs zero filesystem writes, zero subprocess calls, zero OS mutations,
and contains zero regular expressions.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

import binding_validation
import hook_definitions
from installer import adapter_inventory
from installer.adapter_model import (
    BASE,
    BEGIN,
    CONFIG,
    END,
    HOOKS,
    INTENT,
    MANIFEST,
    PLUGIN_NAME,
    PLUGIN_REL_ROOT,
    READER,
    AdapterChange,
    AdapterInventory,
    AdapterPlan,
    LoginItemSpec,
)

ANTIGRAVITY_HOOK_NAME = "ghost-alice"
DEFAULT_PLUGIN_VERSION = "0.9.2"
ANTIGRAVITY_INTENT_EVENTS = ("SessionStart", "PreInvocation", "Stop")


@dataclass(frozen=True)
class PlannedAdapterSync(AdapterPlan):
    """Pure AdapterPlan carrying deferred cleanup and planning warnings."""

    warnings: tuple[str, ...] = ()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def instructions(host: str) -> bytes:
    """Render host-mechanics-only instructions referencing Core's common contract (ARCH-1, W-REQ-1)."""
    body = (
        "Apply the Ghost-ALICE contract at ~/.ghost-alice/adapters/common-governance.md "
        "and read required skills at ~/.ghost-alice/adapters/skills/<name>/SKILL.md. "
        "Keep project instructions. "
    )
    if host == "antigravity":
        body += (
            "Antigravity host mechanics: use the session receipt injected by the installed hook "
            "and note that PreInvocation may fire more than once in the same turn."
        )
    else:
        profile = binding_validation.parse_profile_id(host.split(":", 1)[1])
        body += (
            "Aside host mechanics: when an exact task ID is available and local recording is enabled, "
            "obtain the open turn receipt with `python -I -B -X utf8 "
            f"~/.ghost-alice/adapters/bin/aside_sync.py --profile {profile} "
            "--all-projects --session-id TASK_ID --receipt` (expand ~ to the user home). "
            "Do not start a watcher from these instructions."
        )
    return body.encode("utf-8")


def plan_rules_block(
    raw: bytes | None,
    previous: Mapping[str, Any] | None,
    body: bytes,
) -> tuple[bytes | None, dict[str, Any]]:
    """Splice or remove the managed Aside user-adapter block in AGENTS.md without clobbering edits."""
    text = raw or b""
    block = b"\n\n" + BEGIN + b"\n" + body + b"\n" + END + b"\n" if body else b""
    start = stop = len(text)
    if BEGIN in text or END in text:
        start = text.find(BEGIN) - 2
        stop = text.find(END) + len(END) + 1
        if (
            not previous
            or text.count(BEGIN) != 1
            or text.count(END) != 1
            or start < 0
            or digest(text[start:stop]) != previous["hash"]
        ):
            raise ValueError("Edited or unowned Aside instructions in AGENTS.md")
    created = previous["created"] if previous and BEGIN in text else raw is None
    result = text[:start] + block + text[stop:]
    after = result if result or not created else None
    return after, {"hash": digest(block), "created": created}


def hooks_fingerprint(entry: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()


def antigravity_global_hooks(
    home: Path,
    *,
    python_executable: str,
    platform: str,
) -> dict[str, list[dict[str, Any]]]:
    """Build direct verified Python `-I -B -X utf8` global Antigravity hook handlers (D-5c, W-REQ-1)."""
    os_name = "nt" if platform == "win32" else "posix"
    spec = hook_definitions.ExecutionSpec(
        interpreter=python_executable,
        flags=hook_definitions.ISOLATED_PYTHON_FLAGS,
        script=str(home / INTENT),
        arguments=("--global",),
    )
    command = hook_definitions.serialize_host_command(spec, os_name=os_name)
    handler = {"type": "command", "command": command, "timeout": 5}
    return {event: [dict(handler)] for event in ANTIGRAVITY_INTENT_EVENTS}


def merge_hooks_json(
    raw: bytes | None,
    previous: str | None,
    desired: Mapping[str, Any] | None,
    created: bool,
) -> bytes | None:
    """Splice or remove the managed `ghost-alice` key in hooks.json preserving sibling formatting."""
    text = raw.decode("utf-8") if raw is not None else "{}\n"
    entries = json.loads(text.removeprefix("\ufeff"), object_pairs_hook=binding_validation.unique_json_object)
    if not isinstance(entries, dict):
        raise ValueError(f"Expected a JSON object in {HOOKS}")
    if previous:
        if ANTIGRAVITY_HOOK_NAME not in entries or hooks_fingerprint(entries[ANTIGRAVITY_HOOK_NAME]) != previous:
            raise ValueError("Missing or edited Ghost-ALICE hook")
        old = entries.pop(ANTIGRAVITY_HOOK_NAME)
        if old == desired:
            return raw
        if not entries and created and desired is None:
            return None
        prefix, end = text.rsplit("}", 1)
        suffix = ("," if entries else "") + json.dumps(ANTIGRAVITY_HOOK_NAME) + ":" + json.dumps(old)
        if prefix.endswith(suffix):
            text = prefix.removesuffix(suffix) + "}" + end
        else:
            text = json.dumps(entries, indent=2, ensure_ascii=False) + "\n"
    elif ANTIGRAVITY_HOOK_NAME in entries:
        raise ValueError(f"Unowned {ANTIGRAVITY_HOOK_NAME} entry in {HOOKS}")
    if desired is not None:
        prefix, end = text.rsplit("}", 1)
        entry = ("," if entries else "") + json.dumps(ANTIGRAVITY_HOOK_NAME) + ":" + json.dumps(desired)
        text = prefix + entry + "}" + end
    return text.encode("utf-8")


def host_family(profile_key: str) -> str:
    """Map a manifest profile key (`antigravity` or `aside:<id>`) to its top-level host name."""
    return "antigravity" if profile_key == "antigravity" else profile_key.split(":", 1)[0]


def resolve_target_hosts(
    action: str,
    previous: Collection[str],
    discovered: Collection[str],
    target_hosts: Collection[str] | None = None,
) -> set[str]:
    """Compute the desired managed profile set while preserving untouched adapter hosts (EQ-02)."""
    prev_set = set(previous)
    disc_set = set(discovered)
    if target_hosts is None:
        return set() if action == "uninstall" else disc_set
    target_set = set(target_hosts)
    untouched = {item for item in prev_set if host_family(item) not in target_set}
    if action == "uninstall":
        return untouched
    selected = {item for item in disc_set if host_family(item) in target_set}
    return untouched | selected


def render_default_antigravity_plugin(
    home: Path,
    *,
    python_executable: str,
    platform: str,
    version: str = DEFAULT_PLUGIN_VERSION,
) -> dict[str, bytes]:
    """Render the Antigravity 1A global plugin bundle under `.gemini/config/plugins/ghost-alice/`."""
    body = instructions("antigravity")
    skill_bytes = (
        b"---\nname: ghost-alice\n"
        b"description: Apply Ghost-ALICE governance and locate Core skills for this user.\n"
        b"---\n\n" + body + b"\n"
    )
    rule_bytes = (
        b"---\n"
        b"trigger: always_on\n"
        b"description: Locate the Ghost-ALICE common contract and Core skills for Antigravity.\n"
        b"---\n\n" + body + b"\n"
    )
    plugin_manifest = {
        "name": PLUGIN_NAME,
        "version": version,
        "description": "Ghost-ALICE governance, skills, and session-intent hooks for Antigravity.",
    }
    hooks_payload = {
        ANTIGRAVITY_HOOK_NAME: antigravity_global_hooks(
            home, python_executable=python_executable, platform=platform
        )
    }
    return {
        f"{PLUGIN_REL_ROOT}/plugin.json": (
            json.dumps(plugin_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8"),
        f"{PLUGIN_REL_ROOT}/skills/ghost-alice/SKILL.md": skill_bytes,
        f"{PLUGIN_REL_ROOT}/rules/ghost-alice.md": rule_bytes,
        f"{PLUGIN_REL_ROOT}/hooks.json": (
            json.dumps(hooks_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8"),
    }


def normalize_plugin_files(plugin_files: Mapping[str, bytes]) -> dict[str, bytes]:
    """Normalize plugin file keys so every key is home-relative under `PLUGIN_REL_ROOT`."""
    prefix = PLUGIN_REL_ROOT + "/"
    normalized: dict[str, bytes] = {}
    for key, value in plugin_files.items():
        clean = key if key.startswith(prefix) else prefix + key.lstrip("/")
        if not adapter_inventory.is_safe_rel_path(clean) or not clean.startswith(prefix):
            raise ValueError(f"Unsafe Antigravity plugin path: {key}")
        normalized[clean] = value
    return normalized


def manifest_bytes(data: Mapping[str, Any], *, platform: str) -> bytes:
    """Serialize manifest keeping macOS launchers in their top-level key for backward compatibility."""
    files = dict(data["files"])
    stored = dict(data, files=files)
    launcher_keys = adapter_inventory.expected_launchers(data["login"], platform=platform)
    launchers = {key: files.pop(key) for key in sorted(launcher_keys) if key in files}
    if launchers:
        stored["launchers"] = launchers
    else:
        stored.pop("launchers", None)
    return (json.dumps(stored, sort_keys=True, indent=2) + "\n").encode("utf-8")


def diagnose_global(inventory: AdapterInventory) -> list[str]:
    """Purely diagnose installed user adapter files, permissions, rules, hooks, and external login items."""
    old = inventory.manifest
    previous = set(old["profiles"])
    hosts = set(inventory.discovered_profiles)
    if previous - hosts:
        raise ValueError("Missing user profiles: " + ", ".join(sorted(previous - hosts)))

    missing: set[str] = set(hosts - previous)
    launchers = adapter_inventory.expected_launchers(old["login"], platform=inventory.platform)
    for name, expected in old["files"].items():
        content = inventory.current_files.get(name)
        mode = inventory.current_modes.get(name)
        if (
            content is None
            or digest(content) != expected
            or (name in launchers and mode != 0o700)
        ):
            missing.add(name)

    for number, entry in old.get("login_roots", {}).items():
        if "hash" in entry:
            content = inventory.current_external_login.get(number)
            if content is None or digest(content) != entry["hash"]:
                missing.add(str(Path(entry["root_path"]) / entry["rel_path"]))

    for number, item in old["rules"].items():
        name = f".aside/u/{number}/AGENTS.md"
        text = inventory.current_rules.get(number) or b""
        if BEGIN not in text:
            missing.add(name)
        else:
            plan_rules_block(text, item, b"")

    if old["hook"]:
        content = inventory.current_hooks
        if content is None:
            missing.add(HOOKS)
        else:
            entries = json.loads(
                content.decode("utf-8-sig"),
                object_pairs_hook=binding_validation.unique_json_object,
            )
            if (
                not isinstance(entries, dict)
                or hooks_fingerprint(entries.get(ANTIGRAVITY_HOOK_NAME)) != old["hook"]["hash"]
            ):
                missing.add(HOOKS)

    if missing:
        raise ValueError(
            "Check user adapter files and run --repair for missing files: "
            + ", ".join(sorted(missing)[:5])
        )
    return sorted(old["rules"])


def _is_shared_file(name: str) -> bool:
    return name == f"{BASE}/common-governance.md" or name.startswith(f"{BASE}/skills/")


def _is_antigravity_file(name: str) -> bool:
    return (
        name in (INTENT, f"{CONFIG}/skills/ghost-alice/SKILL.md", f"{CONFIG}/rules/ghost-alice.md")
        or name.startswith(f"{PLUGIN_REL_ROOT}/")
    )


def _aside_profile_files(
    old: Mapping[str, Any],
    number: str,
    *,
    platform: str,
) -> set[str]:
    """Return every manifest `old['files']` key owned by Aside profile `number`."""
    owned = {
        f".aside/u/{number}/skills/ghost-alice/SKILL.md",
        f"{BASE}/aside-{number}.enabled",
    }
    owned.update(adapter_inventory.expected_launchers((number,), platform=platform))
    root_entry = old.get("login_roots", {}).get(number)
    if isinstance(root_entry, Mapping) and isinstance(root_entry.get("home_rel"), str):
        owned.add(root_entry["home_rel"])
    else:
        expected_name = adapter_inventory.expected_login_filename(number, platform=platform)
        for key in old["files"]:
            if Path(key).name == expected_name:
                owned.add(key)
    return owned & set(old["files"])


def preserved_manifest_files(
    old: Mapping[str, Any],
    untouched_hosts: Collection[str],
    *,
    final_hosts: Collection[str],
    mutable_hosts: Collection[str],
    platform: str,
) -> set[str]:
    """Return existing `old['files']` keys that must remain byte/hash/mode immutable (EQ-02)."""
    untouched_set = set(untouched_hosts)
    mutable_set = set(mutable_hosts)
    untouched_aside = {h.split(":", 1)[1] for h in untouched_set if h != "antigravity"}
    mutable_aside = {h.split(":", 1)[1] for h in mutable_set if h != "antigravity"}

    preserved: set[str] = set()
    if "antigravity" in untouched_set:
        preserved.update(key for key in old["files"] if _is_antigravity_file(key))
    for number in untouched_aside:
        preserved.update(_aside_profile_files(old, number, platform=platform))
    if untouched_aside and not mutable_aside and READER in old["files"]:
        preserved.add(READER)
    if final_hosts and not mutable_set:
        preserved.update(key for key in old["files"] if _is_shared_file(key))
    return preserved


def _matches_approved_login_root(
    entry: Mapping[str, Any],
    approved_login_root: tuple[str, Path] | None,
) -> bool:
    """Verify a recorded login root against the current OS location, including in-home roots."""
    if approved_login_root is None:
        return False
    approved_root_id, approved_root_path = approved_login_root
    return (
        entry.get("root_id") == approved_root_id
        and Path(entry["root_path"]) == Path(approved_root_path)
    )


def plan_global_sync(
    action: str,
    inventory: AdapterInventory,
    *,
    runtime_files: Mapping[str, bytes],
    login_specs: Mapping[str, LoginItemSpec],
    launcher_bytes: Mapping[str, bytes],
    plugin_files: Mapping[str, bytes] | None = None,
    version: str = DEFAULT_PLUGIN_VERSION,
    start: bool = False,
    target_hosts: Collection[str] | None = None,
    approved_login_root: tuple[str, Path] | None = None,
    current_target_external_login: Mapping[str, bytes | None] | None = None,
    unreadable_external_login: Collection[str] = (),
) -> PlannedAdapterSync:
    """Compute a complete transactional AdapterPlan purely from inventory and prepared bytes."""
    old = inventory.manifest
    previous = set(old["profiles"])
    target_set = None if target_hosts is None else set(target_hosts)
    final_hosts = resolve_target_hosts(action, previous, inventory.discovered_profiles, target_hosts=target_set)
    if action != "uninstall":
        checked_previous = (
            previous
            if target_set is None
            else {item for item in previous if host_family(item) in target_set}
        )
        if checked_previous - final_hosts:
            raise ValueError("Missing user profiles: " + ", ".join(sorted(checked_previous - final_hosts)))

    if target_set is None:
        mutable_hosts = set(final_hosts)
        untouched_hosts: set[str] = set()
    else:
        untouched_hosts = {item for item in final_hosts if host_family(item) not in target_set}
        mutable_hosts = final_hosts - untouched_hosts
    removed_hosts = previous - final_hosts
    mutable_aside = {h.split(":", 1)[1] for h in mutable_hosts if h != "antigravity"}
    untouched_aside = {h.split(":", 1)[1] for h in untouched_hosts if h != "antigravity"}
    removed_aside = {h.split(":", 1)[1] for h in removed_hosts if h != "antigravity"}

    home = inventory.home
    platform = inventory.platform
    changes_list: list[AdapterChange] = []
    warnings_list: list[str] = []
    planned_paths: set[Path] = set()

    def record_change(path: Path, root: Path, before: bytes | None, after: bytes | None, *, executable: bool = False) -> None:
        if before != after or executable:
            if path in planned_paths:
                return
            planned_paths.add(path)
            changes_list.append(AdapterChange(path=path, root=root, before=before, after=after, executable=executable))

    preserved_keys = preserved_manifest_files(
        old,
        untouched_hosts,
        final_hosts=final_hosts,
        mutable_hosts=mutable_hosts,
        platform=platform,
    )

    files: dict[str, bytes] = {}
    if mutable_hosts:
        for name, content in runtime_files.items():
            if name == INTENT and "antigravity" not in mutable_hosts:
                continue
            if name == READER and not mutable_aside:
                continue
            if name in preserved_keys:
                continue
            files[name] = content

    rules: dict[str, dict[str, Any]] = {}
    login: dict[str, str] = {}
    login_roots: dict[str, dict[str, Any]] = {}
    old_login_roots = old.get("login_roots", {})

    for host in sorted(previous | final_hosts):
        if host in untouched_hosts:
            if host != "antigravity":
                number = host.split(":", 1)[1]
                rules[number] = dict(old["rules"][number])
                login[number] = old["login"][number]
                if number in old_login_roots:
                    login_roots[number] = dict(old_login_roots[number])
            continue

        if host == "antigravity":
            directory = CONFIG
        else:
            number = host.split(":", 1)[1]
            directory = f".aside/u/{number}"
            rules_rel = f"{directory}/AGENTS.md"
            before_rules = inventory.current_rules.get(number)
            after_rules, state = plan_rules_block(
                before_rules,
                old["rules"].get(number),
                instructions(host) if host in mutable_hosts else b"",
            )
            if before_rules != after_rules:
                record_change(home / rules_rel, home, before_rules, after_rules)
            if host in mutable_hosts:
                rules[number] = state
                spec = login_specs[number]
                login[number] = spec.token
        if host in mutable_hosts:
            body = instructions(host)
            files[f"{directory}/skills/ghost-alice/SKILL.md"] = (
                b"---\nname: ghost-alice\n"
                b"description: Apply Ghost-ALICE governance and locate Core skills for this user.\n"
                b"---\n\n" + body + b"\n"
            )
            if host == "antigravity":
                files[f"{directory}/rules/ghost-alice.md"] = body + b"\n"
                rendered_plugin = (
                    normalize_plugin_files(plugin_files)
                    if plugin_files is not None
                    else render_default_antigravity_plugin(
                        home,
                        python_executable=inventory.python_executable,
                        platform=platform,
                        version=version,
                    )
                )
                files.update(rendered_plugin)

    # Plan mutable Aside lifetime files and login items (both in-home and external FS-2 roots).
    external_desired: dict[str, LoginItemSpec] = {}
    for number, spec in sorted(login_specs.items()):
        if number not in mutable_aside:
            continue
        files[spec.lifetime_rel] = spec.token.encode("utf-8")
        if spec.home_rel is not None:
            files[spec.home_rel] = spec.content
            login_roots[number] = spec.root_ref.to_manifest_dict(home_rel=spec.home_rel)
        else:
            external_desired[number] = spec
            login_roots[number] = spec.root_ref.to_manifest_dict(file_hash=digest(spec.content))

    mutable_launchers = adapter_inventory.expected_launchers(
        mutable_aside | removed_aside, platform=platform
    )
    desired_mutable_launchers = adapter_inventory.expected_launchers(
        mutable_aside, platform=platform
    )
    for name, content in launcher_bytes.items():
        if name in desired_mutable_launchers:
            files[name] = content

    hashes: dict[str, str] = {}
    old_home_logins = {entry["home_rel"]: entry for entry in old_login_roots.values() if "home_rel" in entry}

    # Retire previous `.enabled` lifetime files BEFORE touching runtime/scripts (including uninstall).
    for name in sorted(set(files) | old["files"].keys(), key=lambda n: (not n.endswith(".enabled"), n)):
        if name in preserved_keys:
            hashes[name] = old["files"][name]
            continue
        before = inventory.current_files.get(name)
        if (name in old_home_logins and name not in files
                and not _matches_approved_login_root(old_home_logins[name], approved_login_root)):
            warnings_list.append(f"Warning: Preserved Aside login item at {home / name} because its recorded "
                                 "root does not match the current OS-approved login root.")
            continue
        if before is not None and digest(before) != old["files"].get(name):
            raise ValueError(f"Edited or unowned adapter file: {name}")
        if name in files:
            hashes[name] = digest(files[name])
        mode_needs_fix = (
            name in mutable_launchers
            and before is not None
            and name in files
            and inventory.current_modes.get(name) != 0o700
        )
        if mode_needs_fix or before != files.get(name):
            record_change(
                home / name,
                home,
                before,
                files.get(name),
                executable=(name in mutable_launchers),
            )

    # Plan external OS-approved login files outside `home` (FS-2), re-verifying live roots before deletion.
    unreadable_ext = set(unreadable_external_login)
    external_profiles = sorted(
        (set(external_desired) | {n for n, e in old_login_roots.items() if isinstance(e, Mapping) and "hash" in e})
        - untouched_aside
    )
    for number in external_profiles:
        old_entry = old_login_roots.get(number)
        has_old_external = isinstance(old_entry, Mapping) and "hash" in old_entry
        old_hash = old_entry.get("hash") if has_old_external else None
        spec = external_desired.get(number)
        before_old = inventory.current_external_login.get(number)

        if spec is not None:
            same_external_path = (
                has_old_external
                and Path(old_entry["root_path"]) / old_entry["rel_path"] == spec.root_ref.full_path
            )
            if same_external_path:
                if before_old is not None and (old_hash is None or digest(before_old) != old_hash):
                    raise ValueError(f"Edited or unowned adapter file: {spec.root_ref.full_path}")
                if before_old != spec.content:
                    record_change(
                        spec.root_ref.full_path,
                        spec.root_ref.root_path,
                        before_old,
                        spec.content,
                    )
            else:
                if has_old_external:
                    old_root = Path(old_entry["root_path"])
                    old_path = old_root / old_entry["rel_path"]
                    if _matches_approved_login_root(old_entry, approved_login_root):
                        if before_old is not None:
                            if old_hash is None or digest(before_old) != old_hash:
                                raise ValueError(f"Edited or unowned adapter file: {old_path}")
                            record_change(old_path, old_root, before_old, None)
                    elif before_old is not None or number in unreadable_ext:
                        warnings_list.append(
                            f"Warning: Preserved external Aside login item for profile {number} at {old_path} "
                            "because its recorded root does not match the current OS-approved login root."
                        )
                before_new = (
                    current_target_external_login.get(number)
                    if current_target_external_login is not None
                    else (None if has_old_external else before_old)
                )
                if before_new is not None:
                    raise ValueError(f"Edited or unowned adapter file: {spec.root_ref.full_path}")
                if before_new != spec.content:
                    record_change(
                        spec.root_ref.full_path,
                        spec.root_ref.root_path,
                        before_new,
                        spec.content,
                    )
        elif has_old_external:
            old_root = Path(old_entry["root_path"])
            old_path = old_root / old_entry["rel_path"]
            if _matches_approved_login_root(old_entry, approved_login_root):
                if before_old is not None:
                    if old_hash is None or digest(before_old) != old_hash:
                        raise ValueError(f"Edited or unowned adapter file: {old_path}")
                    record_change(old_path, old_root, before_old, None)
            elif before_old is not None or number in unreadable_ext:
                warnings_list.append(
                    f"Warning: Preserved external Aside login item for profile {number} at {old_path} "
                    "because its recorded root does not match the current OS-approved login root."
                )

    # Plan Antigravity global hooks.json (preserving sibling hooks and formatting; never touching if untouched).
    hook_meta: dict[str, Any] | None = None
    if "antigravity" in untouched_hosts:
        hook_meta = dict(old["hook"]) if old.get("hook") else None
    elif "antigravity" in (mutable_hosts | removed_hosts):
        before_hooks = inventory.current_hooks
        entries = (
            {}
            if before_hooks is None
            else json.loads(
                before_hooks.decode("utf-8-sig"),
                object_pairs_hook=binding_validation.unique_json_object,
            )
        )
        if not isinstance(entries, dict):
            raise ValueError("Expected a JSON object in " + HOOKS)
        existing = old["hook"] if ANTIGRAVITY_HOOK_NAME in entries else None
        created = existing["created"] if existing else before_hooks is None
        desired = (
            antigravity_global_hooks(
                home,
                python_executable=inventory.python_executable,
                platform=platform,
            )
            if "antigravity" in mutable_hosts
            else None
        )
        if desired is not None:
            hook_meta = {"hash": hooks_fingerprint(desired), "created": created}
        after_hooks = (
            merge_hooks_json(before_hooks, existing["hash"] if existing else None, desired, created)
            if existing or desired
            else before_hooks
        )
        if before_hooks != after_hooks:
            record_change(home / HOOKS, home, before_hooks, after_hooks)

    owned = set(old["created_dirs"])
    needed = adapter_inventory.directories([MANIFEST, *hashes]) if final_hosts else set()
    mutable_needed = adapter_inventory.directories([MANIFEST, *files]) if mutable_hosts else set()
    new_dirs = frozenset(name for name in mutable_needed if inventory.dir_kinds.get(name, "absent") == "absent")
    remove_dirs = frozenset(owned - needed)

    if final_hosts:
        # All profiles in one host family share its executable. Never rebind a non-target family.
        bindings = {}
        for family in sorted({host_family(host) for host in final_hosts}):
            previous_python = old.get("python_executables", {}).get(family, old.get("python_executable"))
            executable = (inventory.python_executable if any(host_family(h) == family for h in mutable_hosts)
                          else previous_python)
            if executable:
                bindings[family] = executable
        # An Antigravity-only change cannot upgrade a running schema-1 reader or
        # nominate Antigravity's Python as the interpreter for that reader.
        previous_aside = old.get("schema") == 1 and bool(untouched_aside) and "aside" not in bindings
        manifest_python = bindings.get("aside", bindings.get("antigravity"))
        manifest_data: dict[str, Any] | None = {
            "schema": old.get("schema", 2) if previous_aside or not (mutable_hosts or removed_hosts) else 2,
            "profiles": sorted(final_hosts),
            "files": hashes,
            "rules": rules,
            "hook": hook_meta,
            "login": login,
            "login_roots": login_roots,
            "created_dirs": sorted((owned & needed) | set(new_dirs)),
        }
        if manifest_python is not None and not previous_aside:
            manifest_data["python_executable"] = manifest_python
        if bindings:
            manifest_data["python_executables"] = bindings
        if not mutable_hosts and not removed_hosts and not changes_list and inventory.manifest_raw is not None:
            after_manifest: bytes | None = inventory.manifest_raw
        else:
            after_manifest = manifest_bytes(manifest_data, platform=platform)
    else:
        manifest_data = None
        after_manifest = None

    if inventory.manifest_raw != after_manifest:
        record_change(home / MANIFEST, home, inventory.manifest_raw, after_manifest)

    executables = frozenset(home / name for name in mutable_launchers)
    return PlannedAdapterSync(
        action=action,
        hosts=frozenset(final_hosts),
        changes=tuple(changes_list),
        new_dirs=new_dirs,
        remove_dirs=remove_dirs,
        executables=executables,
        manifest_data=manifest_data,
        manifest_bytes=after_manifest,
        login_tokens=dict(login),
        rules_profiles=frozenset(rules),
        start_profiles=tuple(sorted(mutable_aside)) if start else (),
        warnings=tuple(warnings_list),
    )
