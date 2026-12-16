"""Core response projection tests. Dependencies: Python 3.11+ standard library."""

from __future__ import annotations

import json
import os
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "session-intent-analyzer" / "scripts"))
import session_intent_ledger as ledger
import response_route


def create_v1_database(root):
    """Use the deployed DB format for fixtures that directly edit legacy JSON projections."""
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(ledger.storage_database_path(root))) as connection:
        connection.execute("PRAGMA user_version = 1")


class ResponseRouteTests(unittest.TestCase):
    def test_moved_registry_flags_require_the_registration_that_set_them(self):
        self.event = self.setup_owned()
        self.record(self.candidate(units=("first", "second")))
        original = self.root.parent / "original"
        ledger.snapshot_roots(self.root, self.root.parent / "absent", original, writers_stopped=True)
        route = self.candidate(units=("first", "second"), selected=("first",))
        route["selected_work_unit_ids"] = ["first"]
        route["work_units"][1]["selectable"] = False
        self.record(route)
        ledger.verify_moved_source(original, self.root)
        with ledger.storage_transaction(self.root) as db:
            db.execute("UPDATE work_unit_revisions SET selectable=0 WHERE work_unit_id='first'")
        with self.assertRaisesRegex(ValueError, "work_unit_revisions"):
            ledger.verify_moved_source(original, self.root)

    def test_moved_legacy_criteria_require_the_original_extra_fields_after_binding(self):
        before = self.legacy_registered()
        original = self.root.parent / "original"
        ledger.snapshot_roots(self.root, self.root.parent / "absent", original, writers_stopped=True)
        self.bind_legacy(before)
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
            "acceptance_criteria": [dict(id="extra", summary="updated", source="user-said")]})
        ledger.verify_moved_source(original, self.root)
        with ledger.storage_transaction(self.root) as db:
            db.execute("UPDATE current_criteria SET legacy_fields_json=NULL WHERE criterion_id='AC1'")
        with self.assertRaisesRegex(ValueError, "current_criteria"):
            ledger.verify_moved_source(original, self.root)

    def test_export_import_finds_only_a_uniquely_authenticated_registration(self):
        self.event = self.setup_owned()
        first = self.record()["registration_sequence"]
        for attempt in range(2):
            if attempt:
                self.record()
            destination = self.root.parent / str(attempt)
            coords = dict(self.coords, root=destination)
            ledger.export_session(**self.coords, destination=destination)
            ledger.migrate_session(**coords)
            history = ledger.read_response_route_at(**coords, registration_sequence=first)
            self.assertEqual(history["digest_verification"], "verified")
            latest = ledger.read_response_route(**coords)
            self.assertEqual(latest["status"], "stale")
            self.assertEqual(latest["registration_sequence"], None if attempt else first)

    def test_unrelated_write_preserves_distinct_imported_local_ids_and_proof_fields(self):
        state = ledger.default_state("codex", "current")
        rows = [dict(id=identifier, summary=identifier, source="user-explicit", admitted=True, status="met")
                for identifier in ("legacy condition", "legacy-condition")]
        rows.append(dict(id="no-description", summary="", source="user-explicit", status="unmet"))
        state["acceptance_criteria"] = rows
        ledger.write_json(ledger.session_paths(self.root, "codex", "current")["state"], state)
        ledger.migrate_session(**self.coords)
        event = self.intake()
        ledger.record_turn(**self.coords, expected_input_event_id=event,
                           intent_delta={"acceptance_criteria": [self.criterion()]})
        self.assertEqual(ledger.read_session_state(**self.coords)["acceptance_criteria"], [*rows, self.criterion()])
        ledger.record_turn(**self.coords, expected_input_event_id=event, intent_delta={
            "acceptance_criteria": [dict(id="no-description", summary="Now specified", source="interpreted-as")]})
        updated = ledger.read_session_state(**self.coords)["acceptance_criteria"]
        self.assertEqual(updated[:2], rows[:2])
        self.assertEqual(updated[2], dict(id="no-description", summary="Now specified", source="interpreted-as",
                                          selectable=True))
        for position, original in enumerate(rows[:2]):
            change = dict(id=original["id"], summary="updated " + original["id"], source="user-said")
            ledger.record_turn(**self.coords, expected_input_event_id=event, intent_delta={"acceptance_criteria": [change]})
            updated[position] = dict(change, selectable=True)
            self.assertEqual(ledger.read_session_state(**self.coords)["acceptance_criteria"], updated)
        before = ledger.read_session_events(**self.coords)
        with self.assertRaisesRegex(ValueError, "criterion ID"):
            ledger.record_turn(**self.coords, expected_input_event_id=event, intent_delta={
                "acceptance_criteria": [dict(change, id="legacy/condition")]})
        self.assertEqual(ledger.read_session_state(**self.coords)["acceptance_criteria"], updated)
        self.assertEqual(ledger.read_session_events(**self.coords), before)

    def test_explicit_new_id_is_exact_or_rejects_the_whole_turn(self):
        event = self.intake()
        def write(rows):
            return ledger.record_turn(**self.coords, expected_input_event_id=event,
                                      intent_delta={"acceptance_criteria": rows})
        write([dict(id="Check_1.A", summary="named"), dict(summary="Generated from text")])
        rows = ledger.read_session_state(**self.coords)["acceptance_criteria"]
        self.assertEqual([row["id"] for row in rows], ["Check_1.A", "generated-from-text"])
        history = ledger.read_session_events(**self.coords)
        for invalid in ("a/b", " a ", "x" * 121, "", None, 7, [], {}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "criterion ID"):
                write([dict(id="would-be-added", summary="first"), dict(id=invalid, summary="new condition")])
        self.assertEqual(ledger.read_session_state(**self.coords)["acceptance_criteria"], rows)
        self.assertEqual(ledger.read_session_events(**self.coords), history)

    def test_damaged_latest_reference_is_distinct_from_a_callers_unknown_sequence(self):
        self.event = self.setup_owned()
        self.record()
        for seq, expected in ((9999, "registration-not-found"), (1, "not-registration")):
            with self.subTest(seq=seq), ledger.storage_transaction(self.root) as tx:
                tx.execute("UPDATE sessions SET state_json=json_set(state_json,'$.response_route.registration_sequence',?)",
                           (seq,))
                with self.assertRaises(ValueError) as explicit:
                    self.api.read_response_route_at(**self.coords, registration_sequence=seq, transaction=tx)
                self.assertEqual(explicit.exception.code, expected)
                with self.assertRaises(ValueError) as latest:
                    self.api.read_response_route(**self.coords, transaction=tx)
                self.assertEqual(latest.exception.code, "route-schema")

    def test_unversioned_database_with_existing_sessions_preserves_its_original_rows(self):
        create_v1_database(self.root)
        self.setup_owned()
        with closing(sqlite3.connect(ledger.storage_database_path(self.root))) as connection:
            connection.execute("PRAGMA user_version=0")
            before = list(connection.iterdump())
        with self.assertRaisesRegex(ValueError, "unversioned"):
            self.intake("later")
        with closing(sqlite3.connect(ledger.storage_database_path(self.root))) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (0,))
            self.assertEqual(list(connection.iterdump()), before)

    def test_first_read_of_a_legacy_route_follows_latest_until_a_response_names_an_input(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            state = ledger.read_session_state(**self.coords, transaction=tx)
            for field in ('answered_input_event_id', 'stop_input_sequence', 'non_input_revision'):
                state.pop(field, None)
            state.update(canonical_input_event_id=self.event, current_context_input_event_id='old-sdk')
            tx.execute("UPDATE sessions SET state_json=?", (json.dumps(state),))
        self.assertEqual(ledger.read_response_route(**self.coords)['status'], 'ready')
        next_input = self.intake('New hook input')
        self.assertEqual(ledger.read_response_route(**self.coords)['status'], 'stale')
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={'current_goal':'First response'})
        state = ledger.read_session_state(**self.coords)
        self.assertEqual((state['latest_input_event_id'], state['answered_input_event_id']), (next_input, self.event))
        self.assertEqual(ledger.read_response_route(**self.coords)['status'], 'ready')

    def test_claude_route_and_context_judgments_use_the_snapshot_while_next_input_waits(self):
        import test_claude_context_intake as intake
        import response_context_use
        import source_lookup
        f = intake.ClaudeContextIntakeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        first, candidate, _ = f.setup_human_authority()
        source = Path(f.fixture.tmp.name) / 'evidence.json'
        source.write_text(json.dumps({'needed': 'Compared source.'}))
        observation = source_lookup.lookup(source, pointer='/needed')
        f.append(f.row('assistant', [dict(type='tool_use', id='lookup', name='Bash', input={'command':'observe'})]))
        receipt = response_context_use.record_use(f.source, first, observation, purpose='Compare prior source')
        f.append(f.row('user', [dict(type='tool_result', tool_use_id='lookup',
                                      content=json.dumps(dict(observation, use_reference=receipt['reference'])))]))
        snapshot = ledger.read_session_state(**f.coords)
        text = 'Look at the next source'
        second = intake.stage_input(f.coords, f.log, text, 'second-prompt')
        pending = ledger.read_session_state(**f.coords)
        self.assertEqual(pending['pending_native_inputs'][0]['input_event_id'], second['input_event_id'])
        self.assertEqual(pending['latest_input_event_id'], second['input_event_id'])
        self.assertEqual(snapshot['latest_input_event_id'], first)
        ledger.record_turn(**f.coords, expected_input_event_id=first, expected_revision=snapshot['ledger_revision'],
                           intent_delta={'current_goal': 'Compare sources'})
        judgment = dict(use_reference=receipt['reference'], disposition='keep', summary='Needed comparison',
                        next_need='Check the exact wording')
        result = subprocess.run([sys.executable, '-B', str(ROOT / '_shared' / 'response_route.py'),
            '--root', str(f.fixture.root), '--platform', 'claude', '--session-id', 'current',
            '--expected-input-event-id', first, '--candidate-json', json.dumps(candidate), '--boundary-ref', 'boundary-1',
            '--expected-revision', str(ledger.read_session_state(**f.coords)['ledger_revision']),
            '--context-selection-json', json.dumps([dict(f.choice, disposition='omit')]),
            '--context-use-judgments-json', json.dumps([judgment])], env=dict(os.environ, **f.source),
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        route = json.loads(result.stdout)
        self.assertEqual((route['status'], route['input_event_id']), ('ready', first))
        with ledger._read_connection(f.fixture.root) as connection:
            for table, reference in (('core_context_dispositions', route['context_disposition']['reference']),
                                    ('core_response_use_judgments', route['context_use_judgments']['references'][0])):
                saved = json.loads(connection.execute(
                    f'SELECT payload_json FROM {table} WHERE reference=?', (reference,)).fetchone()[0])
                self.assertEqual((saved['input_binding']['input_event_id'], saved['native_input_record']), (first, 4))
        self.assertEqual(f.select().state, 'preserved')
        prompt = f.row('user', text, promptId='second-prompt', origin={'kind':'human'}, turnOrigin='human')
        f.append(prompt)
        f.append(intake.input_id_row(prompt, second))
        self.assertFalse(ledger.reconcile_native_inputs(**f.coords)['pending_native_inputs'])
        self.assertEqual(ledger.read_response_route(**f.coords)['status'], 'ready')
        selection = f.select()
        self.assertEqual((selection.state, selection.reason), ('selected', 'server-context-omit-requested'))
        self.assertEqual([value['tool_use_id'] for value in selection.observations], ['read-existing'])

    def test_obsolete_sdk_context_id_cannot_invalidate_the_answered_input_route(self):
        self.event = self.setup_owned()
        self.record()
        state = ledger.read_session_state(**self.coords)
        state.update(canonical_input_event_id=self.event, current_context_input_event_id='legacy-context')
        route, withdrawn = response_route.assess_stored_response_route(state, self.event)
        self.assertEqual((route['status'], route['current_input_event_id'], withdrawn), ('ready', self.event, None))

    def test_selected_context_does_not_read_a_missing_or_null_pending_input_list(self):
        self.event = self.setup_owned()
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            tx.execute("UPDATE sessions SET state_json=json_remove(state_json,'$.pending_native_inputs')")
            state, route = ledger.read_response_context(**self.coords, transaction=tx)
            self.assertNotIn("current_goal", state)
            self.assertNotIn("pending_native_inputs", state)
            self.assertEqual(route["status"], "ready")
            tx.execute("UPDATE sessions SET state_json=json_set(state_json,'$.pending_native_inputs',NULL)")
            state, route = ledger.read_response_context(**self.coords, transaction=tx)
            self.assertNotIn("pending_native_inputs", state)
            self.assertEqual(route["status"], "ready")
            self.assertEqual(ledger.read_response_route(**self.coords, transaction=tx)["status"], "ready")

    def cli_env(self):
        return {"PATH": str(Path(sys.executable).parent), "CODEX_THREAD_ID": "current",
                "GHOST_ALICE_GHOST_ROOT": str(Path(self.tmp.name) / "ghost")}

    def test_registration_rejects_omission_even_for_an_empty_selection(self):
        self.event = self.setup_owned()
        before = ledger.read_session_state(**self.coords)
        for schema in ("response-route.v1", "response-route.v2"):
            candidate = self.candidate(units=())
            candidate["schema_version"] = schema
            del candidate["declared_remaining_work"]
            with self.subTest(schema=schema), self.assertRaisesRegex(self.api.RouteSchemaError, "declared_remaining_work"):
                self.record(candidate)
            self.assertEqual(ledger.read_session_state(**self.coords), before)

    def test_cli_rejects_an_omission_without_switching_the_answered_input(self):
        self.event = self.setup_owned()
        current = self.record()
        other = self.intake("Another request.")
        before = ledger.read_session_state(**self.coords)
        candidate = self.candidate()
        del candidate["declared_remaining_work"]
        cli = [sys.executable, "-B", str(ROOT / "_shared/response_route.py"), "--root", str(self.root),
               "--platform", "codex", "--session-id", "current", "--boundary-ref", "boundary-1",
               "--expected-input-event-id", other, "--expected-revision", str(before["ledger_revision"]), "--candidate-json"]
        failed = subprocess.run([*cli, json.dumps(candidate)], capture_output=True, text=True, env=self.cli_env())
        self.assertEqual(failed.returncode, 1, failed.stdout)
        error = json.loads(failed.stderr)
        self.assertEqual(error["error"], "route-schema")
        self.assertIn("declared_remaining_work", error["message"])
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.assertEqual(ledger.read_response_route(**self.coords)["registration_sequence"], current["registration_sequence"])
        candidate["declared_remaining_work"] = self.candidate()["declared_remaining_work"]
        accepted = subprocess.run([*cli, json.dumps(candidate)], capture_output=True, text=True, env=self.cli_env(), check=True)
        receipt = json.loads(accepted.stdout)
        self.assertEqual(receipt["declared_remaining_work"]["items"], [])
        self.assertEqual(receipt["ledger_revision"], self.revision())
        self.assertEqual(ledger.read_response_route(**self.coords)["input_event_id"], other)

    def test_cli_rejects_a_late_route_after_another_input_is_selected(self):
        self.event = self.setup_owned()
        first = self.record()
        snapshot = ledger.read_session_state(**self.coords)
        second = self.intake("Next request")
        command = [sys.executable, "-B", str(ROOT / "_shared/response_route.py"), "--root", str(self.root),
                   "--platform", "codex", "--session-id", "current", "--boundary-ref", "boundary-1",
                   "--candidate-json", json.dumps(self.candidate())]

        def submit(event, *args):
            return subprocess.run([*command, "--expected-input-event-id", event, *args],
                                  capture_output=True, text=True, env=self.cli_env())

        # Hook intake alone leaves the model's revision current.
        guard = ["--expected-revision", str(snapshot["ledger_revision"])]
        current = submit(second, *guard)
        self.assertEqual(current.returncode, 0, current.stderr)
        before = ledger.read_session_state(**self.coords)
        self.assertEqual(before["answered_input_event_id"], second)
        events = ledger.read_session_events(**self.coords)
        for args in ([], guard):
            late = submit(self.event, *args)
            self.assertEqual(late.returncode, 1, late.stdout)
            self.assertEqual(json.loads(late.stderr)["error"], "route-binding")
            self.assertEqual(ledger.read_session_state(**self.coords), before)
            self.assertEqual(ledger.read_session_events(**self.coords), events)
        history = ledger.read_response_route_at(**self.coords, registration_sequence=first["registration_sequence"])
        self.assertEqual(history["input_event_id"], self.event)
        self.assertEqual(history["digest_verification"], "verified")

    def test_competing_writers_commit_only_one_selection_from_the_same_revision(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        self.event = self.setup_owned()
        self.record()
        before = ledger.read_session_state(**self.coords)
        count = len(ledger.read_session_events(**self.coords))
        start = Barrier(2)

        def register(unit):
            candidate = self.candidate(units=(unit,))
            start.wait(timeout=10)
            try:
                self.api.record_response_route(**self.coords, expected_input_event_id=self.event,
                    candidate=candidate, boundary_ref="boundary-1", expected_revision=before["ledger_revision"])
            except self.api.RouteBindingError as error:
                self.assertIn("stale ledger revision", str(error))
                return None
            return unit

        with ThreadPoolExecutor(2) as pool:
            winners = [unit for unit in pool.map(register, ("first", "second")) if unit]
        self.assertEqual(len(winners), 1)
        after = ledger.read_session_state(**self.coords)
        self.assertEqual(after["response_route"]["selected_work_unit_ids"], winners)
        self.assertEqual(after["ledger_revision"], before["ledger_revision"] + 1)
        self.assertEqual(len(ledger.read_session_events(**self.coords)), count + 1)

    def test_route_replacement_checks_the_revision_even_for_legacy_storage(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        snapshot = ledger.read_session_state(**self.coords)
        ledger.record_turn(**self.coords, expected_input_event_id=self.event,
                           intent_delta={"current_goal": "Reassess the remaining work"})
        before = ledger.read_session_state(**self.coords)
        request = dict(**self.coords, expected_input_event_id=self.event, candidate=self.candidate(),
                       boundary_ref="boundary-1")
        for invalid in (None, True, -1, snapshot["ledger_revision"], before["ledger_revision"] + 1,
                        float(before["ledger_revision"]), str(before["ledger_revision"])):
            with self.subTest(revision=invalid), self.assertRaises(self.api.RouteBindingError):
                self.api.record_response_route(**request, expected_revision=invalid)
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.api.record_response_route(**request, expected_revision=before["ledger_revision"])
        self.assertIsNone(ledger.read_response_route(**self.coords)["registration_sequence"])
        with self.assertRaisesRegex(self.api.RouteBindingError, "stale ledger revision"):
            self.api.record_response_route(**request, expected_revision=before["ledger_revision"])

    def test_cli_reads_each_registration_and_the_latest_stays_current_after_withdrawal_and_new_input(self):
        self.event = self.setup_owned()
        cli = [sys.executable, "-B", str(ROOT / "_shared/response_route.py"), "--root", str(self.root),
               "--platform", "codex", "--session-id", "current"]

        def call(*args, ok=True):
            result = subprocess.run([*cli, *args], capture_output=True, text=True,
                                    env=self.cli_env())
            self.assertEqual(result.returncode == 0, ok, result.stderr or result.stdout)
            return json.loads(result.stdout if ok else result.stderr)

        numbers = []
        for unit in ("first", "second"):
            result = call("--candidate-json", json.dumps(self.candidate(units=(unit,))),
                          "--expected-revision", str(self.revision()),
                          "--boundary-ref", "boundary-1", "--expected-input-event-id", self.event)
            self.assertIn("registration_sequence", result)
            numbers.append(result["registration_sequence"])
        self.assertGreater(numbers[1], numbers[0])
        self.assertEqual(call("--read")["registration_sequence"], numbers[1])
        ledger.record_turn(**self.coords, expected_input_event_id=self.event,
                           intent_delta={"acceptance_criteria": [self.criterion(selectable=False)]})
        self.intake("next input")
        before = ledger.read_session_events(**self.coords)
        for sequence, unit in zip(numbers, ("first", "second")):
            historical = call("--read", "--registration-sequence", str(sequence))
            self.assertEqual(historical["input_event_id"], self.event)
            self.assertEqual(historical["selected_criteria"][0]["summary"], "verify " + unit)
            self.assertNotIn("status", historical)
        current = call("--read")
        self.assertEqual(current["status"], "ready")
        self.assertEqual(current["registration_sequence"], numbers[1])
        for number in ("0", "-1", "1", "9999"):
            self.assertIn("error", call("--read", "--registration-sequence", number, ok=False))
        self.assertEqual(ledger.read_session_events(**self.coords), before)

    def test_legacy_and_equal_selection_aliases_write_only_current_route_names(self):
        self.event = self.setup_owned()
        candidate = self.candidate()
        candidate['schema_version'] = 'response-route.v1'
        candidate['work_units'][0]['admitted'] = candidate['work_units'][0].pop('selectable')
        result = self.record(candidate)
        self.assertEqual(result['schema_version'], 'response-route.v2')
        self.assertNotIn('admitted', json.dumps(result))
        candidate['work_units'][0]['selectable'] = True
        second = self.record(candidate)
        self.assertGreater(second.pop("registration_sequence"), result.pop("registration_sequence"))
        self.assertGreater(second.pop("ledger_revision"), result.pop("ledger_revision"))
        self.assertEqual(second, result)
        before = ledger.read_session_state(**self.coords)
        events = ledger.read_session_events(**self.coords)
        candidate['work_units'][0]['admitted'] = False
        with self.assertRaises(self.api.RouteSchemaError):
            self.record(candidate)
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_stored_v1_route_reads_without_rewriting_shape_or_accepting_conflicts(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        state = ledger.read_session_state(**self.coords)
        route = state['response_route']
        route['schema_version'] = 'response-route.v1'
        del route['declared_remaining_work']
        for row in route['work_units'] + route['selected_criteria']:
            row['admitted'] = row.pop('selectable')
        with ledger.storage_transaction(self.root) as tx:
            tx.execute('UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?',
                       (json.dumps(state), 'codex', 'current'))
        before = ledger.read_session_state(**self.coords)
        result = self.api.read_response_route(**self.coords)
        self.assertIsNone(result.pop("registration_sequence"))
        self.assertEqual({k: v for k, v in result.items() if k != 'current_input_event_id'}, route)
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        route['selected_criteria'][0]['selectable'] = False
        with self.assertRaises(self.api.RouteSchemaError):
            self.api.project_stored_response_route(dict(state, canonical_input_event_id=self.event))

    def test_minimal_surface_round_trips_without_invented_judgments(self):
        self.event = self.setup_owned()
        for mode, units, boundary in (("normal", (), "n/a"), ("normal", ("first",), "required")):
            with self.subTest(mode=mode):
                candidate = self.candidate(units=units)
                candidate["routing_surface"] = dict(response_mode=mode, boundary_contract=boundary)
                self.record(candidate)
                route = self.api.read_response_route(**self.coords)
                self.assertEqual(route["routing_surface"], candidate["routing_surface"])
                self.assertEqual(route["selected_work_unit_ids"], list(units))
                self.assertEqual([c["work_unit_id"] for c in route["selected_criteria"]], list(units))

    def test_surface_accepts_only_controls_and_reason(self):
        self.event = self.setup_owned()
        minimal = dict(response_mode="normal", boundary_contract="required")
        invalid = [dict(minimal, reason=" "), dict(minimal, unexpected="value"),
                   {"response_mode": "normal"}, {"boundary_contract": "required"}]
        for field, value in (("focus_layer", "meso"), ("verification_complexity", "level-2"),
                             ("change_depth", "localized"),
                             ("response_order", "imperative-result-first-after-necessary-work"),
                             ("intent_relation", "continuation"), ("primary_request", "implement"),
                             ("causal_axis", "n/a"), ("forced_visibility", "no")):
            invalid.append(dict(minimal, **{field: value}))
        before = ledger.read_session_state(**self.coords)
        for surface in invalid:
            with self.subTest(surface=surface):
                candidate = self.candidate(); candidate["routing_surface"] = surface
                with self.assertRaises(self.api.RouteSchemaError):
                    self.record(candidate)
                self.assertEqual(ledger.read_session_state(**self.coords), before)
        candidate = self.candidate(); candidate["routing_surface"] = minimal
        with self.assertRaisesRegex(self.api.RouteSchemaError, "boundary_ref"):
            self.api.validate_response_route(before, candidate, None, input_event_id=before["latest_input_event_id"])

    def test_runtime_cli_uses_the_explicit_platform_installation(self):
        self.event = self.setup_owned()
        runtime = Path(self.tmp.name) / "runtime" / "_shared"
        runtime.mkdir(parents=True)
        installed = ROOT / "_shared"
        for name in ("response_route.py",):
            shutil.copy2(installed / name, runtime / name)
        ghost = Path(self.tmp.name) / "ghost"
        manifest = ghost / "install-state" / "codex.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(dict(platform="codex", source_root=str(ROOT))))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GHOST_ALICE_") and k not in ("CODEX_THREAD_ID", "PYTHONPATH")}
        env.update(GHOST_ALICE_GHOST_ROOT=str(ghost), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-B", str(runtime / "response_route.py"),
            "--root", str(self.root), "--platform", "codex", "--session-id", "current",
            "--expected-input-event-id", self.event, "--boundary-ref", "test-boundary",
            "--candidate-json", json.dumps(self.candidate())], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "ready")
        self.assertEqual(self.api.read_response_route(**self.coords)["input_event_id"], self.event)

    def test_reregistration_does_not_rewrite_work_contract_or_proof(self):
        before = self.legacy_registered()
        self.bind_legacy(before)
        self.record()
        before = ledger.read_session_state(**self.coords)
        for reason in ("continuing selected work", "registering the same selection again"):
            with self.subTest(reason=reason):
                candidate = self.candidate(); candidate["routing_surface"]["reason"] = reason
                self.record(candidate)
                route = self.api.read_response_route(**self.coords)
                self.assertEqual(route["routing_surface"]["reason"], reason)
                after = ledger.read_session_state(**self.coords)
                self.assertEqual(after["work_units"], before["work_units"])
                self.assertEqual(after["acceptance_criteria"], before["acceptance_criteria"])
                self.assertEqual(route["selected_work_unit_ids"], ["first"])

    def test_route_rejects_any_response_purpose(self):
        self.event = self.setup_owned()
        self.record()
        self.assertNotIn("response_purpose", self.api.read_response_route(**self.coords))
        before = ledger.read_session_state(**self.coords)
        for value in ("completion", "explanation", "skip-checks"):
            with self.subTest(value=value):
                candidate = self.candidate(); candidate["response_purpose"] = value
                with self.assertRaises(self.api.RouteSchemaError):
                    self.record(candidate)
                self.assertEqual(ledger.read_session_state(**self.coords), before)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "ledger"
        self.api = response_route
        self.coords = dict(root=self.root, platform="codex", session_id="current")

    def intake(self, text="implement first"):
        ledger.record_turn(**self.coords, raw_input=text, recording_path="hook")
        return ledger.read_session_state(**self.coords)["latest_input_event_id"]

    def criterion(self, unit="first", revision=1, selectable=True, summary=None):
        # The test writes user-said as the response model's source claim; Core's default for it does not check the sender.
        return dict(id="AC1", summary=summary or f"verify {unit}", source="user-said",
                    selectable=selectable, work_unit_id=unit, contract_revision=revision)

    @staticmethod
    def candidate(units=("first",), selected=None):
        return {
            "schema_version": "response-route.v2",
            "declared_remaining_work": dict(schema_version="declared-remaining-work.v1", control="active", items=[]),
            "routing_surface": {
                "response_mode": "normal", "boundary_contract": "required",
                "reason": "current selected implementation",
            },
            "work_units": [dict(work_unit_id=u, contract_revision=1, kind="execution", selectable=True,
                                owner={"platform": "codex", "session_id": "current"}) for u in units],
            "selected_work_unit_ids": list(units),
            "selected_criteria": [dict(work_unit_id=u, contract_revision=1, criterion_id="AC1")
                                  for u in (units if selected is None else selected)],
        }

    def setup_owned(self):
        # The test records the response model's interpreted-as update; source labels are its origin claims, not sender proof.
        event = self.intake()
        ledger.record_turn(**self.coords, expected_input_event_id=event, intent_delta={
            "acceptance_criteria": [self.criterion("first"), self.criterion("second"),
                dict(id="old", summary="historical unbound", source="user-said")]})
        return event

    def revision(self, transaction=None):
        return ledger.read_session_state(**self.coords, transaction=transaction)["ledger_revision"]

    def record(self, candidate=None, event=None, **extra):
        # Each ordinary fixture call represents a new decision. Replay tests supply their original revision.
        if "expected_revision" not in extra:
            extra["expected_revision"] = self.revision(extra.get("transaction"))
        return self.api.record_response_route(**self.coords, expected_input_event_id=event or self.event,
                                             candidate=candidate or self.candidate(), boundary_ref="boundary-1", **extra)

    def legacy_registered(self, *, duplicate=False, foreign=False, superseded=False, collision=False, native=True):
        # user-explicit is the legacy form of the response model's user-said claim, which this test writes as fixture data.
        row = dict(id="AC1", summary="verify first", source="user-explicit", selectable=True,
                   status="met", met_completion_check_digest="a" * 64, met_at="2026-10-01T12:00:00Z")
        state = ledger.default_state("codex", "current")
        state["acceptance_criteria"] = [row, dict(id="extra", summary="Unselected condition",
            source="user-explicit", selectable=False, status="unmet")]
        if duplicate:
            state["acceptance_criteria"].append(deepcopy(row))
        if collision:
            state["acceptance_criteria"].append(dict(row, work_unit_id="first", contract_revision=1))
        unit = dict(self.candidate()["work_units"][0], criteria=[{k: row[k] for k in ("id", "summary", "source")}])
        if foreign:
            unit["owner"]["session_id"] = "other"
        state["work_units"] = [unit]
        if superseded:
            state["work_units"].append(dict(deepcopy(unit), contract_revision=2))
        if not native:
            state.update(latest_input_event_id="copied-input", latest_input_digest="sha256:" + "b" * 64,
                         latest_input_char_count=7, canonical_input_event_id="copied-input")
        path = ledger.session_paths(self.root, "codex", "current")["state"]
        ledger.write_json(path, state)
        ledger.migrate_session(**self.coords)
        self.event = self.intake("Continue the existing registered condition") if native else "copied-input"
        return ledger.read_session_state(**self.coords)

    def bind_legacy(self, before, **changes):
        args = dict(**self.coords, work_unit_id="first", contract_revision=1,
            expected_input_event_id=self.event, expected_revision=before["ledger_revision"],
            expected_criteria=[deepcopy(before["acceptance_criteria"][0])])
        args.update(changes)
        return ledger.bind_legacy_acceptance_criteria(**args)

    def test_binding_preserves_rows_proof_and_admission_before_current_route(self):
        before = self.legacy_registered()
        with self.assertRaisesRegex(self.api.RouteSchemaError, "criterion definition"):
            self.record()
        with ledger.storage_transaction(self.root) as connection:
            self.bind_legacy(before, transaction=connection)
            self.record(transaction=connection)
        after = ledger.read_session_state(**self.coords)
        self.assertEqual(len(after["acceptance_criteria"]), len(before["acceptance_criteria"]))
        bound = deepcopy(after["acceptance_criteria"][0])
        self.assertEqual(bound.pop("work_unit_id"), "first")
        self.assertEqual(bound.pop("contract_revision"), 1)
        self.assertEqual(bound, before["acceptance_criteria"][0])
        self.assertEqual(after["acceptance_criteria"][1:], before["acceptance_criteria"][1:])
        self.assertEqual(after["work_units"], before["work_units"])
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")
        events = ledger.read_session_events(**self.coords)
        event = next(e for e in events if e["event"] == "acceptance-criteria-ownership-bound")
        self.assertEqual(event["criterion_ids"], ["AC1"])
        self.assertNotIn("proof", event)

    def test_legacy_binding_snapshot_compares_flag_aliases_but_preserves_other_fields(self):
        before = self.legacy_registered()
        snapshot = deepcopy(before['acceptance_criteria'][0])
        snapshot['admitted'] = snapshot.pop('selectable')
        events = ledger.read_session_events(**self.coords)
        for invalid in (dict(snapshot, selectable=False), dict(snapshot, met_at='changed')):
            with self.subTest(snapshot=invalid), self.assertRaises(ValueError):
                self.bind_legacy(before, expected_criteria=[invalid])
            self.assertEqual(ledger.read_session_state(**self.coords), before)
            self.assertEqual(ledger.read_session_events(**self.coords), events)
        bound = self.bind_legacy(before, expected_criteria=[snapshot])['acceptance_criteria'][0]
        self.assertEqual({k:v for k,v in bound.items() if k not in ('work_unit_id', 'contract_revision')},
                         before['acceptance_criteria'][0])

    def test_stored_legacy_source_survives_a_later_criterion_write(self):
        before = self.legacy_registered()
        with ledger.storage_transaction(self.root) as connection:
            self.bind_legacy(before, transaction=connection)
            self.record(transaction=connection)
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
            "acceptance_criteria": [dict(id="AC9", summary="added after the upgrade", source="user-said")]})
        after = ledger.read_session_state(**self.coords)
        self.assertEqual(after["acceptance_criteria"][0]["source"], "user-explicit")
        self.record()
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")

    def test_binding_rejects_ambiguity_foreign_revision_and_stale_full_snapshot(self):
        before = self.legacy_registered()
        cases = [dict(expected_input_event_id="old"), dict(expected_revision=before["ledger_revision"] + 1),
                 dict(expected_revision=None), dict(expected_revision=True),
                 dict(expected_criteria=[dict(before["acceptance_criteria"][0], met_at="changed")]),
                 dict(expected_criteria=[dict(before["acceptance_criteria"][0], selectable=False)]),
                 dict(contract_revision=2)]
        for change in cases:
            events = ledger.read_session_events(**self.coords)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.bind_legacy(before, **change)
            self.assertEqual(ledger.read_session_state(**self.coords), before)
            self.assertEqual(ledger.read_session_events(**self.coords), events)
        for fixture in (dict(duplicate=True), dict(foreign=True), dict(superseded=True), dict(collision=True)):
            with self.subTest(fixture=fixture), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp) / "ledger"; self.coords["root"] = self.root
                create_v1_database(self.root)
                before = self.legacy_registered(**fixture)
                events = ledger.read_session_events(**self.coords)
                with self.assertRaises(ValueError): self.bind_legacy(before)
                self.assertEqual(ledger.read_session_state(**self.coords), before)
                self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_binding_and_invalid_route_roll_back_as_one_transaction(self):
        before = self.legacy_registered(); events = ledger.read_session_events(**self.coords)
        candidate = self.candidate(); candidate["selected_criteria"][0]["criterion_id"] = "extra"
        with self.assertRaises(self.api.RouteSchemaError):
            with ledger.storage_transaction(self.root) as connection:
                self.bind_legacy(before, transaction=connection)
                self.record(candidate, transaction=connection)
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_binding_does_not_trust_a_copied_input_header(self):
        before = self.legacy_registered(native=False)
        events = ledger.read_session_events(**self.coords)
        with self.assertRaisesRegex(ValueError, "unrecorded input"):
            self.bind_legacy(before)
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_legacy_binding_and_route_replacement_share_the_original_revision_check(self):
        initial = self.legacy_registered()
        binding = dict(work_unit_id="first", contract_revision=1,
                       expected_criteria=[initial["acceptance_criteria"][0]])
        self.record(self.candidate(units=()))
        before = ledger.read_session_state(**self.coords)
        events = ledger.read_session_events(**self.coords)
        with self.assertRaisesRegex(ValueError, "stale ledger revision"):
            self.record(legacy_criteria_binding=binding, expected_revision=initial["ledger_revision"])
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        self.assertEqual(ledger.read_session_events(**self.coords), events)
        result = self.record(legacy_criteria_binding=binding, expected_revision=before["ledger_revision"])
        self.assertEqual(result["selected_work_unit_ids"], ["first"])
        self.assertEqual([event["event"] for event in ledger.read_session_events(**self.coords)[len(events):]],
                         ["acceptance-criteria-ownership-bound", "response-route-recorded"])

    def test_cli_binds_existing_conditions_and_returns_ready_route_atomically(self):
        before = self.legacy_registered()
        binding = dict(work_unit_id="first", contract_revision=1,
                       expected_criteria=[before["acceptance_criteria"][0]])
        args = [sys.executable, str(ROOT / "_shared/response_route.py"), "--root", str(self.root),
            "--platform", "codex", "--session-id", "current", "--expected-input-event-id", self.event,
            "--expected-revision", str(before["ledger_revision"]), "--boundary-ref", "boundary-1",
            "--bind-legacy-criteria-json", json.dumps(binding), "--candidate-json", json.dumps(self.candidate())]
        result = subprocess.run(args, text=True, capture_output=True,
            env=self.cli_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "ready")
        self.assertEqual(len(ledger.read_session_state(**self.coords)["acceptance_criteria"]), 2)
        state = ledger.read_session_state(**self.coords); events = ledger.read_session_events(**self.coords)
        replay = subprocess.run(args, text=True, capture_output=True, env=self.cli_env())
        self.assertEqual(replay.returncode, 1, replay.stdout)
        error = json.loads(replay.stderr)
        self.assertEqual(error["error"], "route-binding")
        self.assertIn("stale ledger revision", error["message"])
        self.assertEqual(ledger.read_session_state(**self.coords), state)
        self.assertEqual(ledger.read_session_events(**self.coords), events)
        for changes in (("--read",), ("foreign-native",)):
            with self.subTest(changes=changes):
                invocation = args[:]
                env = self.cli_env()
                if changes == ("--read",):
                    index = invocation.index("--candidate-json")
                    invocation[index:index + 2] = ["--read"]
                else:
                    env["CODEX_THREAD_ID"] = "foreign"
                result = subprocess.run(invocation, text=True, capture_output=True, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(ledger.read_session_state(**self.coords), state)
                self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_absent_projection_does_not_create_storage_or_block_intake(self):
        self.assertIsNotNone(self.api, "Core must supply the response route API")
        self.assertIsNone(self.api.read_response_route(**self.coords))
        self.assertFalse(self.root.exists())
        self.intake()
        self.assertIsNone(self.api.read_response_route(**self.coords))

    def test_projection_selects_owned_current_criteria_not_historical_union(self):
        self.event = self.setup_owned()
        route = self.record()
        self.assertEqual(route["status"], "ready")
        self.assertEqual([c["work_unit_id"] for c in route["selected_criteria"]], ["first"])
        self.assertEqual(route["input_event_id"], self.event)
        state = ledger.read_session_state(**self.coords)
        self.assertEqual(route, dict(state["response_route"], ledger_revision=state["ledger_revision"]))
        self.assertFalse(ledger.session_paths(self.root, "codex", "current")["state"].exists())

    def test_a_stored_field_the_ledger_does_not_define_never_blocks_a_route(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        state = ledger.read_session_state(**self.coords)
        stored = dict(status="met", met_completion_check_digest="a" * 64, met_at="2026-10-01T12:00:00Z", undefined_field=1)
        state["acceptance_criteria"][0].update(stored)
        state["response_route"]["selected_criteria"][0].update(stored)
        with ledger.storage_transaction(self.root) as tx:
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(state), "codex", "current"))
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")
        rebound = self.record()
        self.assertEqual(rebound["status"], "ready")
        self.assertEqual(set(rebound["selected_criteria"][0]),
                         {"id", "summary", "source", "selectable", "work_unit_id", "contract_revision", "criterion_id"})

    def test_an_unselectable_criterion_cannot_be_selected(self):
        self.event = self.setup_owned()
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
            "acceptance_criteria": [dict(self.criterion("first"), id="AC2", summary="an assumption", source="interpreted-as",
                                         selectable=False)]})
        candidate = self.candidate()
        candidate["selected_criteria"][0]["criterion_id"] = "AC2"
        with self.assertRaisesRegex(self.api.RouteSchemaError, "selectable ledger condition"):
            self.record(candidate)

    def test_withdrawing_the_last_eligible_criterion_stales_the_registered_route(self):
        self.event = self.setup_owned()
        for selected in (("first", "second"), ("second",)):
            with self.subTest(selected=selected):
                candidate = self.candidate(units=("first", "second"), selected=selected)
                self.record(candidate)
                ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
                    "acceptance_criteria": [self.criterion("first", selectable=False)]})
                with self.assertRaisesRegex(self.api.RouteSchemaError, "selected execution work needs"):
                    self.record(candidate)
                self.assertEqual(self.api.read_response_route(**self.coords)["status"], "stale")
            ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
                "acceptance_criteria": [self.criterion("first")]})

    def test_a_changed_definition_makes_the_route_stale(self):
        self.event = self.setup_owned()
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
            "acceptance_criteria": [dict(self.criterion("first"), id="AC2", summary="verify first again")]})
        for change in (dict(summary="verify first, revised"), dict(source="system-doc"), dict(selectable=False)):
            with self.subTest(change=change):
                self.record()
                self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")
                ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
                    "acceptance_criteria": [dict(self.criterion("first"), **change)]})
                self.assertEqual(self.api.read_response_route(**self.coords)["status"], "stale")
                ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
                    "acceptance_criteria": [self.criterion("first")]})
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            tx.execute("DELETE FROM current_criteria WHERE platform='codex' AND session_id='current' "
                       "AND work_unit_id='first' AND contract_revision=1 AND criterion_id='AC1'")
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "stale")

    def test_new_input_keeps_the_route_current_and_rebinding_preserves_the_unit(self):
        self.event = self.setup_owned()
        self.record()
        next_event = self.intake("status; continue the approved work")
        route = self.api.read_response_route(**self.coords)
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["current_input_event_id"], self.event)
        self.assertEqual(route["input_event_id"], self.event)
        rebound = self.record(event=next_event)
        self.assertEqual(rebound["work_units"][0]["work_unit_id"], "first")

    def test_a_human_input_during_the_turn_keeps_the_route_current_until_the_model_names_that_input(self):
        first = self.event = self.setup_owned()
        registered = self.record()
        self.assertEqual(registered.pop("ledger_revision"), self.revision())
        second = self.intake("also check the second unit while you work")
        route = self.api.read_response_route(**self.coords)
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["registration_sequence"], registered["registration_sequence"])
        self.assertEqual(route["input_event_id"], first)
        self.assertEqual(route["current_input_event_id"], first)
        self.assertEqual(ledger.read_session_state(**self.coords)["response_route"], registered)
        ledger.record_turn(**self.coords, expected_input_event_id=second,
                           intent_delta={"current_goal": "Check the second unit as well"})
        route = self.api.read_response_route(**self.coords)
        self.assertEqual(route["status"], "stale")
        self.assertEqual(route["input_event_id"], first)
        self.assertEqual(route["current_input_event_id"], second)
        rebound = self.record(event=second)
        self.assertEqual(rebound["status"], "ready")
        self.assertEqual(rebound["input_event_id"], second)
        route = self.api.read_response_route(**self.coords)
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["registration_sequence"], rebound["registration_sequence"])
        self.assertEqual(route["input_event_id"], second)

    def test_writer_naming_an_earlier_recorded_input_records_the_route_for_that_input(self):
        self.event = self.setup_owned()
        later = self.intake("new current objective")
        route = self.record()
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["input_event_id"], self.event)
        state = ledger.read_session_state(**self.coords)
        self.assertEqual(state["answered_input_event_id"], self.event)
        self.assertEqual(state["latest_input_event_id"], later)

    def test_unknown_legacy_owner_is_not_guessed(self):
        self.event = self.setup_owned()
        candidate = self.candidate()
        candidate["selected_criteria"][0]["criterion_id"] = "old"
        with self.assertRaises(self.api.RouteSchemaError):
            self.record(candidate)

    def test_invalid_schema_and_admission_are_fail_closed(self):
        self.event = self.setup_owned()
        cases = []
        candidate = self.candidate(); candidate["routing_surface"]["response_mode"] = "chat"; cases.append(candidate)
        candidate = self.candidate(); candidate["work_units"][0]["owner"]["session_id"] = "other"; cases.append(candidate)
        candidate = self.candidate(); candidate["work_units"][0]["selectable"] = False; cases.append(candidate)
        candidate = self.candidate(); candidate["selected_criteria"] *= 2; cases.append(candidate)
        candidate = self.candidate(); candidate["selected_work_unit_ids"] *= 2; cases.append(candidate)
        candidate = self.candidate(); candidate["selected_work_unit_ids"] = [{}]; cases.append(candidate)
        candidate = self.candidate(); candidate["selected_criteria"] = [[]]; cases.append(candidate)
        candidate = self.candidate(); candidate["answer_body"] = "business answer must not persist"; cases.append(candidate)
        candidate = self.candidate(); candidate["work_units"][0]["contract_revision"] = True; cases.append(candidate)
        for candidate in cases:
            with self.subTest(candidate=candidate):
                with self.assertRaises(self.api.RouteSchemaError):
                    self.record(candidate)
        ledger.record_turn(**self.coords, expected_input_event_id=self.event,
            intent_delta={"acceptance_criteria": [self.criterion(selectable=False)]})
        with self.assertRaises(self.api.RouteSchemaError):
            self.record()

    def test_registration_rejects_malformed_owned_criteria_with_typed_errors(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        baseline = ledger.read_session_state(**self.coords)
        variants = [None, 1]
        missing_summary = deepcopy(baseline["acceptance_criteria"])
        missing_summary[0].pop("summary")
        variants.append(missing_summary)
        for criteria in variants:
            with self.subTest(criteria=criteria):
                bad_state = deepcopy(baseline)
                bad_state["acceptance_criteria"] = criteria
                with ledger.storage_transaction(self.root) as tx:
                    tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                               (json.dumps(bad_state), "codex", "current"))
                events = ledger.read_session_events(**self.coords)
                try:
                    self.record()
                except self.api.RouteSchemaError:
                    pass
                except Exception as exc:
                    self.fail(f"typed RouteSchemaError required, got {type(exc).__name__}: {exc}")
                else:
                    self.fail("malformed criteria committed an unreadable ready projection")
                self.assertEqual(ledger.read_session_state(**self.coords), bad_state)
                self.assertEqual(ledger.read_session_events(**self.coords), events)

    def test_reader_uses_the_same_owned_criterion_schema(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        baseline = ledger.read_session_state(**self.coords)
        variants = [None, 1]
        missing_summary = deepcopy(baseline["acceptance_criteria"])
        missing_summary[0].pop("summary")
        variants.append(missing_summary)
        for criteria in variants:
            with self.subTest(criteria=criteria):
                bad_state = deepcopy(baseline)
                bad_state["acceptance_criteria"] = criteria
                with ledger.storage_transaction(self.root) as tx:
                    tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                               (json.dumps(bad_state), "codex", "current"))
                try:
                    self.api.read_response_route(**self.coords)
                except self.api.RouteSchemaError:
                    pass
                except Exception as exc:
                    self.fail(f"typed RouteSchemaError required, got {type(exc).__name__}: {exc}")
                else:
                    self.fail("reader accepted malformed owned criterion state")

    def test_same_revision_cannot_relabel_unit_or_changed_criterion(self):
        self.event = self.setup_owned()
        self.record()
        candidate = self.candidate(); candidate["work_units"][0]["kind"] = "nonexecution"
        with self.assertRaises(self.api.RouteSchemaError):
            self.record(candidate)
        ledger.record_turn(**self.coords, expected_input_event_id=self.event,
            intent_delta={"acceptance_criteria": [self.criterion(summary="changed meaning")]})
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "stale")
        with self.assertRaises(self.api.RouteSchemaError):
            self.record()
        ledger.record_turn(**self.coords, expected_input_event_id=self.event,
            intent_delta={"acceptance_criteria": [self.criterion(revision=2, summary="changed meaning")]})
        candidate = self.candidate()
        candidate["work_units"][0]["contract_revision"] = 2
        candidate["selected_criteria"][0]["contract_revision"] = 2
        self.assertEqual(self.record(candidate)["work_units"][0]["contract_revision"], 2)

    def test_empty_selection_is_current_reply_not_a_closure_exemption(self):
        self.event = self.setup_owned()
        candidate = self.candidate(units=())
        route = self.record(candidate)
        self.assertEqual(route["selected_criteria"], [])
        self.assertEqual(len(ledger.read_session_state(**self.coords)["acceptance_criteria"]), 3)

    def test_shared_transaction_reads_and_rollback_are_atomic(self):
        self.event = self.setup_owned()
        before = ledger.read_session_state(**self.coords)
        with self.assertRaisesRegex(RuntimeError, "outer rollback"):
            with ledger.storage_transaction(self.root) as tx:
                self.record(transaction=tx)
                self.assertEqual(self.api.read_response_route(**self.coords, transaction=tx)["status"], "ready")
                raise RuntimeError("outer rollback")
        self.assertEqual(ledger.read_session_state(**self.coords), before)

    def test_compatibility_only_ready_export_cannot_authorize_a_route(self):
        self.event = self.setup_owned()
        self.record()
        copied = Path(self.tmp.name) / "compatibility-only"
        state = ledger.read_session_state(**self.coords)
        path = ledger.session_paths(copied, "codex", "current")["state"]
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(state))
        coords = dict(root=copied, platform="codex", session_id="current")
        self.assertIsNone(self.api.read_response_route(**coords))
        self.assertFalse(ledger.storage_database_path(copied).exists())
        with self.assertRaises(self.api.RouteBindingError):
            self.api.record_response_route(**coords, expected_input_event_id=self.event,
                candidate=self.candidate(), boundary_ref="boundary-1")
        self.assertIsNone(self.api.read_response_route(**coords))

    def test_legacy_import_requires_canonical_intake_before_route_registration(self):
        self.event = self.setup_owned()
        self.record()
        copied = Path(self.tmp.name) / "legacy-import"
        path = ledger.session_paths(copied, "codex", "current")["state"]
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(ledger.read_session_state(**self.coords)))
        coords = dict(root=copied, platform="codex", session_id="current")
        ledger.migrate_session(**coords)
        with self.assertRaises(self.api.RouteBindingError):
            self.api.record_response_route(**coords, expected_input_event_id=self.event,
                candidate=self.candidate(), boundary_ref="boundary-1")
        self.assertEqual(self.api.read_response_route(**coords)["status"], "stale")
        ledger.record_turn(**coords, raw_input="continue approved work", recording_path="hook")
        fresh = ledger.read_session_state(**coords)
        self.assertEqual(self.api.record_response_route(**coords, expected_input_event_id=fresh["latest_input_event_id"],
            expected_revision=fresh["ledger_revision"],
            candidate=self.candidate(), boundary_ref="boundary-1")["status"], "ready")

    def test_existing_canonical_sqlite_receipt_upgrades_without_new_observation(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            state = ledger.read_session_state(**self.coords, transaction=tx)
            self.assertNotIn("canonical_input_event_id", state)
            state.pop("answered_input_event_id")  # SQLite fixture with no response projection tables.
            tx.execute("DROP TABLE canonical_intakes")
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(state), "codex", "current"))
        before = ledger.read_session_events(**self.coords)
        observations = [event for event in before if event["event"] == "input-observed"]
        self.assertEqual(len(observations), 1)
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")
        self.assertEqual(self.record()["status"], "ready")
        after = ledger.read_session_events(**self.coords)
        self.assertEqual([e for e in after if e["event"] == "input-observed"], observations)
        self.assertEqual(ledger.read_session_state(**self.coords)["answered_input_event_id"], self.event)

    def test_older_native_intake_after_import_upgrades_from_attested_event_boundary(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        copied = Path(self.tmp.name) / "older-import"
        create_v1_database(copied)
        paths = ledger.session_paths(copied, "codex", "current")
        paths["state"].parent.mkdir(parents=True)
        paths["state"].write_text(json.dumps(ledger.read_session_state(**self.coords)))
        paths["events"].write_text("".join(json.dumps(e) + "\n" for e in ledger.read_session_events(**self.coords)))
        coords = dict(root=copied, platform="codex", session_id="current")
        ledger.migrate_session(**coords)
        ledger.record_turn(**coords, raw_input="real older canonical input", recording_path="hook")
        fresh = ledger.read_session_state(**coords)
        self.api.record_response_route(**coords, expected_input_event_id=fresh["latest_input_event_id"],
            expected_revision=fresh["ledger_revision"],
            candidate=self.candidate(), boundary_ref="boundary-1")
        with ledger.storage_transaction(copied) as tx:
            state = ledger.read_session_state(**coords, transaction=tx)
            self.assertNotIn("canonical_input_event_id", state)
            state.pop("answered_input_event_id")
            tx.execute("DROP TABLE canonical_intakes")
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(state), "codex", "current"))
        before = ledger.read_session_events(**coords)
        observations = [event for event in before if event["event"] == "input-observed"]
        self.assertEqual(len(observations), 2)
        self.assertEqual(self.api.read_response_route(**coords)["status"], "ready")
        self.assertEqual(self.api.record_response_route(**coords, expected_input_event_id=fresh["latest_input_event_id"],
            expected_revision=state["ledger_revision"],
            candidate=self.candidate(), boundary_ref="boundary-1")["status"], "ready")
        self.assertEqual([e for e in ledger.read_session_events(**coords) if e["event"] == "input-observed"],
                         observations)

    def test_older_import_preserved_json_stamp_cannot_authorize_current_route(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        copied = Path(self.tmp.name) / "older-preserved-stamp"
        create_v1_database(copied)
        paths = ledger.session_paths(copied, "codex", "current")
        paths["state"].parent.mkdir(parents=True)
        exported = ledger.read_session_state(**self.coords)
        exported["canonical_input_event_id"] = self.event
        exported.pop("answered_input_event_id")
        paths["state"].write_text(json.dumps(exported))
        paths["events"].write_text("".join(json.dumps(e) + "\n" for e in ledger.read_session_events(**self.coords)))
        coords = dict(root=copied, platform="codex", session_id="current")
        ledger.migrate_session(**coords)
        # Imported accessory JSON fields remain available for inspection.
        # Restore that exact persisted shape after importing its actual audit.
        with ledger.storage_transaction(copied) as tx:
            imported = ledger.read_session_state(**coords, transaction=tx)
            imported["canonical_input_event_id"] = exported["canonical_input_event_id"]
            imported["response_route"] = exported["response_route"]
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(imported), "codex", "current"))
        self.assertEqual(self.api.read_response_route(**coords)["status"], "stale")
        with self.assertRaises(self.api.RouteBindingError):
            self.api.record_response_route(**coords, expected_input_event_id=self.event,
                candidate=self.candidate(), boundary_ref="boundary-1")

    def test_a_damaged_canonical_intake_row_neither_stales_nor_blocks_the_route(self):
        self.event = self.setup_owned()
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            row = tx.execute("SELECT input_event_id,input_digest,input_char_count,event_sequence FROM canonical_intakes WHERE platform=? AND session_id=?",
                             ("codex", "current")).fetchone()
            self.assertEqual(row[:3], (self.event, ledger.read_session_state(**self.coords, transaction=tx)["latest_input_digest"],
                                      ledger.read_session_state(**self.coords, transaction=tx)["latest_input_char_count"]))
        for column, invalid in (("input_digest", "sha256:" + "f" * 64),
                                ("input_char_count", row[2] + 1), ("event_sequence", row[3] + 1)):
            with self.subTest(column=column):
                with ledger.storage_transaction(self.root) as tx:
                    tx.execute(f"UPDATE canonical_intakes SET {column}=? WHERE platform=? AND session_id=?",
                               (invalid, "codex", "current"))
                self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")
                self.assertEqual(self.record()["status"], "ready")
                with ledger.storage_transaction(self.root) as tx:
                    tx.execute("UPDATE canonical_intakes SET input_event_id=?,input_digest=?,input_char_count=?,event_sequence=? WHERE platform=? AND session_id=?",
                               (*row, "codex", "current"))

    def test_native_intake_record_and_event_roll_back_together(self):
        self.event = self.setup_owned()
        before = ledger.read_session_state(**self.coords)
        with self.assertRaisesRegex(RuntimeError, "rollback native intake"):
            with ledger.storage_transaction(self.root) as tx:
                ledger.record_turn(**self.coords, raw_input="new input to roll back", transaction=tx)
                row = tx.execute("SELECT input_event_id FROM canonical_intakes WHERE platform=? AND session_id=?",
                                 ("codex", "current")).fetchone()
                self.assertNotEqual(row[0], self.event)
                raise RuntimeError("rollback native intake")
        self.assertEqual(ledger.read_session_state(**self.coords), before)
        with ledger.storage_transaction(self.root) as tx:
            row = tx.execute("SELECT input_event_id FROM canonical_intakes WHERE platform=? AND session_id=?",
                             ("codex", "current")).fetchone()
            self.assertEqual(row[0], self.event)

    def test_an_ownerless_row_never_aliases_an_owned_local_id(self):
        self.event = self.setup_owned()
        ledger.record_turn(**self.coords, expected_input_event_id=self.event, intent_delta={
            "acceptance_criteria": [{"id": "AC1", "summary": "legacy AC1", "source": "user-explicit"}]})
        state = ledger.read_session_state(**self.coords)
        self.assertEqual([(c.get("work_unit_id"), c["summary"]) for c in state["acceptance_criteria"] if c["id"] == "AC1"],
                         [("first", "verify first"), ("second", "verify second"), (None, "legacy AC1")])

    def test_official_ledger_snapshot_exposes_detached_projection(self):
        self.event = self.setup_owned()
        self.record()
        state = ledger.read_session_state(**self.coords)
        snapshot = ledger.consumer_snapshot(state)
        snapshot["response_route"]["status"] = "changed by consumer"
        self.assertEqual(state["response_route"]["status"], "ready")
        self.assertTrue(any(e["event"] == "response-route-recorded" for e in ledger.read_session_events(**self.coords)))

    def test_cli_round_trip_uses_receipt_and_native_identity(self):
        self.event = self.setup_owned()
        script = ROOT / "_shared" / "response_route.py"
        command = [sys.executable, str(script), "--root", str(self.root), "--platform", "codex",
                   "--session-id", "current"]
        import os
        env = dict(os.environ, CODEX_THREAD_ID="current", GHOST_ALICE_SESSION_ID="")
        result = subprocess.run(command + ["--expected-input-event-id", self.event, "--boundary-ref", "boundary-1",
            "--candidate-json", json.dumps(self.candidate())], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        read = subprocess.run(command + ["--read"], capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(read.stdout)["status"], "ready")
        env["CODEX_THREAD_ID"] = "other"
        result = subprocess.run(command + ["--expected-input-event-id", self.event, "--candidate-json", "{}"],
                                capture_output=True, text=True, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)["error"], "route-binding")

    def test_the_ledger_loads_this_module_with_its_ledger_bound_when_only_the_scripts_folder_is_importable(self):
        program = ("import sys; sys.path.insert(0, sys.argv[1]); import session_intent_ledger as core; "
                   "routes = core._shared_module('response_route'); print(routes.ledger is core)")
        result = subprocess.run([sys.executable, "-c", program, str(ROOT / "session-intent-analyzer" / "scripts")],
                                capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "True")

    def test_copied_skill_and_shared_helper_use_the_same_intent_ledger(self):
        self.event = self.setup_owned()
        install = Path(self.tmp.name) / "isolated-skills"
        (install / "session-intent-analyzer" / "scripts").mkdir(parents=True)
        shutil.copytree(ROOT / '_shared', install / '_shared', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copy2(ROOT / "session-intent-analyzer" / "scripts" / "session_intent_ledger.py",
                     install / "session-intent-analyzer" / "scripts" / "session_intent_ledger.py")
        script = install / "_shared" / "response_route.py"
        import os
        env = dict(os.environ, CODEX_THREAD_ID="current", GHOST_ALICE_SESSION_ID="")
        result = subprocess.run([sys.executable, str(script), "--root", str(self.root),
            "--platform", "codex", "--session-id", "current", "--expected-input-event-id", self.event,
            "--boundary-ref", "boundary-1", "--candidate-json", json.dumps(self.candidate())],
            capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "ready")

    def test_real_intake_hook_records_the_input_and_keeps_the_route_current(self):
        self.event = self.setup_owned()
        self.record()
        result = subprocess.run([sys.executable, str(ROOT / "_shared" / "session_intent_analyzer_hook.py"),
            "--root", str(self.root), "--platform", "codex", "--format", "json"],
            input=json.dumps({"session_id": "current", "prompt": "continue with the current task"}),
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("session-intent-receipt", result.stdout)
        self.assertNotEqual(ledger.read_session_state(**self.coords)["latest_input_event_id"], self.event)
        route = self.api.read_response_route(**self.coords)
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["input_event_id"], self.event)

    def test_read_rejects_wrong_input_receipt_and_unknown_stored_enum(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        with self.assertRaises(self.api.RouteBindingError):
            self.api.read_response_route(**self.coords, expected_input_event_id="old-event")
        with ledger.storage_transaction(self.root) as tx:
            state = ledger.read_session_state(**self.coords, transaction=tx)
            state["response_route"]["routing_surface"]["response_mode"] = "chat"
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(state), "codex", "current"))
        with self.assertRaises(self.api.RouteSchemaError):
            self.api.read_response_route(**self.coords)

    def test_a_stored_route_with_a_retired_mode_reads_as_stale_and_a_new_route_cannot_use_it(self):
        create_v1_database(self.root)
        self.event = self.setup_owned()
        self.record()
        with ledger.storage_transaction(self.root) as tx:
            state = ledger.read_session_state(**self.coords, transaction=tx)
            state["response_route"]["routing_surface"]["response_mode"] = "direct-response"
            tx.execute("UPDATE sessions SET state_json=? WHERE platform=? AND session_id=?",
                       (json.dumps(state), "codex", "current"))
        self.assertEqual(self.api.read_response_route(**self.coords)["status"], "stale")
        with self.assertRaises(self.api.RouteSchemaError):
            self.api.validate_routing_surface({"response_mode": "direct-response", "boundary_contract": "n/a"})


