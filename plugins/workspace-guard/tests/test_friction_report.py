#!/usr/bin/env python3
"""Tests for scripts/friction-report.py.

Run with: python3 scripts/run-tests.py

Covers the pure parsing/normalization helpers and an end-to-end pass over a
synthetic transcript so the attachment-parsing and toolUseID join are pinned.
"""
import collections
import contextlib
import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import unittest
from importlib import util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "friction-report.py"

_spec = util.spec_from_file_location("friction_report", SCRIPT)
fr = util.module_from_spec(_spec)
_spec.loader.exec_module(fr)


class CategorizeTests(unittest.TestCase):
    def test_outside_bucket(self):
        reason = ("Outside-workspace path(s): /etc/passwd, ../x. Fix: use a "
                  "path inside the project root, or read the file with the "
                  "Read/Grep/Glob tools instead of bash.")
        self.assertEqual(fr.categorize(reason),
                         {'outside': ['/etc/passwd', '../x']})

    def test_all_three_buckets_concatenated(self):
        reason = ("Outside-workspace path(s): a. Fix: x. "
                  "Runtime-expanded arg(s) bash resolves but the hook can't: "
                  "$f. Fix: y. "
                  "Relative path(s) after an untracked cd: b. Fix: z.")
        cats = fr.categorize(reason)
        self.assertEqual(set(cats), {'outside', 'expand', 'untracked'})
        self.assertEqual(cats['expand'], ['$f'])

    def test_attribution_prefix_still_categorizes(self):
        # Every blocking reason — ask and deny alike — leads with
        # `workspace-guard: `. REASON_PATTERNS are applied unanchored, so the
        # categories survive the prefix rather than falling into 'other'.
        reason = ("workspace-guard: Outside-workspace path(s): /q5-fake. "
                  "Fix: use a path inside the project root.")
        self.assertEqual(fr.categorize(reason), {'outside': ['/q5-fake']})

    def test_every_category_survives_the_prefix(self):
        # `ask` is the dominant verdict in a real corpus, so the prefix now
        # lands on nearly every reason the report sees. Each category is
        # checked with the prefix on, including that the leading token is not
        # captured into the token list.
        for prefixed, expected in (
                ("workspace-guard: Outside-workspace path(s): a, ../b. Fix: x.",
                 {'outside': ['a', '../b']}),
                ("workspace-guard: Runtime-expanded arg(s) bash resolves but "
                 "the hook can't: $f. Fix: y.", {'expand': ['$f']}),
                ("workspace-guard: Relative path(s) after an untracked cd: c. "
                 "Fix: z.", {'untracked': ['c']})):
            self.assertEqual(fr.categorize(prefixed), expected)

    def test_deny_only_categories(self):
        # host-temp, sibling-checkout and unanchored-kill reasons are denies in
        # the default configuration, so they were invisible while the report
        # read the attachment stream alone. Each has to bucket by name rather
        # than fall into 'other', or the deny count says nothing about what was
        # blocked.
        for reason, expected in (
                ("workspace-guard: Host-wide temp path(s): /tmp/q83-fake, "
                 "/var/tmp/x. Host-wide temp is shared across every session "
                 "and worktree. Use ./tmp/ instead.",
                 {'hosttemp': ['/tmp/q83-fake', '/var/tmp/x']}),
                ("workspace-guard: Sibling-checkout write(s) blocked: writing "
                 "into a different checkout of this repo lands your change on "
                 "the wrong branch. `../other/a.txt` is inside another "
                 "checkout of this repo (/r, on branch main).",
                 {'sibling': []}),
                ("workspace-guard: Cross-session scratch write(s) blocked: "
                 "that scratch dir belongs to a different session of this "
                 "project. `/fake-tmp/claude-0/-proj/sess-b/scratchpad/x`. "
                 "Fix: write to `/fake-tmp/claude-0/-proj/sess-a/scratchpad`, "
                 "this session's own scratchpad.",
                 {'crosssession': []}),
                ("workspace-guard: Cross-session scratch access blocked: "
                 "each Claude Code session's scratch is private to it. "
                 "`/fake-tmp/claude-0/s/222/scratchpad/x`. Fix: to get "
                 "another session's output, ask it with SendMessage.",
                 {'crosssession': []}),
                ("workspace-guard: Unanchored process kill(s) blocked: a "
                 "pattern that names no path in this workspace matches the "
                 "same process in every checkout on this host. `pkill` "
                 "pattern `node` names no path in this workspace.",
                 {'kill': []})):
            self.assertEqual(fr.categorize(reason), expected)

    def test_sed_script_reason_buckets_by_name(self):
        # Q232's deny. Its token is a sed script, so it must not land in
        # 'outside' and be ranked as a path someone reached for.
        reason = ("workspace-guard: sed script read as a path: /^#/d. Fix: "
                  "after `sed -i ''`, macOS (BSD) sed takes the next argument "
                  "as the script.")
        self.assertEqual(fr.categorize(reason), {'sedscript': ['/^#/d']})

    def test_sed_expansion_reason_buckets_by_name(self):
        # Q335's deny, whose token is a script rather than a path.
        reason = ("workspace-guard: sed script built from a value the hook "
                  "cannot read: s/a/$(cat v)/. Fix: write the script literally.")
        self.assertEqual(fr.categorize(reason), {'sedexpand': ['s/a/$(cat v)/']})

    def test_awk_target_reason_buckets_by_target(self):
        # Q334's ask, whose token is an awk expression rather than a path.
        reason = ("workspace-guard: awk program opens a file the hook cannot "
                  "name: $1 \".txt\". The target is a variable, a field or a "
                  "concatenation.")
        self.assertEqual(fr.categorize(reason), {'awktarget': ['$1 ".txt"']})

    def test_unrecognized_reason_buckets_as_other(self):
        self.assertEqual(fr.categorize("Guarded commands target workspace/pipe only"),
                         {'other': []})

    def test_another_guards_reason_buckets_as_other(self):
        self.assertEqual(fr.categorize("Command runs against the production cluster."),
                         {'other': []})


