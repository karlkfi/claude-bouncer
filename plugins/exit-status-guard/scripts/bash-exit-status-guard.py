#!/usr/bin/env python3
"""PreToolUse hook: deny when a command whose exit status IS the answer loses it.

Reads the hook JSON on stdin, emits a PreToolUse decision on stdout. Four ways
a status goes missing, all of which turn a failure into a green:

  1. Piped into a filter. A pipeline reports its LAST stage's status, so
     `make check 2>&1 | tail -30` reports `tail`'s 0, and recovering the
     gate's own status from the pipeline is not portable across shells.
  2. Backgrounded with something else running last. A `;`-list yields its last
     statement's status, so a backgrounded `cmd > log 2>&1; echo "EXIT=$?"`
     notifies `completed (exit code 0)` for a failed command.
  3. Sequenced before a state-changing command with `;` or a newline. The
     status is read correctly and then ignored: `make check; git push` pushes
     either way.
  4. Run inside a process substitution. `tail <(make check)` reads a file
     name, and bash reports the body's status to nothing.

Every verdict is a `deny`, never an `ask`. A deny's reason is shown to the
model, so the fix lands where the command gets rewritten; an ask goes to the
user and the model never sees the hint. The break-glass is a command prefix,
`EXIT_STATUS_GUARD_OVERRIDE=<reason> <command>` -- an environment assignment, because
that is the only form a PreToolUse hook can see (it reads the command string,
and the session cannot set a variable in the hook's own environment).

Gate patterns are matched against the HEAD of a shell segment, after leading
`VAR=val` assignments and `bash`/`sudo`/`time`-style wrappers are peeled, along
with the options of a command wrapper such as `sudo` and the `-p` and `--` of
the `time` keyword -- never against the raw command string. A raw-string
match also fires on every `git show`, `grep`, and commit message that merely
NAMES the command.

The shell analysis here -- heredoc bodies, comments, quote state, command
substitution, operator runs -- is ported from claude-workspace-guard's
bash-workspace-guard.py rather than written fresh. Hand-rolling a shell-grammar
scanner is the documented way this class of tool fails: silently, in both
directions.
"""
import sys, os, json, re, shlex, collections

# The parsing primitives every claude-bouncer guard shares. The copy under this
# plugin's `lib/` is vendored from the repository root; see scripts/sync-lib.py.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
from bouncer_parse import (                                    # noqa: E402
    ASSIGN_SUBSCRIPT, CHAIN_OPS, COMMENT_PRECEDERS, DUP, END_OPS,
    MAX_SUBST_DEPTH, PIPE_OPS, PUNCT_CHARS, QuoteTrackingLexer, REDIR,
    SEPARATORS, SH_KEYWORDS, _OPERATORS, is_assignment, is_operator,
    is_reserved_word, split_assignment,
    _consume_heredoc_body, _scan_backticks, _scan_dollar_paren, _skip_quoted,
    command_substitutions, glue_dollar_paren,
    process_substitutions, separate_keywords,
    note_discarded_writes, note_open_quote, readable_lines,
    split_operator_runs, strip_comments,
    strip_env_prefix, strip_heredoc_bodies, strip_sh_keywords,
)
from bouncer_stdin import shell_stdin_as_c  # noqa: E402
from bouncer_wrappers import WRAPPER_VALUE_OPTS, wrapper_option  # noqa: E402

# --- Ported from claude-workspace-guard (scripts/bash-workspace-guard.py) ----
# These carry the quote-state tracking and bracket counting. Kept structurally
# identical to their source so a fix there transfers by inspection.

# --- Segmentation -----------------------------------------------------------
# Everything below is this guard's own, and works on the token stream the ported
# layer produces -- flat list bookkeeping, no raw-text scanning.

# Words that precede a real command without changing whose status is at stake.
# `time` here is the program -- `/usr/bin/time`, or a quoted `"time"` -- since
# the reserved word is stripped before a wrapper is looked for. `xargs` and
# `flock` are absent: neither runs a gate as its one child (Q318).
WRAPPERS = frozenset({'sudo', 'nohup', 'command', 'exec', 'bash', 'sh', 'zsh',
                      'env', 'stdbuf', 'setsid', 'timeout', 'nice', 'time',
                      'ionice', 'chrt', 'taskset', 'doas', 'caffeinate'})

# Wrappers that take one operand between their options and the command:
# timeout's duration, chrt's priority, taskset's CPU mask.
OPERAND_WRAPPERS = frozenset({'timeout', 'chrt', 'taskset'})

# chrt's priority is optional for the policies that take none.
PRIORITY_RE = re.compile(r'^[+-]?\d+$')

# Wrappers that take `NAME=v` OPERANDS and assign from them. They receive their
# arguments after the shell has removed the quotes, so `env 'A=1' make` really
# does assign where a bare `'A=1' make` runs a program of that name (Q170) --
# which is why these two peel with `assigns_operand` while command position
# uses `is_assignment`. Measured on bash 5.3.15: `env 'A=1' bash -c 'echo $A'` prints
# 1, while `nohup`, `command`, `exec`, `stdbuf` and `setsid` all exit non-zero
# trying to execute a program called `A=1`. `sudo` is here on a warrant
# stronger than its own env policy, which needs a password to drive: the shell
# removes the quotes before sudo is executed, so `sudo A=1 cmd` and
# `sudo 'A=1' cmd` hand it byte-identical argv -- measured, `[A=1] [cmd]` for
# both. Sudo cannot tell the spellings apart, so whatever its policy does it
# does for both, and a guard answering them differently is wrong whichever
# answer is right.
ASSIGN_WRAPPERS = frozenset({'env', 'sudo'})


def assigns_operand(wrapper, word):
    """Whether an ASSIGN_WRAPPERS operand is an assignment rather than the command.

    Neither program applies bash's identifier rule, so `env FOO[0]=x`,
    `env 'a b=c'` and `env 1=x` all assign and run what follows (Q218). env
    takes any word holding `=`: GNU env 9.11 exports `=x` under an empty name
    and runs the command, where macOS env refuses it and runs nothing. sudo
    takes one that starts with neither `/` nor `=` (its `is_envar`).
    """
    if wrapper == 'env':
        return '=' in word
    return '=' in word and word[0] not in '/='

# Options that make a wrapper run no command, so the words behind it are names
# rather than a gate: `command -v make | head` looks make up and runs nothing.
# Short letters bundle (`sudo -kl` lists). sudo's lowercase `-k` is absent
# because it runs the command when given one.
RUN_NOTHING = {
    'command': (frozenset('vV'), frozenset()),
    'sudo': (frozenset('lveKUV'),
             frozenset({'--list', '--validate', '--edit', '--remove-timestamp',
                        '--other-user', '--version'})),
    # `doas -C config cmd` reports whether a rule permits cmd; `-L` clears.
    'doas': (frozenset('CL'), frozenset()),
}

# Shells take options that mean something else (`-e`, `-o pipefail`, `-c`), so
# only the shell word itself is peeled.
SHELL_WRAPPERS = frozenset({'bash', 'sh', 'zsh'})

# A segment: the tokens of one simple command, the operator run that follows it,
# and its paren-nesting depth. `post_ops` is a tuple rather than a single token
# because a group can close between a command and the operator that decides its
# fate: in `(cd x && go test ./...) | tail` the ops after `go test` are `)` then
# `|`, and it is the `|` that eats the status.
Seg = collections.namedtuple('Seg', 'tokens post_ops depth')


def next_op(ops):
    """The operator that decides what becomes of a segment's exit status.

    Parens are transparent: closing a subshell hands its last statement's status
    outward unchanged, so whatever follows the `)` is what actually consumes it.
    """
    for op in ops:
        if op not in ('(', ')'):
            return op
    return ''


# What stands in for a `$((…))` arithmetic expansion before shlex reads the
# command. Its parens are punctuation to shlex, so `exit $((rc|rc2))` tokenizes
# as `$(` `(` `(` `rc` `|` `rc2` `)` `)` and the `|` reads as a pipe ending in
# `rc2`, which carries no status. The expansion holds no command, so one word
# stands in for the whole of it.
ARITHMETIC_WORD = '$ARITHMETIC'


def mask_arithmetic(text):
    """Replace each `$((…))` bash would expand with ``ARITHMETIC_WORD``.

    Quote state is tracked the way `reads_var` tracks it: in single quotes the
    text is literal, and shlex keeps it inside its word without help. Only the
    `$((` spelling is masked -- `$( (…) )` is a substitution around a subshell,
    and a gate piped inside one is still a lost status.

    The close is found by `_scan_dollar_paren`, which tracks quotes and nested
    substitutions. Counted flat, the `"("` in `$(( $(echo "(") ))` left a paren
    open and the mask ran to end-of-string, hiding every command after it (Q339).
    """
    out = []
    i, n = 0, len(text)
    in_single = in_double = False
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            out.append(c)
            i += 1
            continue
        if c == '\\':
            out.append(text[i:i+2])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = True
            out.append(c)
            i += 1
            continue
        if c == '"':
            in_double = not in_double
            out.append(c)
            i += 1
            continue
        if text.startswith('$((', i):
            body, end = _scan_dollar_paren(text, i + 2)
            if body is None:                      # never closes: bash runs none
                out.append(text[i:])
                break
            out.append(ARITHMETIC_WORD)
            i = end
            continue
        if in_double and text.startswith('$(', i):
            # Its quotes are its own, so a `$((` in single quotes there is
            # text. The lexer holds the whole of it in one word.
            end = _skip_quoted(text, i)
            if end > 0:
                out.append(text[i:end])
                i = end
                continue
        out.append(c)
        i += 1
    return ''.join(out)


