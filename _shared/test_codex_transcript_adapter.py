"""Codex transcript adapter: answer link keys of a hook input and of a transcript row. Python standard library."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_transcript_adapter as adapter


TURN = 'turn-1'
# Payloads of response_item rows, without the host-only metadata in which Codex writes the row's turn ID.
USER_MESSAGE = dict(type='message', role='user', content=[dict(type='input_text', text='Request.')])
ASSISTANT_MESSAGE = dict(type='message', role='assistant', phase='final_answer',
                         content=[dict(type='output_text', text='Answer.')])
FUNCTION_CALL = dict(type='function_call', call_id='call', name='read', arguments='{}')


def with_metadata(payload, metadata):
    """The payload with internal_chat_message_metadata_passthrough, where Codex writes the row's turn ID."""
    return dict(payload, internal_chat_message_metadata_passthrough=metadata)


class LinkKeyTests(unittest.TestCase):
    """The key of a prompt hook input is its turn_id; the key of a response_item row is the turn_id in its metadata."""

    def test_hook_link_key_is_the_nonempty_turn_id_of_the_hook_input(self):
        hook = dict(session_id='thread', turn_id=TURN, hook_event_name='UserPromptSubmit', prompt='Request.')
        self.assertEqual(adapter.hook_link_key(hook), TURN)
        others = {
            'no turn ID': {key: value for key, value in hook.items() if key != 'turn_id'},
            'empty turn ID': dict(hook, turn_id=''),
            'null turn ID': dict(hook, turn_id=None),
            'turn ID that is not text': dict(hook, turn_id=5),
        }
        for name, payload in others.items():
            with self.subTest(hook=name):
                self.assertIsNone(adapter.hook_link_key(payload))

    def test_row_link_key_is_the_nonempty_turn_id_in_the_metadata_of_any_row(self):
        rows = {
            'typed user message': with_metadata(USER_MESSAGE, dict(turn_id=TURN, content_item_kinds=['user.text'])),
            'environment context message': with_metadata(
                USER_MESSAGE, dict(turn_id=TURN, content_item_kinds=['environments.environment_context'])),
            'assistant message': with_metadata(ASSISTANT_MESSAGE, dict(turn_id=TURN)),
            'function call': with_metadata(FUNCTION_CALL, dict(turn_id=TURN)),
        }
        for name, payload in rows.items():
            with self.subTest(payload=name):
                self.assertEqual(adapter.row_link_key(payload), TURN)
        others = {
            'no metadata': USER_MESSAGE,
            'null metadata': with_metadata(USER_MESSAGE, None),
            'metadata that is not an object': with_metadata(USER_MESSAGE, TURN),
            'metadata without a turn ID': with_metadata(USER_MESSAGE, dict(content_item_kinds=['user.text'])),
            'empty turn ID': with_metadata(USER_MESSAGE, dict(turn_id='')),
            'null turn ID': with_metadata(USER_MESSAGE, dict(turn_id=None)),
            'turn ID that is not text': with_metadata(USER_MESSAGE, dict(turn_id=5)),
            'turn context payload, whose turn ID is outside the metadata': dict(turn_id=TURN),
        }
        for name, payload in others.items():
            with self.subTest(payload=name):
                self.assertIsNone(adapter.row_link_key(payload))


if __name__ == '__main__':
    unittest.main()