class RouteContextUpdateTests(unittest.TestCase):
    def setUp(self):
        import test_codex_context_updates as fixtures
        self.updates = fixtures.CodexContextUpdateTests()
        self.updates.setUp()
        self.addCleanup(self.updates.doCleanups)
        self.route = self.updates.fixture.fixture

    def publish(self, choices, **extra):
        return self.route.record(context_selection=choices, context_source=self.updates.fixture.source, **extra)

    def test_late_route_cannot_reset_context_even_when_the_outer_writer_recovers(self):
        earlier = self.route.revision()
        self.publish([self.updates.second], context_selection_mode='update')
        before = ledger.read_session_state(**self.route.coords)
        disposition = self.updates.current_payload()
        with ledger.storage_transaction(self.route.root) as tx:
            with self.assertRaisesRegex(self.route.api.RouteBindingError, 'stale ledger revision'):
                self.publish([], expected_revision=earlier, transaction=tx)
        self.assertEqual(ledger.read_session_state(**self.route.coords), before)
        self.assertEqual(self.updates.current_payload(), disposition)
        self.updates.assert_both_omitted(self.updates.select())

    def test_required_route_can_update_second_source_without_restoring_first(self):
        result = self.publish([self.updates.second], context_selection_mode='update')
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['context_disposition']['selection_mode'], 'update')
        self.updates.assert_both_omitted(self.updates.select())

    def test_route_targeted_keep_restores_only_named_original(self):
        self.publish([self.updates.second], context_selection_mode='update')
        self.publish([dict(self.updates.first, disposition='keep')], context_selection_mode='update')
        result = self.updates.select()
        self.assertEqual(result.request['input'][2], self.updates.fixture.output)
        self.assertEqual(result.request['input'][-1]['output'], '')

    def test_route_empty_update_retains_choices_and_default_empty_refresh_clears(self):
        self.publish([self.updates.second], context_selection_mode='update')
        self.publish([], context_selection_mode='update')
        self.updates.assert_both_omitted(self.updates.select())
        self.publish([])
        self.assertEqual(self.updates.select().request, self.updates.fixture.request)

    def test_default_route_selection_still_refreshes_the_complete_selection(self):
        self.publish([self.updates.second])
        result = self.updates.select()
        self.assertEqual(result.request['input'][2], self.updates.fixture.output)
        self.assertEqual(result.request['input'][-1]['output'], '')

    def test_invalid_retained_origin_rolls_back_required_route_and_content_update(self):
        import context_lifecycle as lifecycle
        self.updates.corrupt_retained_file_reference(lambda original: original.update(storage='unclassified-inline',
            text=self.updates.fixture.log.read_text()), select_second=True)
        before = ledger.read_session_state(**self.route.coords)
        disposition_before = self.updates.current_payload()
        candidate = self.route.candidate()
        candidate['routing_surface']['reason'] = 'new route must roll back with rejected content update'
        with self.assertRaises(lifecycle.ContextSelectionRejected):
            self.publish([self.updates.second], candidate=candidate, context_selection_mode='update')
        self.assertEqual(ledger.read_session_state(**self.route.coords), before)
        self.assertEqual(self.updates.current_payload(), disposition_before)

    def test_unknown_mode_or_update_without_selection_rejects_before_route_write(self):
        before = ledger.read_session_state(**self.route.coords)
        for mode in ('unsupported', None, False, []):
            with self.subTest(mode=mode), self.assertRaises(self.route.api.RouteSchemaError):
                self.route.record(context_selection_mode=mode)
            self.assertEqual(ledger.read_session_state(**self.route.coords), before)
        with self.assertRaises(self.route.api.RouteBindingError):
            self.route.record(context_selection_mode='update')
        self.assertEqual(ledger.read_session_state(**self.route.coords), before)

    def test_claude_source_local_mode_rejects_before_any_route_write(self):
        before = ledger.read_session_state(**self.route.coords)
        with self.assertRaises(self.route.api.RouteBindingError):
            self.route.api.record_response_route(root=self.route.root, platform='claude', session_id='current',
                expected_input_event_id=self.route.event, candidate=self.route.candidate(), boundary_ref='boundary-1',
                context_selection=[], context_selection_mode='update')
        self.assertEqual(ledger.read_session_state(**self.route.coords), before)

    def test_existing_route_cli_combines_current_work_and_source_local_update(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import patch
        output = io.StringIO()
        with patch.dict(os.environ, {'CODEX_THREAD_ID': 'current',
            'GHOST_ALICE_CODEX_DIR': str(self.updates.fixture.home)}), redirect_stdout(output):
            status = self.route.api.main(['--root', str(self.route.root), '--platform', 'codex',
                '--session-id', 'current', '--expected-input-event-id', self.route.event,
                '--expected-revision', str(self.route.revision()),
                '--boundary-ref', 'boundary-1', '--candidate-json', json.dumps(self.route.candidate()),
                '--context-selection-mode', 'update', '--context-selection-json', json.dumps([self.updates.second])])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())['context_disposition']['selection_mode'], 'update')
        self.updates.assert_both_omitted(self.updates.select())

    def test_read_cli_cannot_apply_source_local_selection_mode(self):
        from contextlib import redirect_stderr
        import io
        errors = io.StringIO()
        before = ledger.read_session_state(**self.route.coords)
        with redirect_stderr(errors):
            status = self.route.api.main(['--root', str(self.route.root), '--platform', 'codex',
                '--session-id', 'current', '--read', '--context-selection-mode', 'update'])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(errors.getvalue())['error'], 'route-binding')
        self.assertEqual(ledger.read_session_state(**self.route.coords), before)


if __name__ == "__main__":
    unittest.main()