def tokenize(cmd):
    """(tokens, cleaned, heredoc_bodies); tokens is None when unparseable.

    ``cleaned`` is the command with comments and heredoc bodies removed -- the
    string the raw-text scans should read, so a `$PIPESTATUS` or a `$(…)` quoted
    inside a heredoc body is not mistaken for one the shell would evaluate.
    Arithmetic and process substitutions are masked only on the way into
    shlex: `cleaned` keeps both, so a `$PIPESTATUS` read inside one is still
    seen and a process substitution's body can still be found.
    """
    expanded = []
    # Heredoc bodies go first so an unbalanced quote inside one cannot throw off
    # strip_comments' own quote tracking for the rest of the command.
    cleaned = strip_comments(
        strip_heredoc_bodies(shell_stdin_as_c(cmd), expanded))
    try:
        # `\n` is made a punctuation char so a newline command boundary surfaces
        # as a token; it is otherwise eaten as whitespace, merging the commands
        # on either side. Quoted newlines stay inside their word token.
        lex = QuoteTrackingLexer(mask_arithmetic(mask_processes(cleaned)),
                                 posix=True,
                                 punctuation_chars=';()<>|&\n')
        lex.whitespace_split = True
        lex.whitespace = lex.whitespace.replace('\n', '')
        lex.commenters = ''
        tokens = separate_keywords(split_operator_runs(list(lex)))
    except ValueError:
        return None, cleaned, expanded            # unbalanced quotes -> defer
    return glue_dollar_paren(tokens), cleaned, expanded


def chain_fault(tokens):
    """The index of a chain operator with no command before it, or None.

    Bash rejects `a && && b`. A redirect alone is a command: `a && > f && b`.
    """
    chained = False
    for i, t in enumerate(tokens):
        chain = is_operator(t, CHAIN_OPS)
        if chain and chained:
            return i
        chained = chain
    return None


def split_segments(tokens):
    """Split a token stream into Segs, or return None when it will not parse.

    Redirect operators and their targets are dropped rather than collected: this
    guard checks no paths, and a target left in place would land in the head and
    stop `make check > log` from matching `^make`.
    """
    if chain_fault(tokens) is not None:
        return None
    items = []                                    # ('cmd', tokens) | ('op', text)
    depths = []
    cur, depth, i = [], 0, 0
    while i < len(tokens):
        t = tokens[i]
        if is_operator(t, SEPARATORS):
            if cur:
                items.append(('cmd', cur)); depths.append(depth)
                cur = []
            if t == ')':
                depth = max(0, depth - 1)
            items.append(('op', t)); depths.append(depth)
            if t == '(':
                depth += 1
            i += 1
            continue
        if is_operator(t, REDIR) or is_operator(t, DUP):
            # An fd number written immediately before a redirect operator
            # (`2>file`, `2>&1`) tokenizes as a bare digit that lands in `cur`;
            # pop it so it does not leak into the head.
            if cur and cur[-1].isdigit():
                cur.pop()
            if t in DUP:
                if i + 1 < len(tokens):
                    i += 2
                    continue
                i += 1
                continue
            if i + 1 < len(tokens):
                i += 2                            # skip the target / delimiter
                continue
            i += 1
            continue
        cur.append(t); i += 1
    if cur:
        items.append(('cmd', cur)); depths.append(depth)

    segs = []
    for idx, (kind, payload) in enumerate(items):
        if kind != 'cmd':
            continue
        post = []
        for j in range(idx + 1, len(items)):
            if items[j][0] != 'op':
                break
            post.append(items[j][1])
        segs.append(Seg(payload, tuple(post), depths[idx]))
    return segs


def wrapper_operands(wrapper, args, ended=None):
    """``args`` past the wrapper's own options, or None when one of them puts
    the wrapper in a mode that runs nothing. A `--` that ends the options is
    appended to ``ended`` when one is passed.

    A short word is walked a character at a time, and the walk stops at the
    first value-taking flag, because the rest of the word is its value:
    `sudo -uKarl` names a user and is not `-K`.
    """
    if wrapper in SHELL_WRAPPERS:
        return args
    value_flags = WRAPPER_VALUE_OPTS.get(wrapper, frozenset())
    quiet, quiet_long = RUN_NOTHING.get(wrapper, (frozenset(), frozenset()))
    while args and args[0].startswith('-'):
        tok = args[0]
        if tok == '--':
            if ended is not None:
                ended.append(tok)
            return args[1:]
        if tok == '-':
            # A lone `-` is `env -i`; to any other wrapper it is an operand.
            if wrapper != 'env':
                break
            args = args[1:]
            continue
        if tok.startswith('--'):
            if tok.split('=', 1)[0] in quiet_long:
                return None
        else:
            for char in tok[1:]:
                if char in quiet:
                    return None
                if '-' + char in value_flags:
                    break
        used, opt, value = wrapper_option(args, value_flags)
        args = args[used:]
        if (wrapper == 'env' and opt in ('-S', '--split-string')
                and value is not None and not set('$`') & set(value)):
            # `env -S STRING` runs the words STRING splits into, options and
            # assignments included, ahead of the operands after it (Q235).
            # A string that will not split is env's error, and stays a value.
            # One holding `$` or a backtick is only known at run time, and env
            # expands `${NAME}` in it itself: `env -S "$X" make check` runs
            # make when X is empty or `-i`, so it stays a value too.
            try:
                args = shlex.split(value) + args
            except ValueError:
                pass
    return args


def strip_keywords(tokens):
    """`strip_sh_keywords`, except that a `time` the strip stops behind on a
    word starting with `-` goes back to the wrapper walk (Q319). bash reads
    `time -p -p make` as the keyword running `-p`, but under `--posix` and in
    dash `time` before an option is `/usr/bin/time`, which runs make."""
    body = strip_sh_keywords(tokens)
    if body and body[0].startswith('-'):
        j = len(tokens) - len(body)
        while j and tokens[j - 1] in ('-p', '--'):
            j -= 1
        if j and tokens[j - 1] == 'time' and is_reserved_word(tokens[j - 1]):
            return tokens[j - 1:]
    return body


def peel_wrappers(tokens, assigned=None):
    """Strip reserved words, inline assignments, and wrapper commands with
    their options, in the order bash resolves them, until the real command
    word is first. The operands `env` and `sudo` assign from are appended to
    ``assigned`` when one is passed.

    Reserved words are stripped in command position only: behind a wrapper
    `time` is the program, so `command time -o log make` writes `log` and
    runs make."""
    tokens = strip_keywords(tokens)
    while True:
        tokens = strip_env_prefix(tokens)
        if tokens and os.path.basename(tokens[0]) in WRAPPERS:
            wrapper = os.path.basename(tokens[0])
            whole, ended = tokens, []
            rest = wrapper_operands(wrapper, tokens[1:], ended)
            if rest is None:
                return tokens
            tokens = rest
            if wrapper in OPERAND_WRAPPERS and tokens and (
                    wrapper != 'chrt' or PRIORITY_RE.match(tokens[0])):
                tokens = tokens[1:]
            if wrapper in ASSIGN_WRAPPERS:
                # Operand position, not command position: see ASSIGN_WRAPPERS.
                # sudo goes back to its options after each operand, so the two
                # interleave (`sudo A=1 -u root cmd`), and after `--` it
                # assigns nothing: `sudo -- A=1 cmd` runs a program `A=1` (Q275).
                while tokens and assigns_operand(wrapper, tokens[0]):
                    if wrapper == 'sudo' and ended:
                        return tokens
                    if assigned is not None:
                        assigned.append(tokens[0])
                    tokens = tokens[1:]
                    if wrapper == 'sudo' and tokens[:1] and tokens[0].startswith('-'):
                        tokens = wrapper_operands(wrapper, tokens, ended)
                        if tokens is None:
                            return whole
            continue
        return tokens


def head_words(seg):
    """The words a registry pattern is matched against, real command word first."""
    words = peel_wrappers(seg.tokens)
    return git_subcommand(words) if words[:1] == ['git'] else words


# git's global options, which go between `git` and the subcommand. The first
# set takes the next word; the long ones also take `=value`. Anything else
# there -- `--version`, `--html-path`, `--list-cmds=` -- runs no subcommand.
GIT_VALUE_OPTS = frozenset({'-C', '-c', '--git-dir', '--work-tree',
                            '--namespace', '--config-env', '--attr-source'})
GIT_FLAG_OPTS = frozenset({
    '-p', '--paginate', '-P', '--no-pager', '--bare', '--no-replace-objects',
    '--no-lazy-fetch', '--no-optional-locks', '--no-advice',
    '--literal-pathspecs', '--glob-pathspecs', '--noglob-pathspecs',
    '--icase-pathspecs'})


def git_subcommand(words):
    """``words`` with git's global options dropped, so the subcommand is second."""
    i = 1
    while i < len(words):
        name, eq, _ = words[i].partition('=')
        if words[i] in GIT_VALUE_OPTS:
            i += 2
        elif words[i] in GIT_FLAG_OPTS or (
                eq and name.startswith('--')
                and name in GIT_VALUE_OPTS | {'--exec-path'}):
            i += 1
        else:
            break
    return words[:1] + words[i:]


# Shell long options that take the next word as their argument.
SHELL_ARG_OPTS = frozenset({'--rcfile', '--init-file'})


