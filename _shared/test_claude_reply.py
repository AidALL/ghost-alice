"""Stop attribution from a temporary Claude project transcript. Standard library only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_reply
from symlink_testing import fixture_symlink


SESSION = '43dcec1d-642f-4311-b586-e8a148463375'
PROMPT = '  What is 2 + 2?\n'
ANSWER = '  Four.\n'


def row(kind, key, parent, **props):
    return dict(type=kind, uuid=key, parentUuid=parent, sessionId=SESSION, isSidechain=False, **props)


def turn(label, parent=None):
    user = row('user', label, parent, promptId='p-' + label, turnPromptId='p-' + label,
               promptSource='sdk', origin=dict(kind='human'), turnOrigin='human',
               message=dict(role='user', content=PROMPT))
    hook = row('attachment', 'hook-' + label, label,
               attachment=dict(type='hook_system_message', hookEvent='UserPromptSubmit'))
    reply = row('assistant', 'reply-' + label, hook['uuid'],
                message=dict(role='assistant', stop_reason='end_turn', content=[dict(type='text', text=ANSWER)]))
    return [user, hook, reply]


class ClaudeReplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.path = self.home / 'projects' / 'project' / (SESSION + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.payload = dict(hook_event_name='Stop', session_id=SESSION, transcript_path=str(self.path),
                            last_assistant_message=ANSWER)

    def observe(self, rows, *, suffix=b'', **fields):
        self.path.write_bytes(b''.join(json.dumps(item).encode() + b'\n' for item in rows) + suffix)
        return claude_reply.origin(dict(self.payload, **fields), SESSION, ANSWER,
                                   source={'CLAUDE_CONFIG_DIR': str(self.home)})

    def test_repeated_prompt_and_reply_bind_the_current_native_user_uuid(self):
        rows = turn('first') + [row('system', 'stop', 'reply-first', subtype='stop_hook_summary')]
        rows += turn('again', 'stop')
        rows.insert(-1, dict(type='file-history-snapshot'))
        rows.append(row('attachment', 'tail', 'reply-again', attachment=dict(type='prompt_snapshot')))
        self.assertEqual(self.observe(rows), dict(turn_id='p-again', reply_event_id='reply-again',
                                                  prompt=PROMPT, link_key='again'))
        self.assertIsNone(self.observe(rows, prompt_id='p-first'))
        rows[4].update(promptId='p-first', turnPromptId='p-first')
        self.assertEqual(self.observe(rows, prompt_id='p-first')['link_key'], 'again')

    def test_new_direct_turn_after_tool_work_uses_the_configured_home(self):
        rows = turn('work')
        rows[-1]['message'].update(stop_reason='tool_use', content=[dict(type='tool_use')])
        user, _, reply = turn('current', 'reply-work')
        user['message']['content'] = [dict(type='text', text=PROMPT)]
        reply['parentUuid'] = user['uuid']
        self.path.write_text(''.join(json.dumps(r) + '\n' for r in [*rows, user, reply]), encoding='utf-8')
        with patch.object(os, 'environ', dict(os.environ, GHOST_ALICE_CLAUDE_DIR=str(self.home))):
            self.assertEqual(claude_reply.origin(self.payload, SESSION, ANSWER),
                             dict(turn_id='p-current', reply_event_id='reply-current', prompt=PROMPT,
                                  link_key='current'))
            self.assertIsNone(claude_reply.origin(self.payload, 'other', ANSWER))
            self.assertIsNone(claude_reply.origin(self.payload, SESSION, ANSWER.strip()))

    def test_stop_requires_one_session_and_exact_supplied_answer(self):
        for change in (dict(hook_event_name='SubagentStop'), dict(agent_id='child'), dict(agent_type='researcher'),
                       dict(agentId='child'), dict(transcriptPath='other'), dict(lastAssistantMessage='other'),
                       dict(session_id='other'), dict(sessionId='other'), dict(last_assistant_message=ANSWER.strip()),
                       dict(prompt_id='wrong'), dict(last_assistant_message=None)):
            with self.subTest(change=change):
                self.assertIsNone(self.observe(turn('one'), **change))

    def test_only_unique_native_main_transcript_can_supply_the_chain(self):
        for rel in ('foreign/' + self.path.name, 'projects/project/wrong.jsonl',
                    'projects/project/subagents/' + self.path.name):
            with self.subTest(path=rel):
                other = self.home / rel
                other.parent.mkdir(parents=True, exist_ok=True)
                other.write_text(''.join(json.dumps(r) + '\n' for r in turn('one')), encoding='utf-8')
                self.assertIsNone(self.observe(turn('one'), transcript_path=str(other)))
                other.unlink()
        second = self.home / 'projects' / 'second' / self.path.name
        second.parent.mkdir()
        second.touch()
        self.assertIsNone(self.observe(turn('one')))

    def test_transcript_link_cannot_escape_project(self):
        external = self.home / 'external'
        external.mkdir()
        (external / self.path.name).write_text(''.join(json.dumps(r) + '\n' for r in turn('one')), encoding='utf-8')
        link = self.home / 'projects' / 'linked'
        if sys.platform == 'win32':
            import _winapi
            _winapi.CreateJunction(str(external), str(link))
        else:
            fixture_symlink(link, external, target_is_directory=True)
        self.payload['transcript_path'] = str(link / self.path.name)
        self.assertIsNone(claude_reply.origin(self.payload, SESSION, ANSWER,
                                              source={'GHOST_ALICE_CLAUDE_DIR': str(self.home)}))

    def test_missing_or_conflicting_ownership_and_broken_chains(self):
        for index, change in ((0, dict(origin=None)), (0, dict(turnOrigin='sdk')), (0, dict(isMeta=True)),
                              (0, dict(turnPromptId='other')), (1, dict(sessionId='foreign')),
                              (1, dict(isSidechain=True)), (1, dict(parentUuid='missing')),
                              (1, dict(parentUuid='reply-one')), (1, dict(uuid='one')),
                              (1, dict(attachment=dict(type='queued_command', commandMode='prompt', prompt='new'))),
                              (1, dict(attachment=dict(type='tool_result'))), (2, dict(promptId='other')),
                              (2, dict(agentId='subagent')), (2, dict(uuid=None)), (2, dict(parentUuid='one')),
                              (2, dict(sessionId=None)), (2, dict(isSidechain=True))):
            with self.subTest(index=index, change=change):
                rows = turn('one')
                rows[index].update(change)
                self.assertIsNone(self.observe(rows))

    def test_tool_blocks_and_incomplete_replies_cannot_support_a_direct_answer(self):
        for change in (dict(stop_reason='tool_use'), dict(role='user'),
                       dict(content=[dict(type='text', text=ANSWER), dict(type='tool_use')]),
                       dict(content=[dict(type='text', text=ANSWER.strip())])):
            with self.subTest(change=change):
                rows = turn('one')
                rows[-1]['message'].update(change)
                self.assertIsNone(self.observe(rows))
        rows = turn('one')
        rows[0]['message']['content'] = [dict(type='tool_result', content=PROMPT)]
        self.assertIsNone(self.observe(rows))
        rows = turn('one')
        rows.insert(-1, row('assistant', 'tool', 'hook-one',
                             message=dict(role='assistant', stop_reason='tool_use', content=[dict(type='tool_use')])))
        rows[-1]['parentUuid'] = 'tool'
        self.assertIsNone(self.observe(rows))

    def test_never_search_back_past_another_message_or_an_unreadable_tail(self):
        rows = turn('one')
        for tail in (turn('two', 'reply-one')[0], dict(rows[-1], uuid='second'), rows[-1],
                     dict(rows[-1], uuid='second', parentUuid='reply-one'), None):
            with self.subTest(tail=tail):
                self.assertIsNone(self.observe(rows + [tail]))
        for suffix in (b'{', b'not-json\n', b'{"type":"user"}'):
            with self.subTest(suffix=suffix):
                self.assertIsNone(self.observe(rows, suffix=suffix))


if __name__ == '__main__':
    unittest.main()
