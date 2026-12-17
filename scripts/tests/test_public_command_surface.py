import html
import re
import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from public_text_rules import POWERSHELL_COMMAND_PATTERNS, REMOVED_COMMAND_PATTERNS, pattern_findings  # noqa: E402


# The published Windows command launches the native .cmd wrappers from PowerShell.
WINDOWS_QUICK_START = (
    'if (Test-Path "$HOME/.ghost-alice/bin/ghost-alice.cmd" -PathType Leaf) { '
    '& "$HOME/.ghost-alice/bin/ghost-alice.cmd" update --ref refs/heads/main } else { '
    'git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice"; '
    'if ($?) { & "$HOME/ghost-alice/install.cmd" } }'
)
UNIX_QUICK_START = (
    'if [ -x "$HOME/.ghost-alice/bin/ghost-alice" ]; then '
    '"$HOME/.ghost-alice/bin/ghost-alice" update --ref refs/heads/main; '
    'else git clone https://github.com/AidALL/ghost-alice.git "$HOME/ghost-alice" '
    '&& bash "$HOME/ghost-alice/install.sh"; fi'
)


def _markdown_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    if root.is_file():
        return [root]
    return sorted(
        path
        for path in root.rglob("*.md")
        if ".git" not in path.parts and "__pycache__" not in path.parts
    )


def _scan_files(paths: list[Path], patterns: dict[str, re.Pattern[str]]) -> list[str]:
    findings: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = path.read_text(encoding="utf-8", errors="replace")
        findings.extend(f"{path.relative_to(REPO_ROOT.parent)}:{line_number}: {label}: {line}"
                        for line_number, label, line in pattern_findings(text, patterns))
    return findings


class PublicCommandSurfaceTest(unittest.TestCase):
    INSTALL_PAGES = ("index.html", "index_ko.html", "roadmap.html", "roadmap_ko.html")
    PRIMARY_INSTALL_GUIDES = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "README_ko.md",
        REPO_ROOT / "docs" / "getting-started" / "installation.md",
        REPO_ROOT / "docs" / "ko" / "getting-started" / "installation.md",
    ]
    PUBLIC_DOC_SURFACES = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "README_ko.md",
        *(REPO_ROOT / name for name in INSTALL_PAGES),
        *_markdown_files(REPO_ROOT / "docs"),
    ]
    WINDOWS_NATIVE_WRAPPER_REQUIREMENTS = {
        REPO_ROOT / "docs" / "getting-started" / "installation.md": (
            r".\install.cmd"
        ),
        REPO_ROOT / "docs" / "ko" / "getting-started" / "installation.md": (
            r".\install.cmd"
        ),
    }

    PATTERNS = REMOVED_COMMAND_PATTERNS

    # The primary install guides must not name install.ps1 at all; POWERSHELL_COMMAND_PATTERNS forbids only a call of it.
    PUBLIC_INSTALL_FORBIDDEN_PATTERNS = {
        **POWERSHELL_COMMAND_PATTERNS,
        "PowerShell installer entrypoint": re.compile(r"install\.ps1", re.IGNORECASE),
    }

    PUBLIC_DOC_FORBIDDEN_PATTERNS = POWERSHELL_COMMAND_PATTERNS

    def test_primary_install_guides_avoid_powershell_style_public_surface(self) -> None:
        self.assertEqual([], _scan_files(self.PRIMARY_INSTALL_GUIDES, self.PUBLIC_INSTALL_FORBIDDEN_PATTERNS))

    def test_primary_install_guides_include_windows_native_wrapper_examples(self) -> None:
        missing: list[str] = []
        for path, phrase in self.WINDOWS_NATIVE_WRAPPER_REQUIREMENTS.items():
            if phrase not in path.read_text(encoding="utf-8"):
                missing.append(f"{path.relative_to(REPO_ROOT.parent)} missing {phrase!r}")
        self.assertEqual([], missing)
        for readme, guide in (
            (REPO_ROOT / "README.md", "./docs/getting-started/installation.md"),
            (REPO_ROOT / "README_ko.md", "./docs/ko/getting-started/installation.md"),
        ):
            text = readme.read_text(encoding="utf-8")
            with self.subTest(readme=readme.name):
                self.assertIn(guide, text)

    def test_doc_indexes_link_to_quick_install_before_checkout_instructions(self) -> None:
        for directory, section in (("docs", "quick-install"), ("docs/ko", "빠른-설치")):
            with self.subTest(directory=directory):
                text = (REPO_ROOT / directory / "README.md").read_text(encoding="utf-8")
                quick_install = text.split("\n## ", 2)[1]
                self.assertIn(f"(./getting-started/installation.md#{section})", quick_install)
                self.assertIn("Windows", quick_install)
                self.assertIn("Linux", quick_install)
                self.assertNotIn("bash install.sh", quick_install)

    def test_first_install_commands_match_the_published_one_liners(self) -> None:
        for path in self.PRIMARY_INSTALL_GUIDES:
            with self.subTest(path=path):
                text = path.read_text(encoding="utf-8")
                quick_start = text.split("\n## ", 2)[1]
                commands = re.findall(r"^```(\w+)\n(.*?)\n```", quick_start, re.MULTILINE | re.DOTALL)
                self.assertEqual(commands[:2], [("text", WINDOWS_QUICK_START), ("bash", UNIX_QUICK_START)])
                self.assertIn("### Windows · PowerShell", quick_start.split("```text", 1)[0])
                self.assertIn("### Linux · macOS · WSL", quick_start.split("```bash", 1)[0])

    def test_site_copy_sources_match_the_install_guides(self) -> None:
        for name in self.INSTALL_PAGES:
            with self.subTest(page=name):
                text = (REPO_ROOT / name).read_text(encoding="utf-8")
                install = text.partition('id="get-started"')[2].partition("</section>")[0]
                commands = re.findall(r"<pre><code>(.*?)</code></pre>", install, re.DOTALL)
                self.assertEqual([html.unescape(c) for c in commands], [WINDOWS_QUICK_START, UNIX_QUICK_START])
                self.assertIn('src="./docs/assets/quick-install.js"', text)
                self.assertIn("Windows", install)
                self.assertIn("Linux", install)

    def test_public_docs_avoid_powershell_style_installer_command_surface(self) -> None:
        self.assertEqual([], _scan_files(self.PUBLIC_DOC_SURFACES, self.PUBLIC_DOC_FORBIDDEN_PATTERNS))

    def test_repo_docs_do_not_publish_removed_or_unimplemented_commands(self) -> None:
        self.assertEqual([], _scan_files(self.PUBLIC_DOC_SURFACES, self.PATTERNS))

    def test_repo_docs_have_ko_counterpart_for_each_english_markdown_file(self) -> None:
        english_root = REPO_ROOT / "docs"
        korean_root = english_root / "ko"
        english = {
            path.relative_to(english_root)
            for path in _markdown_files(english_root)
            if "ko" not in path.relative_to(english_root).parts
        }
        korean = {
            path.relative_to(korean_root)
            for path in _markdown_files(korean_root)
        }
        self.assertEqual(english, korean)


if __name__ == "__main__":
    unittest.main()