def shell_c_body(tokens):
    """(prefix, body, pipefail) for a shell's `-c` call, else None.

    ``prefix`` is everything before the shell word -- reserved words, the
    assignments, the wrappers. The string is the shell's first operand
    whichever side of `-c` its other options sit: bash 5.3.15 runs `bash -c -o
    pipefail 'false | true'` with pipefail on and exits 1. ``pipefail`` is
    whether those options set it, since a child shell does not inherit the
    caller's.
    """
    words = peel_wrappers(tokens)
    at = len(tokens) - len(words)
    if (not words or at < 1 or list(tokens[at:]) != list(words)
            or os.path.basename(tokens[at - 1]) not in SHELL_WRAPPERS):
        return None
    runs = pipefail = False
    i = 0
    while i < len(words) and words[i].startswith(('-', '+')):
        w = words[i]
        i += 1
        if w in ('-', '--'):
            break
        if w in SHELL_ARG_OPTS:
            i += 1
        elif not w.startswith('--'):
            runs = runs or (w[0] == '-' and 'c' in w[1:])
            if 'o' in w[1:] or 'O' in w[1:]:
                if 'o' in w[1:] and words[i:i + 1] == ['pipefail']:
                    pipefail = w[0] == '-'
                i += 1
    if not runs or i >= len(words):
        return None
    return list(tokens[:at - 1]), words[i], pipefail


def splice_shell_bodies(segs, depth=0):
    """``segs`` with each shell `-c` call replaced by its body, as a subshell.

    A `-c` call exits with its body's status, so every rule here reads
    `bash -c 'make check' | tail` as `(make check) | tail`. The body starts
    from the pipefail the shell's own options give it, which a leading `set`
    stands in for; it is joined by `&&` because a `;` would start the
    statement `last_statement` reads.
    """
    out = []
    for seg in segs:
        found = shell_c_body(seg.tokens) if depth < MAX_SUBST_DEPTH else None
        inner = shell_segments(found[1], depth + 1) if found else None
        if not inner:
            out.append(seg)
            continue
        prefix, _, pipefail = found
        if prefix:
            out.append(Seg(prefix, ('(',), seg.depth))
        elif out:
            out[-1] = out[-1]._replace(post_ops=out[-1].post_ops + ('(',))
        level = seg.depth + 1
        out.append(Seg(['set', '-o' if pipefail else '+o', 'pipefail'],
                       ('&&',), level))
        body = [s._replace(depth=s.depth + level) for s in inner]
        body[-1] = body[-1]._replace(
            post_ops=body[-1].post_ops + (')',) + seg.post_ops)
        out.extend(body)
    return out


def shell_segments(text, depth=0):
    """The Segs of ``text`` with its shell `-c` bodies spliced in, or None."""
    segs = read_segments(text)[0]
    return splice_shell_bodies(segs, depth) if segs else segs


def read_segments(cmd):
    """(segs, cleaned, heredoc_bodies) of the lines bash runs of ``cmd``; segs
    is None when no line of it can be read."""
    cmd = readable_lines(cmd)
    tokens, cleaned, heredocs = tokenize(cmd)
    segs = split_segments(tokens) if tokens is not None else None
    if segs is None and tokens is not None:
        part = readable_lines(cmd, chain_fault)
        if part != cmd:
            tokens, cleaned, heredocs = tokenize(part)
            segs = split_segments(tokens) if tokens is not None else None
    return segs, cleaned, heredocs


# --- Registry ---------------------------------------------------------------

# Flags that make an invocation a capability probe rather than a run: the tool
# prints and exits without producing a result, so there is no status to lose and
# nothing for a pipe to swallow. Recognised structurally for every gate rather
# than as per-tool exempt patterns -- one of those would fix the tool it was
# reported against and leave the whole class.
#
# `-v` is deliberately absent: it is --version to `make` but verbose to
# `go test`, so exempting it would exempt `go test -v ./... | tail`, which is
# the bug this guard exists to catch. `make -v | head` stays denied, and
# `--version` is the way out of it.
#
# The word's role decides, not its spelling. A flag directly after an option is
# that option's value -- `git commit -m --help` commits -- and `version` is a
# probe only as the subcommand, so `git checkout version` still switches branch.
PROBE_FLAGS = frozenset({'--version', '--help', '-V', '-h', '--usage'})


def is_probe(words):
    """Whether ``words`` ask the tool about itself rather than run it."""
    if words[1:2] == ['version']:
        return True
    for prev, w in zip(words, words[1:]):
        if w in PROBE_FLAGS and not (
                prev.startswith('-') and prev not in PROBE_FLAGS
                and '=' not in prev):
            return True
    return False

# git prints a subcommand's option names for `git <sub> --git-completion-helper`
# and exits, but only when the helper is the sole argument: `git checkout b
# --git-completion-helper-all` exits 129, and `git commit -m
# --git-completion-helper` commits. So it is not a probe flag (Q350).
GIT_COMPLETION_HELPERS = frozenset({'--git-completion-helper', '--git-completion-helper-all'})

# Sub-subcommands that report state without changing any: their output is the
# point, so there is no status for a pipe to swallow and nothing for `&&` to
# gate. Recognised structurally for every gate, the same way probes are --
# `git stash list`, `git worktree list`, `gh release list`, and `kubectl rollout
# history` are one shape, and a per-tool exempt row fixes one and leaves the
# class (#19).
#
# `status` is deliberately absent: `kubectl rollout status` waits for a
# condition and reports it as an exit code, so a pipe really does swallow the
# answer. It stays a gate, and stays out of `mutators` by not being named there.
READ_WORDS = frozenset({'list', 'ls', 'show', 'view', 'history'})


def is_read(words):
    """Whether the subcommand path names a read verb.

    Only from the third word on: at the second, a read verb is as likely to be
    a `make` target or a branch name as a subcommand, and `make list` belongs in
    the registry where its Makefile can be read. The scan stops at the first
    flag, so an operand is never mistaken for a subcommand -- `git commit -m
    show` is a commit.
    """
    for i, word in enumerate(words):
        if i < 2:
            continue
        if word.startswith('-'):
            break
        if word in READ_WORDS:
            return True
    return False


# POSIX bracket classes, so a pattern copied from an ERE-based registry works
# here. Python's `re` has no `[[:space:]]`; left untranslated it silently becomes
# a character set of `:aceps` and the pattern matches the wrong things.
POSIX_CLASSES = {
    '[:space:]': r'\s', '[:blank:]': r' \t', '[:alnum:]': 'a-zA-Z0-9',
    '[:alpha:]': 'a-zA-Z', '[:digit:]': '0-9', '[:upper:]': 'A-Z',
    '[:lower:]': 'a-z', '[:xdigit:]': '0-9A-Fa-f', '[:word:]': r'\w',
}

OVERRIDE_VAR = 'EXIT_STATUS_GUARD_OVERRIDE'
# The 1.x spelling still works, undocumented. It is named in downstream repo
# docs and CLAUDE.md files that the rename does not reach.
OVERRIDE_VARS = (OVERRIDE_VAR, 'PIPE_GUARD_OVERRIDE')


def translate_posix(pattern):
    for name, repl in POSIX_CLASSES.items():
        pattern = pattern.replace(name, repl)
    return pattern


class Registry(object):
    """Compiled gate / exempt / mutator patterns.

    A pattern that does not compile is dropped rather than fatal: this runs on
    every Bash call, so a bad edit to the registry must degrade the guard, never
    break the tool. `errors` reports the rejects so the test suite can fail
    on them.
    """

    def __init__(self, data):
        self.errors = []
        self.gates = self._compile(data.get('gates') or [])
        self.exempt = self._compile(data.get('exempt') or [])
        self.mutators = self._compile(data.get('mutators') or [])
        self.restores = self._compile(data.get('restores') or [])

    def _compile(self, patterns):
        out = []
        for p in patterns:
            try:
                out.append(re.compile(translate_posix(p)))
            except re.error:
                self.errors.append(p)
        return out

    @staticmethod
    def _any(compiled, text):
        return any(r.search(text) for r in compiled)

    def _matches(self, patterns, words):
        """Whether ``words`` are a registered, non-exempt, non-probe invocation.

        All three screens apply to both lists. A probe prints and exits, and a
        read reports, so neither is a run whose status is at stake nor a state
        change. Where the read verb is not in the subcommand path -- `git tag
        --sort` lists as surely as `git stash list` does -- the split is made in
        the registry instead, by naming the write forms and leaving the rest
        unregistered (#11, #19).
        """
        if not words:
            return False
        head = ' '.join(words)
        if self._any(self.exempt, head) or not self._any(patterns, head):
            return False
        # Read from the parsed words rather than the joined head, so a flag
        # spelled inside a quoted argument stays one word: `git commit -m "bump
        # --version output"` is a commit, and still a gate.
        if is_probe(words):
            return False
        if len(words) == 3 and words[0] == 'git' and words[2] in GIT_COMPLETION_HELPERS:
            return False
        return not is_read(words)

    def is_gate(self, words):
        """Whether these words are a registered gate whose status is the answer:
        registered, not exempted, and not a capability probe."""
        return self._matches(self.gates, words)

    def is_mutator(self, words):
        """Whether these words are a registered state change, screened the same
        way -- a read is not a state change, and neither is a probe."""
        return self._matches(self.mutators, words)

    def is_restore(self, words):
        """Whether this state change reverts local state rather than publishing.

        Read only after `is_mutator` has already said yes, so the screens have
        run; what this adds is the direction of the change. `git reset --hard`
        undoes, `git push` announces.
        """
        return self._matches(self.restores, words)


DEFAULT_REGISTRY = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'exit-status-guard.json')

# Project registry names, newest first. A repo that still carries the 1.x name
# keeps its patterns; naming both is cheaper than a migration nobody runs.
PROJECT_REGISTRY_NAMES = ('exit-status-guard.json', 'pipe-guard.json')

