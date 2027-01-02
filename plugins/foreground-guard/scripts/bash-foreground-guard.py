#!/usr/bin/env python3
"""PreToolUse hook: guard the session's main thread from foreground waits.

Two classes of time-wasters, kept distinct in the code:

1. **Class A — foreground poll/watch.** A Bash command that blocks until
   killed or until an external event: watch/follow modes (`gh run watch`,
   `kubectl logs -f`, `tail -f`, `watch ...`), shell loops that poll with
   `sleep`, chained repeat-with-sleep sequences (`cmd; sleep N; cmd`), and
   bare `sleep N` waits at or above a configurable floor. The main thread —
   the one the user is talking to — sits blocked the whole time. The guard
   denies (config may de-escalate to `ask`) and teaches the three fixes: one
   non-blocking snapshot, a Monitor whose script exits when the condition
   flips, or an explicit `timeout N` bound. Backgrounding is not among them
   — a detached poll still blocks (see Exemptions).

2. **Class B — slow command with an inadequate timeout.** A command the repo
   *knows* takes longer than the Bash tool's default 2-minute timeout
   (envtest suites, e2e runs, `-race` builds), about to run in the foreground
   with that default (or any timeout below the registered minimum). The tool
   will kill it before it finishes and the entire run is wasted. The guard
   denies (config may de-escalate to `ask`), naming the exact fix:
   `timeout: <min>` on the Bash call, or `run_in_background: true`. Both are
   parameters of the Bash call, so the agent is the only party that can
   apply either — a human answering a prompt can only let the doomed run
   proceed. The default registry is EMPTY — slow-command knowledge is
   per-repo and lives in `.claude/foreground-guard.json`.

Exemptions: `run_in_background: true` exempts Class B only — it is the fix
that class teaches. It is not a fix for a poll: a detached `gh run watch` or
`sleep`-loop holds a task slot for the whole wait and hands back output the
agent cannot date, so Class A still blocks (with the backgrounded wording).
A trailing `&` detaches the blocking command (per-segment `&` exempts just
that segment); a `timeout N ...` wrap exempts the wrapped segment from
Class A — an explicit bound is exactly the fix the guard teaches, and the
Bash tool's own timeout still backstops it (a silent defer, by design).

Decision semantics: the hook ONLY returns `deny`/`ask` or passes through
silently (defer). It NEVER emits `permissionDecision: "allow"` — an allow
would bypass the user's permission settings and the sibling guards.

Both classes deny by default. The verdict picks who resolves the
uncertainty, and the resource at stake here is the session's own main
thread: there is no blast radius, no credential, and no third party, so a
human at the prompt holds no fact the agent lacks. Every finding ships a
rewrite the agent can apply — a snapshot command, a Monitor, a `timeout`
bound, a `timeout:` on the call — so a deny resolves in the agent's own loop
while an ask spends a context switch to learn nothing. Class B is the sharp
case: its fixes are parameters of the Bash call, so approving the prompt
produces exactly the killed run the class exists to prevent.

`"action": "ask"` on either class de-escalates it back to a prompt. That is
the supervised posture — for someone who wants to watch the guard work —
and it is opt-in, because it is the setting that spends a person's
attention. In an unattended permission mode (`dontAsk` or
`bypassPermissions`) a de-escalated `ask` is emitted as `deny` again: the
reason reaches the agent rather than parking on a prompt nobody answers.

A `FOREGROUND_GUARD_OVERRIDE=<reason>` prefix makes the hook defer silently,
in every permission mode. The agent holds the missing fact — this wait is
genuinely wanted — and states it; a wrong assertion costs waiting and
nothing else, so it is not worth a person's time to confirm. Deferring is
not allowing: normal permissions and the sibling guards still see the call.
The stated reason survives in the transcript on the command string itself,
which is the audit record (and the one `friction-report.py` counts).

Fail modes: fail OPEN on infrastructure errors (unparseable input, bad
config, unexpected exception — the hook stays silent and never breaks the
session). Within Class A, unknown durations lean toward friction (`sleep $N`
blocks: an unresolvable wait is treated as a long one — a false positive
costs the agent one retry, a false negative parks the main thread). An
argument the hook cannot expand is never routed to a human: they see the
same unexpanded `$N` and can resolve it no better, so the reason asks for
the literal instead. This is a productivity guard, not a security boundary:
on *parsing* uncertainty (unbalanced quotes, heredoc oddities) it defers
rather than guessing.

Parsing rules inherited from the sibling guards:
  * Heredoc bodies are stripped textually BEFORE tokenization, so body text
    is never parsed as command segments (the workspace-guard #83 bug class).
    The command substitutions in an unquoted-delimiter body are the
    exception: bash runs them, so they are judged and the words around them
    are not.
  * `bash some-script.sh` stays opaque — no script-file inspection. Quoted
    `bash -c '...'` / `eval ...` bodies and command substitutions are
    recursed into (bounded).

Reads the hook JSON on stdin, emits a PreToolUse decision on stdout.
"""
import fnmatch
import json
import os
import re
import shlex
import sys

# The parsing primitives every claude-bouncer guard shares. This guard keeps its
# own tokenizer and segmenter: it needs to know which segment was BACKGROUNDED,
# which the shared operator-preserving lexer does not answer. The copy under
# this plugin's `lib/` is vendored from the root; see scripts/sync-lib.py.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
from bouncer_parse import (                                    # noqa: E402
    ASSIGN_SUBSCRIPT, COMMENT_PRECEDERS, QuoteTrackingLexer,
    _consume_heredoc_body, _skip_balanced_parens, command_substitutions,
    is_assignment, newlines_to_semicolons, note_discarded_writes,
    note_open_quote, readable_lines, readable_tokens, stricter_reading,
    separate_keywords, split_assignment, strip_comments, split_operator_runs, strip_heredoc_bodies,
)
from bouncer_stdin import shell_stdin_as_c                     # noqa: E402
from bouncer_wrappers import (                                 # noqa: E402
    WRAPPER_GRAMMAR, WRAPPER_VALUE_OPTS, wrapper_option)

DEFAULT_BASH_TIMEOUT_MS = 120000
DEFAULT_SLEEP_FLOOR_SECONDS = 10

# ---------------------------------------------------------------------------
# Configuration: .claude/foreground-guard.json
# ---------------------------------------------------------------------------

def _config_paths():
    """Candidate config files, in read order: user, project, explicit env.
    Scalars are last-present-wins (project overrides user); pattern lists and
    the slow-command registry merge additively across all files."""
    paths = []
    home = os.environ.get('HOME')
    if home:
        paths.append(os.path.join(home, '.claude', 'foreground-guard.json'))
    proj = os.environ.get('CLAUDE_PROJECT_DIR')
    if proj:
        paths.append(os.path.join(proj, '.claude', 'foreground-guard.json'))
    extra = os.environ.get('FOREGROUND_GUARD_CONFIG')
    if extra:
        paths.append(extra)
    return paths


