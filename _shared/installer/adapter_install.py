"""Composition root for global user adapters and explicit project adapters (ARCH-2)."""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from pathlib import Path, PurePath
import sys
import uuid

import ledger_access
from installer import (
    adapter_inventory,
    adapter_plan,
    adapter_platform,
    adapter_transaction,
    aside_participant,
    locations,
    runner,
)
from installer.adapter_model import (
    BASE,
    CONFIG,
    HOOKS,
    INTENT,
    MANIFEST,
    PLUGIN_REL_ROOT,
    READER,
    AdapterChange,
    AdapterEffects,
    AdapterInventory,
    AdapterPlan,
    AdapterResult,
    LoginItemSpec,
    LoginRootRef,
)


def discover(home: Path | None = None) -> set[str]:
    """Discover present Antigravity and Aside Tasks profiles for the current user."""
    return adapter_inventory.discover(home)


def managed(home: Path | None = None) -> bool:
    """Return True when a user-adapter manifest exists under `home`."""
    base_home = locations.home() if home is None else Path(home)
    return (base_home / MANIFEST).is_file()


def _package_version() -> str:
    version_file = runner.REPO_ROOT / "VERSION"
    try:
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    return "0.9.0"


def _render_antigravity_plugin(
    home: Path,
    *,
    python_executable: str,
    version: str,
    platform: str | None = None,
) -> dict[str, bytes] | None:
    """Invoke `platforms.antigravity.plugin.render_plugin_files` when available."""
    repo = str(runner.REPO_ROOT)
    if repo not in sys.path:
        sys.path.insert(0, repo)
    try:
        from platforms.antigravity import plugin as ag_plugin  # type: ignore[import-not-found]
    except ImportError:
        return None
    render_fn = getattr(ag_plugin, "render_plugin_files", None)
    if not callable(render_fn):
        return None
    rendered = render_fn(
        home,
        intent_script=home / INTENT,
        common_governance_path=home / BASE / "common-governance.md",
        version=version,
        python_executable=python_executable,
        platform=platform,
    )
    return adapter_plan.normalize_plugin_files(rendered)


def _runtime_files(hosts: set[str]) -> dict[str, bytes]:
    if not hosts:
        return {}
    files: dict[str, bytes] = {}
    root = runner.REPO_ROOT
    mapping = {adapter_transaction.COMMON: BASE + "/common-governance.md"}
    if "antigravity" in hosts:
        mapping[adapter_transaction.INTENT] = INTENT
    if hosts - {"antigravity"}:
        mapping[adapter_transaction.ASIDE_SYNC] = READER
    resolved_root = root.resolve()
    for key, src in adapter_transaction.payload(packaged=True, repo_root=root).items():
        if key.startswith(".agents/skills/"):
            name = BASE + "/" + key.removeprefix(".agents/")
        elif key in mapping:
            name = mapping[key]
        else:
            continue
        if src.is_symlink() or not src.resolve(strict=True).is_relative_to(resolved_root):
            raise ValueError(f"Unsafe adapter source {src}")
        files[name] = src.read_bytes()
    return files


def _resolve_approved_login_root(
    home: Path,
    *,
    platform: str,
    effects: AdapterEffects,
) -> tuple[str, Path] | None:
    """Resolve the live OS-approved Aside login root, returning None if unavailable (FS-2)."""
    try:
        root_id, root_path = effects.resolve_login_root(home, platform=platform)
    except (OSError, ValueError, RuntimeError):
        return None
    if not isinstance(root_id, str) or not root_id:
        return None
    resolved_path = Path(root_path)
    if not resolved_path.is_absolute() or ".." in resolved_path.parts:
        return None
    return root_id, resolved_path