REGISTRY_ENV_VARS = ('EXIT_STATUS_GUARD_REGISTRY', 'PIPE_GUARD_REGISTRY')


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def project_registry_path(cwd):
    """`.claude/exit-status-guard.json` under the project root, or None.

    CLAUDE_PROJECT_DIR is the root Claude Code resolved; the payload's cwd is
    the fallback for older CLIs. The 1.x filename is read when the current one
    is absent, so both are never merged and the new name wins outright.
    """
    root = os.environ.get('CLAUDE_PROJECT_DIR') or cwd
    if not root:
        return None
    for name in PROJECT_REGISTRY_NAMES:
        path = os.path.join(root, '.claude', name)
        if os.path.isfile(path):
            return path
    return None


def load_registry(cwd=''):
    """Shipped defaults, extended by the project's own file when present.

    A project file adds patterns rather than replacing them, so a repo that
    names one extra gate does not silently drop every default. `"replace": true`
    in that file opts into full control.
    """
    override = next((os.environ[v] for v in REGISTRY_ENV_VARS
                     if os.environ.get(v)), '')
    base = _read_json(override or DEFAULT_REGISTRY) or {}
    local = _read_json(project_registry_path(cwd) or '') or {}
    if local.get('replace'):
        merged = local
    else:
        merged = dict(base)
        for key in ('gates', 'exempt', 'mutators', 'restores'):
            merged[key] = list(base.get(key) or []) + list(local.get(key) or [])
    return Registry(merged)


# --- Rules ------------------------------------------------------------------

def truncate(s, n=70):
    return s if len(s) <= n else s[:n]


def reads_var(text, name, quotes=True):
    """Whether ``text`` reads `$NAME` or `${NAME…}` somewhere bash would expand it.

    Scans the raw string with quote state, because the distinction that matters
    is exactly the one shlex destroys: `'$PIPESTATUS'` in single quotes is
    literal text, `"${PIPESTATUS[0]}"` in double quotes is a real read.
    """
    i, n = 0, len(text)
    in_single = in_double = False
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if c == '\\':
            i += 2
            continue
        if quotes and c == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if quotes and c == '"':
            in_double = not in_double
            i += 1
            continue
        if c == '$':
            rest = text[i+1:]
            if rest.startswith('{'):
                rest = rest[1:]
            if rest.startswith(name) and not re.match(
                    r'[A-Za-z0-9_]', rest[len(name):len(name)+1] or ' '):
                return True
        i += 1
    return False


def pipefail_setting(words):
    """True or False when `set` turns pipefail on or off, else None.

    An `o` anywhere in an option word takes the next word as its name, so
    `set -euo pipefail` sets it and `set +o pipefail` clears it, while in
    `set -e pipefail` the word is a positional parameter.
    """
    if not words or words[0] != 'set':
        return None
    state, args, i = None, words[1:], 0
    while i < len(args):
        w = args[i]
        if w in ('-', '--') or not w.startswith(('-', '+')):
            break
        if 'o' in w[1:]:
            i += 1
            if args[i:i + 1] == ['pipefail']:
                state = w[0] == '-'
        i += 1
    return state


def pipefail_walk(segs, initial=False):
    """(per segment, at the end): whether pipefail is on when each segment runs
    -- where its pipe runs, for one a pipe follows -- and whether it is on
    after the last one.

    Read in order, so a `set` after a pipeline does nothing for it (Q148), and
    scoped to the subshell that ran it: `(set -o pipefail); make | tail` runs
    the pipe without it. ``initial`` is the state the text starts in -- a
    substitution body inherits the shell's options at its position (Q259).

    bash also forks without parens (Q263): a pipeline stage and a backgrounded
    list run apart, so `set -o pipefail | true` and `set -o pipefail &` set
    nothing here, and a `{ …; }`, `if`, loop or `case` piped or backgrounded is
    scoped like `( … )`.
    A function body is scoped too, and what it sets applies where the function
    is called.
    """
    opens, closes = compound_groups(segs)
    stack = [initial] * (segs[0].depth + 1 if segs else 1)
    frames, parens, funcs, out = [], [], {}, []
    for i, seg in enumerate(segs):
        out.append(stack[-1])
        for scoped, fname in opens.get(i, ()):
            frames.append([scoped, fname, len(stack), False])
            if scoped:
                stack.append(stack[-1])
        # `function f { set …` carries the body's first command in its words.
        words = head_words(seg._replace(tokens=seg.tokens[2:])
                           if seg.tokens[:1] == ['function'] else seg)
        setting = pipefail_setting(words)
        if setting is None and words and words[0] in funcs:
            setting = funcs[words[0]]
        if setting is not None and not runs_apart(segs, i):
            stack[-1] = setting
            if frames:
                frames[-1][3] = True
        for _ in range(closes.get(i, 0)):
            if not frames:
                break
            scoped, fname, height, touched = frames.pop()
            if touched and frames:
                frames[-1][3] = True
            if scoped and len(stack) == height + 1:
                value = stack.pop()
                if fname and touched:
                    funcs[fname] = value
        for op in seg.post_ops:
            if op in PIPE_OPS:
                # A pipe after a `)` is the enclosing shell's, so what the
                # group set inside does not reach it.
                out[-1] = stack[-1]
            elif op == '(':
                parens.append(len(stack))
                stack.append(stack[-1])
            elif op == ')' and len(stack) > 1:
                # A `case` pattern's `)` opened nothing, so it closes nothing.
                if frames and (not parens or parens[-1] < frames[-1][2]):
                    continue
                if parens:
                    parens.pop()
                stack.pop()
    return out, stack[-1]


def runs_apart(segs, i):
    """Whether ``segs[i]`` runs in a process bash forks for a pipeline stage or
    a backgrounded list, so nothing it sets reaches the commands after it.

    `&` backgrounds the whole `&&`/`||` list before it, so the walk follows the
    list to its end; a pipe binds tighter, so only this segment's own operator
    and the one before it make it a stage.
    """
    if i > 0 and next_op(segs[i - 1].post_ops) in PIPE_OPS:
        return True
    if next_op(segs[i].post_ops) in PIPE_OPS:
        return True
    j = i
    while next_op(segs[j].post_ops) in ('&&', '||') and j + 1 < len(segs):
        j += 1
    return next_op(segs[j].post_ops) == '&'


# The reserved words that open and close a compound command. Piped or
# backgrounded, any of them runs apart from the shell the way `{ …; }` does.
COMPOUND_OPENERS = frozenset({'{', 'if', 'while', 'until', 'for', 'select', 'case'})
COMPOUND_CLOSERS = frozenset({'}', 'fi', 'done', 'esac'})


def compound_groups(segs):
    """({open index: [(scoped, function name)]}, {close index: count}).

    A compound command is scoped when bash runs it apart from the shell --
    piped, or backgrounded -- or when it is a function body, which runs only
    when called. Its opener is a reserved word in a segment's leading run and
    its closer a segment of closers alone, so `if …; fi | true` is read the
    same way as `{ …; } | true`.
    """
    opens, closes, stack = {}, {}, []
    for i, seg in enumerate(segs):
        toks = list(seg.tokens)
        fname = None
        if toks[:1] == ['function'] and len(toks) > 1:
            fname, toks = toks[1], toks[2:]
        elif (i > 0 and segs[i - 1].post_ops[:2] == ('(', ')')
              and len(segs[i - 1].tokens) == 1):
            fname = segs[i - 1].tokens[0]
        k = 0
        while (k < len(toks) and toks[k] not in COMPOUND_CLOSERS
               and (toks[k] in SH_KEYWORDS or toks[k] in COMPOUND_OPENERS)):
            if toks[k] in COMPOUND_OPENERS:
                stack.append((i, fname))
                fname = None
            k += 1
        if toks and all(t in COMPOUND_CLOSERS for t in toks):
            for _ in toks:
                if not stack:
                    break
                start, name = stack.pop()
                scoped = bool(name) or runs_apart(segs, i) or (
                    start > 0 and next_op(segs[start - 1].post_ops) in PIPE_OPS)
                opens.setdefault(start, []).append((scoped, name))
                closes[i] = closes.get(i, 0) + 1
    for start in opens:
        opens[start].reverse()
    return opens, closes


def pipefail_before(prefix, initial):
    """Whether pipefail is on where ``prefix`` ends, or False when unsure.

    ``prefix`` is the command text up to a substitution, so it can stop inside
    the double quotes around one (`out="$(…)"`); closing the quote is the one
    repair tried. Anything else that will not parse keeps today's deny.
    """
    for text in (prefix, prefix + '"'):
        tokens = tokenize(text)[0]
        if tokens is not None:
            segs = split_segments(tokens)
            if segs is None:
                return False
            return pipefail_walk(segs, initial)[1] if segs else initial
    return False


def sets_errexit(segs):
    """Whether any segment turns on errexit: `set -e`, a cluster holding `e`
    (`set -euo pipefail`), or `set -o errexit`.

    Read only to explain a denial, never to suppress one -- see ERREXIT_NOTE.
    """
    for seg in segs:
        words = head_words(seg)
        if not words or words[0] != 'set':
            continue
        args = words[1:]
        for i, w in enumerate(args):
            if w == '--':
                break
            if not w.startswith('-') or w == '-':
                continue
            if 'e' in w[1:]:
                return True
            if 'o' in w[1:] and args[i + 1:i + 2] == ['errexit']:
                return True
    return False


