#!/usr/bin/env python3
"""Tests for scripts/bash-foreground-guard.py.

Run with: python3 -m unittest discover tests
     or:  python3 tests/test_foreground_guard.py

Three layers:
  * Unit tests import the module and exercise heredoc stripping,
    tokenization, segment splitting, and sleep-duration parsing.
  * End-to-end tests invoke the script as a subprocess with a fixture $HOME
    and (optionally) a fixture $CLAUDE_PROJECT_DIR holding a
    .claude/foreground-guard.json, and assert the emitted PreToolUse
    decision: deny / ask / defer (no output). Two invariants ride on every
    one of those calls: the decision is never `allow`, and the reason leads
    with the plugin's name — for a deny, in the form friction-report reads.
  * Wiring tests assert the plugin config (hooks.json, plugin.json,
    marketplace.json) is valid and points the hook at the real script.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from importlib import util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "bash-foreground-guard.py"

# Filename has dashes, so import by path.
_spec = util.spec_from_file_location("foreground_guard", SCRIPT)
guard = util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

# The reader is imported rather than mirrored. The opener is a contract between
# the two halves, so a regex copied here would let them drift apart in silence.
_rspec = util.spec_from_file_location("friction_report",
                                      REPO / "scripts" / "friction-report.py")
reader = util.module_from_spec(_rspec)
_rspec.loader.exec_module(reader)

# Convention rule 2: the opener is the plugin's own name, read from the one
# place that defines it.
with open(REPO / ".claude-plugin" / "plugin.json", encoding="utf-8") as _f:
    PLUGIN_NAME = json.load(_f)["name"]


def make_project(config=None):
    """Build a synthetic project dir, optionally holding a
    .claude/foreground-guard.json."""
    proj = tempfile.mkdtemp(prefix="fg-guard-test-proj-")
    if config is not None:
        cdir = os.path.join(proj, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "foreground-guard.json"), "w",
                  encoding="utf-8") as f:
            json.dump(config, f)
    return proj


def run_hook(command, config=None, timeout_ms=None, run_in_background=None,
             env_extra=None, permission_mode=None, payload=None):
    """Invoke the hook as a subprocess; return (decision, reason) or
    (None, None) for defer. Uses a minimal, controlled environment so the
    developer's real ~/.claude config can never leak into a test verdict."""
    home = tempfile.mkdtemp(prefix="fg-guard-test-home-")
    env = {
        "HOME": home,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "FOREGROUND_GUARD_DEBUG": "1",
    }
    if config is not None:
        env["CLAUDE_PROJECT_DIR"] = make_project(config)
    if env_extra:
        env.update(env_extra)
    if payload is None:
        tool_input = {"command": command}
        if timeout_ms is not None:
            tool_input["timeout"] = timeout_ms
        if run_in_background is not None:
            tool_input["run_in_background"] = run_in_background
        payload = {"tool_name": "Bash", "tool_input": tool_input}
        if permission_mode:
            payload["permission_mode"] = permission_mode
    r = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(payload) if isinstance(payload, dict) else payload,
        capture_output=True, text=True, env=env, cwd=home, timeout=30)
    if r.returncode != 0:
        raise AssertionError("hook crashed: %s" % r.stderr)
    if not r.stdout.strip():
        return None, None
    out = json.loads(r.stdout)["hookSpecificOutput"]
    decision = out["permissionDecision"]
    reason = out["permissionDecisionReason"]
    # Invariant enforced on EVERY end-to-end call: the guard's only outputs
    # are deny, ask, or silence. An `allow` would ride past the user's
    # permission settings and the sibling guards.
    assert decision in ("ask", "deny"), \
        "guard emitted forbidden decision %r" % decision
    # Second invariant, same reach: every reason opens with the plugin's name,
    # a colon and one space — on ask and deny alike. Claude Code names the
    # plugin in neither the ask prompt nor the deny text, so the opener is the
    # only attribution a human or the agent gets. For a deny it is also the only
    # key there is — a denied call never runs, so nothing writes a hook
    # attachment and `deny_from_result` has the error text and nothing else.
    #
    # The colon is asserted on the ask path too, and not only where the reader
    # needs it. A guard with one exempt path has a second opener shape to keep
    # right, and the exemption is invisible from the reason itself: a reader
    # cannot tell an unprefixed string of this guard's from a sibling's.
    assert reason.startswith(PLUGIN_NAME + ": "), \
        "reason does not open %r: %r" % (PLUGIN_NAME + ": ", reason[:80])
    m = reader.DENY_TEXT.match(reason)
    assert m and m.group(1) == PLUGIN_NAME, \
        "reason unreadable by friction-report: %r" % reason[:80]
    return decision, reason


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------

class HeredocStripTests(unittest.TestCase):
    def test_body_lines_dropped(self):
        raw = "cat <<EOF\ntail -f /var/log/syslog\nsleep 600\nEOF\necho done"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("tail -f", out)
        self.assertNotIn("sleep 600", out)
        self.assertIn("echo done", out)

    def test_dash_variant_tab_terminator(self):
        raw = "cat <<-END\n\tsleep 600\n\tEND\necho after"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("sleep 600", out)
        self.assertIn("echo after", out)

    def test_quoted_delimiter(self):
        raw = "cat <<'EOF'\nwatch date\nEOF\necho after"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("watch date", out)
        self.assertIn("echo after", out)

    def test_here_string_not_a_heredoc(self):
        raw = "grep x <<< 'sleep 600'"
        self.assertEqual(guard.strip_heredoc_bodies(raw), raw)

    def test_unterminated_swallows_to_end(self):
        raw = "cat <<EOF\nsleep 600"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("sleep 600", out)

    def test_multiple_heredocs_consume_in_order(self):
        raw = "cat <<A <<B\nbodyA\nA\nbodyB\nB\necho after"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("bodyA", out)
        self.assertNotIn("bodyB", out)
        self.assertIn("echo after", out)

    def test_quoted_shift_operator_not_a_heredoc(self):
        # `<<` inside a quoted string is not a heredoc operator: it must not
        # arm and swallow the following foreground-poll line.
        raw = 'echo "a << b"\ntail -f /var/log/syslog'
        out = guard.strip_heredoc_bodies(raw)
        self.assertIn("tail -f", out)

    def test_arithmetic_shift_not_a_heredoc(self):
        # `$((a<<b))` left shift must not be mistaken for a heredoc start.
        raw = "echo $((1<<4))\ntail -f /var/log/syslog"
        out = guard.strip_heredoc_bodies(raw)
        self.assertIn("1<<4", out)
        self.assertIn("tail -f", out)

    def test_real_heredoc_still_stripped(self):
        # A genuine heredoc body is still dropped, terminator and all.
        raw = "cat <<EOF\nwatch date\nEOF\ntail -f /var/log/syslog"
        out = guard.strip_heredoc_bodies(raw)
        self.assertNotIn("watch date", out)
        self.assertIn("tail -f", out)


class SplitSegmentTests(unittest.TestCase):
    def segs(self, raw):
        return guard.split_segments(guard.tokenize(raw))

    def test_background_terminator(self):
        segs = self.segs("sleep 30 & make build")
        self.assertEqual(segs[0], (["sleep", "30"], "&"))
        self.assertEqual(segs[1][0], ["make", "build"])

    def test_redirect_does_not_split_before_ampersand(self):
        # The `&` must terminate `./server` (redirect glued), so the
        # startup-grace sleep isn't mistaken for a sandwiched poll.
        segs = self.segs("./server > server.log & sleep 2; curl localhost")
        self.assertEqual(segs[0], (["./server"], "&"))
        self.assertEqual(segs[1][0], ["sleep", "2"])

    def test_stderr_redirect_kept_in_segment(self):
        segs = self.segs("tail -f x.log 2>&1")
        self.assertEqual(segs[0][1], "")
        self.assertIn("tail", segs[0][0])

    def test_and_chain_is_not_background(self):
        segs = self.segs("make lint && make test")
        self.assertEqual(segs[0][1], "&&")

    def test_a_quoted_ampersand_is_an_operand(self):
        # Q203: `sleep 300 '&'` runs in the FOREGROUND -- bash passes `&` to
        # sleep. Reading it as a terminator marked the segment backgrounded
        # and stood the guard down.
        for word in ("'&'", '"&"', r"\&"):
            with self.subTest(word=word):
                segs = self.segs("sleep 300 %s" % word)
                self.assertEqual(segs[0][1], "")
                self.assertEqual([str(t) for t in segs[0][0]],
                                 ["sleep", "300", "&"])

    def test_a_quoted_redirect_keeps_its_target(self):
        # A quoted `>` is an operand, so the word after it is one too and
        # must not be dropped as a redirect target.
        segs = self.segs("./server '>' server.log")
        self.assertEqual([str(t) for t in segs[0][0]],
                         ["./server", ">", "server.log"])


