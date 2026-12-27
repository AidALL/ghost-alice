import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from scripts.tests.test_check_prose_wrapping import write_text

SCRIPT = REPO_ROOT / "scripts" / "validate_public_surfaces.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "skill-validation.yml"
RUNNER = REPO_ROOT / "scripts" / "run_installer_compat_tests.py"


class PublicSurfaceParityValidatorTest(unittest.TestCase):
    def run_validator(self, repo: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--repo-root", str(repo), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def load_json_output(self, result: subprocess.CompletedProcess[str]) -> dict:
        self.assertTrue(
            result.stdout.strip().startswith("{"),
            msg="validator must emit JSON in --json mode; stderr was:\n" + result.stderr,
        )
        return json.loads(result.stdout)

    def make_fixture(self, tmp: Path) -> Path:
        skills = [
            {"name": "alpha", "path": "alpha/SKILL.md", "family": "domain"},
            {"name": "beta", "path": "beta/SKILL.md", "family": "system"},
            {
                "name": "using-coding-convention",
                "path": "coding-convention/using-coding-convention/SKILL.md",
                "family": "coding-convention",
            },
        ]
        write_text(
            tmp / "skill-catalog" / "skills.json",
            json.dumps({"skills": skills}, ensure_ascii=False, indent=2),
        )
        write_text(
            tmp / "README.md",
            """
            ## Quick Start

            ## Addons

            ```bash
            bash install.sh --addon-source <repository-or-path>
            ```

            ## Documentation Map

            ## Contributing And Validation

            ```bash
            python scripts/validate_public_surfaces.py
            ```
            """,
        )
        for skill in skills:
            name = skill["name"]
            path = skill["path"]
            write_text(tmp / ".claude" / "commands" / f"{name}.md", f"@{path}\n\n$ARGUMENTS\n")
        return tmp

    def test_public_surface_validator_passes_current_repo(self) -> None:
        result = self.run_validator(REPO_ROOT)

        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
        data = self.load_json_output(result)
        self.assertEqual(data["error_count"], 0, msg=result.stdout)

    def test_validator_accepts_compact_readme_entrypoint_without_live_skill_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            write_text(
                repo / "README.md",
                """
                # Ghost-ALICE OS

                Ghost-ALICE OS is an agent governance layer for AI work.

                ## Quick Start

                ```bash
                bash install.sh
                ```

                ## Addons

                An addon is installed from its own repository or a local path.

                ```bash
                bash install.sh --addon-source <repository-or-path>
                ```

                ## Documentation Map

                - [Skill catalog guide](./docs/reference/skills.md)

                ## Contributing And Validation

                ```bash
                python3 scripts/validate_public_surfaces.py
                ```
                """,
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 0, msg=result.stdout)
        data = self.load_json_output(result)
        self.assertEqual(data["error_count"], 0, msg=result.stdout)

    def test_homepage_has_public_metadata_without_internal_badges(self) -> None:
        text = (REPO_ROOT / "index.html").read_text(encoding="utf-8")

        descriptions = dict(re.findall(
            r'<meta (name="description"|property="og:description") content="([^"]+)">', text))
        self.assertEqual(set(descriptions), {'name="description"', 'property="og:description"'})
        self.assertTrue(descriptions['name="description"'].strip())
        self.assertEqual(descriptions['name="description"'], descriptions['property="og:description"'])
        self.assertNotIn("session-intent-" + "guard", text)
        for forbidden in (
            'class="gate-key">task-router',
            'class="mechanism-name">task-router',
            'class="skill-chip">task-router',
        ):
            self.assertNotIn(forbidden, text)

    def test_public_docs_do_not_render_legacy_intent_guard_label(self) -> None:
        public_paths = [
            REPO_ROOT / "README.md",
            REPO_ROOT / "index.html",
            REPO_ROOT / "docs" / "reference" / "repository-structure.md",
            REPO_ROOT / "docs" / "ko" / "README.md",
        ]
        legacy_name = "session-intent-" + "guard"
        visible_legacy_patterns = (
            f"[{legacy_name}",
            f">{legacy_name}",
            f"{legacy_name}      ",
        )

        offenders = []
        for path in public_paths:
            text = path.read_text(encoding="utf-8")
            for pattern in visible_legacy_patterns:
                if pattern in text:
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {pattern}")

        self.assertEqual(offenders, [])

    def test_public_docs_do_not_render_stale_design_data_residue(self) -> None:
        public_paths = [
            REPO_ROOT / "index.html",
            REPO_ROOT / "docs" / "reference" / "repository-structure.md",
            REPO_ROOT / "docs" / "ko" / "reference" / "repository-structure.md",
        ]
        stale_patterns = ("Design Data", "design data")

        offenders = []
        for path in public_paths:
            text = path.read_text(encoding="utf-8")
            for pattern in stale_patterns:
                if pattern in text:
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {pattern}")

        self.assertEqual(offenders, [])

    def assert_accessible_homepage(self, text: str) -> None:
        # Actor, judgment and return-path meaning requires source-backed review;
        # these checks cover addressable navigation and accessible references.
        self.assertIn('class="skip-link"', text)
        ids = re.findall(r'\bid="([^"]+)"', text)
        self.assertEqual(len(ids), len(set(ids)), "HTML IDs must be unique")
        labels = re.findall(r'aria-labelledby="([^"]+)"', text)
        self.assertTrue(labels, "Homepage sections need accessible names")
        for label in labels:
            self.assertTrue(set(label.split()) <= set(ids), label)
        self.assertIn('href="#main"', text)
        self.assertIn("main", ids)

    def test_main_version_matches_core_on_both_homepages_and_roadmaps(self) -> None:
        version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        for page in ("index.html", "index_ko.html", "roadmap.html", "roadmap_ko.html"):
            with self.subTest(page=page):
                text = (REPO_ROOT / page).read_text(encoding="utf-8")
                self.assertEqual(re.findall(r"main <b>([^<]+)</b>", text), [version])

    def test_homepage_languages_share_navigation_and_accessible_structure(self) -> None:
        english = (REPO_ROOT / "index.html").read_text()
        korean = (REPO_ROOT / "index_ko.html").read_text()
        self.assert_accessible_homepage(english)
        self.assert_accessible_homepage(korean)
        self.assertIn('<html lang="ko">', korean)
        self.assertIn('href="./index.html"', korean)
        self.assertIn('href="./index_ko.html"', english)
        self.assertEqual(re.findall(r'\bid="([^"]+)"', english), re.findall(r'\bid="([^"]+)"', korean))

    def test_roadmaps_share_navigation_language_and_theme_controls(self) -> None:
        pages = []
        for language, suffix, alternate in (("en", "", "_ko"), ("ko", "_ko", "")):
            home = (REPO_ROOT / f"index{suffix}.html").read_text(encoding="utf-8")
            self.assertIn(f'href="./roadmap{suffix}.html"', home)
            roadmap = (REPO_ROOT / f"roadmap{suffix}.html").read_text(encoding="utf-8")
            self.assert_accessible_homepage(roadmap)
            self.assertIn(f'<html lang="{language}">', roadmap)
            self.assertIn(f'href="./index{suffix}.html"', roadmap)
            self.assertIn(f'href="./roadmap{alternate}.html"', roadmap)
            for page in (home, roadmap):
                self.assertIn('src="./docs/assets/theme.js"', page)
                self.assertIn('href="./docs/assets/home.css"', page)
                self.assertEqual(re.findall(r'data-theme-choice="([^"]+)"', page), ["system", "light", "dark"])
            pages.append(re.findall(r'\bid="([^"]+)"', roadmap))
        self.assertEqual(pages[0], pages[1])

    def test_validator_detects_repo_root_homepage_link_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            write_text(
                repo / "index.html",
                """
                <div class="hero-logo-lockup">
                  <img src="imgs/Ghost-ALICE_logo.png" alt="Ghost-ALICE OS">
                </div>
                <section id="routes">
                  <h2>Where to go next</h2>
                  <a href="./getting-started/installation.md">Install</a>
                  <a href="./getting-started/uninstall.md">Uninstall</a>
                  <a href="./policies/installer-platform-compatibility-matrix.md">Matrix</a>
                  <a href="./ko/README.md">Korean docs</a>
                </section>
                """,
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 2, msg=result.stdout)
        data = self.load_json_output(result)
        messages = "\n".join(finding["message"] for finding in data["findings"])
        self.assertIn("index.html", messages)
        self.assertIn("repo-root-relative", messages)

    def test_validator_detects_readme_entrypoint_marker_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            readme = repo / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8").replace("## Addons", "## Extras"),
                encoding="utf-8",
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 2, msg=result.stdout)
        data = self.load_json_output(result)
        messages = "\n".join(finding["message"] for finding in data["findings"])
        self.assertIn("README.md", messages)
        self.assertIn("## Addons", messages)

    def test_validator_detects_claude_wrapper_target_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            (repo / ".claude" / "commands" / "alpha.md").write_text(
                "@beta/SKILL.md\n\n$ARGUMENTS\n",
                encoding="utf-8",
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 2, msg=result.stdout)
        data = self.load_json_output(result)
        messages = "\n".join(finding["message"] for finding in data["findings"])
        self.assertIn(".claude/commands/alpha.md", messages)
        self.assertIn("alpha/SKILL.md", messages)

    def test_validator_rejects_addon_command_wrapper_checked_into_core(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            write_text(
                repo / ".claude" / "commands" / "hwpx.md",
                "@hwpx/SKILL.md\n\n$ARGUMENTS\n",
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 2, msg=result.stdout)
        data = self.load_json_output(result)
        messages = "\n".join(finding["message"] for finding in data["findings"])
        self.assertIn("addon command wrapper must not live in core", messages)
        self.assertIn(".claude/commands/hwpx.md", messages)

    def test_validator_rejects_evolution_alias_when_skill_evolution_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self.make_fixture(Path(td))
            skills_path = repo / "skill-catalog" / "skills.json"
            data = json.loads(skills_path.read_text(encoding="utf-8"))
            data["skills"].append(
                {
                    "name": "skill-evolution",
                    "path": "skill-evolution/SKILL.md",
                    "family": "governance",
                }
            )
            skills_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            write_text(
                repo / ".claude" / "commands" / "skill-evolution.md",
                "@skill-evolution/SKILL.md\n\n$ARGUMENTS\n",
            )
            write_text(
                repo / ".claude" / "commands" / "evolution.md",
                "@skill-evolution/SKILL.md\n\n$ARGUMENTS\n",
            )

            result = self.run_validator(repo)

        self.assertEqual(result.returncode, 2, msg=result.stdout)
        data = self.load_json_output(result)
        messages = "\n".join(finding["message"] for finding in data["findings"])
        self.assertIn("use skill-evolution.md instead of local alias", messages)
        self.assertIn(".claude/commands/evolution.md", messages)

    def test_skill_validation_workflow_runs_public_surface_validator(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")

        self.assertIn("python3 scripts/validate_public_surfaces.py", workflow)

    def test_installer_compat_runner_includes_public_surface_contract_group(self) -> None:
        runner = RUNNER.read_text(encoding="utf-8")

        self.assertIn('"public-surface-contract"', runner)
        self.assertIn('"scripts.tests.test_validate_public_surfaces"', runner)


if __name__ == "__main__":
    unittest.main()
