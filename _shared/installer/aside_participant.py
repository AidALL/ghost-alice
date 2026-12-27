"""The Aside watcher participant: stops, verifies, and restores per-profile Aside watchers around publishes.

Implements the four `installer.participant.Participant` hooks (`before_publish`, `after_publish`,
`before_restore`, `after_restore`), resource-overlap judgment (`affects`), staged restart lifecycle
(`stopped -> started -> ready -> write_enabled`), and journal checkpoint recovery under `aside:<profile>`.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import errno
import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Protocol, runtime_checkable

import atomic_write
import binding_validation
import ledger_access
from installer import adapter_inventory, adapter_platform, aside_legacy, aside_login
from installer.adapter_model import BASE, MANIFEST, READER
from installer.participant import PublishContext

STAGE_STOPPED = "stopped"
STAGE_STARTED = "started"
STAGE_READY = "ready"
STAGE_WRITE_ENABLED = "write_enabled"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _host(platform: str | None) -> str:
    return sys.platform if platform is None else platform


class AsideParticipantError(RuntimeError):
    """Structured participant error carrying exit_code, code, outcome, and phase."""

    def __init__(self, message: str, *, code: str, outcome: str, phase: str, exit_code: int):
        super().__init__(message)
        self.code = code
        self.outcome = outcome
        self.phase = phase
        self.exit_code = exit_code


class AsideBlocked(AsideParticipantError):
    def __init__(self, message: str, *, phase: str = "preflight"):
        super().__init__(message, code="ASIDE_BLOCKED", outcome="blocked", phase=phase, exit_code=2)


class AsideServiceError(AsideParticipantError):
    def __init__(self, message: str, *, phase: str = "stop"):
        super().__init__(message, code="ASIDE_SERVICE_UNCONFIRMED", outcome="service-error", phase=phase, exit_code=3)


class AsideFailure(AsideParticipantError):
    def __init__(self, message: str, *, phase: str = "publish", restored: bool = True):
        code = "ASIDE_PUBLISH_FAILED" if restored else "ASIDE_RECOVERY_UNCONFIRMED"
        exit_code = 4 if restored else 5
        super().__init__(message, code=code, outcome="failed", phase=phase, exit_code=exit_code)


@runtime_checkable
class AsideWatcherEffects(Protocol):
    """OS effect boundary for observing, stopping, and restarting an Aside watcher process."""

    def observe_running(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool: ...

    def active_lifetime(self, lifetime_file: Path, token: str) -> bool: ...

    def stop(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool: ...

    def write_lifetime(self, lifetime_file: Path, token: str) -> None: ...

    def start(
        self,
        home: Path,
        profile: str,
        token: str,
        script: Path,
        lifetime_file: Path,
        python_executable: str | None = None,
    ) -> int: ...

    def confirm_ready(
        self,
        home: Path,
        profile: str,
        pid: int,
        script: Path,
        lifetime_file: Path,
        token: str,
    ) -> bool: ...

    def enable_writes(self, ghost_root: Path, profile: str, lifetime_file: Path, token: str) -> None: ...


def _same_path_text(candidate: str, target: Path, *, windows: bool) -> bool:
    if not candidate:
        return False
    if windows:
        norm_cand = ntpath.normcase(ntpath.normpath(candidate.replace("/", "\\")))
        norm_target = ntpath.normcase(ntpath.normpath(str(target).replace("/", "\\")))
        return norm_cand == norm_target
    if os.path.normpath(candidate) == os.path.normpath(str(target)):
        return True
    try:
        cand_path = Path(candidate)
        if cand_path.exists() and target.exists():
            return cand_path.resolve() == target.resolve()
    except OSError:
        pass
    return False


def _matches_watcher_tokens(
    tokens: Sequence[str],
    *,
    profile: str,
    lifetime_file: Path,
    script: Path,
    token: str | None = None,
    windows: bool = False,
    previous: aside_legacy.PreviousReader | None = None,
) -> bool:
    # The installer and sign-in launcher share this exact invocation. A script name
    # appearing in some other command's arguments does not identify a watcher.
    options = ["-I", "-B"] if previous else ["-I", "-B", "-X", "utf8"]
    args = tokens[1 + len(options):]
    return (
        len(args) == 8
        and list(tokens[1:1 + len(options)]) == options
        and _same_path_text(args[0], script, windows=windows)
        and list(args[1:5]) == ["--profile", profile, "--watch-profile", "--lifetime-file"]
        and _same_path_text(args[5], lifetime_file, windows=windows)
        and args[6] == "--lifetime-id"
        and (args[7] == token if token is not None else binding_validation.is_valid_token(args[7]))
    )


def _verify_interpreter(pid: int, executable: str, registered: str | None) -> None:
    from installer import hosts

    if registered is None:
        return
    try:
        if hosts._matches_python_executable(executable, registered):
            return
    except (OSError, ValueError) as exc:
        raise AsideServiceError(f"Cannot verify interpreter of Aside watcher PID {pid}", phase="observe") from exc
    raise AsideServiceError(f"Unexpected interpreter of Aside watcher PID {pid}", phase="observe")


def _darwin_process_exited(pid: int) -> bool:
    """A zombie keeps its PID but loses KERN_PROCARGS2 before the parent reaps it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    try:
        state = subprocess.run(["ps", "-p", str(pid), "-o", "pid=,state="], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    fields = state.stdout.split()
    if state.returncode == 0 and len(fields) == 2 and fields[0] == str(pid):
        return fields[1].startswith("Z")
    # The parent may also have reaped the child between the two probes.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def _posix_watcher_pids(
    profile: str,
    lifetime_file: Path,
    script: Path,
    *,
    token: str | None = None,
    python_executable: str | None = None,
    previous: aside_legacy.PreviousReader | None = None,
) -> list[int]:
    """Use ps for discovery only. Read argument boundaries directly from the kernel."""
    from installer import hosts
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,command="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AsideServiceError(
            f"POSIX process observation failed for Aside watcher profile {profile}: {exc}",
            phase="observe",
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"ps exited with code {proc.returncode}"
        raise AsideServiceError(
            f"POSIX process observation failed for Aside watcher profile {profile}: {detail}",
            phase="observe",
        )
    found: list[int] = []
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            raise AsideServiceError("Incomplete POSIX process observation", phase="observe")
        pid = int(parts[0])
        if pid == os.getpid():
            continue
        cmd = parts[1]
        if "aside_sync.py" not in cmd or "--watch-profile" not in cmd:
            continue
        try:
            tokens = hosts._process_argv(pid, sys.platform)
            if not tokens:
                raise ValueError("missing process arguments")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError) as exc:
            # Darwin can report EINVAL if a process exits between ps and KERN_PROCARGS2.
            if (sys.platform == "darwin" and isinstance(exc, OSError) and exc.errno == errno.EINVAL
                    and _darwin_process_exited(pid)):
                continue
            raise AsideServiceError(f"Cannot verify Aside watcher PID {pid}: {exc}", phase="observe") from exc
        if _matches_watcher_tokens(
            tokens,
            profile=profile,
            lifetime_file=lifetime_file,
            script=script,
            token=token,
            windows=False,
            previous=previous,
        ):
            _verify_interpreter(pid, tokens[0], python_executable)
            found.append(pid)
        elif str(script) in tokens and str(lifetime_file) in tokens:
            raise AsideServiceError(f"Conflicting Aside watcher arguments for PID {pid}", phase="observe")
    return found


