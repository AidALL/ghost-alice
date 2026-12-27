"""Check versioned Gateway arguments, launcher migration and linked state preservation."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest import mock

SHARED = Path(__file__).resolve().parent
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import context_gateway_install as gateway_install  # noqa: E402
import context_gateway_inventory as gateway_inventory  # noqa: E402
import context_gateway_plan as gateway_plan  # noqa: E402
import gateway_testing  # noqa: E402
import installed_payload  # noqa: E402
from context_gateway_model import (  # noqa: E402
    GatewayBlocked,
    GatewayFailure,
    LABEL,
    TABLE_BEGIN,
    TABLE_END,
    TOP_BEGIN,
    TOP_END,
    digest,
)
from installer import gateway_participant, transaction  # noqa: E402
from macos_launcher import GATEWAY_NAME, python_launcher  # noqa: E402
from symlink_testing import fixture_symlink  # noqa: E402


def _imports_in(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


class StaticHygieneTests(unittest.TestCase):
    def test_service_exec_spec_is_stdlib_only_and_regex_free(self):
        path = SHARED / "service_exec_spec.py"
        self.assertTrue(path.is_file(), "service_exec_spec.py must exist")
        imported = _imports_in(path)
        self.assertNotIn("re", imported)
        self.assertEqual(imported - set(sys.stdlib_module_names) - {"__future__"}, set())

    def test_context_gateway_plan_has_zero_regex_imports(self):
        imported = _imports_in(SHARED / "context_gateway_plan.py")
        self.assertNotIn("re", imported)

    def test_provider_block_slicing_matches_all_edge_cases_without_regex(self):
        base = 'model = "native"\n[features]\nhooks = true\n'
        rendered = gateway_plan.render_provider(base, 24680, "scope-zero-re")
        self.assertEqual(gateway_plan.remove_provider(rendered), base)

        bom_base = "\ufeff" + base
        bom_rendered = gateway_plan.render_provider(bom_base, 24680, "scope-bom")
        self.assertTrue(bom_rendered.startswith("\ufeff"))
        self.assertEqual(gateway_plan.remove_provider(bom_rendered), bom_base)

        blocks = gateway_plan.provider_blocks(rendered)
        self.assertIn(TOP_BEGIN, blocks)
        self.assertIn(TOP_END, blocks)
        self.assertIn(TABLE_BEGIN, blocks)
        self.assertIn(TABLE_END, blocks)
        self.assertEqual(blocks, gateway_plan.provider_blocks(gateway_plan.render_provider("", 24680, "scope-zero-re")))

        # Missing closing marker excludes the unclosed block cleanly.
        unclosed = rendered.replace(TABLE_END, "# stripped")
        self.assertEqual(gateway_plan.provider_blocks(unclosed), blocks.split(TABLE_BEGIN)[0])

        # Owned removal checks exact rendered block equality and marker counts.
        cleaned = gateway_plan._owned_provider_removal(rendered, {"port": 24680, "scope": "scope-zero-re"})
        self.assertEqual(cleaned, base)
        with self.assertRaises(ValueError):
            gateway_plan._owned_provider_removal(
                rendered.replace('wire_api = "responses"', 'wire_api = "edited"'),
                {"port": 24680, "scope": "scope-zero-re"},
            )
        with self.assertRaises(ValueError):
            gateway_plan._owned_provider_removal(rendered + f"\n{TOP_BEGIN}\n", {"port": 24680, "scope": "scope-zero-re"})


class ServiceExecSpecUnitTests(unittest.TestCase):
    def setUp(self):
        import service_exec_spec

        self.spec = service_exec_spec
        self.exe = sys.executable
        self.program = SHARED / "context_gateway.py"
        self.state = SHARED.parent / "context-gateway" / "state.json"

    def test_constants_define_distinct_gateway_and_aside_flag_versions(self):
        self.assertEqual(self.spec.GATEWAY_FLAGS_V1, ("-B",))
        self.assertEqual(self.spec.GATEWAY_FLAGS_V2, ("-I", "-B", "-X", "utf8"))
        self.assertEqual(self.spec.ASIDE_FLAGS_V1, ("-I", "-B"))
        self.assertEqual(self.spec.ASIDE_FLAGS_V2, ("-I", "-B", "-X", "utf8"))

    def test_build_and_parse_v1_and_v2_gateway_argv(self):
        exe, prog, state = self.exe, self.program, self.state

        v1 = self.spec.build_gateway_argv(exe, prog, state, version="v1")
        self.assertEqual(v1, [exe, "-B", str(prog), "--config", str(state)])
        parsed_v1 = self.spec.parse_gateway_argv(v1)
        self.assertIsNotNone(parsed_v1)
        self.assertEqual(parsed_v1.executable, exe)
        self.assertEqual(parsed_v1.version, "v1")
        self.assertEqual(parsed_v1.flags, ("-B",))
        self.assertEqual(parsed_v1.program, prog)
        self.assertEqual(parsed_v1.state_path, state)
        self.assertFalse(self.spec.is_current_gateway_spec(parsed_v1))

        v2 = self.spec.build_gateway_argv(exe, prog, state)
        self.assertEqual(v2, [exe, "-I", "-B", "-X", "utf8", str(prog), "--config", str(state)])
        parsed_v2 = self.spec.parse_gateway_argv(v2)
        self.assertIsNotNone(parsed_v2)
        self.assertEqual(parsed_v2.executable, exe)
        self.assertEqual(parsed_v2.version, "v2")
        self.assertEqual(parsed_v2.flags, ("-I", "-B", "-X", "utf8"))
        self.assertEqual(parsed_v2.program, prog)
        self.assertEqual(parsed_v2.state_path, state)
        self.assertTrue(self.spec.is_current_gateway_spec(parsed_v2))

    def test_parse_gateway_argv_strictly_rejects_aside_legacy_and_malformed_shapes(self):
        exe, prog, state = self.exe, str(self.program), str(self.state)

        rejected = [
            # Gateway must reject the six-argument Aside command.
            [exe, "-I", "-B", prog, "--config", state],
            # Reordered or partial v2 flags
            [exe, "-B", "-I", "-X", "utf8", prog, "--config", state],
            [exe, "-I", "-X", "utf8", "-B", prog, "--config", state],
            [exe, "-I", "-B", "-Xutf8", prog, "--config", state],
            [exe, "-I", "-B", "-X", "utf8", "-u", prog, "--config", state],
            [exe, "-I", "-B", "-X", "latin1", prog, "--config", state],
            # Wrong config flag or missing/extra args
            [exe, "-B", prog, "--other-file", state],
            [exe, "-I", "-B", "-X", "utf8", prog, "--other-file", state],
            [exe, "-B", prog, "--config", state, "--extra"],
            [exe, prog, "--config", state],
            [],
            # Relative or non-printable paths
            ["python3.14", "-B", prog, "--config", state],
            [exe, "-I", "-B", "-X", "utf8", "relative/context_gateway.py", "--config", state],
            [exe, "-I", "-B", "-X", "utf8", prog, "--config", "relative/state.json"],
            [exe + "\n", "-I", "-B", "-X", "utf8", prog, "--config", state],
            # Non-sequence / non-string inputs
            None,
            "not-a-list",
            [exe, "-B", Path(prog), "--config", state],
        ]
        for candidate in rejected:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.spec.parse_gateway_argv(candidate))

    def test_build_gateway_argv_validates_version_and_absolute_paths(self):
        exe, prog, state = self.exe, str(self.program), str(self.state)
        for bad in (
            dict(executable=exe, program=prog, state_path=state, version="v3"),
            dict(executable="python3.14", program=prog, state_path=state),
            dict(executable="", program=prog, state_path=state),
            dict(executable=exe, program="relative.py", state_path=state),
            dict(executable=exe, program=prog, state_path="relative.json"),
            dict(executable=exe + "\n", program=prog, state_path=state),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.spec.build_gateway_argv(**bad)


class GatewayExecSpecMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reg = gateway_testing.registered_home(self, self.root)
        self.home_patch = mock.patch.object(gateway_install.Path, "home", return_value=self.root)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        if sys.version_info < (3, 14):
            self.enterContext(mock.patch.object(gateway_install, "_require_gateway_runtime", return_value=None))

    def _seed_082_named_v1(
        self, *, interpreter: str | None = None, running: bool = True,
    ) -> tuple[Path, gateway_testing.FakeEffects]:
        """Create an exact official 0.8.2 installation: named launcher (0o700) + launcher_digest + 5-arg `-B` plist."""
        launcher = self.reg.state_dir / GATEWAY_NAME
        raw_launcher = python_launcher(sys.executable if interpreter is None else interpreter)
        state = json.loads(self.reg.state_path.read_bytes())
        state["launcher_digest"] = digest(raw_launcher)
        self.reg.state_path.write_bytes(json.dumps(state, indent=2).encode())
        plist = plistlib.loads(self.reg.agent.read_bytes())
        plist["ProgramArguments"] = [str(launcher), "-B", str(self.reg.program), "--config", str(self.reg.state_path)]
        self.reg.agent.write_bytes(plistlib.dumps(plist))
        # Use the same launchd fixture for the initial write and subsequent inspection of POSIX permissions.
        effects = gateway_testing.FakeEffects(self.root, running=running, agent=self.reg.agent)
        effects.write(launcher, raw_launcher, 0o700)
        effects.calls.clear()
        installed_payload.update(self.reg.ghost, {"service": gateway_testing.service_section(self.reg)})
        return launcher, effects

    def _snapshot_registration(self) -> dict[Path, bytes]:
        paths = [self.reg.agent, self.reg.state_path, installed_payload.path(self.reg.ghost)]
        launcher = self.reg.state_dir / GATEWAY_NAME
        if launcher.exists():
            paths.append(launcher)
        return {p: p.read_bytes() for p in paths if p.is_file()}

    def _make_fake_python_probe_shim(self, name: str, payload: dict) -> Path:
        script = self.root / "fake-pythons" / name
        script.parent.mkdir(parents=True, exist_ok=True)
        body = f"#!/bin/sh\nprintf '%s\\n' '{json.dumps(payload)}'\nexit 0\n"
        script.write_text(body, encoding="utf-8")
        if os.name == "posix":
            script.chmod(0o755)
        return script

    def test_install_plan_generates_v2_eight_arg_plist(self):
        args = (self.reg.codex, self.reg.ledger, self.reg.state_dir, self.reg.agent)
        active = [True]
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_service_state", side_effect=lambda _: "running" if active[0] else "absent"), \
             mock.patch.object(gateway_install, "_start_service", side_effect=lambda *_: active.__setitem__(0, True)), \
             mock.patch.object(gateway_install, "_stop_service", side_effect=lambda _: active.__setitem__(0, False)), \
             mock.patch.object(gateway_install, "_ready", return_value=True):
            result = gateway_install.install(*args)
        self.assertEqual(result["status"], "installed")
        launcher = self.reg.state_dir / GATEWAY_NAME
        argv = plistlib.loads(self.reg.agent.read_bytes())["ProgramArguments"]
        self.assertEqual(
            argv,
            [str(launcher), "-I", "-B", "-X", "utf8", str(self.reg.program), "--config", str(self.reg.state_path)],
        )

    def test_validate_launcher_rejects_aside_legacy_six_arg_plist(self):
        launcher, io_adapter = self._seed_082_named_v1()
        plist = plistlib.loads(self.reg.agent.read_bytes())
        plist["ProgramArguments"] = [
            str(launcher), "-I", "-B", str(self.reg.program), "--config", str(self.reg.state_path),
        ]
        self.reg.agent.write_bytes(plistlib.dumps(plist))
        installed_payload.update(self.reg.ghost, {"service": gateway_testing.service_section(self.reg)})
        observed = gateway_inventory.registration(self.reg.service(), io_adapter, include_config=False)
        with self.assertRaises(GatewayBlocked):
            gateway_plan.validate_launcher(observed, self.reg.service())

    def test_082_named_v1_upgrades_to_v2_without_returning_none_or_self_exec(self):
        original_python = sys.executable
        launcher, io_adapter = self._seed_082_named_v1(interpreter=original_python)
        original_launcher_bytes = launcher.read_bytes()
        original_state = json.loads(self.reg.state_path.read_bytes())

        observed = gateway_inventory.registration(self.reg.service(), io_adapter, include_config=False)

        # A matching launcher digest still requires upgrading the five-argument v1 plist.
        plan = gateway_plan.launcher_plan(
            observed,
            self.reg.service(),
            domain="gui/501",
            now="2026-12-26T00:00:00+00:00",
        )
        self.assertIsNotNone(plan)

        # Refusing self-exec when someone passes launcher.path as interpreter!
        with self.assertRaises(GatewayBlocked):
            gateway_plan.launcher_plan(
                observed,
                self.reg.service(),
                domain="gui/501",
                now="2026-12-26T00:00:00+00:00",
                interpreter=str(launcher),
            )

        # Execute full install_launcher migration on the 0.8.2 fixture.
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            result = gateway_install.install_launcher(apply_changes=True)
        self.assertEqual(result["status"], "installed")
        self.assertTrue(io_adapter.running)
        self.assertEqual(io_adapter.service_calls(), ["stop", "start", "ready"])

        # Plist upgraded to v2 8-arg; launcher preserved original python and NEVER self-execs!
        argv = plistlib.loads(self.reg.agent.read_bytes())["ProgramArguments"]
        self.assertEqual(
            argv,
            [str(launcher), "-I", "-B", "-X", "utf8", str(self.reg.program), "--config", str(self.reg.state_path)],
        )
        self.assertEqual(launcher.read_bytes(), original_launcher_bytes)
        self.assertNotIn(str(launcher).encode(), launcher.read_bytes())
        self.assertIn(original_python.encode(), launcher.read_bytes())
        self.assertEqual(json.loads(self.reg.state_path.read_bytes())["launcher_digest"], original_state["launcher_digest"])

        # Repeating install_launcher on upgraded v2 + launcher_digest returns unchanged with zero service calls.
        io_adapter.calls.clear()
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            second = gateway_install.install_launcher(apply_changes=True)
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(io_adapter.calls, [])

    def test_082_named_v1_with_explicit_interpreter_rebuilds_launcher_and_digest(self):
        launcher, io_adapter = self._seed_082_named_v1(interpreter=str(self.root / "opt/old/python3.14"))
        observed = gateway_inventory.registration(self.reg.service(), io_adapter, include_config=False)
        new_python = str(self.root / "opt/new/python3.14")

        plan = gateway_plan.launcher_plan(
            observed,
            self.reg.service(),
            domain="gui/501",
            now="2026-12-26T00:00:00+00:00",
            interpreter=new_python,
        )
        self.assertIsNotNone(plan)
        expected_launcher_raw = python_launcher(new_python)
        self.assertEqual(plan.candidate["launcher_digest"], digest(expected_launcher_raw))
        staged_by_path = {m.before.path: m for m in plan.staged}
        self.assertEqual(staged_by_path[launcher].after, expected_launcher_raw)
        self.assertEqual(
            plistlib.loads(staged_by_path[self.reg.agent].after)["ProgramArguments"],
            [str(launcher), "-I", "-B", "-X", "utf8", str(self.reg.program), "--config", str(self.reg.state_path)],
        )

    def test_install_prefers_stable_launch_path_over_homebrew_cellar_versioned_path(self):
        fake_brew = self.root / "homebrew"
        cellar_exe = fake_brew / "Cellar" / "python@3.14" / "3.14.8_1" / "bin" / "python3.14"
        cellar_exe.parent.mkdir(parents=True)
        cellar_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cellar_exe.chmod(0o755)
        stable_bin = fake_brew / "bin" / "python3.14"
        stable_bin.parent.mkdir(parents=True)
        fixture_symlink(stable_bin, cellar_exe)

        args = (self.reg.codex, self.reg.ledger, self.reg.state_dir, self.reg.agent)
        active = [True]
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install.sys, "executable", str(cellar_exe)), \
             mock.patch.object(gateway_install, "_service_state", side_effect=lambda _: "running" if active[0] else "absent"), \
             mock.patch.object(gateway_install, "_start_service", side_effect=lambda *_: active.__setitem__(0, True)), \
             mock.patch.object(gateway_install, "_stop_service", side_effect=lambda _: active.__setitem__(0, False)), \
             mock.patch.object(gateway_install, "_ready", return_value=True):
            result = gateway_install.install(*args)
        self.assertEqual(result["status"], "installed")
        launcher = self.reg.state_dir / GATEWAY_NAME
        self.assertEqual(launcher.read_bytes(), python_launcher(str(stable_bin)))

    def test_linked_state_preservation_for_direct_v1_named_v1_and_named_v2(self):
        # 1. Direct-Python v1 + symlinked state.json -> linked-state
        target = self.reg.state_path.rename(self.root / "linked-direct-v1.json")
        fixture_symlink(self.reg.state_path, target)
        io_adapter = gateway_testing.FakeEffects(self.root, agent=self.reg.agent)
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            res = gateway_install.install_launcher(apply_changes=True, runtime_root=self.reg.runtime_root)
        self.assertEqual(res["status"], "linked-state")
        self.assertTrue(self.reg.state_path.is_symlink())
        self.assertEqual(io_adapter.calls, [])

        # Restore regular state to seed 0.8.2 named v1, then symlink it.
        self.reg.state_path.unlink()
        target.rename(self.reg.state_path)
        _, io_adapter = self._seed_082_named_v1(running=False)
        target2 = self.reg.state_path.rename(self.root / "linked-named-v1.json")
        fixture_symlink(self.reg.state_path, target2)
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            res2 = gateway_install.install_launcher(apply_changes=True, runtime_root=self.reg.runtime_root)
        # Named v1 on linked state still defers v2 upgrade as linked-state without mutating link or plist!
        self.assertEqual(res2["status"], "linked-state")
        self.assertTrue(self.reg.state_path.is_symlink())
        self.assertEqual(io_adapter.calls, [])

        # Restore regular state, upgrade to v2, then symlink it -> unchanged.
        self.reg.state_path.unlink()
        target2.rename(self.reg.state_path)
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            upgraded = gateway_install.install_launcher(apply_changes=True, runtime_root=self.reg.runtime_root)
        self.assertEqual(upgraded["status"], "installed")
        io_adapter.calls.clear()
        target3 = self.reg.state_path.rename(self.root / "linked-named-v2.json")
        fixture_symlink(self.reg.state_path, target3)
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            res3 = gateway_install.install_launcher(apply_changes=True, runtime_root=self.reg.runtime_root)
        self.assertEqual(res3["status"], "unchanged")
        self.assertTrue(self.reg.state_path.is_symlink())
        self.assertEqual(io_adapter.calls, [])

    def test_parse_launcher_interpreter_extracts_target_and_rejects_malformed_scripts(self):
        for name in (
            "opt/homebrew/opt/python@3.14/bin/python3.14",
            "Applications/My Python 3.14/bin/python3.14",
            "Users/o'malley/venv/bin/python3.14",
        ):
            target = str(self.root / name)
            with self.subTest(target=target):
                raw = python_launcher(target)
                self.assertEqual(gateway_plan.parse_launcher_interpreter(raw), target)

        for malformed in (
            None,
            b"",
            b"#!/bin/bash\nexec /usr/bin/python3.14 \"$@\"\n",
            b"#!/bin/sh\nexec python3.14 \"$@\"\n",
            b"#!/bin/sh\nexec /usr/bin/python3.14 -B \"$@\"\n",
            b"#!/bin/sh\nexec /usr/bin/python3.14 $@\n",
            b"#!/bin/sh\nexec /usr/bin/python3.14 \"$@\"\necho extra\n",
            b"#!/bin/sh\nexec '' \"$@\"\n",
            b"#!/bin/sh\nexec '/unterminated \"$@\"\n",
            b"\xff\xfe",
        ):
            with self.subTest(malformed=malformed):
                self.assertIsNone(gateway_plan.parse_launcher_interpreter(malformed))

    def test_082_named_v1_missing_python_refuses_migration_and_preserves_registration(self):
        missing_python = str(self.root / "removed-python" / "python3.14")
        launcher, io_adapter = self._seed_082_named_v1(interpreter=missing_python, running=False)
        before = self._snapshot_registration()

        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            for apply_changes in (False, True):
                with self.subTest(apply_changes=apply_changes), self.assertRaises(GatewayBlocked) as blocked:
                    gateway_install.install_launcher(apply_changes=apply_changes)
                self.assertEqual((blocked.exception.exit_code, blocked.exception.code), (2, "GATEWAY_PRECONDITION"))
                self.assertIn("missing", str(blocked.exception))

            with mock.patch.object(gateway_participant.sys, "platform", "darwin"), \
                 self.assertRaises(GatewayBlocked) as participant_blocked:
                gateway_participant.upgrade_launcher(self.reg.runtime_root)
            self.assertEqual(
                (participant_blocked.exception.exit_code, participant_blocked.exception.code),
                (2, "GATEWAY_PRECONDITION"),
            )

        self.assertEqual(io_adapter.calls, [])
        self.assertEqual(self._snapshot_registration(), before)
        self.assertEqual(
            plistlib.loads(self.reg.agent.read_bytes())["ProgramArguments"],
            [str(launcher), "-B", str(self.reg.program), "--config", str(self.reg.state_path)],
        )

    @unittest.skipUnless(os.name == "posix", "POSIX executable shim required")
    def test_082_named_v1_below_314_and_missing_zstd_refuse_migration_preserving_registration(self):
        cases = (
            (
                "python-3.12",
                {"version": [3, 12, 9], "isolated": True, "utf8": True, "zstd": False, "zstd_error": "ModuleNotFoundError"},
                "3.14",
            ),
            (
                "python-3.14-no-zstd",
                {"version": [3, 14, 1], "isolated": True, "utf8": True, "zstd": False, "zstd_error": "ModuleNotFoundError"},
                "zstd",
            ),
            (
                "python-3.14-no-isolated",
                {"version": [3, 14, 1], "isolated": False, "utf8": True, "zstd": True, "zstd_error": ""},
                "isolated",
            ),
        )
        for name, payload, expected_token in cases:
            with self.subTest(case=name):
                shim = self._make_fake_python_probe_shim(name, payload)
                launcher, io_adapter = self._seed_082_named_v1(interpreter=str(shim), running=False)
                before = self._snapshot_registration()
                with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
                     mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
                    with self.assertRaises(GatewayBlocked) as blocked:
                        gateway_install.install_launcher(apply_changes=True)
                    self.assertIn(expected_token, str(blocked.exception))
                    with mock.patch.object(gateway_participant.sys, "platform", "darwin"), \
                         self.assertRaises(GatewayBlocked) as p_blocked:
                        gateway_participant.upgrade_launcher(self.reg.runtime_root)
                    self.assertIn(expected_token, str(p_blocked.exception))
                self.assertEqual(io_adapter.calls, [])
                self.assertEqual(self._snapshot_registration(), before)
                self.assertEqual(
                    plistlib.loads(self.reg.agent.read_bytes())["ProgramArguments"][0:2],
                    [str(launcher), "-B"],
                )

    @unittest.skipUnless(os.name == "posix", "POSIX executable shim required")
    def test_direct_v1_missing_or_incompatible_python_refuses_migration_preserving_registration(self):
        fake_py312 = self._make_fake_python_probe_shim(
            "direct-py312",
            {"version": [3, 12, 8], "isolated": True, "utf8": True},
        )
        for bad_python, expected_token in (
            (str(self.root / "gone" / "python3.14"), "missing"),
            (str(fake_py312), "3.14"),
        ):
            with self.subTest(bad_python=bad_python):
                plist = plistlib.loads(self.reg.agent.read_bytes())
                plist["ProgramArguments"] = [bad_python, "-B", str(self.reg.program), "--config", str(self.reg.state_path)]
                self.reg.agent.write_bytes(plistlib.dumps(plist))
                installed_payload.update(self.reg.ghost, {"service": gateway_testing.service_section(self.reg)})
                before = self._snapshot_registration()
                io_adapter = gateway_testing.FakeEffects(self.root, running=False, agent=self.reg.agent)
                with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
                     mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
                    with self.assertRaises(GatewayBlocked) as blocked:
                        gateway_install.install_launcher(apply_changes=True)
                    self.assertIn(expected_token, str(blocked.exception))
                    with mock.patch.object(gateway_participant.sys, "platform", "darwin"), \
                         self.assertRaises(GatewayBlocked):
                        gateway_participant.upgrade_launcher(self.reg.runtime_root)
                self.assertEqual(io_adapter.calls, [])
                self.assertFalse((self.reg.state_dir / GATEWAY_NAME).exists())
                self.assertEqual(self._snapshot_registration(), before)

    @unittest.skipUnless(sys.version_info >= (3, 14), "requires real Python 3.14+ with compression.zstd")
    def test_082_named_v1_valid_python314_with_zstd_migrates_cleanly_via_participant(self):
        launcher, io_adapter = self._seed_082_named_v1(interpreter=sys.executable)
        original_launcher_bytes = launcher.read_bytes()
        original_digest = json.loads(self.reg.state_path.read_bytes())["launcher_digest"]

        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_participant.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            gateway_participant.upgrade_launcher(self.reg.runtime_root)

        argv = plistlib.loads(self.reg.agent.read_bytes())["ProgramArguments"]
        self.assertEqual(
            argv,
            [str(launcher), "-I", "-B", "-X", "utf8", str(self.reg.program), "--config", str(self.reg.state_path)],
        )
        self.assertEqual(launcher.read_bytes(), original_launcher_bytes)
        self.assertNotIn(str(launcher).encode(), launcher.read_bytes())
        self.assertEqual(json.loads(self.reg.state_path.read_bytes())["launcher_digest"], original_digest)
        self.assertEqual(io_adapter.service_calls(), ["stop", "start", "ready"])

        # Re-running automatic migration is now a no-op with zero service calls.
        io_adapter.calls.clear()
        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_participant.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter):
            gateway_participant.upgrade_launcher(self.reg.runtime_root)
        self.assertEqual(io_adapter.calls, [])

    def test_082_named_v1_self_exec_launcher_is_blocked_without_probing(self):
        launcher = self.reg.state_dir / GATEWAY_NAME
        _, io_adapter = self._seed_082_named_v1(interpreter=str(launcher), running=False)
        before = self._snapshot_registration()

        with mock.patch.object(gateway_install.sys, "platform", "darwin"), \
             mock.patch.object(gateway_install, "_effects", return_value=io_adapter), \
             mock.patch.object(gateway_install.runtime_resolver, "probe_python_capability", side_effect=AssertionError("must not probe self-exec launcher")):
            with self.assertRaisesRegex(GatewayBlocked, "must not exec itself"):
                gateway_install.install_launcher(apply_changes=True)
        self.assertEqual(io_adapter.calls, [])
        self.assertEqual(self._snapshot_registration(), before)


class GatewayParticipantObservationAndSeparationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reg = gateway_testing.registered_home(self, self.root)

    def _write_agent_argv(self, argv):
        plist = plistlib.loads(self.reg.agent.read_bytes())
        plist["ProgramArguments"] = argv
        self.reg.agent.write_bytes(plistlib.dumps(plist))

    def test_loaded_service_observes_v1_and_v2_and_rejects_aside_legacy_six_arg(self):
        launcher = self.reg.state_dir / GATEWAY_NAME

        # 1. Legacy 5-arg `-B`
        self._write_agent_argv([sys.executable, "-B", str(self.reg.program), "--config", str(self.reg.state_path)])
        seen_v1 = gateway_participant.loaded_service(
            effects=gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent),
            platform="darwin",
        )
        self.assertEqual((seen_v1.state, seen_v1.program, seen_v1.state_path), ("loaded", self.reg.program, self.reg.state_path))

        # 2. New 8-arg `-I -B -X utf8`
        self._write_agent_argv([
            str(launcher), "-I", "-B", "-X", "utf8", str(self.reg.program), "--config", str(self.reg.state_path),
        ])
        seen_v2 = gateway_participant.loaded_service(
            effects=gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent),
            platform="darwin",
        )
        self.assertEqual((seen_v2.state, seen_v2.program, seen_v2.state_path), ("loaded", self.reg.program, self.reg.state_path))

        # Reject the legacy six-argument Aside command.
        self._write_agent_argv([
            str(launcher), "-I", "-B", str(self.reg.program), "--config", str(self.reg.state_path),
        ])
        seen_aside = gateway_participant.loaded_service(
            effects=gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent),
            platform="darwin",
        )
        self.assertEqual(seen_aside.state, "unreadable")
        self.assertIsNone(seen_aside.program)
        self.assertIsNone(seen_aside.state_path)

        # 4. v2 8-arg with non-gateway script name yields loaded program but no state_path
        other_prog = self.root / "other_service.py"
        self._write_agent_argv([
            str(launcher), "-I", "-B", "-X", "utf8", str(other_prog), "--config", str(self.reg.state_path),
        ])
        seen_other = gateway_participant.loaded_service(
            effects=gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent),
            platform="darwin",
        )
        self.assertEqual((seen_other.state, seen_other.program, seen_other.state_path), ("loaded", other_prog, None))

    def test_prepare_ledger_retarget_preserves_logical_symlink_and_updates_target_content(self):
        # Linked state.json keeps logical symlink path in prepared changes while updating ledger_root.
        target = self.reg.state_path.rename(self.root / "external-state.json")
        fixture_symlink(self.reg.state_path, target)
        effects = gateway_testing.FakeEffects(self.root, running=False, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="darwin",
        )
        new_ledger = (self.root / "moved-ledger").resolve()
        changes, updated_service = participant.prepare_ledger_retarget(self.reg.ledger.resolve(), new_ledger)
        self.assertIn(self.reg.state_path, changes)
        self.assertTrue(self.reg.state_path.is_symlink())
        new_state = json.loads(changes[self.reg.state_path])
        self.assertEqual(new_state["ledger_root"], str(new_ledger))
        self.assertEqual(updated_service["state_digest"], digest(changes[self.reg.state_path]))

        # Tampering the target blocks retargeting cleanly.
        target.write_bytes(target.read_bytes() + b" ")
        with self.assertRaises(GatewayBlocked):
            participant.prepare_ledger_retarget(self.reg.ledger.resolve(), new_ledger)

    def test_core_publish_commit_stays_distinct_from_launcher_upgrade_failure(self):
        # After Core publish commits, an upgrade_launcher failure reports launcher error distinctly without rolling back Core.
        marker = self.reg.shared / "committed-marker.txt"

        def fake_publish(_ctx, _targets):
            marker.write_text("core-committed\n", encoding="utf-8")
            return transaction.ToolResult(0)

        stderr = io.StringIO()
        stdout = io.StringIO()
        with mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.object(transaction.locations, "home", return_value=self.root), \
             mock.patch.object(transaction.locations, "runtime_root", return_value=self.reg.runtime_root), \
             mock.patch.object(transaction, "record_source", return_value={"commit": "b" * 40}), \
             mock.patch.object(transaction, "publish", side_effect=fake_publish), \
             mock.patch.object(
                 gateway_install,
                 "install_launcher",
                 side_effect=GatewayFailure("Candidate service is not ready", phase="readiness", restored=True),
             ), \
             contextlib.redirect_stdout(stdout), \
             contextlib.redirect_stderr(stderr):
            ok = transaction.sync_runtime_shared(None)
        self.assertFalse(ok)
        self.assertEqual(marker.read_text(encoding="utf-8"), "core-committed\n")
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertIn("Runtime published, but the gateway launcher update failed", combined)
        self.assertIn("GATEWAY_OPERATION_RESTORED", combined)


if __name__ == "__main__":
    unittest.main()