def _prepare_login_specs(
    home: Path,
    *,
    hosts: set[str],
    old_login: Mapping[str, str],
    platform: str,
    python_executable: str,
    effects: AdapterEffects,
) -> dict[str, LoginItemSpec]:
    specs: dict[str, LoginItemSpec] = {}
    for host in sorted(hosts):
        if host == "antigravity":
            continue
        number = host.split(":", 1)[1]
        token = old_login.get(number) or uuid.uuid4().hex
        lifetime_rel = f"{BASE}/aside-{number}.enabled"
        root_id, target_path, data = effects.render_login_entry(
            home,
            number,
            home / READER,
            home / lifetime_rel,
            token,
            platform=platform,
            python_executable=python_executable,
        )
        root_path = target_path.parent
        rel_path = target_path.name
        home_rel = target_path.relative_to(home).as_posix() if target_path.is_relative_to(home) else None
        specs[number] = LoginItemSpec(
            profile=number,
            token=token,
            lifetime_rel=lifetime_rel,
            root_ref=LoginRootRef(root_id=root_id, root_path=root_path, rel_path=rel_path),
            content=data,
            home_rel=home_rel,
        )
    return specs


def _build_inventory_snapshot(
    home: Path,
    *,
    action: str,
    platform: str,
    python_executable: str,
    effects: AdapterEffects,
    runtime_files: Mapping[str, bytes],
    login_specs: Mapping[str, LoginItemSpec],
    launcher_bytes: Mapping[str, bytes],
    plugin_files: Mapping[str, bytes] | None,
    old: Mapping[str, Any],
    manifest_raw: bytes | None,
    discovered: set[str],
    desired_hosts: set[str] | None = None,
    mutable_hosts: set[str] | None = None,
    untouched_hosts: set[str] | None = None,
    approved_login_root: tuple[str, Path] | None = None,
) -> tuple[AdapterInventory, dict[str, bytes | None], set[str]]:
    previous = set(old["profiles"])
    hosts = (
        (set() if action == "uninstall" else set(discovered))
        if desired_hosts is None
        else set(desired_hosts)
    )
    active_mutable = set(hosts) if mutable_hosts is None else set(mutable_hosts)
    active_untouched = set() if untouched_hosts is None else set(untouched_hosts)
    removed_hosts = previous - hosts
    mutable_aside = {h.split(":", 1)[1] for h in active_mutable if h != "antigravity"}
    untouched_aside = {h.split(":", 1)[1] for h in active_untouched if h != "antigravity"}
    removed_aside = {h.split(":", 1)[1] for h in removed_hosts if h != "antigravity"}
    all_hosts = previous | hosts

    preserved_keys = (
        set()
        if action == "doctor"
        else adapter_plan.preserved_manifest_files(
            old,
            active_untouched,
            final_hosts=hosts,
            mutable_hosts=active_mutable,
            platform=platform,
        )
    )

    candidate_home_files: set[str] = (set(old["files"]) - preserved_keys) | set(runtime_files) | set(launcher_bytes)
    mutable_candidate_files: set[str] = set(runtime_files) | set(launcher_bytes)
    inspected_hosts = hosts if action == "doctor" else active_mutable
    for host in inspected_hosts:
        directory = CONFIG if host == "antigravity" else f".aside/u/{host.split(':', 1)[1]}"
        skill_path = f"{directory}/skills/ghost-alice/SKILL.md"
        candidate_home_files.add(skill_path)
        mutable_candidate_files.add(skill_path)
        if host == "antigravity":
            rule_path = f"{directory}/rules/ghost-alice.md"
            candidate_home_files.add(rule_path)
            mutable_candidate_files.add(rule_path)
    if "antigravity" in inspected_hosts:
        plugin_keys = (
            set(plugin_files)
            if plugin_files is not None
            else {
                f"{PLUGIN_REL_ROOT}/plugin.json",
                f"{PLUGIN_REL_ROOT}/skills/ghost-alice/SKILL.md",
                f"{PLUGIN_REL_ROOT}/rules/ghost-alice.md",
                f"{PLUGIN_REL_ROOT}/hooks.json",
            }
        )
        candidate_home_files.update(plugin_keys)
        mutable_candidate_files.update(plugin_keys)
    for spec in login_specs.values():
        candidate_home_files.add(spec.lifetime_rel)
        mutable_candidate_files.add(spec.lifetime_rel)
        if spec.home_rel is not None:
            candidate_home_files.add(spec.home_rel)
            mutable_candidate_files.add(spec.home_rel)

    current_files: dict[str, bytes | None] = {}
    current_modes: dict[str, int | None] = {}
    mode_profiles = (
        set(old["login"]) | set(login_specs)
        if action == "doctor"
        else (mutable_aside | removed_aside | set(login_specs))
    )
    launcher_keys = adapter_inventory.expected_launchers(mode_profiles, platform=platform)
    for name in sorted(candidate_home_files):
        content = effects.read_local(home / name, home)
        current_files[name] = content
        if name in launcher_keys and content is not None:
            current_modes[name] = effects.file_mode(home / name)

    current_external_login: dict[str, bytes | None] = {}
    current_target_external_login: dict[str, bytes | None] = {}
    unreadable_external_login: set[str] = set()
    old_login_roots = old.get("login_roots", {})
    for number, entry in old_login_roots.items():
        if action != "doctor" and number in untouched_aside:
            continue
        if isinstance(entry, dict) and "hash" in entry:
            ext_root = Path(entry["root_path"])
            ext_path = ext_root / entry["rel_path"]
            matches_live = (
                approved_login_root is not None
                and entry.get("root_id") == approved_login_root[0]
                and ext_root == Path(approved_login_root[1])
            )
            if action == "doctor" or matches_live:
                current_external_login[number] = effects.read_external_local(ext_path, ext_root)
            else:
                try:
                    current_external_login[number] = effects.read_external_local(ext_path, ext_root)
                except (OSError, ValueError):
                    current_external_login[number] = None
                    unreadable_external_login.add(number)
    for number, spec in login_specs.items():
        if spec.home_rel is None:
            content = effects.read_external_local(
                spec.root_ref.full_path, spec.root_ref.root_path
            )
            current_target_external_login[number] = content
            if number not in current_external_login:
                current_external_login[number] = content

    current_rules: dict[str, bytes | None] = {}
    rule_hosts = all_hosts if action == "doctor" else (active_mutable | removed_hosts)
    for host in sorted(rule_hosts):
        if host != "antigravity":
            number = host.split(":", 1)[1]
            current_rules[number] = effects.read_local(home / f".aside/u/{number}/AGENTS.md", home)

    read_hooks = (
        ("antigravity" in all_hosts or bool(old["hook"]))
        if action == "doctor"
        else ("antigravity" in (active_mutable | removed_hosts))
    )
    current_hooks = effects.read_local(home / HOOKS, home) if read_hooks else None

    if action == "doctor":
        needed_dirs = adapter_inventory.directories([MANIFEST, *candidate_home_files]) if hosts else set()
    else:
        needed_dirs = adapter_inventory.directories([MANIFEST, *mutable_candidate_files]) if active_mutable else set()
    dir_kinds = {name: effects.path_kind(home / name) for name in needed_dirs}

    inventory = AdapterInventory(
        home=home,
        platform=platform,
        discovered_profiles=frozenset(discovered),
        manifest_raw=manifest_raw,
        manifest=old,
        current_files=current_files,
        current_modes=current_modes,
        current_external_login=current_external_login,
        current_rules=current_rules,
        current_hooks=current_hooks,
        dir_kinds=dir_kinds,
        python_executable=python_executable,
    )
    return inventory, current_target_external_login, unreadable_external_login