class QuotedAmpersandDecisionTests(unittest.TestCase):
    """End-to-end: a quoted or escaped `&` must not stand the guard down.

    Two independent sites read the `&` as backgrounding, and each answers a
    different spelling. `split_segments` recorded a quoted `&` as a
    terminator; `analyze_class_a` short-circuited on the raw string's last
    CHARACTER, which `sleep 300 \\&` ends with while running in the
    foreground. Measured 2026-09-10 before the fix: both returned no
    decision, where plain `sleep 300` denies.
    """

    def test_a_quoted_ampersand_does_not_stand_the_guard_down(self):
        for word in ("'&'", '"&"', r"\&"):
            with self.subTest(word=word):
                d, _ = run_hook("sleep 300 %s" % word)
                self.assertEqual(d, "deny")

    def test_a_real_trailing_ampersand_still_detaches(self):
        for cmd in ("sleep 300 &", "(sleep 300) &", "sleep 300 &  "):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)

    def test_an_ampersand_glued_to_the_next_operator_still_detaches(self):
        # Q239: shlex glued `&` to the `;` a newline became, or to a `)`, so
        # neither check saw a plain `&` and each command denied. Measured
        # before the fix: every one of these denied.
        for cmd in ("sleep 300 &\nls", "sleep 300 &\n\nls",
                    "gh run watch 1 &\n", "while true; do sleep 5; done &\n",
                    "(sleep 300 &)", "echo $(gh run watch 1) &\nls"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)

    def test_a_split_run_keeps_its_foreground_operators(self):
        for cmd in ("true &&\nsleep 300", "sleep 300 '&'\nls",
                    "(true &&sleep 300)"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_the_operators_the_character_test_had_to_exclude(self):
        # `&&` and `|&` both end in `&` and neither backgrounds. The token
        # form settles them without the endswith pair it replaced.
        d, _ = run_hook("sleep 300 && echo done")
        self.assertEqual(d, "deny")
        d, _ = run_hook("sleep 300 |& cat")
        self.assertEqual(d, "deny")

    def test_a_deny_names_the_write_it_discards(self):
        # Q204: the deny refuses the whole call, so the bundled write never
        # happens. The same deny with no write is the control.
        d, reason = run_hook("sed -i '' s/a/b/ f.go && sleep 300")
        self.assertEqual(d, "deny")
        self.assertIn("did not happen either: `sed -i`", reason)
        d, reason = run_hook("sleep 300")
        self.assertEqual(d, "deny")
        self.assertNotIn("did not happen either", reason)


class CommentTests(unittest.TestCase):
    """Q267: a comment ends at its newline, and bash runs the next line.
    shlex's comment handling swallowed that newline too, merging the next
    line into the commented one, so the command written there was never
    judged. Measured before the fix: each command below deferred, where the
    same lines without the comment deny."""

    GATE = {"slow": {"commands": {"scripts/gate\\.sh": 3600000}}}

    def test_a_comment_ends_at_its_newline(self):
        for cmd in ("echo a # c\nsleep 600", "# c\nsleep 600",
                    "echo a # don't\nsleep 600"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_a_substitution_opener_in_a_comment_hides_nothing(self):
        # Q258: a `$(` or backtick in a comment opened a substitution running
        # to the next close, and the lines between read as its text.
        for cmd in ("echo hi # $(\nsleep 600\necho )",
                    "echo hi # `\nsleep 600\n# `", "echo a;#`\nsleep 600\n#`"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_a_hash_after_a_substitution_is_text(self):
        # bash reads `$(true)#b` as one word, so nothing after it is a comment.
        d, _ = run_hook("echo $(true)#b; sleep 600")
        self.assertEqual(d, "deny")

    def test_a_slow_command_after_a_comment(self):
        d, _ = run_hook("# run the gate\nscripts/gate.sh", config=self.GATE)
        self.assertEqual(d, "deny")

    def test_a_commented_out_command_is_not_judged(self):
        for cmd in ("echo a # sleep 600", "echo a # $(sleep 600)\necho b"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)


class SleepSecondsTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(guard.sleep_seconds(["sleep", "30"]), 30)

    def test_gnu_suffixes_sum(self):
        self.assertEqual(guard.sleep_seconds(["sleep", "1m", "30"]), 90)

    def test_infinity(self):
        self.assertEqual(guard.sleep_seconds(["sleep", "infinity"]),
                         float("inf"))

    def test_variable_is_unknown(self):
        self.assertIsNone(guard.sleep_seconds(["sleep", "$N"]))

    def test_fractional(self):
        self.assertEqual(guard.sleep_seconds(["sleep", "0.5"]), 0.5)


# ---------------------------------------------------------------------------
# Class A end-to-end: watch/follow forms
# ---------------------------------------------------------------------------

class WatchFormTests(unittest.TestCase):
    BLOCKS = [
        "gh pr checks --watch",
        "gh pr checks 123 --watch --interval 5",
        "gh run watch 456",
        "kubectl logs -f pod/api",
        "kubectl logs deploy/api --follow",
        "kubectl -n prod get pods -w",
        "kubectl get pods --watch",
        "oc logs -f pod/api",
        "tail -f /var/log/syslog",
        "tail -F app.log",
        "tail --follow=name app.log",
        "tail -fn50 app.log",
        "journalctl -f -u myservice",
        "journalctl --follow",
        "docker logs -f mycontainer",
        "docker logs --follow mycontainer",
        "podman logs -f c1",
        "docker compose logs -f",
        "watch kubectl get pods",
        "watch -n5 date",
        "sudo journalctl -f",
        "stdbuf -oL tail -f app.log",
        "stdbuf -o L tail -f app.log",
        "exec -a x gh run watch 456",
        # A bundled or abbreviated sudo/env value flag takes its value (Q221).
        "sudo -nu root gh run watch 456",
        "sudo -bu root gh run watch 456",
        "sudo -nD /tmp gh run watch 456",
        "sudo --us root gh run watch 456",
        "env -iu FOO gh run watch 456",
        "env -iC / gh run watch 456",
        "env -P /bin gh run watch 456",
        "env -ia x gh run watch 456",
        "env --un FOO gh run watch 456",
        "stdbuf --out L tail -f app.log",
        "echo start && gh run watch 456",
        "bash -c 'tail -f app.log'",
    ]
    DEFERS = [
        "gh pr checks 123",
        "gh run view 456",
        "gh run list",
        "kubectl get pods",
        "kubectl logs pod/api",
        "kubectl logs pod/api --tail=100",
        "tail -n 50 app.log",
        "tail app.log",
        "grep -f patterns.txt src/",
        "git log --follow -- README.md",
        "journalctl -n 100",
        "docker logs --tail 100 c1",
        "docker ps",
        "echo 'watch out for tail -f'",
        "make watch-docs.md",
    ]

    def test_watch_forms_deny(self):
        for cmd in self.BLOCKS:
            decision, reason = run_hook(cmd)
            self.assertEqual(decision, "deny", "expected deny for %r" % cmd)
            self.assertIn("foreground-guard", reason)
            self.assertIn("Monitor", reason)

    def test_non_watch_forms_defer(self):
        for cmd in self.DEFERS:
            decision, _ = run_hook(cmd)
            self.assertIsNone(decision, "expected defer for %r" % cmd)


class SubstitutionTests(unittest.TestCase):
    # bash runs a command substitution unquoted or inside double quotes, and
    # the enclosing command waits on it (Q220).
    BLOCKS = [
        'echo "$(gh run watch 456)"',
        'echo "`gh run watch 456`"',
        'X="$(gh run watch 456)"',
        'echo "$(echo "$(gh run watch 456)")"',
        'echo "$(sleep 60)"',
        # The shell expands it before `timeout` starts, so the wrap bounds
        # nothing here.
        'timeout 5 echo "$(gh run watch 456)"',
        # An unquoted heredoc body expands, and its quotes are literal text.
        "cat <<EOF\nx = '$(gh run watch 456)'\nEOF",
        "cat <<EOF\ndon't wait: $(gh run watch 456)\nEOF",
        'git commit -m "$(cat <<MSG\nnote $(gh run watch 456)\nMSG\n)"',
        # A `$((` closed by one paren is a substitution around a subshell
        # (Q338); the nested double-quoted form deferred.
        'echo $((echo x) ; tail -f log.txt)',
        'x=$((echo x) ; tail -f log.txt)',
        'echo "$(echo "$((echo x) ; tail -f log.txt)")"',
        # In double quotes ` # ))` is a comment, so that `$((` runs as `$( (`
        # too (Q375).
        'echo "$(( 1 # ))\n) ; tail -f log.txt)"',
        'echo "$(( 1 # (\n) ; tail -f log.txt ))"',
        'cat <<EOF\n$(( 1 # ))\n) ; tail -f log.txt)\nEOF',
        'echo "$(( 1 # \\\n))\n) ; tail -f log.txt)"',
        'echo "$(( 1 # ))\n) ; tail \'-\\\nf\' log.txt)"',   # bash drops the `\⏎`
        # A `$((` body expands, and a quote in it is text (Q362).
        'echo "$(( $(tail -f log.txt) ))"',
        "echo $(( '$(tail -f log.txt)' ))",
        # bash 5.3's funsub substitutes a list too (Q357), and a heredoc in a
        # body ends before the commands after it.
        'echo ${ sleep 600; }',
        'echo ${ cat <<E\nhi\nE\nsleep 600; }',
        'echo $( cat <<E\nhi\nE\nsleep 600; )',
    ]
    DEFERS = [
        "echo '$(gh run watch 456)'",
        "cat <<'EOF'\nx = $(gh run watch 456)\nEOF",
        'echo "$(sleep 2)"',
        'echo "$(gh run watch 456)" &',
        # The substitution runs inside the backgrounded job.
        'echo "$(gh run watch 456)" & ls',
        'echo $(gh run watch 456) & ls',
        # A heredoc body is not paired with its segment, so a backgrounded one
        # anywhere in the command leaves the body's substitutions alone.
        "cat <<EOF > o & ls\n$(gh run watch 456)\nEOF",
        'echo "$((1 + 2))"',
        'git commit -m "$(cat <<\'MSG\'\nrun gh run watch 456, don\'t\nMSG\n)"',
        'X="$(FOREGROUND_GUARD_OVERRIDE=wanted gh run watch 456)"',
    ]

    def test_substitutions_deny(self):
        for cmd in self.BLOCKS:
            decision, _ = run_hook(cmd)
            self.assertEqual(decision, "deny", "expected deny for %r" % cmd)

    def test_literal_or_backgrounded_substitutions_defer(self):
        for cmd in self.DEFERS:
            decision, _ = run_hook(cmd)
            self.assertIsNone(decision, "expected defer for %r" % cmd)


# ---------------------------------------------------------------------------
# Class A end-to-end: loops, chains, sleeps
# ---------------------------------------------------------------------------

class LoopAndSleepTests(unittest.TestCase):
    def test_while_sleep_loop_denies(self):
        d, r = run_hook("while true; do gh pr checks 1; sleep 5; done")
        self.assertEqual(d, "deny")
        self.assertIn("loop", r)

    def test_until_sleep_loop_denies(self):
        d, _ = run_hook("until gh pr checks 1; do sleep 10; done")
        self.assertEqual(d, "deny")

    def test_for_sleep_loop_denies(self):
        d, _ = run_hook("for i in 1 2 3; do curl -s x; sleep 20; done")
        self.assertEqual(d, "deny")

    def test_multiline_loop_denies(self):
        d, _ = run_hook("while true; do\n  make status\n  sleep 5\ndone")
        self.assertEqual(d, "deny")

    def test_loop_without_sleep_defers(self):
        d, _ = run_hook("for f in *.py; do python3 -m py_compile $f; done")
        self.assertIsNone(d)

    # A sleep after `done` runs once, after the loop, so nothing polls (Q283).
    SLEEP_AFTER_LOOP = (
        "for c in a b; do true; done; sleep 1; ls",
        "for c in a b; do true; done && sleep 1",
        "for c in a b; do true; done\nsleep 1",
        "{ for c in a b; do true; done; }; sleep 1",
        "for c in a b; do echo done; done; sleep 1",
        "for c in done; do true; done; sleep 1",
        "time for c in a b; do true; done; sleep 1",
    )

    # The sleep is in the loop's condition or body, however deeply nested.
    SLEEP_IN_LOOP = (
        "while true; do sleep 1; done",
        "while sleep 1; do ls; done",
        "until false; do sleep 1; done",
        "until sleep 1; do ls; done",
        "for i in 1 2; do for j in 1 2; do sleep 1; done; done",
        "for i in 1 2; do for j in 1 2; do true; done; sleep 1; done",
        "while true; do { sleep 1; }; done",
        "while true; do (sleep 1); done",
        "while true; do if true; then sleep 1; fi; done",
        "while true; do case x in x) sleep 1;; esac; done",
        "while true; do case $x in a) ls;; done) ls;; esac; sleep 1; done",
        "bash -c 'while true; do ls; sleep 1; done'",
        "time while true; do sleep 1; done",
        "time for i in 1 2; do sleep 1; done",
        "time -p while true; do sleep 1; done",
        "time -p -- until false; do sleep 1; done",
        "! time while true; do sleep 1; done",
        "ls; time for i in 1 2; do curl x; sleep 1; done",
        "time { while true; do sleep 1; done; }",
    )

    def test_sleep_after_loop_defers(self):
        for cmd in self.SLEEP_AFTER_LOOP:
            d, _ = run_hook(cmd)
            self.assertIsNone(d, "expected defer for %r" % cmd)

    def test_sleep_in_loop_denies(self):
        for cmd in self.SLEEP_IN_LOOP:
            d, r = run_hook(cmd)
            self.assertEqual(d, "deny", cmd)
            self.assertIn("loop", r, cmd)

    # The loop body sleeps through a nested command string (Q359).
    NESTED_SLEEP_IN_LOOP = (
        "while true; do x=$(sleep 1); done",
        "while true; do bash -c 'sleep 1'; done",
        "while true; do eval 'sleep 1'; done",
        "while true; do gh pr checks 1; x=$(sleep 5); done",
        "while x=$(sleep 1); do ls; done",
        "for i in 1 2; do bash -c 'x=$(sleep 1)'; done",
        "while true; do x=$(sleep 30); done",
        "for i in 1 2; do for j in $(sleep 1; echo a); do :; done; done",
        "for i in $(sleep 1); do x=$(sleep 1); done",
    )

    # The nested sleep is outside the loop, detached, or bounded.
    NESTED_SLEEP_NOT_IN_LOOP = (
        "x=$(sleep 1); for i in 1 2; do ls; done",
        "for i in 1 2; do ls; done; bash -c 'sleep 1'",
        "while true; do x=$(sleep 1) & done",
        "while true; do timeout 5 bash -c 'sleep 1'; done",
        "while true; do bash -c 'sleep 1 &'; done",
        # A `for` word list is expanded once, before the first iteration.
        "for i in $(sleep 1; echo a b c); do :; done",
        "time for i in $(sleep 1); do :; done",
        "for i in 1; do :; done; for j in $(sleep 1); do :; done",
    )

    def test_nested_sleep_in_loop_denies(self):
        for cmd in self.NESTED_SLEEP_IN_LOOP:
            d, r = run_hook(cmd)
            self.assertEqual(d, "deny", cmd)
            self.assertIn("`while`/`until`/`for` loop", r, cmd)

    def test_nested_sleep_not_in_loop_defers(self):
        for cmd in self.NESTED_SLEEP_NOT_IN_LOOP:
            d, _ = run_hook(cmd)
            self.assertIsNone(d, "expected defer for %r" % cmd)

    def test_long_sleep_after_loop_still_judged_by_floor(self):
        d, r = run_hook("for c in a b; do true; done; sleep 30")
        self.assertEqual(d, "deny")
        self.assertNotIn("`while`/`until`/`for` loop", r)

    def test_while_read_defers(self):
        d, _ = run_hook("while read -r line; do echo $line; done < input.txt")
        self.assertIsNone(d)

    def test_chained_repeat_with_short_sleep_denies(self):
        d, r = run_hook("gh pr checks 1; sleep 5; gh pr checks 1")
        self.assertEqual(d, "deny")
        self.assertIn("repeat-with-sleep", r)

    def test_chained_repeat_with_subsecond_sleep_denies(self):
        d, r = run_hook("gh pr checks 1; sleep 0.5; gh pr checks 1")
        self.assertEqual(d, "deny")
        self.assertIn("repeat-with-sleep", r)

    def test_chained_repeat_not_adjacent_to_sleep_denies(self):
        d, r = run_hook("gh pr checks 1; echo wait; sleep 5; echo again; gh pr checks 1")
        self.assertEqual(d, "deny")
        self.assertIn("repeat-with-sleep", r)

    def test_sleep_between_different_commands_defers(self):
        # A settle wait between two different commands is one wait, not a
        # poll: the same shape as `sleep 2 && curl`, judged by the floor.
        d, _ = run_hook("pkill -f probe.sh; sleep 2; pgrep -fl probe.sh")
        self.assertIsNone(d)

    def test_same_tool_different_args_defers(self):
        d, _ = run_hook("git rev-parse HEAD; sleep 0; git reflog -8")
        self.assertIsNone(d)

    def test_sleep_between_different_commands_at_floor_is_bare_sleep(self):
        d, r = run_hook("gh api -X POST runs/1/cancel; sleep 45; gh run view 1")
        self.assertEqual(d, "deny")
        self.assertIn("`sleep` parks", r)
        self.assertNotIn("repeat-with-sleep", r)

    def test_one_shot_probe_with_grace_sleep_defers(self):
        # A semantics probe: backgrounded subshells, one 0.1 s grace sleep,
        # and `wait -n` calls that are the subject under test. Nothing
        # repeats, so nothing polls.
        probe = (
            "bash -c '\n"
            "set -u\n"
            "( exit 3 ) & p1=$!\n"
            "( sleep 0.3; exit 5 ) & p2=$!\n"
            "sleep 0.1   # p1 already dead before the first wait -n\n"
            'wait -n -p done; rc=$?; echo "first: pid=$done rc=$rc"\n'
            'wait -n -p done; rc=$?; echo "second: pid=$done rc=$rc"\n'
            "( kill -9 $$ ) & p3=$!\n"
            'wait -n -p done; rc=$?; echo "killed: pid=$done rc=$rc"\n'
            "'"
        )
        d, _ = run_hook(probe)
        self.assertIsNone(d)

    def test_leading_short_sleep_then_command_defers(self):
        d, _ = run_hook("sleep 2 && curl localhost:8080/health")
        self.assertIsNone(d)

    def test_bare_sleep_at_floor_denies(self):
        d, r = run_hook("sleep 10")
        self.assertEqual(d, "deny")
        self.assertIn("sleep", r)

    def test_bare_sleep_above_floor_denies(self):
        d, _ = run_hook("sleep 300")
        self.assertEqual(d, "deny")

    def test_bare_sleep_below_floor_defers(self):
        d, _ = run_hook("sleep 9")
        self.assertIsNone(d)

    def test_sleep_infinity_denies(self):
        d, _ = run_hook("sleep infinity")
        self.assertEqual(d, "deny")

    def test_sleep_unknown_duration_denies(self):
        d, _ = run_hook("sleep $DELAY")
        self.assertEqual(d, "deny")

    def test_sleep_floor_configurable(self):
        cfg = {"poll": {"sleep_floor_seconds": 60}}
        d, _ = run_hook("sleep 30", config=cfg)
        self.assertIsNone(d)
        d, _ = run_hook("sleep 60", config=cfg)
        self.assertEqual(d, "deny")

    def test_quoted_sleep_is_data_not_command(self):
        d, _ = run_hook("git commit -m 'sleep 30 fix'")
        self.assertIsNone(d)

    def test_ssh_remote_body_is_opaque(self):
        d, _ = run_hook("ssh host 'sleep 30'")
        self.assertIsNone(d)

    def test_bash_dash_c_loop_recursed(self):
        d, _ = run_hook("bash -c 'while true; do sleep 5; done'")
        self.assertEqual(d, "deny")

    def test_bash_script_file_stays_opaque(self):
        d, _ = run_hook("bash poll-forever.sh")
        self.assertIsNone(d)

    def test_eval_body_recursed(self):
        d, _ = run_hook("eval sleep 600")
        self.assertEqual(d, "deny")

    def test_an_escaped_backtick_in_a_double_quoted_body_is_live(self):
        # bash drops the `\`, so the child runs the substitution (Q322).
        for cmd in ('bash -c "echo \\`tail -f x.log\\`"',
                    'eval "echo \\`tail -f x.log\\`"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")
        self.assertIsNone(run_hook('echo "\\`tail -f x.log\\`"')[0])

    def test_a_backslash_ending_the_command_is_text(self):
        # bash 5.3.15 runs each of these, reading the final `\` as itself;
        # the lexer raised on it and the command went unjudged (Q349).
        d = "sleep 600"
        for cmd in (d + ' \\', d + ' # \\',
                    'echo \\\\`%s\\\\`' % d, 'echo `%s\\\\`' % d,
                    'echo "`%s\\\\`"' % d,
                    'bash -c "echo \\\\`%s\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\`%s\\\\\\\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\\\`%s\\\\\\\\\\\\`"' % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")
        # In a quote that never closes, bash rejects it too.
        self.assertIsNone(run_hook('echo "%s \\' % d)[0])

    def test_a_newline_in_a_c_body_ends_its_line(self):
        # bash 5.3.15 runs the command in each. Read as a `;`, the newline let
        # the comment run on over it, and glued a `;` to its name (Q379).
        d = "sleep 600"
        for cmd in ("bash -c '# note\n%s'" % d, 'bash -c "# note\n%s"' % d,
                    "bash -c 'echo x; \\\n%s'" % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")
        for cmd in ("echo '# note\n%s'" % d, "bash -c '# note %s'" % d):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])

    def test_a_script_on_a_shells_stdin_is_judged(self):
        # Each runs its script as `bash -c` would, and went unjudged (Q378).
        d = "sleep 600"
        for cmd in ("bash <<< '%s'" % d, 'sh <<< "%s"' % d,
                    "bash <<'EOF'\n%s\nEOF\n" % d,
                    "bash <<EOF\necho a\n%s\nEOF\n" % d,
                    "bash <<'EOF'\n# note\n%s\nEOF\n" % d,
                    # Quotes in a `$(…)` in the body, and one that never closes.
                    'bash <<E\necho "$(bash -c "%s")"\nE\n' % d,
                    'bash <<E\nx=$(eval "%s")\nE\n' % d,
                    '%s; bash <<E\necho $((1\nE\n' % d,
                    '%s; bash <<E\necho `a\nE\n' % d,
                    "echo '%s' | bash" % d,
                    "printf '%%s\\n' '%s' | sh -s" % d,
                    "A=1 env B=2 bash -s -- x <<< '%s'" % d,
                    "x=$(bash <<< '%s')" % d,
                    "bash -c \"bash <<< '%s'\"" % d,
                    "bash <<'A'\nbash <<< '%s'\nA\n" % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")
        # Not run by a shell, or a pipe whose text the guard cannot see.
        for cmd in ("bash -n <<< '%s'" % d, "bash f.sh <<< '%s'" % d,
                    "bash -c true <<< '%s'" % d,
                    "echo 'bash <<< %s'" % d,
                    "bash <<< 'true'", 'cat f | bash'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])


# ---------------------------------------------------------------------------
# Class A end-to-end: exemptions
# ---------------------------------------------------------------------------

class ExemptionTests(unittest.TestCase):
    # One command per Class A finding type.
    POLLS = ("gh run watch 123", "tail -f x.log", "sleep 600",
             "while true; do sleep 5; done",
             "gh pr checks 1; sleep 5; gh pr checks 1")

    def test_run_in_background_does_not_exempt_class_a(self):
        # Backgrounding answers Class B, not Class A: a detached poll still
        # holds a task slot and returns output the agent cannot date.
        for cmd in self.POLLS:
            d, _ = run_hook(cmd, run_in_background=True)
            self.assertEqual(d, "deny", "expected deny for backgrounded %r" % cmd)

    NON_GH_POLLS = tuple(c for c in POLLS if "gh " not in c)
    GH_POLLS = tuple(c for c in POLLS if "gh " in c) + (
        "until s=$(gh pr view 731 --json statusCheckRollup --jq "
        "'[.statusCheckRollup[]|select(.status!=\"COMPLETED\")]|length') "
        "&& [ \"$s\" = 0 ]; do sleep 20; done",
        "bash -c 'while true; do gh run view 5; sleep 30; done'",
    )

    def test_class_a_fixes_name_monitor_and_never_backgrounding(self):
        # A poll is denied backgrounded or not, so no Class A reason may offer
        # run_in_background as the way out — foreground included, where it
        # used to send the agent straight into a second prompt. Monitor is
        # the wait that holds no task slot and returns a dated event.
        for cmd in self.NON_GH_POLLS:
            for bg in (None, True):
                d, r = run_hook(cmd, run_in_background=bg)
                self.assertEqual(d, "deny",
                                 "expected deny for %r (bg=%s)" % (cmd, bg))
                self.assertIn("arm a Monitor", r)
                self.assertNotIn("run_in_background", r)

    def test_gh_wait_fixes_lead_with_forms_pr_sentinel_passes(self):
        # pr-sentinel refuses a Monitor that polls `gh`, so a CI wait's
        # fixes name its watcher and the `timeout` bound ahead of Monitor, and
        # every rewrite they offer with run_in_background must pass this guard.
        for cmd in self.GH_POLLS:
            for bg in (None, True):
                d, r = run_hook(cmd, run_in_background=bg)
                self.assertEqual(d, "deny",
                                 "expected deny for %r (bg=%s)" % (cmd, bg))
                self.assertIn("scripts/pr-sentinel-watch.sh <PR>", r)
                self.assertIn("`timeout <seconds> bash -c '<loop>'`", r)
                self.assertNotIn("arm a Monitor", r)
                self.assertLess(r.index("pr-sentinel-watch.sh"),
                                r.index("refuses a Monitor"))
        for rewrite in (
                "bash /p/pr-sentinel/0.13.0/scripts/pr-sentinel-watch.sh 731",
                "timeout 1800 gh run watch 5 --exit-status",
                "timeout 1800 bash -c 'until gh pr checks 731; do "
                "sleep 30; done'"):
            for bg in (None, True):
                d, _ = run_hook(rewrite, run_in_background=bg)
                self.assertIsNone(d, "rewrite %r denied (bg=%s)" % (rewrite, bg))

    def test_class_a_fixes_spell_out_the_bounded_loop(self):
        # A hook on a bare "Bash" matcher sees a Monitor as a foreground Bash
        # call and may refuse it, so the bounded form must be pasteable and
        # must itself pass this guard.
        d, r = run_hook("while true; do curl -s localhost:8080; sleep 30; done")
        self.assertEqual(d, "deny")
        self.assertIn("`timeout <seconds> bash -c '<loop>'`", r)
        self.assertIn("If another hook refuses the Monitor, use (3)", r)
        for bg in (None, True):
            d, _ = run_hook("timeout 2400 bash -c 'while true; do "
                            "gh run list; sleep 30; done'", run_in_background=bg)
            self.assertIsNone(d)

    def test_backgrounded_reasons_use_the_detached_wording(self):
        d, r = run_hook("sleep 600", run_in_background=True)
        self.assertEqual(d, "deny")
        self.assertIn("parks a background task", r)
        self.assertIn("holds a task slot", r)
        d, r = run_hook("while true; do sleep 5; done", run_in_background=True)
        self.assertIn("polls in the background", r)

    def test_class_a_exemptions_still_apply_when_backgrounded(self):
        for cmd in ("timeout 30 gh run watch 123", "sleep 5", "make build",
                    "tail -n 50 app.log"):
            d, _ = run_hook(cmd, run_in_background=True)
            self.assertIsNone(d, "expected defer for backgrounded %r" % cmd)

    def test_trailing_ampersand_detaches(self):
        for cmd in ("gh run watch 123 &", "tail -f x.log &",
                    "(while true; do sleep 5; done) &",
                    "while true; do sleep 5; done &"):
            d, _ = run_hook(cmd)
            self.assertIsNone(d, "expected defer for %r" % cmd)

    def test_segment_ampersand_exempts_that_segment(self):
        d, _ = run_hook("sleep 30 & make build")
        self.assertIsNone(d)

    def test_backgrounded_server_with_startup_grace_defers(self):
        d, _ = run_hook("./server > server.log 2>&1 & sleep 2; curl -s localhost")
        self.assertIsNone(d)

    def test_timeout_wrap_allows_through(self):
        for cmd in ("timeout 30 gh run watch 123",
                    "timeout 60 tail -f x.log",
                    "timeout -k 5 30 kubectl logs -f pod/x",
                    "timeout 30 sleep 600",
                    "timeout 300 bash -c 'while true; do sleep 5; done'"):
            d, _ = run_hook(cmd)
            self.assertIsNone(d, "expected defer for %r" % cmd)

    def test_heredoc_body_not_parsed_as_commands(self):
        d, _ = run_hook(
            "cat > notes.md <<EOF\ntail -f /var/log/syslog\nsleep 600\n"
            "while true; do sleep 5; done\nEOF")
        self.assertIsNone(d)

    def test_watch_after_heredoc_still_caught(self):
        d, _ = run_hook("cat <<EOF\nhello\nEOF\ngh run watch 1")
        self.assertEqual(d, "deny")

    def test_sleep_after_a_double_less_in_a_brace_expansion_is_caught(self):
        # bash reads the `<<` as text, so the next line runs (Q486).
        for tail in ('', '\nE}'):
            d, _ = run_hook('echo ${x:-<<E}\nsleep 600' + tail)
            self.assertEqual(d, "deny")
        d, _ = run_hook('cat <<F ${x:-<<E}\nsleep 600\nF')
        self.assertIsNone(d)

    def test_poll_after_quoted_shift_still_caught(self):
        # The `<<` in the quoted string must not over-arm and hide the poll.
        d, _ = run_hook('echo "a << b"\ngh run watch 1')
        self.assertEqual(d, "deny")

    def test_poll_after_arithmetic_shift_still_caught(self):
        # The `<<` in `$((1<<4))` must not over-arm and hide the poll.
        d, _ = run_hook("echo $((1<<4))\ngh run watch 1")
        self.assertEqual(d, "deny")

    def test_disable_env(self):
        d, _ = run_hook("gh run watch 123",
                        env_extra={"FOREGROUND_GUARD_DISABLE": "1"})
        self.assertIsNone(d)


# ---------------------------------------------------------------------------
# Class A config: enable flag, action de-escalation, extra patterns, hint
# ---------------------------------------------------------------------------

class PollConfigTests(unittest.TestCase):
    def test_poll_disabled_defers(self):
        d, _ = run_hook("gh run watch 123",
                        config={"poll": {"enabled": False}})
        self.assertIsNone(d)

    def test_default_action_denies(self):
        d, r = run_hook("gh run watch 123")
        self.assertEqual(d, "deny")
        self.assertIn("FOREGROUND_GUARD_OVERRIDE", r)

    def test_action_de_escalates_to_ask(self):
        # The supervised posture: someone watching the guard work turns the
        # denies back into prompts. Opt-in, because it is the setting that
        # spends a person's attention.
        d, r = run_hook("gh run watch 123",
                        config={"poll": {"action": "ask"}})
        self.assertEqual(d, "ask")
        self.assertIn("watch/follow mode", r)

    def test_invalid_action_keeps_the_default_deny(self):
        d, _ = run_hook("gh run watch 123",
                        config={"poll": {"action": "block"}})
        self.assertEqual(d, "deny")

    def test_override_defers(self):
        # The agent holds the missing fact and states it; a wrong assertion
        # costs waiting, so the hook stops objecting rather than routing the
        # question at a human who cannot answer it any better.
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=demo-run gh run watch 123")
        self.assertIsNone(d)

    def test_override_defers_with_a_multiword_reason(self):
        d, _ = run_hook(
            "FOREGROUND_GUARD_OVERRIDE='needs live tail' gh run watch 123")
        self.assertIsNone(d)

    def test_override_empty_reason_still_defers(self):
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE= gh run watch 123")
        self.assertIsNone(d)

    def test_append_spelled_override_defers(self):
        # bash assigns for `NAME+=v` in command position, so the prefix arms
        # exactly as `NAME=v` does (Q174).
        #
        # Asserted on `strip_head` rather than the decision: a guard that fails
        # to read the prefix leaves it as the command head, so `gh` is never
        # found and the hook defers anyway -- the decision is None either way,
        # and only the parsed state tells the two apart.
        state = {}
        argv = guard.strip_head(
            ['FOREGROUND_GUARD_OVERRIDE+=demo-run', 'gh', 'run', 'watch'], state)
        self.assertEqual(state.get('override'), 'demo-run')
        self.assertEqual(argv, ['gh', 'run', 'watch'])

    def test_a_subscripted_prefix_reaches_the_watch(self):
        # bash peels `FOO[0]=x` and runs what follows it (Q214).
        d, _ = run_hook("FOO[0]=x gh run watch 123")
        self.assertEqual(d, "deny")

    def test_a_subscripted_override_does_not_arm(self):
        # bash 5.3.15 rejects `NAME[0]` as not a valid identifier and leaves
        # NAME unset, so the hatch is not set (Q214).
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE[0]=demo gh run watch 123")
        self.assertEqual(d, "deny")

    def test_env_append_does_not_arm_but_is_still_consumed(self):
        # env(1) exports `FOREGROUND_GUARD_OVERRIDE+`, so the break-glass does
        # not arm -- while the operand is still consumed, leaving the `gh`
        # underneath to be classified (Q174).
        state = {}
        argv = guard.strip_head(
            ['env', 'FOREGROUND_GUARD_OVERRIDE+=demo', 'gh', 'run', 'watch'],
            state)
        self.assertIsNone(state.get('override'))
        self.assertEqual(argv, ['gh', 'run', 'watch'])

    def test_timeout_takes_an_abbreviated_long_option_value(self):
        # `--kill` is `--kill-after`, so its value and the DURATION both come
        # off (Q233). Asserted on `strip_head` because the timeout bound
        # exempts the segment either way.
        state = {}
        argv = guard.strip_head(
            ['timeout', '--kill', '5', '10', 'tail', '-f', 'x'], state)
        self.assertEqual(argv, ['tail', '-f', 'x'])

    def test_env_plain_assignment_still_arms(self):
        state = {}
        guard.strip_head(
            ['env', 'FOREGROUND_GUARD_OVERRIDE=demo', 'gh', 'run', 'watch'],
            state)
        self.assertEqual(state.get('override'), 'demo')

    def test_override_defers_in_every_permission_mode(self):
        # Unlike the old downgrade-to-a-prompt, deferring needs no one to be
        # there, so the escape hatch works where no prompt can be answered.
        for mode in ("default", "auto", "dontAsk", "bypassPermissions"):
            d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=demo gh run watch 123",
                            permission_mode=mode)
            self.assertIsNone(d, "expected defer in %s mode" % mode)

    def test_a_quoted_override_prefix_arms_nothing(self):
        # Q170: bash strips a word's quotes AFTER deciding what the word is, so
        # `'NAME=v'` is a program it looks for and fails to find. Written as
        # its own statement, so the finding in the statement after it is what
        # the arming would have lifted -- inline, the quoted word takes the
        # command head and there is no `gh run watch` left to find.
        for cmd in ("'FOREGROUND_GUARD_OVERRIDE=demo'; gh run watch 123",
                    '"FOREGROUND_GUARD_OVERRIDE=demo"; gh run watch 123',
                    'FOREGROUND_GUARD_OVERRIDE"="demo; gh run watch 123'):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_a_quoted_env_operand_still_arms(self):
        # The other half of Q170, and the one a blanket swap breaks: `env` is a
        # program, so its operands reach it AFTER quote removal and
        # `env 'NAME=v' cmd` really does set NAME.
        #
        # Asserted at the reader, not end to end, because the verdict is not
        # the discriminator here: converting the `env` branch leaves the
        # override word as argv[0], which is an unrecognised command with no
        # finding, so the hook defers either way. What moves is the pair below.
        for raw in ("env 'FOREGROUND_GUARD_OVERRIDE=why' gh run watch 123",
                    'env "FOREGROUND_GUARD_OVERRIDE=why" gh run watch 123'):
            with self.subTest(raw=raw):
                state = {}
                argv = guard.strip_head(list(guard.tokenize(raw)), state)
                self.assertEqual(state.get("override"), "why")
                self.assertEqual(argv[0], "gh")

    def test_a_quoted_sudo_operand_still_arms(self):
        # `sudo` takes assignment operands the same way `env` does, and
        # the shell removes the quotes before either is executed:
        # `sudo A=1 cmd` and `sudo 'A=1' cmd` hand sudo byte-identical
        # argv, measured as `[A=1] [cmd]` for both. So sudo cannot tell
        # the spellings apart, and a guard answering them differently is
        # wrong whichever answer is right (Q170).
        for raw in ("sudo 'FOREGROUND_GUARD_OVERRIDE=why' gh run watch 123",
                    'sudo "FOREGROUND_GUARD_OVERRIDE=why" gh run watch 123',
                    "sudo -u me 'FOREGROUND_GUARD_OVERRIDE=why' gh run watch 123"):
            with self.subTest(raw=raw):
                state = {}
                argv = guard.strip_head(list(guard.tokenize(raw)), state)
                self.assertEqual(state.get("override"), "why")
                self.assertEqual(argv[0], "gh")

    def test_a_quoted_sudo_operand_does_not_hide_the_command(self):
        # End to end, and the direction that makes this a defect rather
        # than a nicety: the blocking command underneath is still found.
        for raw in ("sudo 'A=1' gh run watch 123",
                    'sudo "A=1" gh run watch 123'):
            with self.subTest(raw=raw):
                d, _ = run_hook(raw)
                self.assertEqual("deny", d)

    def test_an_operand_bash_would_not_assign_does_not_hide_the_command(self):
        # Neither program applies bash's identifier rule (Q218). env assigns
        # from any operand holding `=`, and `env =x` runs the command on GNU
        # env 9.11. sudo assigns from one starting with neither `/` nor `=`.
        for raw in ("env 'a b=c' gh run watch 123",
                    "env 1=x gh run watch 123",
                    "env =x gh run watch 123",
                    "sudo 'a b=c' gh run watch 123",
                    "sudo -u root 1=x gh run watch 123"):
            with self.subTest(raw=raw):
                d, _ = run_hook(raw)
                self.assertEqual("deny", d)

    def test_sudo_login_is_a_flag_not_login_class(self):
        # sudo takes `--login` whole, as `-i`, though it prefixes the
        # value-taking `--login-class` (Q306).
        d, _ = run_hook("sudo --login gh run watch 123")
        self.assertEqual("deny", d)

    def test_sudo_runs_an_operand_it_cannot_assign(self):
        # The control: sudo runs a word starting with `=` or `/` as the
        # command, so nothing behind it is watched.
        for raw in ("sudo =x gh run watch 123",
                    "sudo /x=y gh run watch 123"):
            with self.subTest(raw=raw):
                d, _ = run_hook(raw)
                self.assertIsNone(d)

    def test_a_sudo_option_after_an_operand_does_not_hide_the_command(self):
        # sudo goes back to its options after each operand (Q275): sudo
        # 1.9.17p2 rejects `sudo -n A=1 --no-such-option true` as an
        # unrecognized option.
        for raw in ("sudo A=1 -u root tail -f log.txt",
                    "sudo A=1 -n tail -f log.txt",
                    "sudo 1=x -E tail -f log.txt",
                    "sudo A=1 -u root B=2 -E tail -f log.txt",
                    "sudo A=1 -uroot tail -f log.txt",
                    "sudo A=1 -- tail -f log.txt"):
            with self.subTest(raw=raw):
                d, _ = run_hook(raw)
                self.assertEqual("deny", d)

    def test_sudo_runs_an_operand_after_double_dash(self):
        # After `--` sudo assigns nothing, so the `=` word is the program it
        # runs and nothing behind it is watched; a run-nothing mode after an
        # operand still runs nothing.
        for raw in ("sudo -- A=1 tail -f log.txt",
                    "sudo A=1 -- B=2 tail -f log.txt",
                    "sudo A=1 -l tail -f log.txt"):
            with self.subTest(raw=raw):
                d, _ = run_hook(raw)
                self.assertIsNone(d)

    def test_an_override_after_a_sudo_option_still_arms(self):
        state = {}
        argv = guard.strip_head(list(guard.tokenize(
            "sudo A=1 -u root FOREGROUND_GUARD_OVERRIDE=why tail -f log.txt")),
            state)
        self.assertEqual(state.get("override"), "why")
        self.assertEqual(argv[0], "tail")

    def test_an_env_operand_names_its_variable_verbatim(self):
        # env exports a variable literally called `FOREGROUND_GUARD_OVERRIDE[0]`,
        # which arms nothing, and the command behind it is still read (Q218).
        state = {}
        argv = guard.strip_head(list(guard.tokenize(
            "env FOREGROUND_GUARD_OVERRIDE[0]=why gh run watch 123")), state)
        self.assertNotIn("override", state)
        self.assertEqual(argv[0], "gh")

    def test_an_unquoted_override_statement_still_arms(self):
        # The control for the rows above: same shape, written plain.
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=demo; gh run watch 123")
        self.assertIsNone(d)

    def test_override_does_not_reach_an_exempt_command(self):
        # The prefix is not a blanket pass: a command with no finding was
        # already deferring, and one that keeps a finding still needs it.
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=demo tail -n 50 app.log")
        self.assertIsNone(d)

    def test_no_override_denies(self):
        d, r = run_hook("gh run watch 123")
        self.assertEqual(d, "deny")
        self.assertNotIn("override acknowledged", r)

    def test_extra_watch_pattern(self):
        cfg = {"poll": {"extra_watch_patterns": [r"^mytool\s+follow\b"]}}
        d, _ = run_hook("mytool follow --id 7", config=cfg)
        self.assertEqual(d, "deny")
        d, _ = run_hook("mytool status", config=cfg)
        self.assertIsNone(d)

    def test_extra_watch_object_carries_label_and_rewrite(self):
        # The object form gives a config row what a built-in has: a readable
        # label and a snapshot the agent can run (Q87).
        cfg = {"poll": {"extra_watch_patterns": [
            {"pattern": r"^flux\b.*\s--watch\b", "label": "flux --watch",
             "alternative": "run `flux get` once without `--watch`"}]}}
        d, r = run_hook("flux get kustomizations --watch", config=cfg)
        self.assertEqual(d, "deny")
        self.assertIn("watch/follow mode (flux --watch)", r)
        self.assertIn("(1) run `flux get` once without `--watch`;", r)

    def test_extra_watch_string_keeps_generic_wording(self):
        cfg = {"poll": {"extra_watch_patterns": [r"^mytool\s+follow\b"]}}
        _, r = run_hook("mytool follow --id 7", config=cfg)
        self.assertIn("watch/follow mode (^mytool\\s+follow\\b)", r)
        self.assertIn("(1) take one non-blocking snapshot;", r)

    def test_malformed_extra_watch_object_loses_itself(self):
        cfg = {"poll": {"extra_watch_patterns": [
            {"label": "no pattern"}, {"pattern": 7},
            {"pattern": "("}, r"^mytool\s+follow\b"]}}
        d, _ = run_hook("mytool follow --id 7", config=cfg)
        self.assertEqual(d, "deny")

    def test_a_bad_wording_field_keeps_the_deny(self):
        # The pattern can still match, so a non-string label or alternative
        # falls back to the string form's wording rather than dropping it.
        for extra in ({"alternative": ["not", "a", "string"]}, {"label": 7}):
            with self.subTest(extra=extra):
                entry = dict({"pattern": "^x"}, **extra)
                cfg = {"poll": {"extra_watch_patterns": [entry]}}
                d, r = run_hook("x --watch", config=cfg)
                self.assertEqual(d, "deny")
                self.assertIn("(^x)", r)
                self.assertIn("take one non-blocking snapshot", r)

    def test_exempt_watch_pattern_silences_builtin(self):
        # A built-in watch that would normally block is quieted when its
        # segment matches an exempt allowlist entry.
        cfg = {"poll": {"exempt_watch_patterns": [r"^gh\s+run\s+watch\b"]}}
        d, _ = run_hook("gh run watch 456", config=cfg)
        self.assertIsNone(d)

    def test_exempt_watch_pattern_does_not_silence_others(self):
        # The allowlist wins only for matching segments; unlisted watches
        # still block.
        cfg = {"poll": {"exempt_watch_patterns": [r"^gh\s+run\s+watch\b"]}}
        d, _ = run_hook("tail -f app.log", config=cfg)
        self.assertEqual(d, "deny")

    def test_hint_appended(self):
        d, r = run_hook("gh run watch 123",
                        config={"hint": "pr-sentinel watches PRs here"})
        self.assertEqual(d, "deny")
        self.assertIn("pr-sentinel watches PRs here", r)



# ---------------------------------------------------------------------------
# Class B end-to-end: slow commands vs timeout
# ---------------------------------------------------------------------------

SLOW_CFG = {"slow": {"commands": {r"make test-race\b": 600000}}}


class SlowCommandTests(unittest.TestCase):
    def test_default_registry_is_empty(self):
        d, _ = run_hook("make test-race")
        self.assertIsNone(d)

    def test_slow_command_default_timeout_denies(self):
        d, r = run_hook("make test-race", config=SLOW_CFG)
        self.assertEqual(d, "deny")
        self.assertIn("600000", r)
        self.assertIn("default 120000 ms timeout", r)
        self.assertIn("run_in_background", r)

    def test_slow_command_low_timeout_denies(self):
        d, r = run_hook("make test-race", config=SLOW_CFG, timeout_ms=120000)
        self.assertEqual(d, "deny")
        self.assertIn("120000 ms timeout set on this call", r)

    def test_slow_command_adequate_timeout_defers(self):
        for t in (600000, 700000):
            d, _ = run_hook("make test-race", config=SLOW_CFG, timeout_ms=t)
            self.assertIsNone(d, "expected defer at timeout %d" % t)

    def test_slow_command_backgrounded_defers(self):
        d, _ = run_hook("make test-race", config=SLOW_CFG,
                        run_in_background=True)
        self.assertIsNone(d)

    def test_backgrounded_slow_command_that_polls_keeps_the_class_a_block(self):
        # Backgrounding drops the Class B finding only; the poll still prompts.
        cfg = {"slow": {"commands": {r"gh run watch\b": 600000}}}
        d, r = run_hook("gh run watch 456", config=cfg, run_in_background=True)
        self.assertEqual(d, "deny")
        self.assertIn("watch/follow mode", r)
        self.assertNotIn("slow-command pattern", r)

    def test_slow_class_disabled_defers(self):
        cfg = {"slow": {"enabled": False,
                        "commands": {r"make test-race\b": 600000}}}
        d, _ = run_hook("make test-race", config=cfg)
        self.assertIsNone(d)

    def test_unmatched_command_defers(self):
        d, _ = run_hook("make build", config=SLOW_CFG)
        self.assertIsNone(d)

    def test_env_default_timeout_respected(self):
        d, _ = run_hook("make test-race", config=SLOW_CFG,
                        env_extra={"BASH_DEFAULT_TIMEOUT_MS": "900000"})
        self.assertIsNone(d)

    def test_pattern_anywhere_in_chain(self):
        d, _ = run_hook("cd sub && make test-race", config=SLOW_CFG)
        self.assertEqual(d, "deny")


# A bare script path is the registration a repo writes on the first try, so
# the mention-vs-execution split is tested against exactly that (#16).
GATE_CFG = {"slow": {"commands": {r"scripts/gate\.sh": 3600000}}}


class SlowCommandPositionTests(unittest.TestCase):
    def assert_runs(self, command, **kw):
        d, _ = run_hook(command, config=GATE_CFG, **kw)
        self.assertEqual(d, "deny", "expected deny for %r" % command)

    def assert_mention(self, command, **kw):
        d, r = run_hook(command, config=GATE_CFG, **kw)
        self.assertIsNone(d, "expected defer for %r, got %s" % (command, r))

    def test_invocation_forms_still_match(self):
        self.assert_runs("scripts/gate.sh")
        self.assert_runs("./scripts/gate.sh --all")
        self.assert_runs("CI=1 nohup scripts/gate.sh")
        self.assert_runs("bash scripts/gate.sh")
        self.assert_runs("bash -x scripts/gate.sh")
        self.assert_runs("git fetch && scripts/gate.sh")
        self.assert_runs("bash -c 'scripts/gate.sh --all'")
        self.assert_runs("/repo/scripts/gate.sh")
        self.assert_runs("timeout 600 scripts/gate.sh")
        self.assert_runs("bash -- scripts/gate.sh")
        self.assert_runs("bash - scripts/gate.sh")
        self.assert_runs("bash -xc 'scripts/gate.sh --all'")

    def test_parse_only_run_defers(self):
        # `-n` is noexec: the shell parses the script and runs nothing, so it
        # cannot be slow. Both directions, because a fix that drops every
        # `bash <script>` segment would pass the defer half alone.
        self.assert_mention("bash -n scripts/gate.sh")
        self.assert_mention("bash --norc -n scripts/gate.sh")
        self.assert_mention("bash -en scripts/gate.sh")
        self.assert_mention("bash -n -- scripts/gate.sh")
        self.assert_mention("sh -n scripts/gate.sh")
        self.assert_mention("zsh -n scripts/gate.sh")
        self.assert_mention("bash -n -c 'scripts/gate.sh --all'")
        self.assert_runs("bash scripts/gate.sh")
        self.assert_runs("bash -c 'scripts/gate.sh --all'")

    def test_script_own_dash_n_still_runs(self):
        # `-n` past the script name belongs to the script, not to bash, so
        # these execute and must stay denied.
        self.assert_runs("bash scripts/gate.sh -n")
        self.assert_runs("bash -c 'scripts/gate.sh -n'")

    def test_interpreter_option_with_argument_still_runs(self):
        # The option takes a separate word, so the script sits one token
        # further right than a bare peel looks (Q149).
        self.assert_runs("bash -o errexit scripts/gate.sh")
        self.assert_runs("bash -o pipefail scripts/gate.sh")
        self.assert_runs("bash -O extglob scripts/gate.sh")
        self.assert_runs("bash +o histexpand scripts/gate.sh")
        self.assert_runs("bash +O extglob scripts/gate.sh")
        self.assert_runs("bash --rcfile /dev/null scripts/gate.sh")
        self.assert_runs("bash --init-file /dev/null scripts/gate.sh")
        self.assert_runs("sh -o errexit scripts/gate.sh")
        # The letter takes its argument wherever it sits in the cluster.
        self.assert_runs("bash -xo errexit scripts/gate.sh")
        self.assert_runs("bash -ox errexit scripts/gate.sh")
        # `-n` here is --rcfile's argument, not noexec.
        self.assert_runs("bash --rcfile -n scripts/gate.sh")

    def test_assignment_after_a_plain_wrapper_runs_nothing(self):
        # Only `env` and `sudo` take assignment operands. Every other wrapper
        # looks for a program named `A=1` and fails, so nothing runs (Q178).
        for prefix in ("nohup", "command", "stdbuf -oL", "exec", "builtin",
                       "unbuffer", "/usr/bin/time", "nohup --", "B=1 time",
                       "nohup time", "time nohup"):
            with self.subTest(prefix=prefix):
                self.assert_mention(prefix + " A=1 scripts/gate.sh")
                self.assert_mention(prefix + " A=1 gh run watch 456")
        # Bash's `time` keyword times a pipeline that may open with
        # assignments, wherever a keyword is read.
        for command in ("time A=1 scripts/gate.sh",
                        "time -p A=1 scripts/gate.sh",
                        "! time A=1 scripts/gate.sh",
                        "true && time A=1 scripts/gate.sh",
                        "time time A=1 scripts/gate.sh",
                        "time -p time A=1 scripts/gate.sh",
                        "time ! time A=1 scripts/gate.sh",
                        "time time A=1 gh run watch 456",
                        "while true; do time A=1 gh run watch 456; done",
                        "env A=1 scripts/gate.sh", "sudo A=1 scripts/gate.sh",
                        "A=1 nohup scripts/gate.sh"):
            with self.subTest(command=command):
                self.assert_runs(command)

    def test_wrapper_flag_value_is_not_the_command(self):
        # A wrapper flag taking a separate value consumes it, so the script
        # sits one word further right (Q160). Attached, bundled and long forms
        # alike; `time -f` and the long forms are GNU's.
        self.assert_runs("exec -a gate scripts/gate.sh")
        self.assert_runs("exec -la gate scripts/gate.sh")
        self.assert_runs("stdbuf -o L scripts/gate.sh")
        self.assert_runs("stdbuf -o L -e 0 scripts/gate.sh")
        self.assert_runs("stdbuf --output L scripts/gate.sh")
        self.assert_runs("/usr/bin/time -o out.txt scripts/gate.sh")
        self.assert_runs("/usr/bin/time -ao out.txt scripts/gate.sh")
        self.assert_runs("/usr/bin/time -f %e scripts/gate.sh")
        self.assert_runs("stdbuf -oL scripts/gate.sh")
        self.assert_runs("unbuffer -p scripts/gate.sh")
        # An attached value ends the walk: `-io` is `-i o`, so stdbuf runs `L`.
        self.assert_mention("stdbuf -io L scripts/gate.sh")
        self.assert_mention("stdbuf -o L cat scripts/gate.sh")

    def test_sudo_and_env_flag_value_is_not_the_command(self):
        # The sudo and env loops share that walk (Q221): a bundle ending in a
        # value flag takes the next word, an attached value takes none, and a
        # unique prefix of a long value flag is that flag.
        for prefix in ("sudo -nu root", "sudo -uroot", "sudo -T 60",
                       "sudo --user=root", "sudo --us root", "sudo -h host",
                       "env -iu FOO", "env -iC /", "env -P /bin", "env -a x",
                       "env -uFOO", "env --unset=FOO", "env --ch /",
                       "/usr/bin/time --form %e", "stdbuf --o L"):
            with self.subTest(prefix=prefix):
                self.assert_runs(prefix + " scripts/gate.sh")
        # The value flag eats the script, so it is not what runs. A plain word
        # after sudo's `-h` is the host (Q158).
        for prefix in ("sudo -nu", "sudo -h", "env -iu", "env --un",
                       "stdbuf --out L cat"):
            with self.subTest(prefix=prefix):
                self.assert_mention(prefix + " scripts/gate.sh")
        # sudo's getopt takes these whatever the build supports (Q233).
        for prefix in ("sudo -r role", "sudo -t type", "sudo -a auth",
                       "sudo -c class", "sudo --role role"):
            with self.subTest(prefix=prefix):
                self.assert_runs(prefix + " scripts/gate.sh")
        # `--c` prefixes four of sudo's value flags, which sudo rejects.
        self.assertEqual(guard.wrapper_option(
            ["--c", "x"], guard.WRAPPER_VALUE_OPTS['sudo'])[0], 1)

    def test_plus_options_still_run(self):
        # bash takes the `+` forms at invocation, and `+o noexec` turns
        # noexec back off, so all three run the gate (Q149).
        self.assert_runs("bash +x scripts/gate.sh")
        self.assert_runs("bash +e scripts/gate.sh")
        self.assert_runs("bash +o noexec scripts/gate.sh")

    def test_noexec_through_an_option_argument_defers(self):
        # noexec reached through an option argument: the shell parses and
        # runs nothing, so these defer however the gate is registered (Q138).
        self.assert_mention("bash -o noexec scripts/gate.sh")
        self.assert_mention("bash -xo noexec scripts/gate.sh")
        self.assert_mention("bash -no errexit scripts/gate.sh")
        self.assert_mention("bash --rcfile /dev/null -n scripts/gate.sh")

    def test_noexec_is_last_wins(self):
        # bash resolves `-n` and `-o noexec` as one setting, last wins, so a
        # later `+` form cancels an earlier `-` form across spellings (Q163).
        self.assert_runs("bash -n +n scripts/gate.sh")
        self.assert_runs("bash -o noexec +o noexec scripts/gate.sh")
        self.assert_runs("bash -n +o noexec scripts/gate.sh")
        self.assert_runs("bash -o noexec +n scripts/gate.sh")
        self.assert_runs("bash -xn +xn scripts/gate.sh")
        self.assert_runs("bash -n +n -c 'scripts/gate.sh'")
        self.assert_mention("bash +n -n scripts/gate.sh")
        self.assert_mention("bash +o noexec -o noexec scripts/gate.sh")
        self.assert_mention("bash -nx +x scripts/gate.sh")

    def test_script_eaten_as_an_option_argument_defers(self):
        # The option consumes the script itself, so bash runs nothing.
        self.assert_mention("bash -o scripts/gate.sh")
        self.assert_mention("bash --rcfile scripts/gate.sh")

    def test_mentions_do_not_match(self):
        self.assert_mention('grep -n "read -p" scripts/gate.sh')
        self.assert_mention("wc -l scripts/gate.sh")
        self.assert_mention("cat scripts/gate.sh")
        self.assert_mention('git commit -m "run scripts/gate.sh before release"')
        self.assert_mention("ls -l scripts/gate.sh")

    def test_heredoc_body_mention_does_not_match(self):
        self.assert_mention("cat <<'EOF' > notes.md\nrun scripts/gate.sh\nEOF")

    def test_substitution_runs_the_script(self):
        # The shell runs a substitution before the command holding it, so a
        # parse-only `bash -n` does not stop it either (Q220).
        self.assert_runs('X="$(scripts/gate.sh)"')
        self.assert_runs('echo "`scripts/gate.sh`"')
        self.assert_runs('bash -n -c "$(scripts/gate.sh)"')
        self.assert_runs("cat <<EOF\n$(scripts/gate.sh)\nEOF")
        self.assert_mention("echo '$(scripts/gate.sh)'")
        self.assert_mention("cat <<'EOF'\n$(scripts/gate.sh)\nEOF")

    def test_dot_star_prefix_opts_back_into_argument_matching(self):
        # The escape hatch for patterns that name an argument rather than a
        # command: `.*` puts the leftmost match at the command position.
        cfg = {"slow": {"commands": {r".*-race\b": 600000}}}
        d, _ = run_hook("go test -race ./...", config=cfg)
        self.assertEqual(d, "deny")

    def test_argument_pattern_without_prefix_does_not_match(self):
        cfg = {"slow": {"commands": {r"-race\b": 600000}}}
        d, _ = run_hook("go test -race ./...", config=cfg)
        self.assertIsNone(d)

    def test_anchored_pattern_still_matches(self):
        # The workaround repos wrote against the old whole-string search has
        # to keep working: it anchors at a position segmentation also finds.
        cfg = {"slow": {"commands": {r"(^|[;&|]\s*)scripts/gate\.sh": 3600000}}}
        d, _ = run_hook("git fetch && scripts/gate.sh", config=cfg)
        self.assertEqual(d, "deny")

    def test_unparseable_command_defers(self):
        # Unbalanced quotes: the segmentation can't run, so the guard defers
        # rather than fall back to guessing from the raw string.
        d, _ = run_hook("scripts/gate.sh 'unclosed", config=GATE_CFG)
        self.assertIsNone(d)


# The target-aware form the hook anchors itself: exact command word, whole-
# token glob per argument. A quoted argument that merely mentions the target
# must never fire (#21).
TARGET_CFG = {"slow": {"commands": {
    "make": {"e2e*": 1800000, "test-race": 600000}}}}


class SlowTargetTests(unittest.TestCase):
    def assert_runs(self, command, **kw):
        d, r = run_hook(command, config=TARGET_CFG, **kw)
        self.assertEqual(d, "deny", "expected deny for %r" % command)
        return r

    def assert_defer(self, command, **kw):
        d, r = run_hook(command, config=TARGET_CFG, **kw)
        self.assertIsNone(d, "expected defer for %r, got %s" % (command, r))

    def test_target_invocation_denies(self):
        r = self.assert_runs("make e2e")
        self.assertIn("slow-command target `make e2e*`", r)
        self.assertIn("1800000", r)

    def test_glob_prefix_and_flags(self):
        self.assert_runs("make -C sub e2e-test")
        self.assert_runs("make -j4 e2e")

    def test_second_target(self):
        r = self.assert_runs("make test-race")
        self.assertIn("600000", r)

    def test_quoted_argument_mention_defers(self):
        # The #21 repro: the target name inside a quoted argument is a
        # mention, not a target.
        self.assert_defer('make -n help NOTE="a note mentioning e2e somewhere"')
        self.assert_defer(
            'make queue-id TITLE="No per-spec filter on the e2e make target"')

    def test_other_target_defers(self):
        self.assert_defer("make build")

    def test_other_command_same_word_defers(self):
        self.assert_defer("ninja e2e")

    def test_command_word_matched_by_basename(self):
        self.assert_runs("/usr/bin/make e2e")

    def test_target_anywhere_in_chain(self):
        self.assert_runs("git pull && make e2e")

    def test_adequate_timeout_defers(self):
        self.assert_defer("make e2e", timeout_ms=1800000)
        # Adequate for test-race but not e2e: only e2e fires.
        r = self.assert_runs("make e2e", timeout_ms=600000)
        d, _ = run_hook("make test-race", config=TARGET_CFG, timeout_ms=600000)
        self.assertIsNone(d)
        self.assertIn("e2e*", r)

    def test_backgrounded_defers(self):
        self.assert_defer("make e2e", run_in_background=True)

    def test_mixed_registry_forms(self):
        cfg = {"slow": {"commands": {
            "make": {"e2e*": 1800000},
            r"go test ./\.\.\..*-race": 600000}}}
        d, r = run_hook("make e2e", config=cfg)
        self.assertEqual(d, "deny")
        self.assertIn("slow-command target", r)
        d, r = run_hook("go test ./... -race", config=cfg)
        self.assertEqual(d, "deny")
        self.assertIn("slow-command pattern", r)

    def test_target_maps_merge_across_config_files(self):
        # A user-level file registers one target, the project file another:
        # the per-command maps merge additively instead of replacing.
        extra = make_project({"slow": {"commands": {"make": {"bench*": 900000}}}})
        env = {"FOREGROUND_GUARD_CONFIG":
               os.path.join(extra, ".claude", "foreground-guard.json")}
        d, _ = run_hook("make bench-all", config=TARGET_CFG, env_extra=env)
        self.assertEqual(d, "deny")
        d, _ = run_hook("make e2e", config=TARGET_CFG, env_extra=env)
        self.assertEqual(d, "deny")

    def test_non_numeric_target_value_loses_itself(self):
        cfg = {"slow": {"commands": {"make": {"e2e*": "long", "test-race": 600000}}}}
        d, _ = run_hook("make e2e", config=cfg)
        self.assertIsNone(d)
        d, _ = run_hook("make test-race", config=cfg)
        self.assertEqual(d, "deny")


class EnvSplitStringTests(unittest.TestCase):
    # `env -S STRING` splits STRING and reads the words as its own arguments,
    # ahead of the rest, so the command is inside the string (Q246). Measured
    # with macOS /usr/bin/env under bash 5.3.15: `-S '-i sleep 2'` and
    # `-S '' sleep 2` both wait, and `-S 'echo a' b` prints `a b`.
    def test_the_split_words_are_judged(self):
        for command in ("env -S 'sleep 300'",
                        "env -S 'nohup gh run watch 456'",
                        "env -S 'FOO=1 gh run watch 456'",
                        "env -S'gh run watch 456'",
                        "env -iS 'gh run watch 456'",
                        "env --split-string='gh run watch 456'",
                        "env --sp='gh run watch 456'",
                        "env -S '-i sleep 300'",
                        "env -S 'bash -c \"sleep 300\"'",
                        "env -S '' sleep 300"):
            with self.subTest(command=command):
                d, _ = run_hook(command)
                self.assertEqual(d, "deny")

    def test_a_split_slow_command_is_judged(self):
        d, _ = run_hook("env -S 'FOO=1 scripts/gate.sh'", config=GATE_CFG)
        self.assertEqual(d, "deny")

    def test_what_the_split_string_runs_decides(self):
        # The override arms from inside the string, as `env NAME=v` does, and
        # a string that will not split is env's error: it runs nothing.
        for command in ("env -S 'FOREGROUND_GUARD_OVERRIDE=why sleep 300'",
                        "env -S 'sleep 1'", "env -S 'echo hi'",
                        "env -S \"unterminated sleep 300"):
            with self.subTest(command=command):
                d, _ = run_hook(command)
                self.assertIsNone(d)


class SudoRunNothingTests(unittest.TestCase):
    # sudo's list, validate, edit, remove-timestamp and version modes run no
    # command, so the one after them is not judged (Q286). sudo 1.9.17p2 with
    # `-n` prints its usage for `-v`, `-K` and `-V` given a command.
    def test_a_run_nothing_mode_is_not_judged(self):
        for command in ("sudo -l tail -f log.txt",
                        "sudo --list tail -f log.txt",
                        "sudo --li tail -f log.txt",
                        "sudo -v tail -f log.txt",
                        "sudo --validate tail -f log.txt",
                        "sudo -U bob -l tail -f log.txt",
                        "sudo -lU bob tail -f log.txt",
                        "sudo -kl tail -f log.txt",
                        "sudo -e tail -f log.txt",
                        "sudo -K tail -f log.txt",
                        "sudo -- -l tail -f log.txt",
                        "sudo -l sleep 300"):
            with self.subTest(command=command):
                d, _ = run_hook(command)
                self.assertIsNone(d)
        d, _ = run_hook("sudo -l scripts/gate.sh", config=GATE_CFG)
        self.assertIsNone(d)

    def test_a_mode_letter_in_a_value_is_not_a_mode(self):
        # `-k` runs the command it is given, and a letter after a value flag
        # is that flag's value: `-uKarl` and `-u lv` name users.
        for command in ("sudo tail -f log.txt", "sudo -k tail -f log.txt",
                        "sudo -uKarl tail -f log.txt",
                        "sudo -u lv tail -f log.txt"):
            with self.subTest(command=command):
                d, _ = run_hook(command)
                self.assertEqual(d, "deny")


SLOW_ASK_CFG = {"slow": {"action": "ask",
                         "commands": {r"make test-race\b": 600000}}}


class SlowBackgroundedTests(unittest.TestCase):
    """Q247: Class B judged every segment alike, so a registered command the
    shell already backgrounded with `&` was denied as running in the
    foreground. Measured before the fix: each deferring command below
    denied."""

    GATE = {"slow": {"commands": {"scripts/gate\\.sh": 3600000}}}

    def test_a_backgrounded_slow_command_passes(self):
        for cmd in ("scripts/gate.sh &", "scripts/gate.sh & ls",
                    'echo "$(scripts/gate.sh)" & ls',
                    "scripts/gate.sh && ls &",
                    "while true; do scripts/gate.sh; done &"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd, config=self.GATE)
                self.assertIsNone(d)

    def test_a_foreground_segment_beside_it_is_still_judged(self):
        for cmd in ("ls & scripts/gate.sh", "scripts/gate.sh; ls &",
                    "scripts/gate.sh\nls &\n", "scripts/gate.sh && ls",
                    'echo "$(scripts/gate.sh)"'):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd, config=self.GATE)
                self.assertEqual(d, "deny")


class SlowConfigTests(unittest.TestCase):
    def test_default_action_denies(self):
        d, r = run_hook("make test-race", config=SLOW_CFG)
        self.assertEqual(d, "deny")
        self.assertIn("FOREGROUND_GUARD_OVERRIDE", r)

    def test_action_de_escalates_to_ask(self):
        d, r = run_hook("make test-race", config=SLOW_ASK_CFG)
        self.assertEqual(d, "ask")
        self.assertNotIn("FOREGROUND_GUARD_OVERRIDE", r)

    def test_invalid_action_keeps_the_default_deny(self):
        cfg = {"slow": {"action": "block",
                        "commands": {r"make test-race\b": 600000}}}
        d, _ = run_hook("make test-race", config=cfg)
        self.assertEqual(d, "deny")

    def test_override_defers(self):
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=ci-debug make test-race",
                        config=SLOW_CFG)
        self.assertIsNone(d)

    def test_override_works_with_poll_disabled(self):
        # The override prefix is parsed by Class A analysis; it must still
        # clear a Class B block when poll is switched off entirely.
        cfg = {"poll": {"enabled": False},
               "slow": {"commands": {r"make test-race\b": 600000}}}
        d, _ = run_hook("FOREGROUND_GUARD_OVERRIDE=ci-debug make test-race",
                        config=cfg)
        self.assertIsNone(d)

    def test_deny_with_adequate_timeout_defers(self):
        d, _ = run_hook("make test-race", config=SLOW_CFG,
                        timeout_ms=600000)
        self.assertIsNone(d)

    def test_the_human_at_a_prompt_cannot_apply_the_class_b_fix(self):
        # Both fixes are parameters of the Bash call, so approving a prompt
        # runs the command unchanged and it is killed anyway. That is why the
        # class denies: only the agent can re-issue the call.
        d, r = run_hook("make test-race", config=SLOW_CFG)
        self.assertEqual(d, "deny")
        self.assertIn("set `timeout: 600000` on this Bash call", r)
        self.assertIn("run_in_background: true", r)


# ---------------------------------------------------------------------------
# Permission modes: the default denies everywhere, and a supervised `ask` is
# promoted back to a deny where nobody can answer it
# ---------------------------------------------------------------------------

POLL_ASK_CFG = {"poll": {"action": "ask"}}


class PermissionModeTests(unittest.TestCase):
    def test_default_denies_in_every_mode(self):
        for mode in (None, "default", "acceptEdits", "plan", "auto",
                     "dontAsk", "bypassPermissions"):
            d, _ = run_hook("gh run watch 123", permission_mode=mode)
            self.assertEqual(d, "deny", "expected deny in %s mode" % mode)

    def test_supervised_ask_survives_an_attended_mode(self):
        # `auto` belongs here rather than below: the prompt reaches somebody,
        # so a repo's explicit `ask` is honoured instead of converted.
        for mode in (None, "default", "acceptEdits", "plan", "auto"):
            d, _ = run_hook("gh run watch 123", config=POLL_ASK_CFG,
                            permission_mode=mode)
            self.assertEqual(d, "ask", "expected ask in %s mode" % mode)

    def test_supervised_ask_becomes_a_deny_where_nobody_answers(self):
        # The prompt reaches no one: `dontAsk` replaces the reason with a
        # generic deny, and `bypassPermissions` stalls. Deny keeps the reason.
        for mode in ("dontAsk", "bypassPermissions"):
            d, _ = run_hook("gh run watch 123", config=POLL_ASK_CFG,
                            permission_mode=mode)
            self.assertEqual(d, "deny", "expected deny in %s mode" % mode)

    def test_supervised_slow_ask_becomes_a_deny_unattended(self):
        d, _ = run_hook("make test-race", config=SLOW_ASK_CFG,
                        permission_mode="dontAsk")
        self.assertEqual(d, "deny")

    def test_backgrounded_poll_deny_does_not_advise_backgrounding(self):
        # A backgrounded poll still blocks (Class A is not exempted by
        # run_in_background), and the deny cannot advise the fix the call
        # already applied.
        d, r = run_hook("tail -f x.log", run_in_background=True,
                        permission_mode="auto")
        self.assertEqual(d, "deny")
        self.assertNotIn("run_in_background", r)

    def test_deny_names_the_override_and_the_report(self):
        d, r = run_hook("gh run watch 123")
        self.assertEqual(d, "deny")
        self.assertIn("FOREGROUND_GUARD_OVERRIDE=<reason>", r)
        self.assertIn("friction-report", r)
        self.assertIn("github.com/karlkfi/claude-bouncer/issues", r)
        # The deny tail is appended to the fixes, not substituted for them.
        self.assertIn("Monitor", r)

    def test_deny_names_the_fix_before_the_override(self):
        # An escape hatch offered ahead of the rewrite is the one a session
        # reaches for first, so the fixes have to come first in the string.
        _, r = run_hook("gh run watch 123")
        self.assertLess(r.index("Instead: (1)"),
                        r.index("FOREGROUND_GUARD_OVERRIDE"))

    def test_supervised_ask_carries_no_deny_tail(self):
        # An answerable prompt needs neither the escape hatch nor the
        # report link — the human is right there.
        d, r = run_hook("gh run watch 123", config=POLL_ASK_CFG)
        self.assertEqual(d, "ask")
        self.assertNotIn("FOREGROUND_GUARD_OVERRIDE", r)
        self.assertNotIn("issues", r)


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------

class RobustnessTests(unittest.TestCase):
    def test_non_bash_tool_defers(self):
        d, _ = run_hook(None, payload={"tool_name": "Read",
                                       "tool_input": {"file_path": "/x"}})
        self.assertIsNone(d)

    def test_monitor_poll_loop_defers(self):
        # A Monitor until-loop is the wait the deny text advises. The matcher
        # names Monitor so it arrives as itself instead of disguised as Bash.
        d, _ = run_hook(None, payload={"tool_name": "Monitor", "tool_input": {
            "command": "until curl -sf -o /dev/null http://localhost:8000/; "
                       "do sleep 3; done; echo up",
            "description": "docs-serve on :8000 ready",
            "timeout_ms": 900000}})
        self.assertIsNone(d)

    def test_empty_command_defers(self):
        d, _ = run_hook("   ")
        self.assertIsNone(d)

    def test_garbage_stdin_defers(self):
        d, _ = run_hook(None, payload="this is not json")
        self.assertIsNone(d)

    def test_unbalanced_quote_defers(self):
        d, _ = run_hook("echo 'unterminated")
        self.assertIsNone(d)

    def test_malformed_config_still_guards(self):
        proj = make_project()
        cdir = os.path.join(proj, ".claude")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "foreground-guard.json"), "w",
                  encoding="utf-8") as f:
            f.write("{not json")
        d, _ = run_hook("gh run watch 123",
                        env_extra={"CLAUDE_PROJECT_DIR": proj})
        self.assertEqual(d, "deny")

    def test_never_allow_battery(self):
        # A sweep of everything above: whatever the decision, it is never
        # "allow" (asserted inside run_hook on every call).
        for cmd in (WatchFormTests.BLOCKS + WatchFormTests.DEFERS
                    + ["sleep 600", "make test-race"]):
            run_hook(cmd, config=SLOW_CFG)


