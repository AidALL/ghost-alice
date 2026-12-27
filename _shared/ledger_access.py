"""Load the session-intent ledger, check its coordinates and retain prompt failures even if the ledger cannot load.

Marker operations load sibling helpers on demand. Importing this module requires only the Python standard library.
"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
from itertools import chain
import json
import os
from pathlib import Path
import sys
import uuid

LEDGER_PATH = Path(__file__).resolve().parents[1] / "session-intent-analyzer" / "scripts" / "session_intent_ledger.py"
MODULE_NAME = "session_intent_ledger"
DEGRADE_MARKER_FILE = "ledger-degraded.json"
DEGRADE_MARKER_SCHEMA = "session-intent-degrade.v1"
MIGRATION_BARRIER_FILE = "ledger-migration-barrier.json"
MIGRATION_BARRIER_SCHEMA = "ghost-alice-ledger-migration-barrier.v1"
MIGRATION_BARRIER_PHASES = frozenset({"blocking", "committed", "resuming"})
INPUT_RECORDING_UNFINISHED = "input-recording-unfinished"
UNRECORDED_INPUT_KEYS = ('transport_observation_id', 'input_event_id', 'input_digest', 'turn_id')


class LedgerUnavailable(ImportError):
    """The ledger module is absent from this installation."""

    def __init__(self, path):
        super().__init__(f"The session-intent ledger API is unavailable: {path}", name=MODULE_NAME, path=str(path))


class CoordinateError(ValueError):
    """The supplied coordinates do not name an exact ledger root and native owner."""

    def __init__(self, reason, detail):
        super().__init__(detail)
        self.reason = reason


class RetiredLedgerRoot(ValueError):
    """This installation ended writes to the requested ledger root."""


class MigrationBarrierActive(ValueError):
    """Writes to the requested ledger root are blocked by an active ledger migration barrier."""


def _valid_barrier_path(value) -> Path | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        return None
    return candidate


def _roots_overlap(first: Path, second: Path) -> bool:
    first_resolved = first.expanduser().resolve()
    second_resolved = second.expanduser().resolve()
    return (
        first_resolved == second_resolved
        or first_resolved.is_relative_to(second_resolved)
        or second_resolved.is_relative_to(first_resolved)
    )


def migration_barrier_path(ghost_root: Path | None = None, *, env=None) -> Path:
    """Path to the persistent ledger migration barrier under the installation's ghost root."""
    if ghost_root is None:
        import install_destination
        root = install_destination.ghost_root(env=env)
    else:
        root = Path(ghost_root)
    return root / MIGRATION_BARRIER_FILE


def _validate_migration_barrier(data: object, path: Path) -> dict:
    if not isinstance(data, dict):
        raise MigrationBarrierActive(f"Invalid ledger migration barrier (not an object): {path}")
    if data.get("schema_version") != MIGRATION_BARRIER_SCHEMA:
        raise MigrationBarrierActive(f"Invalid ledger migration barrier schema_version: {path}")
    source_root = _valid_barrier_path(data.get("source_root"))
    destination_root = _valid_barrier_path(data.get("destination_root"))
    if source_root is None or destination_root is None or _roots_overlap(source_root, destination_root):
        raise MigrationBarrierActive(f"Invalid ledger migration barrier roots: {path}")
    generation = data.get("generation")
    if not isinstance(generation, str) or not generation.strip():
        raise MigrationBarrierActive(f"Invalid ledger migration barrier generation: {path}")
    participants = data.get("participants")
    if not isinstance(participants, list) or any(not isinstance(item, str) or not item for item in participants):
        raise MigrationBarrierActive(f"Invalid ledger migration barrier participants: {path}")
    phase = data.get("phase")
    if not isinstance(phase, str) or phase not in MIGRATION_BARRIER_PHASES:
        raise MigrationBarrierActive(f"Invalid ledger migration barrier phase: {path}")
    return data