class DenyFromResultTests(unittest.TestCase):
    """A deny survives only as the error text handed back to the agent."""

    def _block(self, text, is_error=True, **kw):
        return dict({'type': 'tool_result', 'tool_use_id': 'toolu_D',
                     'is_error': is_error, 'content': text}, **kw)

    def test_attribution_opener_names_the_guard(self):
        got = fr.deny_from_result(self._block(
            "workspace-guard: Host-wide temp path(s): /tmp/q83-fake. "
            "Host-wide temp is shared across every session and worktree."))
        self.assertEqual(got[0], 'workspace-guard')

    def test_error_prefixed_opener_still_matches(self):
        got = fr.deny_from_result(self._block(
            "Error: foreground-guard: `sleep` parks the main thread for ~120 s."))
        self.assertEqual(got[0], 'foreground-guard')

    def test_harness_prefix_is_read_through_and_dropped(self):
        # How Claude Code has handed a block back since 2.1.281.
        for tool in ("Bash", "Edit", "mcp__x-y__z"):
            with self.subTest(tool=tool):
                got = fr.deny_from_result(self._block(
                    f"PreToolUse:{tool} hook error: prod-guard: blocked."))
                self.assertEqual(got, ('prod-guard', 'prod-guard: blocked.'))

    def test_the_prefix_alone_names_no_guard(self):
        self.assertIsNone(fr.deny_from_result(self._block(
            "PreToolUse:Bash hook error: error: pathspec 'x' did not match")))

    def test_pre_attribution_reason_is_still_recovered(self):
        # Every deny in the corpus this was measured on predates the
        # `workspace-guard: ` opener, so the reason wording is the only key
        # those records have.
        got = fr.deny_from_result(self._block(
            "Host-wide temp path(s): /tmp/q83-fake. Host-wide temp is shared "
            "across every session and worktree."))
        self.assertEqual(got, ('workspace-guard', got[1]))

    def test_content_as_block_list_is_joined(self):
        got = fr.deny_from_result(self._block(
            [{'type': 'text', 'text': 'workspace-guard: Outside-workspace '
                                      'path(s): /q83-fake. Fix: x.'}]))
        self.assertEqual(got[0], 'workspace-guard')

    def test_non_error_result_is_not_a_block(self):
        # A transcript that merely quotes a reason — this repo's own hook
        # exercises print it to stdout — is not a blocked call.
        self.assertIsNone(fr.deny_from_result(self._block(
            "Host-wide temp path(s): /tmp/x. Host-wide temp is shared.",
            is_error=False)))

    def test_unrelated_error_is_left_alone(self):
        self.assertIsNone(fr.deny_from_result(
            self._block("grep: no such file or directory")))