def has_override(segs):
    """Whether a segment carries the break-glass assignment with a reason.

    An empty value does not count: the point of the prefix is that the caller
    has to say why, and a bare `EXIT_STATUS_GUARD_OVERRIDE= <command>` would be
    the switch-it-off form.

    Only the LEADING assignment run of a segment is read, which is what makes
    the name asymmetric: a real assignment sits in command position, while the
    name quoted in a commit message or echoed into a pipe is an argument and
    disables nothing. An operand `env` or `sudo` assigns from counts too
    (Q270), since the wrapper sets it, and its name is read verbatim: either
    one exports `NAME[0]=r` or `NAME+=r` under that literal name.
    """
    for seg in segs:
        operands = []
        peel_wrappers(seg.tokens, operands)
        for tok in operands:
            name, _, value = tok.partition('=')
            if name in OVERRIDE_VARS and value.strip():
                return True
        for tok in strip_sh_keywords(seg.tokens):
            if not is_assignment(tok):
                break                             # past the assignment run
            # `NAME+=reason` is an assignment in command position too (Q174).
            # `NAME[0]=reason` sets no NAME, so it does not arm (Q214).
            name, form, value = split_assignment(tok)
            if name in OVERRIDE_VARS and form != ASSIGN_SUBSCRIPT \
                    and value.strip():
                return True
    return False


def status_source(segs, idx):
    """The segment whose exit status the operator after ``segs[idx]`` consumes.

    Walks back over segments with no command word of their own -- a `}` closing
    a brace group, a `fi`, a `done`. A `)` is an operator rather than a word, so
    a subshell needs no special case: the segment before the `)` is already the
    last statement inside it, which is the status a pipe on the outside reads.
    """
    while idx >= 0:
        if head_words(segs[idx]):
            return segs[idx]
        idx -= 1
    return None


def piped_gate(segs, reg, initial=False):
    """The head of the first gate whose status a pipe swallows, or ''."""
    pipefail = pipefail_walk(segs, initial)[0]
    for i, seg in enumerate(segs):
        if next_op(seg.post_ops) not in PIPE_OPS:
            continue
        if pipefail[i]:
            continue
        src = status_source(segs, i)
        if src is None:
            continue
        words = head_words(src)
        if reg.is_gate(words):
            return ' '.join(words)
    return ''


def carries_status(chain, reg, pipefail=False):
    """Whether a failing gate could still surface as this statement's status.

    ``chain`` alternates segments and the operators between them. Anything
    unrecognised counts as carrying, so an unfamiliar shape gets silence rather
    than a guess.

    Evaluated left to right, which is the association bash uses: in
    `a && b || c` the `||` sees `(a && b)` as its left side. `&&` lets either
    side be the last to run, so either can carry a failure out; `||` and `|`
    yield only their right side's status, and `|` under ``pipefail`` either.
    """
    if not chain:
        return True
    acc = _seg_carries(chain[0], reg)
    for i in range(1, len(chain) - 1, 2):
        rhs = _seg_carries(chain[i + 1], reg)
        either = chain[i] == '&&' or (pipefail and chain[i] in PIPE_OPS)
        acc = (acc or rhs) if either else rhs
    return acc


def _seg_carries(seg, reg):
    words = head_words(seg)
    if not words:
        return True                               # a bare assignment or `}`
    # `exit $rc` is the documented fix, and a literal `exit 0` is a deliberate
    # discard -- the escape hatch for a background call whose status genuinely
    # does not matter.
    if words[0] == 'exit':
        return True
    return reg.is_gate(words)


def ending_amp(segs):
    """Index of the segment whose `&` ends ``segs``, or None.

    A `}`, `fi`, `done` or `esac` after a `&` is no statement of its own.
    """
    end = len(segs) - 1
    while end > 0 and next_op(segs[end].post_ops) != '&' \
            and COMPOUND_CLOSERS.issuperset(segs[end].tokens):
        end -= 1
    return end if end >= 0 and next_op(segs[end].post_ops) == '&' else None


def forked_segments(segs):
    """The segments that a `&` backgrounds, in order.

    A `&` covers the `&&`/`||` list it ends, inside the group it stands in.
    ``lists`` holds where the list being read starts and whether a `(` opened
    it, one per open group: the `)` after a `case` pattern closes nothing.
    A function's body runs where it is called, so where a `&` covers a call to
    one defined here, every segment counts.
    """
    lists, forked = [(0, True)] * (1 + segs[0].depth), set()

    def leave(paren):
        if len(lists) > 1 and lists[-1][1] == paren:
            lists.pop()

    def restart(i):
        lists[-1] = (i, lists[-1][1])

    for i, seg in enumerate(segs):
        words = list(seg.tokens)
        for k, t in enumerate(words):
            if t in COMPOUND_OPENERS:
                if words[k + 2:k + 4] == ['in', 'esac']:
                    break                         # a `case` with no branches
                lists.append((i, False))
            elif t in COMPOUND_CLOSERS:
                leave(False)
            elif t in ('then', 'do', 'else', 'elif'):
                restart(i)
            elif t not in SH_KEYWORDS and not (
                    t in ('-p', '--') and not strip_sh_keywords(words[:k + 1])):
                break
        before = ''
        for op in seg.post_ops:
            if op == '(':
                lists.append((i + 1, True))
            elif op == ')':
                leave(True)
            elif op == '\n' and (before in PIPE_OPS or before in ('&&', '||')):
                continue                          # the list goes on
            elif op in END_OPS:
                if op == '&':
                    forked.update(range(lists[-1][0], i + 1))
                restart(i + 1)
            before = op
    named = {seg.tokens[-1] for seg in segs
             if seg.tokens and seg.post_ops[:2] == ('(', ')')}
    named |= {b for seg in segs for a, b in zip(seg.tokens, seg.tokens[1:])
              if a == 'function'}
    if any(t in named for i in forked for t in head_words(segs[i])[:1]):
        return segs
    return [segs[i] for i in sorted(forked)]


def last_statement(segs):
    """(chain, backgrounded) for the statement whose status the call reports.

    The statement is everything after the last `;`, newline, or `&` at any
    depth: a `;` inside a trailing subshell ends the sub-statement whose status
    the subshell itself yields, which is the same question one level down.
    """
    amp = ending_amp(segs)                        # a trailing `&` forks the tail
    if amp is not None:
        segs = segs[:amp + 1]
    start = 0
    for i, seg in enumerate(segs[:-1]):
        if next_op(seg.post_ops) in END_OPS:
            start = i + 1
    chain = []
    for i in range(start, len(segs)):
        if chain:
            chain.append(next_op(segs[i - 1].post_ops))
        chain.append(segs[i])
    return chain, amp is not None


def first_gate(segs, reg):
    for seg in segs:
        words = head_words(seg)
        if reg.is_gate(words):
            return ' '.join(words)
    return ''


def lost_background_status(segs, background, reg):
    """The head of a gate whose status never reaches the caller, or ''.

    A `;`-list yields its last statement's status, so a backgrounded
    `make check > log 2>&1; echo "EXIT=$?"` notifies exit 0 for a failed gate --
    the same false green as the pipe, arriving by a different route. A trailing
    `&` is the other spelling and loses the status of what a `&` covers even in
    the foreground. Any other gate runs in the foreground, so the rest of the
    statement decides, as it does with no `&`.

    Foreground calls are otherwise silent by construction: there the trailing
    echo prints the real status where it can be read, which is the documented
    correct form.
    """
    if not segs:
        return ''
    chain, trailing_amp = last_statement(segs)
    if trailing_amp:
        gate = first_gate(forked_segments(segs), reg)
        if gate:
            return gate
    if not background:
        return ''
    # A closer says nothing of its group's status. Behind a `&` that is 0.
    unread = trailing_amp and any(
        COMPOUND_CLOSERS.issuperset(seg.tokens) for seg in chain[::2])
    if carries_status(chain, reg) and not unread:
        return ''
    return first_gate(segs, reg)


# A segment that is nothing but `NAME=$?`. Requiring the whole segment is what
# separates a capture from an inline assignment: `rc=$? make check` sets `rc`
# for the duration of one command and leaves nothing a later segment can read.
CAPTURE_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)=\$\?$')


def status_captured(segs, gate_at, mutator_at):
    """The variable a `$?` capture between the gate and the mutator names, or ''.

    Top-level only: a capture inside a subshell dies with it, so `$rc` outside is
    empty and the recheck it appears to feed tests nothing.
    """
    for seg in segs[gate_at + 1:mutator_at]:
        if seg.depth != 0 or len(seg.tokens) != 1:
            continue
        m = CAPTURE_RE.match(seg.tokens[0])
        if m:
            return m.group(1)
    return ''


def status_rechecked(segs, mutator_at, var):
    """Whether any segment after the mutator reads ``var``.

    Reading is enough, the same way a foreground `echo "EXIT=$?"` is: the status
    reaches somewhere it can be acted on. shlex has already removed the quoting,
    so the tokens are scanned as plain text.
    """
    return any(reads_var(' '.join(seg.tokens), var, quotes=False)
               for seg in segs[mutator_at + 1:])


def restore_form(segs, reg, words, gate_at, mutator_at):
    """Whether this mutator is the capture-and-restore rewrite SEQUENCED_REASON
    hands over, rather than a state change the gate should have gated.

    `cmd > <LOG> 2>&1; rc=$?; restore; [ "$rc" -ne 0 ] || exit 1` is what the
    deny recommends for a gate whose failure is the assertion, and a restore
    that is itself a registry mutator -- `git reset --hard`, `kubectl delete` --
    tripped rule 3 on the way back, so the suggestion was denied a second time
    (Q106). All three conditions are required. Dropping the restore screen would
    silence `make check > log; rc=$?; git push; [ "$rc" -ne 0 ] || exit 1`, and
    capturing a status does not make a push conditional on it.
    """
    if not reg.is_restore(words):
        return False
    var = status_captured(segs, gate_at, mutator_at)
    return bool(var) and status_rechecked(segs, mutator_at, var)


