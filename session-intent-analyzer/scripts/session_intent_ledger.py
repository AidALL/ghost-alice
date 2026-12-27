#!/usr/bin/env python3
"""Maintain a session-local semantic intent ledger.

Dependencies: Python 3.11+ standard library and the Core helpers in `_shared`.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple


_SHARED_MODULE_LOAD = threading.RLock()
# The Core helper modules whose file paths _shared_module checked, with those paths, by module name.
_CHECKED_SHARED_MODULES = {}
_UNSET = object()

SCHEMA_VERSION = "session-intent-ledger.v2"
CURRENT_SESSION_SCHEMA = "session-intent-current.v1"
SESSION_INTENT_ROOT_ENV = "GHOST_ALICE_SESSION_INTENT_ROOT"
TEXT_FIELDS = ("current_goal", "routing_summary")
LIST_FIELDS = ("constraints", "non_goals", "open_questions")
# Source labels are the response model's claims; Core code validates their spelling without checking the sender.
ACCEPTANCE_CRITERIA_SOURCES = {"user-said", "interpreted-as", "previous-tool", "system-doc"}
ACCEPTANCE_CRITERIA_SELECTABLE_SOURCES = {"user-said", "previous-tool", "system-doc"}
# Stored labels are never rewritten; readers map a legacy label to its current name.
# user-explicit is the legacy spelling of the response model's user-said claim.
LEGACY_SOURCE_ALIASES = {"user-explicit": "user-said", "inferred": "interpreted-as"}
CONDUCT_FEEDBACK_SOURCES = {"user-said", "interpreted-as"}
CONDUCT_FEEDBACK_STATUS = {"open", "encoded"}
# Stable failure families let differently named corrections recur visibly across sessions.
CONDUCT_PATTERN_CLASSES = (
    "redundant-verification",
    "missed-reverification",
    "wrong-copy-evidence",
    "unsupported-claim",
    "restatement-loop",
    "unrequested-content",
    "under-delivery",
    "unnecessary-reapproval",
    "scope-widening",
    "scope-narrowing",
    "premise-mismatch-without-stop",
    "governance-record-error",
    "domain-rule",
)
# JSON numbers must retain their exact value in the JavaScript consumers.
MAX_SHARED_INTEGER = (1 << 53) - 1
INPUT_ANCHOR_FIELDS = ("ledger_revision", "latest_input_event_id", "latest_input_digest", "latest_input_char_count")
INTAKE_CONTEXT_FIELDS = ("answered_input_event_id",)
REPLY_INTENT_FIELDS = ("current_goal", "constraints", "non_goals", "latest_scope")
REVIEW_CONTEXT_FIELDS = ("constraints", "non_goals", "decisions", "latest_scope")
# Names of the events that record an input. The last one records an input that an earlier release staged only.
OBSERVED_INPUT_EVENT_NAMES = ("input-observed", "user-input-observed")
STAGED_INPUT_EVENT_NAME = "staged-input-recorded"
INPUT_EVENT_NAMES = OBSERVED_INPUT_EVENT_NAMES + (STAGED_INPUT_EVENT_NAME,)
# Names of the events that record a write of the response model; each event's input_event_id names the input it answers.
MODEL_RECORD_EVENT_NAMES = ("intent-updated", "acceptance-criteria-ownership-bound", "response-route-recorded")


def _shared_module(name):
    """Load the sibling Core helper; installation preserves this shared layout.

    The module object whose file path was checked is kept with that path. While sys.modules holds that object under
    the name, a call returns it without checking the path again.
    """
    with _SHARED_MODULE_LOAD:  # one thread loads a helper; the others wait for the loaded module
        retained = sys.modules.get(name)
        checked, path = _CHECKED_SHARED_MODULES.get(name, (None, None))
        if retained is None or retained is not checked:
            path = Path(__file__).resolve().parents[2] / "_shared" / (name + ".py")
        if str(path.parent) not in sys.path:
            sys.path.insert(0, str(path.parent))
        if retained is not None and retained is checked:
            return retained
        if retained is not None and Path(retained.__file__).resolve() == path:
            _CHECKED_SHARED_MODULES[name] = retained, path
            return retained
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Core code helper {name} is unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        _CHECKED_SHARED_MODULES[name] = module, path
        return module


def default_root(
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    return _shared_module('install_destination').default_ledger_root(env=env)


def utc_now() -> str:
    return _shared_module("timestamps").utc_now()


def safe_component(value: str | None, fallback: str = "unknown") -> str:
    return _shared_module("session_identity").safe_component(value, fallback)


def text_digest(value: str | bytes) -> str:
    return _shared_module("source_reference").text_digest(value)


def json_digest(value: Any) -> str:
    return _shared_module("source_reference").json_digest(value)


def build_input_observation(*, platform: str, session_id: str,
                            raw_input=_UNSET, raw_user_input=_UNSET) -> dict[str, Any]:
    if raw_user_input is not _UNSET:
        if raw_input is not _UNSET and raw_input != raw_user_input:
            raise ValueError("raw_input and legacy raw_user_input conflict")
        raw_input = raw_user_input
    if raw_input is _UNSET:
        raise TypeError("build_input_observation requires raw_input")
    moment = datetime.now(timezone.utc)
    timestamps = _shared_module("timestamps")
    observed_at = timestamps.format_timestamp(moment)
    observation: dict[str, Any] = {
        "observed_at": observed_at,
        "observed_at_microseconds": timestamps.format_timestamp(moment, microseconds=True),
        "input_event_id": "",
        "input_digest": "",
        "input_char_count": 0,
    }
    if raw_input is None:
        return observation
    digest = text_digest(raw_input)
    observation["input_digest"] = digest
    observation["input_char_count"] = len(raw_input)
    observation["input_event_id"] = json_digest({
        "event": "input-observed",
        "platform": platform,
        "session_id": session_id,
        "input_digest": digest,
        "observed_at": observed_at,
        "event_nonce": uuid.uuid4().hex,
    })
    return observation


def session_coordinates(root: Path, platform: str, session_id: str) -> dict[str, str]:
    """Identify the session for hooks and CLI callers, even before its first write."""
    validate_identity(platform, session_id)
    return {"ledger_root": str(root.expanduser().resolve()), "platform": platform, "session_id": session_id}


def session_paths(root: Path, platform: str, session_id: str) -> dict[str, Path]:
    """Return portable file locations. A ledger commit need not create these files."""
    session_dir = root.expanduser() / safe_component(platform) / safe_component(session_id)
    return {
        "dir": session_dir,
        "state": session_dir / "intent-state.json",
        "events": session_dir / "intent-events.jsonl",
    }


def current_session_pointer_path(root: Path, platform: str) -> Path:
    return root.expanduser() / safe_component(platform) / "current-session.json"


def write_current_session_pointer(root: Path, platform: str, session_id: str) -> Path:
    _shared_module('ledger_access').require_writable_root(root)
    paths = session_paths(root, platform, session_id)
    pointer = current_session_pointer_path(root, platform)
    payload = {
        "schema_version": CURRENT_SESSION_SCHEMA,
        "platform": platform,
        "session_id": safe_component(session_id),
        "state_path": str(paths["state"]),
        "updated_at": utc_now(),
    }
    write_json(pointer, payload)
    return pointer


def read_current_session_pointer(root: Path, platform: str, *, transaction: sqlite3.Connection | None = None) -> str:
    with _read_connection(root, transaction) as connection:
        if connection is not None:
            row = connection.execute("SELECT session_id FROM session_discovery WHERE platform=?", (platform,)).fetchone()
            if row:
                return row[0]
    path = current_session_pointer_path(root, platform)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    if data.get("schema_version") != CURRENT_SESSION_SCHEMA:
        return ""
    return safe_component(str(data.get("session_id") or ""), "")


def resolve_session_id(
    *,
    root: Path | None = None,
    platform: str,
    explicit: str | None = None,
    payload: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    for_write: bool = False,
) -> str:
    root = default_root() if root is None else root
    identity = _shared_module("session_identity")
    for candidate in (
        explicit,
        *identity.session_candidates(safe_component(platform), payload or {}, env or {}),
    ):
        if for_write and candidate not in (None, ""):
            validate_identity(platform, candidate)
            return candidate
        value = safe_component(str(candidate or ""), "")
        if value:
            return value
    if for_write:
        raise ValueError("session identity is required for intake; a shared pointer cannot select a write destination")
    return safe_component(read_current_session_pointer(root, platform), "") or "unknown"


def default_state(platform: str, session_id: str) -> dict[str, Any]:
    now = utc_now()
    return {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "session_id": session_id,
        "ledger_revision": 0,
        "non_input_revision": 0,
        "latest_input_event_id": "",
        "answered_input_event_id": "",
        "pending_native_inputs": [],
        "unrecorded_native_inputs": [],
        "native_input_last_boundary": None,
        "latest_input_digest": "",
        "latest_input_char_count": 0,
        "created_at": now,
        "updated_at": now,
        "current_goal": "",
        "constraints": [],
        "non_goals": [],
        "open_questions": [],
        "acceptance_criteria": [],
        "work_units": [],
        "response_route": None,
        "decisions": [],
        "conduct_feedback": [],
        "intake_status": "pending",
    }


def _atomic_write(path: Path, text: str) -> None:
    """Replace one file; readers see either complete version, never a prefix, and its new name survives a power loss."""
    _shared_module("install_destination")  # the writer imports this guard by name
    _shared_module("atomic_write").write_bytes(path, text.encode("utf-8"), sync_folder=True)


def write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def validate_identity(platform: str, session_id: str) -> None:
    """Mutation identities are exact, never sanitized aliases of another ID."""
    identity = _shared_module("session_identity")
    for value in (platform, session_id):
        if not identity.is_exact(value):
            raise ValueError("invalid ledger identity: use the exact canonical platform and session ID from the session receipt")


def _load_legacy_state(paths: dict[str, Path], platform: str, session_id: str, *, data=None) -> dict[str, Any]:
    if not paths["state"].exists():
        if paths["events"].exists():
            raise ValueError("ledger state is missing but audit exists; inspect and restore the state before writing")
        return default_state(platform, session_id)
    if data is None:
        try:
            data = json.loads(paths["state"].read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeError):
            raise ValueError("ledger state is corrupt; inspect and restore it before writing") from None
    if not isinstance(data, dict) or data.get("schema_version") not in {"session-intent-ledger.v1", SCHEMA_VERSION}:
        raise ValueError("ledger state header is missing or unsupported; inspect it before writing")
    if data.get("platform") != platform or data.get("session_id") != session_id:
        raise ValueError("persisted ledger identity mismatch; no mutation was applied")
    revision = data.get("ledger_revision", 0)
    if type(revision) is not int or not 0 <= revision <= MAX_SHARED_INTEGER:
        raise ValueError("ledger revision is invalid; inspect it before writing")
    has_anchor = any(key in data for key in INPUT_ANCHOR_FIELDS)
    if has_anchor and not all(key in data for key in INPUT_ANCHOR_FIELDS):
        raise ValueError("ledger input anchor is incomplete; inspect it before writing")
    state = default_state(platform, session_id)
    state.update(data)
    # Missing means the first revision check or write must read the imported events.
    # Zero would assert that the response model has never written to this session.
    if "non_input_revision" not in data:
        del state["non_input_revision"]
    # Reading imported state must not fabricate a creation/update instant
    # on every call. Unknown historical timestamps stay explicitly unknown.
    for key in ("created_at", "updated_at"):
        if key not in data:
            state[key] = ""
    if not has_anchor:
        # For imported v1 state without an anchor, recover it from the validated
        # audit before committing the session to SQLite.
        try:
            for event in _legacy_events(paths, platform, session_id):
                if event.get("event") in OBSERVED_INPUT_EVENT_NAMES:
                    if not event.get("event_id") or not event.get("input_digest"):
                        raise ValueError("legacy input lineage is incomplete")
                    state["latest_input_event_id"] = event["event_id"]
                    state["latest_input_digest"] = event["input_digest"]
                    state["latest_input_char_count"] = event.get("input_char_count", 0)
        except (json.JSONDecodeError, UnicodeError):
            raise ValueError("source ledger audit is corrupt; inspect it before writing") from None
    for key in ("latest_input_event_id", "latest_input_digest"):
        if not isinstance(state.get(key), str):
            raise ValueError("ledger input lineage is invalid")
    if bool(state["latest_input_event_id"]) != bool(state["latest_input_digest"]):
        raise ValueError("ledger input lineage is incomplete")
    count = state.get("latest_input_char_count")
    if type(count) is not int or not 0 <= count <= MAX_SHARED_INTEGER:
        raise ValueError("ledger input character count is invalid; inspect it before writing")
    return state


def _is_model_record(event: dict[str, Any]) -> bool:
    """Whether the response model recorded the event: one of its writes, or an input event of an earlier release that
    also carries the delta sent with the input."""
    return event.get("event") in MODEL_RECORD_EVENT_NAMES or bool(event.get("delta_keys"))


def _non_input_revision(connection: sqlite3.Connection, state: dict[str, Any]) -> int:
    """The ledger revision of the session's last record of the response model, or 0 without one.

    The state stores the value. A state that an earlier release recorded lacks it, and the session's events give it.
    """
    if type(state.get("non_input_revision")) is int:
        return state["non_input_revision"]
    for (raw,) in connection.execute(
            "SELECT event_json FROM intent_events WHERE platform=? AND session_id=? ORDER BY sequence DESC",
            (state["platform"], state["session_id"])):
        event = json.loads(raw)
        if _is_model_record(event) and type(event.get("ledger_revision")) is int:
            return event["ledger_revision"]
    return 0


def _expected_revision_in_range(connection: sqlite3.Connection, state: dict[str, Any], expected_revision: Any) -> bool:
    """Accept revisions from the last model record through the latest ledger revision, inclusive.

    Intake alone leaves the expected revision usable. An interpretation update, ownership binding or
    registration advances the lower bound. A legacy input carrying a delta also counts as a model record.
    The loader treats a missing legacy revision as zero.
    """
    return (type(expected_revision) is int
            and _non_input_revision(connection, state) <= expected_revision <= state.get("ledger_revision", 0))


def _check_expected(connection: sqlite3.Connection, state: dict[str, Any], expected_input_event_id: str | None,
                    expected_revision: int | None, *, new_input: bool = False) -> None:
    if expected_revision is not None and not _expected_revision_in_range(connection, state, expected_revision):
        raise ValueError("stale ledger revision; read the current state and re-evaluate before writing")
    active_input = state["latest_input_event_id"]
    if active_input and expected_input_event_id is None and not new_input:
        raise ValueError("expected-input-event-id is required; name the input this write answers (session_intent_ledger.py --read-intent returns input_event_id and answered_input_event_id)")
    if expected_input_event_id is not None and not _recorded_observations(connection, state, {expected_input_event_id}):
        raise ValueError("unrecorded input event; name an input that Core code recorded in this session (a copied legacy input cannot bind a write)")


STORAGE_SCHEMA_VERSION = 2
LEGACY_STORAGE_VERSION = 1


def storage_database_path(root: Path) -> Path:
    return Path(root).expanduser().resolve() / "ghost-state.sqlite3"


def storage_is_initialized(root: Path) -> bool:
    database = storage_database_path(root)
    return database.exists() or (database.parent / ".sqlite-authority.json").exists()


def _require_database_if_initialized(root: Path) -> None:
    database = storage_database_path(root)
    if (database.parent / ".sqlite-authority.json").exists() and not database.is_file():
        raise ValueError("authoritative SQLite database is missing; restore it, do not use JSON exports as authority")


def _check_database(connection: sqlite3.Connection) -> int:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (LEGACY_STORAGE_VERSION, STORAGE_SCHEMA_VERSION):
        raise ValueError("unsupported Ghost state database schema; no JSON fallback is permitted")
    return version


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _declare_immutable_rows(connection: sqlite3.Connection, table: str, trigger_prefix: str, message: str) -> None:
    """Declare the triggers that abort every UPDATE and DELETE of the table's rows with the message."""
    for operation in ('UPDATE', 'DELETE'):
        connection.execute(f'''CREATE TRIGGER IF NOT EXISTS {trigger_prefix}_{operation.lower()}
            BEFORE {operation} ON {table}
            BEGIN SELECT RAISE(ABORT, '{message}'); END''')