# ---------------------------------------------------------------------------
# README decision table
# ---------------------------------------------------------------------------

TABLE_CHECK = re.compile(r'\s*<!--\s*check:\s*(\{.*\})\s*-->\s*$')
COMMAND_CELL = re.compile(r'`[^`]+`(?:, `[^`]+`)*')
TABLE_ROW = re.compile(r' {0,3}\|')


def readme_decision_rows():
    """(rows, stray) for the README decision table. Each row is (line,
    [run_hook kwargs], expected decision, and for a row carrying a check
    comment, its cell's first backticked fragment, which the comment's command
    must contain). A command cell of backticked commands alone is read as those
    commands with no other payload. Any other row carries its payload in a
    `<!-- check: {...} -->` comment at the end of its Decision cell, and a row
    with neither comes back with an empty payload list.

    Every line up to the next `## ` heading that GitHub would render as a row
    -- up to three spaces of indent -- is read, so an indented row cannot end
    the parse early. `stray` holds the row-shaped lines that follow a gap: a
    blank or other line ends the table, so they render as something else and
    are checked by nothing."""
    with open(REPO / "README.md", encoding="utf-8") as f:
        lines = f.read().split("\n")
    start = lines.index("| Command | Decision |") + 2
    rows, stray, ended = [], [], False
    for line in lines[start:]:
        if line.startswith("## "):
            break
        if not TABLE_ROW.match(line):
            ended = True
            continue
        if ended:
            stray.append(line)
            continue
        cmd_cell, dec_cell = [c.strip() for c in
                              re.split(r'(?<!\\)\|', line.strip())[1:-1]]
        m = TABLE_CHECK.search(dec_cell)
        shown = ""
        if m:
            payloads = [json.loads(m.group(1))]
            dec_cell = dec_cell[:m.start()]
            first = re.search(r'`([^`]+)`', cmd_cell)
            shown = first.group(1) if first else ""
        elif COMMAND_CELL.fullmatch(cmd_cell):
            payloads = [{"command": c.replace("\\|", "|")}
                        for c in re.findall(r'`([^`]+)`', cmd_cell)]
        else:
            payloads = []
        word = dec_cell.split()[0].strip("*")
        rows.append((line, payloads, None if word == "defer" else word, shown))
    return rows, stray


