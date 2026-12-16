"""Native Stop retains the explicit control's route-binding requirement."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from stop_hook_testing import HOOK, assert_stop_observation


class ExplicitControlRouteBindingTests(unittest.TestCase):
    def run_hook(self, text, platform):
        with tempfile.TemporaryDirectory() as directory:
            env = {key: value for key, value in os.environ.items()
                   if key in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC"}}
            result = subprocess.run(
                [sys.executable, "-B", str(HOOK), "--platform", platform],
                input=json.dumps({"session_id": "fixture-stop", "last_assistant_message": text}), text=True,
                capture_output=True, check=True,
                env=dict(env, HOME=directory, USERPROFILE=directory),
            )
        return json.loads(result.stdout)

    def test_native_stop_requires_bound_route_for_explicit_partial_control(self):
        text = "[partial-check]\n- scope: partial\n- unverified:\n  - pending: evidence missing"
        for platform in ("codex", "claude"):
            with self.subTest(platform=platform):
                assert_stop_observation(self, self.run_hook(text, platform),
                                        issue='response-route', repair_target='response_route')


if __name__ == "__main__":
    unittest.main()