class NormalizeTests(unittest.TestCase):
    def test_collapses_per_session_temp_path(self):
        a = fr.normalize_path("/private/tmp/claude-501/-Users-karl-proj/x")
        b = fr.normalize_path("/private/tmp/claude-999/-Users-karl-other/x")
        self.assertEqual(a, b)

    def test_collapses_tooluse_and_uuid(self):
        self.assertEqual(
            fr.normalize_path("sess/toolu_01ABCdef/out.json"),
            fr.normalize_path("sess/toolu_99ZZZ/out.json"))

    def test_leaves_plain_path_alone(self):
        self.assertEqual(fr.normalize_path("docs/STATUS.md"), "docs/STATUS.md")


class GuardNameTests(unittest.TestCase):
    def test_strips_bash_prefix_and_suffix(self):
        self.assertEqual(
            fr.guard_name('python3 "${CLAUDE_PLUGIN_ROOT}/scripts/bash-workspace-guard.py"'),
            'workspace-guard')

    def test_non_guard_command_is_none(self):
        self.assertIsNone(fr.guard_name('grep foo bar'))


class SinceTests(unittest.TestCase):
    def test_relative_window(self):
        cut = fr.parse_since('2d')
        now = dt.datetime.now(dt.timezone.utc)
        self.assertLess(abs((now - cut).total_seconds() - 2 * 86400), 5)

    def test_iso_date(self):
        self.assertEqual(fr.parse_since('2026-06-01').year, 2026)


class VersionTupleTests(unittest.TestCase):
    def test_dotted_release(self):
        self.assertEqual(fr.version_tuple("1.5.0"), (1, 5, 0))

    def test_prerelease_folds_to_base(self):
        self.assertEqual(fr.version_tuple("1.5.0-rc1"), (1, 5, 0))

    def test_ordering(self):
        self.assertLess(fr.version_tuple("1.3.0"), fr.version_tuple("1.5.0"))
        self.assertLess(fr.version_tuple("1.5.0"), fr.version_tuple("1.5.1"))

    def test_empty_and_nonnumeric(self):
        self.assertIsNone(fr.version_tuple(""))
        self.assertIsNone(fr.version_tuple(None))
        self.assertIsNone(fr.version_tuple("dev"))


class StalenessTests(unittest.TestCase):
    """A synthetic plugins dir standing in for ~/.claude/plugins."""

    def _plugins_dir(self, tmp, installed, available, marketplace="claude-bouncer",
                     plugin="workspace-guard"):
        root = Path(tmp)
        (root / "installed_plugins.json").write_text(json.dumps({
            "version": 2,
            "plugins": {
                f"{plugin}@{marketplace}": [
                    {"scope": "user", "version": installed},
                ]
            }}))
        (root / "known_marketplaces.json").write_text(json.dumps({
            marketplace: {"installLocation": str(root / "mkt")}}))
        clone = root / "mkt" / ".claude-plugin"
        clone.mkdir(parents=True)
        (clone / "plugin.json").write_text(json.dumps(
            {"name": plugin, "version": available}))
        return str(root)

    def test_flags_older_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._plugins_dir(tmp, installed="1.3.0", available="1.5.0")
            s = fr.check_staleness(d, "workspace-guard")
            self.assertEqual(s, {"plugin": "workspace-guard", "installed": "1.3.0",
                                 "available": "1.5.0", "marketplace": "claude-bouncer"})

    def test_current_install_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._plugins_dir(tmp, installed="1.5.0", available="1.5.0")
            self.assertIsNone(fr.check_staleness(d, "workspace-guard"))

    def test_newer_install_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._plugins_dir(tmp, installed="1.6.0", available="1.5.0")
            self.assertIsNone(fr.check_staleness(d, "workspace-guard"))

    def test_all_plugin_skips_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._plugins_dir(tmp, installed="1.3.0", available="1.5.0")
            self.assertIsNone(fr.check_staleness(d, "all"))

    def test_missing_state_degrades_silently(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(fr.check_staleness(tmp, "workspace-guard"))

    def test_falls_back_to_marketplace_manifest_version(self):
        # plugin.json name mismatches (multi-plugin marketplace); the per-plugin
        # version in marketplace.json is used instead.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "installed_plugins.json").write_text(json.dumps({
                "plugins": {"workspace-guard@mp": [{"version": "1.3.0"}]}}))
            (root / "known_marketplaces.json").write_text(json.dumps({
                "mp": {"installLocation": str(root / "mkt")}}))
            clone = root / "mkt" / ".claude-plugin"
            clone.mkdir(parents=True)
            (clone / "plugin.json").write_text(json.dumps(
                {"name": "other-plugin", "version": "9.9.9"}))
            (clone / "marketplace.json").write_text(json.dumps({
                "plugins": [{"name": "workspace-guard", "version": "1.5.0"}]}))
            s = fr.check_staleness(str(root), "workspace-guard")
            self.assertEqual(s["available"], "1.5.0")


