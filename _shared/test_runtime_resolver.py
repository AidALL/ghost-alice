#!/usr/bin/env python3
"""Tests for unified host-isolated runtime resolution and thin bootstrap guards."""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from unittest import mock

SHARED_DIR = Path(__file__).resolve().parent
REPO_ROOT = SHARED_DIR.parent
sys.path.insert(0, str(SHARED_DIR))

import runtime_config  # noqa: E402


def _make_executable(path: Path) -> None:
    if os.name != "nt":
        path.chmod(path.stat().st_mode | 0o700)


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


class TestRuntimeResolverContracts(unittest.TestCase):
    def test_zero_regex_and_shared_layer_imports(self) -> None:
        resolver_path = SHARED_DIR / "runtime_resolver.py"
        config_path = SHARED_DIR / "runtime_config.py"
        self.assertTrue(resolver_path.is_file(), "runtime_resolver.py must exist")

        resolver_imports = _imported_names(resolver_path)
        config_imports = _imported_names(config_path)
        self.assertNotIn("re", resolver_imports)
        self.assertNotIn("re", config_imports)

        non_stdlib = resolver_imports - set(sys.stdlib_module_names) - {"__future__"}
        self.assertLessEqual(
            non_stdlib,
            {"install_destination", "codex_config_toml", "native_transcript"},
        )

    def test_constants_and_frozen_dataclasses(self) -> None:
        import runtime_resolver

        self.assertEqual(
            runtime_resolver.CONSUMER_REQUIREMENTS,
            {
                "core": (3, 11),
                "hooks": (3, 11),
                "aside": (3, 11),
                "antigravity": (3, 11),
                "gateway": (3, 14),
            },
        )
        self.assertEqual(
            runtime_resolver.WINDOWS_EXEC_CLASSES,
            frozenset(
                {
                    "regular_executable",
                    "app_execution_alias",
                    "store_redirector",
                    "registered_provider",
                    "unknown",
                }
            ),
        )
        self.assertEqual(runtime_resolver.IO_REPARSE_TAG_APPEXECLINK, 0x8000001B)

        py_binding = runtime_resolver.PythonRuntimeBinding(
            consumer="core",
            launch_path="/opt/homebrew/bin/python3",
            resolved_path="/opt/homebrew/Cellar/python@3.14/3.14.8_1/bin/python3",
            version=(3, 14, 8),
            provider="homebrew",
            executable_identity="sha256:abc",
            selection_source="system_path",
            registered_status="absent",
        )
        node_binding = runtime_resolver.NodeRuntimeBinding(
            platform="claude",
            launch_path="/opt/homebrew/bin/node",
            resolved_path="/opt/homebrew/Cellar/node/26.7.0/bin/node",
            provider="homebrew",
            selection_source="system_path",
            registered_status="absent",
        )
        self.assertTrue(dataclasses.is_dataclass(py_binding))
        self.assertTrue(dataclasses.is_dataclass(node_binding))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            py_binding.consumer = "gateway"  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            node_binding.platform = "codex"  # type: ignore[misc]