def _verify_windows_watcher(pid: int, row: Mapping[str, Any], interpreter: str, registered: str | None) -> None:
    session = row.get("SessionId")
    if type(session) is not int or type(row.get("CurrentSessionId")) is not int or session != row["CurrentSessionId"]:
        raise AsideServiceError(f"Cannot verify current session for Aside watcher PID {pid}", phase="observe")
    _verify_interpreter(pid, interpreter, registered)
    _verify_interpreter(pid, row.get("ExecutablePath") or "", registered)


def _windows_watcher_pids(
    profile: str,
    lifetime_file: Path,
    script: Path,
    *,
    token: str | None = None,
    python_executable: str | None = None,
    previous: aside_legacy.PreviousReader | None = None,
) -> list[int]:
    """Inspect live Windows processes for matching Aside watcher instances without regex (B-04)."""
    from installer import hosts

    try:
        rows = hosts._windows_process_rows(False)
    except Exception as exc:
        raise AsideServiceError(
            f"Windows process observation failed for Aside watcher profile {profile}: {exc}",
            phase="observe",
        ) from exc
    found: list[int] = []
    for row in rows:
        try:
            pid = int(row["ProcessId"])
        except (KeyError, TypeError, ValueError):
            continue
        if pid == os.getpid():
            continue
        command = row.get("CommandLine")
        if not isinstance(command, str) or "aside_sync.py" not in command.lower() or "--watch-profile" not in command:
            continue
        tokens = hosts._split_windows_cmdline_tokens(command)
        if _matches_watcher_tokens(
            tokens,
            profile=profile,
            lifetime_file=lifetime_file,
            script=script,
            token=token,
            windows=True,
            previous=previous,
        ):
            _verify_windows_watcher(pid, row, tokens[0], python_executable)
            found.append(pid)
        elif str(script) in tokens and str(lifetime_file) in tokens:
            raise AsideServiceError(f"Conflicting Aside watcher arguments for PID {pid}", phase="observe")
    return found


