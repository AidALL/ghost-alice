"""Exercise real installed files under temporary user profiles, never the account's settings."""
import json
import os
from contextlib import closing
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "_shared"))
from installer import adapters, locations, selection, source
from installer_testing import checkout_copy, installer_env, select_windows_installer_python
from scripts.tests.test_aside_profile import SCHEMA, USER, PROMPT, REPLY
from scripts.tests.test_ag_reply import PROMPT as AG_PROMPT, user, reply


class Profiles(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(locations, "home", return_value=self.home))
        self.ag = self.home / ".gemini/config"
        self.ag.mkdir(parents=True)
        self.aside = self.home / ".aside/u/0"
        self.aside.mkdir(parents=True)
        self.original = "사용자 설정\r\n".encode()
        self.rules = self.aside / "AGENTS.md"
        self.rules.write_bytes(self.original)
        self.runtime = self.home / ".ghost-alice/adapters"

    def test_once_per_user_update_reset_and_uninstall(self):
        self.assertEqual(adapters.discover(), {"aside:0"})
        (self.home / ".gemini/antigravity").mkdir()
        (self.home / ".aside/u/7").mkdir()
        (self.home / ".aside/u/other").mkdir()
        project = self.home / "unconfigured project"
        project.mkdir()
        hooks = self.ag / "hooks.json"
        other = b'{ "other" : {} }\r\n'
        hooks.write_bytes(other)
        adapters.sync("install")
        self.assertTrue((self.runtime / "skills/task-router/SKILL.md").is_file())
        self.assertTrue((self.ag / "rules/ghost-alice.md").is_file())
        self.assertTrue((self.home / ".aside/u/7/skills/ghost-alice/SKILL.md").is_file())
        self.assertFalse((self.home / ".aside/u/other/AGENTS.md").exists())
        self.assertEqual(list(project.iterdir()), [])
        commands = json.loads(hooks.read_bytes())["ghost-alice"]
        self.assertEqual(set(commands), {"SessionStart", "PreInvocation", "Stop"})
        self.assertTrue(commands["Stop"][0]["command"].endswith(" --global"))
        before = self.rules.read_bytes()
        self.assertTrue(before.startswith(self.original))
        self.assertNotIn(str(self.home).encode(), before)
        adapters.sync("install")
        self.assertEqual(before, self.rules.read_bytes())
        self.rules.write_bytes(self.original + b"app reset\n")
        skill = self.aside / "skills/ghost-alice/SKILL.md"
        skill.unlink()
        hooks.write_bytes(other)
        with self.assertRaisesRegex(ValueError, "repair"):
            adapters.sync("doctor")
        self.assertFalse(skill.exists())
        adapters.sync("repair")
        self.assertIn(b"app reset", self.rules.read_bytes())
        self.assertTrue(skill.exists())
        self.assertIn("ghost-alice", json.loads(hooks.read_bytes()))
        self.rules.write_bytes(self.rules.read_bytes() + b"after\n")
        adapters.sync("uninstall")
        self.assertEqual(self.rules.read_bytes(), self.original + b"app reset\nafter\n")
        self.assertEqual(hooks.read_bytes(), other)
        self.assertFalse(self.runtime.exists())
        self.assertTrue(self.aside.is_dir())

    def test_user_changes_and_corrupt_manifest_never_overwritten(self):
        adapters.sync("install")
        skill = self.aside / "skills/ghost-alice/SKILL.md"
        skill.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            adapters.sync("repair")
        self.assertEqual(skill.read_bytes(), b"edited")
        manifest = self.runtime / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["files"][".ghost-alice/adapters/../../outside"] = "0" * 64
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "manifest"):
            adapters.sync("uninstall")

    def test_plain_install_includes_sign_in_and_removal(self):
        adapters.sync("install")
        entries = lambda: [p for p in self.home.rglob("*") if p.is_file() and
                            ("Startup" in p.parts or "autostart" in p.parts or "LaunchAgents" in p.parts)]
        self.assertEqual(len(entries()), 1)
        item = entries()[0]
        original = item.read_bytes()
        adapters.sync("install")
        self.assertEqual(item.read_bytes(), original)
        adapters.sync("uninstall")
        self.assertFalse(item.exists())
        self.assertFalse(self.runtime.exists())

    def test_update_finds_new_hosts_and_keeps_previous_skill_choices(self):
        with patch.object(locations, "detect_present_platforms", return_value=["claude", "codex"]):
            inventory = locations.install_state_path("adapters")
            inventory.parent.mkdir(parents=True)
            inventory.write_text('{"platform":"adapters","targets":[]}')
            self.assertEqual(source.reinstall_selection(None, core=({}, {})),
                             {h: list(selection.ALL_SKILLS) for h in ("claude", "codex")})
            installed = {"codex": ["task-router"]}
            self.assertEqual(source.reinstall_selection(None, core=({}, installed)),
                             {"claude": list(selection.ALL_SKILLS), "codex": ["task-router"]})
            self.assertEqual(source.reinstall_selection(None, core=({}, installed), platform="codex"), installed)

    def test_repair_does_not_overwrite_changed_hooks_or_user_rules(self):
        (self.home / ".gemini/antigravity").mkdir()
        adapters.sync("install")
        hooks = self.ag / "hooks.json"
        old = hooks.read_bytes()
        hooks.write_bytes(b'{"ghost-alice": {"other": true}}')
        with self.assertRaisesRegex(ValueError, "edited"):
            adapters.sync("repair")
        self.assertEqual(hooks.read_bytes(), b'{"ghost-alice": {"other": true}}')
        hooks.write_bytes(old)
        changed = self.rules.read_bytes().replace(b"Apply", b"Edited")
        self.rules.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "Edited"):
            adapters.sync("repair")
        self.assertEqual(self.rules.read_bytes(), changed)

    def test_no_registration_when_host_settings_are_redirected(self):
        import shutil
        external = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shutil.rmtree(self.aside)
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.aside), str(external)],
                           capture_output=True, check=True)
        else:
            self.aside.symlink_to(external, target_is_directory=True)
        self.assertEqual(adapters.discover(), set())
        adapters.sync("install")
        self.assertEqual(list(external.iterdir()), [])