def load_config():
    """Merged config with defaults. Any unreadable/malformed file loses only
    itself (fail OPEN on config infrastructure): the built-in behavior still
    applies, so a typo never silently disables the guard."""
    cfg = {
        'poll_enabled': True,
        'poll_action': 'deny',         # 'deny' | 'ask' (config may supervise)
        'extra_watch_patterns': [],    # additive regexes or {pattern, label,
                                       # alternative} objects over a segment
        'exempt_watch_patterns': [],   # additive allowlist; suppresses matches
        'sleep_floor_seconds': DEFAULT_SLEEP_FLOOR_SECONDS,
        'slow_enabled': True,
        'slow_action': 'deny',         # 'deny' | 'ask' (config may supervise)
        'slow_commands': {},           # {regex: ms} | {cmd: {glob: ms}}, additive
        'hint': '',                    # per-repo watcher-machinery hint
    }
    for path in _config_paths():
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        poll = data.get('poll')
        if isinstance(poll, dict):
            if isinstance(poll.get('enabled'), bool):
                cfg['poll_enabled'] = poll['enabled']
            if poll.get('action') in ('ask', 'deny'):
                cfg['poll_action'] = poll['action']
            pats = poll.get('extra_watch_patterns')
            if isinstance(pats, list):
                cfg['extra_watch_patterns'] += [p for p in pats
                                                if isinstance(p, (str, dict))]
            exempt = poll.get('exempt_watch_patterns')
            if isinstance(exempt, list):
                cfg['exempt_watch_patterns'] += [p for p in exempt
                                                 if isinstance(p, str)]
            floor = poll.get('sleep_floor_seconds')
            if isinstance(floor, (int, float)) and not isinstance(floor, bool):
                cfg['sleep_floor_seconds'] = floor
        slow = data.get('slow')
        if isinstance(slow, dict):
            if isinstance(slow.get('enabled'), bool):
                cfg['slow_enabled'] = slow['enabled']
            if slow.get('action') in ('ask', 'deny'):
                cfg['slow_action'] = slow['action']
            cmds = slow.get('commands')
            if isinstance(cmds, dict):
                for pat, ms in cmds.items():
                    if not isinstance(pat, str):
                        continue
                    if isinstance(ms, (int, float)) \
                            and not isinstance(ms, bool):
                        cfg['slow_commands'][pat] = int(ms)
                    elif isinstance(ms, dict):
                        # Target-aware form: {command: {argument glob: ms}}.
                        # Target maps merge additively per command word.
                        targets = cfg['slow_commands'].get(pat)
                        if not isinstance(targets, dict):
                            targets = {}
                        for tgt, v in ms.items():
                            if isinstance(tgt, str) \
                                    and isinstance(v, (int, float)) \
                                    and not isinstance(v, bool):
                                targets[tgt] = int(v)
                        if targets:
                            cfg['slow_commands'][pat] = targets
        if isinstance(data.get('hint'), str):
            cfg['hint'] = data['hint']
    return cfg


# ---------------------------------------------------------------------------
# Watch/follow registry (Class A)
# ---------------------------------------------------------------------------

# (label, regex over the wrapper-stripped segment string, snapshot alternative).
# Regexes are anchored to the tool name so `grep -f patterns.txt` and
# `git log --follow` never match. Extensible via config extra_watch_patterns.
BUILTIN_WATCH = [
    ('gh pr checks --watch',
     r'^gh\s+pr\s+checks\b.*\s--watch\b',
     'run `gh pr checks <pr>` once without `--watch`'),
    ('gh run watch',
     r'^gh\s+run\s+watch\b',
     'check once with `gh run view <run-id>`'),
    ('kubectl logs --follow',
     r'^(?:kubectl|oc)\b.*\blogs\b.*(?:\s-f\b|\s--follow\b)',
     'snapshot with `kubectl logs --tail=100` (no `-f`)'),
    ('kubectl get --watch',
     r'^(?:kubectl|oc)\b.*\bget\b.*(?:\s-w(?:\s|$)|\s--watch(?:-only)?\b)',
     'run `kubectl get` once without `-w`/`--watch`'),
    ('tail --follow',
     r'^tail\b.*(?:\s-[A-Za-z0-9]*[fF][A-Za-z0-9]*(?=\s|$)|\s--follow\b)',
     'read the end once with `tail -n 100`'),
    ('journalctl --follow',
     r'^journalctl\b.*(?:\s-f\b|\s--follow\b)',
     'snapshot with `journalctl -n 100` (no `-f`)'),
    ('docker logs --follow',
     r'^(?:docker|podman|nerdctl)\b.*\blogs\b.*(?:\s-f\b|\s--follow\b)',
     'snapshot with `docker logs --tail 100` (no `-f`)'),
    ('watch',
     r'^watch\s+\S',
     'run the wrapped command once directly (no `watch`)'),
]

def watch_matchers(cfg):
    """Compiled (label, regex, alternative) list: built-ins plus config
    extras. An extra is a regex string, or an object carrying the `label` and
    snapshot `alternative` a deny prints the way a built-in's does (Q87); the
    string form labels itself with the regex and teaches the generic
    snapshot. A broken or missing pattern loses its entry, not the list; a
    `label` or `alternative` that is not a non-empty string falls back to
    the string form's, so a slip in the wording never drops the deny."""
    out = []
    for label, pat, alt in BUILTIN_WATCH:
        out.append((label, re.compile(pat), alt))
    for entry in cfg['extra_watch_patterns']:
        if isinstance(entry, str):
            entry = {'pattern': entry}
        pat = entry.get('pattern')
        if not isinstance(pat, str):
            continue
        label = entry.get('label')
        label = label if isinstance(label, str) and label else pat
        alt = entry.get('alternative')
        if not (isinstance(alt, str) and alt):
            alt = 'take one non-blocking snapshot'
        try:
            out.append((label, re.compile(pat), alt))
        except re.error:
            continue
    return out


def exempt_matchers(cfg):
    """Compiled allowlist regexes over the wrapper-stripped segment string.
    A segment matching any of these is exempt from Class A watch/follow
    detection — exemptions win over matches, mirroring prod-guard's
    `classify()` suppression precedence, so a repo can quiet a specific
    built-in watch pattern that false-positives without disabling all of
    Class A. A broken pattern loses itself, not the list."""
    out = []
    for pat in cfg['exempt_watch_patterns']:
        try:
            out.append(re.compile(pat))
        except re.error:
            continue
    return out


# ---------------------------------------------------------------------------
# Shell parsing: heredoc stripping, tokenization, segment splitting
# ---------------------------------------------------------------------------

PUNCT_CHARS = frozenset(';()<>|&')
# A backtick no odd run of backslashes escapes (Q322).
LIVE_BACKTICK = re.compile(r'(?<!\\)((?:\\\\)*)`')


