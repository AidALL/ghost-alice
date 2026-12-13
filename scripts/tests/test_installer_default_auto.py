from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"
README = REPO_ROOT / "README.md"
ADDON_FIXTURE = REPO_ROOT / "_shared" / "tests" / "fixtures" / "dummy-addon"
if str(REPO_ROOT / "_shared") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "_shared"))
from installer_testing import checkout_copy, installer_env, run_pty as _run_pty, select_windows_installer_python  # noqa: E402


def _find_test_bash() -> str | None:
    candidates = [
        shutil.which("bash"),
        shutil.which("bash.exe"),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if not path.exists():
            continue
        normalized = path.as_posix().lower()
        if sys.platform.startswith("win") and (
            normalized.endswith("/windows/system32/bash.exe")
            or normalized.endswith("/appdata/local/microsoft/windowsapps/bash.exe")
        ):
            continue
        return str(path)
    return None


def _skill_target_count(*skill_names: str) -> int:
    total = 0
    for skill_name in skill_names:
        skill_root = REPO_ROOT / skill_name
        if (skill_root / "SKILL.md").exists():
            total += 1
            continue
        total += sum(
            1
            for child in skill_root.iterdir()
            if child.is_dir() and (child / "SKILL.md").exists()
        )
    return total


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _printable_live_progress_lines(output: str) -> list[str]:
    lines: list[str] = []
    for segment in re.split(r"[\r\n]", output):
        clean = ANSI_RE.sub("", segment)
        if "Target operations" in clean or "Sync [" in clean or "Common targets" in clean:
            lines.append(clean)
    return lines


class RetiredSkillUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.repo = checkout_copy(self)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ghost = self.home / '.ghost-alice'
        self.old = self.home / '.agents/skills/jailbreak-detector'
        self.inventory = self.ghost / 'install-state/codex.json'
        self.env = installer_env(self.home)
        self.env.update(GIT_ALLOW_PROTOCOL='file', GHOST_ALICE_INSTALL_LOCALE='en')
        if os.name == 'nt':
            select_windows_installer_python(self, self.env)
        self.entry = ['cmd.exe', '/d', '/c', 'install.cmd'] if os.name == 'nt' else ['bash', './install.sh']
        for name in ('.codex', '.claude'):
            (self.home / name).mkdir(exist_ok=True)

    def invoke(self, args, expected=0):
        result = subprocess.run(args, cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding='utf-8', errors='replace', timeout=180)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, expected, output)
        return output

    def seed_old_skill(self):
        import install_lock
        import installed_payload
        from installer_assets import write_ownership_marker

        self.old.mkdir(parents=True)
        (self.old / 'SKILL.md').write_bytes(b'old skill\n')
        write_ownership_marker(self.old, platform='codex', asset_id=self.old.name,
                               source_repo=str(self.repo), source_commit='5de7e59', install_mode='copy')
        target = dict(name=self.old.name, kind='skill', mode='copy', used_by=['codex'],
                      provider='core', baseline='recorded', source=str(self.repo / self.old.name))
        with install_lock.command_lock(self.ghost / 'install.lock', owner='fixture'):
            installed_payload.update(self.ghost, {'targets': {self.old.as_posix(): target}})
        self.inventory.parent.mkdir(exist_ok=True)
        data = (json.loads(self.inventory.read_text(encoding='utf-8')) if self.inventory.exists()
                else dict(platform='codex', targets=[]))
        data['targets'].append(dict(target_name=self.old.name, dest_path=self.old.as_posix(),
                                    source_path=(self.repo / self.old.name).as_posix(), install_mode='copy'))
        self.inventory.write_text(json.dumps(data), encoding='utf-8')

    def interrupt_after_move(self):
        import install_lock
        import installed_payload

        child = 'import subprocess, sys\nsys.exit(subprocess.call(sys.argv[1:]))'
        with install_lock.command_lock(self.ghost / 'install.lock', owner='fixture'):
            output = self.invoke([sys.executable, '-c', child, sys.executable, '-B',
                                  '_shared/retired_assets.py', '--platform', 'codex',
                                  '--skills-root', str(self.old.parent), '--source-root', str(self.repo),
                                  '--ghost-root', str(self.ghost)], expected=1)
        self.assertIn('or its child process', output)
        receipt, = (self.ghost / 'deprecated-skill-backups').glob('*/work.json')
        work = json.loads(receipt.read_text(encoding='utf-8'))
        self.assertEqual(work['phase'], 'records-started')
        self.assertFalse(self.old.exists())
        self.assertEqual(Path(work['backup_path'], 'SKILL.md').read_bytes(), b'old skill\n')
        self.assertIn(self.old.as_posix(), installed_payload.read(self.ghost)['targets'])
        return receipt

    def assert_upgraded(self):
        import installed_payload

        record = installed_payload.read(self.ghost)
        self.assertNotIn(self.old.as_posix(), record['targets'])
        inventory = json.loads(self.inventory.read_text(encoding='utf-8'))
        self.assertNotIn(self.old, [Path(row['dest_path']) for row in inventory['targets']])
        self.assertFalse(self.old.exists())
        self.assertFalse(list((self.ghost / 'deprecated-skill-backups').glob('*/work.json')))
        self.assertFalse((self.ghost / 'install.lock').exists())
        package = Path(record['installer']['active_root'])
        skill = package / 'task-router/SKILL.md'
        # Git may check out main with different line endings. Both hosts must copy the package bytes exactly.
        self.assertEqual(skill.read_text(encoding='utf-8'), (self.repo / 'task-router/SKILL.md').read_text(encoding='utf-8'))
        for host, folder in [('claude', '.claude'), ('codex', '.agents')]:
            current = self.home / folder / 'skills/task-router'
            self.assertEqual(record['targets'][current.as_posix()]['used_by'], [host])
            self.assertEqual((current / 'SKILL.md').read_bytes(), skill.read_bytes())
        version = package.parent / 'version.json'
        self.assertEqual(json.loads(version.read_text(encoding='utf-8'))['status'], 'successful')

    def test_automatic_install_releases_a_recorded_obsolete_skill(self):
        self.seed_old_skill()
        self.invoke([*self.entry, '--local-source', 'task-router'])
        self.assert_upgraded()

    def test_automatic_install_resumes_after_the_move(self):
        self.seed_old_skill()
        self.interrupt_after_move()
        self.invoke([*self.entry, 'task-router'])
        self.assert_upgraded()

    def update(self):
        manager = self.ghost / 'bin/ghost-alice'
        update = (['cmd.exe', '/d', '/c', str(manager.with_suffix('.cmd'))]
                  if os.name == 'nt' else ['bash', str(manager)])
        self.invoke([*update, 'update'])

    def test_update_clears_records_when_the_user_already_deleted_the_old_folder(self):
        self.invoke([*self.entry, '--local-source', 'task-router'])
        self.seed_old_skill()
        shutil.rmtree(self.old)
        shutil.rmtree(self.old.with_name('task-router'))
        self.update()
        self.assert_upgraded()

    def test_update_uses_the_remaining_skills_and_resumes_after_the_move(self):
        import installed_payload

        self.invoke([*self.entry, '--local-source', 'task-router'])
        self.seed_old_skill()
        self.interrupt_after_move()
        self.update()
        self.assert_upgraded()
        rows = installed_payload.read(self.ghost)['targets'].values()
        self.assertEqual(sorted(row['name'] for row in rows if row['kind'] == 'skill'),
                         ['task-router', 'task-router'])

    def test_changed_backup_stops_install_and_names_the_asset(self):
        import installed_payload

        self.seed_old_skill()
        receipt = self.interrupt_after_move()
        original = receipt.read_bytes()
        backup = Path(json.loads(original)['backup_path'], 'SKILL.md')
        backup.write_bytes(b'changed after interruption\n')
        output = self.invoke([*self.entry, '--local-source', 'task-router'], expected=1)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(backup.read_bytes(), b'changed after interruption\n')
        self.assertIn(self.old.as_posix(), installed_payload.read(self.ghost)['targets'])
        self.assertIn(str(backup.parent), output)
        self.assertTrue(any('codex' in line and str(self.old) in line and 'retirement-content-changed' in line
                            for line in output.splitlines()), output)
        logs = set((self.ghost / 'install').glob('*.log'))
        output = self.invoke([*self.entry, '--platform', 'codex', '--local-source', 'task-router'], expected=1)
        new_log, = set((self.ghost / 'install').glob('*.log')) - logs
        self.assertIn(str(new_log), output)