# The commands that test a value and answer with their status. `(( rc == 0 ))`
# reads the name bare and tokenizes as a subshell, so it is not one of them.
STATUS_TESTS = frozenset({'[', '[[', 'test'})


def tested_form(segs, gate_at, mutator_at):
    """Whether this mutator hangs off a test of the gate's captured status.

    `cmd > <LOG> 2>&1; rc=$?; …; [ "$rc" -eq 0 ] && publish` is the restore
    form with the order reversed: the status is captured, tested, and the
    mutation is joined to the test with `&&`. Walks back from the mutator over
    the unbroken `&&` chain that reaches it -- bash associates left to right,
    so every command in that chain ran only because the ones before it passed
    -- looking for a `[`, `[[`, or `test` that reads the capture. Any other
    operator on the way back ends the search: `[ "$rc" -eq 0 ]; git push`
    reads the status and ignores it, and `[ "$rc" -eq 0 ] && ok || git push`
    publishes on the failure.
    """
    var = status_captured(segs, gate_at, mutator_at)
    if not var:
        return False
    if exits_on_failure(segs, var, gate_at, mutator_at):
        return True
    j = mutator_at - 1
    while j >= 0 and next_op(segs[j].post_ops) == '&&':
        tokens = segs[j].tokens
        if tokens and tokens[0] in STATUS_TESTS and reads_var(
                ' '.join(tokens), var, quotes=False):
            return True
        j -= 1
    return False


# A comparison of the capture with 0 that holds when the gate passed, or when
# it failed. Any other test -- `-gt`, a `!`, a comparison with 1 -- is neither.
PASSED_OPS = frozenset({'-eq', '=', '=='})
FAILED_OPS = frozenset({'-ne', '!='})


def status_verdict(tokens, var):
    """'passed' or 'failed' for a `[ "$var" -eq 0 ]`-style test, else ''."""
    if not tokens or tokens[0] not in STATUS_TESTS:
        return ''
    close = {'[': ']', '[[': ']]'}.get(tokens[0])
    if close and tokens[-1] != close:
        return ''
    body = tokens[1:-1] if close else tokens[1:]
    if len(body) != 3 or {body[0], body[2]} not in (
            {'$' + var, '0'}, {'${%s}' % var, '0'}):
        return ''
    return ('passed' if body[1] in PASSED_OPS
            else 'failed' if body[1] in FAILED_OPS else '')


def exits_on_failure(segs, var, gate_at, mutator_at):
    """Whether a top-level statement between the capture and the mutator exits
    when the captured
    status is a failure: `[ "$rc" -eq 0 ] || exit 1`, `[ "$rc" -ne 0 ] && exit
    1`, or `if [ "$rc" -ne 0 ]; then exit 1; fi` (Q351).

    `exit` only: a `return` outside a function prints an error and the command
    carries on. Outside every compound and subshell, since an `exit` in either
    does not stop the mutator.
    """
    ends = (';', '\n')
    nest = 0
    captured = False
    for k in range(gate_at + 1, mutator_at):
        if not captured:
            captured = segs[k].depth == 0 and segs[k].tokens == [var + '=$?']
            continue
        toks, seg = segs[k].tokens, segs[k]
        starts = next_op(segs[k - 1].post_ops) in ends
        later = segs[k + 1:mutator_at]
        if nest == 0 and seg.depth == 0 and starts and later and all(
                s.depth == 0 for s in later[:3]):
            op, exit_seg = next_op(seg.post_ops), later[0]
            exits = (head_words(exit_seg)[:1] == ['exit']
                     and next_op(exit_seg.post_ops) in ends)
            verdict = status_verdict(toks, var)
            if exits and ((op == '||' and verdict == 'passed')
                          or (op == '&&' and verdict == 'failed')):
                return True
            if (toks[:1] == ['if'] and op in ends
                    and status_verdict(toks[1:], var) == 'failed'
                    and exit_seg.tokens[:1] == ['then'] and exits
                    and len(later) > 1 and later[1].tokens == ['fi']
                    and next_op(later[1].post_ops) in ends):
                return True
        if toks and all(t in COMPOUND_CLOSERS for t in toks):
            nest -= len(toks)
        else:
            nest += sum(1 for t in toks[:2] if t in COMPOUND_OPENERS)
    return False


def source_index(segs, idx):
    """The index of `status_source(segs, idx)`, or -1."""
    while idx >= 0 and not head_words(segs[idx]):
        idx -= 1
    return idx


def condition_fates(segs):
    """{index: closer index or None} for each statement whose `;` closes a
    condition or a branch of an `if`, `while` or `until` rather than
    sequencing it before the next statement.

    In `if make check; then git push; fi` the `;` hands the check's status to
    `then`, which consumes it, so nothing after the `;` runs whatever the check
    returned (Q281). None marks a status consumed outright. A closer index
    marks one that surfaces where the compound ends instead: an `if` whose
    failure path falls through without exiting yields 0, and a `while` ends on
    its condition failing, so `if make check; then :; fi; git push` pushes on
    a failed check exactly as `make check; git push` does. A branch's last
    statement surfaces there too -- `then make check; else git merge --abort`
    never runs the abort after the check.

    `for`, `select`, `case` and `{ … }` are left as they are read today. A
    negated condition is recognised only where the `!` leads the condition's
    last statement.
    """
    fates, stack = {}, []
    for i, seg in enumerate(segs):
        toks = seg.tokens
        if toks and all(t in COMPOUND_CLOSERS for t in toks):
            for _ in toks:
                if not stack:
                    break
                frame = stack.pop()
                if frame['kind'] != 'other':
                    _end_branch(segs, frame, i)
                    _settle(frame, i, fates)
            continue
        k = 0
        while k < len(toks) and (toks[k] in SH_KEYWORDS or toks[k] in COMPOUND_OPENERS):
            word, top = toks[k], stack[-1] if stack else None
            if word in ('if', 'while', 'until'):
                stack.append({'kind': word, 'phase': 'cond', 'exits': False,
                              'conds': [], 'branches': [], 'lasts': []})
            elif word in COMPOUND_OPENERS:
                stack.append({'kind': 'other'})
            elif not top or top['kind'] == 'other':
                pass
            elif word in ('then', 'do') and top['phase'] == 'cond':
                at = source_index(segs, i - 1)
                if at >= 0:
                    lead = list(segs[at].tokens)
                    neg = '!' in lead[:len(lead) - len(strip_sh_keywords(lead))]
                    top['conds'].append((at, neg, len(top['branches'])))
                top['phase'], top['exits'] = 'then', False
            elif word in ('elif', 'else') and top['phase'] != 'cond':
                _end_branch(segs, top, i)
                top['phase'], top['exits'] = ('cond' if word == 'elif' else 'else'), False
            k += 1
        prev_op = next_op(segs[i - 1].post_ops) if i else ''
        words = head_words(seg)
        if (stack and stack[-1]['kind'] != 'other' and words
                and words[0] in ('exit', 'return') and prev_op not in CHAIN_OPS):
            stack[-1]['exits'] = True
    return fates


def _end_branch(segs, frame, i):
    """Close the branch that ends before ``segs[i]``: its last statement's
    status is the compound's, which surfaces at the closer."""
    at = source_index(segs, i - 1)
    if at >= 0:
        frame['lasts'].append(at)
    frame['branches'].append((frame['phase'], frame['exits']))


def _settle(frame, closer, fates):
    """Record in ``fates`` where each condition and branch of a closed
    compound sends its status.

    A condition is consumed when the branch a failure runs exits, or when the
    loop it tests ends on success; otherwise it surfaces at the closer.
    """
    for at in frame['lasts']:
        fates[at] = closer
    branches = frame['branches']
    for at, neg, nth in frame['conds']:
        if frame['kind'] == 'if':
            # A failed check runs its own `then` when negated, and otherwise
            # the `else` right after that `then`. A later `elif`, or no
            # failure branch at all, falls through.
            fail = nth if neg else nth + 1
            consumed = (fail < len(branches) and branches[fail][1]
                        and (neg or branches[fail][0] == 'else'))
        else:
            consumed = (frame['kind'] == 'while') == neg
        fates[at] = None if consumed else closer


def sequenced_mutation(segs, reg):
    """(gate, mutator, separator) when a gate is sequenced before a
    state-changing command with `;` or a newline rather than `&&`, or
    ('', '', '').

    `make check; git push` reads the gate's status correctly and then ignores
    it: the push runs whatever the check did. The gate has to be a top-level
    statement -- inside a subshell the sequence is that subshell's own business
    -- but a subshell is one, and its status is its last command's, so the gate
    in `(make check); git push` counts (Q277). A mutator counts at any depth,
    since `make check; (git push)` pushes all the same. Only a
    `;`/newline separator counts, since `&&` is the form that already gates. The
    separator comes back because the reason names it, and says where the `&&`
    goes when a heredoc is what left the newline.

    A restore in the capture-and-recheck form is skipped rather than returned,
    so a publish later in the same command is still caught: in
    `make check > log; rc=$?; git reset --hard; git push; [ "$rc" -ne 0 ]` the
    reset is the recommended rewrite and the push is the defect. The skip is a
    `continue` rather than a fall-through, because most restores are gates too
    -- letting one become the gate would restart the capture search after it,
    and a two-step teardown would then deny on its second step. A mutator that
    hangs off a test of the capture (`[ "$rc" -eq 0 ] && git push`) is skipped
    the same way.

    A `;` that closes an `if`, `while` or `until` condition, or one of its
    branches, sequences nothing: the status goes where `condition_fates` says,
    and a gate it surfaces at a closer is sequenced from there.
    """
    fates = condition_fates(segs)
    surfaced = collections.defaultdict(list)
    for at, closer in fates.items():
        if closer is not None:
            surfaced[closer].append(at)
    gate, gate_at, sep = '', -1, ''
    for i, seg in enumerate(segs):
        words = head_words(seg)
        if gate_at >= 0 and i > gate_at and reg.is_mutator(words):
            if not (restore_form(segs, reg, words, gate_at, i)
                    or tested_form(segs, gate_at, i)):
                return gate, ' '.join(words), sep
            continue
        # Closing every group it sits in makes it the status they all yield.
        if seg.post_ops.count(')') < seg.depth:
            continue
        op = next_op(seg.post_ops)
        if op not in (';', '\n'):
            continue
        for at in ([] if i in fates else [i]) + surfaced[i]:
            gate_words = head_words(segs[at])
            if reg.is_gate(gate_words):
                gate, gate_at, sep = ' '.join(gate_words), i, op
    return '', '', ''