def tokenize(raw):
    """shlex-tokenize with POSIX quoting and punctuation grouping. Backticks
    and newlines are rewritten to `;` first so multi-line commands split into
    their own segments; a substitution `mask_substitutions` could not pair
    still splits off that way, the fail-safe direction. An escaped backtick
    is left for the lexer, which drops its backslash where bash does (Q322).
    Returns None on
    unbalanced quotes (caller defers: fail-open on parse errors). Comments
    go by bash's rule: shlex's own handling swallows the newline that ends
    one, merging the next line into it unjudged (Q267). A glued operator
    run is split back into its operators, so `&` before a rewritten newline
    or a `)` is still the `&` that backgrounds (Q239), and the `;` a trailing
    newline leaves is dropped so a trailing `&` stays the last token."""
    raw = newlines_to_semicolons(LIVE_BACKTICK.sub(r'\1;', strip_comments(raw)))
    lex = QuoteTrackingLexer(raw, posix=True, punctuation_chars=';()<>|&')
    lex.commenters = ''
    lex.whitespace_split = True
    try:
        tokens = separate_keywords(split_operator_runs(list(lex)))
    except ValueError:
        return None
    while tokens and tokens[-1] == ';' \
            and getattr(tokens[-1], 'quoted_from', None) is None:
        tokens.pop()
    return tokens


def mask_substitutions(raw, whole=None):
    """(masked, bodies, marker_re) for the command substitutions bash would
    run in `raw`, unquoted or inside double quotes.

    Rewriting a substitution to a separator is not enough to see it: inside
    double quotes the separator lands in a quoted word and shlex keeps the
    word whole, so `X="$(gh run watch 1)"` hid the watch (Q220). Each one is
    found structurally instead and replaced by a marker word naming its body,
    so the caller can judge the body as its own command string under the
    segment that holds it -- which is what decides whether it runs in the
    background. Single quotes keep a substitution literal, so it is left
    alone.

    `raw` has had every heredoc body stripped, a substitution's own included,
    which leaves that body's `<<WORD` armed with nothing after it to close.
    Pass the unstripped string as `whole` to take the bodies from it instead;
    the two scans find the same substitutions in the same order."""
    spans = []
    bodies = command_substitutions(raw, spans=spans)
    if not bodies:
        return raw, [], None
    if whole is not None:
        kept = command_substitutions(
            strip_heredoc_bodies(whole, own_level_only=True))
        if len(kept) == len(bodies):
            bodies = kept
    sentinel = next(chr(c) for c in range(0xe000, 0xf900) if chr(c) not in raw)
    out, last = [], 0
    for idx, (start, end) in enumerate(spans):
        out.append(raw[last:start] + '%s%d%s' % (sentinel, idx, sentinel))
        last = end
    out.append(raw[last:])
    marker_re = re.compile('%s([0-9]+)%s' % (sentinel, sentinel))
    return ''.join(out), bodies, marker_re


def tokenize_masked(raw, expanded):
    """(tokens, bodies, marker_re) for `raw` with its substitutions masked and
    its heredoc bodies stripped, the expanded ones added to `expanded`. Where
    that cannot be split, the substitutions go unread and what is beside them
    does not."""
    masked, bodies, marker_re = mask_substitutions(
        strip_heredoc_bodies(raw, expanded), raw)
    tokens = tokenize(masked)
    if tokens is None:
        return readable_tokens(raw), [], None
    return tokens, bodies, marker_re


def substitutions_in(group, bodies, marker_re):
    """The substitution bodies whose markers sit in a segment's words."""
    if marker_re is None:
        return []
    return [bodies[int(m)] for t in group for m in marker_re.findall(t)]


def heredoc_substitutions(expanded):
    """Substitution bodies in heredoc bodies whose delimiter is unquoted. bash
    expands those, and quote characters there are literal text, so `'$(cmd)'`
    in one still runs `cmd`. Only these are judged: the body's own words stay
    data."""
    return [sub for body in expanded
            for sub in command_substitutions(body, quotes=False)]


# Redirect operator tokens: part of the same simple command, not separators.
# Gluing them matters for background detection — `./server > log & sleep 2`
# must keep `./server > log` as one segment so its `&` terminator marks it
# backgrounded (otherwise the `&` lands on the redirect target and the
# startup-grace `sleep` false-positives as a poll).
REDIR = frozenset({'>', '>>', '<', '<<', '<<<', '>&', '<&', '>|', '&>', '&>>'})
# Operators that join a segment into a larger background job.
JOB_JOINERS = frozenset({'&&', '||', '|', '|&'})


def holds_stdout(words):
    """Whether a simple command's descriptors still reach its stdout once its
    redirects apply, in order: `>/dev/null` frees it, `2>&1 >/dev/null`
    leaves stderr on it, and `3>&1` adds a descriptor that holds it."""
    on = {1: True}
    i = 0
    while i < len(words):
        t, fd = words[i], None
        if t.isdigit() and getattr(t, 'glued', False) \
                and getattr(t, 'quoted_from', None) is None \
                and i + 1 < len(words) and is_operator(words[i + 1]) \
                and words[i + 1] in REDIR:
            fd, i = int(t), i + 1
            t = words[i]
        if not (is_operator(t) and t in REDIR):
            i += 1
            continue
        target = words[i + 1] if i + 1 < len(words) else ''
        i += 2
        if t in ('&>', '&>>') or (t == '>&' and fd is None
                                  and not target.rstrip('-').isdigit()
                                  and target != '-'):
            on[1] = on[2] = False
        elif t in ('>&', '<&') and target.rstrip('-').isdigit():
            src = int(target.rstrip('-'))
            n = fd if fd is not None else int(t == '>&')
            on[n] = on.get(src, False)
            if target.endswith('-'):
                on[src] = False
        else:
            on[fd if fd is not None else int(t[0] == '>')] = False
    return any(on.values())


def split_segments(tokens, bg=None, piped=None, targets=None):
    """Split a token stream into (argv, terminator) pairs on every separator
    token (`;`, `&`, `&&`, `|`, `||`, parens, and mixed runs). The
    terminator is the token that ended the segment ('' at end of input).
    Whether a segment is backgrounded is the `bg` flag below, not an `&`
    terminator: the `&` detaches more than its own segment. Redirect
    operators do NOT split: the operator and its target word are dropped
    from the segment (the target is never a command). Crude splitting only
    ever creates extra segments to inspect, never hides a watch/sleep
    command behind an operator.

    That last argument covers the segment boundary and not the terminator
    recorded with it, which is why `quoted_from` gates the test (Q203). A
    word made entirely of punctuation chars has the TEXT of an operator and
    is not one: `sleep 300 '&'` runs in the FOREGROUND, and reading its `&`
    as a terminator marked the segment backgrounded and stood the guard down
    -- the one direction this guard must not move in. Only `&` reaches that
    far; a quoted `;` or `|` already left a segment this guard judged.

    The `;` tokens the pre-lex backtick and newline rewrite produces are
    unquoted, so substitutions and multi-line commands still split.

    Given a list as `bg`, appends one flag per segment: whether an `&` runs
    it in the background, read off `backgrounded` rather than off its own
    terminator (Q280).

    Given a list as `piped`, appends one flag per segment: whether its
    background job, run inside a command substitution, would keep the
    substitution's pipe open. Only a lone command ended by its own `&`, with
    every descriptor redirected off stdout, lets go of it: a job of several
    commands runs in a subshell that holds the pipe itself (Q363).

    Given a list as `targets`, appends each segment's redirect target words.
    bash expands them before the command runs, so a substitution in
    `cat <<< "$(tail -f x)"` is the segment's own (Q430). A segment of
    redirects alone, `> "$(cmd)"`, comes back with an empty argv."""
    covered = backgrounded(tokens) if bg is not None else None
    segs, cur, tgt = [], [], []
    lo = 0
    before = ''
    skip_next_word = False

    def emit(term, end):
        segs.append((cur, term))
        if targets is not None:
            targets.append(tgt)
        if covered is not None:
            # Its last word: a `{` ahead of it is outside the group's own `&`.
            bg.append(covered[end - 1])
        if piped is not None:
            piped.append(term != '&' or before in JOB_JOINERS
                         or holds_stdout(tokens[lo:end]))

    for i, t in enumerate(tokens):
        if is_operator(t):
            if t in REDIR:
                skip_next_word = True
                continue
            if cur or tgt:
                emit(t, i)
            cur, tgt = [], []
            before, lo = t, i + 1
            skip_next_word = False
            continue
        if skip_next_word:
            skip_next_word = False
            tgt.append(t)
        else:
            cur.append(t)
    if cur or tgt:
        emit('', len(tokens))
    return segs


