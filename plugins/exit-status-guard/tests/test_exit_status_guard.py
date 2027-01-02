"""Table-driven tests for the exit-status-guard decision logic.

Both directions are asserted because both fail silently. A rule that stops
matching lets the original bug back in: a failing gate piped into `tail` reports
success and reads exactly like a real green. A rule that matches too much denies
every `git show`, `grep`, and commit message that merely NAMES a gate -- and
this runs on every Bash call.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, 'scripts', 'bash-exit-status-guard.py')
REGISTRY = os.path.join(REPO, 'exit-status-guard.json')


def load_module():
    """Import the hook script, whose filename is not a valid module name."""
    spec = importlib.util.spec_from_file_location('bash_exit_status_guard', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pg = load_module()

# The guard reads these ahead of the cwd a test passes, so one exported in the
# shell running the suite points every registry test at a file it never wrote,
# and the hook subprocesses inherit it too (Q162).
ISOLATED_ENV = ('CLAUDE_PROJECT_DIR',) + pg.REGISTRY_ENV_VARS


def setUpModule():
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ISOLATED_ENV:
        os.environ.pop(name, None)


def shipped_registry():
    """The registry the hook reads at runtime, not a copy.

    A registry edit that broke a pattern would otherwise pass a suite asserting
    its own fixture.
    """
    with open(REGISTRY, encoding='utf-8') as fh:
        data = json.load(fh)
    reg = pg.Registry(data)
    assert not reg.errors, 'registry patterns do not compile: %s' % reg.errors
    assert reg.gates, 'registry lists no gates'
    return reg


def make_scratchpad(root, session):
    """Build Claude Code's session layout under ``root`` and return the leaf.

    Spelled out here rather than borrowed from the guard, so the layout the
    suggested rewrites depend on is pinned by the suite rather than asserted
    against itself.
    """
    path = os.path.join(root, '-Users-someone-workspace-proj', session,
                        'scratchpad')
    os.makedirs(path)
    return path


# (name, command, run_in_background, expect_deny, reason_substring)
CASES = [
    # --- A gate whose status the pipe swallows -------------------------------
    ('plain pipe to tail', 'make check | tail -30', False, True,
     "exit status is the filter's"),
    ('the canonical false green',
     'make check 2>&1 | tail -30; echo "EXIT=$?"', False, True, ''),
    ('git pull piped', 'git pull --ff-only 2>&1 | tail -5; echo "EXIT=$?"',
     False, True, ''),
    ('git push piped', 'git push -u origin HEAD 2>&1 | tail -3', False, True, ''),
    ('make -C piped to grep',
     'make -C sub test-integration | grep -E "FAIL|ok"', False, True, ''),
    ('go test piped', 'go test ./... | tail -20', False, True, ''),
    ('pytest piped', 'pytest -q | tail -5', False, True, ''),
    ('npm test piped', 'npm test | tail -20', False, True, ''),
    ('cargo test piped', 'cargo test --all | head -40', False, True, ''),
    ('ruff piped', 'ruff check . | tail', False, True, ''),
    ('gradlew piped', './gradlew build | tail -5', False, True, ''),
    ('scripts gate piped', 'scripts/ci/check-tools.sh | head -20', False, True, ''),
    ('bash-wrapped scripts gate',
     'bash scripts/docs/lint-backlog.sh | grep -v "^ok"', False, True, ''),
    ('tee loses the status too', 'make check | tee tmp/check.log', False, True, ''),
    ('inside a command substitution', 'out=$(make check | tail -1)',
     False, True, ''),
    ('inside a backtick substitution', 'out=`make check | tail -1`',
     False, True, ''),
    # Q254: a comment in backticks ends at the closing backtick, and a `#` in
    # `${...}` is text, so neither hides the gate after it.
    ('after a comment in backticks', 'echo `true # c` ; make check | tail -5',
     False, True, ''),
    ('after a # in a brace expansion', 'echo ${x:- #} ; make check | tail -5',
     False, True, ''),
    # Q257: a `"` inside a substitution in double quotes does not close the
    # outer string, so the line still lexes and the gate after it is seen.
    ('after a quote in a substitution in double quotes',
     'echo "$(echo \'"\')" ; make check | tail -5', False, True, ''),
    ('after a quote in backticks in double quotes',
     'echo "`echo \'"\'`" ; make check | tail -5', False, True, ''),
    ('subshell group piped', '(cd sub && go test ./...) | tail -5',
     False, True, ''),
    ('brace group piped', '{ cd sub && go test ./...; } | tail -5',
     False, True, ''),
    ('after an unrelated leading segment', 'mkdir -p tmp; make check | grep FAIL',
     False, True, ''),
    ('env-prefixed gate', 'GOFLAGS=-mod=mod go build ./... | tail -5',
     False, True, ''),
    ('second stage of a three-stage pipeline', 'cat x | make check | tail',
     False, True, ''),
    ('|& pipes stderr too', 'make check |& tail -5', False, True, ''),
    ('time-wrapped gate piped', 'time make check | tail -5', False, True, ''),
    ('time -p gate piped', 'time -p make check | tail -5', False, True, ''),
    ('time -- gate piped', 'time -- make check | tail -5', False, True, ''),
    ('time -p -- gate piped', 'time -p -- make check | tail -5',
     False, True, ''),
    # bash 5.3.15 runs a program named `-p` here, never the gate.
    ('time -- -p runs -p', 'time -- -p make check | tail -5', False, False, ''),
    # bash runs `-p` for these too, but under `--posix` and in dash `time`
    # before an option is `/usr/bin/time`, which runs the gate (Q319).
    ('time -p -p gate piped', 'time -p -p make check | tail -5', False, True, ''),
    ('time "-p" gate piped', 'time "-p" make check | tail -5', False, True, ''),
    ('time -p -p in sh -c', "sh -c 'time -p -p make check | tail -5'",
     False, True, ''),
    ('sudo-wrapped gate piped', 'sudo make install | tail -5', False, True, ''),
    # Q293: a `#` in an extglob group is text, and one after a blank inside
    # `[[ … ]]` is still a comment, so the gate on the line after it runs.
    ('gate behind an extglob #', '[[ x == @(a|#b) ]]; make check | tail -5',
     False, True, ''),
    ("gate behind a [[ comment", "[[ -n x #it's\n]] && make check | tail -5",
     False, True, ''),
    # Q346: an operand that opens with a quote or an expansion still ends.
    ("gate behind a [[ comment in a $( )",
     "[[ -n $( [[ x =~ \"a\" ]];#it's\necho y) ]] && echo $(make check | tail -5)",
     False, True, ''),
    ("gate behind an ANSI-C =~ operand",
     "[[ x =~ $'a' ]];#it's\nmake check | tail -5", False, True, ''),
    ("gate behind a ${ } =~ operand",
     "[[ x =~ ${y:-a} ]];#it's\nmake check | tail -5", False, True, ''),
    # ... and a test as a named coproc's or a function's body is still one.
    ('gate after a named coproc test',
     'coproc NAME { [[ a =~ (#x) ]]; }; make check | tail -5', False, True, ''),
    ('gate after a function test',
     'function f [[ a =~ (#x) ]]; make check | tail -5', False, True, ''),

    # --- PIPESTATUS is not portable across shells ----------------------------
    ('PIPESTATUS[0] after a gate',
     'make check 2>&1 | tail -5; echo "EXIT=${PIPESTATUS[0]}"', False, True,
     'reads $PIPESTATUS to recover'),
    ('bare $PIPESTATUS, no gate', 'ls -l | wc -l; echo $PIPESTATUS', False, True,
     'reads $PIPESTATUS to recover'),
    # zsh's lowercase spelling suppresses nothing: the array holds the most
    # recent pipeline only, so a read cannot be tied to the pipeline it claims
    # to recover -- before one, or after a different one.
    ('lowercase $pipestatus does not suppress the pipe verdict',
     'make check 2>&1 | tail -5; echo "EXIT=${pipestatus[1]}"', False, True,
     "exit status is the filter's"),
    ('$pipestatus does not reach a later pipeline',
     'make check | tail; echo ${pipestatus[1]}; make lint | tail', False, True,
     "exit status is the filter's"),
    ('$pipestatus read before any pipeline',
     'echo ${pipestatus[1]}; make check | tail', False, True,
     "exit status is the filter's"),

    # --- The correct forms ---------------------------------------------------
    ('redirect then echo $?', 'make check > tmp/check.log 2>&1; echo "EXIT=$?"',
     False, False, ''),
    ('redirect then grep the FILE',
     'make check > tmp/check.log 2>&1; echo "EXIT=$?"; grep -E "FAILED" tmp/check.log',
     False, False, ''),
    ('pipefail propagates', 'set -o pipefail; make check | tail -30',
     False, False, ''),
    ('set -euo pipefail counts', 'set -euo pipefail; make check 2>&1 | tail -30',
     False, False, ''),
    ('pipefail through && counts',
     'set -o pipefail && make check | tail -30', False, False, ''),
    ('pipefail in a brace group stays set',
     '{ set -o pipefail; }; make check | tail -30', False, False, ''),
    ('pipefail set inside the subshell that pipes',
     '(set -o pipefail; make check | tail -30)', False, False, ''),
    ('a subshell inherits pipefail',
     'set -o pipefail; (make check | tail -30)', False, False, ''),
    # pipefail only helps a pipeline that runs while it is on, so each of these
    # loses the status. Driven on bash 5.3.15 with `false | true` (Q148).
    ('pipefail set after the pipeline',
     'make check | tail -30; set -o pipefail', False, True,
     "exit status is the filter's"),
    ('pipefail set inside a finished subshell',
     '(set -o pipefail); make check | tail -30', False, True,
     "exit status is the filter's"),
    ('pipefail does not cross into a sibling subshell',
     '(set -o pipefail); (make check | tail -30)', False, True,
     "exit status is the filter's"),
    ('pipefail turned off',
     'set +o pipefail; make check | tail -30', False, True,
     "exit status is the filter's"),
    ('pipefail turned on, then off',
     'set -o pipefail; set +o pipefail; make check | tail -30', False, True,
     "exit status is the filter's"),
    # bash forks for a pipeline stage and a backgrounded list too, and a
    # function body runs only when called (Q263). Under bash 5.3.15, with
    # `false | true` for the pipe, each deny below exits 0 and each silent case
    # exits 1.
    ('pipefail set as a pipeline stage',
     'set -o pipefail | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set as the right-hand stage',
     'true | set -o pipefail; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in the background',
     'set -o pipefail & make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a backgrounded && list',
     'set -o pipefail && true & make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a piped brace group',
     '{ set -o pipefail; } | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a backgrounded brace group',
     '{ set -o pipefail; } & make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a function never called',
     'f() { set -o pipefail; }; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a function called as a pipeline stage',
     'f() { set -o pipefail; }; f | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail cleared by a called function',
     'f() { set +o pipefail; }; set -o pipefail; f; make check | tail',
     False, True, "exit status is the filter's"),
    ('pipefail set in a called function', 'f() { set -o pipefail; }; f; make check | tail',
     False, False, ''),
    ('pipefail set in a called function, keyword form',
     'function f { set -o pipefail; }; f; make check | tail', False, False, ''),
    ('pipefail set in a group inside a called function',
     'f() { { set -o pipefail; }; }; f; make check | tail', False, False, ''),
    ('pipefail set before an && in the shell itself',
     'set -o pipefail && true; make check | tail', False, False, ''),
    ('pipefail set in a group inside if',
     'if true; then { set -o pipefail; }; fi; make check | tail', False, False, ''),
    # Every compound command forks the same way when piped or backgrounded.
    ('pipefail set in a piped if',
     'if true; then set -o pipefail; fi | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a backgrounded while',
     'while true; do set -o pipefail; break; done & make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a piped for',
     'for i in 1; do set -o pipefail; done | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a backgrounded until',
     'until false; do set -o pipefail; break; done & make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a piped select',
     'select x in a; do set -o pipefail; break; done < /dev/null | true; '
     'make check | tail', False, True, "exit status is the filter's"),
    ('pipefail set in a piped case',
     'case x in x) set -o pipefail;; esac | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a piped case, alternative pattern',
     'case x in a|x) set -o pipefail;; esac | true; make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a case inside a subshell',
     '( case x in x) set -o pipefail;; esac ); make check | tail', False, True,
     "exit status is the filter's"),
    ('pipefail set in a for loop', 'for i in 1; do set -o pipefail; done; make check | tail',
     False, False, ''),
    ('pipefail set in a case', 'case x in a|x) set -o pipefail;; esac; make check | tail',
     False, False, ''),
    ('pipefail set before a case in the same subshell',
     '( case x in x) set -o pipefail;; esac; make check | tail )', False, False, ''),
    # A substitution inherits the shell's options, so pipefail set before one
    # covers a pipe inside it (Q259). Under bash 5.3.15, with `false | true`
    # for the pipe, each silent case below exits 1 and each deny exits 0.
    ('pipefail carries into $(…)',
     'set -o pipefail; out=$(make check | tail -5)', False, False, ''),
    ('pipefail carries into a quoted $(…)',
     'set -o pipefail; out="$(make check | tail -5)"', False, False, ''),
    ('pipefail carries into a nested $(…)',
     'set -o pipefail; x=$(y=$(make check | tail -5))', False, False, ''),
    ('pipefail set in the subshell around $(…)',
     '(set -o pipefail; out=$(make check | tail -5))', False, False, ''),
    ('pipefail set inside $(…)',
     'out=$(set -o pipefail; make check | tail -5)', False, False, ''),
    ('pipefail set after the $(…)',
     'out=$(make check | tail -5); set -o pipefail', False, True,
     "exit status is the filter's"),
    ('pipefail from a finished subshell does not reach $(…)',
     '(set -o pipefail); out=$(make check | tail -5)', False, True,
     "exit status is the filter's"),
    ('pipefail turned off before $(…)',
     'set -o pipefail; set +o pipefail; out=$(make check | tail -5)', False, True,
     "exit status is the filter's"),
    ('pipefail set inside <(…) reaches a $(…) there',
     'cat <(set -o pipefail; out=$(make check | tail -5); echo "rc=$?")',
     False, False, ''),
    ('a $(…) inside <(…) with no pipefail',
     'cat <(out=$(make check | tail -5); echo "rc=$?")', False, True,
     "exit status is the filter's"),
    ('a gate piped in $(…) with no pipefail',
     'out=$(make check | tail -5)', False, True, "exit status is the filter's"),
    ('a positional pipefail is not the option',
     'set -e pipefail; make check | tail -30', False, True,
     "exit status is the filter's"),
    ('no pipe at all', 'make check', False, False, ''),
    ('gate on the RIGHT keeps its status',
     'printf "%s" "$msg" | git commit -F -', False, False, ''),
    ('gate guarded by &&', 'make check && git push', False, False, ''),

    # --- Commands that merely NAME a gate ------------------------------------
    ('git show of a file containing it',
     'git show origin/main:CLAUDE.md | grep -n "make check"', False, False, ''),
    ('commit message quoting the bug',
     'git commit -m "fix(ci): make check | tail was reporting EXIT=0"',
     False, False, ''),
    # A heredoc body is data, never a command, so a piped gate quoted in one is
    # text however the delimiter is written. No rule does this; the parser does.
    ('commit message in a quoted heredoc body',
     "git commit -F - <<'EOF'\nfix(ci): stop doing make check | tail -30\nEOF",
     False, False, ''),
    ('commit message in an unquoted heredoc body',
     'git commit -F - <<EOF\nci: make check | tail lied\nEOF', False, False, ''),
    # A quoted delimiter makes the body literal, so $PIPESTATUS there is a note
    # about the bug rather than the bug.
    ('PIPESTATUS inside a quoted heredoc is text',
     "git commit -F - <<'EOF'\nnote: ${PIPESTATUS[0]} is a bash-ism\nEOF",
     False, False, ''),
    # An UNquoted delimiter expands, so the same text really does read the
    # variable, which is the read the rule is about. Denying is correct here.
    ('PIPESTATUS inside an unquoted heredoc is a real read',
     'git commit -F - <<EOF\nnote: ${PIPESTATUS[0]} was empty\nEOF', False, True,
     'reads $PIPESTATUS to recover'),
    # A heredoc opened inside `"$(…)"` -- how a multi-paragraph commit message
    # gets written without quoting every line. Bash reopens quoting inside the
    # substitution, so the `<<` is unquoted to the shell; read flat, the body
    # survived and its own quotes decided where the newlines landed, which read
    # as a `;` between two commands the author had joined with `&&` (#23).
    ('heredoc in a quoted substitution, phrase wrapped across lines',
     'git commit -aqF "$(cat <<\'MSG\'\nsubject\n\nhe asked "a question\n'
     'spanning lines" here\nMSG\n)" && git push', False, False, ''),
    ('the same message with the phrase on one line',
     'git commit -aqF "$(cat <<\'MSG\'\nsubject\n\nhe asked "a question" here\n'
     'MSG\n)" && git push', False, False, ''),
    # The delimiter's quoting decides expansion, not whether the `<<` is seen,
    # so the unquoted spelling has to go quiet too.
    ('the same, with an unquoted delimiter',
     'git commit -aqF "$(cat <<MSG\nsubject\n\nhe asked "a question\n'
     'spanning lines" here\nMSG\n)" && git push', False, False, ''),
    # The other direction: with the body now visible, an unquoted delimiter
    # inside the substitution expands, so a real read there is a real read.
    ('PIPESTATUS in an unquoted heredoc inside a quoted substitution',
     'git commit -aqF "$(cat <<MSG\nnote: ${PIPESTATUS[0]} was empty\nMSG\n)"',
     False, True, 'reads $PIPESTATUS to recover'),
    ('a gate piped inside a quoted substitution',
     'echo "$(make check | tail -30)"', False, True, 'piped into a filter'),
    ('a shift inside a quoted substitution is not a heredoc',
     'echo "$((1<<3))" && git push', False, False, ''),
    # bash reads the `<<` in a `${x:-<<E}` as text, so the next line runs (Q486).
    ('a gate after a << in a brace expansion',
     'echo ${x:-<<E}\nmake check | tail\nE}', False, True, 'piped into a filter'),
    ('the same with no line that would end a heredoc',
     'echo ${x:-<<E}\nmake check | tail', False, True, 'piped into a filter'),
    ('a gate in a heredoc body beside a brace expansion',
     "cat <<'F' ${x:-<<E}\nmake check | tail\nF", False, False, ''),
    # An ODD number of quotes in the body defeats `_scan_dollar_paren`'s flat
    # quote tracking, so no body is found to recurse into and the strip does not
    # happen. shlex then aborts on the unbalanced quote and the whole call
    # defers -- silence, which is the direction a hook is allowed to fail in.
    ('an unbalanced quote in the body defers rather than denying',
     'git commit -aqF "$(cat <<\'MSG\'\nhe said "hello there\nMSG\n)" && git push',
     False, False, ''),
    # bash 5.3.15 reads a backslash ending the command as itself and runs
    # each of these; the lexer raised on it and they went unjudged (Q349).
    ('a backslash ending the command', 'make check | tail \\',
     False, True, ''),
    ('a word ending in a backslash', 'make check | tail x\\',
     False, True, ''),
    ('a backtick body ending in an escaped backslash',
     'echo \\\\`make check | tail\\\\`', False, True, ''),
    ('only the closing backtick escaped',
     'echo `make check | tail\\\\`', False, True, ''),
    ('the same in double quotes',
     'echo "`make check | tail\\\\`"', False, True, ''),
    ('the same in a bash -c body',
     'bash -c "echo \\\\`make check | tail\\\\`"', False, True, ''),
    ('five backslashes in a bash -c body',
     'bash -c "echo \\\\\\\\\\`make check | tail\\\\\\\\\\`"', False, True, ''),
    ('six backslashes in a bash -c body',
     'bash -c "echo \\\\\\\\\\\\`make check | tail\\\\\\\\\\\\`"',
     False, True, ''),
    ('a backslash ending an unclosed quote still defers',
     'echo "make check | tail \\', False, False, ''),
    # bash runs each of these scripts as `bash -c` would, and no rule read
    # them (Q378).
    ('a here-string into a shell', "bash <<< 'make check | tail -5'",
     False, True, ''),
    ('a quoted heredoc into a shell',
     "bash <<'EOF'\nmake check | tail -5\nEOF\n", False, True, ''),
    ('an unquoted heredoc into a shell',
     'sh <<EOF\necho a\nmake check | tail -5\nEOF\n', False, True, ''),
    ('a stdin script opening with a comment',
     "bash <<'EOF'\n# note\nmake check | tail -5\nEOF\n",
     False, True, ''),
    ('a quoted -c body in a substitution in a stdin script',
     'bash <<E\necho "$(bash -c "make check | tail -5")"\nE\n',
     False, True, ''),
    ('a gate ahead of a stdin script bash cannot parse',
     'make check | tail -5; bash <<E\necho $((1\nE\n',
     False, True, ''),
    ('a quoted `$((` in a substitution in double quotes',
     'echo "$(echo \'$((\')"; make check | tail -5', False, True, ''),
    ('a stdin script holding an unclosed `$((`, in double quotes',
     'x="$(bash <<E\necho $((1\nE\n)"; make check | tail -5',
     False, True, ''),
    ('a shift in a substitution in double quotes',
     'echo "$(echo "a" $((1 << 2)))"; make check', False, False, ''),
    ('a literal echo piped into a shell',
     "echo 'make check | tail -5' | bash", False, True, ''),
    ('a script on stdin in a subshell a quoted `$((` opens',
     'echo "$(( bash <<A\n$(make check | tail -5)\n# x\nA\n)\n)"',
     False, True, ''),
    ('a script on stdin inside a substitution',
     "x=$(bash <<< 'make check | tail -5')", False, True, ''),
    ('a gate whose status the stdin script loses before a push',
     "bash <<'EOF'\nmake check; git push\nEOF\n", False, True, ''),
    ('a stdin script under pipefail keeps the status',
     "bash -o pipefail <<< 'make check | tail -5'", False, False, ''),
    ('a script bash -n only parses', "bash -n <<< 'make check | tail -5'",
     False, False, ''),
    ('a heredoc that is data to a script file',
     "bash f.sh <<'EOF'\nmake check | tail -5\nEOF\n", False, False, ''),
    ('a pipe whose text the guard cannot see', 'cat f | bash',
     False, False, ''),
    ('grep for the pattern in docs', 'grep -rn "make check | tail" docs/',
     False, False, ''),
    ('single-quoted PIPESTATUS is text, not a read',
     "grep -rn '$PIPESTATUS' docs/", False, False, ''),
    ('echo of the offending form', 'echo "never run: make check | tail"',
     False, False, ''),

    # --- The break-glass prefix ----------------------------------------------
    ('override on a piped gate',
     'EXIT_STATUS_GUARD_OVERRIDE=want-the-output-only make check | tail -30',
     False, False, ''),
    ('override on a lost background status',
     'EXIT_STATUS_GUARD_OVERRIDE=log-only make check > tmp/c.log 2>&1; echo "EXIT=$?"',
     True, False, ''),
    ('override on a PIPESTATUS read',
     'EXIT_STATUS_GUARD_OVERRIDE=demonstrating-the-bug echo $PIPESTATUS', False, False, ''),
    ('override as its own statement',
     'EXIT_STATUS_GUARD_OVERRIDE=scoped-to-this-call; make check | tail -5',
     False, False, ''),
    ('quoted override value',
     'EXIT_STATUS_GUARD_OVERRIDE="reading output, not status" make check | tail -5',
     False, False, ''),
    # An empty value is the switch-it-off form, so it buys nothing.
    ('empty override still denies', 'EXIT_STATUS_GUARD_OVERRIDE= make check | tail -30',
     False, True, ''),
    ('override named in a commit message',
     'git commit -m "docs: EXIT_STATUS_GUARD_OVERRIDE=x make check | tail is the escape"',
     False, False, ''),
    ('override quoted, gate really piped',
     'echo "EXIT_STATUS_GUARD_OVERRIDE=x" | make check | tail -5', False, True, ''),
    # Q170: bash strips a word's quotes AFTER deciding what the word is, so
    # `'NAME=v'` is a program it looks for and fails to find -- it arms
    # nothing. Written as its own statement, so the gate stays the head of the
    # segment after it and the deny is what the arming would have lifted; the
    # inline `'NAME=v' make check | tail` form makes `make` an argument
    # instead, and bash runs no gate there for a status to be lost from. The
    # quoted-VALUE rows above are the other direction and must keep passing.
    ('a single-quoted override statement arms nothing',
     "'EXIT_STATUS_GUARD_OVERRIDE=why'; make check | tail -5", False, True, ''),
    ('a double-quoted override statement arms nothing',
     '"EXIT_STATUS_GUARD_OVERRIDE=why"; make check | tail -5', False, True, ''),
    ('a quoted `=` in an override statement arms nothing',
     'EXIT_STATUS_GUARD_OVERRIDE"="why; make check | tail -5', False, True, ''),
    # Q170's keyword half. `strip_sh_keywords` matched the quote-stripped
    # word, so a quoted reserved word came off and the assignment behind it
    # was read as the override. Bash runs `'if' NAME=v :` as a program called
    # `if` and sets nothing, so the gate in the next segment really does lose
    # its status -- and the guard was disarmed by a word the shell never
    # honoured. `'time'` is the sharpest: unquoted it IS the keyword.
    ('a single-quoted keyword arms nothing',
     "'if' EXIT_STATUS_GUARD_OVERRIDE=why :; make check | tail -5", False, True, ''),
    ('a double-quoted keyword arms nothing',
     '"if" EXIT_STATUS_GUARD_OVERRIDE=why :; make check | tail -5', False, True, ''),
    ('a quoted `time` arms nothing',
     "'time' EXIT_STATUS_GUARD_OVERRIDE=why :; make check | tail -5", False, True, ''),
    # The controls: written plainly these are reserved words, bash reaches the
    # assignment, and the override stands.
    ('a plain keyword still arms',
     'if EXIT_STATUS_GUARD_OVERRIDE=why :; then :; fi; make check | tail -5',
     False, False, ''),
    ('a plain `time` still arms',
     'time EXIT_STATUS_GUARD_OVERRIDE=why :; make check | tail -5', False, False, ''),
    # `env` and `sudo` set the variables their operands name, so the override
    # behind them arms (Q270). macOS env exports `X+=r` and `X[0]=r` under
    # those literal names, and `nohup X=r` exits 127 running a program `X=r`.
    ('override behind env', 'env EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -5',
     False, False, ''),
    ('override behind sudo', 'sudo EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -5',
     False, False, ''),
    ('override behind sudo with an option',
     'sudo -u root EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -5', False, False, ''),
    ('override behind sudo env',
     'sudo env EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -5', False, False, ''),
    ('legacy override behind env -i',
     'env -i PIPE_GUARD_OVERRIDE=r make check | tail -5', False, False, ''),
    ('override inside env -S',
     "env -S 'EXIT_STATUS_GUARD_OVERRIDE=r make check' | tail -5", False, False, ''),
    ('empty override behind env still denies',
     'env EXIT_STATUS_GUARD_OVERRIDE= make check | tail -5', False, True, ''),
    ('blank override behind env still denies',
     "env 'EXIT_STATUS_GUARD_OVERRIDE=  ' make check | tail -5", False, True, ''),
    ('subscripted override behind env does not arm',
     'env EXIT_STATUS_GUARD_OVERRIDE[0]=r make check | tail -5', False, True, ''),
    ('appended override behind env does not arm',
     'env EXIT_STATUS_GUARD_OVERRIDE+=r make check | tail -5', False, True, ''),
    ('override behind nohup does not arm',
     'nohup EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -5', False, True, ''),
    ('override as an echoed env operand does not arm',
     'echo env EXIT_STATUS_GUARD_OVERRIDE=r; make check | tail -5', False, True, ''),
    # The same peel, read the other way round: with the keyword quoted, `make`
    # is an ARGUMENT to a program bash cannot find, so no gate runs and there
    # is no status to lose. Denying it was a false positive on a command that
    # never executes.
    ('a quoted keyword makes the gate an argument',
     "'if' make check | tail -5", False, False, ''),
    ('a plain keyword leaves the gate a gate',
     'if make check | tail -5; then :; fi', False, True, ''),
    ('a plain `time` leaves the gate a gate',
     'time make check | tail -5', False, True, ''),
    ('a different variable is not the override',
     'EXIT_STATUS_GUARD=x make check | tail -30', False, True, ''),
    # `env` is the other direction again, and the one `peel_wrappers` has to
    # get right twice in one loop: its first pass is command position, and the
    # pass after `env` comes off is OPERAND position, where bash has already
    # removed the quotes. So `env 'A=1' make check | tail` really does run the
    # gate and really does lose its status. Driven on bash 5.3.15:
    # `env 'A=1' bash -c 'echo $A'` prints 1.
    ('a quoted env operand still reaches the gate',
     "env 'A=1' make check | tail -5", False, True,
     "exit status is the filter's"),
    ('a double-quoted env operand still reaches the gate',
     'env "A=1" make check | tail -5', False, True,
     "exit status is the filter's"),
    ('several quoted env operands still reach the gate',
     "env 'A=1' 'B=2' go test ./... | tail -5", False, True,
     "exit status is the filter's"),
    # The control for those three: `nohup` does NOT consume an assignment
    # operand -- it execs a program called `A=1` and exits 127 -- so no gate
    # runs and the guard must stay quiet. Same for `command`.
    ('a quoted operand after nohup runs no gate',
     "nohup 'A=1' make check | tail -5", False, False, ''),
    ('a quoted operand after command runs no gate',
     "command 'A=1' make check | tail -5", False, False, ''),
    # Neither program applies bash's identifier rule (Q218). env assigns from
    # any operand holding `=`: driven on bash 5.3.15, `env 'a b=c'` and
    # `env 1=x` run the command on macOS env and GNU env 9.11, and `env =x` on
    # GNU. sudo assigns from one starting with neither `/` nor `=`.
    ('an env operand naming no identifier still reaches the gate',
     "env 'a b=c' make check | tail -5", False, True, ''),
    ('an env operand naming a digit still reaches the gate',
     'env 1=x make check | tail -5', False, True, ''),
    ('an env operand with no name still reaches the gate',
     'env =x make check | tail -5', False, True, ''),
    ('a sudo operand naming no identifier still reaches the gate',
     "sudo 'a b=c' make check | tail -5", False, True, ''),
    ('a sudo operand after a flag still reaches the gate',
     'sudo -u root 1=x make check | tail -5', False, True, ''),
    # The control: sudo runs a word starting with `=` or `/` as the command,
    # so no gate runs.
    ('a sudo operand starting with = is the command',
     'sudo =x make check | tail -5', False, False, ''),
    ('a sudo operand starting with / is the command',
     'sudo /x=y make check | tail -5', False, False, ''),
    # sudo goes back to its options after each operand (Q275): sudo 1.9.17p2
    # rejects `sudo -n A=1 --no-such-option true` as an unrecognized option.
    # After `--` it assigns nothing, so the `=` word is the program it runs.
    ('a sudo option after an operand still reaches the gate',
     'sudo A=1 -u root make check | tail -5', False, True, ''),
    ('a sudo flag after an operand still reaches the gate',
     'sudo A=1 -n make check | tail -5', False, True, ''),
    ('a sudo flag after a non-identifier operand still reaches the gate',
     'sudo 1=x -E make check | tail -5', False, True, ''),
    ('sudo options and operands interleaved still reach the gate',
     'sudo A=1 -u root B=2 -E make check | tail -5', False, True, ''),
    ('a sudo -- after an operand still reaches the gate',
     'sudo A=1 -- make check | tail -5', False, True, ''),
    ('a sudo run-nothing mode after an operand runs no gate',
     'sudo A=1 -l make check | tail -5', False, False, ''),
    ('after sudo --, an = word is the command',
     'sudo -- A=1 make check | tail -5', False, False, ''),
    ('after a later sudo --, an = word is the command',
     'sudo A=1 -- B=2 make check | tail -5', False, False, ''),
    ('env stops taking options at its first operand',
     'env A=1 -i make check | tail -5', False, False, ''),
    ('env still assigns after --', 'env -- A=1 make check | tail -5', False, True, ''),
    # A wrapper's own options come off with it, or the first one becomes the
    # command word and the gate behind it goes unread (Q222).
    ('a flag after sudo still reaches the gate',
     'sudo -n make check | tail -5', False, True, ''),
    ('a sudo flag and its separate value still reach the gate',
     'sudo -u root make check | tail -5', False, True, ''),
    ('an attached sudo value is not read as a mode letter',
     'sudo -uKarl make check | tail -5', False, True, ''),
    ('a long sudo flag and its value still reach the gate',
     'sudo --user root make check | tail -5', False, True, ''),
    # sudo takes `--login` whole, as `-i`, though it prefixes the
    # value-taking `--login-class` (Q306).
    ('sudo --login is a flag, not --login-class taking the gate',
     'sudo --login make check | tail -5', False, True, ''),
    ('a bundle ending in a value flag still reaches the gate',
     'env -iu FOO make check | tail -5', False, True, ''),
    # Options the shared table holds and this guard's own did not (Q233).
    ('sudo -r and its role still reach the gate',
     'sudo -r role make check | tail -5', False, True, ''),
    ('sudo --type and its value still reach the gate',
     'sudo --type t make check | tail -5', False, True, ''),
    ('env -a and its name still reach the gate',
     'env -a x make check | tail -5', False, True, ''),
    # getopt_long takes any unique prefix of a long option (Q253).
    ('an abbreviated long sudo flag still reaches the gate',
     'sudo --us root make check | tail -5', False, True, ''),
    ('an abbreviated long env flag still reaches the gate',
     'env --un FOO make check | tail -5', False, True, ''),
    ('an abbreviated long stdbuf flag still reaches the gate',
     'stdbuf --out L make check | tail -5', False, True, ''),
    ('env options before an assignment still reach the gate',
     'env -i A=1 make check | tail -5', False, True, ''),
    ('a lone dash to env still reaches the gate',
     'env - make check | tail -5', False, True, ''),
    # `env -S STRING` runs the words STRING splits into (Q235). macOS env,
    # driven under bash 5.3.15: `env -S 'sh -c "exit 3"'; echo $?` prints 3,
    # and a leading `-i` inside the string is read as env's own option.
    ('a gate in env -S', "env -S 'make check' | tail -5", False, True, ''),
    ('a gate in env --split-string=',
     "env --split-string='make check' | tail -5", False, True, ''),
    ('a gate in env --split-string', "env --split-string 'make check' | tail -5",
     False, True, ''),
    ('a gate in an abbreviated --split-string',
     "env --sp='make check' | tail -5", False, True, ''),
    ('a gate in an attached -S', "env -S'make check' | tail -5", False, True, ''),
    ('a gate in a bundled -S', "env -iS'make check' | tail -5", False, True, ''),
    ('a gate split out of -S with its operands after it',
     "env -S make check | tail -5", False, True, ''),
    ('an option and an assignment inside -S',
     "env -S '-i FOO=1 make check' | tail -5", False, True, ''),
    ('a gate in env -S before ;', "env -S 'make check'; git push", False, True,
     'is sequenced before'),
    # A string known only at run time stays `-S`'s value. With a stub `make`
    # exiting 2, `env -S "$X" make check | tail -5` exits 0 for X empty and
    # for X=-i alike, and macOS env expands `${X}` inside the string itself.
    ('a runtime -S string before a gate', 'env -S "$X" make check | tail -5',
     False, True, ''),
    ('an env-expanded -S string before a gate',
     "env -S '${X}' make check | tail -5", False, True, ''),
    ('a substituted -S string before a gate',
     'env -S "$(printf %s -i)" make check | tail -5', False, True, ''),
    ('a backquoted -S string before a gate',
     'env -S "`printf %s -i`" make check | tail -5', False, True, ''),
    ('a runtime --split-string before a gate',
     'env --split-string="$X" make check | tail -5', False, True, ''),
    ('env -S running no gate', "env -S 'echo hi' | tail -5", False, False, ''),
    ('an env -S string that will not split',
     "env -S \"unbalanced 'quote\" | tail -5", False, False, ''),
    ('exec -a still reaches the gate',
     'exec -a g make check | tail -5', False, True, ''),
    ('an attached stdbuf mode still reaches the gate',
     'stdbuf -oL make check | tail -5', False, True, ''),
    ('a separate stdbuf mode still reaches the gate',
     'stdbuf -o L make check | tail -5', False, True, ''),
    ('a setsid flag still reaches the gate',
     'setsid -w make check | tail -5', False, True, ''),
    ('command -p still reaches the gate',
     'command -p make check | tail -5', False, True, ''),
    # These exit with their child's status, so a pipe behind them loses the
    # gate's (Q318). Measured under bash 5.3.15: `timeout 60 false`,
    # `nice -n 5 false` and `/usr/bin/time -p false` each exit 1.
    ('a gate behind timeout', 'timeout 60 make check | tail -5', False, True, ''),
    ('a gate behind timeout and its signal',
     'timeout -s KILL 60 make check | tail -5', False, True, ''),
    ('a gate behind timeout --', 'timeout -- 60 make check | tail -5',
     False, True, ''),
    ('a gate behind nice', 'nice -n 5 make check | tail -5', False, True, ''),
    ('a gate behind the obsolete nice spelling',
     'nice -5 make check | tail -5', False, True, ''),
    ('a gate behind a path-spelled time',
     '/usr/bin/time -p make check | tail -5', False, True, ''),
    ('a gate behind a quoted time, which is the program',
     '"time" -o log make check | tail -5', False, True, ''),
    # Behind a wrapper `time` is the program, not bash's reserved word, so it
    # takes `-o FILE`: `command time -o t.out false | tail -1` exits 0 and
    # writes t.out.
    ('a gate behind command time and its output file',
     'command time -o log make check | tail -5', False, True, ''),
    ('a gate behind nice time and its output file',
     'nice time -o log make check | tail -5', False, True, ''),
    ('a gate behind ionice', 'ionice -c 3 make check | tail -5', False, True, ''),
    ('a gate behind chrt and its priority',
     'chrt -f 10 make check | tail -5', False, True, ''),
    ('a gate behind taskset and its mask',
     'taskset -c 0-3 make check | tail -5', False, True, ''),
    ('a gate behind doas', 'doas -u root make check | tail -5', False, True, ''),
    ('a gate behind caffeinate', 'caffeinate -i make check | tail -5',
     False, True, ''),
    ('a gate behind timeout before ;', 'timeout 600 make check; git push',
     False, True, 'is sequenced before'),
    ('timeout running no gate', 'timeout 5 cat log | tail -5', False, False, ''),
    ('a duration is not a gate', 'timeout make check | tail -5', False, False, ''),
    ('doas -C checks a rule and runs no gate',
     'doas -C /etc/doas.conf make check | tail -5', False, False, ''),
    ('an end-of-options marker still reaches the gate',
     'sudo -- make check | tail -5', False, True, ''),
    ('sudo -k runs the command it is given',
     'sudo -k make check | tail -5', False, True, ''),
    # The other direction: these modes run nothing, so the words behind them
    # are names, not a gate.
    ('command -v runs no gate',
     'command -v make | head -1', False, False, ''),
    ('a bundled command lookup runs no gate',
     'command -pv make | head -1', False, False, ''),
    ('sudo -l runs no gate',
     'sudo -l make check | tail -5', False, False, ''),
    ('a bundled sudo list mode runs no gate',
     'sudo -kl make check | tail -5', False, False, ''),
    ('env stops reading options at its first assignment',
     'env A=1 -i make check | tail -5', False, False, ''),
    # A `-c` call exits with its body's status, so the pipe swallows the gate's
    # (Q400). The body is never the head: read as one, the second case would
    # match `^make`.
    ('a piped -c call loses its body gate',
     "bash -c 'make check' | tail -5", False, True,
     "exit status is the filter's"),
    ('shell options are not wrapper options',
     "bash -c 'make check; echo done' | tail -5", False, False, ''),
    ('the 1.x prefix still lifts a deny',
     'PIPE_GUARD_OVERRIDE=want-the-output-only make check | tail -30',
     False, False, ''),
    # `NAME+=v` is an assignment in command position, so it arms like `NAME=v`
    # (Q174). bash 5.3.15: `SG_OVR+=x printenv SG_OVR` prints `x`.
    ('an append-spelled override lifts a deny',
     'EXIT_STATUS_GUARD_OVERRIDE+=want-the-output-only make check | tail -30',
     False, False, ''),
    # The inline row above cannot fail on its own: a guard that misreads the
    # prefix leaves it as the command head, which hides the gate and so denies
    # nothing either way. As its own statement the gate is still in plain view,
    # so only a guard that reads the append spelling keeps this from denying.
    ('an append-spelled override as its own statement',
     'EXIT_STATUS_GUARD_OVERRIDE+=scoped-to-this-call; make check | tail -5',
     False, False, ''),
    ('an empty append override still denies',
     'EXIT_STATUS_GUARD_OVERRIDE+= make check | tail -30', False, True, ''),
    # bash peels `NAME[sub]=v` and runs the command behind it, array or not,
    # but rejects `NAME[0]` as not a valid identifier and leaves NAME unset
    # -- driven on 5.3.15 (Q214). So the gate is in view and the hatch is not.
    ('a subscripted prefix still reaches the gate',
     'FOO[0]=x make check | tail -5', False, True,
     "exit status is the filter's"),
    ('a subscripted override does not lift a deny',
     'EXIT_STATUS_GUARD_OVERRIDE[0]=r make check | tail -30', False, True, ''),
    ('a subscripted prefix does not end the assignment run',
     'FOO[0]=x EXIT_STATUS_GUARD_OVERRIDE=r make check | tail -30',
     False, False, ''),
    # A `+` anywhere but directly before the `=` is part of no operator, so the
    # word is a command name and the assignment run has ended. As its own
    # statement, so the gate stays in plain view: inline, the unparsed word
    # takes the command head and hides `make check`, and the resulting silence
    # would say nothing about whether the override armed.
    ('a plus inside the name does not arm the override',
     'EXIT_STATUS+_GUARD_OVERRIDE=x; make check | tail -30', False, True, ''),
    ('empty 1.x prefix still denies',
     'PIPE_GUARD_OVERRIDE= make check | tail -30', False, True, ''),
    ('the 1.x prefix named in a commit message',
     'git commit -m "docs: PIPE_GUARD_OVERRIDE=x was the 1.x escape hatch"',
     False, False, ''),

    # --- Non-gate commands piped into filters --------------------------------
    ('git log', 'git log --oneline | head -5', False, False, ''),
    ('git diff', 'git diff origin/main | head -40', False, False, ''),
    ('gh pr list', 'gh pr list | head -20', False, False, ''),
    ('cat a log', 'cat tmp/check.log | tail -30', False, False, ''),
    ('kubectl get', 'kubectl get pods -n app | grep Running', False, False, ''),
    ('make help is informational', 'make help | grep check', False, False, ''),
    ('make -n prints, not runs', 'make -n check | head', False, False, ''),
    ('bare npm run lists scripts', 'npm run | head -20', False, False, ''),
    ('ls', 'ls -la | head', False, False, ''),
    ('ps piped', 'ps aux | grep python', False, False, ''),

    # --- gh api: the method decides, not the subcommand (Q312) ---------------
    # A request is a GET unless `-X`/`--method` names another method, or, with
    # no method named, a field or `--input` switches it to POST. An explicit
    # GET sends fields as a query string, graphql included. Measured on gh
    # 2.101.0 with --verbose, which also showed the method is upper-cased.
    ('gh api GET piped', 'gh api repos/o/r/commits/abc/check-runs | jq .',
     False, False, ''),
    ('gh api paginated GET', 'gh api --paginate repos/o/r/pulls | jq length',
     False, False, ''),
    ('gh api -X GET with fields', 'gh api -X GET search/issues -f q=x | jq .',
     False, False, ''),
    ('gh api -XGET attached', 'gh api -XGET search/issues -f q=x | jq .',
     False, False, ''),
    ('gh api -X=GET', 'gh api -X=GET -f q=x search/issues | jq .',
     False, False, ''),
    ('gh api --method=get, lower case',
     'gh api --method=get search/issues -F q=x | jq .', False, False, ''),
    ('gh api graphql sent as GET',
     "gh api graphql -X GET -f query='{viewer{login}}' | jq .",
     False, False, ''),
    ('gh api header value is not a field',
     "gh api -H 'Accept: application/vnd.github.raw' repos/o/r/contents/x"
     " | head", False, False, ''),
    ('gh api --method=PATCH piped',
     'gh api --method=PATCH repos/o/r/pulls/1 -f state=closed | jq .',
     False, True, '--jq'),
    ('gh api -XPATCH piped', 'gh api -XPATCH repos/o/r/pulls/1 | jq .',
     False, True, '--jq'),
    ('gh api -X PATCH piped', 'gh api -X PATCH repos/o/r/pulls/1 | jq .',
     False, True, '--jq'),
    ('gh api -X delete, lower case',
     'gh api -X delete repos/o/r/git/refs/heads/b | cat', False, True, ''),
    ('gh api -iXPOST clustered', 'gh api -iXPOST repos/o/r/issues | head',
     False, True, ''),
    ('gh api -f implies POST', 'gh api repos/o/r/issues -f title=x | jq .',
     False, True, '--jq'),
    ('gh api -ftitle attached', 'gh api repos/o/r/issues -ftitle=x | jq .',
     False, True, ''),
    ('gh api --raw-field implies POST',
     'gh api repos/o/r/issues --raw-field title=x | jq .', False, True, ''),
    ('gh api --field= implies POST',
     'gh api repos/o/r/issues --field=title=x | jq .', False, True, ''),
    ('gh api -F implies POST', 'gh api repos/o/r/issues -F n=1 | jq .',
     False, True, ''),
    ('gh api --input - implies POST',
     'gh api repos/o/r/issues --input - < body.json | jq .', False, True, ''),
    ('gh api graphql posts a query too',
     "gh api graphql -f query='{viewer{login}}' | jq .", False, True, '--jq'),
    ('gh api write backgrounded behind an echo',
     'gh api -X POST repos/o/r/dispatches --input x.json > l 2>&1; echo done',
     True, True, ''),
    # The same writes are mutators, so a gate sequenced before one with `;`
    # still publishes on a failure (Q313). A GraphQL call writes only when its
    # query is a mutation: a read query after a check has nothing to gate.
    ('a gate before a gh api merge',
     'make check; gh api -X PUT repos/o/r/pulls/1/merge', False, True,
     'is sequenced before'),
    ('a gate before a gh api --method=DELETE',
     'make check; gh api --method=DELETE repos/o/r/git/refs/heads/b', False,
     True, 'is sequenced before'),
    ('a gate before a gh api dispatch by field',
     'make check; gh api repos/o/r/dispatches -f event_type=go', False, True,
     'is sequenced before'),
    ('a gate before a gh api --input',
     'make check; gh api repos/o/r/git/refs --input ref.json', False, True,
     'is sequenced before'),
    ('a gate before a GraphQL mutation',
     "make check; gh api graphql -f query='mutation { closePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'",
     False, True, 'is sequenced before'),
    ('a gate before an attached GraphQL mutation',
     "make check; gh api graphql -fquery='mutation{x}'", False, True,
     'is sequenced before'),
    ('a gate before a gh api GET', 'make check; gh api repos/o/r/pulls/1',
     False, False, ''),
    ('a gate before a paginated gh api GET',
     'make check; gh api --paginate repos/o/r/pulls', False, False, ''),
    ('a gate before a gh api GET with fields',
     'make check; gh api -X GET search/issues -f q=x', False, False, ''),
    ('a gate before a GraphQL read',
     "make check; gh api graphql -f query='{viewer{login}}'", False, False, ''),
    ('a gate before a named GraphQL read',
     "make check; gh api graphql -f query='query { viewer { login } }'",
     False, False, ''),
    # `POST /markdown` renders and stores nothing.
    ('a gate before a markdown render',
     'make check; gh api -X POST /markdown -f mode=gfm -f text=x', False,
     False, ''),
    ('a gate before a fielded markdown render',
     'make check; gh api markdown -f text=x', False, False, ''),
    # The endpoint is read only ahead of the first field flag, so the same
    # words inside a field's value do not switch the write off.
    ('a gate before a comment naming markdown',
     "make check; gh api repos/o/r/issues/1/comments -f body='fix the markdown lint'",
     False, True, 'is sequenced before'),
    ('a gate before a contents PUT naming markdown',
     "make check; gh api -X PUT repos/o/r/contents/x.md -f message='docs: markdown tweaks'",
     False, True, 'is sequenced before'),
    ('a gate before a comment naming graphql',
     "make check; gh api repos/o/r/issues/1/comments -f body='about graphql docs'",
     False, True, 'is sequenced before'),
    ('a gate gating a gh api merge',
     'make check && gh api -X PUT repos/o/r/pulls/1/merge', False, False, ''),

    # --- Capability probes, not gate runs ------------------------------------
    # A --version/--help invocation prints and exits, so there is no result for
    # the pipe to swallow. Every registered gate is covered, not just the one
    # instance that gets reported.
    ('shellcheck --version piped', 'shellcheck --version | grep 0.11',
     False, False, ''),
    ('shellcheck -V piped', 'shellcheck -V | head -1', False, False, ''),
    ('make --version piped', 'make --version | head -1', False, False, ''),
    ('golangci-lint --version piped', 'golangci-lint --version | cat',
     False, False, ''),
    ('go test --help piped', 'go test --help | head', False, False, ''),
    ('go vet -h piped', 'go vet -h | head', False, False, ''),
    ('git pull --help piped', 'git pull --help | head', False, False, ''),
    ('pytest --help piped', 'pytest --help | head', False, False, ''),
    ('cargo build --help piped', 'cargo build --help | head', False, False, ''),
    ('scripts gate --help piped', 'scripts/ci/check-tools.sh --help | head',
     False, False, ''),
    ('./scripts gate -h piped', './scripts/ci/check-tools.sh -h | head',
     False, False, ''),
    ('backgrounded probe ending in echo',
     'shellcheck --version > tmp/v.log 2>&1; echo "EXIT=$?"', True, False, ''),

    # The catch the guard exists for, kept beside the exemption: the same tools
    # doing real work still deny.
    ('shellcheck on a script still denies', 'shellcheck scripts/x.sh | tail',
     False, True, ''),
    ('go test -v is verbose, not a version probe', 'go test -v ./... | tail -20',
     False, True, ''),
    # `-v` is --version to make and verbose to `go test`. Exempting it would
    # exempt the case above, so the short form stays denied.
    ('make -v stays denied', 'make -v | head -1', False, True, ''),
    # A probe flag inside a quoted argument is one word, not a flag: matching
    # parsed words rather than the joined head is what keeps these gates.
    ('commit message naming --version still denies',
     'git commit -m "chore: bump --version output" | tee tmp/c.log',
     False, True, ''),
    ('backgrounded commit naming --help still denies',
     'git commit -m "docs: --help text" > tmp/c.log 2>&1; echo "EXIT=$?"',
     True, True, ''),
    # A probe word is read by its role (Q366). Right after an option it is that
    # option's value, and git commits each of these.
    ('a probe flag as a message still denies', 'git commit -m --help | tail',
     False, True, 'piped'),
    ('a short probe flag as a message', 'git commit -m -h | tail', False, True,
     'piped'),
    ('a probe flag as a long option value',
     'git commit --message --help | tail', False, True, 'piped'),
    ('a probe flag as a message, sequenced',
     'git commit -m --version; git push', False, True, 'is sequenced before'),
    # `version` probes only as the subcommand; as an operand it is a name.
    ('version as a message, sequenced', 'git commit -m version; git push',
     False, True, 'is sequenced before'),
    ('a branch called version', 'git checkout version | tail', False, True,
     'piped'),
    ('version as the subcommand is a probe', 'make version | head', False,
     False, ''),
    ('a probe flag after an option that carries its value',
     'git commit --message=x --help | tail', False, False, ''),
    ('a probe flag after an option value', 'go test -run TestX --help | head',
     False, False, ''),
    # git's completion helper prints the option list and exits only as the
    # subcommand's sole argument; anywhere else git rejects it or runs (Q350).
    ('git checkout completion helper piped',
     'git checkout --git-completion-helper-all | tr " " "\\n"', False, False, ''),
    ('git switch completion helper piped',
     'git switch --git-completion-helper-all | tr " " "\\n"', False, False, ''),
    ('git checkout completion helper sequenced before a commit',
     'git checkout --git-completion-helper-all; git commit -m x', False, False, ''),
    ('git push completion helper piped',
     'git push --git-completion-helper | tr " " "\\n"', False, False, ''),
    ('git checkout of a branch piped still denies', 'git checkout main | tr " " "\\n"',
     False, True, 'piped'),
    ('git checkout with a branch beside the helper still denies',
     'git checkout b --git-completion-helper-all | tr " " "\\n"', False, True, 'piped'),
    ('completion helper as a commit message still denies',
     'git commit -m --git-completion-helper; git push', False, True,
     'is sequenced before'),
    ('make check piped beside a completion helper still denies',
     'git checkout --git-completion-helper-all; make check | tail', False, True, 'piped'),

    # --- git's global options ahead of the subcommand (Q368) -----------------
    # git 2.55.0 takes `--git-dir`, `--work-tree`, `--namespace` and
    # `--config-env` with the value as the next word or after `=`.
    ('git -C before a commit', 'git -C . commit -m x | tail', False, True,
     "exit status is the filter's"),
    ('git -c before a commit', 'git -c user.name=x commit -m y | tail',
     False, True, ''),
    ('git --no-pager before a pull', 'git --no-pager pull | tail', False, True, ''),
    ('git -C before a push', 'git -C sub push | tail', False, True, ''),
    ('git -P before a commit', 'git -P commit -m x | tail', False, True, ''),
    ('git --git-dir= before a commit', 'git --git-dir=.git commit -m x | tail',
     False, True, ''),
    ('git --git-dir and --work-tree as separate words',
     'git --git-dir .git --work-tree . commit -m x | tail', False, True, ''),
    # In git(1) since 2.42 and missing from the usage line.
    ('git --attr-source= before a commit',
     'git --attr-source=HEAD commit -m x | tail', False, True, ''),
    ('git --attr-source as a separate word',
     'git --attr-source HEAD commit -m x | tail', False, True, ''),
    ('git -C before a sequenced push', 'make check; git -C . push',
     False, True, 'is sequenced before'),
    ('git -C before a read', 'git -C . log | tail', False, False, ''),
    ('git -C before a stash list', 'git -C . stash list | tail',
     False, False, ''),
    ('a -C value named for a gate', 'git -C commit log | tail', False, False, ''),
    ('a -c value naming a gate', 'git -c commit.gpgsign=false log | tail',
     False, False, ''),
    ('a global option that runs no subcommand', 'git --html-path | cat',
     False, False, ''),
    # git 2.55.0 prints the option list and exits 0 for this one too.
    ('git -C before a completion helper',
     'git -C . checkout --git-completion-helper-all | tr " " "\\n"',
     False, False, ''),
    ('git -C before a restore',
     'make check > log 2>&1; rc=$?; git -C . reset --hard; '
     '[ "$rc" -ne 0 ] || exit 1', False, False, ''),

    # --- A backgrounded gate whose status the last statement drops -----------
    ('the canonical lost background status',
     'make check > tmp/check.log 2>&1; echo "EXIT=$?"', True, True,
     'task notification reports success'),
    ('background gate then an unrelated last statement',
     'make check > tmp/check.log 2>&1; grep -c FAILED tmp/check.log', True, True, ''),
    ('background scripts gate',
     'bash scripts/docs/lint-backlog.sh > tmp/l.log 2>&1; echo "EXIT=$?"',
     True, True, ''),
    ('background git push',
     'git push -u origin HEAD > tmp/p.log 2>&1; echo "EXIT=$?"', True, True, ''),
    ('leading segment before the gate',
     'mkdir -p tmp; make check > tmp/c.log 2>&1; echo "EXIT=$?"', True, True, ''),
    # `||` swallows the failure it was written to report.
    ('|| fallback swallows it',
     'make check > tmp/c.log 2>&1 || echo "gate failed"', True, True, ''),
    # `&` is the other spelling, and loses the status even in the foreground.
    ('trailing & forks, foreground call', 'make check > tmp/c.log 2>&1 &',
     False, True, ''),
    ('backgrounded subshell ending in echo',
     '(make check > tmp/c.log 2>&1; echo "EXIT=$?")', True, True, ''),
    # `pipefail` is a pipe mitigation; it does not re-raise a status the last
    # statement already discarded.
    ('pipefail does not mitigate this',
     'set -o pipefail; make check > tmp/c.log 2>&1; echo "EXIT=$?"', True, True, ''),

    # --- Backgrounded forms that keep the status -----------------------------
    ('the documented fix re-raises it',
     'make check > tmp/check.log 2>&1; rc=$?; echo "EXIT=$rc"; exit $rc',
     True, False, ''),
    ('gate is the last statement', 'make check > tmp/check.log 2>&1',
     True, False, ''),
    ('&& chain ending in the gate',
     'mkdir -p tmp && make check > tmp/check.log 2>&1', True, False, ''),
    ('&& chain starting with the gate',
     'make check > tmp/c.log 2>&1 && echo "clean"', True, False, ''),
    # An explicit `exit 0` is a deliberate discard, and the escape hatch for a
    # background call whose status genuinely does not matter.
    ('explicit exit 0 is deliberate',
     'make check > tmp/c.log 2>&1; echo "EXIT=$?"; exit 0', True, False, ''),
    # The SAME command in the foreground is the documented correct form: the
    # echo prints the real status where it can be read.
    ('foreground redirect-then-echo is correct',
     'make check > tmp/check.log 2>&1; echo "EXIT=$?"', False, False, ''),
    ('background non-gate loses nothing worth denying',
     'gh run list > tmp/r.log 2>&1; echo "EXIT=$?"', True, False, ''),
    ('background watcher script by absolute path',
     'bash /Users/x/.claude/plugins/pr-sentinel/watch.sh 1288', True, False, ''),
    ('background echo naming the bug form',
     'echo "never background: make check; echo EXIT=$?"', True, False, ''),
    ('background grep for the pattern',
     'grep -rn "make check" docs/ > tmp/o.log 2>&1; echo "EXIT=$?"',
     True, False, ''),
    # Measured 2026-09-06 on 2.0.1, backgrounded: denied with "`make check`
    # runs in the background, but this call's exit status is its LAST
    # statement's -- an echo exits 0 whatever the gate did". The `|` inside
    # `$((rc|rc2))` had tokenized as a pipe, so the `exit` re-raising both
    # statuses read as a pipeline ending in `rc2`.
    ('exit re-raising two statuses through an arithmetic expansion',
     'cd /repo; S=/scratch; make check > $S/check1.log 2>&1; rc=$?; '
     'echo "EXIT=$rc" >> $S/check1.log; '
     'make queue MERGED=true > $S/queue1.log 2>&1; rc2=$?; '
     'echo "EXIT=$rc2" >> $S/queue1.log; exit $((rc|rc2))', True, False, ''),
    # The trigger was the unquoted `$((`, not the `|`: `$((rc+rc2))` denied too.
    ('exit summing two statuses through an arithmetic expansion',
     'make check > tmp/c.log 2>&1; rc=$?; make lint > tmp/l.log 2>&1; rc2=$?; '
     'exit $((rc+rc2))', True, False, ''),
    # The mask reaches only the `$((` spelling, and only the shlex input.
    ('a pipe outside the arithmetic is still a pipe',
     'make check | tail -5; exit $((rc|rc2))', False, True,
     "exit status is the filter's"),
    ('a spaced $( (…) ) is a substitution around a subshell, not arithmetic',
     'out=$( (make check | tail -1) )', False, True,
     "exit status is the filter's"),
    ('PIPESTATUS read inside arithmetic is still a read',
     'make check | tail; exit $((${PIPESTATUS[0]}|0))', False, True,
     'reads $PIPESTATUS to recover'),
    # Q339: the mask's end was found by counting every paren, so the quoted
    # `(` in the substitution left one open and the mask ran to end-of-string,
    # taking the gated pipeline with it.
    ('a quoted paren in a substitution inside arithmetic ends nothing',
     'echo $(( $(echo "(" | wc -c) )) ; make check | tail', False, True,
     "exit status is the filter's"),
    ('the same, in a double-quoted substitution',
     'echo "$(echo "$(( $(echo "(" | wc -c) ))" ; make check | tail)"',
     False, True, "exit status is the filter's"),
    # Q361: one `$((` deeper, the parser's own step over the inner `$((`
    # counted the quoted `(` and found no close.
    ('a quoted paren one arithmetic deeper ends nothing either',
     'echo $(( $(( $(echo "(" | wc -c) )) + 1 )) ; make check | tail',
     False, True, "exit status is the filter's"),
    # Q338: a `$((` whose first close is a single `)` is `$( (`, a substitution
    # around a subshell, and bash runs the commands in it.
    ('a $(( closed by one paren is a substitution',
     'echo $((echo x) ; make check | tail)', False, True,
     "exit status is the filter's"),
    ('the same, assigned',
     'x=$((echo x) ; make check | tail)', False, True,
     "exit status is the filter's"),
    ('the same, in nested double quotes',
     'echo "$(echo "$((echo x) ; make check | tail)")"', False, True,
     "exit status is the filter's"),
    # Q375: in double quotes bash reads ` # ))` as a comment, so the `$((` does
    # not close there and runs as `$( (`. A `#` glued to a word is text.
    ('a comment in quoted arithmetic makes it a substitution',
     'echo "$(( 1 # ))\n) ; make check | tail)"', False, True,
     "exit status is the filter's"),
    ('the same, with the paren the comment hides',
     'echo "$(( 1 # (\n) ; make check | tail ))"', False, True,
     "exit status is the filter's"),
    ('the same, in a ${…}',
     'echo ${x:-$(( 1 # ))\n) ; make check | tail)}', False, True,
     "exit status is the filter's"),
    ('the same, in a heredoc body',
     'cat <<EOF\n$(( 1 # ))\n) ; make check | tail)\nEOF', False, True,
     "exit status is the filter's"),
    ('the same, in double quotes inside a "${…}"',
     'echo "${x:-"$(( 1 # ))\n) ; make check | tail)"}"', False, True,
     "exit status is the filter's"),
    ('a hash glued to a word keeps it arithmetic',
     'echo "$(( 1# ))\n) ; make check | tail)"', False, False, ''),
    # Q362: a `$((` body expands, so a substitution in one runs, and a quote
    # there is text.
    ('a gate piped in a substitution in arithmetic',
     'echo $(( $(make check | tail -1 | wc -c) ))', False, True,
     "exit status is the filter's"),
    ('the same, in double quotes',
     'echo "$(( $(make check | tail -1 | wc -c) ))"', False, True,
     "exit status is the filter's"),
    ('the same, in single quotes inside the arithmetic',
     "echo $(( '$(make check | tail -1 | wc -c)' ))", False, True,
     "exit status is the filter's"),
    ('the same, assigned',
     'x=$(( $(make check | tail -1 | wc -c) + 1 ))', False, True,
     "exit status is the filter's"),
    ('an escaped substitution in arithmetic runs nothing',
     'echo $(( \\$(make check | tail -1 | wc -c) ))', False, False, ''),

    # --- A gate sequenced before a state change with `;` ---------------------
    ('check then push', 'make check; git push', False, True,
     'runs the second whatever the first returned'),
    ('test then publish', 'npm test; npm publish', False, True, ''),
    ('add then commit', 'git add .; git commit -m "wip"', False, True, ''),
    ('plan then apply', 'terraform plan; terraform apply -auto-approve',
     False, True, ''),
    ('gate then an intervening command then a mutator',
     'make check; echo done; git push', False, True, ''),
    ('&& is the correct form', 'make check && git push', False, False, ''),
    # A continuation joins one logical line, so this is the `&&` form above
    # written across two lines -- it must read as `&&`, not as a sequence (#8).
    ('&& across a line continuation',
     'make check \\\n  && git push', False, False, ''),
    ('&& across a continuation, indented and repeated',
     'make check \\\n  && git add . \\\n  && git commit -m x',
     False, False, ''),
    # The other direction: a bare newline really does run the second command
    # whatever the first returned, so the boundary itself has to keep denying.
    ('a bare newline before a mutator is still a sequence',
     'make check\ngit push', False, True, 'is sequenced before'),
    # Claude Code wraps the call in `&& eval '<cmd>' &&`, where bash ignores
    # errexit, so a leading `set -e` guards nothing and the deny stands.
    ('set -e does not make a newline sequence safe',
     'set -e\ngit add a.py\ngit commit -m x -- a.py', False, True,
     '`set -e` does not stop it'),
    ('set -euo pipefail does not make a `;` sequence safe',
     'set -euo pipefail; make check; git push', False, True,
     '`set -e` does not stop it'),
    ('set -o errexit does not make a sequence safe',
     'set -o errexit\nmake check\ngit push', False, True,
     '`set -e` does not stop it'),
    # Measured 2026-09-06 on 2.0.1: denied with "`git commit -q -F -` is
    # sequenced before `git commit -q -m docs(queue): complete Q131` with
    # `;`" -- and the command holds no `;`. The separator is the newline
    # after the heredoc line, which really does run the second commit whatever
    # the first returned, so the deny stands and the reason names the newline.
    ('heredoc commit, a newline, then a second commit',
     'git reset -q -- docs/queue/Q131.md && echo "=== staged" && '
     "git diff --cached --stat && git commit -q -F - <<'MSG'\n"
     'fix(bash,hook): one\nMSG\n'
     'echo "commit1: $(git log --oneline -1)" && git add -u docs/queue/Q131.md '
     '&& git diff --cached --stat && git commit -q -m "docs(queue): complete '
     'Q131" && echo done', False, True, 'with a newline'),
    # The rewrite that reason hands over: the `&&` on the line carrying `<<`,
    # ahead of the body. Bash reads the body after the whole line.
    ('heredoc commit joined with && on the << line',
     "git commit -q -F - <<'MSG' && git add -u docs/queue/Q131.md && "
     'git commit -q -m "docs(queue): complete Q131"\nfix(bash,hook): one\nMSG',
     False, False, ''),
    ('&& then a trailing mutator is still gated',
     'make check && git add . && git commit -m x', False, False, ''),
    ('two gates, no state change', 'make lint; make test', False, False, ''),
    ('mutator first, gate second', 'git push; make check', False, False, ''),
    ('non-gate before a mutator', 'echo hi; git push', False, False, ''),
    # Inside a subshell the sequence is that subshell's own business.
    ('sequence nested in a subshell', '(make check; git push)', False, False, ''),
    # But a subshell is a statement whose status is its last command's, so a
    # gate there is sequenced as plainly as one in a `{ …; }` group (Q277).
    ('a brace group before ;', '{ make check; }; git push', False, True,
     'is sequenced before'),
    ('a subshell before ;', '(make check); git push', False, True,
     'is sequenced before'),
    ('a spaced subshell before ;', '( make check ); git push', False, True,
     'is sequenced before'),
    ('a subshell ending in the gate before ;', '(cd x && make check); git push',
     False, True, 'is sequenced before'),
    ('a subshell nested to the top before ;', '( (make check) ); git push',
     False, True, 'is sequenced before'),
    ('a captured substitution before ;', 'x=$(make check); git push',
     False, True, 'is sequenced before'),
    ('a mutator in a subshell after ;', 'make check; (git push)', False, True,
     'is sequenced before'),
    ('a subshell whose last command is not the gate',
     '(make check || true); git push', False, False, ''),
    ('a gate in an inner subshell that does not end the outer one',
     '( (make check); true ); git push', False, False, ''),
    ('a subshell joined with &&', '(make check) && git push', False, False, ''),
    ('a subshell test of a captured status',
     'make check > log; rc=$?; ( [ "$rc" -eq 0 ] && git push )', False, False, ''),

    # --- A `;` that closes a condition or a branch (Q281) ---------------------
    # `then` and `do` consume the condition's status, so the `;` before them
    # sequences nothing. Denied on 2.2.0 with "`git merge --no-edit -q $sha` is
    # sequenced before `git merge --abort`" in a reviewer's trial-merge loop.
    ('a trial merge tested by if, aborted in else',
     'for sha in a b; do if git merge --no-edit -q "$sha" >> m.log 2>&1; then '
     'echo "$sha OK"; else echo CONFLICT; git merge --abort; fi; done',
     False, False, ''),
    ('a gate tested by if', 'if make check; then git push; fi', False, False, ''),
    ('a gate tested by if, across lines', 'if make check\nthen\n  git push\nfi',
     False, False, ''),
    ('a negated gate that exits', 'if ! make check; then exit 1; fi; git push',
     False, False, ''),
    ('a gate whose else exits', 'if make check; then :; else exit 1; fi; git push',
     False, False, ''),
    ('a gate tested by elif', 'if x; then :; elif make check; then git push; fi',
     False, False, ''),
    ('a gate tested by while', 'while make check; do git push; break; done',
     False, False, ''),
    ('a gate retried by until', 'until make check; do sleep 5; done; git push',
     False, False, ''),
    ('a gate retried by while !', 'while ! make check; do sleep 5; done; git push',
     False, False, ''),
    ('a gate in a group tested by if', 'if { make check; }; then git push; fi',
     False, False, ''),
    ('a gate ending a then, a mutator in its else',
     'if x; then make check; else git merge --abort; fi', False, False, ''),
    # The failure path falls through the closer with status 0, or the else
    # branch's, so whatever follows `fi` or `done` runs on a failed check.
    ('a gate tested by if with no failure branch, then ;',
     'if make check; then :; fi; git push', False, True, 'is sequenced before'),
    ('a gate tested by if whose else does not exit',
     'if make check; then echo ok; else echo bad; fi; git push', False, True,
     'is sequenced before'),
    ('an exit joined with && does not always exit',
     'if make check; then :; else x && exit 1; fi; git push', False, True,
     'is sequenced before'),
    ('a gate tested by elif with no failure branch',
     'if x; then :; elif make check; then :; fi; git push', False, True,
     'is sequenced before'),
    ('a while that ends on the gate failing',
     'while make check; do :; done; git push', False, True, 'is sequenced before'),
    ('a gate ending a then branch, then ;',
     'if x; then make check; fi; git push', False, True, 'is sequenced before'),
    ('an if in a subshell, then ;', '(if make check; then :; fi); git push',
     False, True, 'is sequenced before'),
    ('a gate sequenced inside a condition list',
     'if make check; git push; then :; fi', False, True, 'is sequenced before'),
    ('a gate ending a for body, then ;', 'for x in a; do make check; done; git push',
     False, True, 'is sequenced before'),

    # --- A gate inside a process substitution (Q277) --------------------------
    # The command around `<(…)` reads a file name, so a failed body is never
    # seen: under bash 5.3.15, `tail <(false); echo $?` prints 0.
    ('a gate in <(…)', 'tail <(make check)', False, True, 'process substitution'),
    ('a gate in <(…) before ;', 'cat <(make check); git push', False, True,
     'process substitution'),
    ('a gate in <(…) beside an operand', 'diff <(make check) x', False, True,
     'process substitution'),
    ('a gate in <(…) piped on', 'cat <(make check)|tail', False, True,
     'process substitution'),
    ('a gate feeding a loop', 'while read l; do :; done < <(make check)',
     False, True, 'process substitution'),
    ('a gate in a nested <(…)', 'cat <(cat <(make check))', False, True,
     'process substitution'),
    ('a gate in <(…) inside $(…)', 'x=$(cat <(make check))', False, True,
     'process substitution'),
    ('a gate in >(…)', 'echo hi > >(make check)', False, True,
     'process substitution'),
    ('a comparison of two reads', 'diff <(git show a:f) <(git show b:f)',
     False, False, ''),
    ('a comparison of two sorts', 'diff <(sort a) <(sort b)', False, False, ''),
    ('a gate teeing its own output', 'make check > >(tee log)', False, False, ''),
    ('a gate filtering its own stderr', 'make check 2> >(grep x >&2)',
     False, False, ''),
    ('a gate collected with wait $!', 'cat <(make check); wait $!',
     False, False, ''),
    ('a body that prints the status', 'cat <(make check; echo "EXIT=$?")',
     False, False, ''),
    ('a quoted <(…) is text', 'echo "<(make check)"', False, False, ''),
    ('the override reaches a process substitution',
     'EXIT_STATUS_GUARD_OVERRIDE=why tail <(make check)', False, False, ''),

    # --- A gate's $(…) as an operand of a command (Q291) ----------------------
    # Only a command of assignments alone returns a substitution's status, and
    # only the last one's. Under bash 5.3.15: `x=$(false)` and
    # `x=$(true) y=$(false)` exit 1, while `echo "$(false)"`, `export
    # x=$(false)`, `x=$(false) true`, `x=$(false) y=$(true)` and `$(false) true`
    # exit 0. `[ "$(false)" ]` exits 1 only because the output is empty.
    ('a gate echoed', 'echo "$(make check)"', False, True, 'command substitution'),
    ('a gate printed', 'printf %s "$(make check)"', False, True,
     'command substitution'),
    ('a gate echoed unquoted', 'echo $(make check)', False, True,
     'command substitution'),
    ('a gate echoed in backticks', 'echo `make check`', False, True,
     'command substitution'),
    ('a gate in a local', 'local x=$(make check)', False, True,
     'command substitution'),
    ('a gate in an export', 'export x=$(make check)', False, True,
     'command substitution'),
    ('a gate assigned for a command', 'x=$(make check) cmd', False, True,
     'command substitution'),
    ('a gate assigned before another substitution',
     'x=$(make check) y=$(date)', False, True, 'command substitution'),
    ('a gate as a command prefix', '$(make check) go test ./...', False, True,
     'command substitution'),
    ('a gate tested by [', '[ -n "$(make check)" ]', False, True,
     'command substitution'),
    ('a gate after cd, echoed', 'echo "$(cd x && make check)"', False, True,
     'command substitution'),
    # With pipefail on, the body's pipe carries the failure to the substitution,
    # and echo then discards it (Q259 made this shape silent).
    ('a piped gate echoed under pipefail',
     'set -o pipefail; echo "$(make check | tail)"', False, True,
     'command substitution'),
    ('a gate assigned alone', 'x=$(make check)', False, False, ''),
    ('a gate assigned last', 'y=$(date) x=$(make check)', False, False, ''),
    ('a gate captured, then echoed', 'out=$(make check); echo "$out"',
     False, False, ''),
    ('a gate assigned in quotes', 'x="$(make check)"', False, False, ''),
    # `a=($(false))`, `a+=($(false))` and `a=(x $(false) y)` exit 1 too.
    ('a gate in an array assignment', 'arr=($(make check))', False, False, ''),
    ('a gate appended to an array', 'arr+=($(make check))', False, False, ''),
    ('a gate among array elements', 'arr=(x $(make check) y)', False, False, ''),
    ('a gate in an array assigned for a command',
     'arr=($(make check)) cmd', False, True, 'command substitution'),
    # A quoted `)` is an element, not the close: `arr=(")" $(false))` and
    # `arr=(\) $(false))` exit 1 (Q343).
    ('a gate after a quoted paren in an array',
     'arr=(")" $(make check))', False, False, ''),
    ('a gate after a single-quoted paren in an array',
     "arr=(')' $(make check))", False, False, ''),
    ('a gate after an escaped paren in an array',
     'arr=(\\) $(make check))', False, False, ''),
    ('a gate after a quoted paren in an array assigned for a command',
     'arr=(")" $(make check)) cmd', False, True, 'command substitution'),
    ('a gate piped after an array holding a quoted paren',
     'arr=(")"); make check | tail', False, True, 'piped'),
    # `x= "("` assigns x empty and runs `(` as a command, so no array opens.
    ('a quoted paren after an empty assignment opens no array',
     'x= "(" $(make check) ")"', False, True, 'command substitution'),
    ('a non-gate echoed', 'echo "$(git log -1)"', False, False, ''),
    ('a gate whose failure is discarded inside',
     'echo "$(make check || true)"', False, False, ''),
    ('a body that echoes the status', 'echo "$(make check; echo $?)"',
     False, False, ''),
    ('a quoted substitution is text', "echo '$(make check)'", False, False, ''),
    ('the override reaches an echoed gate',
     'EXIT_STATUS_GUARD_OVERRIDE=why echo "$(make check)"', False, False, ''),
    ('sequence named in a commit message',
     'git commit -m "docs: never write make check; git push"', False, False, ''),

    # --- The capture-and-restore rewrite the deny itself recommends ----------
    # SEQUENCED_REASON hands over `cmd > log; rc=$?; restore; [ "$rc" -ne 0 ]
    # || exit 1` for a gate whose failure is the assertion. Where the restore is
    # itself a registry mutator the guard used to deny its own suggestion, so a
    # session copying it verbatim was denied a second time (Q106).
    ('the recommended restore form with git reset',
     'make check > tmp/c.log 2>&1; rc=$?; git reset --hard; [ "$rc" -ne 0 ] || exit 1',
     False, False, ''),
    ('the recommended restore form with kubectl delete',
     'make check > tmp/c.log 2>&1; rc=$?; kubectl delete -f f.yaml; '
     '[ "$rc" -ne 0 ] || exit 1', False, False, ''),
    # Save the fix as a patch, revert it, prove the test fails, re-apply. The
    # gate ends an `&&` list here, which is beside the point: the deny this
    # reproduces was `git apply` missing from `restores`.
    ('the recommended restore form with git apply',
     'S=/tmp/s; git diff scripts/hook.py > "$S/hook.patch" && git checkout '
     'scripts/hook.py && python3 -m unittest tests.test_stop_hook > "$S/st0.log" '
     '2>&1; rc=$?; git apply "$S/hook.patch" && git diff --stat; '
     'grep -E \'^(FAIL|ERROR):\' "$S/st0.log"; [ "$rc" -ne 0 ] || exit 1',
     False, False, ''),
    ('a restore whose capture is read by an echo',
     'make check > tmp/c.log 2>&1; rc=$?; helm uninstall rel; echo "EXIT=$rc"',
     False, False, ''),
    # shlex removes the quoting, so the defensive spelling is the same capture.
    ('a quoted capture is the same capture',
     'make check > tmp/c.log 2>&1; rc="$?"; git reset --hard; echo "EXIT=$rc"',
     False, False, ''),
    # A two-step teardown. Most restores are gates too, so the second step is
    # what regresses if a skipped restore is allowed to become the new gate:
    # the capture search would restart after it and find nothing.
    ('a teardown of more than one step',
     'make check > tmp/c.log 2>&1; rc=$?; git reset --hard; '
     'kubectl delete -f x.yaml; [ "$rc" -ne 0 ] || exit 1', False, False, ''),

    # The other direction, one condition dropped at a time. Each of the three
    # is load-bearing on its own, which is what keeps the exemption from
    # widening into "a sequence with an assignment in it".
    ('a restore with no capture at all',
     'make check; git reset --hard', False, True, 'is sequenced before'),
    ('a capture the restore is not followed by a read of',
     'make check > tmp/c.log 2>&1; rc=$?; git reset --hard', False, True, ''),
    ('a recheck with no capture to read',
     'make check > tmp/c.log 2>&1; git reset --hard; [ "$rc" -ne 0 ] || exit 1',
     False, True, ''),
    # The screen that matters most: capturing a status does not make a publish
    # conditional on it, so the same shape around `git push` still denies.
    ('a publish in the capture form is not a restore',
     'make check > tmp/c.log 2>&1; rc=$?; git push; [ "$rc" -ne 0 ] || exit 1',
     False, True, 'git push'),
    ('a publish after a legitimate restore still denies',
     'make check > tmp/c.log 2>&1; rc=$?; git reset --hard; git push; '
     '[ "$rc" -ne 0 ] || exit 1', False, True,
     '`make check` is sequenced before `git push`'),
    # An inline assignment sets a variable for one command and leaves nothing
    # for a later segment to read, so it is not a capture.
    # A capture inside a subshell dies with it, so `$rc` outside is empty and
    # the recheck it appears to feed tests nothing.
    ('a capture inside a subshell escapes nothing',
     'make check; (rc=$?); git reset --hard; echo "EXIT=$rc"', False, True, ''),
    ('an inline assignment is not a capture',
     'make check > tmp/c.log 2>&1; rc=$? git reset --hard; [ "$rc" -ne 0 ] || exit 1',
     False, True, ''),
    # A restore is a mutator first: the screens still run, so a read of the
    # same subcommand is neither.
    ('kubectl rollout undo is a restore, not a free pass',
     'make check; kubectl rollout undo deploy/foo', False, True, ''),

    # --- An --abort, or a checkout of paths, is a restore and not a gate -----
    # Its status answers nothing: an abort fails when there is nothing to
    # abort, which is the expected case for a cleanup run first (Q248).
    ('an abort cleaning up before a rebase',
     'git rebase --abort; git rebase --onto origin/main OLD', False, False, ''),
    ('an abort cleaning up before a merge',
     'git merge --abort; git merge --squash feature', False, False, ''),
    ('an abort before a cherry-pick',
     'git cherry-pick --abort; git cherry-pick abc', False, False, ''),
    ('an abort behind a git global option',
     'git -C . rebase --abort; git push', False, False, ''),
    ('a piped abort', 'git rebase --abort | tail', False, False, ''),
    ('the recommended restore form with a rebase abort',
     'git rebase -q origin/main > log 2>&1; rc=$?; git rebase --abort; '
     '[ "$rc" -ne 0 ] || exit 1', False, False, ''),
    ('a trial merge torn down with an abort, re-checked for success',
     'git merge --no-edit x > log 2>&1; rc=$?; git merge --abort; '
     '[ "$rc" -eq 0 ] || exit 1', False, False, ''),
    ('a checkout of paths before a reset',
     'git checkout -- tests/a.py tests/b.py; git reset -q HEAD -- docs/x.md',
     False, False, ''),
    ('a piped checkout of paths', 'git checkout -- a.py | tail', False, False, ''),
    # An abort is still a mutator, so it gets no more than `git reset` does.
    ('an abort after a gate with no capture',
     'make check > log 2>&1; git rebase --abort', False, True,
     'is sequenced before'),
    ('an abort after a bare gate', 'make check; git merge --abort', False, True,
     'is sequenced before'),
    # The forms beside them are still gates.
    ('a checkout of a branch is still a gate', 'git checkout main; git push',
     False, True, 'is sequenced before'),
    ('a piped checkout of a branch', 'git checkout main | tail', False, True,
     'piped'),
    ('a rebase --continue is still a gate', 'git rebase --continue; git push',
     False, True, 'is sequenced before'),

    # --- A mutation hanging off a test of the captured status ---------------
    # The restore form with the order reversed: capture, test, and join the
    # publish to the test with `&&`. The status is consulted, not ignored.
    ('a publish gated on a test of the capture',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$rc" -eq 0 ] && git push',
     False, False, ''),
    ('the [[ spelling of the test',
     'make check > tmp/c.log 2>&1; rc=$?; [[ $rc -eq 0 ]] && git push',
     False, False, ''),
    ('the test builtin',
     'make check > tmp/c.log 2>&1; rc=$?; test "$rc" -eq 0 && git push',
     False, False, ''),
    # Every command in an unbroken `&&` chain ran only because the test passed.
    ('a publish further along the tested chain',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$rc" -eq 0 ] && echo ok && git push',
     False, False, ''),
    ('a push status gating a workflow dispatch, with the log read between',
     'git push -u origin HEAD > tmp/push.log 2>&1; rc=$?; echo "push EXIT=$rc"; '
     'tail -3 tmp/push.log; [ "$rc" -eq 0 ] && gh workflow run e2e.yml --ref b '
     '&& gh run list --workflow e2e.yml --limit 3', False, False, ''),
    # The other direction: a test is what makes the chain conditional, and the
    # chain has to reach the mutator unbroken.
    ('a read of the capture is not a test of it',
     'make check > tmp/c.log 2>&1; rc=$?; echo "$rc" && git push',
     False, True, 'is sequenced before'),
    ('a test of some other variable',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$other" -eq 0 ] && git push',
     False, True, ''),
    ('a test the publish is sequenced after rather than joined to',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$rc" -eq 0 ]; git push',
     False, True, ''),
    ('a publish on the || side of the test',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$rc" -eq 0 ] && echo ok || git push',
     False, True, ''),
    ('a second publish outside the tested chain',
     'make check > tmp/c.log 2>&1; rc=$?; [ "$rc" -eq 0 ] && git push; gh release create v1',
     False, True, 'gh release create'),
    ('a test with no capture to read',
     'make check > tmp/c.log 2>&1; [ "$rc" -eq 0 ] && git push',
     False, True, ''),
    # A test that exits on failure stops the command before the `;` reaches the
    # mutator, so the mutator runs only when the gate passed (Q351).
    ('a commit joined to a test of the capture',
     'make check > l 2>&1; rc=$?; [ "$rc" -eq 0 ] && git commit -m x', False, False, ''),
    ('a gate that exits on its own failure',
     'make check > l 2>&1 || exit 1; git commit -m x', False, False, ''),
    ('a passing test or exit, then the commit',
     'make check > l 2>&1; rc=$?; [ "$rc" -eq 0 ] || exit 1; git commit -m x',
     False, False, ''),
    ('a failing test and exit, then the commit',
     'make check > l 2>&1; rc=$?; [ "$rc" -ne 0 ] && exit 1; git commit -m x',
     False, False, ''),
    ('an if that exits on a failing test, then the commit',
     'make check > l 2>&1; rc=$?; if [ "$rc" -ne 0 ]; then exit 1; fi; git commit -m x',
     False, False, ''),
    ('a log read between the exiting test and the push',
     'make check > l 2>&1; rc=$?; tail -3 l; [[ ${rc} -eq 0 ]] || exit "$rc"; git push',
     False, False, ''),
    # Each of these reaches the mutator on a failed gate.
    ('an echo on failure is not an exit',
     'make check > l 2>&1; rc=$?; [ "$rc" -eq 0 ] || echo bad; git commit -m x',
     False, True, 'is sequenced before'),
    ('an exit on the passing side of the test',
     'make check > l 2>&1; rc=$?; [ "$rc" -ne 0 ] || exit 1; git commit -m x',
     False, True, 'is sequenced before'),
    ('an if that exits on a passing test',
     'make check > l 2>&1; rc=$?; if [ "$rc" -eq 0 ]; then exit 1; fi; git commit -m x',
     False, True, 'is sequenced before'),
    # bash -c prints an error for a `return` outside a function and carries on.
    ('a return outside a function is not an exit',
     'make check > l 2>&1; rc=$?; [ "$rc" -eq 0 ] || return 1; git commit -m x',
     False, True, 'is sequenced before'),
    ('an exit inside a subshell stops only the subshell',
     'make check > l 2>&1; rc=$?; ( [ "$rc" -eq 0 ] || exit 1 ); git commit -m x',
     False, True, 'is sequenced before'),
    ('an exiting test inside another branch is not on every path',
     'make check > l 2>&1; rc=$?; if [ -n "$CI" ]; then :; [ "$rc" -eq 0 ] || exit 1; fi; '
     'git commit -m x', False, True, 'is sequenced before'),
    ('an exiting test read before the capture',
     'make check > l 2>&1; [ "$rc" -eq 0 ] || exit 1; rc=$?; git commit -m x',
     False, True, 'is sequenced before'),
    ('make check piped beside an exiting test still denies',
     'make check > l 2>&1; rc=$?; [ "$rc" -eq 0 ] || exit 1; make check | tail',
     False, True, 'piped'),

    # --- Read forms of a subcommand that also writes -------------------------
    # `git tag` and `kubectl rollout` each have a read form and a write form
    # under one subcommand, so a head match alone casts the read as the publish
    # (#11). A read changes no state, so there is nothing for `&&` to gate and
    # the deny has no correct rewrite.
    ('bare git tag lists', 'make check; git tag', False, False, ''),
    ('git tag -l lists', 'make check; git tag -l sometag', False, False, ''),
    ('git tag --list lists', 'make check; git tag --list', False, False, ''),
    ('git tag -n lists with annotations', 'make check; git tag -n5', False, False, ''),
    ('kubectl rollout status reads',
     'make check; kubectl rollout status deploy/foo', False, False, ''),
    # The roles landed exactly backwards here: the write was picked as the gate
    # and the read as the mutator.
    ('a write then a read of the same subcommand',
     'git tag -a t4 -m t4 HEAD; git tag -l t4', False, False, ''),
    # A probe changes nothing either, and `is_mutator` screened neither.
    ('a probe is not a state change', 'make check; git push --help', False, False, ''),
    ('a dry run publishes nothing',
     'make check; kubectl apply --dry-run=client -f x.yaml', False, False, ''),
    # The listing forms are reads for the pipe rule too: output is the point.
    ('git tag piped', 'git tag | tail -5', False, False, ''),
    ('git tag -l piped', 'git tag -l "v1.*" | head', False, False, ''),
    ('kubectl rollout history piped',
     'kubectl rollout history deploy/foo | tail', False, False, ''),

    # The other direction, which is how an over-broad exemption would show:
    # every write form of the same subcommand still has to classify.
    ('git tag -a writes', 'make check; git tag -a v1.0.0 -m "release"',
     False, True, 'is sequenced before'),
    ('git tag -d writes', 'make check; git tag -d v1.0.0', False, True, ''),
    ('git tag -f writes', 'make check; git tag -f v1.0.0', False, True, ''),
    # `git tag <name>` with no flag at all creates the tag.
    ('git tag with a name writes', 'make check; git tag v1.0.0', False, True, ''),
    ('kubectl rollout restart writes',
     'make check; kubectl rollout restart deploy/foo', False, True, ''),
    ('kubectl rollout undo writes',
     'make check; kubectl rollout undo deploy/foo', False, True, ''),
    ('kubectl apply still writes', 'make check; kubectl apply -f x.yaml',
     False, True, ''),
    # `rollout status` is exempted from the mutator list, not from the gates:
    # it waits for a condition, so a pipe still swallows the answer.
    ('kubectl rollout status is still a gate',
     'kubectl rollout status deploy/foo | tail -5', False, True,
     "exit status is the filter's"),

    # --- Read forms the enumeration missed (#19) -----------------------------
    # `git tag`'s listing flags were named one at a time, and git has more of
    # them than the row did: `--sort` and friends were read as gates and denied
    # for being piped. The write forms are registered now and the rest is a
    # read, so the side that grows every git release is the unregistered one.
    ('git tag --sort lists', 'git tag --sort=-v:refname | head -5',
     False, False, ''),
    ('git tag --column lists', 'git tag --column | head', False, False, ''),
    ('git tag -i lists', 'git tag -i | head', False, False, ''),
    ('git tag --omit-empty lists', 'git tag --omit-empty | head',
     False, False, ''),
    # Quoted, which is how anyone writes it. Unquoted, `(` splits the segment
    # and the head truncates before the gate -- silence for the wrong reason.
    ('git tag --format lists', 'git tag --format=\'%(refname)\' | head -3',
     False, False, ''),
    ('git tag --sort before a state change is still a read',
     'make check; git tag --sort=-v:refname', False, False, ''),
    # `git stash` and `git worktree` had no read exemption at all: the `list`
    # row was `gh`-only. A read verb in the subcommand path is structural now.
    ('git stash list', 'git stash list | head', False, False, ''),
    ('git stash show', 'git stash show -p | head', False, False, ''),
    ('git worktree list', 'git worktree list | head', False, False, ''),
    ('git worktree list before a state change',
     'make check; git worktree list', False, False, ''),

    # The other direction. Every write form of the same three subcommands, and
    # the two shapes an over-broad read screen would swallow: a read verb in an
    # operand, and one that is a target name rather than a subcommand.
    ('git tag -a is still a gate', 'git tag -a v1.0.0 -m release | tee log',
     False, True, "exit status is the filter's"),
    ('git tag with a name is still a gate', 'git tag v1.0.0 | tee log',
     False, True, ''),
    ('bundled write flags write', 'make check; git tag -am release v1.0.0',
     False, True, 'is sequenced before'),
    ('long write flags write', 'make check; git tag --annotate v1 --message x',
     False, True, ''),
    ('git tag -s writes', 'make check; git tag -s v1.0.0 -m release',
     False, True, ''),
    ('git tag --delete writes', 'make check; git tag --delete v1.0.0',
     False, True, ''),
    ('git stash is still a gate', 'git stash | tee log', False, True, ''),
    ('git stash push is still a gate', 'git stash push | tee log',
     False, True, ''),
    ('git worktree add is still a gate', 'git worktree add ../wt | tee log',
     False, True, ''),
    ('a read verb as an operand is not a read',
     'make check; git commit -m show', False, True, 'is sequenced before'),
    ('a make target named show is not a read', 'make show | tail',
     False, True, "exit status is the filter's"),

    # --- A shell `-c` body (Q400) --------------------------------------------
    # The body is read as a command of its own, and the call around it as the
    # subshell it runs as. A child shell starts with pipefail as its own
    # options set it: bash 5.3.15 prints 0 for `set -o pipefail; bash -c
    # "false | true"; echo $?`, and 1 for `bash -c -o pipefail 'false | true'`.
    ('a pipe inside a -c body', "bash -c 'make check | tail -5'",
     False, True, "exit status is the filter's"),
    ('a pipe inside a double-quoted -c body', 'bash -c "make check | tail -5"',
     False, True, "exit status is the filter's"),
    ('a pipe inside a nested -c body',
     """bash -c 'bash -c "make check | tail -5"'""", False, True, ''),
    ('a pipe inside an sh -c body', "sh -c 'make check | tail -5'",
     False, True, ''),
    ('-c bundled with another option', "bash -lc 'make check | tail -5'",
     False, True, ''),
    ('-c ahead of another option', "bash -c -e 'make check | tail -5'",
     False, True, ''),
    ('a -c body behind a wrapper', "timeout 60 bash -c 'make check | tail -5'",
     False, True, ''),
    ('a -c body that names a gate', "bash -c 'echo make check | tail -5'",
     False, False, ''),
    ('a -c body run with pipefail', "bash -o pipefail -c 'make check | tail -5'",
     False, False, ''),
    ('a -c body run with pipefail in a cluster',
     "bash -euo pipefail -c 'make check | tail -5'", False, False, ''),
    ('pipefail given after -c', "bash -c -o pipefail 'make check | tail -5'",
     False, False, ''),
    ("a -c body does not inherit the caller's pipefail",
     "set -o pipefail; bash -c 'make check | tail -5'", False, True, ''),
    ("the caller's pipefail covers a piped -c call",
     "set -o pipefail; bash -c 'make check' | tail -5", False, False, ''),
    ("the shell's pipefail does not cover the pipe around it",
     "bash -o pipefail -c 'make check' | tail -5", False, True, ''),
    ('a backgrounded -c call carries its gate', "bash -c 'make check'",
     True, False, ''),
    ('a backgrounded -c body ends in an echo',
     "bash -c 'make check > log 2>&1; echo EXIT=$?'", True, True,
     'runs in the background'),
    ('a backgrounded -c body re-raises the status',
     "bash -c 'make check > log 2>&1; rc=$?; echo EXIT=$rc; exit $rc'",
     True, False, ''),
    ('a backgrounded -c call before an echo', "bash -c 'make check'; echo done",
     True, True, 'runs in the background'),
    ('a backgrounded gate before a -c call',
     "make check && bash -c 'echo hi'", True, False, ''),
    ('a -c call with a trailing &', "bash -c 'make check' &", False, True,
     'runs in the background'),
    ('a -c gate sequenced before a push', "bash -c 'make check'; git push",
     False, True, 'is sequenced before'),
    ('a gate sequenced before a -c push', "make check; bash -c 'git push'",
     False, True, 'is sequenced before'),
    ('a sequence inside a -c body', "bash -c 'make check; git push'",
     False, True, 'is sequenced before'),
    ('a -c gate joined to a push', "bash -c 'make check' && git push",
     False, False, ''),
    ('a -c gate as a condition', "if bash -c 'make check'; then git push; fi",
     False, False, ''),
    ('$PIPESTATUS inside a -c body', "bash -c 'echo ${PIPESTATUS[0]}'",
     False, True, 'PIPESTATUS'),
    ('a process substitution inside a -c body', "bash -c 'tail <(make check)'",
     False, True, 'process substitution'),
    ('an operand substitution inside a -c body',
     """bash -c 'echo "$(make check)"'""", False, True, 'command substitution'),
    ('a -c call inside a process substitution', "tail <(bash -c 'make check')",
     False, True, 'process substitution'),
    ('an override around a -c call',
     "EXIT_STATUS_GUARD_OVERRIDE=want-output bash -c 'make check | tail'",
     False, False, ''),
    ('an override inside a -c body',
     "bash -c 'EXIT_STATUS_GUARD_OVERRIDE=want-output make check | tail'",
     False, False, ''),
    ('a -c body held in a variable', 'bash -c "$CMD" | tail', False, False, ''),
    ('a -c body quoted in a commit message',
     'git commit -m "bash -c \'make check | tail\'"', False, False, ''),
    # The pipefail a pipe reads is the enclosing shell's, where the pipe runs.
    ('a subshell sets pipefail for nothing outside it',
     '(set -o pipefail; make check) | tail', False, True, ''),
    ('a subshell clears pipefail for nothing outside it',
     'set -o pipefail; (set +o pipefail; make check) | tail', False, False, ''),
]


class TestUnencodable(unittest.TestCase):
    """A `$'…'` word that names no character Python can hold (Q477)."""

    def test_a_gate_beside_one(self):
        for word in (r"$'a\x41'", r"$'a\uD800'", "$'\\c\u00df'"):
            with self.subTest(word=word):
                self.assertTrue(pg.decide('make check | tail; echo ' + word,
                                          False, shipped_registry()))

    def test_a_gate_spelled_in_escapes(self):
        self.assertTrue(pg.decide(r"$'\x{6d}ake' check | tail", False,
                                  shipped_registry()))


class TestDecide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_table(self):
        for name, cmd, bg, want, substr in CASES:
            with self.subTest(name):
                got = pg.decide(cmd, bg, self.reg)
                if want:
                    self.assertTrue(got, 'want a deny, got silence\ncmd: %r' % cmd)
                else:
                    self.assertFalse(
                        got, 'want silence, got a deny\ncmd: %r\nreason: %s'
                        % (cmd, got))
                if substr:
                    self.assertIn(substr, got, 'reason missing %r' % substr)


class TestMissingSeparator(unittest.TestCase):
    """A command behind a reserved word bash takes with no `;` (Q470)."""

    LOOSE = ('for i |do @; done', 'f() { for i |do @; done; }; f a',
             'if [[ a ]] |then @; fi', 'while [[ a && b ]] |do @; break; done',
             'if a; then [[ b ]] |else @; fi')

    def test_both_spellings_get_one_verdict(self):
        reg = shipped_registry()
        for row in self.LOOSE:
            for cmd, bg, want in (
                    ('make check | tail', False, True),
                    ('make check; git push', False, True),
                    ('make check && git push', False, False),
                    ('make check > c.log 2>&1', False, False),
                    ('make check > c.log; echo "EXIT=$?"', True, None),
                    ('make check > c.log; rc=$?; exit $rc', True, None)):
                head, tail = row.replace('@', cmd).split(' |', 1)
                with self.subTest(row=row, cmd=cmd, bg=bg):
                    loose = pg.decide(head + ' ' + tail, bg, reg)
                    self.assertEqual(
                        pg.decide(head + '; ' + tail, bg, reg), loose)
                    if want is not None:
                        self.assertEqual(want, bool(loose))

    def test_a_word_that_only_looks_reserved_splits_nothing(self):
        for row in ("echo for i do @", "echo ]] then @", "[ a ]] then @",
                    "echo $(true) for i do @", "echo $((1)) for i do @",
                    "echo '[[ a ]] then @'", "cat <<'E'\nfor i do @\nE"):
            with self.subTest(row=row):
                self.assertFalse(pg.decide(
                    row.replace('@', 'make check'), False, shipped_registry()))


NESTED_QUOTE = '"$(echo "it\'s")"'


class TestUnclosedQuote(unittest.TestCase):
    """bash runs the lines before a quote that never closes (Q520)."""

    def test_the_lines_before_it(self):
        reg = shipped_registry()
        for cmd, want in (
                ('make check | tail\necho "', True),
                ('make check; git push\necho "', True),
                ("bash -c 'make check | tail\necho \"'", True),
                ("ls %s\nmake check | tail\necho 'a" % NESTED_QUOTE, True),
                ("ls {0}\nmake check | tail\nls {0}".format(NESTED_QUOTE), True),
                ('make check | tail; echo "', False),
                ('{ make check | tail\necho "', False),
                ('echo "\nmake check | tail', False),
                ('make check && git push\necho "', False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bool(pg.decide(cmd, False, reg)))


class TestLaterSyntaxError(unittest.TestCase):
    """bash runs the lines before one it cannot parse (Q563)."""

    def test_the_lines_before_it(self):
        reg = shipped_registry()
        for cmd, want in (
                ('make check | tail\necho && && a', True),
                ('make check | tail\n\n# x\na || || b\nc', True),
                ('if make check | tail\nthen a; fi\nb | | c', True),
                ('make check; git push\na && && b', True),
                ('echo $PIPESTATUS\na && && b', True),
                ("bash -c 'make check | tail\na && && b'", True),
                ("bash -c 'make check\na && && b' | tail", True),
                ('make check | tail\necho "$(( 1"', True),
                ('make check | tail\necho "$((1" && && b', True),
                ('make check | tail; echo && && a', False),
                ('make check | tail && && a\nb', False),
                ('{ make check | tail\na && && b\n}', False),
                ('echo a\nmake check | tail | | b', False),
                ('echo a\na && && b $PIPESTATUS', False),
                ('cat <<E\nmake check | tail\nE\na && && b', False),
                ('make check && git push\na && && b', False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bool(pg.decide(cmd, False, reg)))

    def test_a_redirect_alone_is_a_command(self):
        reg = shipped_registry()
        for cmd, want in (('a && > f && make check | tail', True),
                          ('a && > f && make check', False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bool(pg.decide(cmd, False, reg)))


class TestCoproc(unittest.TestCase):
    """`coproc X` is judged as the `X &` it is (Q553)."""

    def test_a_gate_it_holds(self):
        reg = shipped_registry()
        for cmd, want in (
                ('coproc N { make check | tail; }', True),
                ('coproc { make check; git push; }', True),
                ("coproc bash -c 'make check | tail'", True),
                ('coproc { make check && git push; }', True),
                ('coproc if true; then make check; git push; fi; wait', True),
                ('coproc ls; make check && git push', False),
                ("echo coproc 'make check | tail'", False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bool(pg.decide(cmd, False, reg)))

    def test_a_gate_backgrounded_at_the_end_of_a_group(self):
        reg = shipped_registry()
        for cmd, want in (('coproc make check', True),
                          ('{ make check & }', True),
                          ('{ { make check & }; }', True),
                          ('{ if true; then make check & fi; }', True),
                          ('{ { make check & }; wait; }', False),
                          ('if true; then make check & fi', True),
                          ('{ make check & wait; }', False),
                          ('{ make check; }', False),
                          ('{ ls & }', False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bool(pg.decide(cmd, False, reg)))

    def test_a_gate_ahead_of_what_an_ampersand_covers(self):
        reg = shipped_registry()
        for cmd, foreground, background in (
                ('make check && { ls & }', False, False),
                ('make check && (ls &)', False, False),
                ('make check || { ls & }', False, True),
                ('if make check; then ls & fi', False, True),
                ('if make check; then ls; else ls & fi', False, True),
                ('for i in 1; do make check; ls & done', False, True),
                ('make check; ls &', False, True),
                ('make check; { ls & }', False, True),
                ('make check && ls &', True, True),
                ('make check & ls &', True, True),
                ('make check &&\nls &', True, True),
                ('make check ||\n\n(ls) &', True, True),
                ('{ make check; } |\ncat &', True, True),
                ('make check\nls &', False, True),
                ('make check; { ls; } &', False, True),
                ('make check; { ls; } && ls &', False, True),
                ('make check; if ls; then ls; fi &', False, True),
                ('make check && # why\nls &', True, True),
                ('case a in a) make check;; esac &', True, True),
                ('make check && case a in a) ls;; esac &', True, True),
                ('make check && case a in esac &', True, True),
                ('make check; case a in a) ls & ;; esac', False, True),
                ('time -p { make check; ls; } &', True, True),
                ('time -- if true; then make check; ls; fi &', True, True),
                ('make check; time -p { ls; } &', False, True),
                ('f() { make check; ls; }; f &', True, True),
                ('f() (make check; ls); f &', True, True),
                ('f() { make check; }; X=1 f &', True, True),
                ('f() { make check; }; time -p X=1 f &', True, True),
                ('f() { make check; }; >out f &', True, True),
                ('f() { make check; ls; }; g() { f; }; { g; } &',
                 True, True),
                ('f() { ls; }; make check; ls &', False, True),
                ('(make check; ls) &', True, True),
                ('ls; { make check; ls; } &', True, True),
                ('ls; if make check; then ls; fi &', True, True),
                ('f; { ls; make check && ls & }', True, True),
                ('ls && (ls; make check &)', True, True),
                ('{ make check; } && ls &', True, True)):
            for bg, want in ((False, foreground), (True, background)):
                with self.subTest(cmd=cmd, background=bg):
                    self.assertEqual(want, bool(pg.decide(cmd, bg, reg)))

    def test_it_loses_a_status_as_an_ampersand_does(self):
        reg = shipped_registry()
        for bg in (False, True):
            for tail in ('', '; git push', '; echo ok', ' | tail'):
                with self.subTest(tail=tail, bg=bg):
                    self.assertEqual(
                        bool(pg.decide('{ make check & }' + tail, bg, reg)),
                        bool(pg.decide('coproc make check' + tail, bg, reg)))


class TestPositiveControl(unittest.TestCase):
    """The case that must fire, so an all-clear cannot be a broken harness.

    This is the original bug in its plainest form. If it ever passes silently,
    the suite is reporting on a guard that is not running -- not on a codebase
    that stopped tripping the rule.
    """

    CANONICAL = 'make check 2>&1 | tail -30; echo "EXIT=$?"'

    def test_canonical_false_green_is_denied(self):
        reason = pg.decide(self.CANONICAL, False, shipped_registry())
        self.assertTrue(reason, 'the positive control did not fire')
        self.assertIn("exit status is the filter's", reason)

    def test_control_goes_silent_when_the_rule_is_removed(self):
        """The other half of the control: the suite can tell a real deny from a
        rule that fires on everything."""
        self.assertFalse(pg.decide(self.CANONICAL, False, pg.Registry({})))


class TestRegistry(unittest.TestCase):
    def test_shipped_patterns_compile(self):
        reg = shipped_registry()
        self.assertEqual([], reg.errors)

    def test_shipped_patterns_are_anchored(self):
        """An unanchored pattern searches the whole head, which is how a rule
        starts matching text that merely mentions a command."""
        with open(REGISTRY, encoding='utf-8') as fh:
            data = json.load(fh)
        for key in ('gates', 'exempt', 'mutators', 'restores'):
            for p in data.get(key) or []:
                with self.subTest(p):
                    self.assertTrue(p.startswith('^'),
                                    'pattern not anchored to command position')

    def test_every_restore_is_also_a_mutator(self):
        """`is_restore` is consulted only after `is_mutator` has said yes, so a
        restore naming a command the mutator list misses is a dead entry --
        registered, never reached, and silent about it."""
        reg = shipped_registry()
        self.assertTrue(reg.restores, 'registry lists no restores')
        for cmd in ('git reset --hard', 'git apply fix.patch',
                    'kubectl delete -f x.yaml',
                    'kubectl rollout undo deploy/foo', 'helm uninstall rel',
                    'helm rollback rel 1', 'terraform destroy -auto-approve',
                    'tofu destroy', 'git rebase --abort', 'git merge --abort',
                    'git cherry-pick --abort', 'git am --abort',
                    'git revert --abort'):
            words = cmd.split()
            with self.subTest(cmd):
                self.assertTrue(reg.is_restore(words), 'not matched as a restore')
                self.assertTrue(reg.is_mutator(words),
                                'a restore the mutator list does not reach')

    def test_a_restore_that_is_not_registered_stays_a_plain_mutator(self):
        """The other direction: `git push` is a mutator and must never read as
        a restore, whatever shape it is sequenced in."""
        reg = shipped_registry()
        for cmd in ('git push', 'npm publish', 'kubectl apply -f x.yaml'):
            with self.subTest(cmd):
                self.assertFalse(reg.is_restore(cmd.split()))

    def test_empty_registry_never_denies(self):
        """Detection is driven by the registry, not by an incidental match."""
        empty = pg.Registry({})
        self.assertFalse(pg.decide('make check 2>&1 | tail -30', False, empty))
        self.assertFalse(pg.decide('make check > c.log 2>&1; echo "EXIT=$?"',
                                   True, empty))
        self.assertFalse(pg.decide('make check; git push', False, empty))

    def test_bad_pattern_is_dropped_not_fatal(self):
        """A bad edit degrades the guard; it never breaks the tool."""
        reg = pg.Registry({'gates': [r'^make(\s|$)', '*not a regexp']})
        self.assertEqual(1, len(reg.errors))
        self.assertTrue(pg.decide('make check | tail', False, reg),
                        'the surviving pattern should still deny')

    def test_posix_bracket_classes_are_translated(self):
        """A pattern copied from an ERE registry must not silently become a
        character set of `:aceps`."""
        reg = pg.Registry({'gates': ['^make([[:space:]]|$)']})
        self.assertEqual([], reg.errors)
        self.assertTrue(pg.decide('make check | tail', False, reg))
        self.assertFalse(pg.decide('makefoo check | tail', False, reg))

    def test_project_file_extends_the_defaults(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, '.claude'))
            with open(os.path.join(root, '.claude', 'exit-status-guard.json'), 'w') as fh:
                json.dump({'gates': [r'^bazelisk(\s|$)']}, fh)
            reg = pg.load_registry(root)
            self.assertTrue(pg.decide('bazelisk test //... | tail', False, reg))
            self.assertTrue(pg.decide('make check | tail', False, reg),
                            'a project file must not drop the defaults')

    def test_a_project_exempt_separates_targets_sharing_a_prefix(self):
        """`make backlog` renders the queue and `make backlog-lint` checks it.

        Only the project's Makefile knows which of the two asserts something,
        so widening the shipped `exempt` alternation cannot tell them apart --
        the first assertion is what fails if anyone tries.
        """
        exempt = [r'^make(\s+-C\s+\S+)?\s+(backlog|backlog-next)(\s|$)']
        self.assertTrue(
            pg.decide('make backlog | head', False, shipped_registry()),
            'the shipped registry must not guess a project target')
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, '.claude'))
            with open(os.path.join(root, '.claude', 'exit-status-guard.json'), 'w') as fh:
                json.dump({'exempt': exempt}, fh)
            reg = pg.load_registry(root)
            self.assertFalse(pg.decide('make backlog | head', False, reg))
            self.assertTrue(pg.decide('make backlog-lint | tail -5', False, reg),
                            'a longer target sharing the prefix is still a gate')

    def test_project_file_can_replace_the_defaults(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, '.claude'))
            with open(os.path.join(root, '.claude', 'exit-status-guard.json'), 'w') as fh:
                json.dump({'replace': True, 'gates': [r'^bazelisk(\s|$)']}, fh)
            reg = pg.load_registry(root)
            self.assertTrue(pg.decide('bazelisk test //... | tail', False, reg))
            self.assertFalse(pg.decide('make check | tail', False, reg))


class TestLegacyNames(unittest.TestCase):
    """The 1.x spellings still work, and the current ones still win.

    The rename does not reach a downstream repo's `.claude/` directory or the
    docs that tell a session which prefix to type, so both keep working. The
    negative direction is the one that matters: a fallback that shadows the
    current name would make a rename invisible to the repo that performed it.
    """

    def project(self, root, name, gates):
        os.makedirs(os.path.join(root, '.claude'), exist_ok=True)
        with open(os.path.join(root, '.claude', name), 'w') as fh:
            json.dump({'gates': gates}, fh)

    def test_the_1x_project_filename_is_still_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.project(root, 'pipe-guard.json', [r'^bazelisk(\s|$)'])
            reg = pg.load_registry(root)
            self.assertTrue(pg.decide('bazelisk test //... | tail', False, reg))

    def test_the_current_filename_wins_over_the_1x_one(self):
        with tempfile.TemporaryDirectory() as root:
            self.project(root, 'pipe-guard.json', [r'^bazelisk(\s|$)'])
            self.project(root, 'exit-status-guard.json', [r'^pants(\s|$)'])
            reg = pg.load_registry(root)
            self.assertTrue(pg.decide('pants test :: | tail', False, reg))
            self.assertFalse(pg.decide('bazelisk test //... | tail', False, reg),
                             'the 1.x file must not be merged in as well')

    def test_the_1x_registry_env_var_is_still_read(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'reg.json')
            with open(path, 'w') as fh:
                json.dump({'gates': [r'^pants(\s|$)']}, fh)
            os.environ['PIPE_GUARD_REGISTRY'] = path
            try:
                reg = pg.load_registry()
            finally:
                del os.environ['PIPE_GUARD_REGISTRY']
            self.assertTrue(pg.decide('pants test :: | tail', False, reg))
            self.assertFalse(pg.decide('make check | tail', False, reg),
                             'the named registry replaces the shipped one')


class TestUnparseable(unittest.TestCase):
    """A command this guard cannot parse gets silence, not a guess."""

    CASES = ["make check | tail 'unterminated", 'make check | | tail',
             'for do done', 'make check &&', '((']

    def test_silent(self):
        reg = shipped_registry()
        for cmd in self.CASES:
            for bg in (False, True):
                with self.subTest(cmd=cmd, bg=bg):
                    self.assertFalse(pg.decide(cmd, bg, reg))


class TestPrecedence(unittest.TestCase):
    def test_pipe_verdict_wins_over_background(self):
        """Both routes lose the same status; the pipe reason names the nearer
        cause."""
        reason = pg.decide('make check 2>&1 | tail -30; echo "EXIT=$?"', True,
                           shipped_registry())
        self.assertIn("exit status is the filter's", reason)

    def test_pipestatus_wins_over_the_pipe(self):
        reason = pg.decide('make check | tail; echo ${PIPESTATUS[0]}', False,
                           shipped_registry())
        self.assertIn('reads $PIPESTATUS to recover', reason)

    def test_every_reason_carries_the_override(self):
        reg = shipped_registry()
        for cmd, bg in (('make check | tail', False),
                        ('make check > c.log 2>&1; echo hi', True),
                        ('make check; git push', False),
                        ('echo $PIPESTATUS', False)):
            with self.subTest(cmd):
                self.assertIn('EXIT_STATUS_GUARD_OVERRIDE=<reason>',
                              pg.decide(cmd, bg, reg))

    def test_every_reason_names_the_project_registry(self):
        """The override and the issue tracker are both per-call exits. A
        session denied on a report its project runs routinely has no other way
        to learn the durable fix exists."""
        reg = shipped_registry()
        for cmd, bg in (('make check | tail', False),
                        ('make check > c.log 2>&1; echo hi', True),
                        ('make check; git push', False),
                        ('echo $PIPESTATUS', False)):
            with self.subTest(cmd):
                self.assertIn('.claude/exit-status-guard.json',
                              pg.decide(cmd, bg, reg))

    def test_no_reason_names_the_shell_the_tool_runs(self):
        """Which shell the Bash tool runs is a per-machine setting the guard
        never reads, so a reason that names one is wrong wherever the setting
        differs -- and a remedy derived from it is worse than none. Both
        PIPESTATUS reasons asserted zsh and prescribed `$pipestatus`, which is
        not an array in bash and expands to empty.

        `zsh` is the whole assertion because it is the only shell either reason
        ever named; `bash` is not, since a reason may legitimately say the
        array is a bash feature.
        """
        reg = shipped_registry()
        for cmd, bg in (('make check | tail', False),
                        ('make check > c.log 2>&1; echo hi', True),
                        ('make check; git push', False),
                        ('echo $PIPESTATUS', False),
                        ('make check | tail; echo ${PIPESTATUS[0]}', False)):
            with self.subTest(cmd):
                reason = pg.decide(cmd, bg, reg)
                self.assertTrue(reason)
                self.assertNotIn('zsh', reason.lower())


class TestSequencedRemedy(unittest.TestCase):
    """`&&` is the answer for most sequencing denials, and not for all of them.

    A mutation control mutates a file, runs a gate that is *required* to fail,
    and restores. `&&` skips the restore on the expected failure and leaves the
    tree mutated, so the reason names the capture form beside it -- second, and
    scoped to the case, because the common denial does want `&&`.
    """

    def setUp(self):
        self.reason = pg.decide('make check; git push', False,
                                shipped_registry(), '/scratch')

    def test_the_and_form_still_leads(self):
        self.assertIn('Join them with `&&`', self.reason)
        self.assertLess(self.reason.index('Join them with `&&`'),
                        self.reason.index('rc=$?'),
                        'the common case has to be read first')

    def test_the_capture_form_is_named(self):
        self.assertIn('rc=$?; restore; [ "$rc" -ne 0 ] || exit 1',
                      self.reason)


class TestSequencedSeparator(unittest.TestCase):
    """The reason names the separator it found.

    A newline sequences as `;` does, and a denial naming `;` for one reads as
    a parser fault to the session it reaches: its command holds none, so the
    rewrite the reason carries is not tried. The heredoc is the shape that
    leaves a newline between a gate and a mutator, and it is also where the
    `&&` has nowhere obvious to go, so that reason says where.
    """

    HEREDOC = "git commit -F - <<'MSG'\nsubject\nMSG\ngit push"

    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_semicolon_is_named(self):
        reason = pg.decide('make check; git push', False, self.reg, '/scratch')
        self.assertIn('` with `;`, which runs', reason)
        self.assertNotIn('newline', reason)

    def test_newline_is_named(self):
        reason = pg.decide('make check\ngit push', False, self.reg, '/scratch')
        self.assertIn('` with a newline, which', reason)
        self.assertNotIn('with `;`', reason)

    def test_the_heredoc_reason_places_the_and(self):
        reason = pg.decide(self.HEREDOC, False, self.reg, '/scratch')
        self.assertIn('` with a newline', reason)
        self.assertIn("`cmd <<'EOF' && next`", reason)
        self.assertLess(reason.index('Join them with `&&`'),
                        reason.index('rc=$?'),
                        'the common case has to be read first')
        self.assertTrue(reason.endswith(pg.OVERRIDE_TAIL),
                        'the override stays last')

    def test_the_placed_and_is_the_correct_form(self):
        """The rewrite has to run: bash reads the body after the whole line."""
        self.assertEqual('', pg.decide(
            "git commit -F - <<'MSG' && git push\nsubject\nMSG",
            False, self.reg, '/scratch'))


class TestErrexitNote(unittest.TestCase):
    """A sequence behind `set -e` says why errexit does not guard it.

    The session that wrote `set -e` believes the shell stops at the first
    failure, so an unexplained deny reads to it as a false positive. The note
    goes only where errexit was set: elsewhere it answers a question nobody
    asked.
    """

    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_spellings_that_set_it(self):
        for cmd in ('set -e', 'set -eu', 'set -Eeuo pipefail', 'set -xe',
                    'set -o errexit', 'set -uo errexit'):
            with self.subTest(cmd):
                self.assertTrue(pg.sets_errexit(pg.split_segments(
                    pg.tokenize(cmd)[0])))

    def test_spellings_that_do_not(self):
        for cmd in ('set +e', 'set -o pipefail', 'set -u', 'set -- -e',
                    'echo set -e', 'set +o errexit'):
            with self.subTest(cmd):
                self.assertFalse(pg.sets_errexit(pg.split_segments(
                    pg.tokenize(cmd)[0])))

    def test_note_follows_the_and_advice(self):
        reason = pg.decide('set -e\nmake check\ngit push', False, self.reg,
                           '/scratch')
        self.assertLess(reason.index('Join them with `&&`'),
                        reason.index(pg.ERREXIT_NOTE))
        self.assertTrue(reason.endswith(pg.OVERRIDE_TAIL),
                        'the override stays last')

    def test_no_note_without_errexit(self):
        reason = pg.decide('make check\ngit push', False, self.reg, '/scratch')
        self.assertNotIn('set -e', reason)


class TestSuggestedLogPath(unittest.TestCase):
    """The rewrite a denied session copies has to be a command that runs.

    `tmp/` is a build-output name, commonly gitignored and so absent from a
    fresh checkout. A redirect into a directory that is not there fails before
    the gate runs, and reports a status that cannot be told apart from a gate
    that ran and failed -- handed to a session at the moment it is copying the
    text verbatim.
    """

    # One denial per reason that names a log file.
    DENIALS = (('make check | tail -5', False),
               ('make check > c.log 2>&1; echo "EXIT=$?"', True),
               ('echo $PIPESTATUS', False),
               ('make check; git push', False),
               ('gh api -X POST repos/o/r/issues | jq .', False),
               ('tail <(make check)', False))

    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_every_template_carries_both_placeholders(self):
        """A template that loses one names no path, or names one uncreated."""
        for name in ('PIPESTATUS_REASON', 'PIPED_REASON', 'GH_API_PIPED_REASON',
                     'LOST_STATUS_REASON', 'PROCSUB_REASON', 'SEQUENCED_REASON',
                     'SEQUENCED_NEWLINE_REASON'):
            with self.subTest(name):
                template = getattr(pg, name)
                self.assertIn(pg.LOG_PLACEHOLDER, template)
                self.assertIn(pg.MKDIR_PLACEHOLDER, template)

    def test_no_placeholder_reaches_the_model(self):
        for cmd, bg in self.DENIALS:
            for scratch in ('', '/scratch'):
                with self.subTest(cmd=cmd, scratch=scratch):
                    reason = pg.decide(cmd, bg, self.reg, scratch)
                    self.assertNotIn(pg.LOG_PLACEHOLDER, reason)
                    self.assertNotIn(pg.MKDIR_PLACEHOLDER, reason)

    def test_scratchpad_is_named_when_there_is_one(self):
        for cmd, bg in self.DENIALS:
            with self.subTest(cmd):
                reason = pg.decide(cmd, bg, self.reg, '/scratch')
                self.assertIn('/scratch/out.log', reason)
                self.assertNotIn('tmp/out.log', reason)
                self.assertNotIn('mkdir', reason)

    def test_the_fallback_creates_the_directory_it_names(self):
        """With no scratchpad to name, the suggestion carries its own mkdir."""
        for cmd, bg in self.DENIALS:
            with self.subTest(cmd):
                self.assertIn('mkdir -p tmp && cmd > tmp/out.log',
                              pg.decide(cmd, bg, self.reg))


class TestGhApiRewrite(unittest.TestCase):
    """`--jq` is offered where it runs: `gh api` has it, the other gh gates do
    not, so naming it for `gh pr create` would hand over a flag gh rejects."""

    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_gh_api_names_jq_before_the_log(self):
        reason = pg.decide('gh api -X POST repos/o/r/issues | jq .', False,
                           self.reg)
        self.assertLess(reason.index('--jq'), reason.index('out.log'))
        self.assertNotIn('FAILED', reason)
        # gh 2.101.0 exits 1 on `--slurp` beside `--jq`, so the log form
        # has to be offered for it.
        self.assertIn('--slurp', reason)

    def test_other_gh_gates_keep_the_log_form(self):
        reason = pg.decide('gh pr create --fill | tail -1', False, self.reg)
        self.assertIn('FAILED', reason)
        self.assertNotIn('--jq', reason)


class TestSingleStatementRewrite(unittest.TestCase):
    """The pipe, $PIPESTATUS and process-substitution reasons hand back one
    statement. Claude Code reports its status already, and an `echo "EXIT=$?"`
    after it is a second statement the permission matcher prompts for outside
    auto mode (Q431)."""

    DENIALS = (('PIPED_REASON', 'make check | tail -5'),
               ('PIPESTATUS_REASON', 'echo $PIPESTATUS'),
               ('GH_API_PIPED_REASON', 'gh api -X POST repos/o/r/issues | jq .'),
               ('PROCSUB_REASON', 'tail <(make check)'))

    @classmethod
    def setUpClass(cls):
        cls.reg = shipped_registry()

    def test_the_rewrite_is_the_redirect_alone(self):
        for name, cmd in self.DENIALS:
            with self.subTest(name):
                reason = pg.decide(cmd, False, self.reg, '/scratch')
                self.assertIn('`cmd > /scratch/out.log 2>&1`', reason)
                self.assertIn('in a separate call', reason)
                self.assertNotIn('EXIT=', reason)

    def test_the_piped_log_read_is_a_call_of_its_own(self):
        reason = pg.decide('make check | tail -5', False, self.reg, '/scratch')
        self.assertIn("in a separate call: `grep -E 'FAILED|Error [0-9]|^make:' "
                      "/scratch/out.log`", reason)

    def test_the_rewrite_is_not_denied_in_either_mode(self):
        """A pipe is denied foreground or background, so its rewrite has to
        survive both; the old one ended in an echo the background rule denies."""
        for background in (False, True):
            with self.subTest(background=background):
                self.assertEqual('', pg.decide(
                    'make check > /scratch/out.log 2>&1', background, self.reg,
                    '/scratch'))

    def test_the_captures_that_carry_a_status_stay(self):
        """A backgrounded call's notification reports its last statement, and
        a substitution's status is gone unless read on the next one."""
        self.assertIn('rc=$?; echo "EXIT=$rc"; exit $rc', pg.LOST_STATUS_REASON)
        self.assertIn('out=$(cmd); rc=$?;', pg.SUBST_REASON)


