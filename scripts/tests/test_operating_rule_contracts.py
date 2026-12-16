"""Operating model responsibilities and the procedures that own their detail."""
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '_shared'))
from global_rule_blocks import platform_contract_text


class OperatingRuleContractTest(unittest.TestCase):
    def test_stop_diagrams_separate_the_reply_writer_from_the_read_only_check(self):
        for page in ('architecture.md', 'architecture_ko.md'):
            with self.subTest(page=page):
                text = (ROOT / page).read_text(encoding='utf-8')
                calls = {}
                for sender, recipient, operation in re.findall(
                        r'^\s*(\w+)->>(\w+):.*?\b(assess_stop|record_reply_text)\b', text, re.MULTILINE):
                    calls[operation] = (sender, recipient)
                self.assertEqual(set(calls), {'assess_stop', 'record_reply_text'})
                handler, checker = calls['assess_stop']
                writer_caller, ledger = calls['record_reply_text']
                self.assertEqual(writer_caller, handler)
                self.assertNotEqual(checker, ledger)
                self.assertRegex(text, r'(?a)record_reply_text[^\n]+\bobservation_id\b')
                self.assertIn('`reply_key`', text)
                self.assertIn('response-review.md#prepare-and-record-the-response-review', text)

    def test_stop_example_reports_the_unresolved_criterion_without_judging_the_reply(self):
        from stop_notice import render

        message = dict(comparison_scope='turn', issues=[], unsupported_claims=[],
                       unresolved_criteria=[dict(criterion='c2', reason='The original test result is missing.')],
                       remaining_work=dict(declared=True, items=[]))
        expected = render(message)
        for page in ('architecture.md', 'architecture_ko.md'):
            with self.subTest(page=page):
                text = (ROOT / page).read_text(encoding='utf-8')
                examples = re.findall(r'```text\n(Ghost-ALICE Stop notice:.*?)\n```', text, re.DOTALL)
                self.assertIn(expected, examples)

    def test_direct_answers_and_clarifications_preserve_authority_and_avoid_governance_work(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        intent = common.split('## Session Intent\n', 1)[1].split('\n## ', 1)[0]
        selection = common.split('## Work Selection\n', 1)[1].split('\n## ', 1)[0]
        for term in ("does not cancel work that the human user's instructions authorize",
                     "When the human user's input leaves more than one reasonable reading",
                     'ask the human user before that action'):
            self.assertIn(term, intent)
        for term in ('apply the direct-answer rule below; applying it loads no skill',
                     'A direct answer reads no skills, accesses no ledger, registers no response route'):
            self.assertIn(term, selection)
        self.assertIn('Do not substitute another session', common)
        self.assertIn('A missing or pending identity of the session, repository, installation or of the input that Core code records as the current input blocks the writes that depend on it', common)
        self.assertIn('stored result or available tool grants no authority', common)
        self.assertIn("Do not derive installation or write authority from default paths. The current session metadata and paths stated in the human user's input or the common contract identify the installation and session. This identification does not grant write authority", common)
        self.assertIn('The host executes tools and enforces permissions', common)
        self.assertIn('`session-intent-analyzer`: reading or writing the `interpreted-as` record', common)

    def test_checkpoint_condition_is_known_before_acting(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        trace = common.split('## io-trace Transparency Rule\n', 1)[1].split('\n## ', 1)[0]
        for phrase in ('Before a tool call that changes an authority boundary, a tool call made to obtain information for an open work decision',
                       'A tool call that repeats an earlier call needs no tool checkpoint while no denial, mismatch or relevant state change has occurred'):
            self.assertIn(phrase, trace)

    def test_rendered_contracts_carry_no_retired_instructions(self):
        for name in ('platforms/codex/AGENTS.md', 'platforms/claude/CLAUDE.md'):
            body = platform_contract_text(ROOT / name)
            for retired in ('End every normal response with `[io-trace]`',
                            'Output an `[io-trace]` block at the end of every normal response'):
                with self.subTest(path=name, retired=retired):
                    self.assertNotIn(retired, body)

    def test_reuse_instruction_contract_stays_at_its_owner(self):
        reference = (ROOT / 'coding-convention/verification-before-completion/references/verify-or-reuse.md').read_text()
        for phrase in ('same session', 'new user input alone',
                       'observed instruction change', 'retained body is lost',
                       'execute the applicable workflow for the input the response model is answering'):
            self.assertIn(phrase, reference)

    def test_focus_further_checks_and_sufficient_correction_are_distinct_decisions(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        for term in ('micro', 'meso', 'macro', 'meta', 'runs a further check only when'):
            self.assertIn(term, common)
        router = (ROOT / 'task-router/SKILL.md').read_text()
        self.assertIn('how deep the correction must go', router)
        self.assertIn('systematic-debugging', router)

    def test_focus_changes_are_shown_with_a_reason(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        operating = common.split('## Operating Model\n', 1)[1].split('\n## ', 1)[0]
        for phrase in ('the object of the current judgment', 'When the focus differs from the last one shown',
                       '`[focus: micro -> meta]`', 'with a one-phrase reason'):
            self.assertIn(phrase, operating)
        selection = common.split('## Work Selection\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('other than a focus line', selection)

    def test_visibility_does_not_disable_audit_or_execution(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        self.assertIn('The hook runner writes the hook log and the io-trace hook writes the io-trace records at every visibility level', common)
        self.assertIn('Do not print full io-trace records or the hook log', common)
        self.assertIn('A displayed trace does not establish proof', common)

    def test_external_and_evaluator_details_are_reachable_from_verification(self):
        skill = ROOT / 'coding-convention/verification-before-completion/SKILL.md'
        body = skill.read_text()
        for name in ('external-tool-evidence.md', 'evaluator-artifacts.md'):
            self.assertIn('references/' + name, body)
            reference = skill.parent / 'references' / name
            self.assertTrue(reference.is_file())
        external = (skill.parent / 'references/external-tool-evidence.md').read_text()
        for field in ('source-locator', 'accessible_url', 'file_path', 'region'):
            self.assertIn(field, external)

    def test_adversarial_protocol_has_evidence_driven_convergence(self):
        skill = (ROOT / 'adversarial-verification/SKILL.md').read_text()
        protocol = (ROOT / 'adversarial-verification/references/round-protocol.md').read_text()
        convergence = (ROOT / 'adversarial-verification/references/convergence-rules.md').read_text()
        self.assertIn('references/round-protocol.md', skill)
        self.assertIn('references/convergence-rules.md', skill)
        self.assertIn('first cycle includes every required distinct axis', protocol)
        self.assertIn('no decision-relevant uncertainty or attainable relevant delta remains', convergence)
        self.assertIn('default is unanimity', convergence)
        self.assertIn('50-round safety cap cannot be increased', convergence)
        self.assertIn('preserves the unmet convergence requirement', convergence)

    def test_development_entrypoint_defers_known_behavior_to_tdd(self):
        entry = (ROOT / 'coding-convention/using-coding-convention/SKILL.md').read_text()
        tdd = (ROOT / 'coding-convention/test-driven-development/SKILL.md').read_text()
        self.assertIn('test-driven-development', entry)
        self.assertIn('expected behavior is known', tdd)
        self.assertIn('observe this intended failure before writing production code', tdd)
        self.assertIn('Run the same relevant target and inspect its result', tdd)
        self.assertIn('affected additional checks', tdd)
        self.assertIn('A passing implementation must not depend on weakening a valid requirement', tdd)


if __name__ == '__main__':
    unittest.main()