def is_operator(t):
    """An unquoted token made only of operator characters. A quoted one has
    the text of an operator and is a word (Q203)."""
    return bool(t) and getattr(t, 'quoted_from', None) is None \
        and all(c in PUNCT_CHARS for c in t)


# Reserved words that open and close a compound command. A compound is one
# element of the list around it, so an `&` after `done` detaches the loop.
COMPOUND_OPEN = frozenset({'while', 'until', 'for', 'if', 'case', 'select',
                           '{'})
COMPOUND_CLOSE = frozenset({'done', 'fi', 'esac', '}'})
CLOSER = {'while': 'done', 'until': 'done', 'for': 'done', 'select': 'done',
          'if': 'fi', 'case': 'esac', '{': '}'}


def backgrounded(tokens):
    """Per token, whether an `&` runs it in the background.

    bash's `&` detaches the and-or list it ends: back to the last `;`,
    newline or `&` at its own nesting level, and no further. So
    `sleep 600 && ls &` returns at once, and `sleep 600; ls &` waits for the
    sleep -- reading a trailing `&` as covering the whole command let that
    sleep through (Q280). A case pattern's unpaired `)` can only close a
    level early, which makes a later `;` cut coverage short: the direction
    that judges more, not less."""
    out = [False] * len(tokens)
    starts = [0]
    command_word = True
    for i, t in enumerate(tokens):
        if is_operator(t):
            if t == '(':
                starts.append(i + 1)
            elif t == ')':
                if len(starts) > 1:
                    starts.pop()
            elif t == ';':
                starts[-1] = i + 1
            elif t == '&':
                out[starts[-1]:i] = [True] * (i - starts[-1])
                starts[-1] = i + 1
            command_word = t not in REDIR
            continue
        if command_word and t in COMPOUND_OPEN:
            starts.append(i + 1)
        elif command_word and t in COMPOUND_CLOSE and len(starts) > 1:
            starts.pop()
        command_word = t in COMPOUND_OPEN or t in OTHER_KEYWORDS
    return out


LOOP_KEYWORDS = frozenset({'while', 'until', 'for'})
OTHER_KEYWORDS = frozenset({
    'do', 'done', 'then', 'else', 'elif', 'fi', 'if', 'in', 'case', 'esac',
    'select', '{', '}', '!', '[[', ']]',
})
# Wrappers that prefix another command without changing whether it blocks.
PLAIN_WRAPPERS = frozenset({'command', 'nohup', 'builtin', 'time', 'exec',
                            'stdbuf', 'unbuffer'})
SHELL_NAMES = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh'})

# sudo modes that run no command, so whatever follows is never judged (Q286).
# `-l` checks a command without running it, `-U` is valid only beside it, `-v`
# refreshes the timestamp, `-e` edits files, and `-K` and `-V` are usage errors
# when given a command. Lowercase `-k` runs the command, so it is absent.
SUDO_RUN_NOTHING = frozenset('lveKUV')
SUDO_RUN_NOTHING_LONG = frozenset({'list', 'other-user', 'validate', 'edit',
                                   'remove-timestamp', 'version'})


def sudo_runs_nothing(tok):
    """Whether sudo option word `tok` puts it in a run-nothing mode. A short
    word is walked to its first value-taking letter, since the rest is that
    value (`-uKarl` names a user), and a long word resolves by unique prefix,
    as getopt_long reads it (`--li` is `--list`)."""
    if tok.startswith('--'):
        name = tok[2:].partition('=')[0]
        longs = WRAPPER_GRAMMAR['sudo'].long
        matches = [name] if name in longs else \
            [k for k in longs if k.startswith(name)]
        return len(matches) == 1 and matches[0] in SUDO_RUN_NOTHING_LONG
    for char in tok[1:]:
        if char in SUDO_RUN_NOTHING:
            return True
        if '-' + char in WRAPPER_VALUE_OPTS['sudo']:
            return False
    return False