class PrintTextTests(unittest.TestCase):
    """The path ranking is workspace-guard-scoped; say so under --plugin all."""

    REPORT = {
        'total': 2,
        'decisions': collections.Counter({'ask': 2}),
        'plugins': collections.Counter({'workspace-guard': 1, 'prod-guard': 1}),
        'categories': collections.Counter({'outside': 1, 'other': 1}),
        'paths': collections.Counter({'passwd': 1}),
        'commands': collections.Counter({'grep root passwd': 1}),
    }

    def _render(self, plugin):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fr.print_text(self.REPORT, 15, None, plugin)
        return buf.getvalue()

    def test_all_plugins_labels_path_scope(self):
        out = self._render('all')
        self.assertIn("Top offending paths (workspace-guard only, top 15):", out)
        self.assertIn('"other" =', out)

    def test_single_plugin_stays_unlabeled(self):
        out = self._render('workspace-guard')
        self.assertIn("Top offending paths (top 15):", out)
        self.assertNotIn('"other" =', out)

    def test_header_says_counts_are_floors(self):
        # A hook that returns early emits nothing and so is invisible here; the
        # header has to say so or a hidden path reads as a quiet guard (96).
        out = " ".join(self._render('workspace-guard').split())
        self.assertIn("coverage: Emitted decisions only", out)
        self.assertIn("these totals are floors", out)

    def test_header_says_a_window_mixes_releases(self):
        # Nothing in a decision says which guard version made it, so a fixed
        # shape keeps ranking unless the header says so (Q98).
        for plugin in ('workspace-guard', 'all'):
            with self.subTest(plugin=plugin):
                out = " ".join(self._render(plugin).split())
                self.assertIn("a window spanning releases mixes them", out)

    def test_all_plugins_disclaims_the_cross_guard_ranking(self):
        out = " ".join(self._render('all').split())
        self.assertIn("not a like-for-like ranking", out)
        self.assertNotIn("like-for-like",
                         " ".join(self._render('workspace-guard').split()))


def write_transcript(tmp):
    """Synthetic transcript: one tool_use + one matching hook attachment."""
    path = Path(tmp) / "s.jsonl"
    tool_use = {"timestamp": "2026-06-14T12:00:00.000Z", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "id": "toolu_X",
         "input": {"command": "cd /etc && grep root passwd"}}]}}
    attach = {
        "type": "attachment", "cwd": "/home/u/proj",
        "timestamp": "2026-06-14T12:00:00.000Z",
        "attachment": {
            "type": "hook_success", "hookName": "PreToolUse:Bash",
            "toolUseID": "toolu_X",
            "command": 'python3 ".../scripts/bash-workspace-guard.py"',
            "stdout": json.dumps({"hookSpecificOutput": {
                "permissionDecision": "ask",
                "permissionDecisionReason":
                    "Outside-workspace path(s): passwd. Fix: x."}}),
        }}
    path.write_text(json.dumps(tool_use) + "\n" + json.dumps(attach) + "\n")
    return path