class AndOrListBackgroundTests(unittest.TestCase):
    """Q280: bash's `&` detaches the and-or list it ends and nothing before
    the `;` or newline ahead of it. A trailing `&` read as covering the
    whole command let a foreground sleep through, and an `&` read as
    covering only its own segment denied a sleep the shell backgrounded.
    Each was measured against bash 5.3 by timing the command."""

    def test_what_runs_before_the_list_is_still_judged(self):
        # Measured before the fix: each deferred.
        for cmd in ("sleep 600; ls &", "sleep 600; ls &\n",
                    "sleep 600\nls &\n", "sleep 600; { ls; } &",
                    "sleep 600; if true; then ls; fi &",
                    "for i in 1 2; do sleep 600; done; ls &"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_the_whole_list_is_detached(self):
        # The first denied before the fix, the rest deferred and still do.
        for cmd in ("sleep 300 && ls & make build", "sleep 600 && ls &",
                    "sleep 600 | cat &", "while true; do sleep 5; done &",
                    "if true; then sleep 600; fi &", "{ sleep 600; ls; } &",
                    "case x in a) sleep 600 &;; esac", "(sleep 300) &"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)


class MissingSeparatorTests(unittest.TestCase):
    """A command behind a reserved word bash takes with no `;` (Q470)."""

    def test_the_command_is_judged(self):
        for row in ("for i do @; done", "! for i do @; done",
                    "f() { for i do @; done; }; f a", "{ for i do @; done; }",
                    "bash -c 'for i do @; done' x a", "if [[ a ]] then @; fi",
                    "while [[ a && b ]] do @; break; done",
                    "if a; then [[ b ]] else @; fi",
                    "if a; then b; elif [[ c ]] then @; fi",
                    "for i do bash <<< '@'; done"):
            with self.subTest(row=row):
                self.assertEqual(run_hook(row.replace("@", "sleep 600"))[0],
                                 "deny")

    def test_what_bash_backgrounds_still_defers(self):
        for cmd in ("for i do sleep 600 & done", "for i do sleep 600; done &",
                    "if [[ a ]] then sleep 600 & fi",
                    "if [[ a ]] then sleep 600; fi &",
                    "[[ a ]] && sleep 600 &"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])

    def test_a_word_that_only_looks_reserved_splits_nothing(self):
        for row in ("echo for i do @", "echo ]] then @", "[ a ]] then @",
                    "echo $(true) for i do @", "echo $((1)) for i do @",
                    "echo '[[ a ]] then @'", "cat <<'E'\nfor i do @\nE"):
            with self.subTest(row=row):
                self.assertIsNone(run_hook(row.replace("@", "sleep 600"))[0])