def read_watcher_acknowledgement(lifetime_file: Path) -> dict | None:
    """Read the managed reader's startup report without following a substituted file."""
    try:
        path = lifetime_file.with_suffix(".ready")
        if path.is_symlink():
            return None
        value = json.loads(path.read_bytes(), object_pairs_hook=binding_validation.unique_json_object)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def _matches_acknowledgement(ack, pid, token, expected, barrier, recovery_generation=None) -> bool:
    generation = ack.get("generation") if ack else None
    return bool(ack and type(ack.get("pid")) is int and ack["pid"] == pid and pid > 0
                and ack.get("lifetime_id") == token and ack.get("ledger_root") == str(expected)
                and "generation" in ack
                and (generation is None or (isinstance(generation, str) and generation.strip()))
                and (recovery_generation is None or generation == recovery_generation)
                and (barrier is None or (str(expected) == barrier["destination_root"]
                                         and generation == barrier["generation"])))


class DefaultAsideWatcherEffects:
    """Default OS implementation of AsideWatcherEffects."""

    def __init__(self, *, stop_timeout: float = 2.5, registered_python: str | None = None,
                 previous: aside_legacy.PreviousReader | None = None):
        self._stop_timeout = stop_timeout
        self.previous = previous
        self._registered_python = registered_python
        self._python_by_profile: dict[str, str | None] = {}
        self._confirmed: dict[str, dict] = {}
        self.recovery_generation: str | None = None

    def _pids(self, profile: str, lifetime_file: Path, token: str, script: Path) -> list[int]:
        python = self._python_by_profile.get(profile) or self._registered_python
        if self.previous:
            try:
                self.previous.verify()
            except (OSError, ValueError) as exc:
                raise AsideServiceError(f"Cannot verify previous Aside profile {profile}: {exc}", phase="observe") from exc
            observe = _windows_watcher_pids if self.previous.platform == "win32" else _posix_watcher_pids
            return observe(profile, lifetime_file, script, token=token, python_executable=python, previous=self.previous)
        if os.name == "posix":
            return _posix_watcher_pids(profile, lifetime_file, script, token=token, python_executable=python)
        if os.name == "nt":
            return _windows_watcher_pids(profile, lifetime_file, script, token=token, python_executable=python)
        raise AsideServiceError(
            f"Aside watcher process observation is unsupported on OS {os.name!r}",
            phase="observe",
        )

    def observe_running(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        matches = self._pids(profile, lifetime_file, token, script)
        if len(matches) > 1:
            raise AsideServiceError(f"Duplicate Aside watchers for profile {profile}", phase="observe")
        return bool(matches)

    def active_lifetime(self, lifetime_file: Path, token: str) -> bool:
        """A PID may outlive its authorization until the next poll."""
        try:
            return not lifetime_file.is_symlink() and lifetime_file.read_bytes() == token.encode()
        except FileNotFoundError:
            return False

    def stop(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        """Report whether this stop retired an active lifetime eligible for restart."""
        if self.previous and not self.observe_running(profile, lifetime_file, token, script):
            return False
        try:
            if lifetime_file.is_symlink():
                raise AsideServiceError(f"Aside lifetime changed for profile {profile}")
            value = lifetime_file.read_text(encoding="utf-8")
            if value not in (token, "pending:" + token):
                raise AsideServiceError(f"Aside lifetime changed for profile {profile}")
            lifetime_file.unlink()
            retired_active = value == token
        except FileNotFoundError:
            retired_active = False
        deadline = time.monotonic() + self._stop_timeout
        while time.monotonic() < deadline:
            if not self.observe_running(profile, lifetime_file, token, script):
                if not self.previous:
                    lifetime_file.with_suffix(".ready").unlink(missing_ok=True)
                return retired_active
            time.sleep(0.05)
        raise AsideServiceError(f"Aside watcher stop timed out for profile {profile}")

    def write_lifetime(self, lifetime_file: Path, token: str) -> None:
        atomic_write.write_bytes(lifetime_file, token.encode("utf-8"))

    def start(
        self,
        home: Path,
        profile: str,
        token: str,
        script: Path,
        lifetime_file: Path,
        python_executable: str | None = None,
    ) -> int:
        self._python_by_profile[profile] = python_executable
        self._confirmed.pop(profile, None)
        self.recovery_generation = None
        lifetime_file.with_suffix(".ready").unlink(missing_ok=True)
        self.write_lifetime(lifetime_file, "pending:" + token)
        return adapter_platform.start_watcher(home, profile, token, python_executable=python_executable)

    def confirm_ready(
        self,
        home: Path,
        profile: str,
        pid: int,
        script: Path,
        lifetime_file: Path,
        token: str,
        *,
        python_executable: str | None = None,
    ) -> bool:
        if type(pid) is not int or pid <= 0:
            return False
        self._confirmed.pop(profile, None)
        state_db = home / ".aside" / "u" / profile / "state.db"
        if not state_db.is_file():
            return False
        py_exe = python_executable or self._python_by_profile.get(profile) or self._registered_python
        try:
            if lifetime_file.is_symlink() or lifetime_file.read_text(encoding="utf-8") not in (token, "pending:" + token):
                return False
            adapter_platform.check_profile(home, profile, python_executable=py_exe)
        except (OSError, ValueError):
            return False
        ghost = lifetime_file.parent.parent
        barrier = ledger_access.read_migration_barrier(ghost, strict=True)
        expected = ledger_access.managed_adapter_root(ghost, "aside")
        deadline = time.monotonic() + self._stop_timeout
        ack = read_watcher_acknowledgement(lifetime_file)
        while ack is None and profile in self._python_by_profile and time.monotonic() < deadline:
            time.sleep(0.05)
            ack = read_watcher_acknowledgement(lifetime_file)
        if not _matches_acknowledgement(ack, pid, token, expected, barrier, self.recovery_generation):
            return False
        if self._pids(profile, lifetime_file, token, script) != [pid]:
            return False
        self._confirmed[profile] = ack
        return True

    def enable_writes(self, ghost_root: Path, profile: str, lifetime_file: Path, token: str) -> None:
        barrier = ledger_access.read_migration_barrier(ghost_root, strict=True)
        if barrier is not None:
            raise AsideServiceError(
                f"Ledger migration barrier {barrier['generation']} is active; cannot enable writes for aside:{profile}",
                phase="write-enable",
            )
        ack = self._confirmed.get(profile)
        if (not ack or read_watcher_acknowledgement(lifetime_file) != ack
                or ack["ledger_root"] != str(ledger_access.managed_adapter_root(ghost_root, "aside"))
                or lifetime_file.is_symlink()
                or lifetime_file.read_text(encoding="utf-8") not in (token, "pending:" + token)
                or self._pids(profile, lifetime_file, token, ghost_root.parent / READER) != [ack["pid"]]):
            raise AsideServiceError(f"Aside readiness changed for profile {profile}", phase="write-enable")
        self.write_lifetime(lifetime_file, token)


def _touches(root: Path, destinations: Sequence[Path | str]) -> bool:
    """Whether any destination equals `root`, lies under it, or contains it (no symlink resolution)."""
    for dest in destinations:
        loc = Path(dest)
        if loc == root or root in loc.parents or loc in root.parents:
            return True
    return False


def affects(registration: Mapping[str, Any], destinations: Sequence[Path | str]) -> bool:
    """Whether changing `destinations` touches this Aside watcher's runtime, config, or login files."""
    if not destinations:
        return False
    watched_keys = (
        "adapters_root",
        "runtime_root",
        "script",
        "lifetime_file",
        "login_file",
        "launcher",
        "manifest_path",
        "config_path",
    )
    for key in watched_keys:
        value = registration.get(key)
        if isinstance(value, str) and value:
            if _touches(Path(value), destinations):
                return True
    return False


def _registration_from_manifest(
    ghost_root: Path,
    profile: str,
    token: str,
    manifest: Mapping[str, Any],
    *,
    platform: str,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    home = ghost_root.parent
    adapters_root = ghost_root / "adapters"
    script = home / READER
    lifetime_file = home / BASE / f"aside-{profile}.enabled"
    login_roots = manifest.get("login_roots", {})
    if isinstance(login_roots, Mapping) and profile in login_roots and isinstance(login_roots[profile], Mapping):
        entry = login_roots[profile]
        login_file = Path(entry["root_path"]) / entry["rel_path"]
    else:
        _, login_dir = aside_login.resolve_login_root(home, platform=platform)
        login_file = Path(login_dir) / aside_login.expected_filename(profile, platform=platform)
    reg: dict[str, Any] = {
        "profile": profile,
        "token": token,
        "home": str(home),
        "adapters_root": str(adapters_root),
        "runtime_root": str(runtime_root if runtime_root is not None else ghost_root / "runtime" / "current"),
        "script": str(script),
        "lifetime_file": str(lifetime_file),
        "login_file": str(login_file),
        "manifest_path": str(home / MANIFEST),
        "config_path": str(ghost_root / "config.json"),
    }
    if platform == "darwin":
        reg["launcher"] = str(aside_login.launcher(script, profile))
    python = manifest.get("python_executables", {}).get("aside", manifest.get("python_executable"))
    if isinstance(python, str):
        reg["python_executable"] = python
    return reg


class UnreadableAsideManifestParticipant:
    """Blocks publishes touching the adapter tree when the Aside adapter manifest cannot be read."""

    def __init__(self, reason: str, adapters_root: Path):
        self.reason = reason
        self.adapters_root = Path(adapters_root)

    def before_publish(self, ctx: PublishContext) -> None:
        if _touches(self.adapters_root, ctx.destinations):
            raise AsideBlocked(
                f"The user adapter manifest cannot be read ({self.reason}); whether Aside watchers run from "
                f"{self.adapters_root} is unknown, so this publish waits for review"
            )

    def after_publish(self, ctx: PublishContext) -> None:
        return None

    def before_restore(self, ctx: PublishContext) -> None:
        return None

    def after_restore(self, ctx: PublishContext) -> None:
        return None


class AsideWatcherParticipant:
    """Manages one profile's Aside watcher across publish, ledger retarget, and crash recovery."""

    def __init__(
        self,
        ghost_root: Path | str,
        registration: Mapping[str, Any],
        *,
        effects: AsideWatcherEffects | None = None,
        platform: str | None = None,
        previous: aside_legacy.PreviousReader | None = None,
    ):
        self.ghost_root = Path(ghost_root)
        self.registration = dict(registration)
        self.profile = binding_validation.parse_profile_id(self.registration["profile"])
        token = self.registration.get("token")
        if not binding_validation.is_valid_token(token):
            raise ValueError(f"Invalid Aside watcher token for profile {self.profile}")
        self.token: str = token
        self.checkpoint_key = f"aside:{self.profile}"
        self.home = Path(self.registration.get("home") or self.ghost_root.parent)
        self.script = Path(self.registration["script"])
        self.lifetime_file = Path(self.registration["lifetime_file"])
        self.python_executable: str | None = self.registration.get("python_executable")
        self.platform = _host(platform)
        self.previous = previous
        self.effects: AsideWatcherEffects = (
            DefaultAsideWatcherEffects(registered_python=self.python_executable, previous=previous)
            if effects is None else effects
        )

        self.affected = False
        self.was_running = False
        self.stopped = False
        self.started = False
        self.stop_attempted = False
        self.recovering = False
        self.stage = STAGE_STOPPED
        self.pid: int | None = None
        self.barrier_generation: str | None = None

    def acknowledges_process(self, pid: int) -> bool:
        """Only a reader for this active registration and ledger can be handed to the participant."""
        if self.pid is not None and self.pid != pid:
            return False
        if self.previous:
            return (ledger_access.read_migration_barrier(self.ghost_root, strict=True) is None
                    and self.effects.active_lifetime(self.lifetime_file, self.token)
                    and isinstance(self.effects, DefaultAsideWatcherEffects)
                    and self.effects._pids(self.profile, self.lifetime_file, self.token, self.script) == [pid])
        ack = read_watcher_acknowledgement(self.lifetime_file)
        expected = ledger_access.managed_adapter_root(self.ghost_root, "aside")
        barrier = ledger_access.read_migration_barrier(self.ghost_root, strict=True)
        return (_matches_acknowledgement(ack, pid, self.token, expected, barrier, self.barrier_generation)
                and self.effects.active_lifetime(self.lifetime_file, self.token))

    def prepare_ledger_retarget(self, old_root: Path, new_root: Path) -> tuple[dict[Path, bytes], dict[str, Any]]:
        """Validate this watcher's registration before ledger migration; Aside reads ledger root from Core config."""
        old_resolved = Path(old_root).expanduser().resolve()
        new_resolved = Path(new_root).expanduser().resolve()
        if old_resolved == new_resolved:
            raise ValueError("Aside ledger retarget requires distinct source and destination roots")
        return {}, dict(self.registration)

    def _save_checkpoint(self, ctx: PublishContext, **extra: Any) -> None:
        if ctx.checkpoint is None:
            return
        payload = {
            "profile": self.profile,
            "registration": dict(self.registration),
            "was_running": self.was_running,
            "token": self.token,
            "stage": self.stage,
        }
        payload.update(extra)
        ctx.checkpoint(self.checkpoint_key, payload)

    def before_publish(self, ctx: PublishContext) -> None:
        self.affected = affects(self.registration, ctx.destinations)
        if not self.affected:
            return
        if self.previous and ledger_access.read_migration_barrier(self.ghost_root, strict=True) is not None:
            raise AsideBlocked("Cannot change a previous Aside reader during ledger migration")
        try:
            running = bool(
                self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script)
            )
            self.was_running = running and self.effects.active_lifetime(self.lifetime_file, self.token)
        except Exception as exc:
            raise AsideServiceError(
                f"Aside watcher state for profile {self.profile} is unavailable; no installed files changed",
                phase="observe",
            ) from exc
        if ctx.checkpoint is None:
            raise AsideBlocked("Aside watcher publish requires a transaction recovery checkpoint before service effects")
        self.stage = STAGE_STARTED if self.was_running else STAGE_STOPPED
        self._save_checkpoint(ctx)
        if running:
            self.stop_attempted = True
            try:
                retired = self.effects.stop(self.profile, self.lifetime_file, self.token, self.script)
                if not retired and self.was_running:
                    # The owner withdrew consent after the first checkpoint.
                    self.was_running = False
                    self._save_checkpoint(ctx)
            except Exception as exc:
                raise AsideServiceError(
                    f"Aside watcher stop for profile {self.profile} is unconfirmed; no active files changed",
                    phase="stop",
                ) from exc
        try:
            still_running = bool(
                self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script)
            )
        except Exception:
            still_running = True
        if still_running:
            raise AsideServiceError(
                f"Aside watcher absence for profile {self.profile} is unconfirmed; no active files changed",
                phase="verify-absence",
            )
        self.stopped = self.was_running
        self.stage = STAGE_STOPPED
        self._save_checkpoint(ctx)

    def start_ready(self, *, phase_on_error: str = "bootstrap", restored: bool = True) -> int:
        """Advance watcher from stopped -> started -> ready without enabling ledger writes yet (R6-01 Step 7)."""
        try:
            pid = self.effects.start(
                self.home,
                self.profile,
                self.token,
                self.script,
                self.lifetime_file,
                self.python_executable,
            )
            self.pid = pid
            self.stage = STAGE_STARTED
            ready = bool(
                self.effects.confirm_ready(
                    self.home,
                    self.profile,
                    pid,
                    self.script,
                    self.lifetime_file,
                    self.token,
                )
            )
        except AsideParticipantError:
            raise
        except Exception as exc:
            raise AsideFailure(
                f"Aside watcher start failed for profile {self.profile}: {exc}",
                phase=phase_on_error,
                restored=restored,
            ) from exc
        if not ready:
            raise AsideFailure(
                f"Aside watcher for profile {self.profile} did not reach ready state",
                phase="readiness",
                restored=restored,
            )
        self.stage = STAGE_READY
        return pid

    def enable_writes(self, *, restored: bool = True) -> None:
        """Advance watcher from ready -> write_enabled after verifying migration barrier is cleared (R6-01 Step 8)."""
        if self.stage not in (STAGE_READY, STAGE_WRITE_ENABLED):
            raise AsideFailure(
                f"Aside watcher for profile {self.profile} must be ready before enabling writes (stage={self.stage})",
                phase="write-enable",
                restored=restored,
            )
        try:
            if self.previous:
                self._resume_previous()
            else:
                self.effects.enable_writes(self.ghost_root, self.profile, self.lifetime_file, self.token)
        except AsideParticipantError:
            raise
        except Exception as exc:
            raise AsideFailure(
                f"Aside watcher for profile {self.profile} could not enable writes: {exc}",
                phase="write-enable",
                restored=restored,
            ) from exc
        self.stage = STAGE_WRITE_ENABLED

    def _resume_previous(self) -> None:
        """Resume a verified schema-1 reader only after commit or after restoring the original files."""
        previous = self.previous
        if previous is None or not isinstance(self.effects, DefaultAsideWatcherEffects):
            raise ValueError("Missing previous Aside registration")
        if ledger_access.read_migration_barrier(self.ghost_root, strict=True) is not None:
            raise ValueError("Cannot resume a previous Aside reader during ledger migration")
        args = (self.profile, self.lifetime_file, self.token, self.script)
        pids = self.effects._pids(*args)
        if pids:
            if len(pids) != 1 or not self.acknowledges_process(pids[0]):
                raise ValueError(f"Conflicting Aside reader for profile {self.profile}")
            self.pid = pids[0]
            return
        # The previous reader retries a busy profile itself. A transient database
        # failure must not prevent resumption of the original verified process.
        previous.verify()
        if not self.effects.active_lifetime(self.lifetime_file, self.token):
            self.effects.write_lifetime(self.lifetime_file, self.token)
        self.pid = adapter_platform.launch_reader(self.home, self.profile, list(previous.argv))
        if not self.acknowledges_process(self.pid):
            raise ValueError(f"Cannot confirm resumed Aside reader for profile {self.profile}")

    def restart_restored(self) -> None:
        """Resume an active reader after the adapter or core transaction restores its files."""
        if self.previous:
            try:
                self._resume_previous()
            except Exception as exc:
                raise AsideFailure(f"Cannot restore previous Aside reader: {exc}",
                                   phase="rollback", restored=False) from exc
        else:
            self.start_ready(phase_on_error="rollback", restored=False)
            self.enable_writes(restored=False)

    def after_publish(self, ctx: PublishContext) -> None:
        if not (self.affected and self.stopped):
            return
        if self.previous:
            # Schema 1 has no pending mode. Only stage the verified registration here.
            # The coordinator calls enable_writes after its durable commit.
            self.previous.verify()
            self.stage = STAGE_READY
            self._save_checkpoint(ctx)
            return
        self.started = True
        # Recovery may find a process left by a previous attempt. It must attest
        # readiness again for this exact instance before the coordinator can commit.
        barrier = ledger_access.read_migration_barrier(self.ghost_root, strict=True)
        if self.recovering and self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script):
            if self.pid is None:
                # The previous attempt ended between launch and saving its PID.
                self.effects.stop(self.profile, self.lifetime_file, self.token, self.script)
                if self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script):
                    raise AsideFailure("Cannot verify previous Aside watcher stop", phase="readiness", restored=False)
                self.pid = self.start_ready(restored=False)
                self.barrier_generation = None
            elif not self.effects.confirm_ready(
                    self.home, self.profile, self.pid, self.script, self.lifetime_file, self.token):
                raise AsideFailure(f"Cannot verify recovered watcher for profile {self.profile}",
                                   phase="readiness", restored=False)
            self.stage = STAGE_READY
        else:
            self.pid = self.start_ready(phase_on_error="bootstrap", restored=not self.recovering)
            self.barrier_generation = None
        if barrier is not None:
            self.barrier_generation = barrier["generation"]
        self._save_checkpoint(ctx, restarted_at=_now(), pid=self.pid,
                              barrier_generation=self.barrier_generation)

    def before_restore(self, ctx: PublishContext) -> None:
        if not (self.started or self.recovering or self.stop_attempted):
            return
        try:
            running = bool(
                self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script)
            )
            if running:
                if not (self.started or self.recovering or self.stopped):
                    # Stop failed before any active file changed.
                    self.stopped = False
                    return
                if self.recovering and not self.was_running:
                    raise RuntimeError(
                        f"Previously stopped Aside watcher for profile {self.profile} started outside this publish"
                    )
                self.effects.stop(self.profile, self.lifetime_file, self.token, self.script)
            if self.effects.observe_running(self.profile, self.lifetime_file, self.token, self.script):
                raise RuntimeError(f"Candidate Aside watcher stop for profile {self.profile} is unconfirmed")
        except Exception as exc:
            raise AsideFailure(
                f"Candidate Aside watcher stop is unconfirmed for profile {self.profile}: {exc}",
                phase="rollback",
                restored=False,
            ) from exc
        self.started = False
        self.stopped = self.was_running
        self.stage = STAGE_STOPPED

    def after_restore(self, ctx: PublishContext) -> None:
        if not (self.was_running and self.stopped):
            return
        self.restart_restored()
        self.stopped = False


