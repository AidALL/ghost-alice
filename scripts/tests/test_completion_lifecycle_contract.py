"""Completion procedure discovery and the owning evidence/response contract."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '_shared'))
from global_rule_blocks import platform_contract_text


def section(text, title):
    return text.split('## ' + title + '\n', 1)[1].split('\n## ', 1)[0]


class CompletionLifecycleContractTests(unittest.TestCase):
    def test_core_accepts_the_documented_route(self):
        from response_route import validate_response_route
        schema = section((ROOT / 'session-intent-analyzer/references/ledger-schema.md').read_text(),
                         'Core Response Projection')
        route = json.loads(schema.split('```json\n', 1)[1].split('\n```', 1)[0])
        criterion = dict(id='AC1', summary='Verify the repair', source='user-said', selectable=True,
                         work_unit_id='repair', contract_revision=1)
        state = dict(platform='codex', session_id='abc', acceptance_criteria=[criterion])
        recorded, _ = validate_response_route(state, route, 'repair-check', input_event_id='example-input')
        self.assertEqual(recorded['declared_remaining_work']['items'], [])

        # A requested review of the delivered reply is a later action on a selected criterion.
        guide = ROOT / 'coding-convention/verification-before-completion/references/response-review.md'
        before = section(guide.read_text(encoding='utf-8'), 'Before delivery')
        example = before.split('```json\n', 1)[1].split('\n```', 1)[0]
        route['declared_remaining_work'] = json.loads(example)
        recorded, _ = validate_response_route(state, route, 'repair-check', input_event_id='example-input')
        item, = recorded['declared_remaining_work']['items']
        self.assertEqual(item['criterion_refs'], route['selected_criteria'])
        self.assertEqual(item['prerequisite'], 'missing')
        self.assertEqual(item['source_refs'], [])

    def test_installed_contract_includes_the_common_rules_once(self):
        common = (ROOT / 'platforms/common-governance.md').read_text()
        for name in ('platforms/claude/CLAUDE.md', 'platforms/codex/AGENTS.md'):
            with self.subTest(path=name):
                template = (ROOT / name).read_text()
                self.assertEqual(1, template.count('{{COMMON_GOVERNANCE}}'))
                self.assertNotIn(common.strip(), template)
                installed = platform_contract_text(ROOT / name)
                self.assertEqual(1, installed.count(common.strip()))
                self.assertNotIn('{{COMMON_GOVERNANCE}}', installed)


if __name__ == '__main__':
    unittest.main()
