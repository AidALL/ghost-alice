"""Codex transcript adapter: the answer link key of a Codex hook input and of a Codex transcript row.

The answer link key is the turn_id of the turn that takes an input: Codex writes it in the hook input of the
prompt and in the host-only metadata of a response_item row of that turn. Core code only compares two keys
for equality and does not interpret them.

Dependencies: none.
"""


def hook_link_key(hook_payload):
    """The turn_id of a Codex hook input, the answer link key of its input; None without a non-empty one."""
    value = hook_payload.get('turn_id')
    return value if isinstance(value, str) and value else None


def row_link_key(payload):
    """The turn_id in the host-only metadata of a response_item row's payload; None without a non-empty one."""
    metadata = payload.get('internal_chat_message_metadata_passthrough')
    value = metadata.get('turn_id') if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else None