def participants(
    ghost_root: Path | str,
    *,
    effects: AsideWatcherEffects | None = None,
    platform: str | None = None,
    runtime_root: Path | None = None,
) -> list[Any]:
    """Return one AsideWatcherParticipant per installed Aside profile in adapters/manifest.json."""
    ghost = Path(ghost_root)
    home = ghost.parent
    plat = _host(platform)
    manifest_file = ghost / "adapters" / "manifest.json"
    try:
        raw = adapter_inventory.read_external_local(manifest_file, ghost)
    except (OSError, ValueError) as exc:
        return [UnreadableAsideManifestParticipant(str(exc), ghost / "adapters")]
    if raw is None:
        return []
    try:
        manifest = adapter_inventory.load_manifest(raw, home, platform=plat)
    except ValueError as exc:
        return [UnreadableAsideManifestParticipant(str(exc), ghost / "adapters")]
    result: list[Any] = []
    for profile, token in sorted(manifest.get("login", {}).items()):
        reg = _registration_from_manifest(
            ghost, profile, token, manifest, platform=plat, runtime_root=runtime_root
        )
        reg["manifest_path"] = str(manifest_file)
        previous = None
        if manifest["schema"] == 1 and "python_executable" not in reg:
            try:
                previous = aside_legacy.read_registration(home, profile, plat, raw)
            except (OSError, ValueError):
                # Unverified readers still block automatic shutdown. A stopped registration
                # may need repair, so leave its files to the adapter planner's ownership checks.
                pass
            else:
                reg["python_executable"] = previous.python
                reg["previous_manifest_digest"] = previous.manifest_digest
        result.append(AsideWatcherParticipant(ghost, reg, effects=effects, platform=plat, previous=previous))
    return result