class EndToEndTests(unittest.TestCase):

    def test_join_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            decs, _ = fr.scan([str(Path(tmp) / "s.jsonl")],
                              'workspace-guard', None, '')
            self.assertEqual(len(decs), 1)
            d = decs[0]
            self.assertEqual(d['decision'], 'ask')
            self.assertEqual(d['command'], "cd /etc && grep root passwd")
            report = fr.build_report(decs, raw=True)
            self.assertEqual(report['categories']['outside'], 1)
            self.assertEqual(report['paths']['passwd'], 1)

    def test_plugin_filter_excludes_other_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            decs, _ = fr.scan([str(Path(tmp) / "s.jsonl")],
                              'branch-guard', None, '')
            self.assertEqual(decs, [])

    def test_all_plugins_categories_sum_to_friction(self):
        # Under --plugin all another guard's prompt has no recognizable reason;
        # it must land in 'other' rather than vanish from the table (issue 96).
        with tempfile.TemporaryDirectory() as tmp:
            path = write_transcript(tmp)
            other = {
                "type": "attachment", "cwd": "/home/u/proj",
                "timestamp": "2026-06-14T12:01:00.000Z",
                "attachment": {
                    "type": "hook_success", "hookName": "PreToolUse:Bash",
                    "toolUseID": "toolu_Y",
                    "command": 'python3 ".../scripts/bash-foreground-guard.py"',
                    "stdout": json.dumps({"hookSpecificOutput": {
                        "permissionDecision": "ask",
                        "permissionDecisionReason": "Long-running foreground command."}}),
                }}
            with path.open("a") as fh:
                fh.write(json.dumps(other) + "\n")

            decs, _ = fr.scan([str(path)], 'all', None, '')
            report = fr.build_report(decs, raw=True)
            self.assertEqual(report['plugins']['foreground-guard'], 1)
            self.assertEqual(sum(report['categories'].values()), 2)
            self.assertEqual(report['categories']['other'], 1)
            # Paths stay workspace-guard-scoped: the other guard adds no tokens.
            self.assertEqual(list(report['paths']), ['passwd'])


def native_attachment(hook="PreToolUse:Read", tuid="toolu_R"):
    """A native tool call and the ask workspace-guard recorded for it."""
    use = {"timestamp": "2026-06-14T12:03:00.000Z", "message": {"content": [
        {"type": "tool_use", "name": hook.split(":")[1], "id": tuid,
         "input": {"file_path": "/etc/passwd"}}]}}
    attach = {
        "type": "attachment", "cwd": "/home/u/proj",
        "timestamp": "2026-06-14T12:03:00.000Z",
        "attachment": {
            "type": "hook_success", "hookName": hook, "toolUseID": tuid,
            "command": '".../scripts/run-python-hook.cmd" bash-workspace-guard.py',
            "stdout": json.dumps({"hookSpecificOutput": {
                "permissionDecision": "ask",
                "permissionDecisionReason":
                    "Outside-workspace path(s): /etc/passwd. Fix: x."}}),
        }}
    return use, attach


class NativeToolTests(unittest.TestCase):
    """workspace-guard registers on nine tools, and the report reads them all
    (Q85): a Read, Edit or Write prompt is friction like a Bash one."""

    def _scan(self, tmp, *records):
        path = Path(tmp) / "s.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return fr.scan([str(path)], 'workspace-guard', None, '')

    def test_a_native_tool_ask_is_counted(self):
        for hook in ("PreToolUse:Read", "PreToolUse:Edit", "PreToolUse:Write"):
            with self.subTest(hook=hook), tempfile.TemporaryDirectory() as tmp:
                decs, _ = self._scan(tmp, *native_attachment(hook))
                self.assertEqual([(d['decision'], d['tool']) for d in decs],
                                 [('ask', hook.split(':')[1])])
                self.assertEqual(decs[0]['command'], '')
                report = fr.build_report(decs, raw=True)
                self.assertEqual(report['paths']['/etc/passwd'], 1)

    def test_friction_is_ranked_by_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            path = Path(tmp) / "s.jsonl"
            with path.open("a") as fh:
                for r in native_attachment():
                    fh.write(json.dumps(r) + "\n")
            decs, _ = fr.scan([str(path)], 'workspace-guard', None, '')
            report = fr.build_report(decs, raw=True)
            self.assertEqual(report['tools'], {'Bash': 1, 'Read': 1})
            self.assertEqual(list(report['commands']),
                             ["cd /etc && grep root passwd"])

    def test_a_post_tool_use_record_is_not_a_decision(self):
        # The same script runs on PostToolUse; what it prints there decides
        # nothing.
        with tempfile.TemporaryDirectory() as tmp:
            decs, _ = self._scan(tmp, *native_attachment("PostToolUse:Read"))
            self.assertEqual(decs, [])