class FullInstaller(unittest.TestCase):
    def test_only_desktop_adapters(self):
        self.exercise(False)

    def test_default_command_on_all_four(self):
        self.exercise(True)

    def exercise(self, native):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = checkout_copy(self)
        env = installer_env(home)
        env.update(GIT_ALLOW_PROTOCOL="file", GHOST_ALICE_INSTALL_LOCALE="en")
        if os.name == "nt":
            select_windows_installer_python(self, env)
        if native:
            (home / ".claude").mkdir()
            (home / ".codex").mkdir()
        aside = home / ".aside/u/0"
        aside.mkdir(parents=True)
        (home / ".gemini/antigravity").mkdir(parents=True)
        database = aside / "state.db"
        with closing(sqlite3.connect(database)) as db:
            db.executescript(SCHEMA)

        def stop():
            (home / ".ghost-alice/adapters/aside-0.enabled").unlink(missing_ok=True)
            time.sleep(1)
        self.addCleanup(stop)

        def run(*args, installed=False):
            script = (home / ".ghost-alice/bin/ghost-alice" if installed else repo / "install")
            command = (["cmd.exe", "/d", "/c", str(script) + ".cmd"] if os.name == "nt" else
                       ["bash", str(script) + ("" if installed else ".sh")])
            result = subprocess.run([*command, *args],
                                    env=env, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding="utf-8", errors="replace", timeout=180)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-2500:])
            return result.stdout + result.stderr

        out = run()
        self.assertTrue((aside / "AGENTS.md").exists(), out)
        self.assertTrue((home / ".ghost-alice/bin/ghost-alice").is_file())
        if native:
            for name in (".claude/skills", ".agents/skills"):
                self.assertTrue((home / name / "task-router/SKILL.md").exists(), out[-1500:])
        self.assertIn("ghost-alice", json.loads((home / ".gemini/config/hooks.json").read_bytes()))
        self.check_automatic_reader(home, database)
        self.check_installed_hooks(home, env)
        if not native:
            run("--doctor")
        (aside / "AGENTS.md").unlink()
        repair = run("update", installed=True) if native else run("--repair")
        self.assertTrue((aside / "AGENTS.md").exists(), repair)
        if not native:
            self.assertFalse((home / ".codex").exists())
            self.assertFalse((home / ".claude").exists())
        removal = run("--uninstall")
        self.assertFalse((aside / "AGENTS.md").exists())
        self.assertFalse((home / ".ghost-alice/bin/ghost-alice").exists(), removal)
        self.assertFalse((home / ".ghost-alice/adapters/manifest.json").exists())
        self.assertFalse((home / ".gemini/config/hooks.json").exists())
        self.assertTrue((home / ".ghost-alice/session-intent/ghost-state.sqlite3").is_file())

    def check_installed_hooks(self, home, env):
        project = home / "another new project"
        project.mkdir()
        sid = str(uuid.uuid4())
        transcript = home / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        payload = dict(conversationId=sid, rootConversationId=sid, workspacePaths=[str(project)],
                       cwd=str(project), transcriptPath=str(transcript), lastUserInput=AG_PROMPT)
        handlers = json.loads((home / ".gemini/config/hooks.json").read_bytes())["ghost-alice"]
        for event, rows in (("SessionStart", []), ("PreInvocation", [user(0)]),
                            ("Stop", [user(0), reply(1, "test reply")])):
            if rows:
                transcript.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
            result = subprocess.run(handlers[event][0]["command"], shell=True, env=env, cwd=project,
                                    input=json.dumps(dict(payload, hookEventName=event)).encode(),
                                    capture_output=True, check=True, timeout=15)
            if event == "SessionStart":
                self.assertIn("injectSteps", json.loads(result.stdout))
        ledger = home / ".ghost-alice/session-intent/ghost-state.sqlite3"
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM core_reply_origins WHERE session_id=?", (sid,)).fetchone(), (1,))
        self.assertEqual(list(project.iterdir()), [])

    def check_automatic_reader(self, home, database):
        project = home / "brand new project"
        project.mkdir()
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO projects VALUES('p',?)", (str(project),))
            db.execute("INSERT INTO sessions(id,project_id,cwd,trigger) VALUES('fresh','p',?,?)", (str(project), USER))
            db.execute("""INSERT INTO session_turns(session_id,turn_id,user_message,final_assistant_message,finished_at)
                          VALUES('fresh','t',?,?,42)""", (PROMPT, REPLY))
            db.commit()
        ledger = home / ".ghost-alice/session-intent/ghost-state.sqlite3"
        for _ in range(60):
            if ledger.exists():
                with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='core_reply_origins'").fetchone():
                        if db.execute("SELECT 1 FROM core_reply_origins WHERE session_id='fresh'").fetchone():
                            self.assertEqual(list(project.iterdir()), [])
                            return
            time.sleep(.2)
        self.fail("The installed reader did not record the new project's request and reply")
