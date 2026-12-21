"""Every hook timeout is in seconds, and short enough to end a stalled hook.

Claude Code reads `timeout` in seconds. Three guards shipped 10000, a value
that reads as milliseconds and let a stalled hook hold a command for nearly
three hours (Q460).
"""
import glob
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_SECONDS = 60


def handlers():
    """(plugin, event, handler) for every hook the marketplace registers."""
    for path in sorted(glob.glob(os.path.join(
            ROOT, 'plugins', '*', 'hooks', 'hooks.json'))):
        plugin = path.split(os.sep)[-3]
        with open(path, encoding='utf-8') as f:
            for event, groups in json.load(f)['hooks'].items():
                for group in groups:
                    for handler in group['hooks']:
                        yield plugin, event, handler


class HookTimeoutTests(unittest.TestCase):
    def test_every_hook_sets_a_timeout_of_at_most_a_minute(self):
        found = list(handlers())
        self.assertEqual(len({plugin for plugin, _, _ in found}), 5)
        for plugin, event, handler in found:
            with self.subTest(plugin=plugin, event=event):
                self.assertIn('timeout', handler)
                self.assertLessEqual(handler['timeout'], MAX_SECONDS)


if __name__ == '__main__':
    unittest.main()