class TestScratchDir(unittest.TestCase):
    """Resolving the session scratchpad, whose layout is Claude Code's own."""

    SESSION = '2d9352ff-105f-4c53-b2a2-9c13f8ce5cae'

    def test_found_by_scanning_for_the_session(self):
        """Found without knowing the slug, which is undocumented and varies."""
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, '-Users-someone-other-project',
                                     'a-different-session', 'scratchpad'))
            want = make_scratchpad(root, self.SESSION)
            self.assertEqual(want, pg.scratch_dir(self.SESSION, root))

    def test_a_path_that_is_not_there_is_never_named(self):
        """A layout that moved underneath this degrades to the mkdir form.

        The root holds another session, so returning '' means the directory was
        confirmed rather than merely assembled.
        """
        with tempfile.TemporaryDirectory() as root:
            make_scratchpad(root, 'a-different-session')
            self.assertEqual('', pg.scratch_dir(self.SESSION, root))

    def test_junk_session_id_builds_no_path(self):
        with tempfile.TemporaryDirectory() as root:
            make_scratchpad(root, self.SESSION)
            for session in ('', '../../etc', 'a/b', self.SESSION + '\n'):
                with self.subTest(session=session):
                    self.assertEqual('', pg.scratch_dir(session, root))

    def test_a_root_that_cannot_be_listed_is_silent(self):
        self.assertEqual('', pg.scratch_dir(self.SESSION, '/no/such/root'))


