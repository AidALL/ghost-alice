"""Test the installer launch options and Aside login item without starting a real reader."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import plistlib
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from installer.aside_login import entry, entry_with_root, resolve_login_root  # noqa: E402


class AsideLoginTests(unittest.TestCase):
    def render(self, platform, *, profile="12", token="ab12-34", **changes):
        windows = platform == "win32"
        home = PureWindowsPath("C:/Users/한 글") if windows else PurePosixPath("/home/한 글")
        python = home / "Python 3" / ("python.exe" if windows else "python3")
        script = home / "Ghost ALICE" / "current" / "sync.py"
        lifetime = home / "Aside 상태" / "lifetime"
        self.home = home
        self.argv = [str(python), "-I", "-B", "-X", "utf8", str(script), "--profile", profile,
                     "--watch-profile", "--lifetime-file", str(lifetime), "--lifetime-id", token]
        paths = dict(home=home, script=script, lifetime=lifetime, env={})
        exe = changes.pop("python", python)
        with patch.object(sys, "platform", platform), patch.object(sys, "executable", str(exe)):
            return entry(**(paths | changes), profile=profile, token=token)

    def test_windows_startup_uses_the_os_profile_not_the_environment_home(self):
        from installer import aside_login, locations
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            other = home / "other"
            other.mkdir()
            redirected = home / "redirected"
            fallback = home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
            for profile in (str(other), None, str(home)):
                with self.subTest(profile=profile), patch.object(sys, "platform", "win32"), \
                        patch.object(Path, "home", return_value=home), \
                        patch.object(locations, "_windows_profile_known_folder", return_value=profile), \
                        patch.object(aside_login, "_win32_known_folder_startup", return_value=redirected) as startup:
                    self.assertEqual(resolve_login_root(home, platform="win32"),
                                     ("windows_startup", redirected if profile == str(home) else fallback))
                    self.assertEqual(startup.call_count, int(profile == str(home)))

    @unittest.skipUnless(os.name == "nt", "Windows process creation flags")
    def test_install_starts_reader_without_opening_a_terminal(self):
        from installer import adapter_platform

        with patch.object(subprocess, "Popen") as spawn:
            spawn.return_value.pid = 123
            spawn.return_value.wait.side_effect = subprocess.TimeoutExpired("reader", 0.4)
            adapter_platform.start_watcher(Path.home(), "0", "abc", python_executable=sys.executable)
        flags = spawn.call_args.kwargs["creationflags"]
        self.assertFalse(flags & subprocess.CREATE_NEW_CONSOLE)
        self.assertTrue(flags & subprocess.CREATE_NO_WINDOW)

    def test_windows_visible_startup_command(self):
        path, data = self.render("win32")
        startup = self.home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
        self.assertEqual(path, startup / "Ghost-ALICE Aside 12.cmd")
        text = data.decode("utf-8")
        self.assertTrue(text.startswith("@chcp 65001 "))
        self.assertIn("@title Ghost-ALICE Aside 12\r\n", text)
        # Each path must remain one cmd.exe argument even in a non-ASCII home.
        command = " ".join(f'"{arg}"' if " " in arg else arg for arg in self.argv)
        self.assertEqual(text.splitlines()[-1], "@" + command)

    def test_launch_agent_uses_an_argument_array(self):
        path, data = self.render("darwin")
        label = "org.ghost-alice.aside.12"
        self.assertEqual(path, self.home / "Library/LaunchAgents" / f"{label}.plist")
        launcher = self.home / "Ghost ALICE/current/Ghost-ALICE Aside 12"
        self.assertEqual(plistlib.loads(data), {
            "Label": label, "ProgramArguments": [str(launcher), *self.argv[1:]], "RunAtLoad": True,
        })

    def test_freedesktop_entry_runs_python_directly(self):
        path, data = self.render("linux")
        self.assertEqual(path, self.home / ".config/autostart/ghost-alice-aside-12.desktop")
        header, *fields = data.decode("utf-8").splitlines()
        self.assertEqual(header, "[Desktop Entry]")
        desktop = dict(field.split("=", 1) for field in fields)
        self.assertEqual(desktop["Type"], "Application")
        self.assertEqual(desktop["Name"], "Ghost-ALICE Aside 12")
        self.assertEqual(shlex.split(desktop["Exec"]), self.argv)

    def test_profile_owns_one_stable_item_across_reinstalls(self):
        for platform in ("win32", "darwin", "linux"):
            with self.subTest(platform=platform):
                path, first = self.render(platform, profile="0")
                same_path, second = self.render(platform, profile="0", token="replacement")
                self.assertTrue(path.is_relative_to(self.home))
                self.assertEqual(same_path, path)
                self.assertNotEqual(first, second)
                self.assertNotEqual(path, self.render(platform, profile="1")[0])

    def test_rejects_invalid_ids_paths_and_unsupported_platforms(self):
        for platform in ("win32", "darwin", "linux"):
            for changes in ({"profile": "../2"}, {"profile": "01"}, {"profile": "한"},
                            {"profile": "١"}, {"token": ""}, {"token": "-other"},
                            {"token": "a\nb"}, {"token": "x&exit"}, {"token": "a b"},
                            *({key: Path("relative")} for key in ("home", "script", "lifetime", "python"))):
                with self.subTest(platform=platform, changes=changes), self.assertRaises(ValueError):
                    self.render(platform, **changes)
        with self.assertRaises(ValueError):
            self.render("unsupported")
        with self.assertRaises(ValueError):
            self.render("linux", python=PurePosixPath("/bin/demo=python"))
        with self.assertRaises(ValueError):
            self.render("darwin", home=PurePosixPath("/home/profile/../other"))

    def test_rejects_unsafe_native_path_interpolation(self):
        for platform, root, unsafe in (
                ("win32", PureWindowsPath("C:/Users/test"), ['x"&exit', "%VAR%", "!VAR!", "x\r\ny"]),
                ("linux", PurePosixPath("/home/test"), ['x"', "%f", "$HOME", "`", "\\", "x\ny"])):
            for part in unsafe:
                for field in ("script", "lifetime", "python"):
                    with self.subTest(platform=platform, field=field, part=part), self.assertRaises(ValueError):
                        self.render(platform, **{field: root / part / "file"})

    def test_external_login_roots_for_linux_xdg_and_windows_known_folder(self):
        xdg = PurePosixPath("/var/custom-xdg")
        root_id, login_dir = resolve_login_root(
            PurePosixPath("/home/alice"), platform="linux", env={"XDG_CONFIG_HOME": str(xdg)}
        )
        self.assertEqual((root_id, login_dir), ("xdg_config", xdg / "autostart"))
        win_startup = PureWindowsPath("D:/Redirected/Startup")
        root_id, target, data = entry_with_root(
            PureWindowsPath("C:/Users/Alice"),
            "0",
            PureWindowsPath("C:/Users/Alice/.ghost-alice/adapters/bin/aside_sync.py"),
            PureWindowsPath("C:/Users/Alice/.ghost-alice/adapters/aside-0.enabled"),
            "tok1",
            platform="win32",
            python_executable=PureWindowsPath("C:/Python314/python.exe"),
            known_folder_fn=lambda: win_startup,
        )
        self.assertEqual((root_id, target), ("windows_startup", win_startup / "Ghost-ALICE Aside 0.cmd"))
        text = data.decode("utf-8")
        self.assertTrue(text.startswith("@chcp 65001 "))
        self.assertIn("@title Ghost-ALICE Aside 0\r\n", text)
        self.assertIn("-I -B -X utf8", text)


if __name__ == "__main__":
    unittest.main()