def strip_head(argv, state):
    """Peel shell keywords, env-var prefixes, and launcher wrappers off a
    segment so the blocking command underneath is classified, not the
    wrapper. Side effects on `state`:
      * 'override'        — the reason from a FOREGROUND_GUARD_OVERRIDE=<reason>
                            prefix (a str, possibly empty; None when unseen)
      * 'timeout_wrapped' — (per-segment, reset by caller) the segment is
                            wrapped in `timeout N ...`: an explicit bound,
                            which exempts it from Class A (allow-through)."""
    reserved = True  # whether argv[0] stands where bash reads a keyword
    while argv:
        head = os.path.basename(argv[0])
        if head in LOOP_KEYWORDS or head in OTHER_KEYWORDS:
            argv = argv[1:]
            continue
        keyword_time = reserved and argv[0] == 'time'
        reserved = False
        if is_assignment(argv[0]):
            # `NAME[0]=reason` sets no NAME, so it does not arm (Q214).
            name, form, _val = split_assignment(argv[0])
            if name == 'FOREGROUND_GUARD_OVERRIDE' \
                    and form != ASSIGN_SUBSCRIPT:
                state['override'] = _val
            argv = argv[1:]
        elif head == 'sudo':
            value_flags = WRAPPER_VALUE_OPTS['sudo']
            argv = argv[1:]
            # sudo goes back to its options after each assignment operand, so
            # the two interleave (`sudo A=1 -u root cmd`), and after `--` it
            # assigns nothing: `sudo -- A=1 cmd` runs a program `A=1` (Q275).
            while argv:
                if argv[0] == '--':
                    argv = argv[1:]
                    if argv and '=' in argv[0]:
                        return argv
                    break
                if argv[0].startswith('-'):
                    if sudo_runs_nothing(argv[0]):
                        return []
                    argv = argv[wrapper_option(argv, value_flags)[0]:]
                    continue
                if '=' not in argv[0] or argv[0][0] in '/=':
                    break
                # Sudo's operands, like `env`'s below, by sudo's own rule (its
                # `is_envar`) rather than bash's, so `sudo 'a b=c' cmd` assigns
                # and runs cmd (Q218). The shell removes the quotes before sudo
                # is executed, so `sudo A=1 cmd` and
                # `sudo 'A=1' cmd` hand it byte-identical argv -- measured,
                # both `[A=1] [cmd]`. Sudo cannot tell them apart, so whatever
                # its env policy does it does for both, and a guard answering
                # them differently is wrong whichever answer is right (Q170).
                name, _, _val = argv[0].partition('=')
                if name == 'FOREGROUND_GUARD_OVERRIDE':
                    state['override'] = _val
                argv = argv[1:]
        elif head == 'env':
            value_flags = WRAPPER_VALUE_OPTS['env']
            argv = argv[1:]
            while argv:
                if argv[0].startswith('-'):
                    used, opt, value = wrapper_option(argv, value_flags)
                    argv = argv[used:]
                    if opt in ('-S', '--split-string') and value is not None:
                        # `env -S STRING` splits STRING into words and reads
                        # them as its own arguments, ahead of the rest, so
                        # options and assignments inside it peel here too
                        # (Q246). A value that will not split stays one word.
                        try:
                            argv = shlex.split(value) + argv
                        except ValueError:
                            argv = [value] + argv
                elif '=' in argv[0]:
                    # `env` is a program: any operand holding `=` assigns,
                    # whatever bash would make of the name, so `env 1=x cmd`
                    # runs cmd, and GNU env runs it behind `=x` too (Q218).
                    # Its operands reach it after quote removal, so
                    # `env 'A=1' cmd` really does set A (Q170), and
                    # it exports `NAME+` for a `NAME+=v` operand, so the append
                    # spelling names a different variable and does not arm the
                    # break-glass (Q174).
                    name, _append, _val = split_assignment(
                        argv[0], append_is_operator=False)
                    if name == 'FOREGROUND_GUARD_OVERRIDE':
                        state['override'] = _val
                    argv = argv[1:]
                else:
                    break
        elif head == 'timeout':
            argv = argv[1:]
            value_flags = WRAPPER_VALUE_OPTS['timeout']
            while argv and argv[0].startswith('-'):
                argv = argv[wrapper_option(argv, value_flags)[0]:]
            if argv:
                argv = argv[1:]  # the DURATION operand
            state['timeout_wrapped'] = True
        elif head in PLAIN_WRAPPERS:
            value_flags = WRAPPER_VALUE_OPTS.get(head, frozenset())
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[wrapper_option(argv, value_flags)[0]:]
            # The keyword leaves the next word in keyword position, so a
            # second `time` is the keyword too (`time time A=1 cmd` runs).
            reserved = keyword_time
            if argv and not keyword_time and is_assignment(argv[0]):
                # Unlike `env` and `sudo`, these take no assignment operands:
                # `nohup A=1 cmd` looks for a program named `A=1` and runs
                # nothing, so `A=1` stays the command word (Q178). Bash's
                # `time` keyword times a whole pipeline, which may open with
                # assignments, but only where a keyword is read; after a
                # prefix or another wrapper it is `/usr/bin/time`.
                break
        else:
            break
    return argv


# ---------------------------------------------------------------------------
# Sleep duration parsing
# ---------------------------------------------------------------------------

_SLEEP_ARG_RE = re.compile(r'^(\d+(?:\.\d*)?|\.\d+)([smhd]?)$')
_SLEEP_UNIT = {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}


def sleep_seconds(argv):
    """Total seconds a `sleep` argv waits: sums GNU-style duration args
    (`sleep 1m 30`), `inf`/`infinity` -> float('inf'). Returns None when any
    argument is unresolvable (`sleep $N`) — the caller treats unknown as
    long (a false positive costs one prompt; a false negative parks the
    main thread)."""
    total = 0.0
    for a in argv[1:]:
        if a.startswith('-'):
            continue
        if a in ('inf', 'infinity'):
            return float('inf')
        m = _SLEEP_ARG_RE.match(a)
        if not m:
            return None
        total += float(m.group(1)) * _SLEEP_UNIT[m.group(2)]
    return total


# ---------------------------------------------------------------------------
# Findings and messages
# ---------------------------------------------------------------------------

ASK, DENY = 1, 2

CONFIG_HINT = ('Config: .claude/foreground-guard.json '
               '(see the foreground-guard README).')

ISSUES_URL = 'https://github.com/karlkfi/claude-bouncer/issues'

# Permission modes in which nobody is expected to be watching the prompt
# stream, so a config-de-escalated `ask` buys friction and no answer. Only
# reachable via `"action": "ask"` — the defaults deny in every mode.
#
# `auto` is deliberately absent. The name reads as unattended and the mode
# isn't: an `ask` there reaches Claude Code's standard prompt and somebody
# answers it, so converting it removed the human rather than protecting them.
# A repo that set `"action": "ask"` asked to be prompted, and that is the more
# specific signal. branch-guard dropped `auto` from its own set in v1.7.0 for
# the same reason, and workspace-guard treats `bypassPermissions` alone as
# human-free.
UNATTENDED_MODES = frozenset({'dontAsk', 'bypassPermissions'})


def deny_tail():
    """The tail appended once to a deny: how to get through it when the
    foreground wait is genuinely wanted, and where to report a wrong verdict.
    Built at the emit site rather than per finding — up to three findings are
    joined into one reason, and the escape hatch belongs to the decision.

    Ordered after the fixes, never before them: an escape hatch offered
    first is the one the agent reaches for first."""
    return ('If the wait is genuinely required, re-run the same command with '
            'a FOREGROUND_GUARD_OVERRIDE=<reason> prefix and this guard '
            'stands aside. If this verdict looks wrong, say so to the user '
            'rather than working '
            'around it: `/foreground-guard:friction-report` shows how often '
            'the pattern lands, and it can be filed at %s.' % ISSUES_URL)


# cfg['backgrounded'] is runtime state, not config — main() sets it from the
# payload. Class A findings word the cost around it, but not the fixes: a
# backgrounded poll blocks too, so `run_in_background` is never one of them.
def _where(cfg):
    return 'in the background' if cfg.get('backgrounded') else 'in the foreground'


# A `gh` word anywhere in the call, quoted bodies included: the same loose
# test pr-sentinel 0.13.0 applies before refusing a poll loop, so it predicts
# that refusal. It only picks the wording of the fixes.
GH_COMMAND_RE = re.compile(r'(?:\A|[\s;|&(`!\'"])(?:[^\s;|&(`\'"]*/)?gh\s')


# Monitor is the sanctioned way to wait on a condition that flips elsewhere:
# the event arrives dated and no Bash task slot is held for the wait (#22).
# A hook on a bare "Bash" matcher sees a Monitor as a foreground Bash call and
# may refuse it, so (3) is spelled out as the form that gets through.
#
# pr-sentinel refuses a Monitor that polls `gh`, so for a CI wait the forms
# that pass both guards come first: its watcher for a pull request, and
# a `timeout` bound for a run with none. Neither assumes pr-sentinel is there.
def _fixups(alt, cfg):
    if cfg.get('polls_gh'):
        return ('Instead: (1) %s; (2) to wait on a pull request\'s checks with '
                'pr-sentinel installed, launch its watcher with '
                'run_in_background: true, `bash <pr-sentinel plugin '
                'root>/scripts/pr-sentinel-watch.sh <PR>` — it wakes the '
                'session on a failure, a conflict or green; or (3) otherwise, '
                'bound the wait with `timeout` and run that with '
                'run_in_background: true, as `timeout <seconds> gh run watch '
                '<run-id> --exit-status` or `timeout <seconds> bash -c '
                '\'<loop>\'` — unbounded, it is refused in the background too. '
                'pr-sentinel refuses a Monitor that polls `gh`, so arm one '
                'only where it is not installed.' % alt)
    return ('Instead: (1) %s; (2) arm a Monitor whose script exits when the '
            'condition flips — it wakes the session with a dated event and '
            'holds no Bash task slot; or (3) bound the wait explicitly with '
            '`timeout <seconds> ...`, putting a loop inside it as '
            '`timeout <seconds> bash -c \'<loop>\'`. If another hook refuses '
            'the Monitor, use (3).' % alt)