class TestHookEndToEnd(unittest.TestCase):
    """Invoke the hook the way Claude Code does: JSON on stdin, JSON on stdout."""

    def run_hook(self, payload):
        proc = subprocess.run([sys.executable, SCRIPT], input=json.dumps(payload),
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc.stdout.strip()

    def test_denies_the_canonical_false_green(self):
        out = self.run_hook({
            'tool_name': 'Bash', 'cwd': REPO,
            'tool_input': {'command': 'make check 2>&1 | tail -30'}})
        payload = json.loads(out)['hookSpecificOutput']
        self.assertEqual('PreToolUse', payload['hookEventName'])
        self.assertEqual('deny', payload['permissionDecision'])
        self.assertIn("exit status is the filter's",
                      payload['permissionDecisionReason'])
        self.assertNotIn('did not happen either',
                         payload['permissionDecisionReason'])

    def test_a_deny_names_the_write_it_discards(self):
        """Q204, in the shape it was reported in: a heredoc writes a test file
        and the suite that should run it is piped into a filter. The deny
        above, with no write, is the control."""
        out = self.run_hook({
            'tool_name': 'Bash', 'cwd': REPO,
            'tool_input': {'command': "cat > t.py <<'EOF'\nx = 1\nEOF\n"
                                      "make check 2>&1 | tail -30"}})
        payload = json.loads(out)['hookSpecificOutput']
        self.assertEqual('deny', payload['permissionDecision'])
        self.assertIn('did not happen either: `> t.py`',
                      payload['permissionDecisionReason'])

    def test_every_deny_names_the_guard_first(self):
        """The reason is all the model gets, so it is the only place a verdict
        can say which of several installed guards spoke."""
        for cmd, bg in (('make check | tail -5', False),
                        ('make check | tail -5; exit ${PIPESTATUS[0]}', False),
                        ('make check > c.log 2>&1; echo "EXIT=$?"', True),
                        ('make check; git push', False)):
            with self.subTest(cmd):
                out = self.run_hook({'tool_name': 'Bash', 'cwd': REPO,
                                     'tool_input': {'command': cmd,
                                                    'run_in_background': bg}})
                reason = json.loads(out)['hookSpecificOutput'][
                    'permissionDecisionReason']
                self.assertTrue(reason.startswith('exit-status-guard: '),
                                'reason opens %r' % reason[:40])

    def test_never_asks(self):
        """A deny reaches the model; an ask reaches the user, and the model
        never learns why the command was wrong."""
        for cmd, bg in (('make check | tail -5', False),
                        ('make check > c.log 2>&1; echo "EXIT=$?"', True),
                        ('make check; git push', False)):
            with self.subTest(cmd):
                out = self.run_hook({'tool_name': 'Bash', 'cwd': REPO,
                                     'tool_input': {'command': cmd,
                                                    'run_in_background': bg}})
                self.assertEqual(
                    'deny',
                    json.loads(out)['hookSpecificOutput']['permissionDecision'])

    def test_an_override_quoted_before_a_dollar_paren_arms_nothing(self):
        """Q175: bash 5.3.15 runs each quoted word below as a command, exit
        127, so only the two plain overrides lift the deny."""
        for cmd, want in (
                ('make check | tail', 'deny'),
                ('EXIT_STATUS_GUARD_OVERRIDE=$(echo x) true; make check | tail', ''),
                ("'EXIT_STATUS_GUARD_OVERRIDE=x' true; make check | tail", 'deny'),
                ("'EXIT_STATUS_GUARD_OVERRIDE='$(echo x) true; make check | tail",
                 'deny'),
                ("'EXIT_STATUS_GUARD_OVERRIDE'=$(echo x) true; make check | tail",
                 'deny'),
                ('"EXIT_STATUS_GUARD_OVERRIDE="$(echo x) true; make check | tail',
                 'deny'),
                ('\\EXIT_STATUS_GUARD_OVERRIDE=$(echo x) true; make check | tail',
                 'deny'),
                ("EXIT_STATUS_GUARD_OVERRIDE='a b'$(echo x) true; make check | tail",
                 '')):
            with self.subTest(cmd):
                out = self.run_hook({'tool_name': 'Bash', 'cwd': REPO,
                                     'tool_input': {'command': cmd}})
                got = out and json.loads(out)['hookSpecificOutput'][
                    'permissionDecision']
                self.assertEqual(want, got)

    def test_stays_silent_on_a_clean_command(self):
        out = self.run_hook({
            'tool_name': 'Bash', 'cwd': REPO,
            'tool_input': {'command': 'make check > tmp/c.log 2>&1; echo "EXIT=$?"'}})
        self.assertEqual('', out)

    def test_stays_silent_on_other_tools(self):
        out = self.run_hook({
            'tool_name': 'Read', 'cwd': REPO,
            'tool_input': {'file_path': '/etc/hosts'}})
        self.assertEqual('', out)

    def test_malformed_payload_does_not_break_the_tool(self):
        proc = subprocess.run([sys.executable, SCRIPT], input='not json',
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(0, proc.returncode)
        self.assertEqual('', proc.stdout.strip())

    def test_scratchpad_is_read_from_the_payload(self):
        """The wiring main() does: the payload's session id resolves to a path.

        Asserted through the process rather than against `scratch_dir`, because
        a payload field read under the wrong name would leave every unit test
        green and every suggested rewrite pointing at `tmp/`.
        """
        root = pg.scratch_root()
        if not root:
            self.skipTest('no per-user scratch root on this platform')
        made_root = not os.path.isdir(root)
        os.makedirs(root, mode=0o700, exist_ok=True)  # per-UID private
        # Concurrent suites share the root, so remove only what this run made.
        project = tempfile.mkdtemp(prefix='exit-status-guard-suite-', dir=root)
        session = 'exit-status-guard-suite-%d' % os.getpid()
        path = os.path.join(project, session, 'scratchpad')
        os.makedirs(path)
        try:
            out = self.run_hook({
                'tool_name': 'Bash', 'cwd': REPO, 'session_id': session,
                'tool_input': {'command': 'make check | tail -5'}})
        finally:
            shutil.rmtree(project)
            if made_root:
                try:
                    os.rmdir(root)
                except OSError:
                    pass
        reason = json.loads(out)['hookSpecificOutput']['permissionDecisionReason']
        self.assertIn(path + '/out.log', reason)

    def test_suggested_rewrite_needs_no_directory_that_may_not_exist(self):
        """No scratchpad in the payload, so the rewrite has to make its own."""
        out = self.run_hook({
            'tool_name': 'Bash', 'cwd': REPO,
            'tool_input': {'command': 'make check | tail -5'}})
        reason = json.loads(out)['hookSpecificOutput']['permissionDecisionReason']
        self.assertIn('mkdir -p tmp && cmd > tmp/out.log', reason)

    def test_background_flag_is_read_from_the_payload(self):
        cmd = 'make check > tmp/c.log 2>&1; echo "EXIT=$?"'
        base = {'tool_name': 'Bash', 'cwd': REPO}
        fg = self.run_hook(dict(base, tool_input={'command': cmd}))
        bg = self.run_hook(dict(base, tool_input={'command': cmd,
                                                  'run_in_background': True}))
        self.assertEqual('', fg)
        self.assertIn('task notification reports success', bg)


class TestSegmentation(unittest.TestCase):
    """The ported layer, exercised directly -- these are the parts whose failure
    mode is silent in both directions."""

    def segs(self, cmd):
        tokens, _, _ = pg.tokenize(cmd)
        return pg.split_segments(tokens)

    def test_heredoc_body_is_not_a_command(self):
        segs = self.segs("cat <<'EOF'\nmake check | tail\nEOF")
        heads = [' '.join(pg.head_words(s)) for s in segs]
        self.assertNotIn('make check', heads)

    def test_heredoc_inside_a_quoted_substitution_is_seen(self):
        """The bug in #23, at the layer it happened: the body was never stripped.

        Asserted on the stripped string rather than the verdict, because the
        verdict only turned on where the body's own quotes fell -- the same
        command went quiet or denied depending on where a line wrapped.
        """
        cmd = ('git commit -aqF "$(cat <<\'MSG\'\nsubject\n\n'
               'he asked "a question\nspanning lines" here\nMSG\n)" && git push')
        cleaned = pg.strip_heredoc_bodies(cmd)
        self.assertNotIn('spanning lines', cleaned)
        self.assertEqual('&&', pg.next_op(self.segs(cmd)[0].post_ops))

    def test_an_unquoted_delimiter_there_still_expands(self):
        """Seeing the heredoc is what makes its delimiter's quoting readable."""
        expanded = []
        pg.strip_heredoc_bodies('echo "$(cat <<MSG\nbody\nMSG\n)"', expanded)
        self.assertEqual(['body\nMSG\n'], expanded)
        expanded = []
        pg.strip_heredoc_bodies("echo \"$(cat <<'MSG'\nbody\nMSG\n)\"", expanded)
        self.assertEqual([], expanded)

    def test_an_unterminated_substitution_still_strips_the_body(self):
        """An unterminated `$(` is quiet, not a crash -- and still sees the heredoc.

        The old copy pre-scanned for the balanced `)` and gave up without one,
        leaving the body in place. The shared parser tracks context as it goes,
        so there is nothing to give up on: the body is dropped to end-of-input,
        which is what bash does with an unterminated heredoc. That is also the
        answer this guard wants -- `make check | tail` written inside a body is
        data, and a copy of it left in the cleaned text is precisely the false
        positive stripping bodies exists to prevent.
        """
        cmd = 'echo "$(cat <<EOF\nmake check | tail\nEOF'
        self.assertEqual('echo "$(cat <<EOF\n', pg.strip_heredoc_bodies(cmd))

    def test_redirect_targets_leave_the_head(self):
        segs = self.segs('make check > tmp/out.log 2>&1')
        self.assertEqual(['make check'],
                         [' '.join(pg.head_words(s)) for s in segs])

    def test_parens_are_transparent_to_the_next_operator(self):
        segs = self.segs('(cd sub && go test ./...) | tail')
        gate = [s for s in segs if pg.head_words(s)[:2] == ['go', 'test']][0]
        self.assertEqual('|', pg.next_op(gate.post_ops))

    def test_continuation_does_not_become_a_boundary(self):
        """The bug in #8: the `&&` was there, behind a newline that hid it."""
        segs = self.segs('make check \\\n  && git push')
        gate = segs[0]
        self.assertEqual(('&&',), gate.post_ops)
        self.assertEqual('&&', pg.next_op(gate.post_ops))

    def test_a_continuation_before_a_pipe(self):
        """The fold is upstream of every rule, so rule 1 sees through it too."""
        segs = self.segs('make check \\\n  | tail -5')
        self.assertEqual(['make check', 'tail -5'],
                         [' '.join(pg.head_words(s)) for s in segs])
        self.assertEqual('|', pg.next_op(segs[0].post_ops))

    def test_a_bare_newline_is_still_a_boundary(self):
        segs = self.segs('make check\ngit push')
        self.assertEqual('\n', pg.next_op(segs[0].post_ops))

    def test_arithmetic_expansion_is_one_word(self):
        """`$((rc|rc2))` holds no pipe: its parens are punctuation to shlex,
        and unmasked the `|` between them split the segment."""
        segs = self.segs('exit $((rc|rc2))')
        self.assertEqual(1, len(segs))
        self.assertEqual(['exit', pg.ARITHMETIC_WORD], segs[0].tokens)

    def test_arithmetic_is_masked_only_on_the_way_into_shlex(self):
        _, cleaned, _ = pg.tokenize('exit $((rc|rc2))')
        self.assertIn('$((rc|rc2))', cleaned)

    def test_a_spaced_substitution_is_not_arithmetic(self):
        segs = self.segs('out=$( (make check | tail -1) )')
        self.assertIn('|', [pg.next_op(s.post_ops) for s in segs])

    def test_a_quoted_paren_does_not_extend_the_arithmetic(self):
        segs = self.segs('echo $(( $(echo "(") )) ; make check')
        self.assertEqual([['echo', pg.ARITHMETIC_WORD], ['make', 'check']],
                         [s.tokens for s in segs])

    def test_arithmetic_in_single_quotes_is_left_to_shlex(self):
        segs = self.segs("echo '$((a|b))' && git push")
        self.assertEqual(['echo', '$((a|b))'], segs[0].tokens)

    def test_a_continuation_in_single_quotes_stays_literal(self):
        segs = self.segs("echo 'a\\\nb' && git push")
        self.assertEqual(['echo', 'a\\\nb'], segs[0].tokens)

    def test_operator_runs_split(self):
        tokens, _, _ = pg.tokenize('(cd x); make check')
        self.assertIn(')', tokens)
        self.assertIn(';', tokens)

    def test_pipe_stderr_operator_is_one_token(self):
        tokens, _, _ = pg.tokenize('make check |& tail')
        self.assertIn('|&', tokens)

    def test_wrappers_peel_to_the_real_command(self):
        for cmd, want in (('time make check', 'make check'),
                          ('sudo make install', 'make install'),
                          ('bash scripts/x.sh', 'scripts/x.sh'),
                          ('LC_ALL=C make check', 'make check'),
                          ('time LC_ALL=C make check', 'make check'),
                          ('sudo -u root -n make check', 'make check'),
                          ('env -i -C /tmp A=1 nohup make check', 'make check'),
                          ('command -v make', 'command -v make')):
            with self.subTest(cmd):
                segs = self.segs(cmd)
                self.assertEqual(want, ' '.join(pg.head_words(segs[0])))

    def test_unbalanced_quotes_defer(self):
        tokens, _, _ = pg.tokenize("make check 'unterminated")
        self.assertIsNone(tokens)


if __name__ == '__main__':
    unittest.main()
