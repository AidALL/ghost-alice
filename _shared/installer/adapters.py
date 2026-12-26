"""Place user-wide desktop integrations without editing a workspace or an application bundle."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from installer import aside_login, locations, runner
from installer_assets import path_entry_kind
from macos_launcher import python_launcher

BASE = ".ghost-alice/adapters"
MANIFEST = f"{BASE}/manifest.json"
READER = f"{BASE}/bin/aside_sync.py"
INTENT = f"{BASE}/bin/intent.py"
CONFIG = ".gemini/config"
HOOKS = f"{CONFIG}/hooks.json"
PROFILE = r"0|[1-9][0-9]*"
BEGIN = b"<!-- Ghost-ALICE user adapter begin -->"
END = b"<!-- Ghost-ALICE user adapter end -->"


def _shared():
    # Load the common writer only from the package being installed.
    root = str(runner.REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts import project_adapters
    return project_adapters


def _directory(home, name):
    path = home
    for part in Path(name).parts:
        path /= part
        if path_entry_kind(path) != "directory":
            return False
    return True


def discover() -> set[str]:
    home = locations.home()
    profiles = set()
    if any(_directory(home, ".gemini/" + name) for name in ("antigravity", "antigravity-ide", "antigravity-cli")):
        profiles.add("antigravity")
    if _directory(home, ".aside/u"):
        for path in (home / ".aside/u").iterdir():
            if re.fullmatch(PROFILE, path.name) and path_entry_kind(path) == "directory":
                profiles.add("aside:" + path.name)
    return profiles


def managed() -> bool:
    return (locations.home() / MANIFEST).is_file()


def _instructions(host):
    body = ("Apply the Ghost-ALICE user contract at ~/.ghost-alice/adapters/common-governance.md "
            "before actionable work. Read the required skills at ~/.ghost-alice/adapters/skills/<name>/SKILL.md. "
            "Keep project instructions. Use only the current session's verified receipt for ledger writes. ")
    if host == "antigravity":
        body += ("Verify the hook's input event before recording an interpretation. "
                 "An invocation may repeat within the same turn.")
    else:
        body += ("If the exact task ID is available and the user enabled recording, obtain its open receipt with "
                 "\x60python -B ~/.ghost-alice/adapters/bin/aside_sync.py --profile " + host.split(":")[1] +
                 " --all-projects --session-id TASK_ID --receipt\x60. Expand ~ to the user home. "
                 "Never infer a task ID from recency or start a watcher from these instructions.")
    return body.encode()


def _rules(raw, previous, body, writer):
    text = raw or b""
    block = b"\n\n" + BEGIN + b"\n" + body + b"\n" + END + b"\n" if body else b""
    start = stop = len(text)
    if BEGIN in text or END in text:
        start, stop = text.find(BEGIN) - 2, text.find(END) + len(END) + 1
        if (not previous or text.count(BEGIN) != 1 or text.count(END) != 1 or start < 0 or
                writer.digest(text[start:stop]) != previous["hash"]):
            raise ValueError("Edited or unowned Aside instructions in AGENTS.md")
    created = previous["created"] if previous and BEGIN in text else raw is None
    result = text[:start] + block + text[stop:]
    return (result if result or not created else None), dict(hash=writer.digest(block), created=created)


def _login(home, number, token):
    lifetime = f"{BASE}/aside-{number}.enabled"
    path, data = aside_login.entry(home, number, home / READER, home / lifetime, token)
    return {lifetime: token.encode(), path.relative_to(home).as_posix(): data}


def _launchers(numbers):
    if sys.platform != "darwin":
        return set()
    return {aside_login.launcher(Path(READER), number).as_posix() for number in numbers}


def _manifest_bytes(data):
    """Keep the login file list readable by installed versions that predate named launchers."""
    files = dict(data["files"])
    stored = dict(data, files=files)
    launchers = {key: files.pop(key) for key in _launchers(data["login"]) if key in files}
    if launchers:
        stored["launchers"] = launchers
    return (json.dumps(stored, sort_keys=True, indent=2) + "\n").encode()


def _load(raw, home, writer):
    if raw is None:
        return dict(profiles=[], files={}, rules={}, login={}, hook=None, created_dirs=[])
    try:
        data = json.loads(raw, object_pairs_hook=writer.hooks.unique_object)
        hosts = set(data["profiles"])
        if (data["schema"] != 1 or not hosts or not isinstance(data["profiles"], list) or
                not all(re.fullmatch(r"antigravity|aside:(?:" + PROFILE + ")", h) for h in hosts)):
            raise ValueError
        numbers = {h.split(":")[1] for h in hosts if h != "antigravity"}
        if set(data["rules"].keys()) != numbers or set(data["login"].keys()) != numbers:
            raise ValueError
        allowed = {READER, INTENT, f"{BASE}/common-governance.md"}
        if "antigravity" in hosts:
            allowed.update({f"{CONFIG}/skills/ghost-alice/SKILL.md", f"{CONFIG}/rules/ghost-alice.md"})
        for number in numbers:
            allowed.add(f".aside/u/{number}/skills/ghost-alice/SKILL.md")
        for number, token in data["login"].items():
            allowed.update(_login(home, number, token))
        if not numbers:
            allowed.remove(READER)
        if "antigravity" not in hosts:
            allowed.remove(INTENT)
        if not allowed <= data["files"].keys():
            raise ValueError
        # Check the extension before combining both sets for the ordinary ownership checks.
        launchers = data.pop("launchers", {})
        expected = _launchers(numbers)
        if (not isinstance(launchers, dict) or not launchers.keys() <= expected
                or not launchers.keys().isdisjoint(data["files"])):
            raise ValueError
        data["files"].update(launchers)
        allowed.update(expected)
        for name, digest in data["files"].items():
            if (name not in allowed and not name.startswith(BASE + "/skills/") or
                    any(part in ("", ".", "..") or re.search(r'[:\\\x00]', part) for part in name.split("/")) or
                    not re.fullmatch("[0-9a-f]{64}", digest)):
                raise ValueError
        if bool(data["hook"]) != ("antigravity" in hosts):
            raise ValueError
        for item in [*data["rules"].values(), *([data["hook"]] if data["hook"] else [])]:
            if not isinstance(item["created"], bool) or not re.fullmatch("[0-9a-f]{64}", item["hash"]):
                raise ValueError
        if not set(data["created_dirs"]) <= writer.directories([MANIFEST, *data["files"]]):
            raise ValueError
        return data
    except (KeyError, AttributeError, ValueError, TypeError) as exc:
        raise ValueError("Invalid user adapter manifest") from exc


def _runtime(hosts, writer):
    if not hosts:
        return {}
    files = {}
    mapping = {writer.COMMON: BASE + "/common-governance.md"}
    if "antigravity" in hosts:
        mapping[writer.INTENT] = INTENT
    if hosts - {"antigravity"}:
        mapping[writer.ASIDE_SYNC] = READER
    for key, src in writer.payload(packaged=True).items():
        if key.startswith(".agents/skills/"):
            name = BASE + "/" + key.removeprefix(".agents/")
        elif key in mapping:
            name = mapping[key]
        else:
            continue
        if src.is_symlink() or not src.resolve(strict=True).is_relative_to(writer.ROOT):
            raise ValueError(f"Unsafe adapter source {src}")
        files[name] = src.read_bytes()
    return files


def _check(home, number):
    try:
        result = subprocess.run([sys.executable, "-I", "-B", str(home / READER), "--profile", number,
                                 "--check-profile"], cwd=home, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Aside profile {number} did not respond") from exc
    if result.returncode:
        raise ValueError(f"Aside profile {number} is unavailable or incompatible. Check state.db and the reader version.")


def sync(action: str, *, start: bool = False) -> None:
    """Plan all changes before publishing them under the installer's lock."""
    writer = _shared()
    home = locations.home().absolute()
    changes = {}

    def read(name):
        return writer.read_local(home / name, home)

    def plan(name, before, after):
        if before != after:
            changes[home / name] = before, after

    raw = read(MANIFEST)
    old = _load(raw, home, writer)
    previous = set(old["profiles"])
    hosts = set() if action == "uninstall" else discover()
    if action != "uninstall" and previous - hosts:
        raise ValueError("Missing user profiles: " + ", ".join(sorted(previous - hosts)))
    if not hosts and not previous:
        return
    if action == "status":
        print("User adapters:", ", ".join(sorted(previous)) or "none")
        print("Aside recording at sign-in:", ", ".join(old["login"]) or "off")
        return
    if action == "doctor":
        # Diagnose the installed inventory, independent of line endings or changes in a checkout.
        missing = hosts - previous
        launchers = _launchers(old["login"])
        for name, expected in old["files"].items():
            content = read(name)
            if (content is None or writer.digest(content) != expected or
                    name in launchers and stat.S_IMODE((home / name).stat().st_mode) != 0o700):
                missing.add(name)
        for number, item in old["rules"].items():
            name = f".aside/u/{number}/AGENTS.md"
            text = read(name) or b""
            if BEGIN not in text:
                missing.add(name)
            else:
                _rules(text, item, b"", writer)
        if old["hook"]:
            content = read(HOOKS)
            if content is None:
                missing.add(HOOKS)
            else:
                entries = json.loads(content.decode("utf-8-sig"), object_pairs_hook=writer.hooks.unique_object)
                if not isinstance(entries, dict) or writer.hooks.fingerprint(entries.get(writer.hooks.NAME)) != old["hook"]["hash"]:
                    missing.add(HOOKS)
        if missing:
            raise ValueError("Check user adapter files and run --repair for missing files: " + ", ".join(sorted(missing)[:5]))
        for number in old["rules"]:
            _check(home, number)
        print("User adapter files and Aside schema verified:", ", ".join(sorted(hosts)))
        return
    login = {}
    files = _runtime(hosts, writer)
    rules = {}
    for host in sorted(previous | hosts):
        if host == "antigravity":
            directory = CONFIG
        else:
            number = host.split(":")[1]
            directory = ".aside/u/" + number
            name = directory + "/AGENTS.md"
            before = read(name)
            after, state = _rules(before, old["rules"].get(number),
                                  _instructions(host) if host in hosts else b"", writer)
            plan(name, before, after)
            if host in hosts:
                rules[number] = state
                login[number] = (old["login"].get(number) if not start else None) or uuid.uuid4().hex
        if host in hosts:
            body = _instructions(host)
            files[directory + "/skills/ghost-alice/SKILL.md"] = (
                b"---\nname: ghost-alice\ndescription: Apply Ghost-ALICE governance and locate Core skills for this user.\n---\n\n"
                + body + b"\n")
            if host == "antigravity":
                files[directory + "/rules/ghost-alice.md"] = body + b"\n"
    for number, token in login.items():
        files.update(_login(home, number, token))
    for name in _launchers(login):
        files[name] = python_launcher(sys.executable)

    launchers = _launchers(login.keys() | old["login"].keys())
    hashes = {}
    # Retire the previous watcher before changing its runtime, including on uninstall.
    for name in sorted(set(files) | old["files"].keys(), key=lambda n: (not n.endswith(".enabled"), n)):
        before = read(name)
        if before is not None and writer.digest(before) != old["files"].get(name):
            raise ValueError(f"Edited or unowned adapter file: {name}")
        if name in files:
            hashes[name] = writer.digest(files[name])
        if (name in launchers and before is not None and name in files
                and stat.S_IMODE((home / name).stat().st_mode) != 0o700):
            changes[home / name] = before, files[name]
        else:
            plan(name, before, files.get(name))

    hook = None
    if "antigravity" in previous | hosts:
        hooks = writer.hooks
        before = read(HOOKS)
        entries = {} if before is None else json.loads(before.decode("utf-8-sig"), object_pairs_hook=hooks.unique_object)
        if not isinstance(entries, dict):
            raise ValueError("Expected a JSON object in " + HOOKS)
        existing = old["hook"] if hooks.NAME in entries else None
        created = existing["created"] if existing else before is None
        desired = None
        if "antigravity" in hosts:
            desired = hooks.configuration(None, home / INTENT)
            for handlers in desired.values():
                handlers[0]["command"] += " --global"
            hook = dict(hash=hooks.fingerprint(desired), created=created)
        after = hooks.merge(before, existing["hash"] if existing else None, desired, created) if existing or desired else before
        plan(HOOKS, before, after)

    owned = set(old["created_dirs"])
    needed = writer.directories([MANIFEST, *files]) if hosts else set()
    new = {name for name in needed if path_entry_kind(home / name) == "absent"}
    data = dict(schema=1, profiles=sorted(hosts), files=hashes, rules=rules, hook=hook, login=login,
                created_dirs=sorted((owned & needed) | new))
    plan(MANIFEST, raw, _manifest_bytes(data) if hosts else None)
    writer.apply(home, changes, new, executables={home / name for name in launchers})
    writer.cleanup(home, owned - needed)
    print("User adapters:", ", ".join(sorted(hosts)) or "none")
    if rules:
        print("Aside records new eligible project tasks locally at sign-in for profiles", ", ".join(login))
    if start:
        for number, token in login.items():
            try:
                _check(home, number)
            except ValueError as error:
                print(f"Warning: {error} The reader will retry and skip unsupported records.")
            _start(home, number, token)