class UnclosedQuoteTests(unittest.TestCase):
    """bash runs the lines before a quote that never closes (Q520)."""

    def test_the_lines_before_it(self):
        for cmd, want in (('sleep 600\necho "', "deny"),
                          ("bash -c 'sleep 600\necho \"'", "deny"),
                          ('echo `sleep 600\necho "`', "deny"),
                          ('ls "$(echo "it\'s")"\nsleep 600\necho \'a', "deny"),
                          ('ls "$(echo "it\'s")"\nsleep 600\nls "$(echo "it\'s")"',
                           "deny"),
                          ('sleep 600\necho "${x:-it\'s}" "$(echo "it\'s")" $(cat <<\'E\'\nok\nE\n)}"', "deny"),
                          ('sleep 600; echo "', None),
                          ('{ sleep 600\necho "', None),
                          ('echo "\nsleep 600', None), ('ls\necho "', None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], want)
        self.assertEqual("deny", run_hook(
            "scripts/gate.sh\necho '", config=GATE_CFG)[0])
        self.assertEqual("deny", run_hook(
            'scripts/gate.sh\necho "${x:-it\'s}" "$(echo "it\'s")" $(cat <<\'E\'\nok\nE\n)}"',
            config=GATE_CFG)[0])


# bash runs `@` in each.
ARITHMETIC_ROWS = (
    "@; (( n = $(wc -l <<F\nit's\nF\n) ))", "(( n = $(wc -l <<F\nit's\nF\n) )); @",
    "(( n = $(wc -l <<F\nit's\nF\n) ))\n@", "@; n=$(( $(wc -l <<F\nit's\nF\n) ))",
    "@; for ((i=$(wc -l <<F\nit's\nF\n);i<1;i++)); do :; done",
    "@; (( n = $(ls # it's\n) ))", "@; n=$((2*($(ls # it's\n))))")