def read_migration_barrier(ghost_root: Path | None = None, *, env=None, strict: bool = False) -> dict | None:
    """Read and validate the persistent ledger migration barrier; fail closed when strict=True."""
    path = migration_barrier_path(ghost_root, env=env)
    if not os.path.lexists(path):
        return None
    try:
        if path.is_symlink():
            raise MigrationBarrierActive(f"Ledger migration barrier must not be a symlink: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return _validate_migration_barrier(data, path)
    except FileNotFoundError:
        return None
    except MigrationBarrierActive:
        if strict:
            raise
        return None
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as exc:
        if strict:
            raise MigrationBarrierActive(f"Unreadable or invalid ledger migration barrier {path}: {exc}") from exc
        return None


def write_migration_barrier(
    ghost_root: Path,
    *,
    source_root: Path,
    destination_root: Path,
    generation: str,
    participants: Sequence[str] = (),
    phase: str = "blocking",
) -> Path:
    """Atomically publish or update the persistent ledger migration barrier."""
    import atomic_write

    source = Path(source_root)
    destination = Path(destination_root)
    if not source.is_absolute() or "\0" in str(source):
        raise ValueError(f"Ledger migration barrier source_root must be an absolute path: {source_root}")
    if not destination.is_absolute() or "\0" in str(destination):
        raise ValueError(f"Ledger migration barrier destination_root must be an absolute path: {destination_root}")
    source_resolved = source.expanduser().resolve()
    destination_resolved = destination.expanduser().resolve()
    if _roots_overlap(source_resolved, destination_resolved):
        raise ValueError("Ledger migration barrier requires separate non-overlapping source and destination roots")
    if not isinstance(generation, str) or not generation.strip():
        raise ValueError("Ledger migration barrier requires a non-empty generation string")
    if not isinstance(phase, str) or phase not in MIGRATION_BARRIER_PHASES:
        raise ValueError(f"Ledger migration barrier phase must be one of {sorted(MIGRATION_BARRIER_PHASES)}")
    if isinstance(participants, (str, bytes)):
        raise ValueError("Ledger migration barrier participants must be a sequence of participant names")
    participant_list = list(participants)
    if any(not isinstance(item, str) or not item for item in participant_list):
        raise ValueError("Ledger migration barrier participants must contain non-empty strings")

    path = migration_barrier_path(ghost_root)
    if path.is_symlink():
        raise ValueError(f"Ledger migration barrier target must not be a symlink: {path}")
    payload = {
        "schema_version": MIGRATION_BARRIER_SCHEMA,
        "source_root": str(source_resolved),
        "destination_root": str(destination_resolved),
        "generation": generation,
        "participants": participant_list,
        "phase": phase,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    atomic_write.write_bytes(
        path, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    )
    return path


def clear_migration_barrier(ghost_root: Path, *, generation: str) -> bool:
    """Remove the migration barrier only when its generation matches; return False if absent."""
    import install_destination

    if not isinstance(generation, str) or not generation.strip():
        raise ValueError("Clearing a ledger migration barrier requires a non-empty generation string")
    path = migration_barrier_path(ghost_root)
    if not os.path.lexists(path):
        return False
    barrier = read_migration_barrier(ghost_root, strict=True)
    if barrier is None:
        return False
    if barrier["generation"] != generation:
        raise ValueError(
            f"Ledger migration barrier generation mismatch: expected {generation!r}, found {barrier['generation']!r}"
        )
    install_destination.assert_mutation_path(path)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def managed_adapter_root(ghost: Path | None, host: str) -> Path | None:
    """Resolve a managed reader's ledger from its installation, independent of caller overrides."""
    if ghost is None:
        return None
    import runtime_config

    ghost = ghost.resolve()
    config = runtime_config.load_config(env={'GHOST_ALICE_GHOST_ROOT': str(ghost)}, strict=True)
    binding = config.get('install_locations', {}).get(host, {})
    if not isinstance(binding, dict):
        raise ValueError('Invalid adapter registration')
    registered = binding.get('ghost_root', str(ghost))
    root = binding.get('ledger_root', str(ghost / 'session-intent'))
    if (not isinstance(registered, str) or not Path(registered).is_absolute()
            or Path(registered).resolve() != ghost or not isinstance(root, str) or not Path(root).is_absolute()):
        raise ValueError('Conflicting registered adapter roots')
    return Path(root).resolve()


def require_writable_root(root, *, env=None):
    """Check retirement and any active migration barrier; never redirect the requested root."""
    import runtime_config

    config = runtime_config.load_config(env=env, strict=True)
    retired = config.get('retired_ledger_roots', [])
    if (not isinstance(retired, list) or any(not isinstance(path, str) or not Path(path).is_absolute()
                                            for path in retired)):
        raise ValueError('Installation config has invalid retired ledger roots')
    resolved = Path(root).expanduser().resolve()
    if resolved in {Path(path).resolve() for path in retired}:
        raise RetiredLedgerRoot(f'This installation retired ledger root {root}; use the next host session receipt')
    barrier = read_migration_barrier(env=env, strict=True)
    if barrier is not None:
        blocked = (
            Path(barrier['source_root']).expanduser().resolve(),
            Path(barrier['destination_root']).expanduser().resolve(),
        )
        if any(resolved == target or resolved.is_relative_to(target) for target in blocked):
            raise MigrationBarrierActive(
                f"Ledger migration barrier {barrier['generation']} ({barrier['phase']}) blocks writes to {root}"
            )


def degrade_marker_path(root, platform, session_id):
    return Path(root) / platform / session_id / DEGRADE_MARKER_FILE


def unrecorded_input(prompt, *, input_event_id=None, turn_id=None):
    """Assign one delivery key before the hook writes the input. Keep only a digest of the prompt."""
    import source_reference
    return dict(transport_observation_id=uuid.uuid4().hex, input_event_id=input_event_id,
                input_digest=source_reference.text_digest(prompt),
                turn_id=turn_id if isinstance(turn_id, str) and turn_id else None)


def unrecorded_input_key(entry):
    return entry['transport_observation_id']


def is_unrecorded_input(entry):
    """Only strings can identify a delivery or digest. An event ID and a turn ID may be unknown."""
    if not isinstance(entry, dict) or not all(key in entry for key in UNRECORDED_INPUT_KEYS):
        return False
    delivery = unrecorded_input_key(entry)
    return (isinstance(delivery, str) and bool(delivery)
            and isinstance(entry['input_digest'], str) and bool(entry['input_digest'])
            and all(value is None or isinstance(value, str) for value in (entry['input_event_id'], entry['turn_id'])))


def _has_marker_metadata(marker):
    return all(isinstance(marker.get(key), str) and marker[key].strip() for key in ('reason', 'ts'))


def _read_marker(path, *, strict=False):
    """Read one marker, including older markers that have no entries. Never turn an I/O failure into an empty write."""
    try:
        marker = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except ValueError:
        if strict:
            raise
        return None
    if not isinstance(marker, dict):
        if strict:
            raise ValueError(f'Invalid ledger failure marker: {path}')
        return None
    items = marker.get('unrecorded_inputs', [])
    entries = [item for item in items if is_unrecorded_input(item)] if isinstance(items, list) else []
    if strict and (marker.get('schema_version') != DEGRADE_MARKER_SCHEMA
                   or not _has_marker_metadata(marker) or items != entries):
        raise ValueError(f'Invalid ledger failure marker: {path}')
    marker['unrecorded_inputs'] = entries
    return marker


def unrecorded_inputs(root, platform, session_id, *, strict=False):
    """A hook reads complete entries best-effort. Move verification requires a readable marker on both sides."""
    path = degrade_marker_path(root, platform, session_id)
    try:
        marker = _read_marker(path, strict=strict)
    except OSError:
        if strict:
            raise
        return []
    if marker is None:
        if strict:
            raise ValueError(f'Missing ledger failure marker: {path}')
        return []
    return marker['unrecorded_inputs']


@contextmanager
def _locked_marker(root, platform, session_id):
    """Serialize updates on a separate file whose name survives replacement and deletion of the marker."""
    import atomic_write
    import file_lock
    require_writable_root(root)
    path = degrade_marker_path(root, platform, session_id)
    lock = atomic_write.destination(path.with_name(DEGRADE_MARKER_FILE + '.lock'))
    with file_lock.exclusive(lock, must_lock=True):
        yield path


def _write_marker(path, metadata, entries):
    import atomic_write
    marker = dict(schema_version=DEGRADE_MARKER_SCHEMA, reason=metadata['reason'], ts=metadata['ts'],
                  unrecorded_inputs=entries)
    atomic_write.write_bytes(path, (json.dumps(marker, ensure_ascii=False) + '\n').encode('utf-8'))


def _combined_entries(marker, additions):
    """The destination's first copy of each delivery takes precedence over an incoming copy."""
    by_key = {}
    for entry in chain(marker.get('unrecorded_inputs', []), additions):
        by_key.setdefault(unrecorded_input_key(entry), entry)
    return list(by_key.values())


def write_degrade_marker(root, platform, session_id, *, reason=None, entry=None):
    """Append a delivery once. Only an explicit failure replaces a previous reason and timestamp."""
    with _locked_marker(root, platform, session_id) as path:
        marker = _read_marker(path) or {}
        if reason is not None or not _has_marker_metadata(marker):
            marker['reason'] = INPUT_RECORDING_UNFINISHED if reason is None else reason
            marker['ts'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        _write_marker(path, marker, _combined_entries(marker, [] if entry is None else [entry]))


def clear_unrecorded_inputs(root, platform, session_id, keys):
    """Remove only the deliveries the successful hook saw before recording its input."""
    with _locked_marker(root, platform, session_id) as path:
        marker = _read_marker(path, strict=True)
        if marker is None:
            return
        remaining = [item for item in marker['unrecorded_inputs'] if unrecorded_input_key(item) not in keys]
        if remaining:
            _write_marker(path, marker, remaining)
        else:
            path.unlink()


def merge_degrade_marker(source_root, destination_root, platform, session_id):
    """Add missing source deliveries while keeping the destination's failure reason and time."""
    source = _read_marker(degrade_marker_path(source_root, platform, session_id), strict=True)
    if source is None:
        return
    with _locked_marker(destination_root, platform, session_id) as path:
        target = _read_marker(path) or {}
        metadata = target if _has_marker_metadata(target) else source
        _write_marker(path, metadata, _combined_entries(target, source['unrecorded_inputs']))


def _module_name(path):
    """The plain name while it is free or already holds this file; a per-path name beside another ledger."""
    retained = sys.modules.get(MODULE_NAME)
    if retained is None or (getattr(retained, "__file__", None)
                            and Path(retained.__file__).resolve() == path):
        return MODULE_NAME
    return MODULE_NAME + "_" + hashlib.sha256(str(path).encode()).hexdigest()[:16]


def load_ledger(path=LEDGER_PATH):
    """The ledger module at `path`, loaded once per process; absent raises LedgerUnavailable, broken raises its own error."""
    path = Path(path).resolve()
    name = _module_name(path)
    retained = sys.modules.get(name)
    if retained is not None and getattr(retained, "__file__", None) and Path(retained.__file__).resolve() == path:
        return retained
    if not path.is_file():
        raise LedgerUnavailable(path)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise LedgerUnavailable(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def coordinates(source):
    """(ledger, resolved root, owner) for an exact root and native owner; CoordinateError names what is missing."""
    root = source.get("GHOST_ALICE_SESSION_INTENT_ROOT")
    owner = {key: source.get("GHOST_ALICE_" + key.upper()) for key in ("platform", "session_id")}
    if not (isinstance(root, str) and Path(root).is_absolute()):
        raise CoordinateError("ledger-root-unavailable", "Exact ledger root is required")
    if any(not isinstance(value, str) or not value for value in owner.values()):
        raise CoordinateError("owner-mismatch", "Exact native owner is required")
    if owner["platform"] == "codex" and source.get("CODEX_THREAD_ID") not in (None, "", owner["session_id"]):
        raise CoordinateError("owner-mismatch", "Native owner conflicts with the host")
    core = load_ledger()
    core.validate_identity(**owner)
    return core, Path(root).resolve(), owner


def source_environment(platform, session_id, *, root=None, native_dir=None, environment=None):
    """The environment-shaped mapping Core APIs read their coordinates from, over a copy of `environment` when given."""
    source = dict(environment) if environment is not None else {}
    source.update(GHOST_ALICE_PLATFORM=platform, GHOST_ALICE_SESSION_ID=session_id)
    if root is not None:
        source["GHOST_ALICE_SESSION_INTENT_ROOT"] = str(root)
    if native_dir is not None:
        native_key = {'codex': 'GHOST_ALICE_CODEX_DIR', 'claude': 'GHOST_ALICE_CLAUDE_DIR'}.get(platform)
        if native_key is None:
            raise ValueError(f'No native directory adapter is installed for host {platform}')
        source[native_key] = str(native_dir)
    return source