class InstallerDefaultAutoTest(unittest.TestCase):
    def test_auto_install_messages_explain_distinct_platform_targets(self) -> None:
        auto_py = (REPO_ROOT / "_shared" / "installer" / "auto.py").read_text(encoding="utf-8")

        self.assertIn("separate install path", auto_py)
        self.assertIn("not a duplicate install", auto_py)
        self.assertIn("[auto] ({index}/{total})", auto_py)

    def test_readme_primary_usage_has_no_auto_flag(self) -> None:
        readme = README.read_text(encoding="utf-8")
        install_sh = INSTALL_SH.read_text(encoding="utf-8")
        install_ps1 = INSTALL_PS1.read_text(encoding="utf-8-sig")

        first_command = readme.split("```bash\n", 1)[1].split("```", 1)[0].strip()
        self.assertEqual(first_command, "bash install.sh")
        self.assertIn("./docs/getting-started/installation.md", readme)
        self.assertNotIn("```powershell\n.\\install.ps1\n```", readme)
        self.assertNotIn("bash install.sh --auto", readme)
        self.assertNotIn(".\\install.ps1 -Auto", readme)
        self.assertNotIn("install.cmd -Auto", readme)
        self.assertNotIn("--allow-dirty-source", readme)
        self.assertNotIn("--allow-dirty-source", install_sh)
        self.assertNotIn("AllowDirtySource", install_ps1)

    def test_install_sh_auto_verbose_uses_expanded_output_not_process_report(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh auto-detect test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".claude").mkdir()
            (temp_home / ".codex").mkdir()

            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"

            source = checkout_copy(self)
            result = subprocess.run(
                [bash, str(source / "install.sh"), "--verbose", "--skip-source-health", "task-router"],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            output = result.stderr + result.stdout
            self.assertEqual(result.returncode, 0, msg=output)
            self.assertIn("Detected platforms: claude codex", output)
            self.assertIn("[auto] (1/2) Starting install for claude", output)
            self.assertIn("[auto] (2/2) Starting install for codex", output)
            self.assertNotIn("Ghost-ALICE OS installation Process Report", output)
            self.assertNotIn("rerun with --verbose", output)

    def test_install_sh_auto_tty_output_starts_report_before_live_updates(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh auto-detect test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".claude").mkdir()
            (temp_home / ".codex").mkdir()

            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env.setdefault("TERM", "xterm-256color")

            source = checkout_copy(self)
            return_code, output = _run_pty(
                [bash, str(source / "install.sh"), "--skip-source-health", "task-router"],
                env=env,
                cwd=source,
            )

            expected_common_targets = _skill_target_count("task-router") + 1
            skill_sync_line = f"  [2/5] Skill sync          [{expected_common_targets}] common targets"
            initial_line = (
                f"        Common targets      [------------------------------] "
                f"[0/{expected_common_targets}] common targets synced"
            )
            final_line = (
                f"\r\x1b[2K        Common targets      [##############################] "
                f"[{expected_common_targets}/{expected_common_targets}] "
                "common targets synced on all platforms"
            )
            self.assertEqual(return_code, 0, msg=output)
            self.assertEqual(output.count("Ghost-ALICE OS installation Process Report"), 1)
            self.assertIn(f"  Skills: [{expected_common_targets}] common targets", output)
            self.assertIn(skill_sync_line, output)
            self.assertIn(initial_line, output)
            self.assertNotIn("  [3/5] Hooks               pending", output)
            self.assertNotIn("\x1b[11A\r", output)
            self.assertNotIn("\x1b[1B\r", output)
            self.assertNotIn("        Sync [", output)
            self.assertIn(final_line, output)
            live_lines = _printable_live_progress_lines(output)
            self.assertTrue(live_lines, msg=output)
            self.assertLess(output.index(initial_line), output.rindex(final_line))
            self.assertIn("  [5/5] Verification        ok", output)

    def test_install_sh_auto_addon_report_counts_addon_common_target(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh addon auto-detect test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".claude").mkdir()
            (temp_home / ".codex").mkdir()

            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env["GHOST_ALICE_INSTALL_PROGRESS"] = "0"

            source = checkout_copy(self)
            result = subprocess.run(
                [bash, str(source / "install.sh"), "--addon-source", ADDON_FIXTURE.as_posix(), "--skip-source-health"],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            output = result.stderr + result.stdout
            self.assertEqual(result.returncode, 0, msg=output)
            self.assertIn("  Platform: claude, codex", result.stdout)
            self.assertIn("  Skills: [25] common targets", result.stdout)
            self.assertIn("[25/25] common targets synced on all platforms", result.stdout)
            self.assertNotIn("[25/24]", result.stdout)

    def test_install_sh_auto_detect_accepts_git_addon_tag_after_parent_prepares_source(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh addon auto-detect test")
        if not shutil.which("git"):
            self.skipTest("git executable is required for tagged addon source test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            temp_home = temp_root / "home"
            temp_home.mkdir()
            (temp_home / ".claude").mkdir()
            (temp_home / ".codex").mkdir()
            addon_repo = temp_root / "addon-repo"
            shutil.copytree(ADDON_FIXTURE, addon_repo)
            for command in (
                ["git", "init"],
                ["git", "add", "."],
                ["git", "-c", "user.name=Ghost ALICE Test", "-c", "user.email=test@example.com", "commit", "-m", "fixture"],
                ["git", "tag", "v1"],
            ):
                subprocess.run(
                    command,
                    cwd=addon_repo,
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env["GHOST_ALICE_INSTALL_PROGRESS"] = "0"

            source = checkout_copy(self)
            result = subprocess.run(
                [
                    bash,
                    str(source / "install.sh"),
                    "--addon-source",
                    addon_repo.resolve().as_uri(),
                    "--addon-tag",
                    "v1",
                    "--skip-source-health",
                    "task-router",
                ],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            output = result.stderr + result.stdout
            self.assertEqual(result.returncode, 0, msg=output)
            self.assertIn("  Platform: claude, codex", result.stdout)
            self.assertIn("common targets synced on all platforms", result.stdout)
            self.assertNotIn("--addon-tag can only be used with git URL addon sources", output)

    def test_install_sh_default_output_uses_process_report_with_dynamic_counts(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh integration test")

        requested_skills = ["coding-convention"]
        expected_total_targets = _skill_target_count(*requested_skills) + 1

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"

            source = checkout_copy(self)
            result = subprocess.run(
                [bash, str(source / "install.sh"), "--platform", "codex", "--skip-source-health", *requested_skills],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            self.assertIn("Ghost-ALICE OS installation Process Report", result.stdout)
            self.assertIn("Target", result.stdout)
            self.assertIn("  Platform: codex", result.stdout)
            self.assertIn(f"  Skills: [{expected_total_targets}] targets", result.stdout)
            self.assertIn("  Hooks: registration requested", result.stdout)
            self.assertIn("  Visibility Level: [dynamic]", result.stdout)
            self.assertIn("Progress", result.stdout)
            self.assertIn("  [1/5] Preflight           ok", result.stdout)
            self.assertIn(
                f"  [2/5] Skill sync          [0] [Current], [0] [updated], [{expected_total_targets}] [newly added]",
                result.stdout,
            )
            self.assertIn(
                "  [3/5] codex Hooks: installed",
                result.stdout,
            )
            self.assertIn("  [4/5] Runtime config      Visibility Level=[dynamic]", result.stdout)
            self.assertIn("  [5/5] Verification        ok", result.stdout)
            # Codex has no /visibility command; only the Claude tail names it.
            self.assertNotIn("/visibility", result.stdout)
            self.assertIn("Details", result.stdout)
            logs = list((temp_home / ".ghost-alice" / "install").glob("*.log"))
            self.assertEqual(len(logs), 1)
            self.assertTrue(logs[0].is_file())
            self.assertIn(f"  log: {logs[0]}", result.stdout)
            self.assertIn("rerun with --verbose to show per-skill actions", result.stdout)
            self.assertNotIn("\r[2/5] Skill sync [", result.stdout)
            self.assertNotIn("[install_hooks]", result.stdout)
            self.assertNotIn("brainstorming → copied", result.stdout)
            self.assertNotIn("→ copied (copy-only compatibility mode)", result.stdout)

    def test_install_sh_moves_deprecated_installed_skills_out_of_discovery_path(self) -> None:
        from installer_assets import write_ownership_marker
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh integration test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            source = checkout_copy(self)
            skills_root = temp_home / ".agents" / "skills"
            for name in ("harness-security-scan", "session-intent-guard"):
                skill_dir = skills_root / name
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text(f"# stale {name}\n", encoding="utf-8")
                write_ownership_marker(skill_dir, platform='codex', asset_id=name, source_repo=str(source),
                                       source_commit='fixture-before-upgrade', install_mode='copy')

            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"

            result = subprocess.run(
                [bash, str(source / "install.sh"), "--platform", "codex", "--skip-source-health", "coding-convention"],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            self.assertFalse((skills_root / "harness-security-scan").exists())
            self.assertFalse((skills_root / "session-intent-guard").exists())
            backup_root = temp_home / ".ghost-alice" / "deprecated-skill-backups"
            self.assertFalse(backup_root.exists())

    def test_install_sh_tty_output_uses_one_line_skill_sync_counter(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh integration test")

        requested_skills = ["coding-convention"]
        expected_total = _skill_target_count(*requested_skills) + 1

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env.setdefault("TERM", "xterm-256color")

            source = checkout_copy(self)
            return_code, output = _run_pty(
                [bash, str(source / "install.sh"), "--platform", "codex", "--skip-source-health", *requested_skills],
                env=env,
                cwd=source,
            )
            self.assertEqual(return_code, 0, msg=output)
            self.assertIn("\r  [2/5] Skill sync          [0] [Current], [0] [updated], [0] [newly added]", output)
            self.assertIn(
                f"\r  [2/5] Skill sync          [0] [Current], [0] [updated], [{expected_total}] [newly added]",
                output,
            )
            self.assertEqual(output.count("Ghost-ALICE OS installation Process Report"), 1)

    def test_install_sh_zsh_entrypoint_uses_bash_shebang_live_counter(self) -> None:
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("zsh executable is required for install.sh entrypoint test")

        requested_skills = ["coding-convention"]
        expected_total = _skill_target_count(*requested_skills) + 1

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env.setdefault("TERM", "xterm-256color")

            source = checkout_copy(self)
            return_code, output = _run_pty(
                [
                    zsh,
                    "-lc",
                    "./install.sh --platform codex --skip-source-health coding-convention",
                ],
                env=env,
                cwd=source,
            )

            self.assertEqual(return_code, 0, msg=output)
            self.assertIn("\r  [2/5] Skill sync          [0] [Current], [0] [updated], [0] [newly added]", output)
            self.assertIn(
                f"\r  [2/5] Skill sync          [0] [Current], [0] [updated], [{expected_total}] [newly added]",
                output,
            )
            self.assertEqual(output.count("Ghost-ALICE OS installation Process Report"), 1)

    def test_install_sh_zsh_default_auto_guards_empty_optional_arrays(self) -> None:
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("zsh executable is required for install.sh entrypoint test")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"
            env.setdefault("TERM", "xterm-256color")

            source = checkout_copy(self)
            return_code, output = _run_pty(
                [
                    zsh,
                    "-lc",
                    "./install.sh --skip-source-health",
                ],
                env=env,
                cwd=source,
            )

            self.assertEqual(return_code, 0, msg=output)
            self.assertNotIn("ADDON_SOURCES[@]: unbound variable", output)
            self.assertNotIn("ARGS[@]: unbound variable", output)
            self.assertEqual(output.count("Ghost-ALICE OS installation Process Report"), 1)

    def _write_existing_config(self, home: Path, profile: str) -> Path:
        config_dir = home / ".ghost-alice"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": "ghost-alice-config.v1",
                    "agent_visibility": {"profile": profile},
                    "strict_session_log": {"mode": "always"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return config_path

    def test_install_sh_defaults_visibility_dynamic_over_existing_config_without_flag(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh integration test")

        requested_skills = ["coding-convention"]
        for existing in ("strict", "minimal"):
            with self.subTest(existing=existing):
                with tempfile.TemporaryDirectory() as temp_dir:
                    temp_home = Path(temp_dir)
                    (temp_home / ".codex").mkdir()
                    config_path = self._write_existing_config(temp_home, existing)
                    env = installer_env(temp_home)
                    env["GHOST_ALICE_LANG"] = "en"

                    source = checkout_copy(self)
                    result = subprocess.run(
                        [bash, str(source / "install.sh"), "--platform", "codex", "--skip-source-health", *requested_skills],
                        cwd=source,
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )

                    self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
                    self.assertIn("  Visibility Level: [dynamic]", result.stdout)
                    self.assertIn(
                        "  [4/5] Runtime config      Visibility Level=[dynamic]",
                        result.stdout,
                    )
                    saved = json.loads(config_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["agent_visibility"]["profile"], "dynamic")

    def test_install_sh_report_reflects_flag_over_existing_config(self) -> None:
        bash = _find_test_bash()
        if not bash:
            self.skipTest("bash executable is required for install.sh integration test")

        requested_skills = ["coding-convention"]
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            (temp_home / ".codex").mkdir()
            config_path = self._write_existing_config(temp_home, "strict")
            env = installer_env(temp_home)
            env["GHOST_ALICE_LANG"] = "en"

            source = checkout_copy(self)
            result = subprocess.run(
                [bash, str(source / "install.sh"), "--platform", "codex", "--visibility", "minimal", "--skip-source-health", *requested_skills],
                cwd=source,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            self.assertIn("  Visibility Level: [minimal]", result.stdout)
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["agent_visibility"]["profile"], "minimal")


if __name__ == "__main__":
    unittest.main()
