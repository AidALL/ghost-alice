#!/usr/bin/env python3
"""Native Stop checks the supplied report and never infers a review from matching text."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from stop_hook_testing import (
    WITHOUT_SELF_REPORT, WITH_SELF_REPORT,
    assert_stop_observation, run_reviewed_stop,
)


class StopHookSkillEvidenceTests(unittest.TestCase):
    def test_documented_blocks_need_no_prior_review_and_preserve_unresolved_criteria(self):
        skill = Path(__file__).resolve().parents[1] / 'coding-convention/verification-before-completion'
        blocks = (skill / 'references/response-review.md').read_text(encoding='utf-8')
        for heading, unresolved in (('Full result', []), ('Partial result', ['installed'])):
            with self.subTest(heading=heading):
                block = blocks.split(f'### {heading}\n', 1)[1].split('```text\n', 1)[1].split('\n```', 1)[0]
                result = run_reviewed_stop(message=block, record_review=False)
                assert_stop_observation(self, result)
                notice = result['stop_notice']
                self.assertIsNone(notice['response_reference'])
                self.assertIsNone(notice['claims'])
                self.assertEqual(notice['state'], 'notice' if unresolved else 'quiet')
                self.assertEqual([row['criterion'] for row in notice['unresolved_criteria']], unresolved)

    def test_neither_a_prior_draft_nor_printed_skill_names_identify_a_delivered_reply(self):
        for platform, body in (('claude', WITHOUT_SELF_REPORT), ('codex', WITH_SELF_REPORT)):
            for prior in ('supported', 'unsupported'):
                with self.subTest(platform=platform, prior=prior):
                    payload = run_reviewed_stop(platform=platform, message=body, review_verdict=prior)
                    assert_stop_observation(self, payload)
                    notice = payload['stop_notice']
                    self.assertTrue(notice['reply_key'])
                    self.assertIsNone(notice['response_reference'])
                    self.assertIsNone(notice['claims'])

    def test_claude_records_missing_evidence_as_unaccepted_without_continuation(self):
        broken = WITHOUT_SELF_REPORT.replace("    evidence: python check.py exited 0\n", "")
        payload = run_reviewed_stop(message=broken)
        assert_stop_observation(self, payload, issue='evidence', repair_target='completion_metadata')


if __name__ == "__main__":
    unittest.main()