def deny_records(tuid="toolu_D", reason=None, tool="Bash"):
    """A blocked Bash call: the tool_use, and the error result it came back as.

    No attachment — that is the whole point (see DENY_TEXT in the script).
    """
    reason = reason or ("workspace-guard: Host-wide temp path(s): "
                        "/tmp/q83-fake-target. Host-wide temp is shared across "
                        "every session and worktree. Use ./tmp/ instead.")
    args = ({"command": "echo hi > /tmp/q83-fake-target"} if tool == "Bash"
            else {"file_path": "/tmp/q83-fake-target"})
    use = {"timestamp": "2026-06-14T12:02:00.000Z", "message": {"content": [
        {"type": "tool_use", "name": tool, "id": tuid, "input": args}]}}
    result = {"cwd": "/home/u/proj", "timestamp": "2026-06-14T12:02:00.000Z",
              "message": {"content": [
                  {"type": "tool_result", "tool_use_id": tuid,
                   "is_error": True, "content": reason}]}}
    return use, result


class DenyRecoveryTests(unittest.TestCase):
    """A deny reaches the report only through the tool result it produced."""

    def _scan(self, tmp, *records, plugin='workspace-guard'):
        path = Path(tmp) / "s.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return fr.scan([str(path)], plugin, None, '')

    def test_deny_is_counted_and_joined_to_its_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            decs, _ = self._scan(tmp, *deny_records())
            self.assertEqual([d['decision'] for d in decs], ['deny'])
            self.assertEqual(decs[0]['command'], "echo hi > /tmp/q83-fake-target")
            self.assertEqual(decs[0]['cwd'], "/home/u/proj")
            report = fr.build_report(decs, raw=True)
            self.assertEqual(report['categories']['hosttemp'], 1)
            self.assertEqual(report['paths']['/tmp/q83-fake-target'], 1)

    def test_declined_ask_is_not_counted_twice(self):
        # An `ask` the operator declines hands the same reason text back as an
        # error, so the text alone cannot say `deny`. The attachment the ask
        # left is what separates them — measured 2026-08-21 on one `~/.zshrc`
        # ask that produced exactly this pair.
        with tempfile.TemporaryDirectory() as tmp:
            use, result = deny_records(
                tuid="toolu_X",
                reason="workspace-guard: Outside-workspace path(s): passwd. "
                       "Fix: use a path inside the project root.")
            write_transcript(tmp)   # supplies the toolu_X ask attachment
            path = Path(tmp) / "s.jsonl"
            with path.open("a") as fh:
                fh.write(json.dumps(result) + "\n")
            decs, _ = fr.scan([str(path)], 'workspace-guard', None, '')
            self.assertEqual([d['decision'] for d in decs], ['ask'])

    def test_blocked_native_tool_is_counted(self):
        # The hook is registered on Edit, Write and Read too, so a block of one
        # is the guard's friction like any other (Q85). It names a tool and no
        # command.
        with tempfile.TemporaryDirectory() as tmp:
            decs, _ = self._scan(tmp, *deny_records(tool="Write"))
            self.assertEqual([(d['decision'], d['tool']) for d in decs],
                             [('deny', 'Write')])
            self.assertEqual(decs[0]['command'], '')
            report = fr.build_report(decs, raw=True)
            self.assertEqual(report['tools'], {'Write': 1})
            self.assertEqual(report['categories']['hosttemp'], 1)
            self.assertEqual(report['commands'], {})

    def test_sibling_guards_deny_needs_plugin_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = deny_records(
                reason="prod-guard: `helm upgrade` relies on the ambient "
                       "kube-context.")
            self.assertEqual(self._scan(tmp, *records)[0], [])
            decs, _ = self._scan(tmp, *records, plugin='all')
            self.assertEqual([(d['plugin'], d['decision']) for d in decs],
                             [('prod-guard', 'deny')])