def _initialize_database(connection: sqlite3.Connection) -> None:
    # Individual statements preserve the caller's transaction; executescript
    # would implicitly commit and break Core atomicity.
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, LEGACY_STORAGE_VERSION, STORAGE_SCHEMA_VERSION):
        raise ValueError("unsupported Ghost state database schema")
    if version == 0 and _has_table(connection, 'sessions'):
        raise ValueError("unversioned session database; restore its schema version before writing")
    connection.execute("""CREATE TABLE IF NOT EXISTS sessions (
        platform TEXT NOT NULL, session_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 0), input_event_id TEXT NOT NULL,
        state_json TEXT NOT NULL, PRIMARY KEY(platform, session_id))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS intent_events (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, sequence INTEGER NOT NULL,
        mutation_id TEXT, event_json TEXT NOT NULL,
        PRIMARY KEY(platform, session_id, sequence),
        FOREIGN KEY(platform, session_id) REFERENCES sessions(platform, session_id))""")
    connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS intent_mutations
        ON intent_events(platform, session_id, mutation_id) WHERE mutation_id IS NOT NULL""")
    connection.execute("""CREATE INDEX IF NOT EXISTS intent_input_id
        ON intent_events(platform, session_id, json_extract(event_json, '$.event_id'))""")
    connection.execute("""CREATE INDEX IF NOT EXISTS intent_legacy_stages
        ON intent_events(platform, session_id, sequence)
        WHERE json_extract(event_json,'$.event')='native-input-staged'
        AND json_type(event_json,'$.input_event_id') IS NULL""")
    connection.execute("""CREATE TABLE IF NOT EXISTS canonical_intakes (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, input_event_id TEXT NOT NULL,
        input_digest TEXT NOT NULL, input_char_count INTEGER NOT NULL CHECK(input_char_count >= 0),
        event_sequence INTEGER NOT NULL CHECK(event_sequence > 0), PRIMARY KEY(platform, session_id),
        FOREIGN KEY(platform, session_id, event_sequence)
        REFERENCES intent_events(platform, session_id, sequence))""")
    connection.execute('''CREATE TABLE IF NOT EXISTS core_context_intakes (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, input_event_id TEXT NOT NULL,
        payload_json TEXT NOT NULL, staged_sequence INTEGER NOT NULL, resolved_sequence INTEGER NOT NULL,
        PRIMARY KEY(platform,session_id,input_event_id),
        FOREIGN KEY(platform,session_id,staged_sequence) REFERENCES intent_events(platform,session_id,sequence),
        FOREIGN KEY(platform,session_id,resolved_sequence) REFERENCES intent_events(platform,session_id,sequence))''')
    _declare_immutable_rows(connection, 'core_context_intakes', 'immutable_context_intake', 'immutable context intake')
    connection.execute("""CREATE TABLE IF NOT EXISTS core_input_texts (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, input_event_id TEXT NOT NULL,
        input_text TEXT NOT NULL, event_sequence INTEGER NOT NULL,
        PRIMARY KEY(platform, session_id, input_event_id),
        FOREIGN KEY(platform, session_id, event_sequence) REFERENCES intent_events(platform, session_id, sequence))""")
    _declare_immutable_rows(connection, 'core_input_texts', 'immutable_input_text', 'immutable input text')
    connection.execute("""CREATE TABLE IF NOT EXISTS core_reply_texts (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, reply_key TEXT NOT NULL,
        observation_id TEXT NOT NULL, body_digest TEXT NOT NULL, reply_text TEXT NOT NULL,
        PRIMARY KEY(platform,session_id,reply_key),
        FOREIGN KEY(platform,session_id) REFERENCES sessions(platform,session_id))""")
    _declare_immutable_rows(connection, 'core_reply_texts', 'immutable_reply_text', 'immutable reply text')
    connection.execute("""CREATE TABLE IF NOT EXISTS core_reply_links (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, reply_key TEXT NOT NULL,
        input_event_id TEXT NOT NULL, registration_sequence INTEGER, intent_json TEXT NOT NULL,
        PRIMARY KEY(platform,session_id,reply_key),
        FOREIGN KEY(platform,session_id,reply_key) REFERENCES core_reply_texts(platform,session_id,reply_key),
        FOREIGN KEY(platform,session_id,registration_sequence) REFERENCES intent_events(platform,session_id,sequence))""")
    _declare_immutable_rows(connection, 'core_reply_links', 'immutable_reply_link', 'immutable reply link')
    connection.execute("""CREATE INDEX IF NOT EXISTS replies_for_input
        ON core_reply_links(platform,session_id,input_event_id,reply_key)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS core_delegations (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, event_id TEXT NOT NULL,
        turn_id TEXT NOT NULL, request_json TEXT NOT NULL, request_digest TEXT NOT NULL,
        PRIMARY KEY(platform,session_id,event_id),
        FOREIGN KEY(platform,session_id) REFERENCES sessions(platform,session_id))""")
    _declare_immutable_rows(connection, 'core_delegations', 'immutable_delegation', 'immutable delegation')
    connection.execute("""CREATE TABLE IF NOT EXISTS core_reply_origins (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, reply_key TEXT NOT NULL,
        reply_event_id TEXT, event_id TEXT, origin_json TEXT NOT NULL,
        confirmed INTEGER NOT NULL CHECK(confirmed IN (0,1)),
        PRIMARY KEY(platform,session_id,reply_key,confirmed), UNIQUE(platform,session_id,reply_event_id),
        FOREIGN KEY(platform,session_id,reply_key) REFERENCES core_reply_texts(platform,session_id,reply_key),
        FOREIGN KEY(platform,session_id,event_id) REFERENCES core_delegations(platform,session_id,event_id))""")
    _declare_immutable_rows(connection, 'core_reply_origins', 'immutable_reply_origin', 'immutable reply origin')
    connection.execute("""CREATE TABLE IF NOT EXISTS core_input_summaries (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, event_sequence INTEGER NOT NULL,
        summary TEXT NOT NULL,
        PRIMARY KEY(platform, session_id, event_sequence),
        FOREIGN KEY(platform, session_id, event_sequence) REFERENCES intent_events(platform, session_id, sequence))""")
    _declare_immutable_rows(connection, 'core_input_summaries', 'immutable_input_summary', 'immutable input summary')
    connection.execute("""CREATE TABLE IF NOT EXISTS legacy_migrations (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, sources_json TEXT NOT NULL,
        imported_at TEXT NOT NULL, PRIMARY KEY(platform, session_id),
        FOREIGN KEY(platform, session_id) REFERENCES sessions(platform, session_id))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS legacy_import_counts (
        platform TEXT NOT NULL, session_id TEXT NOT NULL, event_count INTEGER NOT NULL CHECK(event_count >= 0),
        PRIMARY KEY(platform, session_id),
        FOREIGN KEY(platform, session_id) REFERENCES sessions(platform, session_id))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS session_discovery (
        platform TEXT PRIMARY KEY, session_id TEXT NOT NULL,
        FOREIGN KEY(platform, session_id) REFERENCES sessions(platform, session_id))""")
    if version == 0:
        _shared_module('ledger_criteria').create_schema(connection)
        _shared_module('ledger_registrations').initialize(connection)
        connection.execute(f"PRAGMA user_version = {STORAGE_SCHEMA_VERSION}")


def _enable_wal(connection: sqlite3.Connection) -> None:
    # Concurrent first opens may return SQLITE_BUSY while changing journal
    # mode without invoking SQLite's busy handler. Retry only this setup step;
    # no semantic transaction has begun and no user mutation is replayed.
    deadline = time.monotonic() + 10.0
    while True:
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


@contextmanager
def storage_transaction(root: Path):
    """One durable unit of work.

    Lock waiting limits contention, not the lifetime of an autonomous task.
    Connections are operation-local and must be passed explicitly to nested
    writers; this also works when adapters load the module under another name.
    """
    _shared_module('ledger_access').require_writable_root(root)
    database = storage_database_path(root)
    _require_database_if_initialized(root)
    _shared_module("install_destination").assert_mutation_path(database)
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database, timeout=10, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        _enable_wal(connection)
        connection.execute("PRAGMA synchronous = FULL")
        # Schema creation is independent of session import. A failed import
        # leaves an empty, usable database instead of a half-imported session.
        connection.execute("BEGIN IMMEDIATE")
        _initialize_database(connection)
        connection.commit()
        marker = database.parent / ".sqlite-authority.json"
        if not marker.exists():
            # The authority marker prevents fallback to JSON if the database is lost.
            # Write it before the first semantic commit; recovery restores the database.
            write_json(marker, {"schema_version": "ghost-sqlite-authority.v1", "database": database.name})
        connection.execute("BEGIN IMMEDIATE")
        try:
            _check_database(connection)
            yield connection
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
    finally:
        connection.close()


def _validate_transaction(root: Path, transaction: sqlite3.Connection) -> None:
    databases = transaction.execute("PRAGMA database_list").fetchall()
    main = next((row[2] for row in databases if row[1] == "main"), "")
    if not main or Path(main).resolve() != storage_database_path(root):
        raise ValueError("transaction database does not match the requested ledger root")
    if not transaction.in_transaction:
        raise ValueError("an active storage transaction is required")
    _check_database(transaction)


@contextmanager
def _transaction(root: Path, transaction: sqlite3.Connection | None = None):
    if transaction is not None:
        _shared_module('ledger_access').require_writable_root(root)
        _validate_transaction(root, transaction)
        # A failed nested operation cannot leave half its changes in an outer
        # transaction whose caller catches the exception and continues.
        savepoint = "ghost_" + uuid.uuid4().hex
        transaction.execute(f"SAVEPOINT {savepoint}")
        try:
            yield transaction
        except BaseException:
            transaction.execute(f"ROLLBACK TO {savepoint}")
            raise
        finally:
            transaction.execute(f"RELEASE {savepoint}")
    else:
        with storage_transaction(root) as connection:
            yield connection


@contextmanager
def _read_connection(root: Path, transaction: sqlite3.Connection | None = None):
    if transaction is not None:
        _validate_transaction(root, transaction)
        yield transaction
        return
    database = storage_database_path(root)
    _require_database_if_initialized(root)
    if not database.exists():
        yield None
        return
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None)
    try:
        connection.execute("BEGIN")
        _check_database(connection)
        yield connection
    finally:
        connection.close()


def _session_header(connection, platform: str, session_id: str, *, fields=()):
    if connection is None:
        return None
    columns = "state_json"
    if fields:
        fields = ("schema_version", "platform", "session_id", *INPUT_ANCHOR_FIELDS, *fields)
        paths = [f"'$.{field}'" for field in fields]
        types = ", ".join(f"json_type(state_json, {path})" for path in paths)
        # Multi-path json_extract preserves JSON booleans. The types distinguish a missing
        # field from a stored null, which matters for the intake and context checks below.
        columns = f"json_extract(state_json, {', '.join(paths)}), json_array({types})"
    row = connection.execute(f"SELECT revision,input_event_id,{columns} FROM sessions WHERE platform=? AND session_id=?",
                             (platform, session_id)).fetchone()
    if row is None:
        return None
    state = json.loads(row[2])
    if fields:
        state = {field: value for field, value, kind in zip(fields, state, json.loads(row[3])) if kind is not None}
    if (not isinstance(state, dict) or state.get("schema_version") not in {"session-intent-ledger.v1", SCHEMA_VERSION}
            or state.get("platform") != platform or state.get("session_id") != session_id
            or type(state.get("ledger_revision")) is not int or state["ledger_revision"] != row[0]
            or state.get("latest_input_event_id") != row[1]):
        raise ValueError("database session identity or revision is inconsistent")
    if not 0 <= state["ledger_revision"] <= MAX_SHARED_INTEGER:
        raise ValueError("ledger revision is invalid")
    if not all(key in state for key in INPUT_ANCHOR_FIELDS):
        raise ValueError("ledger input anchor is incomplete")
    for key in ("latest_input_event_id", "latest_input_digest"):
        if not isinstance(state[key], str):
            raise ValueError("ledger input lineage is invalid")
    if bool(state["latest_input_event_id"]) != bool(state["latest_input_digest"]):
        raise ValueError("ledger input lineage is incomplete")
    count = state["latest_input_char_count"]
    if type(count) is not int or not 0 <= count <= MAX_SHARED_INTEGER:
        raise ValueError("ledger input character count is invalid")
    return state


def _expand_route(connection, state):
    ref = state.get("response_route")
    if not isinstance(ref, dict) or "registration_sequence" not in ref:
        return
    if set(ref) != {"registration_sequence", "status"} or ref["status"] not in ("ready", "stale"):
        raise _response_route_module().RouteSchemaError("invalid latest registration reference")
    sequence = ref["registration_sequence"]
    original = _shared_module("ledger_registrations").ready_projection(
        connection, state["platform"], state["session_id"], sequence)
    state["response_route"] = dict(original, registration_sequence=sequence, status=ref["status"])


def _stored_state(connection, platform: str, session_id: str):
    state = _session_header(connection, platform, session_id)
    if state is not None and _check_database(connection) == STORAGE_SCHEMA_VERSION:
        criteria = _shared_module("ledger_criteria")
        state["acceptance_criteria"] = criteria.read_current(connection, platform, session_id)
        state["work_units"] = criteria.read_registry(connection, platform, session_id)
        _expand_route(connection, state)
    return state


def _legacy_events(paths: dict[str, Path], platform: str, session_id: str) -> list[dict[str, Any]]:
    if not paths["events"].exists():
        return []
    result = []
    for line in _shared_module('text_lines').split_lines(paths["events"].read_text(encoding="utf-8")):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("platform") != platform or event.get("session_id") != session_id:
            raise ValueError("legacy ledger audit identity mismatch")
        result.append(event)
    return result


def _legacy_import(paths: dict[str, Path], platform: str, session_id: str):
    """The JSON-era state and audit with the pending audit event merged; the third value names the mismatch, or None."""
    state = _load_legacy_state(paths, platform, session_id)
    events = _legacy_events(paths, platform, session_id)
    pending = state.pop("pending_audit_event", None)
    if pending is not None:
        if (not isinstance(pending, dict) or pending.get("platform") != platform
                or pending.get("session_id") != session_id or not pending.get("mutation_id")
                or pending.get("ledger_revision") != state["ledger_revision"]):
            return state, events, "pending ledger audit is invalid"
        matches = [row for row in events if row.get("mutation_id") == pending["mutation_id"]]
        if matches and matches != [pending]:
            return state, events, "ledger audit conflicts with committed state"
        if not matches:
            events.append(pending)
    return state, events, None


def _save_state(connection, state, *, write_current=True, write_registry=True, imported=False, event=None):
    relational = _check_database(connection) == STORAGE_SCHEMA_VERSION
    payload = state
    if relational:
        payload = {k: v for k, v in state.items() if k not in ("acceptance_criteria", "work_units")}
        route = state.get("response_route")
        if isinstance(route, dict) and "registration_sequence" in route:
            payload["response_route"] = {k: route[k] for k in ("registration_sequence", "status")}
    connection.execute("""INSERT INTO sessions VALUES(?,?,?,?,?)
        ON CONFLICT(platform,session_id) DO UPDATE SET revision=excluded.revision,
        input_event_id=excluded.input_event_id,state_json=excluded.state_json""",
        (state["platform"], state["session_id"], state["ledger_revision"], state["latest_input_event_id"],
         json.dumps(payload, ensure_ascii=False, sort_keys=True)))
    if relational and (write_current or write_registry):
        criteria = _shared_module("ledger_criteria")
        owner = state["platform"], state["session_id"]
        if write_current:
            criteria.write_current(connection, *owner, state["acceptance_criteria"], imported=imported, event=event)
        if write_registry:
            criteria.write_registry(connection, *owner, state["work_units"])


def _next_event_sequence(connection, platform, session_id):
    return connection.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM intent_events WHERE platform=? AND session_id=?",
                              (platform, session_id)).fetchone()[0]


def _append_event(connection, platform, session_id, event, sequence=None):
    if sequence is None:
        sequence = _next_event_sequence(connection, platform, session_id)
    connection.execute("""INSERT INTO intent_events(platform,session_id,sequence,mutation_id,event_json)
        VALUES(?,?,?,?,?)""",
        (platform, session_id, sequence, event.get("mutation_id") or None,
         json.dumps(event, ensure_ascii=False, sort_keys=True)))


def _load_state_for_update(connection, paths, platform, session_id):
    state = _stored_state(connection, platform, session_id)
    if state is not None:
        return state
    sources = {key: hashlib.sha256(paths[key].read_bytes()).hexdigest()
               for key in ("state", "events") if paths[key].exists()}
    state, events, mismatch = _legacy_import(paths, platform, session_id)
    if mismatch is not None:
        raise ValueError(mismatch)
    # The destination retains the history, but only its own inputs can bind a response.
    state["answered_input_event_id"] = ""
    if isinstance(state.get("response_route"), dict):
        state["response_route"].pop("registration_sequence", None)
        state["response_route"]["status"] = "stale"
    # Detect source-file mutations during import; source writers
    # must be stopped during import. The originals remain a recovery source.
    after = {key: hashlib.sha256(paths[key].read_bytes()).hexdigest()
             for key in ("state", "events") if paths[key].exists()}
    if after != sources:
        raise ValueError("JSON source changed during import; retry after stopping its writer")
    _save_state(connection, state, imported=bool(sources))
    for event in events:
        _append_event(connection, platform, session_id, event)
    if sources:
        connection.execute("INSERT INTO legacy_migrations VALUES(?,?,?,?)",
                           (platform, session_id, json.dumps(sources, sort_keys=True), utc_now()))
        connection.execute("INSERT INTO legacy_import_counts VALUES(?,?,?)", (platform, session_id, len(events)))
    return state


def migrate_session(*, root: Path | None = None, platform: str, session_id: str,
                    transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    with _transaction(root, transaction) as connection:
        return _load_state_for_update(connection, session_paths(root, platform, session_id), platform, session_id)


def _write_state_and_event(connection, state: dict[str, Any], event: dict[str, Any], *, registration=None) -> int:
    """Write one revision in the caller's transaction and return its event sequence."""
    if state["ledger_revision"] >= MAX_SHARED_INTEGER:
        raise ValueError("ledger revision has reached the shared JSON integer limit; no mutation was applied")
    state["schema_version"] = SCHEMA_VERSION
    if type(state.get("non_input_revision")) is not int:
        # A state that an earlier release recorded stores the value from its first write on.
        state["non_input_revision"] = _non_input_revision(connection, state)
    state["ledger_revision"] += 1
    if _is_model_record(event):
        state["non_input_revision"] = state["ledger_revision"]
    event.update(ledger_revision=state["ledger_revision"], mutation_id=uuid.uuid4().hex)
    sequence = _next_event_sequence(connection, state["platform"], state["session_id"])
    if registration is not None:
        state["response_route"] = dict(registration, registration_sequence=sequence)
    _save_state(connection, state,
                write_current=(event["event"] == "acceptance-criteria-ownership-bound"
                               or "acceptance_criteria" in event.get("delta_keys", ())),
                write_registry=event["event"] == "response-route-recorded", event=event)
    _append_event(connection, state["platform"], state["session_id"], event, sequence)
    if registration is not None:
        _shared_module("ledger_registrations").write_selection(connection, sequence, registration)
    if state["session_id"] != "unknown":
        connection.execute("""INSERT INTO session_discovery VALUES(?,?)
            ON CONFLICT(platform) DO UPDATE SET session_id=excluded.session_id""", (state["platform"], state["session_id"]))
    return sequence


