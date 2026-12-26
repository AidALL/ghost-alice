#!/usr/bin/env python3
"""
validate_entrypoints.py. Governance entrypoint reliability smoke test.

Checks in CI whether task-router, using-coding-convention, and the verification
pipeline are actually runnable. This script is a thin automatic guard for
"are rule documents placed so they can really load and trigger?" It does not
judge semantic matching quality; it checks only existence, shape, and consistency.

Usage:
    python3 scripts/validate_entrypoints.py           # run every check
    python3 scripts/validate_entrypoints.py --json    # JSON output for CI

Dependencies:
    Python 3.11+ standard library only.
    Requires prebuilt skill-catalog/skills.json. Fails when missing.

Exit codes:
    0: every check passed
    1: I/O error
    2: one or more ERROR findings
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '_shared'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from global_rule_blocks import platform_contract_text, GlobalRuleBlockError
from skill_metadata import load_skill_catalog
from markdown_structure import atx_heading, iter_unfenced_lines
from validate_skills import _github_anchor


ENTRYPOINT_SKILLS = {
    "task-router": "task-router/SKILL.md",
    "using-coding-convention": "coding-convention/using-coding-convention/SKILL.md",
}

SSOT_RULES_FILE = "platforms/common-governance.md"
SSOT_IMPORT_FILES = ["CLAUDE.md"]
PLATFORM_PORTS = [
    "platforms/claude/CLAUDE.md",
    "platforms/codex/AGENTS.md",
]

REQUIRED_TASK_ROUTER_PHRASES = [
    ("meta:\\* calls", r"meta:\*"),
]

REQUIRED_USING_CC_PHRASES = [
    ("Session Intent and Work Selection owner reference", r"Session Intent and Work Selection sections"),
]

# Entrypoints delegate procedures to these source owners. Check their wiring,
# including target existence, without requiring copied procedure prose.
REQUIRED_OWNER_REFERENCES = {
    ENTRYPOINT_SKILLS["using-coding-convention"]: (
        "../systematic-debugging/SKILL.md#incident-accounting-and-continuation",
    ),
}

NAMED_PROCEDURE_OWNERS = {
    'session-intent-analyzer': 'session-intent-analyzer/SKILL.md',
    'task-router': 'task-router/SKILL.md',
    'verification-before-completion': 'coding-convention/verification-before-completion/SKILL.md',
    'merge-companion': 'merge-companion/SKILL.md',
}


class Finding:
    __slots__ = ("severity", "area", "check", "message")

    def __init__(self, severity: str, area: str, check: str, message: str):
        self.severity = severity
        self.area = area
        self.check = check
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "area": self.area,
            "check": self.check,
            "message": self.message,
        }


def check_owner_references(repo: Path, rel: str, text: str, area: str, findings: list[Finding]) -> None:
    """Validate canonical Markdown links and inline source-path references."""
    references = {
        link or inline
        for link, inline in re.findall(r"\]\(([^()\s]+)\)|`([^`\n]+)`", text)
    }
    for reference in REQUIRED_OWNER_REFERENCES.get(rel, ()):
        if reference not in references:
            findings.append(
                Finding("ERROR", area, "owner-reference", f"{rel} is missing owner reference '{reference}'.")
            )
            continue
        target, _, anchor = reference.partition("#")
        owner = (repo / rel).parent / target
        if not owner.is_file():
            findings.append(
                Finding("ERROR", area, "owner-missing", f"{rel} owner reference '{reference}' targets a missing file.")
            )
            continue
        if anchor:
            headings = re.findall(r"(?m)^#{1,6}\s+(.+?)\s*#*\s*$", owner.read_text(encoding="utf-8"))
            anchors = {_github_anchor(heading) for heading in headings}
            if anchor not in anchors:
                findings.append(
                    Finding("ERROR", area, "owner-anchor", f"{rel} owner reference '{reference}' targets a missing heading.")
                )


def check_entrypoint_skills_exist(repo: Path, findings: list[Finding]) -> None:
    for name, rel in ENTRYPOINT_SKILLS.items():
        path = repo / rel
        if not path.is_file():
            findings.append(
                Finding("ERROR", "entrypoint", "exist", f"{rel} is missing. Entrypoint skill is absent.")
            )


def check_ssot_rules(repo: Path, findings: list[Finding]) -> None:
    ssot = repo / SSOT_RULES_FILE
    if not ssot.is_file():
        findings.append(
            Finding("ERROR", "ssot", "exist", f"{SSOT_RULES_FILE} is missing. Philosophy SSOT is absent.")
        )
        return
    text = ssot.read_text(encoding="utf-8")
    for name, owner in NAMED_PROCEDURE_OWNERS.items():
        if name not in text:
            findings.append(Finding('ERROR', 'ssot', 'owner-reference', f'{SSOT_RULES_FILE} is missing owner reference {name}.'))
        elif not (repo / owner).is_file():
            findings.append(Finding('ERROR', 'ssot', 'owner-missing', f'{SSOT_RULES_FILE} owner {name} targets a missing file.'))
    check_owner_references(repo, SSOT_RULES_FILE, text, "ssot", findings)


def check_ssot_imports(repo: Path, findings: list[Finding]) -> None:
    """Check whether CLAUDE.md imports @AGENTS.md."""
    for rel in SSOT_IMPORT_FILES:
        path = repo / rel
        if not path.is_file():
            findings.append(
                Finding("WARNING", "ssot-import", "exist", f"{rel} is missing. Platform loader is absent.")
            )
            continue
        parts, previous_end = [], 0
        for offset, line in iter_unfenced_lines(path.read_text(encoding="utf-8")):
            heading = atx_heading(offset, line)
            if offset > previous_end or heading:
                parts.append('\n\n')
            parts.append(line)
            if heading:
                parts.append('\n\n')
            previous_end = offset + len(line)
        visible = []
        for paragraph in re.split(r'\n[ \t]*\n', ''.join(parts)):
            cursor = 0
            while cursor < len(paragraph):
                if paragraph[cursor] == '\\' and paragraph[cursor:cursor + 2] in ('\\\\', '\\`'):
                    visible.append(paragraph[cursor:cursor + 2])
                    cursor += 2
                elif paragraph[cursor] == '`':
                    end = cursor + 1
                    while end < len(paragraph) and paragraph[end] == '`':
                        end += 1
                    closing = next((run for run in re.finditer(r'`+', paragraph[end:])
                                    if len(run[0]) == end - cursor), None)
                    visible.append(' ' if closing else paragraph[cursor:end])
                    cursor = end + closing.end() if closing else end
                else:
                    visible.append(paragraph[cursor])
                    cursor += 1
            visible.append('\n\n')
        text = ''.join(visible)
        if not re.search(r'(?<![\w@/])@(?:\./)?AGENTS\.md(?![\w./-])', text):
            findings.append(
                Finding(
                    "ERROR",
                    "ssot-import",
                    "chain",
                    f"{rel} does not load AGENTS.md. Add `@AGENTS.md`.",
                )
            )


def check_platform_ports(repo: Path, findings: list[Finding]) -> None:
    """Check that global platform ports carry the common entry sections and name task-router."""
    for rel in PLATFORM_PORTS:
        path = repo / rel
        if not path.is_file():
            findings.append(
                Finding(
                    "WARNING",
                    "platform-port",
                    "exist",
                    f"{rel} is missing. Platform port is absent.",
                )
            )
            continue
        try:
            text = platform_contract_text(path)
        except GlobalRuleBlockError as error:
            findings.append(Finding("ERROR", "platform-port", "common-source", str(error)))
            continue

        # The composed platform contract carries the common input entry sections.
        missing = [name for name in ("Session Intent", "Work Selection")
                   if not re.search(rf"(?m)^##\s+{name}\s*$", text)]
        if missing:
            findings.append(
                Finding(
                    "ERROR",
                    "platform-port",
                    "entry-sections",
                    f"{rel} is missing the common {' and '.join(missing)} section. Platform sessions lack the input entry rules.",
                )
            )
        if "task-router" not in text:
            findings.append(
                Finding(
                    "ERROR",
                    "platform-port",
                    "mention",
                    f"{rel} does not mention task-router. The port does not explicitly point to the entrypoint skill.",
                )
            )


def check_task_router_body(repo: Path, findings: list[Finding]) -> None:
    path = repo / ENTRYPOINT_SKILLS["task-router"]
    if not path.is_file():
        return  # Already caught by the existence check.
    text = path.read_text(encoding="utf-8")
    for label, pattern in REQUIRED_TASK_ROUTER_PHRASES:
        if not re.search(pattern, text):
            findings.append(
                Finding(
                    "ERROR",
                    "task-router",
                    "body",
                    f"task-router/SKILL.md is missing '{label}'. pattern: {pattern!r}",
                )
            )
    check_owner_references(repo, ENTRYPOINT_SKILLS["task-router"], text, "task-router", findings)


def check_using_cc_body(repo: Path, findings: list[Finding]) -> None:
    path = repo / ENTRYPOINT_SKILLS["using-coding-convention"]
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    for label, pattern in REQUIRED_USING_CC_PHRASES:
        if not re.search(pattern, text):
            findings.append(
                Finding(
                    "ERROR",
                    "using-coding-convention",
                    "body",
                    f"using-coding-convention/SKILL.md is missing '{label}'. pattern: {pattern!r}",
                )
            )
    check_owner_references(repo, ENTRYPOINT_SKILLS["using-coding-convention"], text, "using-coding-convention", findings)


def check_catalog_contains_entrypoints(repo: Path, findings: list[Finding]) -> None:
    catalog_path = repo / "skill-catalog" / "skills.json"
    if not catalog_path.is_file():
        findings.append(
            Finding(
                "ERROR",
                "catalog",
                "exist",
                "skill-catalog/skills.json is missing. Run build_catalog.py first.",
            )
        )
        return
    try:
        catalog = load_skill_catalog(catalog_path)
    except json.JSONDecodeError as e:
        findings.append(
            Finding("ERROR", "catalog", "parse", f"skill-catalog/skills.json parse failed: {e}")
        )
        return
    except (OSError, UnicodeError) as error:
        findings.append(
            Finding("ERROR", "catalog", "read", f"skill-catalog/skills.json read failed: {error}")
        )
        return
    except ValueError as error:
        findings.append(
            Finding("ERROR", "catalog", "shape", f"skill-catalog/skills.json shape error: {error}")
        )
        return
    names = {skill["name"] for skill in catalog["skills"]}
    for required in ENTRYPOINT_SKILLS:
        if required not in names:
            findings.append(
                Finding(
                    "ERROR",
                    "catalog",
                    "entry",
                    f"catalog does not register '{required}'. Rerun build_catalog.py.",
                )
            )


def check_validator_scripts_runnable(repo: Path, findings: list[Finding]) -> None:
    """Check whether build_catalog.py --check and validate_skills.py actually run.
    If --check mode is unavailable, only attempt import."""
    scripts = [
        ("build_catalog.py", [sys.executable, "scripts/build_catalog.py", "--check"]),
        ("validate_skills.py", [sys.executable, "scripts/validate_skills.py", "--json"]),
        ("validate_entrypoints.py", None),
    ]
    for name, cmd in scripts:
        script_path = repo / "scripts" / name.split(" ")[0]
        if not script_path.is_file():
            findings.append(
                Finding(
                    "ERROR",
                    "validator",
                    "exist",
                    f"scripts/{name} is missing. Validation entrypoint is absent.",
                )
            )
            continue
        if cmd is None:
            continue
        try:
            result = subprocess.run(
                cmd,
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode not in (0, 2):
                # 0: OK, 2: validate_skills.py ERROR findings. Both mean execution itself succeeded.
                findings.append(
                    Finding(
                        "ERROR",
                        "validator",
                        "runnable",
                        f"scripts/{name} execution failed. exit {result.returncode}. stderr: {result.stderr[:200]}",
                    )
                )
        except subprocess.TimeoutExpired:
            findings.append(
                Finding(
                    "ERROR",
                    "validator",
                    "timeout",
                    f"scripts/{name} exceeded 60 seconds. Possible infinite loop.",
                )
            )
        except OSError as e:
            findings.append(
                Finding(
                    "ERROR",
                    "validator",
                    "oserror",
                    f"scripts/{name} cannot execute: {e}",
                )
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    repo = Path(args.repo_root).resolve()
    findings: list[Finding] = []

    check_entrypoint_skills_exist(repo, findings)
    check_ssot_rules(repo, findings)
    check_ssot_imports(repo, findings)
    check_platform_ports(repo, findings)
    check_task_router_body(repo, findings)
    check_using_cc_body(repo, findings)
    check_catalog_contains_entrypoints(repo, findings)
    check_validator_scripts_runnable(repo, findings)

    error_count = sum(1 for f in findings if f.severity == "ERROR")
    warning_count = sum(1 for f in findings if f.severity == "WARNING")

    if args.json:
        print(
            json.dumps(
                {
                    "error_count": error_count,
                    "warning_count": warning_count,
                    "findings": [f.to_dict() for f in findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Entrypoint smoke test: repo={repo}")
        for f in findings:
            print(f"  [{f.severity}] {f.area} / {f.check}: {f.message}")
        print(f"Result: ERROR {error_count}, WARNING {warning_count}")

    return 2 if error_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
