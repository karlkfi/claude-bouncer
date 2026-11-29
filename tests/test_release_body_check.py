"""Tests for the release-body math gate itself.

The gate asserts a property of the notes files, so it stays green whenever
they happen to be clean -- including once it has quietly stopped reading them.
These plant the shapes that shipped broken and require the gate to report
them, and plant the forms GitHub leaves alone and require it to stay quiet.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'scripts', 'release-body-check.py')

_spec = importlib.util.spec_from_file_location('release_body_check', SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

BROKEN = ('* fix(lib): scan each nested ${, $( and $(( start once per parse (Q370) '
          'by @karlkfi in https://github.com/karlkfi/claude-bouncer/pull/385\n')


class BareDollarLines(unittest.TestCase):
    def test_a_shipped_broken_title_is_reported(self):
        self.assertEqual([n for n, _ in gate.bare_dollar_lines(BROKEN)], [1])

    def test_a_single_dollar_is_reported(self):
        # One `$` renders nothing alone, but pairs with the next one in the
        # paragraph, which the gate cannot see the way GitHub does.
        self.assertTrue(gate.bare_dollar_lines('stop $pipestatus silencing it\n'))

    def test_code_spans_fences_and_escapes_pass(self):
        text = ('* scan nested `${`, `$(` and `$((` start once\n'
                'a ``$(echo `x`)`` span\n'
                '```\n'
                'echo "$HOME" $((1+1))\n'
                '```\n'
                'costs \\$5\n')
        self.assertEqual(gate.bare_dollar_lines(text), [])

    def test_a_dollar_after_a_closed_span_is_reported(self):
        self.assertTrue(gate.bare_dollar_lines('`ok` then $X\n'))


class Main(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        for rel, _ in gate.EXCLUSIONS:
            self.write(rel, 'flag $VAR-prefixed paths\n')

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def run_gate(self):
        r = subprocess.run([sys.executable, SCRIPT, self.root],
                           capture_output=True, text=True)
        return r.returncode, r.stdout

    def test_clean_tree_passes(self):
        self.write('plugins/prod-guard/docs/releases/v9.0.0.md', '* `$X` is fine\n')
        rc, out = self.run_gate()
        self.assertEqual(rc, 0, out)
        self.assertIn('1 release bodies hold no bare $ (3 excluded)', out)

    def test_bare_dollar_fails_with_its_line(self):
        self.write('plugins/prod-guard/docs/releases/v9.0.0.md', 'intro\n' + BROKEN)
        rc, out = self.run_gate()
        self.assertEqual(rc, 1)
        self.assertIn('plugins/prod-guard/docs/releases/v9.0.0.md:2:', out)

    def test_the_releases_readme_is_not_a_body(self):
        self.write('plugins/prod-guard/docs/releases/README.md', 'costs $5 and $6\n')
        rc, out = self.run_gate()
        self.assertEqual(rc, 0, out)

    def test_an_exclusion_that_no_longer_matches_fails(self):
        rel = gate.EXCLUSIONS[0][0]
        self.write(rel, 'flag `$VAR`-prefixed paths\n')
        rc, out = self.run_gate()
        self.assertEqual(rc, 1)
        self.assertIn('%s: excluded' % rel, out)

    def test_a_missing_excluded_file_fails(self):
        os.remove(os.path.join(self.root, gate.EXCLUSIONS[0][0]))
        rc, out = self.run_gate()
        self.assertEqual(rc, 1)
        self.assertIn('excluded but not found', out)


if __name__ == '__main__':
    unittest.main()