def replay(rec):
    """`rec` as an `api-request-blob` restates it: the message, and neither
    the `uuid` nor the `timestamp` (nor the cwd) of the record it came from."""
    return {"type": "api-request-blob", "hash": "h", "sessionId": "s",
            "message": rec["message"]}


class RepeatTests(unittest.TestCase):
    """A transcript restates its own records; each decision counts once."""

    CUTOFF = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)

    def _scan(self, tmp, *records, cutoff=None):
        path = Path(tmp) / "s.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return fr.scan([str(path)], 'workspace-guard', cutoff, '')[0]

    def test_a_replayed_deny_counts_once(self):
        use, result = deny_records()
        for order in ((use, result, replay(use), replay(result)),
                      (replay(use), replay(result), use, result)):
            with self.subTest(first=order[0].get("type")), \
                    tempfile.TemporaryDirectory() as tmp:
                decs = self._scan(tmp, *order)
                self.assertEqual([d['decision'] for d in decs], ['deny'])
                self.assertEqual(decs[0]['cwd'], "/home/u/proj")

    def test_a_replay_does_not_pass_the_window(self):
        use, result = deny_records()
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._scan(tmp, use, result, replay(use),
                                        replay(result), cutoff=self.CUTOFF), [])

    def test_a_repeated_attachment_counts_once(self):
        # Q242: the same attachment line, uuid and all, written again.
        use, attach = native_attachment()
        attach["uuid"] = "u-1"
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(len(self._scan(tmp, use, attach, attach)), 1)

    def test_a_repeated_deny_record_counts_once(self):
        use, result = deny_records()
        result["uuid"] = "u-1"
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(len(self._scan(tmp, use, result, result)), 1)

    def test_two_records_with_their_own_uuids_both_count(self):
        use1, result1 = deny_records(tuid="toolu_1")
        use2, result2 = deny_records(tuid="toolu_2")
        for n, rec in enumerate((use1, result1, use2, result2)):
            rec["uuid"] = f"u-{n}"
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(len(self._scan(tmp, use1, result1, use2, result2)),
                             2)


class UnnamedHookTests(unittest.TestCase):
    """Some attachments record `command hook 7` where the script path was."""

    def _scan(self, tmp, reason, *extra, stdout=None, plugin='workspace-guard'):
        use, attach = native_attachment("PreToolUse:Bash", "toolu_U")
        attach["attachment"]["command"] = "command hook 7"
        attach["attachment"]["stdout"] = stdout or json.dumps(
            {"hookSpecificOutput": {"permissionDecision": "ask",
                                    "permissionDecisionReason": reason}})
        path = Path(tmp) / "s.jsonl"
        path.write_text("".join(json.dumps(r) + "\n"
                                for r in (use, attach) + extra))
        return fr.scan([str(path)], plugin, None, '')[0]

    ASK = "workspace-guard: Outside-workspace path(s): /q5-fake. Fix: x."

    def test_the_opener_names_the_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            decs = self._scan(tmp, self.ASK)
            self.assertEqual([(d['plugin'], d['decision']) for d in decs],
                             [('workspace-guard', 'ask')])

    def test_a_declined_ask_is_not_a_deny(self):
        _, result = deny_records(
            tuid="toolu_U",
            reason="PreToolUse:Bash hook error: " + self.ASK)
        with tempfile.TemporaryDirectory() as tmp:
            decs = self._scan(tmp, self.ASK, result)
            self.assertEqual([d['decision'] for d in decs], ['ask'])

    def test_an_unattributable_hook_is_left_alone(self):
        for stdout in (
                '{"hookSpecificOutput": {"permissionDecision": "allow",'
                ' "permissionDecisionReason": "error: not a guard"}}',
                '{"hookSpecificOutput": {"permissionDecisionReason": null}}',
                '{"systemMessage": "hi"}', '["not", "a", "verdict"]', 'plain'):
            with self.subTest(stdout=stdout), \
                    tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(
                    self._scan(tmp, '', stdout=stdout, plugin='all'), [])