def _start(home, number, token):
    """Start now as well as at next login. A replacement or uninstall invalidates the old token."""
    argv = aside_login.command(Path(sys.executable), number, home / READER, home / BASE / f"aside-{number}.enabled", token)
    command = list(map(str, argv))
    # The reader must not inherit a lock or a session from an installer or a calling agent.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GHOST_ALICE_")}
    options = dict(creationflags=subprocess.CREATE_NEW_CONSOLE) if os.name == "nt" else dict(start_new_session=True)
    process = subprocess.Popen(command, cwd=home, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    try:
        code = process.wait(timeout=.4)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise ValueError(f"Aside reader for profile {number} stopped at launch (exit {code})")
    print(f"Aside reader for profile {number} started (PID {process.pid})")


def install(ctx):
    """Give the desktop adapters their own share of the standard management commands."""
    from dataclasses import replace
    from installer import selection, transaction
    owner = replace(ctx, platform="adapters")
    if not transaction.publish(owner, transaction._command_targets(owner)).ok:
        raise ValueError("User adapter management commands failed")
    if not transaction.write_install_state_manifest(owner, locations.record_root() / "adapters", True,
                                                    selection.Collected([], [], 0, 0)):
        raise ValueError("User adapter inventory failed")
    sync("install", start=True)


def uninstall():
    from installer import report
    from uninstall_cleanup import retire_unused_management
    sync("uninstall")
    failed = False
    for item in retire_unused_management("adapters", locations.install_state_path("adapters")):
        report.emit_removal_item(item)
        failed |= bool(item.get("removal_incomplete"))
    return int(failed)