class ArithmeticTests(unittest.TestCase):
    """A substitution in arithmetic holds its own heredocs and comments."""

    def test_a_command_beside_it(self):
        for row in ARITHMETIC_ROWS:
            with self.subTest(row=row):
                self.assertEqual("deny", run_hook(row.replace("@", "sleep 600"))[0])


class CoprocTests(unittest.TestCase):
    """bash runs what follows `coproc` in the background (Q553)."""

    def test_the_wait_it_holds_is_backgrounded(self):
        for cmd in ("coproc sleep 600", "coproc N { sleep 600; }",
                    "coproc ( sleep 600 )",
                    "coproc while true; do sleep 600; done", "coproc sleep 600; ls",
                    "{ sleep 600 & }", "{ sleep 600 & ls; }"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])

    def test_a_wait_beside_it_is_still_judged(self):
        for cmd in ("coproc ls; sleep 600", "sleep 600; coproc ls",
                    "{ sleep 600; ls & }", "{ ls & sleep 600; }",
                    "if coproc { true; } then sleep 600; fi",
                    "coproc N { ls; }; sleep 600", "coproc ls && sleep 600"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")


class SubstitutionBackgroundTests(unittest.TestCase):
    """Q363: bash reads a substitution's stdout until every writer closes it,
    so a job backgrounded inside one still holds the command around it.
    Each case was timed against bash 5.3 with a 1 s sleep."""

    def test_a_job_holding_the_pipe_is_judged(self):
        for cmd in ("x=$(sleep 30 &)", "while true; do x=$(sleep 1 &); done",
                    "x=$(sleep 30 2>&1 &)", "x=$(sleep 30 2>/dev/null &)",
                    "x=$(sleep 30 2>&1 >/dev/null &)",
                    "x=$(sleep 30 3>&1 >/dev/null &)",
                    "x=$(sleep 30 >/dev/null && true &)",
                    "x=$(true && sleep 30 >/dev/null &)", "x=`sleep 30 &`",
                    "x=$(bash -c 'sleep 30 &')", "x=$(gh run watch 1 &)"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_a_job_off_the_pipe_is_detached(self):
        for cmd in ("x=$(sleep 30 >/dev/null &)", "x=$(sleep 30 >&2 &)",
                    "x=$(sleep 30 1>&2 &)", "x=$(sleep 30 &>/dev/null &)",
                    "x=$(sleep 30 >&- &)", "x=$(sleep 30 >/dev/null 2>&1 &)",
                    "x=$( (sleep 30 >/dev/null &) )",
                    "x=$(bash -c 'sleep 30 >/dev/null &')", "sleep 30 &"):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)


class RedirectTargetSubstitutionTests(unittest.TestCase):
    """Q430: bash expands a redirect's target word before the command runs,
    so a substitution there runs in the foreground like one in an argument.
    Timed against bash 5.3: `cat <<< "$(sleep 1)"`, `> "$(sleep 1; ...)"` and
    `echo x 2> $(sleep 1; ...)` each took 1 s."""

    def test_a_watch_in_a_target_is_judged(self):
        for cmd in ('cat <<< "$(tail -f log.txt)"', "cat <<< $(tail -f log.txt)",
                    'cat <<< "x `tail -f log.txt`"', 'cat <<< "$(sleep 600)"',
                    'echo x > "$(tail -f log.txt)"', 'cat < "$(tail -f log.txt)"',
                    "echo x 2> $(tail -f log.txt)", '> "$(gh run watch 1)"'):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertEqual(d, "deny")

    def test_a_slow_command_in_a_target_is_judged(self):
        for cmd in ('cat <<< "$(make test-race)"',
                    'echo x > "$(make test-race)"'):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd, config=SLOW_CFG)
                self.assertEqual(d, "deny")

    def test_a_target_that_runs_nothing_defers(self):
        for cmd in ("cat <<< ok", "echo x > out.txt",
                    "cat <<< '$(tail -f log.txt)'",
                    'cat <<< "$(tail -f log.txt)" &'):
            with self.subTest(cmd=cmd):
                d, _ = run_hook(cmd)
                self.assertIsNone(d)