def finding_a(cfg, what, alt):
    sev = DENY if cfg['poll_action'] == 'deny' else ASK
    cost = ('holds a task slot for the whole wait and hands back output that '
            'cannot be dated' if cfg.get('backgrounded')
            else 'blocks the session\'s main thread for the whole wait')
    msg = ('foreground-guard: %s — this %s. %s'
           % (what, cost, _fixups(alt, cfg)))
    if cfg['hint']:
        msg += ' This repo: %s' % cfg['hint']
    msg += ' ' + CONFIG_HINT
    return (sev, msg)


def finding_watch(cfg, seg_str, label, alt):
    shown = seg_str if len(seg_str) <= 80 else seg_str[:77] + '...'
    return finding_a(cfg, '`%s` runs in watch/follow mode (%s) and blocks '
                          'until killed' % (shown, label), alt)


def finding_loop(cfg):
    return finding_a(
        cfg, 'a `while`/`until`/`for` loop with `sleep` polls %s' % _where(cfg),
        'run the loop body ONCE now, dropping the loop and the `sleep`, and '
        'check again next turn if it is not ready')


def finding_sandwich(cfg):
    return finding_a(
        cfg, 'a repeat-with-sleep chain (`cmd; sleep N; cmd; ...`) polls %s'
             % _where(cfg),
        'run the check ONCE now, dropping the `sleep` and the repeat, and '
        'check again next turn if it is not ready')


def finding_sleep(cfg, secs):
    """The bare-sleep finding. An unresolvable duration gets its own first
    fix: the hook cannot expand `$DELAY` and neither can a reader, so the
    rewrite is to write the literal rather than to route the question at
    anyone."""
    parked = 'a background task' if cfg.get('backgrounded') else 'the main thread'
    if secs is None:
        desc = 'an unresolvable duration (treated as long)'
        alt = ('write the literal duration — the hook cannot expand it, and '
               'anything under the %g s floor never lands here'
               % cfg['sleep_floor_seconds'])
    else:
        desc = '~%g s' % secs
        alt = ('skip the wait — do the follow-up check now, and if the thing '
               'is not ready, come back next turn')
    return finding_a(cfg, '`sleep` parks %s for %s' % (parked, desc), alt)


def finding_slow(cfg, what, min_ms, timeout_ms, timeout_was_set):
    sev = DENY if cfg['slow_action'] == 'deny' else ASK
    cur = ('the %d ms timeout set on this call' % timeout_ms
           if timeout_was_set
           else 'the default %d ms timeout' % timeout_ms)
    msg = ('foreground-guard: this command matches %s, registered as needing '
           'at least %d ms, but it would run in the foreground with %s — the '
           'Bash tool will kill it before it finishes and the whole run is '
           'wasted. Fix: set `timeout: %d` on this Bash call, or run it with '
           'run_in_background: true.'
           % (what, min_ms, cur, min_ms))
    msg += ' ' + CONFIG_HINT
    return (sev, msg)


# ---------------------------------------------------------------------------
# Class A analysis
# ---------------------------------------------------------------------------

def analyze_class_a(raw, cfg, depth=0, piped=False):
    """Class A findings for a command string. Returns (findings, override,
    slept), where `slept` says a foreground `sleep` ran anywhere in it.
    `piped` says its stdout is a command substitution's pipe, which bash
    reads until every writer closes it, background jobs included (Q363).
    Recurses (bounded) into `bash -c '...'` / `eval ...` bodies so a quoted
    poll loop can't ride past the guard; `bash some-script.sh` stays opaque
    (no script-file inspection)."""
    findings = []
    state = {'override': None, 'slept': False}
    if depth > 3:
        return findings, None, False
    raw = shell_stdin_as_c(readable_lines(raw))

    expanded = []
    tokens, bodies, marker_re = tokenize_masked(raw, expanded)
    if tokens is None:
        return findings, None, False  # unparseable: fail-open, defer

    def recurse(body, in_loop=False, sub_piped=None):
        # A nested command string: its findings are this command's, an
        # override prefix inside it stands the whole call down, and a sleep
        # it runs inside this command's loop makes the loop a poll (Q359).
        nonlocal loop_sleep
        sub_f, sub_o, sub_slept = analyze_class_a(
            body, cfg, depth + 1, piped if sub_piped is None else sub_piped)
        findings.extend(sub_f)
        if state['override'] is None:
            state['override'] = sub_o
        state['slept'] = state['slept'] or sub_slept
        loop_sleep = loop_sleep or (sub_slept and in_loop)

    matchers = watch_matchers(cfg)
    exempts = exempt_matchers(cfg)
    floor = cfg['sleep_floor_seconds']

    # Per-segment classification. kind: 'sleep' | 'cmd' | None (empty/opaque).
    segs = []            # (kind, argv) for the sandwich rule, foreground only
    loop_sleep = False   # a foreground `sleep` inside a loop (any duration)
    sleep_findings = []
    any_bg = False
    bg_flags, pipe_flags, target_words = [], [], []
    opened = []          # compound keywords open at this segment, outermost first
    segments = split_segments(tokens, bg_flags, pipe_flags, target_words)
    for (group, _term), bg, holds_pipe, tgt in zip(
            segments, bg_flags, pipe_flags, target_words):
        bg = bg and not (piped and holds_pipe)
        any_bg = any_bg or bg
        # A segment opens or closes compounds only with its leading words, so
        # a sleep after `done` is outside the loop and judged on its own (Q283).
        timed = False
        held = len(opened)  # compounds open before this segment
        for t in group:
            if getattr(t, 'quoted_from', None) is not None:
                break
            # The `time` keyword times the compound after it, as strip_head
            # reads it: `time -p while ...` still opens the loop.
            if t == 'time' or (timed and t.startswith('-')):
                timed = True
                continue
            timed = False
            if t in COMPOUND_OPEN:
                opened.append(t)
            elif t in COMPOUND_CLOSE:
                # Only the opener's own closer pops it: a case pattern
                # `done)` leaves the loop around it open.
                if opened and CLOSER[opened[-1]] == t:
                    opened.pop()
                    held = min(held, len(opened))
            elif t not in OTHER_KEYWORDS:
                break
        in_loop = any(k in LOOP_KEYWORDS for k in opened)
        # A `for` this segment opens expands its word list once, where a
        # `while`/`until` condition re-runs every iteration.
        subst_in_loop = (any(k in LOOP_KEYWORDS for k in opened[:held])
                         or any(k in LOOP_KEYWORDS and k != 'for'
                                for k in opened[held:]))
        # A substitution runs where the segment holding it runs: in the
        # background job under `&`, and in the foreground under a `timeout`
        # wrap, because the shell expands it before `timeout` starts.
        for body in [] if bg else substitutions_in(group + tgt, bodies,
                                                   marker_re):
            recurse(body, subst_in_loop, True)
        state['timeout_wrapped'] = False
        argv = strip_head(list(group), state)
        if not argv:
            continue
        if bg or state['timeout_wrapped']:
            continue  # detached or explicitly bounded: exempt from Class A
        head = os.path.basename(argv[0])
        if head == 'sleep':
            secs = sleep_seconds(argv)
            segs.append(('sleep', argv))
            state['slept'] = True
            loop_sleep = loop_sleep or in_loop
            if secs is None or secs >= floor:
                sleep_findings.append(finding_sleep(cfg, secs))
            continue
        segs.append(('cmd', argv))
        if head in SHELL_NAMES:
            # bash -c 'while ...; do sleep 5; done': analyze the body.
            body = None
            for i, tok in enumerate(argv[1:-1], start=1):
                if tok == '-c':
                    body = argv[i + 1]
                    break
            if body:
                recurse(body, in_loop)
            continue
        if head == 'eval':
            recurse(' '.join(argv[1:]), in_loop)
            continue
        # Basename the head so `/usr/bin/tail -f` still matches `^tail`.
        seg_str = ' '.join([head] + argv[1:])
        # Allowlist wins over the watch/follow registry: a segment matching
        # an exempt pattern is quieted (a repo silencing a false-positive
        # built-in without disabling all of Class A).
        if any(rx.search(seg_str) for rx in exempts):
            continue
        for label, rx, alt in matchers:
            if rx.search(seg_str):
                findings.append(finding_watch(cfg, seg_str, label, alt))
                break

    # A heredoc body is not paired with the segment that reads it, so where
    # any segment is backgrounded its substitutions are left alone rather than
    # judged as foreground (parse uncertainty defers).
    if not any_bg:
        for body in heredoc_substitutions(expanded):
            recurse(body, sub_piped=True)

    if loop_sleep:
        # Loop-with-sleep: the canonical foreground poll. Any sleep duration
        # counts — the loop multiplies it. Subsumes the per-sleep findings.
        findings.append(finding_loop(cfg))
    else:
        # Chained repeat-with-sleep: the same command on both sides of a
        # sleep is a poll regardless of duration (`gh pr checks; sleep 5;
        # gh pr checks` waits below the bare-sleep floor but is still a
        # poll). A sleep between two different commands is one wait — a
        # settle after a kill, grace after a launch — and the floor judges
        # it the way it judges a leading `sleep 2 && curl`.
        sandwich = False
        for i, (kind, _) in enumerate(segs):
            if kind != 'sleep':
                continue
            before = {tuple(a) for k, a in segs[:i] if k == 'cmd'}
            after = {tuple(a) for k, a in segs[i + 1:] if k == 'cmd'}
            if before & after:
                sandwich = True
                break
        if sandwich:
            findings.append(finding_sandwich(cfg))
        findings += sleep_findings

    return findings, state['override'], state['slept']