class TestWindowsExecutableClassification(unittest.TestCase):
    def test_unverified_windowsapps_python_alias_is_unknown_and_never_probed(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            alias = Path(tmp) / "Microsoft" / "WindowsApps" / "python3.14.exe"
            alias.parent.mkdir(parents=True)
            alias.touch()
            _make_executable(alias)
            for provider in (None, "Unrecognized.Python"):
                with self.subTest(provider=provider):
                    self.assertEqual(runtime_resolver.classify_windows_executable(
                        alias, platform_name="win32",
                        win32_tag_fn=lambda _: runtime_resolver.IO_REPARSE_TAG_APPEXECLINK,
                        appx_provider_fn=lambda _: provider,
                    ), "unknown")
            with (
                mock.patch.object(runtime_resolver, "classify_windows_executable", return_value="unknown"),
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "")) as run,
                mock.patch.object(runtime_resolver, "_scan_dir_for_pythons", return_value=[alias]),
            ):
                with self.subTest(entry="probe"):
                    result = runtime_resolver.probe_python_capability(alias)
                    self.assertEqual(result, (False, None, "unknown"))
                    run.assert_not_called()
                for source in ("explicit_path", "registered_path", "path"):
                    with self.subTest(entry=source):
                        probe = mock.Mock(return_value=(True, (3, 14, 0), "ok"))
                        binding = runtime_resolver.resolve_python_runtime(
                            env={"PATH": str(alias.parent) if source == "path" else ""},
                            search_system_paths=False, probe_fn=probe,
                            **({source: alias} if source != "path" else {}),
                        )
                        self.assertIsNone(binding.version)
                        probe.assert_not_called()

    def test_five_way_classification_without_executing_stubs(self) -> None:
        import runtime_resolver

        tag = runtime_resolver.IO_REPARSE_TAG_APPEXECLINK
        reparse_attr = 0x00000400

        zero_alias_stat = types.SimpleNamespace(
            st_size=0,
            st_mode=stat.S_IFREG | 0o644,
            st_reparse_tag=tag,
            st_file_attributes=reparse_attr,
        )
        regular_stat = types.SimpleNamespace(
            st_size=98304,
            st_mode=stat.S_IFREG | 0o755,
            st_reparse_tag=0,
            st_file_attributes=0x20,
        )
        dir_stat = types.SimpleNamespace(
            st_size=0,
            st_mode=stat.S_IFDIR | 0o755,
            st_reparse_tag=0,
            st_file_attributes=0x10,
        )

        with mock.patch.object(
            subprocess,
            "run",
            side_effect=AssertionError("classification must never execute target binaries"),
        ):
            # 1. Working app execution alias: WindowsApps\pwsh.exe (Microsoft.PowerShell)
            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(r"C:\Users\ray\AppData\Local\Microsoft\WindowsApps\pwsh.exe"),
                    platform_name="win32",
                    lstat_fn=lambda _p: zero_alias_stat,
                    win32_tag_fn=lambda _p: (reparse_attr, tag),
                    appx_provider_fn=lambda _p: "Microsoft.PowerShell",
                ),
                "app_execution_alias",
            )

            # 2. Store redirector: WindowsApps\python3.exe (Microsoft.DesktopAppInstaller)
            for name in ("python.exe", "python3.exe"):
                with self.subTest(stub=name):
                    self.assertEqual(
                        runtime_resolver.classify_windows_executable(
                            Path(rf"C:\Users\ray\AppData\Local\Microsoft\WindowsApps\{name}"),
                            platform_name="win32",
                            lstat_fn=lambda _p: zero_alias_stat,
                            win32_tag_fn=lambda _p: (reparse_attr, tag),
                            appx_provider_fn=lambda _p: "Microsoft.DesktopAppInstaller",
                        ),
                        "store_redirector",
                    )
                    # An unreadable provider cannot establish a Store redirector.
                    self.assertEqual(
                        runtime_resolver.classify_windows_executable(
                            Path(rf"C:\Users\ray\AppData\Local\Microsoft\WindowsApps\{name}"),
                            platform_name="win32",
                            lstat_fn=lambda _p: zero_alias_stat,
                            win32_tag_fn=lambda _p: (reparse_attr, tag),
                            appx_provider_fn=lambda _p: None,
                        ),
                        "unknown",
                    )

            # Real Store-installed Python alias (provider is PythonSoftwareFoundation, not DesktopAppInstaller)
            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(r"C:\Users\ray\AppData\Local\Microsoft\WindowsApps\python3.exe"),
                    platform_name="win32",
                    lstat_fn=lambda _p: zero_alias_stat,
                    win32_tag_fn=lambda _p: (reparse_attr, tag),
                    appx_provider_fn=lambda _p: "PythonSoftwareFoundation.Python.3.12",
                ),
                "app_execution_alias",
            )

            # 3. Registered provider inside versioned WindowsApps package folder
            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(
                        r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1218.6710.0_x64__p2nqjtguan5pa\app\node.exe"
                    ),
                    platform_name="win32",
                    lstat_fn=lambda _p: regular_stat,
                    win32_tag_fn=lambda _p: (0x20, 0),
                    appx_provider_fn=lambda _p: "OpenAI.Codex",
                ),
                "registered_provider",
            )

            # 4. Regular executable
            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(r"C:\Python312\python.exe"),
                    platform_name="win32",
                    lstat_fn=lambda _p: regular_stat,
                    win32_tag_fn=lambda _p: (0x20, 0),
                ),
                "regular_executable",
            )

            # 5. Unknown (missing or directory)
            def _missing(_p: Path) -> object:
                raise FileNotFoundError(_p)

            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(r"C:\Missing\python.exe"),
                    platform_name="win32",
                    lstat_fn=_missing,
                    win32_tag_fn=lambda _p: None,
                ),
                "unknown",
            )
            self.assertEqual(
                runtime_resolver.classify_windows_executable(
                    Path(r"C:\Python312"),
                    platform_name="win32",
                    lstat_fn=lambda _p: dir_stat,
                    win32_tag_fn=lambda _p: (0x10, 0),
                ),
                "unknown",
            )


