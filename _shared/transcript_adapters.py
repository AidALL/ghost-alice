"""Transcript adapter table: the name of the transcript adapter module of each host platform, and its import.

Dependencies: Python standard library; `adapter` imports the adapter module that `ADAPTERS` names.
"""
import importlib

# Name of the transcript adapter module of each host platform.
ADAPTERS = {'claude': 'claude_context_adapter', 'codex': 'codex_transcript_adapter'}


def adapter(platform):
    """The adapter module that ADAPTERS names for the platform; ValueError for a platform that it does not name.

    The import finds the module by its name and does not compare the module's file path.
    """
    if platform not in ADAPTERS:
        raise ValueError(f'No transcript adapter for platform {platform!r}')
    return importlib.import_module(ADAPTERS[platform])