# ---------------------------------------------------------------------------
# Class B analysis
# ---------------------------------------------------------------------------

# Interpreter options that consume the following word, which is what tells an
# option's argument from the script. Measured against GNU bash 5.3.15: the
# argument is a separate token, taken whenever a word follows (a trailing `-o`
# or `-O` with nothing after it lists the options instead), and a letter takes
# it wherever it sits in the cluster, so `bash -ox errexit gate.sh` runs
# `gate.sh` (Q149).
# There is no `--rcfile=path` form; bash rejects it as an invalid option.
SHELL_OPT_ARG_LETTERS = frozenset('coO')
SHELL_OPT_ARG_WORDS = frozenset({'--rcfile', '--init-file'})


def split_shell_options(argv):
    """Split an interpreter argv into the shell's own options and what follows.

    Returns `(opts, rest)`: `opts` pairs each option word with the separate
    argument it consumes, or None where it consumes none, and `rest` is the
    argv from the script word on. Reading stops at `--`, at `-`, and at the
    first non-option, so a `-n` past the script name belongs to the script.
    `+x` is an option too — bash accepts the `+` forms at invocation."""
    opts = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == '-' or tok == '--':
            i += 1
            break
        if len(tok) < 2 or tok[0] not in '-+':
            break
        if tok.startswith('--'):
            takes_arg = tok in SHELL_OPT_ARG_WORDS
        else:
            takes_arg = bool(SHELL_OPT_ARG_LETTERS & set(tok[1:]))
        if takes_arg and i + 1 < len(argv):
            opts.append((tok, argv[i + 1]))
            i += 2
        else:
            opts.append((tok, None))
            i += 1
    return opts, argv[i:]


def shell_noexec(opts):
    """True when the interpreter's own options carry noexec: the shell parses
    the script and executes nothing, so the segment can never be slow however
    it is registered. `opts` holds only the words ahead of the script or the
    `-c` body, so `bash gate.sh -n` — where `-n` belongs to the script — is
    still a real run. `-o noexec` counts (Q138), and `+n` or `+o noexec` turns
    it back off. bash resolves the two spellings as one setting, last wins, so
    `bash -n +o noexec gate.sh` runs the script (Q163)."""
    noexec = False
    for opt, arg in opts:
        if opt.startswith('--'):
            continue
        if 'n' in opt[1:] or ('o' in opt[1:] and arg == 'noexec'):
            noexec = opt[0] == '-'
    return noexec


def simple_commands(raw, depth=0):
    """Every simple command in `raw` the shell waits for, as an argv starting
    at its command word -- an `&`-detached one is skipped (Q247):
    heredoc bodies stripped, env prefixes and launcher wrappers peeled, `bash
    -c '...'` / `eval ...` bodies recursed into (bounded), a plain `bash
    script.sh` reduced to the script, and a parse-only `bash -n ...` dropped.
    Command substitutions, and those in an unquoted heredoc body, come out as
    commands of their own: the shell runs them before the command holding
    them, so even a parse-only `bash -n` does not stop them. Returns None when
    the string does not tokenize — the caller defers rather than guess."""
    if depth > 3:
        return []
    raw = shell_stdin_as_c(readable_lines(raw))
    expanded = []
    tokens, bodies, marker_re = tokenize_masked(raw, expanded)
    if tokens is None:
        return None
    out = []
    for body in heredoc_substitutions(expanded):
        sub = simple_commands(body, depth + 1)
        if sub is None:
            return None
        out += sub
    state = {'override': None}
    bg_flags, target_words = [], []
    segments = split_segments(tokens, bg_flags, targets=target_words)
    for (group, _term), bg, tgt in zip(segments, bg_flags, target_words):
        if bg:
            continue  # the shell waits for neither it nor its substitutions
        for body in substitutions_in(group + tgt, bodies, marker_re):
            sub = simple_commands(body, depth + 1)
            if sub is None:
                return None
            out += sub
        state['timeout_wrapped'] = False
        argv = strip_head(list(group), state)
        if not argv:
            continue
        if os.path.basename(argv[0]) in SHELL_NAMES:
            opts, rest = split_shell_options(argv)
            if shell_noexec(opts):
                continue  # parse-only: nothing under it runs
            body = None
            for opt, arg in opts:
                if arg is not None and opt.startswith('-') \
                        and not opt.startswith('--') and 'c' in opt[1:]:
                    body = arg
                    break
            if body is not None:
                sub = simple_commands(body, depth + 1)
                if sub is None:
                    return None
                out += sub
                continue
            argv = rest  # `bash scripts/gate.sh`: the script is the command
            if not argv:
                continue
        elif os.path.basename(argv[0]) == 'eval':
            sub = simple_commands(' '.join(argv[1:]), depth + 1)
            if sub is None:
                return None
            out += sub
            continue
        out.append(argv)
    return out