# What stands in for a `<(…)` or `>(…)` before shlex reads the command: the
# file name bash hands the command around it. Unmasked, `<` reads as a
# redirect whose target is the `(`, and the body's words join the enclosing
# command -- so a `set -o pipefail` inside it was read as `cat`'s operand.
# The body is judged on its own, from ``process_substitutions``.
PROCESS_WORD = '/dev/fd/63'


def mask_processes(text):
    """Replace each process substitution bash would run with ``PROCESS_WORD``."""
    spans = []
    process_substitutions(text, spans=spans)
    for start, end in reversed(spans):
        text = text[:start] + PROCESS_WORD + text[end:]
    return text


def procsub_gate(bodies, segs, reg):
    """The head of a gate run inside a `<(…)` or `>(…)`, or ''.

    The command around one reads a file name, so `tail <(make check)` exits 0
    on a failed check. Only a registered gate counts: `diff <(sort a) <(sort b)`
    is how a comparison is written, and its bodies carry no verdict. A body
    that prints `$?` hands the status on in the stream, and `wait $!` is bash's
    one way to collect it (5.1+), so either one leaves the call alone.
    """
    if any(head_words(seg)[:1] == ['wait'] and any('$!' in t for t in seg.tokens)
           for seg in segs):
        return ''
    for body in bodies:
        if '$?' in body:
            continue
        inner = shell_segments(body)
        if inner:
            gate = first_gate(inner, reg)
            if gate:
                return gate
    return ''


# What stands in for the `$(…)` or backtick substitution numbered after it, so
# the command around one segments with the substitution as a single word.
SUBST_WORD = '$SUBSTITUTION'
SUBST_RE = re.compile(re.escape(SUBST_WORD) + r'(\d+)_')


def fold_arrays(tokens):
    """Join each `NAME=(` … `)` compound assignment into one word, whose
    parens would otherwise split it into segments of their own. A quoted `")"`
    is an element, not the close (Q343)."""
    out, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        if (t.endswith('=') and i + 1 < len(tokens)
                and is_operator(tokens[i + 1], ('(',)) and is_assignment(t)):
            j = i + 2
            while j < len(tokens) and not is_operator(tokens[j], (')',)):
                j += 1
            out.append('%s(%s)' % (t, ' '.join(tokens[i + 2:j])))
            i = j + 1
            continue
        out.append(t)
        i += 1
    return out


def operand_gate(cleaned, spans, bodies, states, reg):
    """The head of a gate whose `$(…)` is an operand of a command, or ''.

    A substitution's status is the command's only where the command is
    assignments alone, and then only the last one's: `x=$(make check)`
    returns make's, while `echo "$(make check)"`, `local x=$(make check)`
    and `$(make check) cmd` return the status of what runs around it (Q291).
    ``states`` is whether pipefail is on at each span. A body that reads `$?`
    hands the status on in its output, as it does for `procsub_gate`.
    """
    for k in range(len(spans) - 1, -1, -1):
        start, end = spans[k]
        cleaned = '%s%s%d_%s' % (cleaned[:start], SUBST_WORD, k, cleaned[end:])
    tokens = tokenize(cleaned)[0]
    segs = split_segments(fold_arrays(tokens)) if tokens is not None else None
    for seg in segs or ():
        words = strip_sh_keywords(seg.tokens)
        held = [int(k) for w in words for k in SUBST_RE.findall(w)]
        if held and all(is_assignment(w) for w in words):
            held.pop()
        for k in held:
            if '$?' in bodies[k]:
                continue
            inner = shell_segments(bodies[k])
            if not inner:
                continue
            chain = last_statement(inner)[0]
            gate = first_gate(chain[::2], reg)
            if gate and carries_status(chain, reg,
                                       pipefail_walk(inner, states[k])[1]):
                return gate
    return ''


# --- Reasons ----------------------------------------------------------------

# Each suggested rewrite names a log file, and a suggestion that does not run is
# worse than none: the session reading it has just been denied and is copying
# verbatim. `tmp/` is a build-output name -- commonly gitignored, so absent from
# a fresh checkout or a new worktree -- and the redirect then fails before the
# gate ever runs. So the path is resolved per call: the session's scratchpad
# when it is really there, and otherwise a form that creates its own directory.
LOG_PLACEHOLDER = '<LOG>'
MKDIR_PLACEHOLDER = '<MKDIR>'

SCRATCH_ROOT = '/tmp/claude-%d'
SESSION_ID_RE = re.compile(r'[A-Za-z0-9_-]+')


def scratch_root():
    """The per-user root Claude Code puts session directories under, or ''.

    POSIX only. Windows has no `os.getuid()` and puts the root under the
    per-user temp dir, whose backslashes would need converting before they could
    go in a bash redirect -- so the mkdir form is the answer there instead.
    `hasattr` is the discriminator rather than `os.name` because the missing
    call is the actual condition.
    """
    return SCRATCH_ROOT % os.getuid() if hasattr(os, 'getuid') else ''


def scratch_dir(session_id, root=None):
    """This session's scratchpad directory, or '' when it is not found.

    Claude Code lays it out as `<root>/<project-slug>/<session id>/scratchpad`.
    The slug encoding is undocumented and differs between a worktree and the
    main checkout, so the project dir is located by scanning ``root`` for the
    child that already holds this session -- ground truth from the filesystem,
    the way workspace-guard's `claude_session_project_dir` does it. A listdir
    and isdir scan only; nothing is read, and a layout that moves underneath
    this returns '' rather than a path that is not there.
    """
    if root is None:
        root = scratch_root()
    if not root or not SESSION_ID_RE.fullmatch(session_id or ''):
        return ''
    try:
        slugs = os.listdir(root)
    except OSError:
        return ''
    for slug in slugs:
        path = os.path.join(root, slug, session_id, 'scratchpad')
        try:
            if os.path.isdir(path):
                return path
        except OSError:
            continue
    return ''


def with_log_path(reason, scratch):
    """Fill a reason's log placeholders with a path the redirect can write.

    Joined with `/` rather than `os.path.join`, because the result is a bash
    command line: a backslash separator there is an escape character, not a
    path.
    """
    if scratch:
        return reason.replace(MKDIR_PLACEHOLDER, '').replace(
            LOG_PLACEHOLDER, scratch + '/out.log')
    return reason.replace(MKDIR_PLACEHOLDER, 'mkdir -p tmp && ').replace(
        LOG_PLACEHOLDER, 'tmp/out.log')


# The opener every deny carries. What reaches the model is this string and
# nothing else -- the hook's name is in the transcript, but never in front of
# the thing doing the rewrite -- so the reason is the only place a verdict can
# say who issued it. `<name>-guard: ` is the form the sibling guards use.
REASON_PREFIX = 'exit-status-guard: '

# The tail every reason ends with. Every rule here is about a status nobody
# will read, so the sentence before it is the same one throughout.
OVERRIDE_TAIL = (
    " Where this is a command the project runs routinely and its status "
    "carries no verdict, exempt it durably instead: add a pattern to `exempt` "
    "in .claude/exit-status-guard.json under the project root. If this call is "
    "not the mistake the rule describes, that is a defect in the rule: report "
    "it at https://github.com/karlkfi/claude-bouncer/issues rather than "
    "overriding it every time.")

OVERRIDE_HINT = (
    " If the status genuinely does not matter here, re-run prefixed with "
    + OVERRIDE_VAR + "=<reason>." + OVERRIDE_TAIL)

# The rewrite the pipe, $PIPESTATUS and process-substitution reasons hand back
# is one statement whose status is the command's. Claude Code reports that
# status with the result, so an `echo "EXIT=$?"` after it adds nothing but a
# second statement, which the permission matcher cannot analyse and so prompts
# for outside auto mode.
SINGLE_STATEMENT_NOTE = (
    " Claude Code reports that call's exit status with its result, so it "
    "needs no `echo $?` after it.")

PIPESTATUS_REASON = (
    "This reads $PIPESTATUS to recover a stage's status from a pipeline, "
    "which is not portable -- the array is a bash feature, and under a shell "
    "without it the read expands to empty, so the test against it reads as "
    "success whatever the pipeline did. Redirect instead, so the call's own "
    "status is the command's: `<MKDIR>cmd > <LOG> 2>&1`, then read <LOG> in a "
    "separate call." + SINGLE_STATEMENT_NOTE + OVERRIDE_HINT)

PIPED_REASON = (
    " is piped into a filter, so this call's exit status is the filter's, not "
    "the gate's -- a failure reads exactly like a pass, and a pipeline's "
    "per-stage status is not portably recoverable. Redirect instead, so the "
    "call's status is the gate's: `<MKDIR>cmd > <LOG> 2>&1`, then reconcile "
    "status against output in a separate call: "
    "`grep -E 'FAILED|Error [0-9]|^make:' <LOG>`." + SINGLE_STATEMENT_NOTE
    + OVERRIDE_HINT)

