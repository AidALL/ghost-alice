"""Exercise artifact detection through the real Bash helper and a disposable runner."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "coding-convention/systematic-debugging/references/find-polluter.sh"
)


def native_bash():
    bash = shutil.which("bash")
    if os.name != "nt":
        return bash
    # Git for Windows can put git.exe on PATH while leaving bash.exe off it.
    git = shutil.which("git")
    if git:
        git_bash = Path(git).parent.parent / "bin/bash.exe"
        if git_bash.is_file():
            return str(git_bash)
    if bash and not Path(bash).as_posix().lower().endswith(("/system32/bash.exe", "/windowsapps/bash.exe")):
        return bash
    return None


BASH = native_bash()


def run_polluter(tmp_path, candidates, pattern, expected_test="", npm_exit=0):
    project = tmp_path / "project"
    project.mkdir()
    for name in candidates:
        candidate = project / name
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("// disposable test candidate\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(
        '#!/bin/sh\n'
        'printf "%s\\0" "$@" >> "$CALLS"\n'
        'if [ "$#" -eq 2 ] && [ "$1" = test ] && [ "$2" = "$EXPECTED_TEST" ]; then\n'
        '  printf "created by %s\\n" "$2" > "$POLLUTION_TARGET"\n'
        'fi\n'
        'exit "$NPM_EXIT"\n',
        encoding="utf-8",
        newline="\n",
    )
    npm.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    artifact = project / "artifact"
    calls = tmp_path / "calls"
    # Git Bash can expand wildcard arguments before the shell sees them. Pass the pattern as data
    # and supply it to the real helper inside this Bash process.
    result = subprocess.run(
        [BASH, "-c", 'export PATH="$PWD/../bin:/usr/bin:/bin"; source "$0" artifact "$POLLUTER_PATTERN"',
         SCRIPT.as_posix()],
        cwd=project,
        env={
            **{k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC"}},
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TMPDIR": str(temporary),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "LC_ALL": "C",
            "POLLUTER_PATTERN": pattern,
            "EXPECTED_TEST": expected_test,
            "POLLUTION_TARGET": "artifact",
            "CALLS": "../calls",
            "NPM_EXIT": str(npm_exit),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    arguments = calls.read_bytes().split(b"\0")[:-1] if calls.exists() else []
    return result, artifact, arguments


@unittest.skipUnless(BASH, "A native Bash is required for find-polluter.sh")
class FindPolluterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_no_candidates_reports_zero_without_invoking_runner(self):
        result, artifact, arguments = run_polluter(self.root, [], "src/**/*.test.ts")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Found 0 test files", result.stdout)
        self.assertFalse(artifact.exists())
        self.assertEqual(arguments, [])

    def test_single_candidate_keeps_exact_path_and_detects_artifact(self):
        for pattern in ("src/**/*.test.ts", "./src/**/*.test.ts"):
            for filename in ("one.test.ts", "space name.test.ts", "literal [name] $x.test.ts", "line\nbreak.test.ts"):
                with self.subTest(pattern=pattern, filename=filename), tempfile.TemporaryDirectory(dir=self.root) as directory:
                    if os.name == "nt" and "\n" in filename:
                        self.skipTest("Win32 filenames cannot contain a newline")
                    candidate = f"src/nested/{filename}"
                    result, artifact, arguments = run_polluter(
                        Path(directory), [candidate], pattern, expected_test=f"./{candidate}", npm_exit=7
                    )

                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"Test pattern: {pattern}\n", result.stdout)
                    self.assertIn("Found 1 test files", result.stdout)
                    self.assertIn("FOUND POLLUTER!", result.stdout)
                    self.assertEqual(artifact.read_text(encoding="utf-8"), f"created by ./{candidate}\n")
                    self.assertEqual(arguments, [b"test", f"./{candidate}".encode()])

    def test_runner_failure_without_artifact_does_not_claim_tests_passed(self):
        result, artifact, arguments = run_polluter(
            self.root, ["src/one.test.ts"], "./src/*.test.ts", npm_exit=7
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No new target artifact observed", result.stdout)
        self.assertIn("does not establish that tests passed", result.stdout)
        self.assertFalse(artifact.exists())
        self.assertEqual(arguments, [b"test", b"./src/one.test.ts"])

    def test_candidates_run_in_order_and_stop_after_artifact(self):
        result, artifact, arguments = run_polluter(
            self.root,
            ["src/c.test.ts", "src/a.test.ts", "src/b.test.ts"],
            "src/*.test.ts",
            expected_test="./src/b.test.ts",
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Found 3 test files", result.stdout)
        self.assertEqual(artifact.read_text(encoding="utf-8"), "created by ./src/b.test.ts\n")
        self.assertEqual(arguments, [b"test", b"./src/a.test.ts", b"test", b"./src/b.test.ts"])
