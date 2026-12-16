"""Native assessment preserves the submitted body without a printed trace."""

import unittest

from test_completion_recovery import VALID
from stop_hook_testing import assert_stop_observation, run_reviewed_stop


class TraceDisplayRepairTests(unittest.TestCase):
    def test_fresh_native_body_does_not_replace_core_review(self):
        payload = run_reviewed_stop(message=VALID, record_review=False)
        observed = assert_stop_observation(self, payload,
            issue='assessment-required', repair_target='completion_metadata')
        self.assertNotIn('Invoke the Claude Code Skill tool', observed['body_issue'])

    def test_valid_completion_needs_no_display_trace(self):
        for platform in ("codex", "claude"):
            with self.subTest(platform=platform):
                assert_stop_observation(self, run_reviewed_stop(message=VALID, platform=platform))

    def test_bad_evidence_assessment_does_not_replay_business_payload(self):
        invalid = VALID.replace("    evidence: python check.py exited 0\n", "")
        for platform in ("codex", "claude"):
            for host in ("cli", "sdk-cli", "unknown-host"):
                with self.subTest(platform=platform, host=host):
                    result = run_reviewed_stop(message=invalid, platform=platform, entrypoint=host)
                    observed = assert_stop_observation(self, result,
                        issue='must include evidence', repair_target='completion_metadata')
                    self.assertNotIn('delivery-route:', observed['body_issue'])
                    self.assertNotIn('response_text', result)

if __name__ == "__main__":
    unittest.main()