def recovery_participants(
    ctx: PublishContext,
    states: dict | None,
    original_record: dict | None,
    *,
    effects: AsideWatcherEffects | None = None,
    platform: str | None = None,
) -> list[AsideWatcherParticipant]:
    """Reconstruct every `aside:<profile>` participant whose checkpoint was recorded before effects."""
    plat = _host(platform)
    if states is not None and not isinstance(states, dict):
        raise AsideFailure("The journal's Aside recovery facts are unreadable", phase="rollback", restored=False)
    keys = sorted(k for k in (states or {}) if isinstance(k, str) and k.startswith("aside:"))
    if states is not None and not keys:
        return []

    # Use the installed account's registration. A checkpoint cannot re-authorize a removed
    # profile or select a different interpreter, script, token or lifetime file.
    registered = {}
    for item in participants(ctx.ghost_root, effects=effects, platform=plat):
        if isinstance(item, UnreadableAsideManifestParticipant):
            raise AsideFailure(
                f"Cannot verify Aside watchers during recovery: {item.reason}",
                phase="rollback",
                restored=False,
            )
        if states is None and affects(item.registration, ctx.destinations):
            raise AsideFailure(
                "The journal has no prior Aside watcher running state; review Aside watchers before recovery",
                phase="rollback",
                restored=False,
            )
        registered[item.checkpoint_key] = item
    if states is None:
        return []

    reconstructed: list[AsideWatcherParticipant] = []
    for key in keys:
        saved = states[key]
        chosen = registered.get(key)
        if (
            chosen is None
            or not isinstance(saved, dict)
            or type(saved.get("was_running")) is not bool
            or saved.get("profile") != chosen.profile
            or saved.get("token") != chosen.token
            or saved.get("registration") != chosen.registration
            or not affects(chosen.registration, ctx.destinations)
        ):
            raise AsideFailure(
                f"The journal cannot establish Aside watcher recovery state for {key}",
                phase="rollback",
                restored=False,
            )
        chosen.affected = True
        chosen.recovering = True
        chosen.was_running = saved["was_running"]
        chosen.stopped = saved["was_running"]
        if type(saved.get("pid")) is int and saved["pid"] > 0:
            chosen.pid = saved["pid"]
            chosen.barrier_generation = saved.get("barrier_generation")
            if isinstance(chosen.effects, DefaultAsideWatcherEffects):
                chosen.effects.recovery_generation = chosen.barrier_generation
        saved_stage = saved.get("stage")
        if isinstance(saved_stage, str) and saved_stage in {
            STAGE_STOPPED,
            STAGE_STARTED,
            STAGE_READY,
            STAGE_WRITE_ENABLED,
        }:
            chosen.stage = saved_stage
        reconstructed.append(chosen)
    return reconstructed


def ledger_migration_participants(
    ghost_root: Path | str,
    old_root: Path,
    new_root: Path,
    *,
    effects: AsideWatcherEffects | None = None,
    platform: str | None = None,
) -> tuple[list[AsideWatcherParticipant], str | None]:
    """Collect registered Aside watcher participants for ledger migration, blocking on unreadable manifests."""
    registered = participants(ghost_root, effects=effects, platform=platform)
    if registered and isinstance(registered[0], UnreadableAsideManifestParticipant):
        return [], f"The user adapter manifest cannot be read: {registered[0].reason}"
    for item in registered:
        if item.previous:
            return [], "Update Aside before moving records. The installed reader cannot verify a migration generation."
        try:
            item.prepare_ledger_retarget(old_root, new_root)
        except (OSError, ValueError, AsideParticipantError) as exc:
            return [], str(exc) or type(exc).__name__
    return registered, None
