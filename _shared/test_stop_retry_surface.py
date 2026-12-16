"""Core Stop observes review defects without requesting response retries."""

import subprocess
import sys
import unittest

from stop_hook_testing import HOOK, assert_stop_observation, run_reviewed_stop


ANSWER = "Business result: 82 hours 40 minutes."
CHECK_WITHOUT_EVIDENCE = """[completion-check]
- acceptance-criteria:
  - calculation: recompute the operating time [source: user-said]
- claim-evidence-map:
  - claim: operating time was checked
    criterion: calculation
    verdict: pass
- unverified:
  - none
"""
DEFECTIVE = f"{ANSWER}\n\n{CHECK_WITHOUT_EVIDENCE}"
INTERACTIVE = ("claude-desktop", "claude-vscode", "remote_desktop", "remote_mobile")


class StopRetrySurfaceTests(unittest.TestCase):
    def test_unknown_option_ends_with_a_usage_error(self):
        # Every Stop registration since v0.1.0 passes only --platform, through the runner that maps exit 2 to 1.
        result = subprocess.run([sys.executable, str(HOOK), "--platform", "claude", "--format", "json"],
                                input="{}", text=True, capture_output=True)
        self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_historical_closure_prose_is_not_a_submission(self):
        historical = "기존 검증 기록에 따르면 로컬 설치 수정을 완료했습니다. 원래 근거와 시각을 설명합니다."
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                payload = run_reviewed_stop(message=historical, platform=platform, record_review=False)
                assert_stop_observation(self, payload)

    def test_partial_withdrawal_requires_review_and_cannot_supply_false_pass(self):
        partial = ("앞선 [completion-check]의 최종화 형식을 철회합니다. 상태는 부분 완료입니다. "
                   "일반 DBCS 자동 교정과 명시된 미검증 항목이 남아 있으며, 기존 검증 근거·시각·결론은 유지합니다. "
                   "추가 검증은 실행하지 않았습니다.")
        payload = run_reviewed_stop(message=partial, platform="codex", record_review=False)
        assert_stop_observation(self, payload)
        payload = run_reviewed_stop(message=partial, platform="codex")
        assert_stop_observation(self, payload)
        payload = run_reviewed_stop(message=partial + " 수정은 완료했습니다.", platform="codex",
                                    review_verdict="unsupported")
        assert_stop_observation(self, payload, issue="response-unsupported:")

    def test_metadata_repair_reports_each_format_defect_once(self):
        malformed = "[completion-check]\n- claim-evidence-map:\n  - claim: report verified\n    verdict: pass (9 checks)\n- unverified:\n  - pending evidence\n"
        payload = run_reviewed_stop(message=malformed, platform="codex")
        observed = assert_stop_observation(self, payload, issue="include evidence",
                                           repair_target="completion_metadata")
        for expected in ("include evidence",
                         "Invalid verdict value", "unverified section"):
            self.assertEqual(observed["body_issue"].count(expected), 1)

    def test_defective_proof_is_observed_without_delivery_requests_on_every_host(self):
        for platform in ("claude", "codex"):
            for entrypoint in (*INTERACTIVE, "cli", "sdk-cli", "sdk-ts", "sdk-py", "some-future-host", None):
                with self.subTest(platform=platform, entrypoint=entrypoint):
                    payload = run_reviewed_stop(message=DEFECTIVE, entrypoint=entrypoint, platform=platform)
                    observed = assert_stop_observation(self, payload,
                        issue="Every claim-evidence-map entry must include evidence",
                        repair_target="completion_metadata")
                    self.assertNotIn("delivery-route:", observed["body_issue"])
                    self.assertNotIn("The prior answer is visible", observed["body_issue"])
                    self.assertNotIn("response_text", payload)

    def test_host_visibility_scratchpad_and_claim_delta_do_not_select_output_repair(self):
        options = ({"host_context": {"delivery_surface": "visible_transcript"}},
                   {"host_context": {"delivery_surface": "final_only"}},
                   {"host_context": {"delivery_surface": "unknown"}},
                   {"scratchpad_dir": "/tmp/native-probe-scratchpad"},
                   {"claims_changed": True})
        for platform in ("claude", "codex"):
            for entrypoint in ("cli", "claude-desktop", "sdk-cli", None):
                for supplied in options:
                    with self.subTest(platform=platform, entrypoint=entrypoint, supplied=supplied):
                        payload = run_reviewed_stop(message=DEFECTIVE, entrypoint=entrypoint,
                                                    platform=platform, hook_fields=supplied)
                        observed = assert_stop_observation(self, payload,
                            issue="must include evidence", repair_target="completion_metadata")
                        self.assertNotIn("delivery-route:", observed["body_issue"])
                        self.assertNotIn("prior_answer_ref", observed)

    def test_repeated_defects_remain_unaccepted_without_retry_notice_or_replay(self):
        for platform in ("claude", "codex"):
            for entrypoint in ("claude-desktop", "sdk-cli"):
                with self.subTest(platform=platform, entrypoint=entrypoint):
                    first = run_reviewed_stop(message=DEFECTIVE, entrypoint=entrypoint, platform=platform)
                    assert_stop_observation(self, first, issue="must include evidence")
                    second = run_reviewed_stop(message=CHECK_WITHOUT_EVIDENCE, entrypoint=entrypoint,
                                               platform=platform, hook_fields={"stop_hook_active": True})
                    repeated = assert_stop_observation(self, second,
                        issue="must include evidence", repair_target="completion_metadata")
                    self.assertNotIn("after one retry", repeated["body_issue"])
                    self.assertNotIn("response_text", second)


if __name__ == "__main__":
    unittest.main()