def read_session_state(*, root: Path | None = None, platform: str, session_id: str,
                       recover_audit: bool = False, transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Read authority without creating files. JSON recovery requires explicit import."""
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    if recover_audit:
        return migrate_session(root=root, platform=platform, session_id=session_id, transaction=transaction)
    with _read_connection(root, transaction) as connection:
        state = _stored_state(connection, platform, session_id)
        if state is not None:
            return state
        paths = session_paths(root, platform, session_id)
        # Preserve absent input metadata rather than inventing proof of a
        # current intake. Normalize only after validating its audit.
        if not paths["state"].exists():
            _load_legacy_state(paths, platform, session_id)
            return {}
        raw = json.loads(paths["state"].read_text(encoding="utf-8"))
        _load_legacy_state(paths, platform, session_id, data=raw)
        # Preserve the pending import marker; import reconciles it atomically.
        return raw


def read_session_events(*, root: Path | None = None, platform: str, session_id: str,
                        transaction: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    with _read_connection(root, transaction) as connection:
        if _session_header(connection, platform, session_id) is not None:
            history = _shared_module("ledger_registrations")
            return [history.public_event(connection, platform, session_id, sequence, json.loads(raw))
                    for sequence, raw in connection.execute(
                        "SELECT sequence,event_json FROM intent_events WHERE platform=? AND session_id=? ORDER BY sequence",
                        (platform, session_id))]
        return _legacy_events(session_paths(root, platform, session_id), platform, session_id)


def list_session_states(root: Path) -> list[dict[str, Any]]:
    return _read_session_states(root, Path(root).glob("*/*/intent-state.json"))


def _read_session_states(root: Path, legacy_states: Iterable[Path]) -> list[dict[str, Any]]:
    identities = set()
    with _read_connection(root) as connection:
        if connection is not None:
            identities.update(connection.execute("SELECT platform,session_id FROM sessions"))
    identities.update((p.parent.parent.name, p.parent.name) for p in legacy_states)
    return [read_session_state(root=root, platform=p, session_id=s) for p, s in sorted(identities)]


_LINK_KINDS = ('link', 'directory-link')
_DATABASES = ('ghost-state.sqlite3', 'session-checks.sqlite3')
_DATABASE_SIDECARS = {name + suffix for name in _DATABASES for suffix in ('-wal', '-shm', '-journal')}


def _ledger_directory(path: Path) -> bool:
    """Check the named directory before resolving a root or descending into a child."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(info, 'st_file_attributes', 0)
    return stat.S_ISDIR(info.st_mode) and not (attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _ledger_entries(root: Path) -> Iterator[tuple[Path, str]]:
    """Classify the entries for a move without following links or opening file contents."""
    if not os.path.lexists(root):
        return
    pending = [root]
    while pending:
        parent = pending.pop()
        if not _ledger_directory(parent):
            raise ValueError(f'Ledger snapshot requires an unlinked directory at {parent}')
        with os.scandir(parent) as entries:
            for entry in entries:
                path = parent / entry.name
                info = entry.stat(follow_symlinks=False)
                attributes = getattr(info, 'st_file_attributes', 0)
                # SQLite owns these names only at the ledger root. Validate sidecars before excluding them.
                name = os.path.normcase(entry.name) if parent == root else ''
                if name in _DATABASES or name in _DATABASE_SIDECARS:
                    if not stat.S_ISREG(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        role = 'database' if name in _DATABASES else 'database sidecar'
                        raise ValueError(f'Ledger snapshot requires an unlinked {role}: {path}')
                    if name in _DATABASES:
                        yield path, 'sqlite'
                elif stat.S_ISLNK(info.st_mode):
                    if (os.path.normcase(entry.name) in ('intent-state.json', 'intent-events.jsonl')
                            and len(path.relative_to(root).parts) == 3):
                        raise ValueError(f'Ledger migration requires an unlinked session record: {path}')
                    # The directory bit survives a dangling Windows directory symlink.
                    yield path, 'directory-link' if attributes & stat.FILE_ATTRIBUTE_DIRECTORY else 'link'
                elif attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError(f'Cannot preserve Windows reparse point during ledger move: {path}')
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                    yield path, 'directory'
                elif stat.S_ISREG(info.st_mode):
                    yield path, 'file'
                else:
                    raise ValueError(f'Ledger snapshot cannot preserve special file {path}')


def _same_temporary_link(path: Path, identity: os.stat_result, target: str) -> bool:
    try:
        observed = path.lstat()
        return (stat.S_ISLNK(observed.st_mode) and os.path.samestat(identity, observed)
                and _link_path(os.readlink(path)) == _link_path(target))
    except OSError:
        # Another writer can replace the link with a file between lstat and readlink.
        if path.is_symlink():
            raise
        return False


def _link_path(target: str) -> Path:
    """Compare ordinary drive and UNC paths without resolving the named alias."""
    if os.name == 'nt' and target.startswith('\\\\?\\'):
        tail = target[4:]
        if tail[:4].upper() == 'UNC\\':
            return Path('\\\\' + tail[4:])
        if re.match(r'^[A-Za-z]:\\', tail):
            return Path(tail)
    return Path(target)


def _snapshot_files(root: Path) -> dict[str, tuple[str, str]]:
    """Compare whole databases logically and companion files by bytes, without retaining bodies."""
    # Opening SQLite can open its sidecars. Finish classifying the tree first.
    entries = sorted(_ledger_entries(root))
    result = {}
    _require_database_if_initialized(root)
    for path, kind in entries:
        relative = path.relative_to(root).as_posix()
        if kind == 'sqlite':
            digest = hashlib.sha256()
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                for statement in db.iterdump():
                    digest.update(statement.encode('utf-8'))
                    digest.update(b'\n')
            value = digest.hexdigest()
        elif kind in _LINK_KINDS:
            value = os.readlink(path)
        elif kind == 'file':
            value = _shared_module('content_digest').file_digest(path)
        else:
            value = ''
        result[relative] = (kind, value)
    return result


def _snapshot_session_states(root: Path, files: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """Discover legacy sessions only in the classified tree, including during import."""
    legacy = []
    for relative, (kind, _) in files.items():
        if relative.count('/') != 2 or os.path.normcase(relative.rpartition('/')[2]) != 'intent-state.json':
            continue
        if kind != 'file':
            raise ValueError(f'Ledger migration requires a session state file: {root / relative}')
        legacy.append(root / relative)
    return _read_session_states(root, legacy)


class LedgerSnapshotConflict(ValueError):
    """Two existing ledger histories or retained files cannot be combined."""


def _moved_link_target(source: Path, current: Path, relative: str, target: str, *, origin: Path | None = None) -> str:
    """Move named A targets into B; resolve only parent traversals that change the actual endpoint."""
    origin = source if origin is None else origin
    original = (origin / relative).parent / _link_path(target)
    absolute = Path(os.path.abspath(original))
    resolved = original.resolve(strict=False)
    if os.name == 'nt' and '..' in Path(target).parts:
        # Win32 can collapse '..' when passed the target string directly.
        # Observe the link itself before deciding which parent it traversed.
        link = origin / relative
        if link.is_symlink() and os.readlink(link) == target:
            try:
                resolved = link.resolve(strict=True)
            except FileNotFoundError:
                pass  # A dangling link still has its recorded target.
    corrected = absolute.resolve(strict=False) != resolved
    if corrected:
        absolute = resolved
    relocated = current / absolute.relative_to(source) if absolute.is_relative_to(source) else absolute
    if Path(target).is_absolute() and not absolute.is_relative_to(source):
        return str(absolute) if corrected or original.is_relative_to(source) else target
    try:
        return os.path.relpath(relocated, (current / relative).parent)
    except ValueError:
        # Different Windows drives have no relative spelling.
        return str(relocated)


def _moved_link_matches(source: Path, current: Path, relative: str, original: str, retained: str) -> bool:
    """An original A-owned link or an equivalent relocated link, never an ambiguous external copy."""
    before = os.path.abspath((source / relative).parent / _moved_link_target(source, source, relative, original))
    expected = os.path.abspath((current / relative).parent / _moved_link_target(source, current, relative, original))
    actual = os.path.abspath((current / relative).parent / _moved_link_target(current, current, relative, retained))
    return actual == expected or (original == retained and before != expected)


def snapshot_roots(source: Path, existing: Path, destination: Path, *, writers_stopped: bool) -> tuple[dict | None, dict | None]:
    """Stage stopped A/B inputs and return their validated physical baselines to the installer.

    Distinct SQLite histories never merge. The installer retains A's cleanup baseline and checks B's before replacement.
    """
    if not writers_stopped:
        raise ValueError('Ledger writers must be stopped before taking the migration snapshot')
    for root in (source, existing, destination):
        if os.path.lexists(root) and not _ledger_directory(root):
            raise ValueError(f'Ledger snapshot requires an unlinked directory at {root}')
    source, existing, destination = (Path(path).resolve() for path in (source, existing, destination))
    if destination.exists() or any(destination.is_relative_to(root) for root in (source, existing)):
        raise ValueError('Ledger snapshot needs an absent staging path outside both input roots')
    roots = (source, existing)
    snapshots = [_snapshot_files(root) for root in roots]
    for name in snapshots[0].keys() & snapshots[1].keys():
        if snapshots[0][name][0] in _LINK_KINDS and snapshots[1][name][0] == snapshots[0][name][0]:
            if (os.path.abspath((existing / name).parent /
                        _moved_link_target(source, existing, name, snapshots[0][name][1])) ==
                    os.path.abspath((existing / name).parent /
                        _moved_link_target(source, existing, name, snapshots[1][name][1], origin=existing))):
                continue
            raise LedgerSnapshotConflict(f'Ledger migration conflict: {name}')
        if snapshots[0][name] != snapshots[1][name]:
            parts = Path(name).parts
            if (len(parts) == 2 and Path(name) == current_session_pointer_path(Path(), parts[0])
                    and all(snapshot[name][0] == 'file' for snapshot in snapshots)):
                selected = read_current_session_pointer(source, parts[0])
                if selected and selected == read_current_session_pointer(existing, parts[0]):
                    # The existing reader owns discovery meaning; raw fingerprints still guard input stability.
                    continue
            raise LedgerSnapshotConflict(f'Ledger migration conflict: {name}')
    # Compare matching sessions through the current reader before copying or importing.
    states = [{(row['platform'], row['session_id']): row for row in _snapshot_session_states(root, files)}
              for root, files in zip(roots, snapshots)]
    for identity in states[0].keys() & states[1].keys():
        platform, session = identity
        if (states[0][identity] != states[1][identity] or
                read_session_events(root=source, platform=platform, session_id=session) !=
                read_session_events(root=existing, platform=platform, session_id=session)):
            raise LedgerSnapshotConflict(f'Ledger migration conflict: session {platform}/{session}')
    destination.mkdir(parents=True)
    for root, files in zip(roots, snapshots):
        for relative, (kind, _) in files.items():
            path, target = root / relative, destination / relative
            if os.path.lexists(target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if kind == 'sqlite':
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as old, closing(sqlite3.connect(target)) as new:
                    old.backup(new)
            elif kind in _LINK_KINDS:
                target.symlink_to(os.readlink(path), target_is_directory=kind == 'directory-link')
            elif kind == 'directory':
                target.mkdir()
            else:
                shutil.copy2(path, target)
    # Copying above keeps A's bytes when both inputs supply the same destination.
    combined = snapshots[1] | snapshots[0]
    if _snapshot_files(destination) != combined:
        raise ValueError('Ledger snapshot does not preserve the input files and database contents')
    # Import only legacy sessions absent from the copied DB, using the existing authentication path.
    for state in _snapshot_session_states(destination, combined):
        migrate_session(root=destination, platform=state['platform'], session_id=state['session_id'])
    # Include sidecars created by earlier SQLite reads, then bind both physical
    # baselines to the same input contents that the staged snapshot preserves.
    baselines = tuple(_shared_module('content_digest').state(root, include_generated=True) for root in roots)
    if any(_snapshot_files(root) != before for root, before in zip(roots, snapshots)):
        raise ValueError('Ledger input changed during snapshot; stop its writers before retrying')
    # Validate the original inputs before changing link spellings. Targets refer
    # to final B, whose location can differ from this private staging directory.
    for relative, (kind, target) in combined.items():
        if kind in _LINK_KINDS:
            origin = source if relative in snapshots[0] else existing
            relocated = _moved_link_target(source, existing, relative, target, origin=origin)
            if relocated != target:
                path = destination / relative
                path.unlink()
                path.symlink_to(relocated, target_is_directory=kind == 'directory-link')
    return baselines


def _verify_moved_database(source: Path, current: Path) -> None:
    """Keep every original row; only the current projections owned by Core may advance."""
    def fail(table):
        raise ValueError(f'Moved ledger does not retain source database content: {source.name}/{table}')

    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as old, \
            closing(sqlite3.connect(current.as_uri() + '?mode=ro', uri=True)) as new:
        old.execute('BEGIN')
        new.execute('BEGIN')
        schema = 'SELECT type,name,tbl_name,sql FROM sqlite_master'
        if not set(old.execute(schema)).issubset(set(new.execute(schema))):
            fail('schema')
        relational = False
        if source.name == 'ghost-state.sqlite3':
            versions = (_check_database(old), _check_database(new))
            relational = versions == (STORAGE_SCHEMA_VERSION, STORAGE_SCHEMA_VERSION)

        @cache
        def later_session_events(owner):
            before, after = (_stored_state(db, *owner) for db in (old, new))
            query = ('SELECT sequence,mutation_id,event_json FROM intent_events '
                     'WHERE platform=? AND session_id=? ORDER BY sequence')
            prior, current_events = (list(db.execute(query, owner)) for db in (old, new))
            if (before is None or after is None or prior != current_events[:len(prior)]
                    or after['ledger_revision'] < before['ledger_revision']
                    or (after['ledger_revision'] == before['ledger_revision'] and after != before)
                    or (after['ledger_revision'] > before['ledger_revision'] and len(current_events) <= len(prior))):
                fail('sessions')
            if not relational:
                return ()
            revision = before['ledger_revision']
            last_sequence = prior[-1][0] if prior else 0
            suffix = []
            for sequence, mutation, body in current_events[len(prior):]:
                event = json.loads(body)
                revision += 1
                if (not isinstance(event, dict) or (event.get('platform'), event.get('session_id')) != owner
                        or sequence != last_sequence + 1 or event.get('ledger_revision') != revision
                        or not mutation or event.get('mutation_id') != mutation):
                    fail('intent_events')
                suffix.append((sequence, event))
                last_sequence = sequence
            if revision != after['ledger_revision']:
                fail('sessions')
            return suffix

        for (table,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            quoted = '"' + table.replace('"', '""') + '"'
            columns = tuple(row[1] for row in old.execute(f'PRAGMA table_info({quoted})'))
            original = list(old.execute(f'SELECT * FROM {quoted}'))
            retained = list(new.execute(f'SELECT * FROM {quoted}'))
            # SQLite returns distinct Python types for its storage classes;
            # Python equality alone would collapse INTEGER 1 and REAL 1.0.
            counts = [Counter(tuple((type(value), value) for value in row) for row in rows)
                      for rows in (original, retained)]
            missing = counts[0] - counts[1]
            if not missing:
                continue
            if source.name == 'ghost-state.sqlite3':
                session_header = table == 'sessions' and columns == (
                    'platform', 'session_id', 'revision', 'input_event_id', 'state_json')
                if session_header or (relational and table in ('current_criteria', 'work_unit_revisions')):
                    owners = {tuple(value for _, value in row[:2]) for row in missing}
                    for owner in owners:
                        events = later_session_events(owner)
                        if not session_header and not _shared_module('ledger_criteria').moved_rows_preserved(
                                table, columns, old, new, owner, events):
                            fail(table)
                    continue
                if table == 'canonical_intakes' and columns == (
                        'platform', 'session_id', 'input_event_id', 'input_digest', 'input_char_count', 'event_sequence'):
                    heads = {row[:2]: row for row in retained}
                    for row in original:
                        after = heads.get(row[:2])
                        if after is None or after[-1] < row[-1]:
                            fail(table)
                        for observation in (row, after):
                            if not _observation_at_sequence(new, *observation[:2], observation[-1], *observation[2:-1]):
                                fail(table)
                    continue
                if table == 'session_discovery' and columns == ('platform', 'session_id'):
                    heads = dict(retained)
                    for platform, session in original:
                        if (_stored_state(new, platform, session) is None or platform not in heads
                                or _stored_state(new, platform, heads[platform]) is None):
                            fail(table)
                    continue
                if (_shared_module('context_lifecycle').moved_current_preserved(table, columns, original, retained, new)
                        or _shared_module('response_context_use').moved_current_preserved(table, columns, original, retained, new)):
                    continue
            elif (source.name == 'session-checks.sqlite3'
                    and _shared_module('session_check_cache').moved_current_preserved(table, columns, original, retained)):
                continue
            fail(table)


def moved_history_digest(snapshot: Path) -> str:
    """Bind the installer's private snapshot to all logical databases, links and companion files."""
    if not _ledger_directory(snapshot):
        raise ValueError(f'Missing or linked ledger snapshot: {snapshot}')
    try:
        return json_digest(_snapshot_files(snapshot))
    except sqlite3.Error as exc:
        raise ValueError(f'Ledger snapshot cannot be read: {exc}') from exc


def verify_moved_source(source: Path, current: Path, *, expected_digest: str | None = None,
                        link_origin: Path | None = None) -> dict:
    """Verify retained source data and return its physical baseline for installer cleanup.

    This check neither retires nor deletes a root. Unknown tables and original companion files retain
    exact contents except for discovery pointers and failure markers. A merged marker retains each source delivery.
    The final source comparison authenticates the captured baseline; callers must not recapture it.
    """
    source, current = (Path(path).expanduser().absolute() for path in (source, current))
    if not all(_ledger_directory(path) for path in (source, current)):
        raise ValueError('Moved ledger verification needs existing unlinked directories')
    source, current = source.resolve(), current.resolve()
    if source.is_relative_to(current) or current.is_relative_to(source):
        raise ValueError('Moved ledger verification needs separate source and current roots')
    try:
        original, retained = (_snapshot_files(root) for root in (source, current))
        if expected_digest is not None and json_digest(original) != expected_digest:
            raise ValueError('Ledger snapshot no longer matches the migration journal')
        for relative, value in original.items():
            if value[0] == 'sqlite':
                paths = (source / relative, current / relative)
                if retained.get(relative, (None,))[0] != 'sqlite' or any(path.is_symlink() for path in paths):
                    raise ValueError(f'Moved ledger does not retain source database: {relative}')
                _verify_moved_database(*paths)
            elif value[0] in _LINK_KINDS:
                if (retained.get(relative, (None,))[0] != value[0]
                        or not _moved_link_matches(link_origin or source, current, relative, value[1], retained[relative][1])):
                    raise ValueError(f'Moved ledger does not retain source companion: {relative}')
            elif retained.get(relative) != value:
                parts = Path(relative).parts
                if len(parts) == 3 and value[0] == 'file' and retained.get(relative, (None,))[0] == 'file':
                    access = _shared_module('ledger_access')
                    platform, session_id, name = parts
                    if name == access.DEGRADE_MARKER_FILE:
                        original_keys, retained_keys = (
                            {access.unrecorded_input_key(entry) for entry in
                             access.unrecorded_inputs(root, platform, session_id, strict=True)}
                            for root in (source, current))
                        if original_keys <= retained_keys:
                            continue
                if (len(parts) == 2 and Path(relative) == current_session_pointer_path(Path(), parts[0])
                        and value[0] == 'file' and retained.get(relative, (None,))[0] == 'file'):
                    selected = read_current_session_pointer(source, parts[0])
                    if selected and read_session_state(root=current, platform=parts[0], session_id=selected):
                        # The reader owns discovery meaning; its old selected history
                        # remains even when another session is now current.
                        continue
                raise ValueError(f'Moved ledger does not retain source companion: {relative}')
        # Legacy sources remain byte-identical companions after import; comparing
        # their normalized live state would mistake the intake reset for data loss.
        # Earlier SQLite reads may create WAL/SHM files. Capture their physical
        # state before the final logical check, so later source changes cannot
        # become an unverified deletion baseline after this function returns.
        baseline = _shared_module('content_digest').state(source, include_generated=True)
        if _snapshot_files(source) != original:
            raise ValueError('Ledger source changed during moved-source verification')
        return baseline
    except sqlite3.Error as exc:
        raise ValueError(f'Moved ledger database cannot be compared: {exc}') from exc


def relocate_moved_links(source: Path, current: Path) -> None:
    """Relocate copied links after verification, under the installer's existing lock.

    Each replacement is atomic. An interrupted call leaves A and any completed replacements intact;
    verify_moved_source accepts that mixture before the installer retries this handoff.
    """
    source, current = (Path(path).expanduser().absolute() for path in (source, current))
    if not all(_ledger_directory(path) for path in (source, current)):
        raise ValueError('Moved link relocation needs existing unlinked directories')
    source, current = source.resolve(), current.resolve()
    if source.is_relative_to(current) or current.is_relative_to(source):
        raise ValueError('Moved link relocation needs separate source and current roots')
    originals = {path.relative_to(source).as_posix(): os.readlink(path)
                 for path, kind in _ledger_entries(source) if kind in _LINK_KINDS}
    replacements = []
    links = ((path, kind) for path, kind in _ledger_entries(current) if kind in _LINK_KINDS)
    for path, kind in sorted(links):
        relative, target = path.relative_to(current).as_posix(), os.readlink(path)
        original = originals.pop(relative, None)
        if original is None:
            if not Path(os.path.abspath(path.parent / _link_path(target))).is_relative_to(source):
                continue
            expected = _moved_link_target(source, current, relative, target, origin=current)
        else:
            expected = _moved_link_target(source, current, relative, original)
            if not _moved_link_matches(source, current, relative, original, target):
                raise ValueError(f'Copied ledger link changed before relocation: {relative}')
        if target != expected:
            replacements.append((path, target, path.lstat(), expected, original, kind))
    if originals:
        raise ValueError('Copied ledger links are unavailable: ' + ', '.join(sorted(originals)))
    for path, target, identity, expected, original, kind in replacements:
        temporary = path.with_name(f'.{path.name}.ledger-move-{uuid.uuid4().hex}.tmp')
        # A failed creation gives this move no right to remove the existing entry.
        temporary.symlink_to(expected, target_is_directory=kind == 'directory-link')
        created = temporary.lstat()
        try:
            if (path.lstat() != identity or os.readlink(path) != target
                    or (original is not None and os.readlink(source / path.relative_to(current)) != original)
                    or not _same_temporary_link(temporary, created, expected)):
                raise ValueError(f'Ledger link changed during relocation: {path.relative_to(current)}')
            os.replace(temporary, path)
        except BaseException:
            if _same_temporary_link(temporary, created, expected):
                temporary.unlink(missing_ok=True)
            raise


def export_session(*, root: Path | None = None, platform: str, session_id: str, destination: Path) -> dict[str, Path]:
    """Explicit portable projection. Never export over the authority/import root."""
    root = default_root() if root is None else root
    destination = Path(destination).expanduser().resolve()
    _shared_module('ledger_access').require_writable_root(destination)
    if destination == Path(root).expanduser().resolve():
        raise ValueError("export destination must differ from authority root")
    with _read_connection(root) as connection:
        state = read_session_state(root=root, platform=platform, session_id=session_id, transaction=connection)
        events = read_session_events(root=root, platform=platform, session_id=session_id, transaction=connection)
    paths = session_paths(destination, platform, session_id)
    write_json(paths["state"], state)
    _atomic_write(paths["events"], "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events))
    return paths


def _semantic_projection(state: dict[str, Any]) -> dict[str, Any]:
    """History of semantic fields on Core code's fixed key allowlist, not arbitrary fields in the response model's update.

    Nested objects need an allowlist too: decisions and scope permit accessory
    fields in current state, but those are not copied into historical events.
    Callers remain responsible for supplying compressed summaries rather than
    embedding raw content in the summary itself; code cannot infer provenance.
    """
    def objects(value, keys):
        if not isinstance(value, list):
            return []
        return [({key: deepcopy(item[key]) for key in keys if key in item
                  and isinstance(item[key], (str, bool, int))} if isinstance(item, dict) else item)
                for item in value if isinstance(item, (dict, str))]
    projection = {key: state.get(key, "") for key in TEXT_FIELDS}
    projection["routing_keywords"] = list(state.get("routing_keywords", []))
    for key in ("constraints", "non_goals", "open_questions"):
        projection[key] = objects(state.get(key), ("id", "summary", "source", "status"))
    projection["acceptance_criteria"] = objects(state.get("acceptance_criteria"),
        ("id", "summary", "source", "selectable", "admitted", "work_unit_id", "contract_revision"))
    for criterion in projection["acceptance_criteria"]:
        if isinstance(criterion, dict) and {"selectable", "admitted"} & criterion.keys():
            criterion["selectable"] = selectable_value(criterion)
            criterion.pop("admitted", None)
    projection["decisions"] = objects(state.get("decisions"),
        ("id", "summary", "source", "superseded", "superseded_by"))
    projection["conduct_feedback"] = objects(state.get("conduct_feedback"),
        ("id", "summary", "failure_pattern", "pattern_class", "corrective_rule", "source", "status", "occurrence_count"))
    scope = state.get("latest_scope")
    projection["latest_scope"] = {}
    if isinstance(scope, dict):
        for key in ("allowed", "prohibited", "non_goals", "constraints", "stop_conditions"):
            if isinstance(scope.get(key), list):
                projection["latest_scope"][key] = objects(scope[key], ("id", "summary"))
            elif isinstance(scope.get(key), str):
                projection["latest_scope"][key] = scope[key]
    return projection


def _semantic_changes(before: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    after = _semantic_projection(state)
    return {key: {"before_digest": json_digest(before[key]), "after_digest": json_digest(value)}
            for key, value in after.items() if before[key] != value}


def merge_unique(existing: Any, incoming: Any) -> list[Any]:
    """Merge list-field entries without destroying their shape.

    Plain strings are kept as strings (deduped by value). Structured entries
    (dicts, e.g. {"id", "summary"}) are kept as objects and deduped by their
    "id" when present, else by a normalized JSON form. This only preserves the
    shape supplied by the caller; it does not impose or validate a schema.
    First occurrence wins.
    """
    values: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for source in (existing, incoming):
        if source is None:
            continue
        if isinstance(source, (str, dict)):
            iterable: list[Any] = [source]
        elif isinstance(source, list):
            iterable = source
        else:
            iterable = [source]
        for value in iterable:
            if isinstance(value, dict):
                entry_id = value.get("id")
                if isinstance(entry_id, str) and entry_id.strip():
                    key = ("id", entry_id.strip())
                else:
                    key = ("obj", json.dumps(value, sort_keys=True, ensure_ascii=False))
            else:
                text = str(value).strip()
                if not text:
                    continue
                key = ("str", text)
                value = text
            if key in seen:
                continue
            seen.add(key)
            values.append(value)
    return values


def normalize_decision(raw: Any, timestamp: str) -> dict[str, Any] | None:
    if isinstance(raw, str):
        decision_id = safe_component(raw.lower(), "decision")
        summary = raw.strip()
        payload: dict[str, Any] = {"id": decision_id, "summary": summary}
    elif isinstance(raw, dict):
        payload = dict(raw)
        if not payload.get("id"):
            payload["id"] = safe_component(str(payload.get("summary") or "decision").lower(), "decision")
    else:
        return None
    payload["id"] = safe_component(str(payload["id"]), "decision")
    payload.setdefault("summary", "")
    payload.setdefault("created_at", timestamp)
    payload["updated_at"] = timestamp
    payload.setdefault("superseded", False)
    return payload


def canonical_source(value: Any, default: str) -> str:
    """Return the current name of a source label."""
    source = str(value or default).strip()
    return LEGACY_SOURCE_ALIASES.get(source, source)


def selectable_value(record: dict[str, Any]) -> Any:
    """Read the selection flag without treating it as a human approval."""
    if "selectable" in record and "admitted" in record:
        if (type(record["selectable"]) is not bool or type(record["admitted"]) is not bool
                or record["selectable"] != record["admitted"]):
            raise ValueError("selectable and legacy admitted must be the same boolean")
    return record.get("selectable", record.get("admitted"))


def _effective_selectable(record):
    flag = selectable_value(record)
    if type(flag) is bool:
        return flag
    return canonical_source(record.get("source"), "interpreted-as") in ACCEPTANCE_CRITERIA_SELECTABLE_SOURCES


def _criterion_owner(row):
    if "work_unit_id" not in row and "contract_revision" not in row:
        return {}
    unit, revision = row.get("work_unit_id"), row.get("contract_revision")
    if (not _shared_module("session_identity").is_exact(unit)
            or type(revision) is not int or not 1 <= revision <= MAX_SHARED_INTEGER):
        raise ValueError("criterion ownership requires an exact work_unit_id and positive integer contract_revision")
    return dict(work_unit_id=unit, contract_revision=revision)


def normalize_acceptance_criterion(raw: Any, *, existing_keys=()) -> dict[str, Any] | None:
    if isinstance(raw, str):
        summary = raw.strip()
        if not summary:
            return None
        return {
            "id": safe_component(summary.lower(), "criterion"),
            "summary": summary,
            "source": "interpreted-as",
            "selectable": False,
        }
    if not isinstance(raw, dict):
        return None
    summary = str(raw.get("summary") or raw.get("text") or "").strip()
    if not summary and "id" not in raw:
        return None
    source = str(raw.get("source") or "interpreted-as").strip()
    if canonical_source(source, "interpreted-as") not in ACCEPTANCE_CRITERIA_SOURCES:
        source = "interpreted-as"
    criterion = {
        "summary": summary,
        "source": source,
        "selectable": _effective_selectable(raw),
        **_criterion_owner(raw),
    }
    if "id" in raw:
        identifier = raw["id"]
        criterion["id"] = identifier
        if not (isinstance(identifier, str) and (acceptance_criterion_key(criterion) in existing_keys
                                                  or _shared_module("session_identity").is_exact(identifier))):
            raise ValueError("explicit criterion ID must be an exact canonical identifier or an existing stored ID")
    else:
        criterion["id"] = safe_component(summary.lower(), "criterion")
    return criterion if summary else None


def acceptance_criterion_key(criterion: dict[str, Any]) -> tuple[Any, Any, str]:
    """An ownerless ID never aliases an explicitly owned local ID."""
    return criterion.get("work_unit_id"), criterion.get("contract_revision"), criterion["id"]


def merge_acceptance_criteria(existing: Any, incoming: Any) -> list[dict[str, Any]]:
    merged: dict[tuple, dict[str, Any]] = {}

    existing_items = existing if isinstance(existing, list) else [existing]
    for item in existing_items:
        # Existing rows already have an identity. Preserve their legacy fields and flag spelling.
        if isinstance(item, dict) and isinstance(item.get("id"), str) and {"source", "summary"} <= item.keys():
            if item.get("summary") or item.get("text"):
                _criterion_owner(item)
                selectable_value(item)
            criterion = item
        else:
            criterion = normalize_acceptance_criterion(item)
        if criterion is not None:
            merged[acceptance_criterion_key(criterion)] = criterion

    # A delta can explicitly select or withdraw a criterion.
    incoming_items = incoming if isinstance(incoming, list) else [incoming]
    for item in incoming_items:
        criterion = normalize_acceptance_criterion(item, existing_keys=merged)
        if criterion is None:
            continue
        criterion_id = acceptance_criterion_key(criterion)
        prior = merged.get(criterion_id)
        if prior is not None:
            incoming_selectable = selectable_value(item) if isinstance(item, dict) else None
            if not isinstance(incoming_selectable, bool):
                # Without an explicit boolean, preserve selection or enable it from a source allowed by the contract.
                criterion["selectable"] = _effective_selectable(prior) or criterion["selectable"]
        merged[criterion_id] = criterion

    return list(merged.values())


def normalize_conduct_feedback(raw: Any, timestamp: str) -> dict[str, Any] | None:
    if isinstance(raw, str):
        rule = raw.strip()
        if not rule:
            return None
        payload: dict[str, Any] = {
            "id": rule.lower(),
            "summary": rule,
            "corrective_rule": rule,
        }
    elif isinstance(raw, dict):
        payload = dict(raw)
    else:
        return None
    summary = str(payload.get("summary") or "").strip()
    rule = str(payload.get("corrective_rule") or summary).strip()
    pattern = str(payload.get("failure_pattern") or "").strip()
    entry_id = str(payload.get("id") or rule or pattern or summary).strip()
    if not entry_id:
        return None
    source = str(payload.get("source") or "").strip()
    pattern_class = str(payload.get("pattern_class") or "").strip()
    invalid = []
    if canonical_source(source, "") not in CONDUCT_FEEDBACK_SOURCES:
        invalid.append(f"source {source!r} is not one of {sorted(CONDUCT_FEEDBACK_SOURCES)}")
    if pattern_class and pattern_class not in CONDUCT_PATTERN_CLASSES:
        invalid.append(f"pattern_class {pattern_class!r} is not one of {list(CONDUCT_PATTERN_CLASSES)}")
    if invalid:
        raise ValueError(f"conduct_feedback {entry_id!r}: " + "; ".join(invalid))
    status = str(payload.get("status") or "open").strip()
    if status not in CONDUCT_FEEDBACK_STATUS:
        status = "open"
    return {
        "id": safe_component(entry_id, "conduct"),
        "summary": summary or rule or pattern,
        "failure_pattern": pattern,
        "pattern_class": pattern_class,
        "corrective_rule": rule,
        "source": source,
        "status": status,
        "occurrence_count": positive_int(payload.get("occurrence_count"), 1),
        "updated_at": timestamp,
    }


def positive_int(value: Any, default: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < 1:
        return default
    return parsed


def conduct_feedback_marks_occurrence(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return True
    if "occurrence_count" in raw:
        return True
    for field in ("summary", "failure_pattern", "corrective_rule"):
        if str(raw.get(field) or "").strip():
            return True
    return False


def merge_conduct_feedback(existing: Any, incoming: Any, timestamp: str) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in existing if isinstance(existing, list) else []:
        if isinstance(item, dict) and item.get("id"):
            key = safe_component(str(item["id"]), "conduct")
            by_id[key] = dict(item)
            by_id[key]["occurrence_count"] = positive_int(by_id[key].get("occurrence_count"), 1)
            if key not in order:
                order.append(key)
    for raw in incoming if isinstance(incoming, list) else [incoming]:
        if isinstance(raw, dict) and raw.get("id") and raw.keys() <= {"id", "status", "pattern_class"}:
            key = safe_component(str(raw["id"]), "conduct")
            if key in by_id:
                pattern_class = str(raw.get("pattern_class") or "").strip()
                if pattern_class and pattern_class not in CONDUCT_PATTERN_CLASSES:
                    raise ValueError(f"conduct_feedback {key!r}: pattern_class {pattern_class!r} "
                                     f"is not one of {list(CONDUCT_PATTERN_CLASSES)}")
                current = by_id[key]
                if pattern_class:
                    current["pattern_class"] = pattern_class
                if "status" in raw:
                    status = str(raw.get("status") or "open").strip()
                    current["status"] = status if status in CONDUCT_FEEDBACK_STATUS else "open"
                current["updated_at"] = timestamp
                continue
        normalized = normalize_conduct_feedback(raw, timestamp)
        if normalized is None:
            continue
        key = normalized["id"]
        if key in by_id:
            current = by_id[key]
            if normalized["summary"]:
                current["summary"] = normalized["summary"]
            if normalized["failure_pattern"]:
                current["failure_pattern"] = normalized["failure_pattern"]
            if normalized["pattern_class"]:
                current["pattern_class"] = normalized["pattern_class"]
            if normalized["corrective_rule"]:
                current["corrective_rule"] = normalized["corrective_rule"]
            if isinstance(raw, dict) and "source" in raw:
                current["source"] = normalized["source"]
            if isinstance(raw, dict) and "status" in raw:
                current["status"] = normalized["status"]
            if conduct_feedback_marks_occurrence(raw):
                current["occurrence_count"] = positive_int(
                    current.get("occurrence_count"), 1
                ) + positive_int(normalized.get("occurrence_count"), 1)
            current["updated_at"] = timestamp
        else:
            normalized["created_at"] = timestamp
            by_id[key] = normalized
            order.append(key)
    return [by_id[key] for key in order]


def apply_delta(state: dict[str, Any], delta: dict[str, Any] | None) -> dict[str, Any]:
    if not delta:
        state["updated_at"] = utc_now()
        return state

    now = utc_now()
    for field in TEXT_FIELDS:
        value = delta.get(field)
        if isinstance(value, str) and value.strip():
            state[field] = value.strip()

    for field in LIST_FIELDS:
        if field in delta:
            if not isinstance(delta[field], list):
                raise ValueError(f"{field} must be a complete current list")
            state[field] = merge_unique([], delta[field])
    if "routing_keywords" in delta:
        words = delta["routing_keywords"]
        if not isinstance(words, list) or any(not isinstance(w, str) or not w.strip() for w in words):
            raise ValueError("routing_keywords must contain nonempty strings")
        state["routing_keywords"] = list(dict.fromkeys(w.strip() for w in words))

    if "acceptance_criteria" in delta:
        state["acceptance_criteria"] = merge_acceptance_criteria(
            state.get("acceptance_criteria", []),
            delta.get("acceptance_criteria"),
        )

    if "conduct_feedback" in delta:
        state["conduct_feedback"] = merge_conduct_feedback(
            state.get("conduct_feedback", []), delta.get("conduct_feedback"), now
        )
    state["conduct_feedback"] = [item for item in state.get("conduct_feedback", [])
                                 if item.get("status") != "encoded"]

    if isinstance(delta.get("latest_scope"), dict):
        state["latest_scope"] = delta["latest_scope"]

    existing_decisions: list[dict[str, Any]] = [
        item for item in state.get("decisions", []) if isinstance(item, dict)
    ]
    decision_by_id = {str(item.get("id")): item for item in existing_decisions if item.get("id")}
    incoming_decisions = [
        normalized for item in delta.get("decisions", [])
        if (normalized := normalize_decision(item, now)) is not None
    ] if isinstance(delta.get("decisions"), list) else []

    replacement_id = incoming_decisions[0]["id"] if incoming_decisions else ""
    supersedes = delta.get("supersedes", [])
    if isinstance(supersedes, str):
        supersedes = [supersedes]
    if isinstance(supersedes, list):
        for old_id in supersedes:
            old_key = str(old_id)
            if old_key in decision_by_id:
                decision_by_id[old_key]["superseded"] = True
                decision_by_id[old_key]["superseded_at"] = now
                if replacement_id:
                    decision_by_id[old_key]["superseded_by"] = replacement_id

    for decision in incoming_decisions:
        current = decision_by_id.get(decision["id"], {})
        current.update(decision)
        current.setdefault("superseded", False)
        decision_by_id[decision["id"]] = current

    if decision_by_id:
        state["decisions"] = list(decision_by_id.values())

    state["updated_at"] = now
    return state


def _write_turn_events(connection, state, observation, *, has_input, intent_delta, recording_path, input_text=None,
                       link_key=None, named_input=None):
    """Store received text and the applicable events, then return the updated state.

    An input is recorded in an input-observed event without the delta. A write without an input, and a delta or a
    named input sent with an input, is recorded in an intent-updated event. That event names named_input, or the
    current input when the call names none, and a named input becomes the answered input. A new input leaves the
    response route unchanged.
    """
    platform, session_id = state['platform'], state['session_id']
    if intent_delta is not None and not isinstance(intent_delta, dict):
        raise ValueError("intent_delta must be an object")
    events = []
    if has_input:
        state["latest_input_event_id"] = observation["input_event_id"]
        state["latest_input_digest"] = observation["input_digest"]
        state["latest_input_char_count"] = observation["input_char_count"]
        events.append(("input-observed", None, observation["input_event_id"]))
    if not has_input or intent_delta or named_input is not None:
        events.append(("intent-updated", intent_delta,
                       state["latest_input_event_id"] if named_input is None else named_input))
    for name, delta, input_event_id in events:
        before = _semantic_projection(state)
        feedback_ids = {item["id"] for item in state.get("conduct_feedback", []) if isinstance(item, dict) and item.get("id")}
        state = apply_delta(state, delta)
        retired_feedback = sorted(feedback_ids - {item["id"] for item in state.get("conduct_feedback", []) if item.get("id")})
        if "routing_keywords" in (delta or {}):
            state["keywords_input_event_id"] = input_event_id
        if name == "intent-updated" and named_input is not None:
            state["answered_input_event_id"] = named_input
        state["intake_status"] = "observed"
        event: dict[str, Any] = {
            "ts": observation["observed_at"],
            "event": name,
            "platform": platform,
            "session_id": session_id,
            "recording_path": recording_path,
            "intent_delta_status": "recorded" if delta else "not-provided",
            "input_event_id": input_event_id,
            "semantic_changes": _semantic_changes(before, state),
        }
        if retired_feedback:
            event["retired_feedback_ids"] = retired_feedback
        if name == "input-observed":
            event["event_id"] = observation["input_event_id"]
            event["input_digest"] = observation["input_digest"]
            event["input_char_count"] = observation["input_char_count"]
            if "observed_at_microseconds" in observation:
                event["observed_at_microseconds"] = observation["observed_at_microseconds"]
            if recording_path == "profile-watch" and "watch_scope" in observation:
                scope = observation["watch_scope"]
                if not isinstance(scope, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", scope):
                    raise ValueError("Invalid profile watch scope")
                event["watch_scope"] = scope
            if link_key is not None:
                event["link_key"] = link_key
        if delta:
            event["intent_delta_digest"] = json_digest(delta)
            event["delta_keys"] = sorted(str(key) for key in delta.keys())
        sequence = _write_state_and_event(connection, state, event)
        if name == "input-observed":
            _persist_canonical_intake(connection, state, native=True)
            if input_text is not None:
                connection.execute("INSERT INTO core_input_texts VALUES(?,?,?,?,?)",
                                   (platform, session_id, input_event_id, input_text, sequence))
        elif "routing_summary" in event["semantic_changes"]:
            # The summary of the named input stays as it was recorded; a later summary adds a row.
            connection.execute("INSERT INTO core_input_summaries VALUES(?,?,?,?)",
                               (platform, session_id, sequence, state["routing_summary"]))
    return state


def _unrecorded_native_inputs(state):
    """Read delivery records from the session state. Earlier releases had no such field."""
    entries = state.get('unrecorded_native_inputs', [])
    access = _shared_module('ledger_access')
    if not isinstance(entries, list) or not all(access.is_unrecorded_input(item) for item in entries):
        raise ValueError('unrecorded native input state is invalid')
    return entries


def _open_unrecorded_inputs(connection, platform, session_id, entries):
    """An overlapping hook may have recorded its input since another hook copied its delivery."""
    event_ids = {item['input_event_id'] for item in entries if item['input_event_id'] is not None}
    events = _input_events(connection, platform, session_id=session_id, event_ids=event_ids)
    recorded = {event['event_id'] for _, _, event in events}
    return [item for item in entries if item['input_event_id'] is None or item['input_event_id'] not in recorded]


def _stage_unrecorded_inputs(connection, state, unrecorded_inputs, input_event_id):
    """Append each unresolved delivery once, except for the input this transaction is about to record."""
    entries = _unrecorded_native_inputs(state)
    key = _shared_module('ledger_access').unrecorded_input_key
    known = {key(item) for item in entries}
    for item in _open_unrecorded_inputs(connection, state['platform'], state['session_id'], unrecorded_inputs):
        delivery = key(item)
        if delivery not in known and item['input_event_id'] != input_event_id:
            entries.append(item)
            known.add(delivery)
    state['unrecorded_native_inputs'] = entries


def record_turn(
    *,
    root: Path | None = None,
    platform: str,
    session_id: str,
    raw_input=_UNSET,
    intent_delta: dict[str, Any] | None = None,
    recording_path=_UNSET,
    observation: dict[str, Any] | None = None,
    expected_input_event_id: str | None = None,
    expected_revision: int | None = None,
    transaction: sqlite3.Connection | None = None,
    raw_user_input=_UNSET,
    source=_UNSET,
    link_key: str | None = None,
    unrecorded_inputs=(),
) -> dict[str, Path]:
    root = default_root() if root is None else root
    if raw_user_input is not _UNSET:
        if raw_input is not _UNSET and raw_input != raw_user_input:
            raise ValueError("raw_input and legacy raw_user_input conflict")
        raw_input = raw_user_input
    if raw_input is _UNSET:
        raw_input = None
    if source is not _UNSET:
        if recording_path is not _UNSET and recording_path != source:
            raise ValueError("recording_path and legacy source conflict")
        recording_path = source
    if recording_path is _UNSET:
        recording_path = "unspecified"
    paths, _ = _write_turn(root=root, platform=platform, session_id=session_id, raw_input=raw_input,
                           intent_delta=intent_delta, recording_path=recording_path, observation=observation,
                           expected_input_event_id=expected_input_event_id, expected_revision=expected_revision,
                           transaction=transaction, link_key=link_key, unrecorded_inputs=unrecorded_inputs)
    return paths


def _write_turn(*, root, platform, session_id, intent_delta, recording_path, expected_input_event_id,
                expected_revision, raw_input=None, observation=None, transaction=None, link_key=None,
                unrecorded_inputs=()):
    """Return paths and this write's state. An enclosing transaction still owns its commit."""
    validate_identity(platform, session_id)
    if observation is None:
        observation = build_input_observation(
            platform=platform,
            session_id=session_id,
            raw_input=raw_input,
        )
    if not isinstance(observation, dict) or not isinstance(observation.get("observed_at"), str) or not observation["observed_at"]:
        raise ValueError("input observation requires an observation timestamp")
    if raw_input is not None:
        if (not isinstance(observation.get("input_event_id"), str) or not observation["input_event_id"]
                or observation.get("input_digest") != text_digest(raw_input)
                or type(observation.get("input_char_count")) is not int
                or not 0 <= observation["input_char_count"] <= MAX_SHARED_INTEGER
                or observation["input_char_count"] != len(raw_input)):
            raise ValueError("input observation does not match this intake")
    paths = session_paths(root, platform, session_id)
    with _transaction(root, transaction) as connection:
        state = _load_state_for_update(connection, paths, platform, session_id)
        _check_expected(connection, state, expected_input_event_id, expected_revision,
                        new_input=raw_input is not None and not intent_delta)
        if unrecorded_inputs:
            _stage_unrecorded_inputs(connection, state, unrecorded_inputs, observation['input_event_id'])
        # The write names the input it answers. The first input of a session, sent with a delta, names itself.
        named_input = expected_input_event_id
        if named_input is None and raw_input is not None and intent_delta:
            named_input = observation["input_event_id"]
        state = _write_turn_events(connection, state, observation, has_input=raw_input is not None,
                                   intent_delta=intent_delta, recording_path=recording_path, link_key=link_key,
                                   input_text=raw_input, named_input=named_input)
    return paths, state


def _response_route_module():
    return _shared_module('response_route')


def _validate_pending_input(state, observation):
    if (not isinstance(observation, dict)
            or observation.get('platform') != state['platform']
            or observation.get('session_id') != state['session_id']
            or ('scan_boundary' in observation and not isinstance(observation['scan_boundary'], dict))
            or ('input_event_id' in observation and (not isinstance(observation['input_event_id'], str)
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', observation['input_event_id'])))
            or not isinstance(observation.get('transport_observation_id'), str)
            or not re.fullmatch(r'[0-9a-f]{32}', observation['transport_observation_id'])
            or not isinstance(observation.get('input_digest'), str)
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', observation['input_digest'])
            or type(observation.get('input_char_count')) is not int
            or not 0 <= observation['input_char_count'] <= MAX_SHARED_INTEGER):
        raise ValueError('pending native input identity is invalid')


def _pending_native_inputs(state):
    pending = state.get('pending_native_inputs', [])
    if not isinstance(pending, list):
        raise ValueError('pending native input state is invalid')
    for observation in pending:
        _validate_pending_input(state, observation)
    return pending


def _scan_boundary(state, boundary):
    """A queued prompt can reach the file before its hook. Include the interval since the preceding hook."""
    previous = state.get('native_input_last_boundary')
    for value in (previous, boundary):
        if value is not None and (not isinstance(value, dict) or not isinstance(value.get('path'), str)
                                  or type(value.get('offset')) is not int or value['offset'] < 0):
            raise ValueError('native input boundary is invalid')
    if previous is not None and (boundary is None or
            (previous['path'] == boundary['path'] and previous['offset'] <= boundary['offset'])):
        return previous
    return boundary


def stage_native_input(*, root: Path | None = None, platform: str, session_id: str,
                       raw_input: str, prompt_id: str | None, observation: dict, transcript_boundary: dict | None,
                       transport_observation_id: str | None = None,
                       transaction: sqlite3.Connection | None = None) -> dict[str, Path]:
    """Record the input as the current input and queue it for transcript row location."""
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    if platform != 'claude' or session_id == 'unknown' or not isinstance(raw_input, str):
        raise ValueError('native transport requires an exact Claude session and input')
    if transport_observation_id is None:
        transport_observation_id = uuid.uuid4().hex
    with _transaction(root, transaction) as connection:
        paths = record_turn(root=root, platform=platform, session_id=session_id, raw_input=raw_input,
                            observation=observation, recording_path='hook', transaction=connection)
        state = _load_state_for_update(connection, paths, platform, session_id)
        identity = dict(transport_observation_id=transport_observation_id, input_event_id=observation['input_event_id'],
                        input_digest=observation['input_digest'], input_char_count=observation['input_char_count'])
        queued = dict(platform=platform, session_id=session_id, observed_at=observation['observed_at'], **identity,
                      native_prompt_id=prompt_id if isinstance(prompt_id, str) and prompt_id else None,
                      transcript_boundary=transcript_boundary)
        scan = _scan_boundary(state, transcript_boundary)
        if scan is not None:
            queued['scan_boundary'] = scan
        if transcript_boundary is not None:
            state['native_input_last_boundary'] = transcript_boundary
        _validate_pending_input(state, queued)
        state['pending_native_inputs'] = [*_pending_native_inputs(state), queued]
        _write_state_and_event(connection, state, dict(ts=queued['observed_at'], event='native-input-staged',
                platform=platform, session_id=session_id, recording_path='hook', **identity))
    return paths


def _lookup_probe(entry):
    """Use the scan interval without changing the boundary captured by the hook."""
    return dict(entry, transcript_boundary=entry['scan_boundary']) if 'scan_boundary' in entry else entry


def _native_row_match(adapter, raw, native_row, session_id, digest, count, *, base=0, prompt_id_required=False):
    """Recheck a recorded byte interval in a snapshot, even when its original device or path changed."""
    start, end = native_row.get('start_offset'), native_row.get('end_offset')
    if type(start) is not int or type(end) is not int or not base <= start < end <= base + len(raw):
        return None
    try:
        entry = json.loads(raw[start - base:end - base])
    except ValueError:
        return None
    if (not isinstance(entry, dict) or not adapter.owns_row(entry, session_id)
            or not adapter.can_bind_input(entry)):
        return None
    if prompt_id_required and not (isinstance(entry.get('promptId'), str) and entry['promptId']):
        return None
    matches = _shared_module('source_reference').matches_input
    for text in adapter.prompt_texts(entry):
        if matches(text, dict(input_digest=digest, input_char_count=count)):
            return adapter.row_link_key(entry), text
    return None


class _AssignedRows:
    """Keep previously assigned row keys and positions out of this session's row searches.

    The adapter asks for a snapshot as it looks up each prompt. That is the first point at which a
    position stored under another file key can be checked against the exact bytes about to be searched.
    """

    def __init__(self, connection, platform, session_id, adapter):
        self.adapter = adapter
        self.session_id = session_id
        self.cache = adapter.TranscriptCache()
        self.taken = set()
        self.staged = {}
        self.positions = []
        self.checked = {}
        for sequence, raw in connection.execute("""SELECT sequence,event_json FROM intent_events
                WHERE platform=? AND session_id=? AND json_extract(event_json,'$.event') IN
                ('native-input-staged','native-input-resolved','native-input-superseded') ORDER BY sequence""",
                (platform, session_id)):
            event = json.loads(raw)
            transport = _transport_id(event)
            if event['event'] == 'native-input-staged':
                if transport:
                    self.staged[transport] = None if transport in self.staged else (sequence, event)
                continue
            key = event.get('link_key') if event['event'] == 'native-input-resolved' else None
            self.reserve(event.get('native_row'), transport, key)

    def reserve(self, row, transport, key):
        """Include each assignment in this and subsequent file snapshots, even before the next ledger read."""
        if isinstance(key, str) and key:
            self.taken.add(key)
        if isinstance(row, dict) and type(row.get('start_offset')) is int:
            self.positions.append((row, transport))
            if isinstance(row.get('cursor_key'), str):
                self.taken.add((row['cursor_key'], row['start_offset']))

    def original(self, observation):
        staged = self.staged.get(observation['transport_observation_id'])
        if staged is None:
            raise ValueError('Context intake requires one original staged transport')
        return staged

    def snapshot(self, path, boundary):
        snapshot = self.cache.snapshot(path, boundary)
        if snapshot is None:
            return None
        previous, count = self.checked.get(path, (None, 0))
        # Only new assignments need checking while the cache still holds the same bytes.
        for row, transport in self.positions[count if previous is snapshot else 0:]:
            if row.get('cursor_key') == snapshot.path:
                continue
            staged = self.staged.get(transport)
            if not staged:
                continue
            event = staged[1]
            match = _native_row_match(self.adapter, snapshot.raw, row, self.session_id,
                                      event.get('input_digest'), event.get('input_char_count'), base=snapshot.base)
            if match is not None:
                if match[0] is not None:
                    self.taken.add(match[0])
                self.taken.add((snapshot.path, row['start_offset']))
        self.checked[path] = snapshot, len(self.positions)
        return snapshot


def _later_located(native, queued, session_id, cache, taken):
    """Only a later prompt with a proven row lets the queue advance past a missing row."""
    for observation in queued:
        result = native.locate_staged_input(_lookup_probe(observation), session_id, {}, cache=cache, taken=taken)
        if result['status'] == 'located':
            return observation
    return None


def _leave_native_input(state):
    state['pending_native_inputs'] = state['pending_native_inputs'][1:]


def _record_input_row(connection, root, state, platform, session_id, observation, located, input_event_id,
                      row, staged_sequence=None):
    """Link an input to its row. Freeze the source of SDK messages at this resolution's sequence."""
    sequence = _write_state_and_event(connection, state, dict(ts=utc_now(), event='native-input-resolved', platform=platform,
        session_id=session_id, transport_observation_id=observation['transport_observation_id'],
        input_event_id=input_event_id, actor=located['actor'] or 'unknown', native_row=row, link_key=located['link_key']))
    if located['actor'] == 'sdk':
        payload = dict(schema_version='context-input.v1', intent_root=str(Path(root).resolve()), platform=platform,
                       session_id=session_id, input_event_id=input_event_id, actor='sdk', observation=observation,
                       native_row=row, native_source=located['native_source'])
        connection.execute('INSERT INTO core_context_intakes VALUES (?,?,?,?,?,?)',
            (platform, session_id, input_event_id, json.dumps(payload, ensure_ascii=False, sort_keys=True),
             staged_sequence, sequence))
    return sequence


def _record_staged_input(connection, state, staged, inputs, *, text=None, native_row=None):
    """Record the input event and the text of an input that an earlier release staged; return the event's (sequence, event).

    staged is the (sequence, event) of the input's native-input-staged event. inputs holds the (sequence, event) of
    the session's input events by input ID, as the caller read them in this transaction; a new event is added to it.
    An input that has its event gets no second one. The text is recorded only when the event's fingerprint matches
    it. The session's current input stays the same.
    """
    platform, session_id = state['platform'], state['session_id']
    staged_sequence, observation = staged
    transport = observation['transport_observation_id']
    event_id = _staged_input_id(platform, session_id, transport, inputs)
    if event_id is None:
        event_id = _staged_input_ids(platform, session_id, transport)[STAGED_INPUT_EVENT_NAME]
        event = dict(ts=observation['ts'], event=STAGED_INPUT_EVENT_NAME, platform=platform, session_id=session_id,
                     event_id=event_id, input_event_id=event_id, transport_observation_id=transport,
                     input_digest=observation['input_digest'], input_char_count=observation['input_char_count'],
                     staged_sequence=staged_sequence)
        if native_row is not None:
            event['native_row'] = native_row
        inputs[event_id] = _write_state_and_event(connection, state, event), event
    sequence, event = inputs[event_id]
    if text is not None and _observation_matches(event, platform, session_id, event_id, text_digest(text), len(text),
                                                 lineage_required=False):
        connection.execute('INSERT OR IGNORE INTO core_input_texts VALUES(?,?,?,?,?)',
                           (platform, session_id, event_id, text, sequence))
    return sequence, event


def _make_staged_input_current(connection, state, event):
    """Record the input of a staged-input-recorded event as the session's current input."""
    state.update(latest_input_event_id=event['event_id'], latest_input_digest=event['input_digest'],
                 latest_input_char_count=event['input_char_count'], intake_status='observed')
    _write_state_and_event(connection, state, dict(ts=utc_now(), event='staged-input-made-current', platform=state['platform'],
        session_id=state['session_id'], input_event_id=event['event_id'],
        transport_observation_id=event['transport_observation_id']))
    _persist_canonical_intake(connection, state, native=True)


def reconcile_native_inputs(*, root: Path | None = None, platform: str, session_id: str,
                            transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Link queued Claude inputs in order. Only legacy deliveries still need an input event."""
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    current = read_session_state(root=root, platform=platform, session_id=session_id, transaction=transaction)
    if platform != 'claude' or not current or not _pending_native_inputs(current):
        return current
    native = _shared_module(_shared_module('transcript_adapters').ADAPTERS['claude'])
    paths = session_paths(root, platform, session_id)
    with _transaction(root, transaction) as connection:
        state = _load_state_for_update(connection, paths, platform, session_id)
        pending = _pending_native_inputs(state)
        assigned = _AssignedRows(connection, platform, session_id, native)
        if any('input_event_id' not in entry for entry in pending):
            inputs = {event['event_id']: (seq, event)
                      for _, seq, event in _input_events(connection, platform, session_id=session_id)
                      if isinstance(event.get('event_id'), str)}
            observed = _last_observed_sequence(connection, platform, session_id)
        while state.get('pending_native_inputs'):
            queue = state['pending_native_inputs']
            entry = queue[0]
            result = native.locate_staged_input(_lookup_probe(entry), session_id, {}, cache=assigned, taken=assigned.taken)
            found = result['status'] == 'located'
            if not found:
                if result['status'] not in ('row-not-found', 'row-ambiguous', 'transcript-unavailable'):
                    break
                if _later_located(native, queue[1:], session_id, assigned, assigned.taken) is None:
                    break
            legacy = 'input_event_id' not in entry
            staged = assigned.original(entry) if legacy or result.get('actor') == 'sdk' else None
            row = {key: result[key] for key in ('cursor_key', 'start_offset', 'end_offset')} if found else None
            if legacy:
                _, event = _record_staged_input(connection, state, staged, inputs, text=result.get('input_text'),
                                                native_row=row)
                event_id = event['event_id']
                if found and observed <= staged[0]:
                    _make_staged_input_current(connection, state, event)
            else:
                event_id = entry['input_event_id']
            _leave_native_input(state)
            if not found:
                _write_state_and_event(connection, state, dict(ts=utc_now(), event='native-input-unlocated', platform=platform,
                        session_id=session_id, input_event_id=event_id, transport_observation_id=entry['transport_observation_id']))
                continue
            _record_input_row(connection, root, state, platform, session_id, entry, result, event_id, row,
                              staged_sequence=staged[0] if staged else None)
            assigned.reserve(row, entry['transport_observation_id'], result['link_key'])
        return state


def record_native_intake_failure(*, root: Path | None = None, platform: str, session_id: str,
                                 error: BaseException, transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Record one failed native intake step for this session; the hook that caught it continues.

    The session keeps one failure entry that counts every occurrence with its
    first and last times. A native-intake-failed event marks the session's
    first failure and each change of error type; a repeat of the same type
    updates the entry without an event or a revision step.
    """
    root = default_root() if root is None else root
    validate_identity(platform, session_id)
    now = utc_now()
    name = type(error).__name__
    detail = str(error)[:200].encode('ascii', 'backslashreplace').decode('ascii')
    paths = session_paths(root, platform, session_id)
    with _transaction(root, transaction) as connection:
        state = _load_state_for_update(connection, paths, platform, session_id)
        previous = state.get('native_intake_failure')
        previous = previous if isinstance(previous, dict) else {}
        count = previous['count'] if type(previous.get('count')) is int and previous['count'] > 0 else 0
        first = previous.get('first_at') if count and isinstance(previous.get('first_at'), str) else now
        state['native_intake_failure'] = dict(error=name, detail=detail, count=count + 1, first_at=first, last_at=now)
        if count and previous.get('error') == name:
            # A persisting cause fails every PreToolUse and Stop; the count carries that, an event per repeat would not.
            _save_state(connection, state, write_current=False, write_registry=False)
        else:
            _write_state_and_event(connection, state, dict(ts=now, event='native-intake-failed', platform=platform,
                session_id=session_id, error=name, detail=detail, input_event_id=state['latest_input_event_id']))
        return state['native_intake_failure']


def _session_states(root: Path, platform: str | None):
    """(platform, session_id, state) of every stored session, read-only."""
    with _read_connection(root) as connection:
        if connection is None:
            return []
        query = 'SELECT platform, session_id, state_json FROM sessions'
        rows = (connection.execute(query + ' WHERE platform=?', (platform,)) if platform
                else connection.execute(query)).fetchall()
    return [(owner, session, state) for owner, session, raw in rows
            if isinstance(state := json.loads(raw), dict)]


def list_native_intake_failures(root: Path, platform: str | None = None) -> list[dict[str, Any]]:
    """Sessions with a recorded native intake failure, the latest first; a later success keeps the record."""
    failures = []
    for owner, session, state in _session_states(root, platform):
        failure = state.get('native_intake_failure')
        if isinstance(failure, dict) and isinstance(failure.get('error'), str):
            failures.append(dict(platform=owner, session_id=session, error=failure['error'],
                                 detail=failure.get('detail', ''), count=failure.get('count', 1),
                                 first_at=failure.get('first_at', ''), last_at=failure.get('last_at', '')))
    return sorted(failures, key=lambda failure: (str(failure['last_at']), failure['session_id']), reverse=True)


def _context_input_binding(connection, root, state, event_id):
    """Authenticate a context-only original at its frozen row, never later matches."""
    def require(condition):
        if not condition:
            raise ValueError('Original SDK context intake is unavailable or unverified')
    require(connection is not None and _has_table(connection, 'core_context_intakes'))
    owner = (state['platform'],state['session_id'])
    row = connection.execute('''SELECT payload_json,staged_sequence,resolved_sequence FROM core_context_intakes
        WHERE platform=? AND session_id=? AND input_event_id=?''', (*owner,event_id)).fetchone()
    require(row is not None)
    payload = json.loads(row[0])
    require(isinstance(payload, dict) and set(payload) - {'native_file_identity'} == {
        'schema_version', 'intent_root', 'platform', 'session_id', 'input_event_id', 'actor',
        'observation', 'native_row', 'native_source'}
        and payload['schema_version'] == 'context-input.v1' and payload['intent_root'] == str(Path(root).resolve())
        and (payload['platform'], payload['session_id']) == owner and payload['actor'] == 'sdk'
        and payload['input_event_id'] == event_id and owner[0] == 'claude')
    observation, locator, original = payload['observation'], payload['native_row'], payload['native_source']
    require(isinstance(observation, dict) and observation.get('platform') == owner[0]
            and observation.get('session_id') == owner[1] and row[2] > row[1])
    transport = _transport_id(observation)
    require(transport is not None)
    id_field = 'input_event_id'
    if 'input_event_id' in observation:
        require(observation['input_event_id'] == event_id)
    elif event_id != _staged_input_ids(*owner, transport)[STAGED_INPUT_EVENT_NAME]:
        # A previous release assigned a separate ID to an SDK context message.
        require(event_id == json_digest(dict(event='context-input-resolved', platform=owner[0],
                                            session_id=owner[1], transport_observation_id=transport)))
        id_field = 'context_input_event_id'
    audits = []
    for sequence in row[1:]:
        raw = connection.execute('SELECT event_json FROM intent_events WHERE platform=? AND session_id=? AND sequence=?',
            (*owner,sequence)).fetchone()
        require(raw is not None)
        audits.append(json.loads(raw[0]))
    staged, resolved = audits
    require(staged.get('event')=='native-input-staged' and staged.get('ts')==observation.get('observed_at')
        and staged.get('input_event_id') == observation.get('input_event_id')
        and all(staged.get(key)==observation.get(key) for key in
            ('platform','session_id','transport_observation_id','input_digest','input_char_count'))
        and resolved.get('event')=='native-input-resolved' and resolved.get('actor')=='sdk'
        and resolved.get(id_field) == event_id and resolved.get('native_row') == locator
        and all(resolved.get(key)==observation.get(key) for key in ('platform','session_id','transport_observation_id')))
    source_api = _shared_module('source_reference')
    source_api.validate_source_reference(original, exact=True)
    require(original['appendable'] is True
        and isinstance(locator,dict) and set(locator)=={'cursor_key','start_offset','end_offset'}
        and type(locator['start_offset']) is int and type(locator['end_offset']) is int
        and 0 <= locator['start_offset'] < locator['end_offset'] == original['byte_length'])
    raw = source_api.source_bytes(original)
    adapter = _shared_module(_shared_module('transcript_adapters').ADAPTERS['claude'])
    snapshot = adapter.TranscriptSnapshot(raw, path=original['locator'])
    boundary = _lookup_probe(observation).get('transcript_boundary')
    require(isinstance(boundary,dict) and boundary.get('path')==original['locator']
        and type(boundary.get('offset')) is int and 0 <= boundary['offset'] <= locator['start_offset']
        and snapshot.matches_boundary(boundary))
    native_line = raw[locator['start_offset']:locator['end_offset']]
    require([line for _, _, line in _shared_module('text_lines').committed_byte_lines(native_line)]==[native_line])
    entry = json.loads(native_line)
    require(isinstance(entry, dict) and adapter.owns_row(entry, owner[1]) and adapter.native_input_actor(entry) == 'sdk'
            and adapter.prompt_id_matches(entry, observation)
            and adapter.matches_input_text(entry['message'].get('content'), observation))
    message = adapter._normalize_message('user',entry['message']['content'])
    return dict(platform=owner[0],session_id=owner[1],input_event_id=event_id,
        input_digest=observation['input_digest'],input_char_count=observation['input_char_count'],context_only=True,
        native_transcript_path=original['locator'],native_input_record=_shared_module('text_lines').line_number(raw,locator['start_offset']),
        native_input_digest=json_digest(message))


def _imported_event_count(connection: sqlite3.Connection, root: Path, state: dict[str, Any]) -> int | None:
    """Recover only an attested import prefix, never current compatibility state."""
    coordinates = (state["platform"], state["session_id"])
    row = connection.execute("SELECT sources_json FROM legacy_migrations WHERE platform=? AND session_id=?",
                             coordinates).fetchone()
    if row is None:
        return 0
    recorded = json.loads(row[0])
    if not isinstance(recorded, dict) or not recorded:
        return None
    # Only the state and events digests decide; a record may also carry digests of other files.
    sources = {key: digest for key, digest in recorded.items() if key in ("state", "events")}
    paths = session_paths(root, *coordinates)
    try:
        if {key for key in ("state", "events") if paths[key].exists()} != set(sources):
            return None
        if any(not paths[key].is_file() or hashlib.sha256(paths[key].read_bytes()).hexdigest() != digest
               for key, digest in sources.items()):
            return None
        _, imported, mismatch = _legacy_import(paths, *coordinates)
        if mismatch is not None:
            return None
        prefix = [json.loads(row[0]) for row in connection.execute(
            "SELECT event_json FROM intent_events WHERE platform=? AND session_id=? ORDER BY sequence LIMIT ?",
            (*coordinates, len(imported)))]
        if prefix != imported or any(hashlib.sha256(paths[key].read_bytes()).hexdigest() != digest
                                     for key, digest in sources.items()):
            return None
        return len(imported)
    except (OSError, ValueError):
        return None


def _observation_matches(event, platform, session_id, event_id, digest, count, *, lineage_required=True) -> bool:
    """Whether the event records this input. With lineage_required=False, an event without an input_event_id field
    also records it."""
    return (isinstance(event, dict) and event.get("event") in INPUT_EVENT_NAMES
            and event.get("platform") == platform and event.get("session_id") == session_id
            and event.get("event_id") == event_id
            and (event.get("input_event_id") == event_id or not (lineage_required or "input_event_id" in event))
            and event.get("input_digest") == digest and type(event.get("input_char_count")) is int
            and event["input_char_count"] == count)


def _observation_at_sequence(connection, platform, session_id, sequence, event_id, digest, count, *,
                             lineage_required=True) -> bool:
    """Whether the session's event at the sequence records this input."""
    event = connection.execute("SELECT event_json FROM intent_events WHERE platform=? AND session_id=? AND sequence=?",
                               (platform, session_id, sequence)).fetchone()
    return event is not None and _observation_matches(json.loads(event[0]), platform, session_id, event_id, digest, count,
                                                      lineage_required=lineage_required)


def _input_events(connection, platform, *, session_id=None, event_ids=None):
    """Return matching input events in session and sequence order, except for one ID in one session.

    Return all matches so the caller checking intake identity can reject duplicate IDs.
    """
    if event_ids is not None and not event_ids:
        return []
    conditions = "platform=? AND json_extract(event_json, '$.event') IN (?, ?, ?)"
    values = [platform, *INPUT_EVENT_NAMES]
    if session_id is not None:
        conditions += " AND session_id=?"
        values.append(session_id)
    if event_ids is not None:
        if len(event_ids) == 1:
            conditions += " AND json_extract(event_json, '$.event_id')=?"
            values.append(next(iter(event_ids)))
        else:
            conditions += " AND json_extract(event_json, '$.event_id') IN (SELECT value FROM json_each(?))"
            values.append(json.dumps(list(event_ids)))
    query = f"SELECT session_id,sequence,event_json FROM intent_events WHERE {conditions}"
    if session_id is None or event_ids is None or len(event_ids) != 1:
        query += " ORDER BY session_id,sequence"
    return [(session, sequence, json.loads(raw))
            for session, sequence, raw in connection.execute(query, values)]


def _staged_input_ids(platform, session_id, transport_observation_id):
    """The IDs that an input staged by an earlier release can have, by the name of the event that records the input.

    The release that records the input computes its ID with the name of that event.
    """
    return {name: json_digest(dict(event=name, platform=platform, session_id=session_id,
                                   transport_observation_id=transport_observation_id)) for name in INPUT_EVENT_NAMES}


def _staged_input_id(platform, session_id, transport_observation_id, input_ids):
    """The ID, among input_ids, of an input that an earlier release staged, or None."""
    return next((event_id for event_id in _staged_input_ids(platform, session_id, transport_observation_id).values()
                 if event_id in input_ids), None)


def _transport_id(event):
    """Only a nonempty transport ID links a staging event to a resolution in the imported history."""
    value = event.get('transport_observation_id')
    return value if isinstance(value, str) and value else None


def _resolved_input_id(platform, session_id, event, input_ids):
    """The ID of the input whose transcript row a native-input-resolved event records, or None.

    An event of an earlier release carries no link_key, and its input_event_id names the input that was current
    when the row was found, which need not be the row's own input; that input's ID is looked up among input_ids.
    """
    if 'link_key' in event:
        event_id = event.get('input_event_id')
        return event_id if isinstance(event_id, str) and event_id else None
    transport = _transport_id(event)
    return _staged_input_id(platform, session_id, transport, input_ids) if transport is not None else None


def _legacy_stages(connection, platform, session_id):
    """Only earlier Claude releases staged inputs without an input ID."""
    if platform != 'claude':
        return {}
    return {transport: sequence for sequence, transport in connection.execute('''
        SELECT sequence, json_extract(event_json,'$.transport_observation_id') FROM intent_events
        WHERE platform=? AND session_id=? AND json_extract(event_json,'$.event')='native-input-staged'
        AND json_type(event_json,'$.input_event_id') IS NULL ORDER BY sequence''', (platform, session_id))
        if isinstance(transport, str) and transport}


def _input_sequences(connection, platform, session_id):
    """Each input ID of the session with the input's sequence: the place in the event order where the input was received.

    That place is the staging event for an input that an earlier release staged, and the input event for any other.
    """
    inputs = connection.execute('''SELECT sequence, json_extract(event_json, '$.event_id'),
        json_extract(event_json, '$.staged_sequence') FROM intent_events
        WHERE platform=? AND session_id=? AND json_extract(event_json,'$.event') IN (?,?,?)
        AND json_type(event_json, '$.event_id')='text' ORDER BY sequence''',
        (platform, session_id, *INPUT_EVENT_NAMES)).fetchall()
    return _receipt_positions(connection, platform, session_id, inputs, _legacy_stages(connection, platform, session_id))


def _receipt_positions(connection, platform, session_id, inputs, staged):
    """Map input IDs to their first receipt, including inputs linked after they arrived."""
    received = {}
    if staged:
        input_ids = {event_id for _, event_id, _ in inputs}
        for sequence, raw in connection.execute('''SELECT sequence,event_json FROM intent_events
                WHERE platform=? AND session_id=? AND json_extract(event_json,'$.event')='native-input-resolved'
                AND json_extract(event_json,'$.transport_observation_id') IN (SELECT value FROM json_each(?))
                ORDER BY sequence''', (platform, session_id, json.dumps(list(staged)))):
            event = json.loads(raw)
            start = staged.get(_transport_id(event))
            if start is not None and start < sequence:
                received[_resolved_input_id(platform, session_id, event, input_ids)] = start
    sequences = {}
    for sequence, event_id, staged_sequence in inputs:
        sequences.setdefault(event_id, staged_sequence if staged_sequence is not None else received.get(event_id, sequence))
    return sequences


def _last_observed_sequence(connection, platform, session_id) -> int:
    """The largest sequence among the inputs that the session observed, or 0."""
    sequences = _input_sequences(connection, platform, session_id)
    return max((sequences[event['event_id']] for _, _, event in _input_events(connection, platform, session_id=session_id)
                if event['event'] in OBSERVED_INPUT_EVENT_NAMES and isinstance(event.get('event_id'), str)), default=0)


def _legacy_prefix_count(connection, platform, session_id) -> int | None:
    """How many of the session's first events Core code copied from JSON files, or None when no record tells it."""
    owner = (platform, session_id)
    if connection.execute("SELECT 1 FROM legacy_migrations WHERE platform=? AND session_id=?", owner).fetchone() is None:
        return 0
    if not _has_table(connection, 'legacy_import_counts'):
        return None
    row = connection.execute("SELECT event_count FROM legacy_import_counts WHERE platform=? AND session_id=?",
                             owner).fetchone()
    return None if row is None else row[0]


def _copied_legacy_input(event_id, event, event_sequence, copied_count, canonical_intake) -> bool:
    """Whether the input was copied from JSON files; the copy of an input does not prove that Core code received it.

    event_sequence is where the session recorded the input or made it current, copied_count is what
    _legacy_prefix_count returns, and canonical_intake is what _canonical_intake_record returns. With an unknown
    count, the fields that only this release writes or the canonical intake prove that the input was not copied.
    """
    if copied_count is not None:
        return event_sequence <= copied_count
    return not ('observed_at_microseconds' in event or event['event'] == STAGED_INPUT_EVENT_NAME
                or canonical_intake == (event_id, event['input_digest'], event['input_char_count'], event_sequence))


def _recorded_inputs(connection, state, event_ids=None):
    """Each input ID that the ledger database proves for the session, limited to event_ids when they are given.

    The value is the input's (sequence, digest, character count, event sequence). The number of statements does not
    depend on the number of inputs, so a caller that judges several inputs calls this function once.
    """
    recorded = _recorded_observations(connection, state, event_ids)
    if not recorded:
        return {}
    sequences = _input_sequences(connection, state['platform'], state['session_id'])
    return {key: (sequences[key], *values) for key, values in recorded.items()}


def _recorded_observations(connection, state, event_ids, *, matches_input=None):
    """Resolve intake identity without reconstructing the session's input order."""
    owner = state['platform'], state['session_id']
    events = {}
    for _, sequence, event in _input_events(connection, owner[0], session_id=owner[1], event_ids=event_ids):
        if isinstance(event.get('event_id'), str):
            events.setdefault(event['event_id'], []).append((sequence, event))
    made_current = {}
    if any(event['event'] == STAGED_INPUT_EVENT_NAME for found in events.values() for _, event in found):
        made_current = dict(connection.execute('''SELECT json_extract(event_json,'$.input_event_id'),MAX(sequence)
            FROM intent_events WHERE platform=? AND session_id=?
            AND json_extract(event_json,'$.event')='staged-input-made-current'
            AND json_extract(event_json,'$.input_event_id') IN (SELECT value FROM json_each(?))
            GROUP BY 1''', (*owner, json.dumps(list(events)))))
    copied_count = _legacy_prefix_count(connection, *owner)
    canonical_intake = _canonical_intake_record(connection, state) if copied_count is None else None
    recorded = {}
    for event_id, found in events.items():
        sequence, event = found[0]
        digest, count = event.get('input_digest'), event.get('input_char_count')
        if (len(found) != 1 or not isinstance(digest, str) or not digest.startswith('sha256:') or len(digest) != 71
                or type(count) is not int or count < 0
                or not _observation_matches(event, *owner, event_id, digest, count)):
            continue
        if matches_input is not None and not matches_input(event):
            continue
        # A staged input counts from the event that made it current.
        since = made_current.get(event_id) if event['event'] == STAGED_INPUT_EVENT_NAME else sequence
        if since is not None and not _copied_legacy_input(event_id, event, since, copied_count, canonical_intake):
            recorded[event_id] = (digest, count, sequence)
    return recorded


def recorded_answered_input(connection, state, *, matches_input=None):
    """Stop can reject the model's input ID but cannot supply a different one."""
    answered = state.get('answered_input_event_id')
    if not answered and matches_input is None:
        # Context readers can inspect a new input before the model names it.
        answered = state.get('latest_input_event_id')
    if answered and _recorded_observations(connection, state, {answered}, matches_input=matches_input):
        return answered
    return ''


def _recorded_input(connection, state, event_id):
    """The (sequence, digest, character count, event sequence) of an input that the ledger database proves, or None."""
    return _recorded_inputs(connection, state, {event_id}).get(event_id)


def _named_input_ids(connection, platform, session_id):
    """The input IDs that the session's records of the response model name, read with one statement.

    The statement selects the events whose name is in MODEL_RECORD_EVENT_NAMES or that carry delta_keys, and
    _is_model_record decides which of them the response model recorded. Such a record names the input whose ID its
    input_event_id field holds as a string. An input event of an earlier release that also carries the delta sent
    with the input can hold its own ID in that field.
    """
    named = set()
    for (raw,) in connection.execute(
            """SELECT json_extract(event_json, '$.input_event_id', '$.event', '$.delta_keys') FROM intent_events
            WHERE platform=? AND session_id=? AND (json_extract(event_json, '$.event') IN (?, ?, ?)
            OR json_type(event_json, '$.delta_keys') IS NOT NULL)""",
            (platform, session_id, *MODEL_RECORD_EVENT_NAMES)):
        event_id, name, delta_keys = json.loads(raw)
        if isinstance(event_id, str) and _is_model_record(dict(event=name, delta_keys=delta_keys)):
            named.add(event_id)
    return named


def _unnamed_inputs(connection, state, after, through=None):
    """The (input ID, sequence) of each recorded input that no record of the response model names, in sequence order.

    Only an input whose sequence is above after, and at most through when through is given, is returned.
    """
    named = _named_input_ids(connection, state['platform'], state['session_id'])
    return sorted(((event_id, values[0]) for event_id, values in _recorded_inputs(connection, state).items()
                   if after < values[0] and (through is None or values[0] <= through) and event_id not in named),
                  key=lambda item: item[1])


def unnamed_input_event_ids(connection, state):
    """Return recorded IDs after the furthest receipt named by any model record.
    Use receipt order even when the model names inputs in another order.

    Naming an earlier input does not move the boundary back. Without a named receipt,
    return all valid input IDs in receipt order.
    """
    owner = state['platform'], state['session_id']
    named = _named_input_ids(connection, *owner)
    sequences = _input_sequences(connection, *owner)
    after = max((sequences[key] for key in named if key in sequences), default=0)
    pending = {key for key, sequence in sequences.items() if sequence > after}
    if not pending:
        return []
    return sorted(_recorded_observations(connection, state, pending), key=sequences.__getitem__)


def _keyed_inputs(connection, platform, session_id):
    """The session's inputs by the link key that finds their transcript rows, as {link_key: [(input ID, sequence,
    digest), ...]} with each list in sequence order.

    A Codex input event carries the key of its turn, which a steer input of that turn shares. A native-input-resolved
    event carries the key of a Claude input's row. A key that is not a nonempty string is no key, and the events of
    an earlier release carry none.
    """
    sequences = _input_sequences(connection, platform, session_id)
    inputs, keys = {}, []
    for _, _, event in _input_events(connection, platform, session_id=session_id):
        if isinstance(event.get('event_id'), str):
            inputs.setdefault(event['event_id'], (sequences[event['event_id']], event.get('input_digest')))
            if event['event'] == 'input-observed' and isinstance(event.get('link_key'), str) and event['link_key']:
                keys.append((event['link_key'], event['event_id']))
    for (raw,) in connection.execute("""SELECT event_json FROM intent_events WHERE platform=? AND session_id=?
            AND json_extract(event_json, '$.event')='native-input-resolved' ORDER BY sequence""", (platform, session_id)):
        event = json.loads(raw)
        if isinstance(event.get('link_key'), str) and event['link_key']:
            keys.append((event['link_key'], _resolved_input_id(platform, session_id, event, inputs)))
    keyed = {}
    for key, event_id in dict.fromkeys(keys):
        if event_id in inputs:
            keyed.setdefault(key, []).append((event_id, *inputs[event_id]))
    return {key: sorted(rows, key=lambda row: row[1]) for key, rows in keyed.items()}


def _input_row_locators(connection, platform, session_id, event_ids):
    """Return the unique link key, row position and current flag for each requested input.

    For Codex, repeated_turn_text marks inputs that share both their turn key and text digest.
    The statement count is independent of the input count.
    """
    wanted = set(event_ids)
    keys = {}
    repeated = set()
    for key, rows in _keyed_inputs(connection, platform, session_id).items():
        if platform == 'codex' and len(rows) > 1:
            counts = Counter(digest for _, _, digest in rows if isinstance(digest, str))
            repeated.update(event_id for event_id, _, digest in rows if isinstance(digest, str) and counts[digest] > 1)
        for event_id, _, _ in rows:
            keys.setdefault(event_id, []).append(key)
    native_rows = {}
    for (raw,) in connection.execute("""SELECT event_json FROM intent_events WHERE platform=? AND session_id=?
            AND json_extract(event_json, '$.event')='native-input-resolved' ORDER BY sequence""", (platform, session_id)):
        event = json.loads(raw)
        event_id = _resolved_input_id(platform, session_id, event, wanted)
        if event_id in wanted and isinstance(event.get('native_row'), dict):
            native_rows[event_id] = event['native_row']
    state = _session_header(connection, platform, session_id)
    current = state['latest_input_event_id'] if state else None
    locators = {event_id: dict(link_key=keys[event_id][0] if len(keys.get(event_id, ())) == 1 else None,
                               native_row=native_rows.get(event_id), current=current == event_id)
                for event_id in wanted}
    for event_id in repeated & wanted:
        locators[event_id]['repeated_turn_text'] = True
    return locators


def _input_row_locator(connection, platform, session_id, input_event_id):
    """What finds the transcript row of one input, as _input_row_locators gives it."""
    return _input_row_locators(connection, platform, session_id, [input_event_id])[input_event_id]


def _canonical_intake_record(connection: sqlite3.Connection, state: dict[str, Any]):
    if not _has_table(connection, 'canonical_intakes'):
        return None
    return connection.execute("""SELECT input_event_id,input_digest,input_char_count,event_sequence
        FROM canonical_intakes WHERE platform=? AND session_id=?""",
        (state["platform"], state["session_id"])).fetchone()


def _trusted_current_intake_sequence(connection: sqlite3.Connection, state: dict[str, Any]) -> int | None:
    record = _canonical_intake_record(connection, state)
    if record is None or tuple(record[:3]) != (state["latest_input_event_id"], state["latest_input_digest"],
                                             state["latest_input_char_count"]):
        return None
    if not _observation_at_sequence(connection, state["platform"], state["session_id"], record[3], *record[:3]):
        return None
    return record[3]


def _persist_canonical_intake(connection: sqlite3.Connection, state: dict[str, Any], *, native=False) -> None:
    # New intake still checks ID uniqueness across the audit; a trusted current
    # record already establishes that proof for repeated route consumers.
    sequence = None if native else _trusted_current_intake_sequence(connection, state)
    if sequence is None:
        event_id = state["latest_input_event_id"]
        recorded = _recorded_observations(connection, state, {event_id}).get(event_id)
        if recorded and recorded[:2] == (state["latest_input_digest"], state["latest_input_char_count"]):
            sequence = recorded[2]
    if sequence is None:
        raise ValueError("canonical intake must match exactly one authoritative observation")
    connection.execute("""INSERT INTO canonical_intakes VALUES(?,?,?,?,?,?)
        ON CONFLICT(platform,session_id) DO UPDATE SET input_event_id=excluded.input_event_id,
        input_digest=excluded.input_digest,input_char_count=excluded.input_char_count,
        event_sequence=excluded.event_sequence""", (state["platform"], state["session_id"],
        state["latest_input_event_id"], state["latest_input_digest"], state["latest_input_char_count"], sequence))


def _check_route_binding(connection, state, expected_input_event_id, expected_revision):
    """Both route replacement and ownership binding depend on the model's original read."""
    try:
        _check_expected(connection, state, expected_input_event_id, expected_revision)
    except ValueError as exc:
        raise _response_route_module().RouteBindingError(str(exc)) from exc
    if state.get("response_route") is not None and expected_revision is None:
        raise _response_route_module().RouteBindingError(
            "Replacing a response route requires --expected-revision. Read the current route and "
            "ledger_revision and reassess the selection and remaining work before writing.")


def bind_legacy_acceptance_criteria(
    *, root: Path | None = None, platform: str, session_id: str,
    work_unit_id: str, contract_revision: int, expected_input_event_id: str,
    expected_revision: int, expected_criteria: list[dict[str, Any]],
    transaction: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Core code binds existing selectable rows to their frozen unit and returns state.

    The caller supplies the input it answers, the revision and complete row snapshots.
    Core code preserves the criterion's meaning and selection flag; binding does not
    accept evidence or establish a response route.
    """
    root = default_root() if root is None else root
    routes = _response_route_module()
    validate_identity(platform, session_id)
    routes._unit_key(dict(work_unit_id=work_unit_id, contract_revision=contract_revision))
    if type(expected_revision) is not int or not 0 <= expected_revision <= MAX_SHARED_INTEGER:
        raise routes.RouteBindingError("ownership binding requires an exact integer ledger revision")
    if not isinstance(expected_criteria, list) or not expected_criteria:
        raise routes.RouteBindingError("ownership binding requires complete existing criterion snapshots")
    def exact(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    with _transaction(root, transaction) as connection:
        state = _stored_state(connection, platform, session_id)
        if state is None or not expected_input_event_id:
            raise routes.RouteBindingError("ownership binding requires a session and a named input")
        _check_route_binding(connection, state, expected_input_event_id, expected_revision)
        registry = state.get("work_units")
        if not isinstance(registry, list) or any(not isinstance(unit, dict) for unit in registry):
            raise routes.RouteBindingError("ownership binding requires an existing work unit registry")
        keys = [routes._unit_key(unit) for unit in registry]
        key = (work_unit_id, contract_revision)
        if keys.count(key) != 1 or contract_revision != max((r for u, r in keys if u == work_unit_id), default=0):
            raise routes.RouteBindingError("ownership binding requires a unique latest registered unit revision")
        unit = registry[keys.index(key)]
        if (unit.get("owner") != {"platform": platform, "session_id": session_id}
                or unit.get("kind") != "execution" or selectable_value(unit) is not True):
            raise routes.RouteBindingError("ownership binding requires the current selectable execution owner")
        definitions = unit.get("criteria")
        if not isinstance(definitions, list) or not definitions:
            raise routes.RouteBindingError("ownership binding requires frozen criterion definitions")
        for row in definitions:
            routes._object(row, {"id", "summary", "source"}, "frozen criterion definition")
            routes._identifier(row["id"], "criterion id")
        definition_ids = [row["id"] for row in definitions]
        if len(set(definition_ids)) != len(definition_ids):
            raise routes.RouteBindingError("frozen criterion definitions are ambiguous")
        rows = state.get("acceptance_criteria")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise routes.RouteBindingError("stored criterion rows are invalid")
        selected = []
        for snapshot in expected_criteria:
            if (not isinstance(snapshot, dict) or "work_unit_id" in snapshot or "contract_revision" in snapshot
                    or selectable_value(snapshot) is not True):
                raise routes.RouteBindingError("ownership binding requires selectable ownerless row snapshots")
            matches = [row for row in rows if row.get("id") == snapshot.get("id")
                       and "work_unit_id" not in row and "contract_revision" not in row]
            if len(matches) != 1 or exact(routes.selection_view(matches[0])) != exact(routes.selection_view(snapshot)):
                raise routes.RouteBindingError("existing criterion snapshot changed or is ambiguous")
            if any(row.get("id") == snapshot.get("id") and
                   (row.get("work_unit_id"), row.get("contract_revision")) == key for row in rows):
                raise routes.RouteBindingError("qualified criterion already exists; ownership cannot be overwritten")
            routes._criterion(dict(matches[0], work_unit_id=work_unit_id, contract_revision=contract_revision))
            selected.append(matches[0])
        projected = [{k: row[k] for k in ("id", "summary", "source")} for row in selected]
        if exact(sorted(projected, key=lambda row: row["id"])) != exact(sorted(definitions, key=lambda row: row["id"])):
            raise routes.RouteBindingError("binding snapshots must match exactly the frozen criterion definitions")
        for row in selected:
            row.update(work_unit_id=work_unit_id, contract_revision=contract_revision)
        state["answered_input_event_id"] = expected_input_event_id
        state["updated_at"] = utc_now()
        _write_state_and_event(connection, state, dict(ts=state["updated_at"], event="acceptance-criteria-ownership-bound",
            platform=platform, session_id=session_id, input_event_id=expected_input_event_id,
            work_unit_id=work_unit_id, contract_revision=contract_revision,
            criterion_ids=sorted(definition_ids)))
        return deepcopy(state)


def record_response_route(*, root: Path | None = None, platform: str, session_id: str,
                          expected_input_event_id: str, candidate: dict[str, Any],
                          boundary_ref: str | None, expected_revision: int | None = None,
                          transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Create a route or replace it at the ledger revision used for the model's decision."""
    root = default_root() if root is None else root
    routes = _response_route_module()
    try:
        validate_identity(platform, session_id)
    except ValueError as exc:
        raise routes.RouteBindingError(str(exc)) from exc
    with _transaction(root, transaction) as connection:
        state = _stored_state(connection, platform, session_id)
        if state is None or not expected_input_event_id:
            raise routes.RouteBindingError("ready route requires a session and a named input; never fabricate a new input")
        _check_route_binding(connection, state, expected_input_event_id, expected_revision)
        state["answered_input_event_id"] = expected_input_event_id
        _persist_canonical_intake(connection, state)
        projection, units = routes.validate_response_route(state, candidate, boundary_ref,
                                                           input_event_id=expected_input_event_id)
        projection = routes.authenticate_declared_remaining_work(projection, root, connection)
        state["response_route"] = projection
        state["work_units"] = units
        state["updated_at"] = utc_now()
        if _check_database(connection) == STORAGE_SCHEMA_VERSION:
            event = _shared_module("ledger_registrations").registration_event(projection, state["updated_at"])
            sequence = _write_state_and_event(connection, state, event, registration=projection)
        else:
            event = {
                "ts": state["updated_at"], "event": "response-route-recorded",
                "platform": platform, "session_id": session_id, "input_event_id": expected_input_event_id,
                "response_route_digest": json_digest(projection),
                "selected_work_unit_ids": projection["selected_work_unit_ids"],
                "selected_criteria": [{k: c[k] for k in ("work_unit_id", "contract_revision", "criterion_id")}
                                      for c in projection["selected_criteria"]],
            }
            sequence = _write_state_and_event(connection, state, event)
        return dict(projection, registration_sequence=sequence, ledger_revision=state["ledger_revision"])


class ResponseSelection(NamedTuple):
    state: dict
    route: dict | None
    sole_withdrawn_criterion: dict | None


def read_response_selection(*, root, platform, session_id, expected_input_event_id=None, transaction=None,
                            include_contract=True, matches_input=None):
    """Read the answered input, registration and its eligibility from one SQLite snapshot."""
    root = default_root() if root is None else Path(root)
    routes = _response_route_module()
    try:
        validate_identity(platform, session_id)
    except ValueError as exc:
        raise routes.RouteBindingError(str(exc)) from exc
    with _read_connection(root, transaction) as connection:
        relational = connection is not None and _check_database(connection) == STORAGE_SCHEMA_VERSION
        fields = (*INTAKE_CONTEXT_FIELDS, "response_route", "pending_audit_event")
        if include_contract:
            fields += REVIEW_CONTEXT_FIELDS
        elif matches_input is not None:
            fields += REPLY_INTENT_FIELDS
        state = _session_header(connection, platform, session_id, fields=fields if relational else ())
        if state is None:
            return ResponseSelection({}, None, None)
        # The copy names the answered input only when the ledger database proves that Core code recorded it.
        answered = recorded_answered_input(connection, state, matches_input=matches_input)
        if matches_input is not None and not answered:
            return ResponseSelection({}, None, None)
        state["canonical_input_event_id"] = answered
        eligible = None
        if relational:
            criteria = _shared_module("ledger_criteria")
            _expand_route(connection, state)
            stored = state.get("response_route")
            if stored and "registration_sequence" in stored:
                keys = [(r["work_unit_id"], r["contract_revision"], r["criterion_id"]) for r in stored["selected_criteria"]]
                selected = set(stored["selected_work_unit_ids"])
                units = [(u["work_unit_id"], u["contract_revision"]) for u in stored["work_units"]
                         if u["kind"] == "execution" and u["work_unit_id"] in selected]
                state["acceptance_criteria"] = criteria.read_current(connection, platform, session_id, criterion_keys=keys)
                eligible = criteria.selectable_execution_units(connection, platform, session_id, units)
            elif stored is not None:
                # An imported route can have old field names and no native registration.
                state["acceptance_criteria"] = criteria.read_current(connection, platform, session_id)
        projection, withdrawn = routes.assess_stored_response_route(state, expected_input_event_id, eligible_owners=eligible)
        if projection is not None:
            if "registration_sequence" not in projection:
                projection["registration_sequence"] = _shared_module("ledger_registrations").legacy_registration_sequence(
                    connection, platform, session_id, state["response_route"])
        return ResponseSelection(state, projection, withdrawn)


def read_response_context(*, root, platform, session_id, expected_input_event_id=None, transaction=None,
                          include_contract=True):
    selection = read_response_selection(root=root, platform=platform, session_id=session_id,
        expected_input_event_id=expected_input_event_id, transaction=transaction, include_contract=include_contract)
    return selection.state, selection.route


def read_response_route(*, root: Path | None = None, platform: str, session_id: str,
                        expected_input_event_id: str | None = None,
                        transaction: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    """Return the recorded selection and declaration without opening cited originals."""
    return read_response_selection(root=root, platform=platform, session_id=session_id,
        expected_input_event_id=expected_input_event_id, transaction=transaction, include_contract=False).route


def read_response_route_at(*, root: Path | None = None, platform: str, session_id: str,
                           registration_sequence: int, transaction: sqlite3.Connection | None = None):
    """Read a historical selection without evaluating or changing the current response."""
    validate_identity(platform, session_id)
    if type(registration_sequence) is not int or not 1 <= registration_sequence <= MAX_SHARED_INTEGER:
        raise _response_route_module().RouteSchemaError("registration sequence must be a positive exact integer")
    root = default_root() if root is None else Path(root)
    with _read_connection(root, transaction) as connection:
        history = _shared_module("ledger_registrations")
        def legacy_units():
            if _check_database(connection) == STORAGE_SCHEMA_VERSION:
                return _shared_module("ledger_criteria").read_registry(connection, platform, session_id)
            return _session_header(connection, platform, session_id)["work_units"]
        return history.read_registration(connection, platform, session_id, registration_sequence, legacy_units=legacy_units)


def _reply_key(platform, session_id, observation_id, body_digest, event, sequence, intent):
    return json_digest([platform, session_id, observation_id, body_digest, event, sequence, intent])


def _ensure_archive_session(db, root, platform, session_id):
    """Archiving unbound text needs only a session row. Never import or overwrite legacy state."""
    if db.execute("SELECT 1 FROM sessions WHERE platform=? AND session_id=?", (platform, session_id)).fetchone():
        return
    paths = session_paths(root, platform, session_id)
    if paths["state"].exists() or paths["events"].exists():
        raise ValueError("Import the legacy session before recording its first reply")
    _save_state(db, default_state(platform, session_id), write_current=False, write_registry=False)


def record_delegation(*, root, platform, session_id, origin, reply_key=None):
    """Save an observed request on its own or confirm one named Stop after the host flushes its final row."""
    validate_identity(platform, session_id)
    traces = _shared_module('reply_traces')
    with _transaction(root) as db:
        _ensure_archive_session(db, root, platform, session_id)
        evidence = traces.capture(db, platform, session_id, origin, json_digest)
        if evidence['status'] == 'event-id-conflict':
            raise ValueError('Conflicting delegation event')
        if reply_key is not None:
            traces.confirm(db, platform, session_id, reply_key, evidence)
        return dict(events=evidence['observed'], reply_key=reply_key)


def record_reply_text(*, root, platform, session_id, observation_id, body_digest, text,
                      input_event_id, registration_sequence, intent_at_delivery, origin=None, transaction=None):
    """Commit the Stop text and only the association established by that observation."""
    validate_identity(platform, session_id)
    key = _reply_key(platform, session_id, observation_id, body_digest, input_event_id, registration_sequence,
                     intent_at_delivery)
    with _transaction(root, transaction) as db:
        if not input_event_id:
            _ensure_archive_session(db, root, platform, session_id)
        if origin:
            traces = _shared_module('reply_traces')
            evidence = traces.capture(db, platform, session_id, origin, json_digest)
            existing = traces.replay(db, platform, session_id, evidence, body_digest, input_event_id)
            if existing:
                return existing
        db.execute("INSERT INTO core_reply_texts VALUES (?,?,?,?,?,?)",
                   (platform, session_id, key, observation_id, body_digest, text))
        if input_event_id:
            db.execute("INSERT INTO core_reply_links VALUES (?,?,?,?,?,?)",
                       (platform, session_id, key, input_event_id, registration_sequence,
                        json.dumps(intent_at_delivery, ensure_ascii=False)))
        if origin:
            traces.attach(db, platform, session_id, key, evidence)
    return key


def _host_target(db, root, owner, event):
    """Host evidence verifies a declared target. It cannot declare one."""
    selection = read_response_selection(root=root, **owner, transaction=db, include_contract=False,
                                        matches_input=lambda item: item.get('event_id') == event)
    if selection.state.get('canonical_input_event_id') != event:
        return None, None, None
    route = selection.route
    binding = _shared_module('completion_route').select_completion_route(
        dict(**owner, input_event_id=event, response_route=route))
    if binding['route_binding'] != 'current':
        return event, None, None
    intent = {k: selection.state[k] for k in REPLY_INTENT_FIELDS if k in selection.state}
    return event, route['registration_sequence'], intent


def _archive_host_reply(db, root, owner, event, origin, text, observation_id=None):
    try:
        target, sequence, intent = _host_target(db, root, owner, event)
    except ValueError:
        # A damaged route does not invalidate independent transcript evidence.
        target, sequence, intent = None, None, None
    return record_reply_text(root=root, **owner, transaction=db, observation_id=observation_id or uuid.uuid4().hex,
                             body_digest=text_digest(text), text=text, input_event_id=target,
                             registration_sequence=sequence, intent_at_delivery=intent, origin=origin)


def host_reply_recorded(*, transaction, platform, session_id, input_event_id):
    """Check for a committed host reply while holding the same writer lock as the adapter."""
    validate_identity(platform, session_id)
    return transaction.execute("""SELECT 1 FROM core_reply_origins WHERE platform=? AND session_id=?
            AND json_extract(origin_json,'$.observed_input_id')=? LIMIT 1""",
            (platform, session_id, input_event_id)).fetchone() is not None


def _link_host_reply(db, root, owner, *, link_key, prompt, turn_id, response_id, text, observation_id=None,
                     source_profile=None, trigger=None, input_event_id=None):
    """Return (address, inserted). A second final cannot replace an observed pair."""
    if not all(isinstance(s, str) and s.strip() for s in (link_key, prompt, turn_id, response_id, text)):
        return None, False
    staged = owner['platform'] == 'aside'
    if staged:
        if (not all(isinstance(s, str) and s.strip() for s in (source_profile, trigger, input_event_id))
                or link_key != 'host-profile:' + json.dumps([source_profile, turn_id, trigger])):
            raise ValueError('Incomplete or conflicting staged native input')
        rows = _keyed_inputs(db, **owner).get(link_key, ())
        if len(rows) != 1 or rows[0][0] != input_event_id or rows[0][2] != text_digest(prompt):
            raise ValueError('Staged native input changed')
    previous = db.execute("""SELECT o.reply_key, o.origin_json, t.body_digest FROM core_reply_origins o
        JOIN core_reply_texts t USING(platform,session_id,reply_key)
        WHERE o.platform=? AND o.session_id=? AND o.reply_event_id=?""",
        (owner['platform'], owner['session_id'], response_id)).fetchone()
    if previous:
        address, raw, digest = previous
        prior = json.loads(raw)
        if (prior.get('turn_id') == turn_id and prior.get('link_key') == link_key
                and prior.get('prompt_digest') == text_digest(prompt) and digest == text_digest(text)):
            return address, False
        return None, False
    if not staged:
        rows = _keyed_inputs(db, **owner).get(link_key, ())
    if len(rows) != 1 or rows[0][2] != text_digest(prompt):
        return None, False
    event = rows[0][0]
    if host_reply_recorded(transaction=db, input_event_id=event, **owner):
        return None, False
    origin = dict(kind='direct', status='host-turn', trigger='native-transcript', turn_id=turn_id, requests=[],
                  link_key=link_key, reply_event_id=response_id, observed_input_id=event,
                  prompt_digest=text_digest(prompt))
    if staged:
        origin.update(source_profile=source_profile, trigger=trigger, receipt_only=True)
    return _archive_host_reply(db, root, owner, event, origin, text, observation_id), True


def record_direct_stop(*, root, platform, session_id, observation_id, evidence, text):
    """Use a native parent chain for one Stop, preserving the original address on replay."""
    validate_identity(platform, session_id)
    owner = dict(platform=platform, session_id=session_id)
    with _transaction(root) as db:
        address, _ = _link_host_reply(db, root, owner, link_key=evidence['link_key'], prompt=evidence['prompt'],
            turn_id=evidence['turn_id'], response_id=evidence['reply_event_id'], text=text, observation_id=observation_id)
        return address


def record_host_reply(*, root, platform, session_id, transaction, **pair):
    """Bind an adapter's terminal reply to one previously observed native input."""
    validate_identity(platform, session_id)
    with _transaction(root, transaction) as db:
        _, inserted = _link_host_reply(db, root, dict(platform=platform, session_id=session_id), **pair)
        return inserted


def _require_host_profile(db, owner, source_profile):
    """Accept a legacy missing profile only when its exact staged input proves the profile."""
    keys = None
    for raw, in db.execute("""SELECT origin_json FROM core_reply_origins
            WHERE platform=? AND session_id=? AND json_extract(origin_json,'$.status')='host-turn'""",
            (owner['platform'], owner['session_id'])):
        prior = json.loads(raw)
        if prior.get('source_profile') == source_profile:
            continue
        if (owner['platform'] == 'aside' and prior.get('source_profile') is None
                and prior.get('trigger') == 'native-transcript'):
            link = prior.get('link_key')
            expected = 'host-profile:' + json.dumps([source_profile, prior.get('turn_id'), 'new-tab'])
            if link == expected:
                if keys is None:
                    keys = _keyed_inputs(db, **owner)
                rows = keys.get(link, ())
                if (len(rows) == 1 and rows[0][0] == prior.get('observed_input_id')
                        and rows[0][2] == prior.get('prompt_digest')):
                    continue
        raise ValueError('Conflicting or unknown native task profile')


def record_host_input(*, root, platform, session_id, source_profile, turn_id, trigger, prompt, transaction,
                      profile_watch=False, watch_scope=None, explicit_receipt=False):
    """Stage an open native task without re-activating an older input on polling."""
    validate_identity(platform, session_id)
    if not all(isinstance(s, str) and s.strip() for s in (source_profile, turn_id, trigger, prompt)):
        raise ValueError('Incomplete native input')
    owner = dict(platform=platform, session_id=session_id)
    with _transaction(root, transaction) as db:
        _require_host_profile(db, owner, source_profile)
        prefix = 'host-profile:'
        key = prefix + json.dumps([source_profile, turn_id, trigger])
        task = platform == 'aside' and trigger == 'tasks-page'
        receipt = task and explicit_receipt is True
        keys = _keyed_inputs(db, **owner)
        for previous in keys:
            if previous.startswith(prefix):
                profile, turn, _ = json.loads(previous[len(prefix):])
                if profile != source_profile:
                    raise ValueError('Conflicting native task profile')
                if turn == turn_id and key != previous:
                    raise ValueError('Conflicting native task trigger')
        if key in keys:
            rows = keys[key]
            if len(rows) != 1 or rows[0][2] != text_digest(prompt):
                raise ValueError('Conflicting native input')
            event = rows[0][0]
            if receipt and not db.execute("""SELECT 1 FROM intent_events WHERE platform=? AND session_id=?
                    AND json_extract(event_json,'$.input_event_id')=?
                    AND json_extract(event_json,'$.recording_path')='aside-receipt' LIMIT 1""",
                    (platform, session_id, event)).fetchone():
                # Grant only this already staged input, preserving its ID and the current input.
                _write_state_and_event(db, _stored_state(db, **owner), dict(
                    **owner, event='receipt-issued', recording_path='aside-receipt',
                    ts=utc_now(), input_event_id=event))
        else:
            if turn_id in keys:
                raise ValueError('Native turn already archived with a legacy key')
            observation = build_input_observation(**owner, raw_input=prompt)
            watched = task and profile_watch is True and not receipt
            if watched and watch_scope is not None:
                observation['watch_scope'] = watch_scope
            path = 'aside-receipt' if receipt else 'profile-watch' if watched else 'host-turn'
            record_turn(root=root, **owner, transaction=db, raw_input=prompt,
                        recording_path=path, observation=observation, link_key=key)
            event = observation['input_event_id']
        return dict(**owner, ledger_root=str(root), input_event_id=event, turn_id=turn_id)


def record_host_turn(*, root, platform, session_id, source_profile, turn_id, trigger, prompt, response_id, text,
                     transaction, profile_watch=False, watch_scope=None):
    """Store one completed host pair without inventing an intent or a model-declared answer target."""
    validate_identity(platform, session_id)
    if not all(isinstance(s, str) and s.strip() for s in (source_profile, turn_id, trigger, prompt, response_id, text)):
        raise ValueError('Incomplete native turn')
    owner = dict(platform=platform, session_id=session_id)
    with _transaction(root, transaction) as db:
        _require_host_profile(db, owner, source_profile)
        saved = db.execute("""SELECT reply_event_id,origin_json,reply_key FROM core_reply_origins
            WHERE platform=? AND session_id=? AND (reply_event_id=? OR json_extract(origin_json,'$.turn_id')=?)""",
            (platform, session_id, response_id, turn_id)).fetchall()
        if saved:
            final, raw, address = saved[0]
            old = json.loads(raw)
            if (len(saved) == 1 and final == response_id and old.get('turn_id') == turn_id
                    and old.get('trigger') == trigger and old.get('prompt_digest') == text_digest(prompt)
                    and read_reply_text(db, platform, session_id, address)['text'] == text):
                return False
            raise ValueError('Conflicting native turn or response ID')
        receipt = record_host_input(root=root, **owner, source_profile=source_profile, turn_id=turn_id,
                                    trigger=trigger, prompt=prompt, transaction=db, profile_watch=profile_watch,
                                    watch_scope=watch_scope)
        event = receipt['input_event_id']
        origin = dict(kind='direct', status='host-turn', trigger=trigger, turn_id=turn_id, requests=[],
                      source_profile=source_profile,
                      reply_event_id=response_id, observed_input_id=event, prompt_digest=text_digest(prompt))
        _archive_host_reply(db, root, owner, event, origin, text)
        return True


def reply_traces(*, root, platform, session_id, reply_key=None, include_parent=False):
    """Read archival evidence separately from the model's explicitly named answer targets."""
    validate_identity(platform, session_id)
    with _read_connection(root) as db:
        if db is None or not _has_table(db, 'core_reply_texts'):
            return []
        return _shared_module('reply_traces').read(db, platform, session_id, reply_key, include_parent,
            has_origins=_has_table(db, 'core_reply_origins'), read_reply=read_reply_text, read_inputs=_read_input_texts,
            keyed_inputs=_keyed_inputs, digest=json_digest)


def replies_for_input(*, root, platform, session_id, input_event_id):
    """Return addresses only. No inferred order or implicit choice of the last answer."""
    validate_identity(platform, session_id)
    with _read_connection(root) as db:
        if db is None or not _has_table(db, 'core_reply_links'):
            return []
        return [key for key, in db.execute("""SELECT reply_key FROM core_reply_links
            WHERE platform=? AND session_id=? AND input_event_id=?""", (platform, session_id, input_event_id))]


def read_reply_text(db, platform, session_id, key, *, include_text=True):
    """Look up one delivered reply. Metadata reads leave its text in SQLite."""
    if db is None or not _has_table(db, 'core_reply_texts'):
        raise ValueError('No reply recorded for this session')
    body = ',t.reply_text' if include_text else ''
    row = db.execute(f"""SELECT t.observation_id,t.body_digest,l.input_event_id,l.registration_sequence,l.intent_json{body}
        FROM core_reply_texts t LEFT JOIN core_reply_links l USING(platform,session_id,reply_key)
        WHERE t.platform=? AND t.session_id=? AND t.reply_key=?""", (platform, session_id, key)).fetchone()
    if not row:
        raise ValueError('No such reply in this session')
    observation, digest, event, sequence, raw_intent = row[:5]
    intent = json.loads(raw_intent) if raw_intent is not None else None
    if key != _reply_key(platform, session_id, observation, digest, event, sequence, intent):
        raise ValueError('Stored reply does not match its address')
    reply = dict(reply_key=key, body_digest=digest, input_event_id=event, registration_sequence=sequence,
                 intent_at_delivery=intent)
    if include_text:
        if text_digest(row[5]) != digest:
            raise ValueError('Stored reply text changed')
        reply['text'] = row[5]
    return reply


def consumer_snapshot(state_or_path: dict[str, Any] | Path) -> dict[str, Any]:
    """Return the response model's recorded interpretation, not authenticated human instructions.

    current_goal is the objective in the model's wording. non_goals and latest_scope
    do not establish each item's origin; Core code requires no per-item source.
    Only a decision entry's optional source claims who decided. active_decisions
    contains entries no later entry superseded, and decision_count counts those entries.
    The Conduct and consumer snapshots section of references/ledger-schema.md
    defines the projection's version and compatibility contract.
    """
    if isinstance(state_or_path, Path):
        # A single read preserves both semantics and their actual metadata.
        # Missing input metadata must not become a fabricated CAS anchor.
        if state_or_path.name == "intent-state.json":
            state = read_session_state(root=state_or_path.parents[2], platform=state_or_path.parent.parent.name,
                                       session_id=state_or_path.parent.name)
        else:
            try:
                state = json.loads(state_or_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
        if not isinstance(state, dict):
            state = {}
    else:
        state = state_or_path
    decisions = [item for item in state.get("decisions", []) if isinstance(item, dict)]
    active_decisions = [item for item in decisions if not item.get("superseded")]
    latest_scope = state.get("latest_scope")
    return {
        "schema_version": SCHEMA_VERSION,
        "platform": state.get("platform"),
        "session_id": state.get("session_id"),
        **{key: state.get(key) for key in ("ledger_revision", "latest_input_event_id",
            "latest_input_digest", "latest_input_char_count")},
        "answered_input_event_id": state.get("answered_input_event_id", ""),
        "pending_native_input_count": len(_pending_native_inputs(state)),
        "current_goal": state.get("current_goal", ""),
        "constraints": list(state.get("constraints", [])),
        "non_goals": list(state.get("non_goals", [])),
        "open_questions": list(state.get("open_questions", [])),
        "acceptance_criteria": list(state.get("acceptance_criteria", [])),
        "work_units": deepcopy(state.get("work_units", [])),
        "response_route": deepcopy(state.get("response_route")),
        "decision_count": len(active_decisions),
        "active_decisions": deepcopy(active_decisions),
        "latest_scope": deepcopy(latest_scope) if isinstance(latest_scope, dict) else {},
        "conduct_feedback": list(state.get("conduct_feedback", [])),
        "intake_status": state.get("intake_status", "pending"),
    }


class InputTextError(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _read_input_texts(connection, platform, session_id, event_sequences):
    """Check the text against its intake event. Only an ID-only lookup leaves the sequence unspecified."""
    if not event_sequences:
        return {}
    if connection is None or not _has_table(connection, 'core_input_texts'):
        return {key: dict(input_event_id=key, reason='input-text-unavailable') for key in event_sequences}
    rows = connection.execute('''SELECT requested.key, t.input_text, e.event_json FROM json_each(?) requested
        LEFT JOIN core_input_texts t ON t.platform=? AND t.session_id=? AND t.input_event_id=requested.key
        LEFT JOIN intent_events e ON e.platform=t.platform AND e.session_id=t.session_id AND e.sequence=t.event_sequence
            AND (requested.value IS NULL OR requested.value=t.event_sequence)''',
        (json.dumps(event_sequences), platform, session_id))
    result = {}
    for key, text, event in rows:
        if text is None:
            result[key] = dict(input_event_id=key, reason='input-text-unavailable')
        elif not isinstance(text, str) or event is None or not _observation_matches(
                json.loads(event), platform, session_id, key, text_digest(text), len(text), lineage_required=False):
            result[key] = dict(input_event_id=key, reason='input-text-mismatch')
        else:
            result[key] = dict(input_event_id=key, text=text)
    return result


def read_input_text(*, root, platform, session_id, input_event_id):
    """Read the named text and its original intake event in one snapshot."""
    validate_identity(platform, session_id)
    with _read_connection(root) as connection:
        item = _read_input_texts(connection, platform, session_id, {input_event_id: None})[input_event_id]
        if 'reason' in item:
            raise InputTextError(item['reason'])
        return dict(platform=platform, session_id=session_id, **item)


def _receipt_spans(ranges, positions):
    """Resolve endpoints in request order. Adjacent receipts can enclose an empty span."""
    spans = []
    for left, first, right, last in ranges:
        if left not in ('from', 'after') or right not in ('through', 'before'):
            raise InputTextError('invalid-input-range')
        start, end = positions[first], positions[last]
        if start > end or (start == end and (left != 'from' or right != 'through')):
            raise InputTextError('invalid-input-range')
        spans.append((start + (left == 'after'), end - (right == 'before')))
    return spans


def _merged_spans(spans):
    """Read overlapping spans once, without restoring endpoints excluded on both sides."""
    merged = []
    for start, end in sorted(spans):
        if start > end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


class _InputReceipt(NamedTuple):
    """A legacy input can arrive before Core records the event that identifies its text."""
    position: int
    input_event_id: str | None
    event_sequence: int | None
    ts: str | None = None
    input_char_count: int | None = None


def _check_receipt_ids(rows):
    """Check individual receipts before any lookup could collapse duplicate IDs."""
    seen = set()
    for row in rows:
        key = row[1]
        if not isinstance(key, str) or not key or key in seen:
            raise InputTextError('input-identity-unavailable')
        seen.add(key)


def _input_history(connection, platform, session_id, staged):
    """List receipt metadata. A pending legacy delivery has no input ID until Claude resolves it."""
    rows = connection.execute('''SELECT sequence, json_extract(event_json,'$.event_id'),
        json_extract(event_json,'$.staged_sequence'), json_extract(event_json,'$.ts'),
        json_extract(event_json,'$.input_char_count') FROM intent_events WHERE platform=? AND session_id=?
        AND json_extract(event_json,'$.event') IN (?,?,?) ORDER BY sequence''',
        (platform, session_id, *INPUT_EVENT_NAMES)).fetchall()
    _check_receipt_ids(rows)
    if not staged:
        return [_InputReceipt(seq, key, seq, ts, count) for seq, key, _, ts, count in rows]
    positions = _receipt_positions(connection, platform, session_id, [row[:3] for row in rows], staged)
    receipts = [_InputReceipt(positions[key], key, seq, ts, count) for seq, key, _, ts, count in rows]
    state = _session_header(connection, platform, session_id, fields=('pending_native_inputs',))
    for entry in _pending_native_inputs(state):
        if 'input_event_id' not in entry:
            sequence = staged.get(entry['transport_observation_id'])
            if sequence is None:
                raise InputTextError('input-identity-unavailable')
            receipts.append(_InputReceipt(sequence, None, None, entry.get('observed_at'), entry['input_char_count']))
    receipts.sort(key=lambda receipt: receipt.position)
    return receipts


def _range_receipts(connection, platform, session_id, ranges):
    """Read only the requested sequence intervals when every input was recorded on receipt."""
    keys = {key for _, first, _, last in ranges for key in (first, last)}
    staged = _legacy_stages(connection, platform, session_id)
    if staged:
        history = _input_history(connection, platform, session_id, staged)
        positions = {r.input_event_id: r.position for r in history if r.input_event_id in keys}
        if positions.keys() != keys:
            raise InputTextError('input-boundary-unavailable')
        spans = _receipt_spans(ranges, positions)
        sequences = [r.position for r in history]
        receipts = [r for lo, hi in _merged_spans(spans)
                    for r in history[bisect_left(sequences, lo):bisect_right(sequences, hi)]]
        return spans, receipts

    # Look up just the endpoints by ID. Ordering events here would scan the entire session.
    boundaries = connection.execute('''SELECT b.value, e.sequence FROM json_each(?) b CROSS JOIN intent_events e
        WHERE e.platform=? AND e.session_id=? AND json_extract(e.event_json,'$.event_id')=b.value
        AND json_extract(e.event_json,'$.event') IN (?,?,?)''',
        (json.dumps(list(keys)), platform, session_id, *INPUT_EVENT_NAMES)).fetchall()
    positions = dict(boundaries)
    if len(positions) != len(boundaries) or positions.keys() != keys:
        raise InputTextError('input-boundary-unavailable')
    spans = _receipt_spans(ranges, positions)
    receipts = connection.execute('''SELECT e.sequence, json_extract(e.event_json,'$.event_id') FROM json_each(?) span
        CROSS JOIN intent_events e WHERE e.platform=? AND e.session_id=?
        AND e.sequence BETWEEN json_extract(span.value,'$[0]') AND json_extract(span.value,'$[1]')
        AND json_extract(e.event_json,'$.event') IN (?,?,?) ORDER BY e.sequence''',
        (json.dumps(_merged_spans(spans)), platform, session_id, *INPUT_EVENT_NAMES)).fetchall()
    _check_receipt_ids(receipts)
    return spans, [_InputReceipt(seq, key, seq) for seq, key in receipts]


def _read_input_ranges(connection, platform, session_id, ranges):
    """Keep each passage's place relative to the known inputs without repeating its text."""
    if connection is None:
        raise InputTextError('input-boundary-unavailable')
    spans, receipts = _range_receipts(connection, platform, session_id, ranges)
    sequences = [r.position for r in receipts]
    slices = [[bisect_left(sequences, lo), bisect_right(sequences, hi)] for lo, hi in spans]
    events = {r.input_event_id: r.event_sequence for r in receipts if r.input_event_id is not None}
    texts = _read_input_texts(connection, platform, session_id, events)
    inputs = [texts[r.input_event_id] if r.input_event_id is not None
              else dict(input_event_id=None, reason='input-identity-pending') for r in receipts]
    return dict(platform=platform, session_id=session_id, input_count=len(inputs), input_slices=slices, inputs=inputs)


def list_input_records(*, root, platform, session_id=None):
    """Return session summaries or one session's input references. Neither query reads message bodies."""
    if session_id is None:
        if not _shared_module('session_identity').is_exact(platform):
            raise ValueError('invalid ledger platform')
        with _read_connection(root) as connection:
            rows = [] if connection is None else connection.execute('''SELECT session_id,
                json_extract(state_json, '$.routing_summary') FROM sessions WHERE platform=? ORDER BY session_id''',
                (platform,))
            return dict(platform=platform, sessions=[dict(session_id=key, routing_summary=summary) for key, summary in rows])
    validate_identity(platform, session_id)
    result = dict(platform=platform, session_id=session_id, input_count=0, inputs=[])
    with _read_connection(root) as connection:
        if connection is None:
            return result
        owner = platform, session_id
        summaries = {}
        if _has_table(connection, 'core_input_summaries'):
            summaries = dict(connection.execute('''SELECT json_extract(e.event_json, '$.input_event_id'), m.summary
                FROM core_input_summaries m JOIN intent_events e ON e.platform=m.platform AND e.session_id=m.session_id
                AND e.sequence=m.event_sequence WHERE m.platform=? AND m.session_id=? ORDER BY m.event_sequence''', owner))
        receipts = _input_history(connection, *owner, _legacy_stages(connection, *owner))
        for receipt in receipts:
            key = receipt.input_event_id
            item = dict(input_event_id=key, ts=receipt.ts, input_char_count=receipt.input_char_count,
                        summary=summaries.get(key))
            if key is None:
                item['reason'] = 'input-identity-pending'
            result['inputs'].append(item)
        result['input_count'] = len(receipts)
    return result


_INTENT_POINTERS = {
    "goal": "/current_goal", "boundary": "/latest_scope", "constraints": "/constraints",
    "decisions": "/decisions", "route": "/response_route",
}


def intent_reference(state, unnamed=()):
    """References to the response model's recorded objective, scope and decisions, not grants of authority.

    input_event_id is the latest intake. answered_input_event_id is the last input the model named.
    The CLI supplies the IDs after the furthest named receipt in unnamed_input_event_ids.
    """
    return {
        "schema_version": "session-intent-reference.v1",
        "input_event_id": state.get("latest_input_event_id", ""),
        "answered_input_event_id": state.get("answered_input_event_id", ""),
        "unnamed_input_event_ids": list(unnamed),
        "ledger_revision": state.get("ledger_revision", 0),
        "keywords": list(state.get("routing_keywords", [])),
        "summary": state.get("routing_summary", ""),
        "keywords_input_event_id": state.get("keywords_input_event_id", ""),
        "references": dict(_INTENT_POINTERS),
    }


def _intent_projection(connection, platform, session_id, pointer):
    """Project a reference or a field advertised by that reference. Other reads use the full state reader."""
    validate_identity(platform, session_id)
    fields = ("answered_input_event_id", "non_input_revision", "routing_keywords",
              "routing_summary", "keywords_input_event_id")
    if pointer:
        path = pointer.split("/", 2)
        if len(path) < 2 or f"/{path[1]}" not in _INTENT_POINTERS.values():
            return None
        fields = ("non_input_revision", path[1])
    state = _session_header(connection, platform, session_id, fields=fields)
    if state and "response_route" in fields and _check_database(connection) == STORAGE_SCHEMA_VERSION:
        _expand_route(connection, state)
    return state


def state_detail(state, pointer):
    """Return the pointed-to value alongside the session's latest intake ID and ledger revision."""
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("A non-root JSON pointer is required")
    value = state
    for part in pointer[1:].split("/"):
        if re.search(r"~(?![01])", part):
            raise ValueError("Invalid JSON pointer escape")
        key = part.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(value, list):
                if not key.isdigit() or str(int(key)) != key:
                    raise ValueError("Invalid list index")
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise ValueError("Pointer does not address a stored item")
        except (KeyError, IndexError) as exc:
            raise ValueError("State detail is unavailable") from exc
    return dict(input_event_id=state.get("latest_input_event_id", ""),
                ledger_revision=state.get("ledger_revision", 0), pointer=pointer, value=deepcopy(value))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Update or read a session intent ledger.")
    parser.add_argument("--root", help="ledger root")
    parser.add_argument("--platform", default="codex", help="agent platform")
    parser.add_argument("--session-id", default="", help="session identifier; required for writes without a bound host session")
    parser.add_argument("--delta-json", default=None,
                        help="update the interpretation. With --expected-input-event-id, return the ID and revision")
    parser.add_argument("--expected-input-event-id", default=None,
                        help="ID of the input this write answers, required after intake")
    parser.add_argument("--expected-revision", type=int, default=None,
                        help="ledger_revision used to decide the update or subsequent work selection")
    parser.add_argument("--snapshot", action="store_true",
                        help="show this update's snapshot or, without an update, the current snapshot")
    parser.add_argument("--read-state", action="store_true", help="read references to the response model's interpreted-as record, or one detail with --pointer")
    parser.add_argument("--read-intent", action="store_true", help="read routing keywords and detail references only")
    history = parser.add_mutually_exclusive_group()
    history.add_argument("--list-inputs", action="store_true", help="list session summaries or one session's input IDs and summaries")
    history.add_argument("--read-input", metavar="INPUT_EVENT_ID", help="read the named input in --session-id")
    history.add_argument("--read-input-range", nargs=4, action="append",
                         metavar=("from|after", "FIRST", "through|before", "LAST"),
                         help="read inputs in receipt order in --session-id; repeat for separate ranges")
    parser.add_argument("--pointer", help="select one JSON pointer from --read-state")
    parser.add_argument("--read-events", action="store_true", help="read ordered authoritative audit events")
    parser.add_argument("--migrate", action="store_true", help="atomically import the JSON session identified by --platform and --session-id")
    parser.add_argument("--export-to", help="write a portable projection to a separate root")
    parser.add_argument("--list-native-failures", action="store_true",
                        help="list this platform's sessions with a recorded native intake failure")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    history = args.list_inputs or args.read_input is not None or args.read_input_range is not None
    if history and (args.delta_json is not None or args.migrate or args.snapshot or args.read_intent or args.read_state
                    or args.read_events or args.export_to is not None or args.list_native_failures or args.pointer is not None
                    or args.expected_revision is not None or args.expected_input_event_id is not None):
        parser.error("input history takes only --root, --platform and --session-id")
    if args.read_input is not None and not args.session_id:
        parser.error("--read-input requires --session-id")
    if args.read_input_range and not args.session_id:
        parser.error("--read-input-range requires --session-id")
    delta = None
    if args.delta_json:
        delta = json.loads(args.delta_json)
        if not isinstance(delta, dict):
            raise SystemExit("--delta-json must decode to an object")
    try:
        root = default_root() if args.root is None else Path(args.root)
        if history:
            if args.list_inputs:
                result = list_input_records(root=root, platform=args.platform, session_id=args.session_id or None)
            elif args.read_input_range:
                validate_identity(args.platform, args.session_id)
                with _read_connection(root) as connection:
                    result = _read_input_ranges(connection, args.platform, args.session_id, args.read_input_range)
            else:
                result = read_input_text(root=root, platform=args.platform, session_id=args.session_id,
                                         input_event_id=args.read_input)
            print(json.dumps(result, ensure_ascii=False))
            return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        if history:
            print(json.dumps(dict(status="unavailable", reason=getattr(exc, "reason", "ledger-unavailable"), detail=str(exc))))
            return 1
        raise SystemExit(str(exc)) from None
    if args.list_native_failures:
        if (delta is not None or args.migrate or args.session_id or args.snapshot
                or args.read_intent or args.read_state or args.read_events or args.export_to):
            raise SystemExit("a native intake listing is one root-wide read; it takes no session, other read or mutation flag")
        print(json.dumps(list_native_intake_failures(root, args.platform), ensure_ascii=False))
        return 0
    read_only = (args.snapshot or args.read_intent or args.read_state or args.read_events or args.export_to) and delta is None and not args.migrate
    if args.pointer and not args.read_state:
        raise SystemExit("--pointer requires --read-state")
    if (args.read_intent or args.read_state or args.read_events or args.export_to) and not read_only:
        raise SystemExit("read/export flags cannot be combined with mutations")
    # A platform-wide pointer can move while two sessions are active. Native
    # identity binds CLI mutations; an explicit historical snapshot remains a
    # supported read-only operation. Keep the library's explicit-session API
    # independent of the environment for adapters and offline processing.
    bound_session = _shared_module("session_identity").host_bound_session(args.platform, os.environ)
    explicit_session = args.session_id
    if not read_only:
        try:
            if bound_session:
                validate_identity(args.platform, bound_session)
            if explicit_session:
                validate_identity(args.platform, explicit_session)
        except ValueError as exc:
            raise SystemExit(str(exc) + ". No ledger was written.") from None
        if bound_session and explicit_session and explicit_session != bound_session:
            raise SystemExit(
                "session identity mismatch: --session-id does not match the bound host session; "
                "use the session ID in the current session receipt. No ledger was written. "
                "Do not unset or replace host identity to bypass this check."
            )
        if not bound_session and not explicit_session:
            raise SystemExit(
                "--session-id is required for writes without a bound host session. "
                "Use the current session receipt or select a standalone session with --platform and --session-id; "
                "current-session.json is a shared discovery hint, not a write identity. "
                "No ledger was written."
            )
    session_id = resolve_session_id(
        root=root,
        platform=args.platform,
        explicit=explicit_session or bound_session,
        for_write=not read_only,
    )
    if read_only:
        try:
            coordinates = dict(root=root, platform=args.platform, session_id=session_id)
            if args.export_to:
                result = {key: str(value) for key, value in export_session(**coordinates, destination=Path(args.export_to)).items()}
            elif args.read_events:
                result = read_session_events(**coordinates)
            else:
                with _read_connection(root) as connection:
                    result = None if args.snapshot else _intent_projection(
                        connection, args.platform, session_id, args.pointer)
                    if result is None:
                        result = read_session_state(**coordinates, transaction=connection)
                    # Without a ledger database or a state, no input is recorded and no revision is current.
                    found = connection is not None and bool(result)
                    if args.expected_input_event_id is not None and not (
                            found and _recorded_observations(connection, result, {args.expected_input_event_id})):
                        raise ValueError("State input is not recorded in this session; name the input_event_id or answered_input_event_id that --read-intent returns")
                    if args.expected_revision is not None and not (
                            found and _expected_revision_in_range(connection, result, args.expected_revision)):
                        raise ValueError("State revision changed; read the reference to the response model's interpreted-as record again")
                    if args.pointer:
                        result = state_detail(result, args.pointer)
                    elif args.snapshot:
                        result = consumer_snapshot(result)
                    else:
                        result = intent_reference(result, unnamed_input_event_ids(connection, result) if found else [])
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.migrate:
        try:
            state = migrate_session(root=root, platform=args.platform, session_id=session_id)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    try:
        _, state = _write_turn(
            root=root,
            platform=args.platform,
            session_id=session_id,
            intent_delta=delta,
            recording_path="cli",
            expected_input_event_id=args.expected_input_event_id,
            expected_revision=args.expected_revision,
        )
    except (ValueError, TimeoutError, RuntimeError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from None
    if args.snapshot:
        result = consumer_snapshot(state)
    else:
        result = session_coordinates(root, args.platform, session_id)
        if delta is not None and args.expected_input_event_id is not None:
            result.update(answered_input_event_id=state["answered_input_event_id"],
                          ledger_revision=state["ledger_revision"])
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