def _build_inventory(
    home: Path,
    *,
    action: str,
    platform: str,
    python_executable: str,
    effects: AdapterEffects,
    runtime_files: Mapping[str, bytes],
    login_specs: Mapping[str, LoginItemSpec],
    launcher_bytes: Mapping[str, bytes],
    plugin_files: Mapping[str, bytes] | None,
    old: Mapping[str, Any],
    manifest_raw: bytes | None,
    discovered: set[str],
    desired_hosts: set[str] | None = None,
) -> AdapterInventory:
    inventory, _, _ = _build_inventory_snapshot(
        home,
        action=action,
        platform=platform,
        python_executable=python_executable,
        effects=effects,
        runtime_files=runtime_files,
        login_specs=login_specs,
        launcher_bytes=launcher_bytes,
        plugin_files=plugin_files,
        old=old,
        manifest_raw=manifest_raw,
        discovered=discovered,
        desired_hosts=desired_hosts,
    )
    return inventory


def _apply_with_watchers(
    home: Path, plan: AdapterPlan, io: AdapterEffects, *, platform: str,
    python_executable: str, removed_profiles: set[str],
) -> dict[str, int]:
    """Stop only after planning. Keep the prior registration until all new readers attest readiness."""
    ghost = home / ".ghost-alice"
    profiles = set(plan.start_profiles) | removed_profiles
    if not profiles:
        adapter_transaction.apply_plan(home, plan)
        return {}
    if ledger_access.read_migration_barrier(ghost, strict=True) is not None:
        raise aside_participant.AsideBlocked("Cannot change Aside readers during ledger migration")

    def registrations():
        result = {}
        for item in aside_participant.participants(ghost, platform=platform):
            if isinstance(item, aside_participant.UnreadableAsideManifestParticipant):
                raise aside_participant.AsideBlocked(item.reason)
            result[item.profile] = item
        return result

    previous = registrations()
    stopping = []
    starting = []
    published = False
    lifetimes = {home / BASE / f"aside-{profile}.enabled": plan.login_tokens[profile].encode()
                 for profile in plan.start_profiles}
    pending = {path: b"pending:" + token for path, token in lifetimes.items()}
    # A continuing consent still transitions through pending. Include the unchanged
    # marker in the transaction so a failed start restores its exact original bytes.
    planned = {change.path for change in plan.changes}
    continuing = tuple(AdapterChange(path, home, token, token) for path, token in lifetimes.items()
                       if path not in planned)
    plan = replace(plan, changes=continuing + plan.changes)
    try:
        for profile in sorted(profiles & previous.keys()):
            item = previous[profile]
            args = (profile, item.lifetime_file, item.token, item.script)
            if item.effects.observe_running(*args):
                if item.effects.active_lifetime(item.lifetime_file, item.token):
                    stopping.append(item)
                retired_active = item.effects.stop(*args)
                if not retired_active and item in stopping:
                    stopping.remove(item)
                if item.effects.observe_running(*args):
                    raise aside_participant.AsideServiceError(
                        f"Aside watcher absence for profile {profile} is unconfirmed", phase="verify-absence"
                    )

        # Stopping removes the old token. Adjust only that known change to the
        # validated inventory; every other file still receives the concurrent-edit check.
        retired = {item.lifetime_file for item in stopping}
        staged_changes = tuple(
            replace(change, before=None if change.path in retired else change.before,
                    after=pending.get(change.path, change.after))
            for change in plan.changes if change.path not in retired or change.after is not None
        )
        adapter_transaction.apply_plan(home, replace(plan, changes=staged_changes))
        published = True
        active = registrations() if plan.start_profiles else {}
        for profile in plan.start_profiles:
            item = active.get(profile)
            if item is None or item.token != plan.login_tokens[profile]:
                raise aside_participant.AsideBlocked(f"Missing or conflicting Aside registration for profile {profile}")
            io.check_profile(home, profile, python_executable=python_executable)
        for profile in plan.start_profiles:
            item = active[profile]
            starting.append(item)
            item.start_ready()
        for item in starting:
            item.enable_writes()
        return {item.profile: item.pid for item in starting}
    except BaseException as exc:
        errors = []
        for item in reversed(starting):
            try:
                item.effects.stop(item.profile, item.lifetime_file, item.token, item.script)
            except Exception as failure:
                errors.append(str(failure))
        if published and not errors:
            try:
                retired_candidates = {item.lifetime_file for item in starting}
                reverse = tuple(
                    replace(change, before=None if change.path in retired_candidates
                            else pending.get(change.path, change.after), after=change.before)
                    for change in reversed(plan.changes)
                    if change.path not in retired_candidates or change.before is not None
                )
                adapter_transaction.apply_plan(home, replace(
                    plan, changes=reverse, new_dirs=plan.remove_dirs, remove_dirs=plan.new_dirs))
            except Exception as failure:
                errors.append(str(failure))
        if not errors:
            for item in reversed(stopping):
                try:
                    if not item.effects.observe_running(item.profile, item.lifetime_file, item.token, item.script):
                        item.start_ready(phase_on_error="rollback", restored=False)
                        item.enable_writes(restored=False)
                except Exception as failure:
                    errors.append(str(failure))
        if errors:
            raise aside_participant.AsideFailure(
                "Aside recovery unconfirmed: " + "; ".join(errors), phase="rollback", restored=False
            ) from exc
        raise