class TestEphemeralAndStablePaths(unittest.TestCase):
    def test_ephemeral_versioned_path_detection(self) -> None:
        import runtime_resolver

        ephemeral = (
            Path("/opt/homebrew/Cellar/python@3.14/3.14.8_1/bin/python3.14"),
            Path("/usr/local/Cellar/node/26.7.0/bin/node"),
            Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1218.5643.0_x64__p2nq\app\node.exe"),
            Path("/Users/ray/.pyenv/shims/python3"),
            Path("/tmp/scratch-work/.venv/bin/python3"),
            Path(r"C:\Users\ray\AppData\Local\Temp\job\venv\Scripts\python.exe"),
        )
        for path in ephemeral:
            with self.subTest(ephemeral=str(path)):
                self.assertTrue(runtime_resolver.is_ephemeral_versioned_path(path))

        stable = (
            Path("/opt/homebrew/bin/python3"),
            Path("/opt/homebrew/bin/node"),
            Path("/opt/homebrew/opt/python@3.14/bin/python3.14"),
            Path("/usr/local/bin/node"),
            Path("/usr/bin/python3"),
            Path(r"C:\Program Files\nodejs\node.exe"),
            Path(r"C:\Users\ray\AppData\Local\Microsoft\WindowsApps\pwsh.exe"),
        )
        for path in stable:
            with self.subTest(stable=str(path)):
                self.assertFalse(runtime_resolver.is_ephemeral_versioned_path(path))

    def test_temp_dir_with_pyvenv_cfg_is_detected_as_ephemeral_while_plain_temp_fixture_is_not(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain_node = root / "runtime" / "node"
            plain_node.parent.mkdir(parents=True)
            plain_node.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertFalse(runtime_resolver.is_ephemeral_versioned_path(plain_node))

            custom_venv = root / "myenv"
            (custom_venv / "bin").mkdir(parents=True)
            (custom_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            venv_python = custom_venv / "bin" / "python3"
            venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertTrue(runtime_resolver.is_ephemeral_versioned_path(venv_python))

    def test_stable_launch_path_preserves_stable_symlink_and_upgrades_matching_cellar_path(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cellar_node = root / "opt" / "homebrew" / "Cellar" / "node" / "26.7.0" / "bin" / "node"
            cellar_node.parent.mkdir(parents=True)
            cellar_node.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(cellar_node)

            stable_link = root / "opt" / "homebrew" / "bin" / "node"
            stable_link.parent.mkdir(parents=True)
            try:
                stable_link.symlink_to(cellar_node)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            # Given stable symlink, keep stable symlink (do not dereference to Cellar)
            self.assertEqual(runtime_resolver.stable_launch_path(stable_link), stable_link)
            # Given Cellar path whose stable sibling points to samefile, return stable link
            self.assertEqual(runtime_resolver.stable_launch_path(cellar_node), stable_link)

            # When stable link points to a DIFFERENT binary, do NOT silently substitute versions
            other_node = root / "opt" / "homebrew" / "Cellar" / "node" / "24.21.0" / "bin" / "node"
            other_node.parent.mkdir(parents=True)
            other_node.write_text("#!/bin/sh\n# different\n", encoding="utf-8")
            _make_executable(other_node)
            self.assertEqual(runtime_resolver.stable_launch_path(other_node), other_node)


class TestPythonCapabilityAndResolution(unittest.TestCase):
    def test_probe_python_capability_enforces_consumer_split_and_gateway_zstd(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            fake_py = Path(tmp) / "python3"
            fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(fake_py)

            # 3.11 passes core, fails gateway
            proc_311 = subprocess.CompletedProcess(
                [],
                0,
                json.dumps({"version": [3, 11, 9], "isolated": True, "utf8": True}),
                "",
            )
            with mock.patch.object(runtime_resolver.subprocess, "run", return_value=proc_311) as run_mock:
                ok_core, ver_core, _ = runtime_resolver.probe_python_capability(fake_py, consumer="core")
                self.assertTrue(ok_core)
                self.assertEqual(ver_core, (3, 11, 9))
                called_argv = run_mock.call_args.args[0]
                self.assertEqual(called_argv[:5], [str(fake_py), "-I", "-B", "-X", "utf8"])

                ok_gw, ver_gw, detail_gw = runtime_resolver.probe_python_capability(fake_py, consumer="gateway")
                self.assertFalse(ok_gw)
                self.assertEqual(ver_gw, (3, 11, 9))
                self.assertIn("3.14", detail_gw)

            # 3.14 without working zstd fails gateway, passes core
            proc_314_no_zstd = subprocess.CompletedProcess(
                [],
                0,
                json.dumps(
                    {
                        "version": [3, 14, 2],
                        "isolated": True,
                        "utf8": True,
                        "zstd": False,
                        "zstd_error": "ModuleNotFoundError",
                    }
                ),
                "",
            )
            with mock.patch.object(runtime_resolver.subprocess, "run", return_value=proc_314_no_zstd):
                ok_core, _, _ = runtime_resolver.probe_python_capability(fake_py, consumer="core")
                self.assertTrue(ok_core)
                ok_gw, ver_gw, detail_gw = runtime_resolver.probe_python_capability(fake_py, consumer="gateway")
                self.assertFalse(ok_gw)
                self.assertEqual(ver_gw, (3, 14, 2))
                self.assertIn("zstd", detail_gw)

            # 3.14 with working zstd passes gateway
            proc_314_ok = subprocess.CompletedProcess(
                [],
                0,
                json.dumps({"version": [3, 14, 8], "isolated": True, "utf8": True, "zstd": True, "zstd_error": ""}),
                "",
            )
            with mock.patch.object(runtime_resolver.subprocess, "run", return_value=proc_314_ok):
                ok_gw, ver_gw, detail_gw = runtime_resolver.probe_python_capability(fake_py, consumer="gateway")
                self.assertTrue(ok_gw)
                self.assertEqual(ver_gw, (3, 14, 8))
                self.assertEqual(detail_gw, "ok")

            with self.assertRaises(ValueError):
                runtime_resolver.probe_python_capability(fake_py, consumer="unknown_consumer")

    def test_real_interpreter_probe_on_current_python(self) -> None:
        import runtime_resolver

        ok, ver, detail = runtime_resolver.probe_python_capability(Path(sys.executable), consumer="core")
        self.assertTrue(ok, detail)
        self.assertEqual(ver, sys.version_info[:3])
        if sys.version_info >= (3, 14):
            ok_gw, ver_gw, detail_gw = runtime_resolver.probe_python_capability(
                Path(sys.executable), consumer="gateway"
            )
            self.assertTrue(ok_gw, detail_gw)
            self.assertEqual(ver_gw, sys.version_info[:3])

    def test_explicit_user_selection_priority_and_missing_preservation(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            explicit_py = root / "explicit" / "python3"
            registered_py = root / "registered" / "python3"
            path_dir = root / "bin"
            path_py = path_dir / "python3"
            for candidate in (explicit_py, registered_py, path_py):
                candidate.parent.mkdir(parents=True, exist_ok=True)
                candidate.write_text("#!/bin/sh\n", encoding="utf-8")
                _make_executable(candidate)

            versions = {
                explicit_py.resolve(): (3, 13, 1),
                registered_py.resolve(): (3, 12, 4),
                path_py.resolve(): (3, 14, 0),
            }

            def fake_probe(exe: Path, *, consumer: str = "core"):
                ver = versions.get(exe.resolve())
                if ver is None:
                    return (False, None, "missing")
                req = runtime_resolver.CONSUMER_REQUIREMENTS[consumer]
                if ver[:2] < req:
                    return (False, ver, f"version_too_old:{ver[0]}.{ver[1]}.{ver[2]}<{req[0]}.{req[1]}")
                return (True, ver, "ok")

            env = {"PATH": str(path_dir), "GHOST_ALICE_TEST_SKIP_COMMON_PYTHON_PATHS": "1"}

            # 1. Explicit verified selection wins over registered and PATH
            binding = runtime_resolver.resolve_python_runtime(
                consumer="core",
                explicit_path=explicit_py,
                registered_path=registered_py,
                env=env,
                probe_fn=fake_probe,
            )
            self.assertEqual(binding.selection_source, "explicit_user")
            self.assertEqual(binding.registered_status, "valid")
            self.assertEqual(Path(binding.launch_path), explicit_py)
            self.assertEqual(binding.version, (3, 13, 1))

            # 2. Missing explicit user selection is preserved distinctly (NOT masked by PATH or registered!)
            missing_explicit = root / "gone" / "python3"
            missing_binding = runtime_resolver.resolve_python_runtime(
                consumer="core",
                explicit_path=missing_explicit,
                registered_path=registered_py,
                env=env,
                probe_fn=fake_probe,
            )
            self.assertEqual(missing_binding.selection_source, "explicit_user")
            self.assertEqual(missing_binding.registered_status, "missing")
            self.assertEqual(Path(missing_binding.launch_path), missing_explicit)
            self.assertIsNone(missing_binding.resolved_path)

            # 3. Incompatible explicit user selection for gateway (3.13 < 3.14) is preserved distinctly
            incompat_binding = runtime_resolver.resolve_python_runtime(
                consumer="gateway",
                explicit_path=explicit_py,
                registered_path=registered_py,
                env=env,
                probe_fn=fake_probe,
            )
            self.assertEqual(incompat_binding.selection_source, "explicit_user")
            self.assertEqual(incompat_binding.registered_status, "incompatible")
            self.assertEqual(incompat_binding.version, (3, 13, 1))

            # 4. GHOST_ALICE_PYTHON env is treated as explicit user selection
            env_explicit = {**env, "GHOST_ALICE_PYTHON": str(missing_explicit)}
            env_missing_binding = runtime_resolver.resolve_python_runtime(
                consumer="core",
                registered_path=registered_py,
                env=env_explicit,
                probe_fn=fake_probe,
            )
            self.assertEqual(env_missing_binding.selection_source, "explicit_user")
            self.assertEqual(env_missing_binding.registered_status, "missing")

            # 5. Without explicit, registered wins for core; for gateway (3.12 < 3.14) falls back to 3.14 on PATH!
            core_reg = runtime_resolver.resolve_python_runtime(
                consumer="core",
                registered_path=registered_py,
                env=env,
                probe_fn=fake_probe,
            )
            self.assertEqual(core_reg.selection_source, "registered")
            self.assertEqual(Path(core_reg.launch_path), registered_py)

            gw_fallback = runtime_resolver.resolve_python_runtime(
                consumer="gateway",
                registered_path=registered_py,
                env=env,
                probe_fn=fake_probe,
            )
            self.assertEqual(gw_fallback.selection_source, "system_path")
            self.assertEqual(gw_fallback.registered_status, "incompatible")
            self.assertEqual(Path(gw_fallback.launch_path), path_py)
            self.assertEqual(gw_fallback.version, (3, 14, 0))

    def test_auto_selection_skips_pyenv_shims_and_temp_venvs(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shims = root / ".pyenv" / "shims"
            shims.mkdir(parents=True)
            shim_py = shims / "python3"
            shim_py.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(shim_py)

            temp_venv_bin = root / ".venv" / "bin"
            temp_venv_bin.mkdir(parents=True)
            (root / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            venv_py = temp_venv_bin / "python3"
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(venv_py)

            good_bin = root / "stable" / "bin"
            good_bin.mkdir(parents=True)
            good_py = good_bin / "python3"
            good_py.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(good_py)

            env = {
                "PATH": os.pathsep.join([str(shims), str(temp_venv_bin), str(good_bin)]),
                "GHOST_ALICE_TEST_SKIP_COMMON_PYTHON_PATHS": "1",
            }
            binding = runtime_resolver.resolve_python_runtime(
                consumer="core",
                env=env,
                probe_fn=lambda _exe, *, consumer="core": (True, (3, 12, 5), "ok"),
            )
            self.assertEqual(binding.selection_source, "system_path")
            self.assertEqual(Path(binding.launch_path), good_py)


class TestNodeResolutionAndHostIsolation(unittest.TestCase):
    def test_windows_is_usable_node_runtime_is_false_on_missing_or_directory_or_redirector(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing" / "node.exe"
            directory = root / "dir-node"
            directory.mkdir()
            existing = root / "node.exe"
            existing.write_text("binary", encoding="utf-8")

            self.assertFalse(runtime_resolver.is_usable_node_executable(missing, platform_name="nt"))
            self.assertFalse(runtime_resolver.is_usable_node_executable(directory, platform_name="nt"))
            self.assertTrue(runtime_resolver.is_usable_node_executable(existing, platform_name="nt"))

            # runtime_config.is_usable_node_runtime delegates and no longer returns unconditional True on Windows!
            windows_os = mock.Mock()
            windows_os.name = "nt"
            windows_os.X_OK = os.X_OK
            with mock.patch.object(runtime_config, "os", windows_os):
                self.assertFalse(runtime_config.is_usable_node_runtime(missing))
                self.assertFalse(runtime_config.is_usable_node_runtime(directory))
                self.assertTrue(runtime_config.is_usable_node_runtime(existing))

    def test_strict_codex_claude_node_isolation(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            codex_node = root / "codex-app" / "node"
            codex_node.parent.mkdir(parents=True)
            codex_node.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(codex_node)

            repl_env_node = root / "repl-env" / "node"
            repl_env_node.parent.mkdir(parents=True)
            repl_env_node.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(repl_env_node)

            codex_home = root / ".codex"
            codex_home.mkdir()
            codex_toml = codex_home / "config.toml"
            codex_toml.write_text(
                "[mcp_servers.node_repl.env]\n"
                f"NODE_REPL_NODE_PATH = {json.dumps(codex_node.as_posix())}\n",
                encoding="utf-8",
            )

            env = {
                "HOME": str(root),
                "USERPROFILE": str(root),
                "CODEX_HOME": str(codex_home),
                "NODE_REPL_NODE_PATH": str(repl_env_node),
                "PATH": "",
            }

            # Codex sees NODE_REPL_NODE_PATH env and config.toml
            codex_binding = runtime_resolver.resolve_node_runtime(
                platform="codex",
                env=env,
                codex_config_path=codex_toml,
            )
            self.assertEqual(Path(codex_binding.launch_path), repl_env_node)
            self.assertEqual(codex_binding.selection_source, "codex_env")

            codex_env_no_repl = {**env, "NODE_REPL_NODE_PATH": ""}
            codex_toml_binding = runtime_resolver.resolve_node_runtime(
                platform="codex",
                env=codex_env_no_repl,
                codex_config_path=codex_toml,
            )
            self.assertEqual(Path(codex_toml_binding.launch_path), codex_node)
            self.assertEqual(codex_toml_binding.selection_source, "codex_config")
            self.assertEqual(codex_toml_binding.selected_provider, "codex_config")

            # Claude, Antigravity, Aside NEVER consult Codex config.toml or NODE_REPL_NODE_PATH!
            for other_host in ("claude", "antigravity", "aside"):
                with self.subTest(host=other_host):
                    other_binding = runtime_resolver.resolve_node_runtime(
                        platform=other_host,
                        env=env,
                        codex_config_path=codex_toml,
                    )
                    self.assertIsNone(other_binding.launch_path)
                    self.assertEqual(other_binding.selection_source, "unavailable")
                    self.assertFalse(other_binding.fallback_available)

            # The runtime configuration must keep the same host boundary.
            with mock.patch("shutil.which", return_value=None):
                self.assertEqual(runtime_config.node_runtime_candidates(env, "claude"), [])
                self.assertEqual(
                    runtime_config.node_runtime_candidates(env, "codex"),
                    [repl_env_node.resolve(), codex_node.resolve()],
                )

    def test_registered_missing_distinguishes_fallback_availability_and_provider(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            stale_registered = (
                root
                / "WindowsApps"
                / "OpenAI.Codex_26.1218.5643.0_x64__p2nq"
                / "node"
            )
            fallback_node = root / "system" / "bin" / "node"
            fallback_node.parent.mkdir(parents=True)
            fallback_node.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(fallback_node)

            env_with_path = {"HOME": str(root), "PATH": str(fallback_node.parent)}
            with mock.patch("shutil.which", side_effect=lambda name, path=None: str(fallback_node) if name == "node" else None):
                binding = runtime_resolver.resolve_node_runtime(
                    platform="codex",
                    env=env_with_path,
                    registered_path=stale_registered,
                    codex_config_path=root / "absent.toml",
                )
            self.assertTrue(binding.registered_missing)
            self.assertEqual(binding.registered_status, "missing")
            self.assertTrue(binding.fallback_available)
            self.assertEqual(Path(binding.launch_path), fallback_node)
            self.assertEqual(binding.selected_provider, "system_path")

            env_empty = {"HOME": str(root), "PATH": ""}
            with mock.patch("shutil.which", return_value=None):
                no_fallback = runtime_resolver.resolve_node_runtime(
                    platform="codex",
                    env=env_empty,
                    registered_path=stale_registered,
                    codex_config_path=root / "absent.toml",
                )
            self.assertTrue(no_fallback.registered_missing)
            self.assertEqual(no_fallback.registered_status, "missing")
            self.assertFalse(no_fallback.fallback_available)
            self.assertIsNone(no_fallback.launch_path)
            self.assertEqual(no_fallback.selected_provider, "")

    def test_resolve_node_prefers_stable_homebrew_link_over_cellar_path(self) -> None:
        import runtime_resolver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cellar_node = root / "opt" / "homebrew" / "Cellar" / "node" / "26.7.0" / "bin" / "node"
            cellar_node.parent.mkdir(parents=True)
            cellar_node.write_text("#!/bin/sh\n", encoding="utf-8")
            _make_executable(cellar_node)

            stable_link = root / "opt" / "homebrew" / "bin" / "node"
            stable_link.parent.mkdir(parents=True)
            try:
                stable_link.symlink_to(cellar_node)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            env = {"HOME": str(root), "PATH": str(stable_link.parent)}
            with mock.patch("shutil.which", side_effect=lambda name, path=None: str(stable_link) if name == "node" else None):
                path_binding = runtime_resolver.resolve_node_runtime(platform="claude", env=env)
            self.assertEqual(Path(path_binding.launch_path), stable_link)
            self.assertEqual(Path(path_binding.resolved_path), cellar_node)

            reg_binding = runtime_resolver.resolve_node_runtime(
                platform="claude",
                env={"HOME": str(root), "PATH": ""},
                registered_path=cellar_node,
            )
            self.assertEqual(reg_binding.registered_status, "ephemeral")
            self.assertEqual(Path(reg_binding.launch_path), stable_link)
            self.assertEqual(Path(reg_binding.resolved_path), cellar_node)


class TestRuntimeConfigOptionalFields(unittest.TestCase):
    def test_preserves_optional_python_runtime_and_migration_barrier_without_polluting_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            defaults = runtime_config.load_config(env={}, home=home)
            self.assertEqual(defaults, runtime_config.DEFAULT_CONFIG)
            self.assertNotIn("python", defaults["hook_runtime"])
            self.assertNotIn("ledger_migration_barrier", defaults)

            barrier = {
                "schema_version": "ghost-alice-ledger-migration-barrier.v1",
                "generation": "gen-1",
                "phase": "blocking",
            }
            runtime_config.save_config(
                {
                    "hook_runtime": {
                        "python": {
                            "hooks": "/opt/homebrew/bin/python3",
                            "gateway": {"launch_path": "/opt/homebrew/bin/python3.14"},
                        }
                    },
                    "ledger_migration_barrier": barrier,
                },
                home=home,
            )
            # Partial save of visibility must preserve both optional fields
            runtime_config.save_config({"agent_visibility": {"profile": "minimal"}}, home=home)

            loaded = runtime_config.load_config(env={}, home=home)
            self.assertEqual(loaded["agent_visibility"]["profile"], "minimal")
            self.assertEqual(
                loaded["hook_runtime"]["python"],
                {
                    "hooks": "/opt/homebrew/bin/python3",
                    "gateway": {"launch_path": "/opt/homebrew/bin/python3.14"},
                },
            )
            self.assertEqual(loaded["ledger_migration_barrier"], barrier)


class TestThinBootstrapGuards(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "POSIX bash required")
    def test_install_sh_readonly_commands_never_auto_install_python(self) -> None:
        install_sh = REPO_ROOT / "install.sh"
        for flag in ("--doctor", "--status", "-s", "--help", "-h", "--list", "-l"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                marker = root / "brew-invoked"
                fake_brew = bin_dir / "brew"
                fake_brew.write_text(
                    textwrap.dedent(
                        f"""\
                        #!/bin/sh
                        : > "{marker}"
                        exit 0
                        """
                    ),
                    encoding="utf-8",
                )
                fake_brew.chmod(0o755)

                env = {
                    "HOME": str(root),
                    "PATH": str(bin_dir),
                    "GHOST_ALICE_TEST_SKIP_COMMON_PYTHON_PATHS": "1",
                }
                result = subprocess.run(
                    [shutil.which("bash"), str(install_sh), flag],
                    cwd=REPO_ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(
                    marker.exists(),
                    f"install.sh {flag} unexpectedly triggered automatic Python install!",
                )
                self.assertIn("Python 3.11+ is required", result.stdout + result.stderr)

    def test_install_ps1_static_store_alias_and_readonly_guards(self) -> None:
        ps1_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8-sig")

        self.assertIn("function Test-WindowsStorePythonAlias", ps1_text)
        self.assertIn("function Test-ReadOnlyDiagnosticRequest", ps1_text)

        # Must check Store alias before executing Python
        self.assertIn("Test-WindowsStorePythonAlias", ps1_text.split("function Test-Python311OrNewer", 1)[1].split("function Get-PythonVersionKey", 1)[0])
        self.assertIn("Test-WindowsStorePythonAlias", ps1_text.split("function Find-PythonExe", 1)[1].split("function Install-PythonRuntime", 1)[0])

        # Initialize-PythonRuntimeForInstall must check Test-ReadOnlyDiagnosticRequest BEFORE Install-PythonRuntime
        init_body = ps1_text.split("function Initialize-PythonRuntimeForInstall", 1)[1].split("# ── Arguments", 1)[0]
        self.assertIn("Test-ReadOnlyDiagnosticRequest", init_body)
        self.assertLess(init_body.index("Test-ReadOnlyDiagnosticRequest"), init_body.index("Install-PythonRuntime"))

        # Must recognize all required readonly flags
        readonly_body = ps1_text.split("function Test-ReadOnlyDiagnosticRequest", 1)[1].split("function ", 1)[0]
        for flag in ("--doctor", "-doctor", "--status", "-status", "--help", "-help", "--list", "-list"):
            self.assertIn(flag, readonly_body.lower(), msg=flag)

        # Must remain PS 5.1 syntax compatible (no null-coalescing ?? operator)
        self.assertNotIn("??", ps1_text)

    def test_appexec_link_reparse_buffer_parser_distinguishes_store_python_from_redirector(self) -> None:
        import runtime_resolver

        def make_reparse_buf(fields: list[str]) -> bytes:
            body = (3).to_bytes(4, "little") + ("\x00".join(fields) + "\x00").encode("utf-16le")
            header = (
                runtime_resolver.IO_REPARSE_TAG_APPEXECLINK.to_bytes(4, "little")
                + len(body).to_bytes(2, "little")
                + (0).to_bytes(2, "little")
            )
            return header + body

        redirector_buf = make_reparse_buf([
            "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe",
            "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe!PythonRedirector",
            r"C:\Program Files\WindowsApps\Microsoft.DesktopAppInstaller_1.30.319.0_x64__8wekyb3d8bbwe\AppInstallerPythonRedirector.exe",
        ])
        store_py_buf = make_reparse_buf([
            "PythonSoftwareFoundation.Python.3.14_qbz5n2kfra8p0",
            "PythonSoftwareFoundation.Python.3.14_qbz5n2kfra8p0!Python",
            r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.14_3.14.10.0_x64__qbz5n2kfra8p0\python.exe",
        ])
        pwsh_buf = make_reparse_buf([
            "Microsoft.PowerShell_8wekyb3d8bbwe",
            "Microsoft.PowerShell_8wekyb3d8bbwe!App",
            r"C:\Program Files\WindowsApps\Microsoft.PowerShell_7.7.1.0_x64__8wekyb3d8bbwe\pwsh.exe",
        ])

        from types import SimpleNamespace
        alias_py = Path(r"C:\Users\tester\AppData\Local\Microsoft\WindowsApps\python.exe")
        alias_pwsh = Path(r"C:\Users\tester\AppData\Local\Microsoft\WindowsApps\pwsh.exe")
        stub_stat = SimpleNamespace(
            st_size=0,
            st_file_attributes=0x00000420,
            st_reparse_tag=0x8000001B,
            st_mode=0o100755,
        )

        self.assertEqual(
            runtime_resolver.classify_windows_executable(
                alias_py,
                platform_name="win32",
                lstat_fn=lambda _p: stub_stat,
                appx_provider_fn=lambda _p: runtime_resolver._parse_appexec_link_reparse_buffer(redirector_buf),
            ),
            "store_redirector",
        )
        self.assertEqual(
            runtime_resolver.classify_windows_executable(
                alias_py,
                platform_name="win32",
                lstat_fn=lambda _p: stub_stat,
                appx_provider_fn=lambda _p: "PythonRedirector",
            ),
            "store_redirector",
        )
        self.assertEqual(
            runtime_resolver.classify_windows_executable(
                alias_py,
                platform_name="win32",
                lstat_fn=lambda _p: stub_stat,
                appx_provider_fn=lambda _p: runtime_resolver._parse_appexec_link_reparse_buffer(store_py_buf),
            ),
            "app_execution_alias",
        )
        self.assertEqual(
            runtime_resolver.classify_windows_executable(
                alias_pwsh,
                platform_name="win32",
                lstat_fn=lambda _p: stub_stat,
                appx_provider_fn=lambda _p: runtime_resolver._parse_appexec_link_reparse_buffer(pwsh_buf),
            ),
            "app_execution_alias",
        )


if __name__ == "__main__":
    unittest.main()