class EmptyResultTests(unittest.TestCase):
    """An empty result must name the filter that emptied it (issue 97), so a
    typo can't read the same as a guard with zero friction."""

    def _survey(self, tmp, plugin, cutoff=None, repo=''):
        write_transcript(tmp)
        decs, survey = fr.scan([str(Path(tmp) / "s.jsonl")], plugin, cutoff, repo)
        self.assertEqual(decs, [])
        return survey

    def test_unknown_plugin_names_the_labels_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self._survey(tmp, 'pr-sentinel')
            notes = "\n".join(fr.explain_empty(s, 'pr-sentinel', 'all', ''))
            self.assertIn("--plugin 'pr-sentinel' matched no guard", notes)
            self.assertIn("workspace-guard (1)", notes)
            # A label mismatch is not the only cause: a guard that emitted
            # nothing is equally absent from the labels we saw.
            self.assertIn("emitted nothing", notes)

    def test_unknown_repo_blames_the_repo_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self._survey(tmp, 'workspace-guard', repo='no-such-repo')
            notes = "\n".join(fr.explain_empty(s, 'workspace-guard', 'all',
                                               'no-such-repo'))
            self.assertIn("--repo 'no-such-repo' matched no cwd", notes)
            self.assertIn("workspace-guard's 1 decisions", notes)

    def test_empty_window_blames_since_and_dates_the_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            cutoff = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
            s = self._survey(tmp, 'workspace-guard', cutoff=cutoff)
            notes = "\n".join(fr.explain_empty(s, 'workspace-guard', '7d', ''))
            self.assertIn("--since 7d excluded all 1 matching decisions", notes)
            self.assertIn("2026-06-14", notes)

    def test_no_decisions_at_all_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "empty.jsonl").write_text("")
            decs, s = fr.scan([str(Path(tmp) / "empty.jsonl")], 'all', None, '')
            self.assertEqual(decs, [])
            notes = "\n".join(fr.explain_empty(s, 'all', 'all', ''))
            self.assertIn("no guard decisions in the scanned transcripts at all",
                          notes.lower())


class ExitCodeTests(unittest.TestCase):
    """A filter nothing can match exits non-zero; a real zero exits 0."""

    def _run(self, tmp, *extra):
        empty_plugins = Path(tmp) / "plugins"
        empty_plugins.mkdir(exist_ok=True)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--transcripts", tmp,
             "--plugins-dir", str(empty_plugins), *extra],
            capture_output=True, text=True)

    def test_unknown_plugin_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            p = self._run(tmp, "--since", "all", "--plugin", "totally-bogus-name")
            self.assertEqual(p.returncode, 2)
            self.assertIn("Guards found: workspace-guard (1)", p.stdout)

    def test_known_plugin_with_empty_window_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            p = self._run(tmp, "--plugin", "workspace-guard", "--since", "1h")
            self.assertEqual(p.returncode, 0)
            self.assertIn("--since 1h excluded all 1 matching decisions", p.stdout)

    def test_json_carries_the_explanation(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            p = self._run(tmp, "--since", "all", "--plugin",
                          "totally-bogus-name", "--json")
            self.assertEqual(p.returncode, 2)
            out = json.loads(p.stdout)
            self.assertEqual(out['total'], 0)
            self.assertEqual(out['guards_seen'], {'workspace-guard': 1})
            self.assertTrue(out['empty_because'])

    def test_json_carries_the_coverage_caveat(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_transcript(tmp)
            p = self._run(tmp, "--since", "all", "--plugin", "all", "--json")
            self.assertEqual(p.returncode, 0)
            out = json.loads(p.stdout)
            self.assertEqual(len(out['coverage']), 4)
            self.assertIn("floors", out['coverage'][0])


if __name__ == "__main__":
    unittest.main()