def sync(
    action: str,
    *,
    start: bool = False,
    home: Path | None = None,
    platform: str | None = None,
    python_executable: str | None = None,
    effects: AdapterEffects | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
    target_hosts: Collection[str] | None = None,
) -> AdapterResult | None:
    """Plan all user-adapter changes purely before publishing them transactionally."""
    base_home = locations.home().absolute() if home is None else Path(home).absolute()
    plat = sys.platform if platform is None else platform
    io = (
        adapter_platform.DefaultAdapterEffects(env=env, known_folder_fn=known_folder_fn)
        if effects is None
        else effects
    )
    if action == "uninstall":
        try:
            py_exe = adapter_platform.resolve_adapter_python(python_executable, env=env)
        except ValueError:
            py_exe = (
                str(python_executable)
                if python_executable is not None and Path(python_executable).is_absolute()
                else sys.executable
            )
    else:
        py_exe = adapter_platform.resolve_adapter_python(python_executable, env=env)

    manifest_raw = io.read_local(base_home / MANIFEST, base_home)
    old = adapter_inventory.load_manifest(
        manifest_raw, base_home, platform=plat, env=env, known_folder_fn=known_folder_fn
    )
    previous = set(old["profiles"])
    discovered = discover(base_home)
    target_set = None if target_hosts is None else set(target_hosts)
    hosts = adapter_plan.resolve_target_hosts(action, previous, discovered, target_hosts=target_set)
    if target_set is None:
        mutable_hosts = set(hosts)
        untouched_hosts: set[str] = set()
    else:
        untouched_hosts = {item for item in hosts if adapter_plan.host_family(item) not in target_set}
        mutable_hosts = hosts - untouched_hosts

    if action != "uninstall":
        checked_previous = (
            previous
            if target_set is None
            else {item for item in previous if adapter_plan.host_family(item) in target_set}
        )
        if checked_previous - hosts:
            raise ValueError("Missing user profiles: " + ", ".join(sorted(checked_previous - hosts)))
    if not hosts and not previous:
        return AdapterResult(action=action, hosts=())

    if action == "status":
        print("User adapters:", ", ".join(sorted(previous)) or "none")
        print("Aside recording at sign-in:", ", ".join(old["login"]) or "off")
        return AdapterResult(
            action=action,
            hosts=tuple(sorted(previous)),
            login_profiles=tuple(sorted(old["login"])),
        )

    if action == "doctor":
        inventory = _build_inventory(
            base_home,
            action=action,
            platform=plat,
            python_executable=py_exe,
            effects=io,
            runtime_files={},
            login_specs={},
            launcher_bytes={},
            plugin_files=None,
            old=old,
            manifest_raw=manifest_raw,
            discovered=discovered,
            desired_hosts=hosts,
        )
        profiles_to_check = adapter_plan.diagnose_global(inventory)
        registered_python = old.get("python_executables", {}).get("aside", old.get("python_executable"))
        for number in profiles_to_check:
            io.check_profile(base_home, number, python_executable=registered_python or py_exe)
        print("User adapter files and Aside schema verified:", ", ".join(sorted(hosts)))
        return AdapterResult(
            action=action,
            hosts=tuple(sorted(hosts)),
            login_profiles=tuple(sorted(old["login"])),
        )

    version = _package_version()
    runtime_files = _runtime_files(mutable_hosts)
    login_specs = _prepare_login_specs(
        base_home,
        hosts=mutable_hosts,
        old_login=old["login"],
        platform=plat,
        python_executable=py_exe,
        effects=io,
    )
    launcher_bytes = {
        name: io.render_macos_launcher(py_exe)
        for name in adapter_inventory.expected_launchers(login_specs, platform=plat)
    }
    plugin_files = (
        _render_antigravity_plugin(base_home, python_executable=py_exe, version=version, platform=platform)
        if "antigravity" in mutable_hosts
        else None
    )
    approved_login_root = _resolve_approved_login_root(base_home, platform=plat, effects=io)
    inventory, current_target_external_login, unreadable_external_login = _build_inventory_snapshot(
        base_home,
        action=action,
        platform=plat,
        python_executable=py_exe,
        effects=io,
        runtime_files=runtime_files,
        login_specs=login_specs,
        launcher_bytes=launcher_bytes,
        plugin_files=plugin_files,
        old=old,
        manifest_raw=manifest_raw,
        discovered=discovered,
        desired_hosts=hosts,
        mutable_hosts=mutable_hosts,
        untouched_hosts=untouched_hosts,
        approved_login_root=approved_login_root,
    )
    # A restart preserves only an active installation in the same approved login root.
    # Retired registrations must never let old login items regain access to the reader.
    renew = {
        f"aside:{number}" for number, spec in login_specs.items()
        if number in old["login"] and (
            inventory.current_files.get(spec.lifetime_rel) != spec.token.encode()
            or not adapter_plan._matches_approved_login_root(old.get("login_roots", {}).get(number, {}),
                                                            approved_login_root)
        )
    }
    if renew:
        replacements = _prepare_login_specs(base_home, hosts=renew, old_login={}, platform=plat,
                                            python_executable=py_exe, effects=io)
        for number, replacement in replacements.items():
            if replacement.root_ref != login_specs[number].root_ref:
                raise ValueError("Aside login root changed during planning")
            login_specs[number] = replacement
    plan = adapter_plan.plan_global_sync(
        action,
        inventory,
        runtime_files=runtime_files,
        login_specs=login_specs,
        launcher_bytes=launcher_bytes,
        plugin_files=plugin_files,
        version=version,
        start=start,
        target_hosts=target_set,
        approved_login_root=approved_login_root,
        current_target_external_login=current_target_external_login,
        unreadable_external_login=unreadable_external_login,
    )
    removed = {item.split(":", 1)[1] for item in previous - hosts if item != "antigravity"}
    started_pids = _apply_with_watchers(
        base_home, plan, io, platform=plat, python_executable=py_exe, removed_profiles=removed,
    )
    print("User adapters:", ", ".join(sorted(plan.hosts)) or "none")
    if plan.rules_profiles:
        print("Aside records new eligible project tasks locally at sign-in for profiles", ", ".join(plan.login_tokens))

    warnings = tuple(getattr(plan, "warnings", ()))
    for message in warnings:
        print(message)
    return AdapterResult(
        action=action,
        hosts=tuple(sorted(plan.hosts)),
        login_profiles=tuple(sorted(plan.login_tokens)),
        changed_paths=tuple(change.path for change in plan.changes),
        started_pids=started_pids,
        warnings=tuple(warnings),
    )