# `gh api` filters its own response, and of the `gh` gates it is the only one
# with `--jq`, so the rewrite that keeps the status and needs no pipe comes
# first. The grep above is for a build log and has nothing to find in JSON.
GH_API_PIPED_REASON = (
    " is piped into a filter, so this call's exit status is the filter's, not "
    "gh's -- a failed request reads exactly like a pass. Filter with gh's own "
    "`--jq` (`-q`) instead, which keeps gh's exit status: "
    "gh api <endpoint> ... --jq '<filter>'. Where the filter is not jq, or "
    "the call passes `--slurp`, which gh refuses beside `--jq`, redirect and "
    "read <LOG> in a separate call: `<MKDIR>cmd > <LOG> 2>&1`."
    + SINGLE_STATEMENT_NOTE + OVERRIDE_HINT)

LOST_STATUS_REASON = (
    " runs in the background, but this call's exit status is its LAST "
    "statement's -- an echo exits 0 whatever the gate did, so the task "
    "notification reports success for a failed gate. Capture the status and "
    're-raise it: <MKDIR>cmd > <LOG> 2>&1; rc=$?; echo "EXIT=$rc"; exit $rc.'
    + OVERRIDE_HINT)

PROCSUB_REASON = (
    " runs inside a process substitution, `<(…)` or `>(…)`, whose exit status "
    "the shell never reports -- the command around it reads a stream that "
    "ended, so a failure reads exactly like a pass. Run it on its own, then "
    "read <LOG> in a separate call: `<MKDIR>cmd > <LOG> 2>&1`."
    + SINGLE_STATEMENT_NOTE + OVERRIDE_HINT)

SUBST_REASON = (
    " runs in a command substitution that is an argument of another command, "
    "so this call's exit status is that command's, not the gate's -- "
    "`echo \"$(make check)\"` exits 0 on a failed check. Assign the "
    "substitution on its own, where its status survives, and use the value "
    "after it: out=$(cmd); rc=$?; echo \"$out\"; echo \"EXIT=$rc\". For a "
    "substitution that builds a command prefix: p=$(cmd) && $p ..."
    + OVERRIDE_HINT)

SEQUENCED_REASON_HEAD = "` is sequenced before `"
_SEQUENCED_RUNS = (
    " runs the second whatever the first returned -- the status is read "
    "correctly and then ignored, so a failed check still publishes. Join them "
    "with `&&` so the state change is conditional on the check passing.")
_SEQUENCED_RESTORE = (
    " Where the second command has to run even when the first fails -- a "
    "restore after a gate whose failure is the assertion -- capture the "
    "status and check it afterwards: "
    '<MKDIR>cmd > <LOG> 2>&1; rc=$?; restore; [ "$rc" -ne 0 ] || exit 1.'
    + OVERRIDE_HINT)
SEQUENCED_REASON = "` with `;`, which" + _SEQUENCED_RUNS + _SEQUENCED_RESTORE
# The newline form names its separator, and says where the `&&` goes: the
# shape that leaves a newline between a gate and a mutator is a heredoc, whose
# body pushes the next command onto a fresh line. Bash reads the body after
# the whole line, so the operator belongs beside the `<<`, ahead of it.
SEQUENCED_NEWLINE_REASON = (
    "` with a newline, which separates as `;` does and" + _SEQUENCED_RUNS
    + " After a heredoc, the `&&` goes on the line carrying `<<`, ahead of the "
    "body: `cmd <<'EOF' && next`, then the body and its terminator below."
    + _SEQUENCED_RESTORE)
SEQUENCED_REASONS = {';': SEQUENCED_REASON, '\n': SEQUENCED_NEWLINE_REASON}
# Claude Code runs a Bash call as `... && eval '<cmd>' < /dev/null && pwd -P
# ...`, and bash and zsh both ignore errexit for every command in a non-final
# position of an `&&` list, including all of an `eval`'s body. So a leading
# `set -e` is a no-op here and the sequence it appears to guard runs in full.
# Measured 2026-09-29 on Claude Code 2.1.282: `set -e; false; echo ran` prints
# `ran`. Without this sentence a session that wrote `set -e` reads the deny as
# a false positive.
ERREXIT_NOTE = (
    " `set -e` does not stop it: this tool runs the command inside an `eval` "
    "that is itself part of an `&&` list, where the shell ignores errexit, so "
    "every line runs whatever the line before it returned.")


def decide(cmd, background, reg, scratch='', depth=0, pipefail=False):
    """The deny reason for a Bash command, or '' to stay silent.

    ``scratch`` is the session scratchpad the suggested rewrites should redirect
    into; empty means they carry their own `mkdir` instead. ``pipefail`` is
    whether the command starts with it on, as a substitution body does when
    the text before it set it.

    Every failure path returns '': a hook that cannot parse a command has
    nothing to say about it, past the lines bash runs before a syntax error.
    """
    segs, cleaned, heredocs = read_segments(cmd)
    if segs is None:
        return ''
    shells = [found for found in map(shell_c_body, (s.tokens for s in segs))
              if found]
    segs = splice_shell_bodies(segs, depth)
    if has_override(segs):
        return ''

    # $PIPESTATUS is wrong wherever it appears, gate or no gate. Read from the
    # cleaned string plus any heredoc body whose delimiter was unquoted, which
    # is exactly what bash expands: a quoted delimiter makes the body literal,
    # so the same text there is a note about the bug rather than the bug.
    if reads_var(cleaned, 'PIPESTATUS') or any(
            reads_var(body, 'PIPESTATUS', quotes=False) for body in heredocs):
        return with_log_path(PIPESTATUS_REASON, scratch)

    # `pipefail` propagates the failure, so it mitigates a pipeline that
    # follows it -- but not a status the last statement discarded, which is why
    # the suppression is scoped to the pipe verdict.
    gate = piped_gate(segs, reg, pipefail)
    if gate:
        reason = (GH_API_PIPED_REASON if gate.split()[:2] == ['gh', 'api']
                  else PIPED_REASON)
        return with_log_path('`' + truncate(gate) + '`' + reason, scratch)

    gate = lost_background_status(segs, background, reg)
    if gate:
        return with_log_path(
            '`' + truncate(gate) + '`' + LOST_STATUS_REASON, scratch)

    gate, mutator, sep = sequenced_mutation(segs, reg)
    if gate:
        reason = SEQUENCED_REASONS[sep]
        if sets_errexit(segs):
            reason = reason.replace(_SEQUENCED_RUNS,
                                    _SEQUENCED_RUNS + ERREXIT_NOTE, 1)
        return with_log_path('`' + truncate(gate) + SEQUENCED_REASON_HEAD
                             + truncate(mutator) + reason, scratch)

    process_spans = []
    processes = process_substitutions(cleaned, spans=process_spans)
    gate = procsub_gate(processes, segs, reg)
    if gate:
        return with_log_path(
            '`' + truncate(gate) + '`' + PROCSUB_REASON, scratch)

    # A gate inside a backtick substitution never reaches the segment loop as a
    # command (backticks are ordinary word characters to shlex), so the bodies
    # are analyzed on their own. `$(…)` bodies mostly arrive through the `(`
    # already in the stream; recursing costs little and covers the rest.
    # Each body inherits the options in force where it sits, so pipefail set
    # before it covers a pipe inside it (Q259). A heredoc body's position is
    # not tracked, so it starts with pipefail off.
    if depth < MAX_SUBST_DEPTH:
        # A `$(…)` inside a `<(…)` is reached by recursing into that body,
        # where the text before it is read correctly; from out here it is not.
        spans, bodies = [], []
        found_spans = []
        for body, span in zip(command_substitutions(cleaned, spans=found_spans),
                              found_spans):
            if not any(s < span[0] < e for s, e in process_spans):
                bodies.append(body)
                spans.append(span)
        bodies += processes
        states = [pipefail_before(cleaned[:start], pipefail)
                  for start, _ in spans + process_spans]
        for body in heredocs:
            found = command_substitutions(body, quotes=False)
            bodies.extend(found)
            states.extend([False] * len(found))
        gate = operand_gate(cleaned, spans, bodies, states, reg)
        if gate:
            return with_log_path(
                '`' + truncate(gate) + '`' + SUBST_REASON, scratch)
        # The splice above judges how a `-c` body's status leaves it; the body
        # is also read as a command of its own, for what only its text shows:
        # a `$PIPESTATUS`, a substitution, a sequence inside it.
        bodies += [body for _, body, _ in shells]
        states += [pipefail for _, _, pipefail in shells]
        for body, state in zip(bodies, states):
            reason = decide(body, False, reg, scratch, depth + 1, state)
            if reason:
                return reason

    return ''


# --- Hook I/O ---------------------------------------------------------------

def emit(decision, reason):
    """Print a PreToolUse decision as the hook's stdout JSON."""
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason}}))


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if (data.get('tool_name') or 'Bash') != 'Bash':
        return
    ti = data.get('tool_input') or {}
    cmd = ti.get('command') or ''
    if not cmd.strip():
        return
    cwd = data.get('cwd') or ''
    reg = load_registry(cwd)
    reason = decide(cmd, bool(ti.get('run_in_background')), reg,
                    scratch_dir(data.get('session_id') or ''))
    if reason:
        # Always `deny`, never `ask`. The reason reaches the model, so the fix
        # lands where the command is rewritten; an `ask` goes to the user and
        # the model never sees why.
        emit('deny', note_discarded_writes(
            note_open_quote(REASON_PREFIX + reason, cmd), cmd))


if __name__ == '__main__':
    main()