def runs_command(rx, argv):
    """True when `rx` matches at the command position of `argv` — the leftmost
    match has to begin inside the command word. That is what separates running
    a registered script from naming it: `scripts/gate.sh --all` matches,
    `grep -n foo scripts/gate.sh` does not."""
    m = rx.search(' '.join(argv))
    return m is not None and m.start() < len(argv[0])


def runs_target(name, glob_pat, argv):
    """True when `argv` runs command `name` with an argument word matching
    `glob_pat`. The command word is compared by basename and each argument is
    glob-matched as a WHOLE token, so a quoted argument that merely mentions
    the target (`make -n help NOTE="... e2e ..."`) can never fire (#21)."""
    return os.path.basename(argv[0]) == name and \
        any(fnmatch.fnmatchcase(a, glob_pat) for a in argv[1:])


def analyze_class_b(raw, cfg, timeout_ms, timeout_was_set):
    """Class B findings: registered slow command about to run with an
    inadequate foreground timeout. Two registration forms:

      * regex -> ms: matched at the command position of a simple command, so
        a pattern naming a script fires on the invocation and not on a
        `grep`/`wc`/commit message that merely mentions the path (#16);
        prefix a pattern with `.*` to match an argument instead — which puts
        the whole segment, quoted arguments included, in scope.
      * command -> {argument glob -> ms}: the hook does the anchoring itself —
        exact command word, whole-token glob per argument — so the common
        `make <target>` case needs no regex and cannot leak into a quoted
        argument (#21).

    The registry ships empty and is populated per-repo."""
    findings = []
    commands = simple_commands(raw)
    if commands is None:
        return findings  # unparseable: fail-open, defer
    for pat, spec in cfg['slow_commands'].items():
        if isinstance(spec, dict):
            for glob_pat, min_ms in spec.items():
                if timeout_ms >= min_ms:
                    continue
                if any(runs_target(pat, glob_pat, argv) for argv in commands):
                    findings.append(finding_slow(
                        cfg, 'the slow-command target `%s %s`'
                        % (pat, glob_pat), min_ms, timeout_ms,
                        timeout_was_set))
            continue
        min_ms = spec
        if timeout_ms >= min_ms:
            continue
        try:
            rx = re.compile(pat)
        except re.error:
            continue  # a broken pattern loses itself
        if any(runs_command(rx, argv) for argv in commands):
            findings.append(finding_slow(
                cfg, 'the slow-command pattern `%s`' % pat, min_ms,
                timeout_ms, timeout_was_set))
    return findings


# ---------------------------------------------------------------------------
# Hook entry point
# ---------------------------------------------------------------------------

def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return  # unparseable input: fail-open
    # Matched by name so a Monitor arrives as itself and defers here. From
    # Claude Code 2.1.321 a bare "Bash" matcher also catches Monitor, with
    # tool_name rewritten to "Bash" and only command and description kept,
    # so the advised Monitor until-loop read as a foreground poll.
    if data.get('tool_name') != 'Bash':
        return
    tool_input = data.get('tool_input') or {}
    command = tool_input.get('command') or ''
    if not command.strip():
        return
    if os.environ.get('FOREGROUND_GUARD_DISABLE') == '1':
        return

    cfg = load_config()
    # Backgrounding answers Class B and only Class B (see below); Class A
    # findings read it to word themselves for a detached wait.
    cfg['backgrounded'] = tool_input.get('run_in_background') is True
    cfg['polls_gh'] = bool(GH_COMMAND_RE.search(command))
    # Class A analysis always runs: it is also the only place the
    # FOREGROUND_GUARD_OVERRIDE=<reason> prefix is parsed, and the override
    # must still clear a Class B block when poll is disabled.
    findings, override, _ = analyze_class_a(command, cfg)
    # The agent has asserted the wait is wanted, and a wrong assertion costs
    # waiting and nothing else. Defer rather than route it at a human: an
    # approved prompt would add a context switch and no information. Not an
    # allow — normal permissions and the sibling guards still see the call —
    # and the stated reason is on the command string, which the transcript
    # keeps whether or not this hook says anything.
    if override is not None:
        return
    if not cfg['poll_enabled']:
        findings = []

    # `run_in_background: true` is the fix Class B teaches, so a backgrounded
    # slow command passes untouched. A backgrounded poll does NOT pass: the
    # wait moves off the main thread but still holds a task slot, and the
    # agent still returns to a read whose freshness it cannot judge.
    if cfg['slow_enabled'] and cfg['slow_commands'] and not cfg['backgrounded']:
        timeout_ms = tool_input.get('timeout')
        timeout_was_set = isinstance(timeout_ms, (int, float)) \
            and not isinstance(timeout_ms, bool)
        if not timeout_was_set:
            try:
                timeout_ms = int(os.environ.get('BASH_DEFAULT_TIMEOUT_MS', ''))
            except ValueError:
                timeout_ms = DEFAULT_BASH_TIMEOUT_MS
        findings += analyze_class_b(command, cfg, int(timeout_ms),
                                    timeout_was_set)

    if not findings:
        return  # nothing to object to: defer to normal permissions

    severity = max(sev for sev, _ in findings)
    # De-duplicate reasons while keeping order; cap so the prompt stays
    # readable.
    reasons, seen = [], set()
    for sev, reason in sorted(findings, key=lambda f: -f[0]):
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)
    reason = ' | '.join(reasons[:3])

    mode = data.get('permission_mode') or ''
    decision = 'deny' if severity == DENY else 'ask'
    # Only a config-de-escalated `ask` reaches here, and an unattended mode is
    # where it cannot be answered: in `dontAsk` Claude Code turns it into its
    # own generic deny and the reason is lost, and in `bypassPermissions` it
    # stalls on a prompt with no one there. Deny instead: equally blocking, and
    # the reason is fed back so the agent self-corrects.
    if decision == 'ask' and mode in UNATTENDED_MODES:
        decision = 'deny'
    if decision == 'deny':
        reason = note_discarded_writes(reason + ' ' + deny_tail(), command)
    reason = note_open_quote(reason, command)
    print(json.dumps({'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': decision,
        'permissionDecisionReason': reason}}))


if __name__ == '__main__':
    try:
        stricter_reading(main)
    except Exception:  # noqa: BLE001 — fail-open on any infrastructure error
        if os.environ.get('FOREGROUND_GUARD_DEBUG') == '1':
            raise
        sys.exit(0)