def install(ctx, *, target_hosts: Collection[str] | None = None) -> None:
    """Give the desktop adapters their own share of the standard management commands."""
    from installer import selection, transaction

    owner = replace(ctx, platform="adapters")
    if not transaction.publish(owner, transaction._command_targets(owner)).ok:
        raise ValueError("User adapter management commands failed")
    if not transaction.write_install_state_manifest(
        owner,
        locations.record_root() / "adapters",
        True,
        selection.Collected([], [], 0, 0),
    ):
        raise ValueError("User adapter inventory failed")
    sync("install", start=True, target_hosts=target_hosts)


def uninstall(*, target_hosts: Collection[str] | None = None) -> int:
    from installer import report
    from uninstall_cleanup import retire_unused_management

    result = sync("uninstall", target_hosts=target_hosts)
    if result is not None and result.hosts:
        return 0
    failed = False
    for item in retire_unused_management("adapters", locations.install_state_path("adapters")):
        report.emit_removal_item(item)
        failed |= bool(item.get("removal_incomplete"))
    return int(failed)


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
    """Delegate explicit project-adapter actions to adapter_transaction."""
    adapter_transaction.run_project(
        project,
        action,
        requested,
        observe,
        intent,
        payload_fn=payload_fn,
        write_fn=write_fn,
        repo_root=repo_root,
    )
