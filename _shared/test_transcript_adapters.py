"""Transcript adapter table: the adapter module of each host platform. Python standard library."""
from pathlib import Path
import sys
import types
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_context_adapter
import codex_transcript_adapter
import transcript_adapters


class AdapterTableTests(unittest.TestCase):
    """A host platform names one transcript adapter module; a platform the table does not name is rejected."""

    def test_adapter_returns_the_module_that_the_table_names_for_the_platform(self):
        self.assertEqual(transcript_adapters.ADAPTERS,
                         {'claude': 'claude_context_adapter', 'codex': 'codex_transcript_adapter'})
        self.assertIs(transcript_adapters.adapter('claude'), claude_context_adapter)
        self.assertIs(transcript_adapters.adapter('codex'), codex_transcript_adapter)

    def test_adapter_rejects_a_platform_that_the_table_does_not_name(self):
        for platform in ('other', 'unknown', '', 'Codex'):
            with self.subTest(platform=platform):
                with self.assertRaises(ValueError):
                    transcript_adapters.adapter(platform)

    def test_top_level_names_are_the_table_the_lookup_and_imported_modules(self):
        defined = {name for name, value in vars(transcript_adapters).items()
                   if not (name.startswith('__') and name.endswith('__')) and not isinstance(value, types.ModuleType)}
        self.assertEqual(defined, {'ADAPTERS', 'adapter'})


if __name__ == '__main__':
    unittest.main()