class DecisionTableTests(unittest.TestCase):
    def test_every_row_matches_the_hook(self):
        rows, stray = readme_decision_rows()
        self.assertEqual(stray, [], "rows after a gap end up outside the table")
        # A renamed header or a broken parse would otherwise pass on nothing.
        self.assertGreaterEqual(len(rows), 20)
        for row, payloads, want, shown in rows:
            with self.subTest(row=row):
                self.assertTrue(payloads, "row is neither plain backticked "
                                "commands nor carries a check comment")
                for kw in payloads:
                    kw = dict(kw)
                    cmd = kw.pop("command")
                    # A check comment must drive the command its row shows.
                    self.assertIn(shown, cmd)
                    d, _ = run_hook(cmd, **kw)
                    self.assertEqual(d, want)


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

class WiringTests(unittest.TestCase):
    def test_hooks_json_points_at_script(self):
        with open(REPO / "hooks" / "hooks.json", encoding="utf-8") as f:
            hooks = json.load(f)
        entries = hooks["hooks"]["PreToolUse"]
        self.assertEqual(entries[0]["matcher"], "Bash|Monitor")
        cmd = entries[0]["hooks"][0]["command"]
        self.assertEqual(
            cmd, '"${CLAUDE_PLUGIN_ROOT}/scripts/run-python-hook.cmd" '
                 'bash-foreground-guard.py')
        self.assertTrue(SCRIPT.is_file())

    def test_launcher_ships_executable_and_lf(self):
        # hooks.json execs the launcher directly: a lost exec bit is exit 126,
        # and CRLF makes its POSIX half a syntax error. Either way the hook
        # fails, Claude Code lets the command through, and nothing says so.
        launcher = REPO / "scripts" / "run-python-hook.cmd"
        staged = subprocess.run(
            ["git", "ls-files", "-s", "--", str(launcher)], cwd=REPO,
            capture_output=True, text=True).stdout
        self.assertTrue(staged.startswith("100755 "), staged)
        self.assertNotIn(b"\r", launcher.read_bytes())
        self.assertIn("*.cmd text eol=lf",
                      (REPO / ".gitattributes").read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "the launcher runs through cmd.exe there")
    def test_wired_command_survives_a_python3_that_does_not_run(self):
        # Q205: the Windows Store alias stub is a python3 on PATH that exits
        # 9009. Model it with a python3 that fails, and a working `python`
        # beside it: a bare `python3` hook emits nothing, the launcher falls
        # through to `python` and decides.
        home = tempfile.mkdtemp(prefix="fg-guard-test-home-")
        bindir = tempfile.mkdtemp(prefix="fg-guard-test-bin-")
        stub = os.path.join(bindir, "python3")
        with open(stub, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 9\n")
        os.chmod(stub, 0o755)
        os.symlink(sys.executable, os.path.join(bindir, "python"))
        env = {"HOME": home, "PATH": bindir + ":/usr/bin:/bin",
               "CLAUDE_PLUGIN_ROOT": str(REPO)}
        payload = json.dumps({"tool_name": "Bash",
                              "tool_input": {"command": "gh run watch 456"}})
        with open(REPO / "hooks" / "hooks.json", encoding="utf-8") as f:
            cmd = json.load(f)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        outputs = []
        for argv in ([sys.executable, str(SCRIPT)], ["/bin/sh", "-c", cmd]):
            r = subprocess.run(argv, input=payload, capture_output=True,
                               text=True, env=env, cwd=home, timeout=30)
            self.assertEqual(r.returncode, 0, "%s: %r" % (argv[0], r.stderr))
            outputs.append(r.stdout)
        # Two silent defers would compare equal, so pin the decision too.
        self.assertIn("permissionDecision", outputs[1])
        self.assertEqual(outputs[0], outputs[1])

    def test_plugin_and_marketplace_agree(self):
        # One manifest at the monorepo root now lists all five guards, so the
        # entry has to be found by name rather than taken as plugins[0], and a
        # version that drifts from plugin.json is a live risk per plugin.
        with open(REPO / ".claude-plugin" / "plugin.json",
                  encoding="utf-8") as f:
            plugin = json.load(f)
        with open(REPO.parent.parent / ".claude-plugin" / "marketplace.json",
                  encoding="utf-8") as f:
            market = json.load(f)
        self.assertEqual(plugin["name"], "foreground-guard")
        entry = next((p for p in market["plugins"]
                      if p["name"] == "foreground-guard"), None)
        self.assertIsNotNone(entry, "marketplace.json does not list this plugin")
        self.assertEqual(entry["version"], plugin["version"])
        self.assertEqual(entry["source"], "./plugins/foreground-guard")


if __name__ == "__main__":
    unittest.main()
