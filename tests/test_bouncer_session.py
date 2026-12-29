"""Tests for the shared session-scratch predicate.

workspace-guard's suite drives it through the outside-workspace check and
branch-guard's through `worktree remove --force` and scratch repositories. What is checked here is the
boundary itself, which both guards rely on agreeing.
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'lib'))
from bouncer_session import (  # noqa: E402
    claude_tmp_root, is_own_scratch, is_session_tmp_path)

SESS = '11111111-2222-3333-4444-555555555555'


class SessionTmpPathTests(unittest.TestCase):
    def setUp(self):
        self.root = claude_tmp_root()
        self.path = os.path.join(self.root, 'proj', SESS, 'scratchpad', 'pr1')

    def test_root_is_resolved(self):
        self.assertEqual(self.root, os.path.realpath(self.root))

    def test_own_session_path(self):
        self.assertTrue(is_session_tmp_path(self.path, SESS, self.root))

    def test_other_session_path(self):
        other = SESS.replace('1', '9')
        self.assertFalse(is_session_tmp_path(self.path, other, self.root))

    def test_empty_session_id(self):
        self.assertFalse(is_session_tmp_path(self.path, '', self.root))

    def test_session_segment_outside_root(self):
        outside = os.path.join(os.sep + 'var', SESS, 'pr1')
        self.assertFalse(is_session_tmp_path(outside, SESS, self.root))

    def test_sibling_root_prefix(self):
        sibling = self.root + '-evil' + os.sep + SESS
        self.assertFalse(is_session_tmp_path(sibling, SESS, self.root))

    def test_session_id_as_substring_only(self):
        partial = os.path.join(self.root, 'proj', SESS + 'x', 'pr1')
        self.assertFalse(is_session_tmp_path(partial, SESS, self.root))


class OwnScratchTests(unittest.TestCase):
    """The short layout names no session, so the transcript decides."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.short = os.path.join(claude_tmp_root(), 's')
        self.own = os.path.join(self.short, '000000000001')
        self.transcript = self._write('t.jsonl', os.path.join(self.own, 'scratchpad'))

    def _write(self, name, pad, **kw):
        path = os.path.join(self._tmp.name, name)
        rec = {'type': 'attachment', 'attachment': {
            'type': 'environment', 'snapshot': {'scratchpadDirectory': pad}}}
        rec.update(kw)
        with open(path, 'w') as f:
            f.write('{"type": "user"}\n' + json.dumps(rec) + '\n')
        return path

    def test_recorded_folder_is_own(self):
        for rp in (self.own, os.path.join(self.own, 'scratchpad', 'x')):
            self.assertTrue(is_own_scratch(rp, SESS, self.transcript), rp)

    def test_other_folders_are_not(self):
        for rp in (self.short, self.own + '2', os.path.join(self.short, '9', 'x')):
            self.assertFalse(is_own_scratch(rp, SESS, self.transcript), rp)

    def test_no_transcript_proves_nothing(self):
        for t in ('', os.path.join(self._tmp.name, 'missing')):
            self.assertFalse(is_own_scratch(self.own, SESS, t))

    def test_only_an_environment_record_counts(self):
        t = self._write('u.jsonl', os.path.join(self.own, 'scratchpad'), type='user')
        self.assertFalse(is_own_scratch(self.own, SESS, t))

    def test_a_record_outside_the_short_root_grants_nothing(self):
        t = self._write('v.jsonl', '/q/s/1/scratchpad')
        self.assertFalse(is_own_scratch('/q/s/1/scratchpad/x', SESS, t))

    def test_old_layout_still_counts(self):
        rp = os.path.join(claude_tmp_root(), 'proj', SESS, 'scratchpad', 'x')
        self.assertTrue(is_own_scratch(rp, SESS, ''))


if __name__ == '__main__':
    unittest.main()
