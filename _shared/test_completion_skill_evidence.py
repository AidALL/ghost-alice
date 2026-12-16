#!/usr/bin/env python3
"""Core records the response model's per-claim and whole-response judgments and checks their original bindings."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from stop_hook_testing import (
    WITHOUT_SELF_REPORT, WITH_SELF_REPORT,
    assert_stop_observation, run_reviewed_stop,
)


class StopHookSkillEvidenceTests(unittest.TestCase):
    def test_first_claude_stop_accepts_review_without_procedural_markers(self):
        payload = run_reviewed_stop(message=WITHOUT_SELF_REPORT)
        assert_stop_observation(self, payload)
        self.assertTrue(payload["stop_notice"]["response_reference"])

    def test_claude_records_missing_evidence_as_unaccepted_without_continuation(self):
        broken = WITHOUT_SELF_REPORT.replace("    evidence: python check.py exited 0\n", "")
        payload = run_reviewed_stop(message=broken)
        assert_stop_observation(self, payload, issue='evidence', repair_target='completion_metadata')

    def test_codex_self_report_lines_neither_establish_nor_block_the_review(self):
        # Codex once read the printed skill-call line as its skill audit; Core's review now decides.
        for verdict, issue in (("supported", None), ("unsupported", "response-unsupported")):
            with self.subTest(verdict=verdict):
                payload = run_reviewed_stop(platform="codex", message=WITH_SELF_REPORT, review_verdict=verdict)
                assert_stop_observation(self, payload, issue=issue)


if __name__ == "__main__":
    unittest.main()
