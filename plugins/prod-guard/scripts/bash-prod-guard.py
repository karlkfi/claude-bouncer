#!/usr/bin/env python3
"""PreToolUse hook: block mutating commands aimed at production targets and
block mutating commands that rely on shared ambient context instead of
pinning their target.

Two distinct threat models, kept distinct in the code:

1. **Prod blast-radius** — a mutating verb (`kubectl delete`, `terraform
   destroy`, `gcloud ... update`) whose *resolved* target is a production
   environment. Explicit targeting does not prevent this — `kubectl --context
   prod delete ns x` is explicit AND catastrophic — so the guard classifies
   the resolved target against a configurable denylist and hard-blocks
   (`deny`) mutations that land on prod.

2. **Ambient-context clobbering** — a mutating command that relies on shared
   mutable state (the kubeconfig current-context, the active gcloud config,
   the docker context, the default aws profile) instead of pinning its
   target. A parallel session can repoint that state between the moment the
   command is written and the moment it runs, silently redirecting the
   mutation. The guard denies (`deny`) with a fix-it that tells the caller to
   pin the target with the tool's flag and retry.

Decision semantics (per simple command; worst verdict wins across a chain):

  * read-only verb, uncovered tool, or non-prod explicit target -> **defer**
    (no output; normal permission settings apply — this guard never emits
    `allow`, so it composes with other guards instead of overriding them).
  * mutating verb + target classified PROD                      -> **deny**,
    downgradable to `ask` with a `PROD_GUARD_OVERRIDE=<reason>` prefix — or
    with `PROD_GUARD_SESSION_OVERRIDE=<reason>`, which additionally records a
    session-scoped grant for the explicit prod target(s) once the human
    approves (detected by the PostToolUse hook: it only fires if the command
    ran). Later prefixed commands against granted targets in the same session
    defer silently; unprefixed commands, other targets, other sessions, and
    expired grants (8 h TTL) still deny/ask as usual.
  * mutating verb + explicit target that matches no pattern     -> **ask**
    (fail CLOSED on the security decision: unknown is never silently allowed).
  * mutating verb + no explicit target (ambient context)        -> **deny**
    with a self-healing fix-it (add the pin flag and retry): the ambient
    target is clobber-prone shared state, so the command cannot run until the
    target is explicit. Downgradable to `ask` with `PROD_GUARD_OVERRIDE`.
  * target-repointing switch commands (`kubectl config use-context`,
    `kubectx`, `gcloud config set`, `az account set`, `docker context use`)
    -> **deny** regardless of the new target's classification: they repoint
    the very shared state threat model 2 is about for *every* parallel
    session, and each has a per-command pin flag that makes the switch
    unnecessary. The fix-it names that flag; `PROD_GUARD_OVERRIDE` downgrades
    to ask when a switch is genuinely intended.
  * other shared-state writers -> **ask** (deny when a named target
    classifies PROD): credential logins and config edits with no per-command
    pin alternative (`gcloud auth`, `oc login`, `aws configure`, kubeconfig
    edits), and the namespace switches (`kubens`, `oc project`) whose clobber
    blast radius stays inside an already-guarded cluster.

Fail modes: fail OPEN on infrastructure errors (unparseable input, missing or
damaged config — the hook never breaks the session), fail CLOSED on the
security decision (unknown target + mutating verb prompts; an exception while
judging a command that names a covered tool denies). When unsure whether a verb mutates, it is treated as mutating:
false negatives (an unrecognized destructive form) are the failure mode to
fear; a false positive costs one keystroke.

Target classification is pure local string work: the guard parses the flag or
reads the tool's local config file (kubeconfig current-context, gcloud active
config, docker config.json, azure profile). It never makes a network or
cluster call.

Reads the hook JSON on stdin, emits a PreToolUse decision on stdout.
"""
import bisect
import collections
import functools
import hashlib
import itertools
import json
import math
import os
import re
import shlex
import subprocess
import sys

# The parsing primitives every claude-bouncer guard shares. The copy under this
# plugin's `lib/` is vendored from the repository root; see scripts/sync-lib.py.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
from bouncer_parse import (                                    # noqa: E402
    ASSIGN_APPEND, ASSIGN_SUBSCRIPT, ASSIGNMENT_RE, MAX_SUBST_DEPTH, PUNCT_CHARS,
    QuotedStr,
    QuoteTrackingLexer, assignment_end, command_substitutions, is_assignment,
    is_reserved_word,
    newlines_to_semicolons, separate_keywords, split_assignment, strip_comments,
    strip_heredoc_bodies, strip_sh_keywords,
)
from bouncer_crash import leading_override, unread_reason  # noqa: E402
from bouncer_grants import grants_path, load_grants, record_grants  # noqa: E402
from bouncer_stdin import shell_stdin_as_c                     # noqa: E402
from bouncer_wrappers import (                                 # noqa: E402
    WRAPPER_GRAMMAR, WRAPPER_VALUE_OPTS, wrapper_option)
import time
from bouncer_parse import (                                    # noqa: E402
    note_discarded_writes, note_open_quote, readable_lines, readable_tokens)

# ---------------------------------------------------------------------------
# Target classification: PROD / NONPROD / UNKNOWN
# ---------------------------------------------------------------------------

# Built-in production patterns. A target matching any of these is PROD.
# Word-bounded so `prod` matches `gke_acme_prod-us` and `my-prod-cluster`
# but not `product-demo`... it DOES match `product` ("prod" + "uct" is
# blocked by the boundary? no — see the optional `(uction)?` group); the
# bias is deliberate: over-matching prod costs a prompt, under-matching
# costs an outage.
BUILTIN_PROD = [
    r'(^|[^a-z0-9])prod(uction)?([^a-z0-9]|$)',
    r'(^|[^a-z0-9])prd([^a-z0-9]|$)',
    r'(^|[^a-z0-9])live([^a-z0-9]|$)',
]

# Built-in non-production patterns: local cluster providers, loopback
# registries, and the common environment names. Checked after the built-in
# prod list, so a name matching both built-in lists (e.g. `prod-staging-mirror`)
# classifies PROD — but see classify(): a *config* nonprod entry outranks these
# built-in prod patterns, which is the escape hatch for heuristic false
# positives.
BUILTIN_NONPROD = [
    r'^kind-', r'^k3d-', r'minikube', r'docker-desktop', r'desktop-linux',
    r'colima', r'rancher-desktop', r'orbstack',
    r'localhost', r'127\.0\.0\.1', r'\[::1\]',
    r'(^|[^a-z0-9])(dev|develop|development|test|testing|qa|e2e|ci|sandbox|sbx'
    r'|stage|staging|stg|local|demo|lab|preview|scratch)([^a-z0-9]|$)',
]

_PATTERNS = None  # (cfg_prod, cfg_nonprod, builtin_prod, builtin_nonprod), lazy


def _config_paths():
    """Candidate config files, later entries win nothing — all are additive."""
    paths = []
    home = os.environ.get('HOME')
    if home:
        paths.append(os.path.join(home, '.claude', 'prod-guard.json'))
    proj = os.environ.get('CLAUDE_PROJECT_DIR')
    if proj:
        paths.append(os.path.join(proj, '.claude', 'prod-guard.json'))
    extra = os.environ.get('PROD_GUARD_CONFIG')
    if extra:
        paths.append(extra)
    return paths


def _open_text(path):
    """`path` open for reading, or OSError. A byte that is not text loses
    itself and not the file, and a byte order mark is dropped."""
    try:
        return open(path, encoding='utf-8-sig', errors='replace')
    except ValueError as error:  # a NUL in the path
        raise OSError(str(error)) from None


def _read_json(path):
    """The object a JSON file holds, or {} when it is missing, does not parse
    or holds something else."""
    try:
        with _open_text(path) as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _pattern_list(value):
    """The patterns a config key holds. One string is one pattern, unless it
    is blank."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, list):
        return []
    return [p for p in value if isinstance(p, str)]


def _load_config_file(path):
    """Read {"prod": [...], "nonprod": [...]} from a JSON config file.

    A bad file loses only that source and a bad key only that key: fail-open
    on config infrastructure, but the built-in patterns still apply so the
    boundary never disappears because of a typo.
    """
    data = _read_json(path)
    # An empty pattern matches every name, so one here would clear them all.
    nonprod = [p for p in _pattern_list(data.get('nonprod')) if p.strip()]
    return _pattern_list(data.get('prod')), nonprod


def _split_pattern_list(raw):
    """Split an env-var pattern list on `;` or newlines (regexes may contain
    `,` and `:`, the separators sibling guards use for path lists)."""
    return [p.strip() for p in re.split(r'[;\n]', raw or '') if p.strip()]


def _compile(patterns):
    out = []
    for p in patterns:
        try:
            out.append(re.compile(p, re.IGNORECASE))
        except (re.error, OverflowError, RecursionError):
            continue  # a broken pattern loses itself, not the whole list
    return out


def load_patterns():
    """Compile built-ins and config (user file + project file +
    PROD_GUARD_CONFIG file + PROD_GUARD_{PROD,NONPROD}_PATTERNS env vars) into
    four provenance-tagged lists: (cfg_prod, cfg_nonprod, builtin_prod,
    builtin_nonprod).

    Config is additive to the *set* of patterns — it can only add regexes,
    never delete a built-in — but it carries higher precedence than the
    built-ins in classify(): a human-vetted config `nonprod` entry can clear a
    built-in prod heuristic (see classify()). Narrowing the boundary still
    requires an explicit, reviewable config line — never a silent code
    default."""
    global _PATTERNS
    if _PATTERNS is not None:
        return _PATTERNS
    cfg_prod, cfg_nonprod = [], []
    for path in _config_paths():
        p, n = _load_config_file(path)
        cfg_prod += p
        cfg_nonprod += n
    cfg_prod += _split_pattern_list(os.environ.get('PROD_GUARD_PROD_PATTERNS'))
    cfg_nonprod += _split_pattern_list(os.environ.get('PROD_GUARD_NONPROD_PATTERNS'))
    _PATTERNS = (
        _compile(cfg_prod), _compile(cfg_nonprod),
        _compile(BUILTIN_PROD), _compile(BUILTIN_NONPROD),
    )
    return _PATTERNS


_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})


def gh_strict_enabled(seg_env):
    """True when gh's collaboration-metadata tier is opted out — every mutating
    gh verb is prod-classified (the pre-#18 behavior), for issue-ops shops that
    wire issue/PR comments to deployments. Turned on by a truthy
    PROD_GUARD_GH_STRICT (segment env then process env) or `"gh_strict": true`
    in any prod-guard.json config file. Strengthening-only: any source can turn
    it on and none can turn it off, matching the additive config philosophy
    (loosening the boundary must be a code change, not config drift)."""
    val = seg_env.get('PROD_GUARD_GH_STRICT') or os.environ.get('PROD_GUARD_GH_STRICT')
    if val and val.strip().lower() in _TRUTHY:
        return True
    # A bad or missing config leaves the tier on.
    return any(_read_json(path).get('gh_strict') is True
               for path in _config_paths())


# `echo` and one plain word, which is what it prints.
_ECHO_WORD_RE = re.compile(r'\s*echo\s+(["\']?)[\w@:./%+=,-]+\1\s*')
_OPENS_SUBSTITUTION_RE = re.compile(r'\$\((?!\()|`|\$\{[\s|]')


def _outside_substitutions(value):
    """`value` with each command substitution emptied, other than an `echo` of
    one word. A sandbox word in one, like the `dev` in `$(cat f 2>/dev/null)`,
    says nothing about what it prints (Q512). Splitting an unquoted `$C` can
    leave the first words of one, so an unclosed one is dropped to the end."""
    spans, out, at = [], [], 0
    bodies = command_substitutions(value, quotes=False, spans=spans)
    for body, (start, end) in zip(bodies, spans):
        out += [value[at:start],
                '(%s)' % (body if _ECHO_WORD_RE.fullmatch(body) else '')]
        at = end
    return _OPENS_SUBSTITUTION_RE.split(''.join(out) + value[at:], 1)[0]


def classify(value):
    """'prod' | 'nonprod' | 'unknown' for a target string (context name,
    project id, profile, subscription, registry ref, repo slug...).

    Precedence, strictest-authority first — config beats built-ins, and within
    each provenance tier prod beats nonprod:

      1. config  prod    -> prod   (an explicit denylist entry wins outright)
      2. config  nonprod -> nonprod (a human-vetted allowlist entry can clear a
                                     built-in prod heuristic — the config
                                     escape hatch for false positives like a
                                     repo slug that merely contains 'prod')
      3. builtin prod    -> prod   (word-bounded prod/prd/live heuristic)
      4. builtin nonprod -> nonprod (outside a command substitution)

    Fail-closed ordering is preserved *within* each tier (prod checked before
    nonprod), so an ambiguous name still fails toward the stricter class among
    equally-authoritative patterns. No match at all is 'unknown' — which the
    policy treats as ask, never allow (deny-on-unknown / fail-closed)."""
    if not value:
        return 'unknown'
    cfg_prod, cfg_nonprod, builtin_prod, builtin_nonprod = load_patterns()
    for rx in cfg_prod:
        if rx.search(value):
            return 'prod'
    for rx in cfg_nonprod:
        if rx.search(value):
            return 'nonprod'
    for rx in builtin_prod:
        if rx.search(value):
            return 'prod'
    outside = _outside_substitutions(value)
    for rx in builtin_nonprod:
        if rx.search(outside):
            return 'nonprod'
    return 'unknown'


# ---------------------------------------------------------------------------
# Shell parsing: raw command string -> simple commands
# ---------------------------------------------------------------------------

# Shells whose `-c <string>` argument is itself a command to evaluate.
SHELL_NAMES = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh'})

# Wrappers that prefix another command without changing its meaning for our
# purposes. `xargs` is handled separately (it takes its own flags).
PLAIN_WRAPPERS = frozenset({'command', 'nohup', 'time', 'builtin', 'exec',
                            'stdbuf', 'unbuffer', 'nice', 'ionice', 'setsid'})

# Wrappers that take one operand between their options and the command:
# timeout's duration, chrt's priority, taskset's CPU mask.
OPERAND_WRAPPERS = frozenset({'timeout', 'chrt', 'taskset'})


def heredoc_openers(line):
    """Heredoc delimiters opened on one line, in the order the bodies follow:
    a list of (delimiter, quoted, strip_tabs). Only `<<` outside quotes counts
    — inside quotes it is ordinary text — and `<<<` is a here-string, not a
    heredoc. `quoted` is true when the delimiter word carried any quoting
    (`<<'EOF'`, `<<"EOF"`, `<<\\EOF`), which is what makes the body literal."""
    out = []
    i, n = 0, len(line)
    quote = None
    while i < n:
        c = line[i]
        if quote is not None:
            if c == '\\' and quote == '"' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c == '\\':
            i += 2
            continue
        if c in '\'"':
            quote = c
            i += 1
            continue
        if not line.startswith('<<', i) or line.startswith('<<<', i):
            i += 1
            continue
        i += 2
        strip_tabs = i < n and line[i] == '-'
        if strip_tabs:
            i += 1
        while i < n and line[i] in ' \t':
            i += 1
        word, quoted = [], False
        while i < n:
            c = line[i]
            if c == '\\' and i + 1 < n:
                quoted = True
                word.append(line[i + 1])
                i += 2
            elif c in '\'"':
                quoted = True
                q, i = c, i + 1
                while i < n and line[i] != q:
                    word.append(line[i])
                    i += 1
                i += 1
            elif c in ' \t<>|&;()':
                break
            else:
                word.append(c)
                i += 1
        if word:
            out.append((''.join(word), quoted, strip_tabs))
    return out


def strip_quoted_heredocs(raw):
    """Drop the bodies of heredocs whose delimiter is quoted (`<<'EOF'`).

    The shell performs no expansion and runs nothing from such a body — it is
    literal text handed to the command's stdin — so scanning it for commands
    only ever produces false positives. Prose that quotes a command (a commit
    message, a doc edit, a `python3 - <<'PY'` script) is the common case.

    This is the one place that removes segments from inspection, so it stays
    tight: only a quoted delimiter strips anything, the closing delimiter must
    actually appear (an unterminated heredoc leaves the text in place), and a
    body is never scanned for further heredoc openers. Unquoted `<<EOF` does
    expand and keeps its current treatment."""
    if '<<' not in raw:
        return raw
    lines = raw.split('\n')
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for delim, quoted, strip_tabs in heredoc_openers(line):
            j = i
            while j < len(lines):
                probe = lines[j].lstrip('\t') if strip_tabs else lines[j]
                if probe == delim:
                    break
                j += 1
            if j == len(lines):
                break  # no terminator: not a heredoc we understand, keep it all
            if not quoted:
                out.extend(lines[i:j])
            out.append(lines[j])
            i = j + 1
    return '\n'.join(out)


_HEREDOC_ESCAPE = re.compile(r'\\([`$\\\n])')


def _unescape(m):
    return '' if m.group(1) == '\n' else m.group(1)


# A backtick no odd run of backslashes escapes (Q322).
_LIVE_BACKTICK = re.compile(r'(?<!\\)((?:\\\\)*)`')


class _Tokens(list):
    """A token stream that records whether a substitution body nested past
    ``MAX_SUBST_DEPTH`` was left unread (Q342)."""
    too_deep = False


class _DeepBody(str):
    """Stands in the token stream for a substitution body found at
    ``MAX_SUBST_DEPTH``, until `tokenize` reads it afresh and splices it in."""


# How many bodies past the cap `tokenize` reads afresh. Each read reaches 26
# levels deeper, so a single chain is read 545 levels down, past the ~500
# where unbounded recursion used to fail. Reading costs time quadratic in the
# depth, so anything past the budget is left unread, and the command asks.
_DEEP_BODY_BUDGET = 20


def _tokenize_body(body, depth, deep):
    """Tokenize a substitution body found at ``depth``, or past the cap leave
    a `_DeepBody` for `tokenize` to read, noting that in ``deep``. Unbounded,
    the recursion exhausted Python's stack near 500 levels and the hook
    deferred (Q342)."""
    if depth >= MAX_SUBST_DEPTH:
        deep.append(body)
        return [_DeepBody(body)]
    tokens = _tokenize(readable_lines(body), depth + 1)
    if getattr(tokens, 'too_deep', False):
        deep.append(body)
    return tokens


# Both of `judge`'s readings parse the same text, which is most of what a deep
# nest costs. Nothing changes a stream once it is returned. Few are kept: a run
# of `eval`s over a long text parses a new one each time.
@functools.lru_cache(maxsize=8)
def tokenize(raw):
    """Tokenize ``raw`` (see `_tokenize`), then read each body left at the
    depth cap from a fresh stack and splice it in where it would have gone,
    until none is left or `_DEEP_BODY_BUDGET` is spent. The recursion is
    bounded per read, so a production target nested hundreds of levels deep
    is still judged where it sits (Q396). A body past the budget, or one that
    does not lex, is dropped, and ``too_deep`` stays set so the command asks."""
    tokens = _tokenize(raw, 0)
    budget = _DEEP_BODY_BUDGET
    while tokens is not None and tokens.too_deep:
        at = [i for i, t in enumerate(tokens) if isinstance(t, _DeepBody)]
        if not at:
            break
        for i in reversed(at):
            body = None
            if budget > 0:
                budget -= 1
                body = _tokenize(readable_lines(tokens[i]), 0)
            tokens[i:i + 1] = body or []
    return tokens


def _tokenize(raw, depth=0):
    """shlex-tokenize with POSIX quoting and punctuation grouping. Newlines
    are rewritten to `;` first, because shlex treats a newline as plain
    whitespace, which would merge `true\ncmd` into one segment. Comments are
    stripped before that rewrite, by bash's rule, so a comment ends at its own
    newline: shlex's reads to the next newline, and none is left (Q224).

    Each command substitution bash would run -- unquoted or inside double
    quotes, `$(...)` or backticks -- is found structurally and its body is
    tokenized as its own commands, inserted ahead of the simple command it
    sits in, which is where bash runs it. Rewriting the substitution to a
    separator instead is not enough: inside double quotes the separator lands
    in a quoted word and shlex keeps the word whole, hiding the command
    (Q196). Single quotes keep a substitution literal, so it is left alone.
    The word that held it keeps its original text, so `--context="$(x)"`
    still reads as unresolved. A backtick the scan could not pair is still
    rewritten to `;`, the fail-safe direction. An escaped one is left for the
    lexer, which drops the backslash as bash does: inside double quotes it
    reaches a `bash -c` body as the substitution the child runs (Q322).

    A body nested deeper than ``MAX_SUBST_DEPTH`` is not tokenized here: a
    `_DeepBody` holds its place, and the stream returned says so in
    ``too_deep``. What sits beside it at a shallower depth is still read.

    Returns None on unbalanced quotes (caller defers: fail-open on parse
    errors)."""
    _in_time()
    expanded, unterminated, deep = [], [], []
    script = shell_stdin_as_c(raw)
    raw = _strip_comments(strip_heredoc_bodies(script, expanded, unterminated))
    spans = []
    bodies = command_substitutions(raw, spans=spans)
    if bodies and '<<' in script and not _stripped:
        # A body is tokenized on its own, so it needs its own heredocs whole: a
        # `<<F` with no closing line takes the quote after it (Q526).
        own = []
        kept = command_substitutions(strip_heredoc_bodies(
            script, own, own_level_only=True))
        if len(kept) == len(bodies):
            bodies, expanded = kept, own
    sentinels = _subst_sentinels(raw)
    masked = _mask_substitutions(raw, spans[:_SUBST_MAX], sentinels)
    masked = newlines_to_semicolons(_LIVE_BACKTICK.sub(r'\1;', masked))
    try:
        try:
            tokens = _Tokens(_hoist_substitutions(
                _lex_semicolons(masked), raw, spans, bodies, sentinels, depth,
                deep))
        except ValueError:
            # The substitutions go unread here, and what is beside them does
            # not.
            tokens = _Tokens(_redirects_last(readable_tokens(script) or ()))
            if not tokens:
                return None
        # Every body is stripped above, so the ones this guard still has to see
        # come back through the out-lists and are appended as their own
        # segments: the ones bash would EXPAND, and the ones whose terminator
        # never appeared. Dropping either would hide a `kubectl delete` written
        # inside a heredoc -- a false negative, the one direction this guard
        # must not move in, and an unterminated body is malformed input, where
        # judging the text beats trusting the friendlier reading. They are
        # appended rather than left inline because a body is data: an
        # apostrophe in one would otherwise open a quote for the rest of the
        # command.
        #
        # Quote characters in an expanded body are literal text, so its
        # substitutions are scanned with quoting off: `'$(cmd)'` there still
        # runs `cmd`. The same apostrophe can leave the body unlexable, which
        # costs the body's own words and nothing else.
        #
        # An expanded body's text is read the way the command receives it, with
        # the escapes bash removes already gone: `\``, `\$`, `\\` and a
        # backslash-newline (Q284). Left in, `\`` reads as an escaped character
        # rather than the backtick a shell reading the body runs, and a `#`
        # between two of them took the rest of the line as a comment. The
        # substitution scan keeps the raw text, since that is what bash expands,
        # and the unescaped text gets a second one with quoting on, for what a
        # shell reading the body runs: lexing alone leaves `"\$(cmd)"` whole.
        heredocs = ([(b, True) for b in expanded]
                    + [(b, False) for b in unterminated])
        for body, unescape in heredocs:
            text = _HEREDOC_ESCAPE.sub(_unescape, body) if unescape else body
            subs = command_substitutions(body, quotes=False)
            if unescape:
                subs += command_substitutions(text)
            for sub in subs:
                sub_tokens = _tokenize_body(sub, depth, deep)
                if sub_tokens:
                    tokens.append(';')
                    tokens.extend(sub_tokens)
            try:
                body_tokens = _lex_semicolons(
                    _strip_comments(text, quotes=False)
                    .replace('`', ';').replace('\n', ';'))
            except ValueError:
                continue
            tokens.append(';')
            tokens.extend(body_tokens)
        tokens.too_deep = bool(deep)
        return tokens
    except ValueError:
        return None


# A substitution is masked to a run of private-use characters the same length
# as its text before lexing, so the lexer reads it as part of whatever word it
# sits in, and the word can be restored to its original text with every offset
# `QuotedStr.quoted_from` holds still valid. The opener and fill characters are
# picked from ones the command does not hold, so its own text never reads as a
# marker.
_SUBST_BASE = 0xe100
_SUBST_MAX = 0xf8ff - _SUBST_BASE
# Past the first 256, sentinels come from the supplementary private-use planes,
# so only a command holding over 130,000 of these characters runs out.
_SENTINEL_RANGES = (range(0xe000, _SUBST_BASE), range(0xf0000, 0x110000))


def _subst_sentinels(raw):
    held = set(raw)
    free = (chr(c) for r in _SENTINEL_RANGES for c in r if chr(c) not in held)
    pair = (next(free, None), next(free, None))
    return pair if pair[1] else None


def _subst_marker(sentinels, idx, length):
    opener, fill = sentinels
    return (opener + chr(_SUBST_BASE + idx) + fill * length)[:length]


def _mask_substitutions(raw, spans, sentinels):
    masked = raw
    for idx, (start, end) in enumerate(spans if sentinels else ()):
        masked = (masked[:start] + _subst_marker(sentinels, idx, end - start)
                  + masked[end:])
    return masked


def _strip_comments(raw, quotes=True):
    """`strip_comments` with every command substitution held out of it. Each
    substitution is masked, the comments outside them stripped, and the text
    put back. It predates `strip_comments` holding a backtick span and a
    double-quoted `$(...)` whole itself (Q254, Q257), and no test here
    changes outcome without it (Q288)."""
    spans = []
    command_substitutions(raw, quotes=quotes, spans=spans)
    spans = spans[:_SUBST_MAX]
    sentinels = _subst_sentinels(raw)
    if not spans or not sentinels:
        return strip_comments(raw)
    marker = re.compile('%s(.)%s*' % sentinels)
    return marker.sub(lambda m: raw[slice(*spans[ord(m.group(1)) - _SUBST_BASE])],
                      strip_comments(_mask_substitutions(raw, spans, sentinels)))


class _HoistSep(str):
    """The `;` after a hoisted substitution body: bash wrote no list there,
    so it does not end one (Q301)."""


_HOISTED = _HoistSep(';')


def _hoist_substitutions(tokens, raw, spans, bodies, sentinels, depth, deep):
    """Restore every masked word and insert each substitution body it held,
    tokenized, ahead of the simple command the word belongs to. A marker
    inside a comment never reaches a token, so a commented-out substitution
    stays unjudged, as bash leaves it unrun.

    Each body goes in inside `( … )`, since bash runs it in a subshell: what it
    assigns dies there, and `segment_layout` reads the parentheses as running
    apart, so nothing after it sees the assignment (Q290). A `{` ahead of the
    command stays ahead of the body, which a function runs at each call
    (Q523)."""
    if not sentinels:
        return tokens
    marker = re.compile('%s(.)%s*' % sentinels)
    out, seg_start, first = [], 0, True
    for t in tokens:
        if _is_operator_token(t):
            out.append(t)
            seg_start, first = len(out), True
            continue
        if sentinels[0] in t:
            words = [str(w) for w in strip_keywords(out[seg_start:])[0]] \
                if first else ()
            first = False
            if '{' in words:
                seg_start += len(words) - words[::-1].index('{')
            for m in marker.finditer(t):
                sub_tokens = _tokenize_body(
                    bodies[ord(m.group(1)) - _SUBST_BASE], depth, deep)
                if sub_tokens:
                    out[seg_start:seg_start] = ['('] + sub_tokens + [')',
                                                                      _HOISTED]
                    seg_start += len(sub_tokens) + 3
            restored = QuotedStr(marker.sub(
                lambda m: raw[slice(*spans[ord(m.group(1)) - _SUBST_BASE])], t))
            restored.quotes = getattr(t, 'quotes', frozenset())
            restored.quoted_from = getattr(t, 'quoted_from', None)
            t = restored
        out.append(t)
    return out


def _lex_semicolons(raw):
    lex = QuoteTrackingLexer(raw, posix=True, punctuation_chars=';()<>|&\n')
    lex.whitespace_split = True
    lex.commenters = ''  # stripped already, by bash's rule
    return _redirects_last(separate_keywords(list(lex)))


# What bash puts where a `<( … )` stands.
_PROCESS_FILE = '/dev/fd/63'
_FD_RE = re.compile(r'[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\}')


class _Command:
    """The simple command being read at one level of parentheses, and the
    tokens of those before it at that level. `process` says a `<( … )` holds
    it."""

    def __init__(self, process=False):
        self.process, self.done, self.cases = process, [], 0
        self.start()

    def start(self):
        self.words, self.redirects = [], []
        # Whether a reserved word may come next, whether a `[[` is open,
        # whether the next word is a redirect's file, and the last token
        # where it is a word that touches the operator after it.
        self.heading, self.testing = True, False
        self.names_file, self.touching = False, None

    def word(self, t):
        self.touching = t if getattr(t, 'glued', False) else None
        if self.names_file:
            # `<<- F` has the `-` apart.
            self.names_file = t == '-' and self.redirects[-1] == '<<'
            self.redirects.append(t)
            return
        if self.heading:
            self.heading = is_reserved_word(t) and t not in ('[[', 'case')
            if is_reserved_word(t):
                self.testing = t == '[['
                self.cases += (t == 'case') - (t == 'esac')
        elif self.testing:
            self.testing = not (is_reserved_word(t) and t == ']]')
        self.words.append(t)

    def redirect(self, op):
        if self.touching is not None and self.words \
                and self.words[-1] is self.touching \
                and _FD_RE.fullmatch(self.touching):
            self.words.pop()   # the `2` of a `2>`
        self.redirects.append(op)
        self.names_file = True

    def process_file(self, op):
        """Put a file name where a `<( … )` stands as an argument."""
        if not self.names_file and self.touching is None:
            self.words.append(_PROCESS_FILE)
        self.redirects.append(op)
        self.names_file, self.touching = False, None

    def end(self, *ops):
        self.done += [*self.words, *self.redirects, *ops]
        self.start()


def _redirects_last(tokens):
    """`tokens` with each redirect behind the last word of its command. Bash
    takes `>log kubectl delete x` and `kubectl >log delete x` as
    `kubectl delete x >log`, and every reader here takes an operator to end a
    command (Q529). What a `<( … )` runs goes behind the command too."""
    levels = [_Command()]

    def close(*ops):
        levels[-1].end(*ops)
        inner = levels.pop()
        outer = levels[-1]
        (outer.redirects if inner.process else outer.done).extend(inner.done)

    for t in tokens:
        if not _is_operator_token(t):
            levels[-1].word(t)
            continue
        if levels[-1].testing and not set(t) & set(';\n'):
            levels[-1].words.append(t)   # `[[ a < b ]]` compares
            continue
        for unit in _UNIT_RE.findall(t):
            cmd = levels[-1]
            if unit in ('<(', '>('):
                cmd.process_file(unit)
                levels.append(_Command(process=True))
            elif unit in _REDIRECTS:
                cmd.redirect(unit)
            elif unit == '(':
                cmd.end(unit)
                levels.append(_Command())
            elif unit == ')' and len(levels) > 1 and not cmd.cases:
                close(unit)
            else:
                cmd.end(unit)   # the `)` of a `case` pattern too
    while len(levels) > 1:
        close()
    levels[0].end()
    return levels[0].done


def _redirect_files(tokens):
    """The ids of the words in `tokens` that name a redirect's file. Each is a
    segment of its own, behind the body of any substitution it holds."""
    files, ahead, closed, due = set(), [], False, False
    for t in tokens:
        if not _is_operator_token(t):
            if due:
                files.add(id(t))
        elif t is _HOISTED:
            due = closed
        else:
            for unit in _UNIT_RE.findall(t):
                if unit in ('(', '<(', '>('):
                    ahead.append(due)
                elif unit == ')':
                    closed = ahead.pop() if ahead else False
                due = unit in _REDIRECTS
    return files


def _is_operator_token(t):
    return bool(t) and getattr(t, 'quoted_from', None) is None \
        and all(c in PUNCT_CHARS for c in t)


def split_simple_commands(tokens):
    """Split a token stream into simple commands on every operator token.

    Any all-punctuation token — `&&`, `|`, `;`, `(`, `)`, and also redirects
    like `>` — ends the current simple command, PROVIDED bash read it as an
    operator. Treating a redirect as a hard break is deliberately crude: the
    redirect target becomes a one-token "command" that matches no covered tool
    and is ignored. `_redirects_last` has put it behind its command's last
    word. A covered tool AFTER any operator still gets its own segment. Crude
    splitting only ever creates extra segments to inspect
    (false-positive direction), never hides one (false-negative direction).

    Quoting is the one place that argument fails, so `quoted_from` gates it
    (Q202). A word made entirely of punctuation chars has the TEXT of an
    operator and is not one: `kubectl ';' --context=prod delete pod x` cut
    after `kubectl`, and the flags naming the target landed in a segment
    headed by `--context=prod`, which matches no covered tool. That hides a
    covered command's argv rather than adding a segment.

    The `;` this guard appends itself for a heredoc body is a plain `str` with
    no such record, so it still separates — the fail-open direction
    `is_operator` documents, and the right one here."""
    groups, cur = [], []
    for t in tokens:
        if _is_operator_token(t):
            if cur:
                groups.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        groups.append(cur)
    return groups


# Reserved words that open a body bash may run any number of times, including
# none, and the words that close one. `for` and `select` are not in the shared
# keyword set, so they stand at the head of their own segment.
BLOCK_OPENERS = frozenset({'if', 'while', 'until', 'case'})
LOOP_OPENERS = frozenset({'while', 'until'})
BLOCK_HEADS = frozenset({'for', 'select'})
BLOCK_CLOSERS = frozenset({'fi', 'done', 'esac'})


# Operator units, longest first: shlex hands several back glued as one token
# (`);`, `&\n`, `()`).
_OP_UNITS = ('&>>', '<<<', '&&', '||', '|&', ';;', '>>', '<<', '>&', '<&',
             '&>', '>|', '(', ')', '|', '&', ';', '\n', '>', '<')
_LIST_OPS = frozenset({';', '\n', ';;', '&&', '||', '&', '|', '|&'})
_PIPE_OPS = frozenset({'|', '|&'})
_REDIRECTS = frozenset(_OP_UNITS) - _LIST_OPS - {'(', ')'}

_UNIT_RE = re.compile('[<>][(]|%s|.' % '|'.join(map(re.escape, _OP_UNITS)), re.S)


def _op_units(tok):
    out, i = [], 0
    while i < len(tok):
        unit = next((u for u in _OP_UNITS if tok.startswith(u, i)), tok[i])
        out.append(unit)
        i += len(unit)
    return out


def _goes_on(group, units):
    """Whether bash allows nothing but a newline next, so that a `;` there is
    one: after `&&`, `||` or a pipe, and between a function's name and its
    body."""
    if units:
        return units[-1] in ('&&', '||', '|', '|&') \
            or units == ['(', ')'] and not is_assignment(group[-1])
    words, body = strip_keywords(group) if 'function' in group else ((), ())
    return words[-2:-1] == ['function'] and not body


# What stands second in a test that `&&`, `||` or `(` comes ahead of.
_TEST_WORDS = frozenset((
    ']]', '=', '==', '!=', '=~', '-eq', '-ne', '-lt', '-le', '-gt', '-ge',
    '-nt', '-ot', '-ef'))


def segment_layout(tokens):
    """One entry per segment `split_simple_commands` makes, in its order:
    (the segment, its reserved words, the command behind them, the blocks
    those words open or close, whether the command is a pipeline stage, so
    nothing it assigns reaches the commands after it (Q300), and the
    subshells it sits in, outermost first, each named by where it opens.
    A subshell's assignments reach the commands inside it and stop at its
    end, so the caller scopes them by that depth (Q323). A `( … )` is one,
    and so are a piped block (Q444) and a list that ends in `&` (Q493).

    Each block is `('pop',)` or `('push', kind)`, in word order. A `{ …; }`
    pushes 'runs', an `if` or `case` 'maybe', a loop ('loop', its tokens up
    to `done`, or None where nothing closes it, which bash does not run), and
    a function body ('fn', name, the tokens between its braces, or none where
    nothing closes it, whether the definition runs apart). A function whose
    body is a `( … )` gives a change `('def', …)` of the same shape, on the
    segment behind the `(`, and its commands stay in a subshell here (Q523).

    Last, (the list operator ahead of the segment, the subshells opened after
    it): `'hoisted'` for the `;` a hoisted substitution body ends with, which
    bash never wrote (Q301), and `;;` for each of the operators that end a
    `case` arm."""
    segs, cur, ops, hoisted, inner = [], [], [], set(), set()
    # Where each unit of a segment stands: a token, and an offset in it.
    places = {}
    for n, t in enumerate(tokens):
        if _is_operator_token(t):
            if cur:
                segs.append([cur, []])
                cur = []
            if segs:
                offset = 0
                for unit in _op_units(str(t)):
                    if unit not in (';', ';;') or t is _HOISTED \
                            or not _goes_on(*segs[-1]):
                        places[len(segs) - 1, len(segs[-1][1])] = n, offset
                        segs[-1][1].append(unit)
                    offset += len(unit)
                if t is _HOISTED:
                    hoisted.add(len(segs) - 1)
                    inner.add((len(segs) - 1, len(segs[-1][1]) - 1))
            else:
                ops.extend(_op_units(str(t)))
        else:
            cur.append(t)
    if cur:
        segs.append([cur, []])

    def apart(first, last, opened=False, after=0):
        """Whether segments first..last are one stage of a pipeline. `opened`
        says a block opening at `first` already is, so a `|` ahead is that
        block's. A list that ends in `&` is a subshell (see `gather`)."""
        if not opened and starting(first) in _PIPE_OPS:
            return True
        return ending(last, after)[0] in _PIPE_OPS

    ends_at, ended, started, begun = {}, {}, {}, {}

    def starting(i):
        """The operator ahead of the command segment `i` is in, past any
        redirect or `( … )` in that command."""
        path, found = [], None
        while i not in started:
            path.append(i)
            j = i - 1
            at = len(segs[j][1] if i else ops)
            while at:
                u = (segs[j][1] if j >= 0 else ops)[at - 1]
                if (j, at - 1) in begun:
                    j, at = begun[j, at - 1]
                elif u in _REDIRECTS or (j, at - 1) in inner:
                    at -= 1
                else:
                    found = u
                    break
            # The `|` ahead of an opener is the block's.
            if at or j < 0 or j in opens:
                break
            i = j
        else:
            found = started[i]
        started.update(dict.fromkeys(path, found))
        return found

    def ending(j, at):
        """The list operator that ends the command at unit `at` of segment j,
        and where it stands, past any `( … )` or body in that command."""
        starts, found = [], (None, len(segs), 0)
        while j < len(segs):
            if (j, at) in ended:
                found = ended[j, at]
                break
            starts.append((j, at))
            units = segs[j][1]
            while at < len(units):
                u = units[at]
                if u == '(' and (j, at) in shut:
                    j, at = shut[j, at]
                    units = segs[j][1]
                elif (u in _LIST_OPS or u == ')') and (j, at) not in inner:
                    found = u, j, at
                    break
                at += 1
            if found[0] is not None or not units:
                break
            j, at = span.get(j + 1, [j + 1])[-1], 0
        ended.update(dict.fromkeys(starts, found))
        return found

    def background(last, after=0):
        """Where the background shell ends that the list from the command
        ending at segment `last` runs in, or None. A `|` joins two commands of
        the list and no more (Q493)."""
        passed, end = [], None
        while (last, after) not in ends_at:
            passed.append((last, after))
            op, k, at = ending(last, after)
            if op == '&':
                end = k + 1
            if op not in ('&&', '||', '|', '|&') or k + 1 >= len(segs):
                break
            if segs[k][1][at + 1:at + 2] == ['(']:
                last, after = k, at + 1
            else:
                last, after = span.get(k + 1, [k + 1])[-1], 0
        else:
            end = ends_at[last, after]
        ends_at.update(dict.fromkeys(passed, end))
        return end

    # Pair openers with closers and track parentheses, in one walk.
    # Each open `(` is named by where it stands, so two sibling subshells at
    # one depth are told apart.
    stripped, opens, closes, nest = [], {}, {}, []
    stack, case_parens, shut = [], [], {}
    parens = [(-1, k) for k, u in enumerate(ops) if u == '(']
    # Whether each lists plain words: an array's does, and so does a pattern
    # group in it. A `<( … )` in it runs commands.
    listing = [False] * len(parens)
    # The segments that list plain words, whether a `[[` is still open, and
    # whether each open `case` stands at a pattern.
    elements, testing, patterns = set(), False, []
    for i, (group, units) in enumerate(segs):
        words, body = strip_keywords(group)
        tests = [k for k, w in enumerate(words, 1) if w in ('[[', 'case')
                 and words[max(k - 2, 0):k - 1] != ['function']]
        # An array and a `case` pattern list plain words, a redirect names a
        # file, and what `case` or `[[` tests is no command. None has a word
        # that opens or closes a block.
        before = (segs[i - 1][1] if i else ops)[-1:]
        if _REDIRECTS.intersection(before) \
                or listing[-1:] == [True] \
                or patterns and patterns[-1] and stack[-1][1] == 'case' \
                and (words[:1] != ['esac'] or before in (['('], ['|'])):
            elements.add(i)
            words = []
        elif testing and _TEST_WORDS.intersection(
                [w for w in group if w != '!'][1:2]):
            words, body = [], ['[[', *group]
        elif testing:
            elements.add(i)
            words = []
        elif tests:
            at = tests[0]
            words, body = group[:at], group[at:] and ['[[', *group[at:]]
            testing = words[-1] == '[['
            if words[-1] == 'case' and group[-2:] == ['in', 'esac']:
                words = words[:-1]
        testing = testing and ']]' not in group
        stripped.append((words, body))
        nest.append(tuple(parens))
        for w in words:
            if w in BLOCK_CLOSERS or w == '}':
                if stack:
                    o, w0 = stack.pop()
                    closes.setdefault(i, []).append(o)
                    if w0 == 'case':
                        case_parens.pop()
                        patterns.pop()
            elif w in BLOCK_OPENERS or w == '{':
                stack.append((i, str(w)))
                opens.setdefault(i, []).append(str(w))
                if w == 'case':
                    case_parens.append(len(parens))
                    patterns.append(True)
        if body and body[0] in BLOCK_HEADS and i not in elements \
                and getattr(body[0], 'quoted_from', None) is None:
            stack.append((i, 'for'))
            opens.setdefault(i, []).append('for')
        for k, u in enumerate(units):
            if u == '(':
                parens.append((i, k))
                listing.append(k == 0 and (listing[-1:] == [True]
                                           or is_assignment(group[-1])))
            elif u == ')':
                # A `case` pattern's `)` opened nothing, so it closes nothing.
                if parens and not (case_parens
                                   and len(parens) <= case_parens[-1]):
                    shut[parens[-1]] = i, k
                    begun[i, k] = parens.pop()
                    listing.pop()
        if stack and stack[-1][1] == 'case':
            patterns[-1] = ';;' in units or ';&' in ''.join(units) \
                or patterns[-1] and ')' not in units
    # The first place each token object stands.
    index = {id(t): i for i, t in reversed(list(enumerate(tokens)))}
    span = {}
    for i, starts in closes.items():
        for o in starts:
            span.setdefault(o, []).append(i)
    layout, forks = [], []
    # Past the last `}` a function has no end, so bash runs none of it. Ahead
    # of it one may be closed where the walk above did not see it.
    last_brace = max((i for i, t in enumerate(tokens) if t == '}'), default=-1)

    def gather(first, last):
        """Open the shell of the list ending in `&` that starts here."""
        end = background(last)
        if end is not None and all(f[0] != end for f in forks):
            forks.append((end, len(nest[first]), first))

    def fork(first, last, opened):
        gather(first, last)
        if apart(first, last, opened):
            end = last if first in closes.get(last, ()) else len(segs)
            forks.append((end, len(nest[first]), first))

    def closed_at(first, last, inner=0):
        """The index of the token in segment `last` that closes a block
        segment `first` opens, or the end where nothing does. `inner` more
        that `first` opens inside it close there too, ahead of it."""
        shut = closes.get(last, [])
        if first not in shut:
            return len(tokens)
        closers = [x for x in stripped[last][0]
                   if x in BLOCK_CLOSERS or x == '}']
        at = [k for k, o in enumerate(shut) if o == first]
        return index[id(closers[at[inner]])]

    def loop(first, last, word):
        end = closed_at(first, last)
        return 'loop', None if end == len(tokens) \
            else tokens[index[id(word)]:end]

    def header(j):
        """How many of segment j's operators stand between the name of the
        function it defines and the body, or None where it defines none."""
        group, units = segs[j]
        if units[:2] == ['(', ')']:
            return 2
        return 0 if stripped[j][0][-2:-1] == ['function'] else None

    def defined(j):
        """The change for a function that segment j names and a `( … )` is
        the body of, if there is one."""
        opened = j, header(j)
        if opened not in shut:
            return []
        last, after = shut[opened]
        (n, start), (m, end) = places[opened], places[last, after]
        return [('def', str(segs[j][0][-1]),
                 [str(tokens[n])[start:], *tokens[n + 1:m],
                  str(tokens[m])[:end + 1]],
                 apart(j, last, after=after + 1))]

    for i, (group, units) in enumerate(segs):
        words, body = stripped[i]
        blocks = defined(i - 1) if i else []
        forks = [f for f in forks if i < f[0]]
        held = len(forks)
        # Closers come innermost first, and openers outermost first.
        ends = list(span.get(i, []))
        for k, w in enumerate(words):
            if w in BLOCK_CLOSERS or w == '}':
                blocks.append(('pop',))
            elif w in BLOCK_OPENERS or w == '{':
                last = ends.pop() if ends else len(segs) - 1
                # A `{` straight after the name opens a function's body, and
                # any other a group.
                name, start = None, i
                if w == '{' and words[max(k - 2, 0):k - 1] == ['function']:
                    name = words[k - 1]
                elif w == '{' and k == 0 < i \
                        and header(i - 1) == len(segs[i - 1][1]):
                    name, start = segs[i - 1][0][-1], i - 1
                if name:
                    end, at = closed_at(i, last, ends.count(last)), \
                        index[id(w)]
                    kind = ('fn', str(name), [] if at > last_brace
                            else tokens[at + 1:end], apart(start, last)
                            or background(last) is not None)
                else:
                    kind = 'runs' if w == '{' else 'maybe'
                    if w in LOOP_OPENERS:
                        kind = loop(i, last, w)
                    fork(i, last, len(forks) > held)
                blocks.append(('push', kind))
        if body and body[0] in BLOCK_HEADS and i not in elements \
                and getattr(body[0], 'quoted_from', None) is None:
            last = ends.pop() if ends else len(segs) - 1
            blocks.append(('push', loop(i, last, body[0])))
            fork(i, last, len(forks) > held)
        opened = len(forks) > held
        gather(i, i)
        # The list operator ahead of the segment, and how many subshells open
        # after it: an operator ahead of a subshell joins it to the list
        # outside (Q301).
        before = segs[i - 1][1] if i else ops
        at = next((k for k in range(len(before) - 1, -1, -1)
                   if before[k] in _LIST_OPS), None)
        lead = None if at is None else before[at]
        if lead == ';' and i - 1 in hoisted:
            lead = 'hoisted'
        elif ';;' in before or ';&' in ''.join(before):
            lead = ';;'
        up = 0
        for u in before[at + 1:] if at is not None else ():
            # A `)` here closes a `(` that held nothing (Q541).
            up = up + 1 if u == '(' else max(up - (u == ')'), 0)
        up += len(forks) - held
        if units[:2] == ['(', ')'] and len(body) == 1 \
                and not is_assignment(body[0]):
            body = []   # the name of a function being defined, not a call
        subshells = list(nest[i])
        for n, (_, depth, start) in enumerate(forks):
            subshells.insert(depth + n, ('block', start, n))
        layout.append((group, words, body, blocks,
                       apart(i, i, opened),
                       tuple(subshells), (lead, up)))
    return layout


# Words that may leave a loop or a function part-way.
_LEAVES = ('break', 'continue', 'return')


def _leaves(tokens):
    return any(w in t for t in tokens for w in _LEAVES)


def _put(frames, scope, name, value):
    """Set `name` in `scope`, or drop it where `value` is None, and record in
    each open frame over that scope what the name held before. A frame that
    `break` or `return` may leave part-way records each new value too, since
    any of them can be the last."""
    for f in frames:
        for over, held in zip(f['scopes'], f['held']):
            if over is scope:
                seen = held.setdefault(name, _choices(scope.get(name)))
                if f['leaves']:
                    seen |= _choices(value)
    if value is None:
        scope.pop(name, None)
    else:
        scope[name] = value


def _assign(values, defining, frames, functions, *scopes):
    """Make assignments persist the way bash would. Inside a function body they
    wait for a call, so they are only recorded; in a command that runs apart,
    where `frames` is None, they reach nothing; elsewhere the names take their
    values, and an open frame keeps the old ones beside them."""
    if defining is not None:
        functions[defining] = functions.get(defining, set()) | set(values)
    elif frames is not None:
        for scope in scopes:
            for name, value in values.items():
                _put(frames, scope, name, value)


def _assign_var(values, export, defining, frames, functions, shell_env,
                exported):
    """`_assign` for variables. bash exports a name, not a value, so the
    exported scope takes the value too wherever the name carries the export
    attribute (Q387). `export` is True where the command sets the attribute,
    False where it clears it, and None where it leaves it as it was. A name
    `_loosen` marked may hold another value by the next command."""
    values = {n: Readings.of(v, {None}) if _loose(n) in shell_env
              or _loose(EVERY_NAME) in shell_env else v
              for n, v in values.items()}
    _assign(values, defining, frames, functions, shell_env)
    if defining is not None or frames is None:
        return
    for scope in (shell_env, exported):
        for name, value in values.items():
            if _lost(name) in scope and None not in _choices(value):
                _put(frames, scope, _lost(name), None)
    for name, value in values.items():
        if export is False:
            _put(frames, exported, name, None)
            _put(frames, shell_env, _mark(name), None)
            continue
        sure = export or _exported(name, shell_env, exported)
        if sure:
            _put(frames, exported, name, value if sure is True
                 else Readings.of(value, {None}))


# Shell state that is not a variable rides in the shell scope under a key no
# name can be, so every copy, frame and merge the scopes get carries it: `set
# -a`, and the attribute on a name exported before it had a value. A child is
# seeded from the exported scope, so it inherits neither.
ALLEXPORT = '-a'


def _mark(name):
    return '-x' + name


def _loose(name):
    return '-l' + name


def _lost(name):
    """The key that says the guard lost track of `name` (Q510). Beside a value,
    it says the value is one of the words of a `for` or a call."""
    return '-u' + name


def _listed(name):
    """The key that says `name` is the variable of a loop over words the guard
    can read, which the first reading gives no value."""
    return '-f' + name


# A function's arguments ride in the shell scope as `1`, `2` and so on.
# `_lost(ARGUMENTS)` says there may be others.
ARGUMENTS = '@'
# How many are followed: `set -- "$@" "$@"` doubles them.
_ARGUMENTS_MAX = 100


# How many `shift` has dropped of them, or `?` where that is not known. Too
# many to list leave None and `_DROPPED`.
SHIFTED = '00'


def _moved(name):
    """The key that says a word ahead of argument `name` may be more words or
    none, so it may not be that one."""
    return '-m' + name


def _is_argument(name):
    return (name[2:] if name[:2] in ('-u', '-m') else name).isdigit() \
        or name == _lost(ARGUMENTS)


def _may_hold_more(name, env):
    """Whether `name` may hold a value other than those `env` has for it."""
    every = ARGUMENTS if name.isdigit() else EVERY_NAME
    return any(map(env.get, (
        _lost(name), _lost(every), _loose(name), _loose(every))))


def _exported(name, shell_env, exported):
    """True where an assignment to `name` reaches a child, False where it
    does not, and 'maybe' where whatever set the attribute may not have run."""
    held = [v for v in (shell_env.get(ALLEXPORT), shell_env.get(_mark(name)),
                        exported.get(name)) if v is not None]
    if any(None not in _choices(v) for v in held):
        return True
    return 'maybe' if held else False


def _export_flag(tool, args):
    """What `tool`'s options do to its operands' export attribute: True sets
    it, False clears it, None leaves it alone. Options end at the first
    operand, as the builtin reads them."""
    flag = True if tool == 'export' else None
    for a in args:
        if a == '--' or len(a) < 2 or a[0] not in '-+':
            break
        if tool == 'export':
            if 'n' in a[1:]:
                flag = False
            elif 'f' in a[1:]:
                return None   # the operands are functions
        elif 'x' in a[1:]:
            flag = a[0] == '-'
    return flag


def _allexport(args):
    """What `set` does to allexport: True, False, None where it leaves it
    alone, or 'maybe' for an option word the guard cannot read."""
    state, i = None, 0
    while i < len(args):
        a = args[i]
        i += 1
        if '$' in a:
            return 'maybe'
        if a in ('-', '--') or len(a) < 2 or a[0] not in '-+':
            break
        for letter in a[1:]:
            if letter == 'a':
                state = a[0] == '-'
            elif letter == 'o' and i < len(args):
                name, i = args[i], i + 1
                if '$' in name:
                    return 'maybe'
                if name == 'allexport':
                    state = a[0] == '-'
    return state


def _forget(names, frames, *scopes):
    """Drop `names` from every scope: the value is unknown, so the target
    prompts rather than resolving to one the command may never see.
    `EVERY_NAME` is a script the guard cannot read, which may have left a name
    alone: a name the command assigned keeps its value as one reading beside
    unset, so a production value still denies (Q377), and the inherited ones
    are dropped."""
    for scope in scopes:
        if EVERY_NAME in names:
            for name, value in list(scope.items()):
                if os.environ.get(name) == value:
                    del scope[name]
                else:
                    _put(frames, scope, name, Readings.of(value, {None}))
        for name in names:
            for key in (name, _mark(name), _listed(name)):
                _put(frames, scope, key, None)


def _unset(names, defining, frames, functions, *scopes):
    """`_assign` for names set to a value the guard cannot read: forgotten
    wherever the command may run, and at each call inside a function body."""
    if defining is not None:
        functions[defining] = functions.get(defining, set()) | set(names)
    elif frames is not None:
        _forget(names, frames, *scopes)


def _lose(names, defining, frames, functions, *scopes):
    """`_unset` for names that hold something now, so that `${NAME:-x}` is not
    read as `x` alone (Q510)."""
    _unset(names, defining, frames, functions, *scopes)
    if _operators and defining is None and frames is not None:
        # A name an `eval` body lost track of comes as its mark.
        marks = {n if n[:2] == '-u' else _lost(n) for n in names}
        for scope in scopes:
            for mark in marks:
                _put(frames, scope, mark, '1')


def _loosen(names, defining, frames, functions, shell_env, exported):
    """Mark names that a trap or a `declare -n` reference can assign out of
    sight: each value they take from here on stays beside an unknown one."""
    _assign({_loose(n): '1' for n in names}, defining, frames, functions,
            shell_env)
    if EVERY_NAME in names:
        _unset({EVERY_NAME}, defining, frames, functions, shell_env, exported)
    _assign_var({n: shell_env[n] for n in names if n in shell_env}, None,
                defining, frames, functions, shell_env, exported)


# A parameter that holds a number, whatever the shell has done.
_COUNTS_RE = re.compile(r'\$(?:[$?!#]|\{[$?!#]\})')
_ARGUMENT_RE = re.compile(r'\$(?:([@*1-9])|\{([@*]|[1-9][0-9]*)\})')


def _unread(tok, env, runs=False):
    """Whether the shell puts text into `tok` that the guard cannot read: a
    name it has no value for, or a substitution. An argument with no value is
    none, unless the guard lost track of it: the body that reads it is judged
    again at each call. Where `tok` is the command that `runs`, a path is none
    either, since it starts another process."""
    if "'" in getattr(tok, 'quotes', ()):
        at, out = 0, []
        for start, end, quote in getattr(tok, 'quoted_runs', None) or ():
            if quote == "'":
                out.append(tok[at:start])
                at = end
        tok = ''.join(out) + tok[at:]
    if '$' not in tok and '`' not in tok:
        return False
    # Beside a value, the mark says only that it is one of several words.
    env = {k: v for k, v in env.items()
           if k[:2] != '-u' or env.get(k[2:]) is None}

    def unread_argument(ref):
        name = ref[1] or ref[2]
        lost = env.get(_lost(ARGUMENTS)) if name in '@*' \
            else _may_hold_more(name, env)
        return '$' if lost else ''

    for value in _choices(expand_vars(tok, env)):
        value = _ARGUMENT_RE.sub(unread_argument,
                                 _COUNTS_RE.sub('', value))
        value = VAR_REF_RE.sub(
            lambda ref: ref[0] if None in _choices(env.get(_listed(
                ref[1] or ref[2]))) else '', value)
        if ('$' in value or '`' in value) and not (
                runs and _PATH_RE.match(_first_word(value))):
            return True
    return False


def _first_word(text):
    """The first word of `text`, with each substitution in it as a `$`."""
    spans = []
    command_substitutions(text, spans=spans)
    for start, end in reversed(spans):
        text = text[:start] + '$' + text[end:]
    return text.split()[0]


# A word that is a path whatever it expands to, so it names no function.
_PATH_RE = re.compile(r'[/.~]|.*/[^$`)}]*\Z', re.S)


def _maybe_called(head, env, functions):
    """The names assigned by any function `head`, a command's first word as
    written, may call where the guard cannot tell which: `$(echo f)`, or `$g`
    in a loop over names."""
    # Without the marks, a value reads as itself and not also as unknown.
    env = {k: v for k, v in env.items() if k[:2] != '-u'}

    def first_words(text):
        return {(w.split() or [''])[0]
                for w in _choices(expand_vars(text, env)) if w is not None}

    words = {word for w in first_words(head) for word in (
        first_words(w) if _ARGUMENT_RE.fullmatch(w) else {w})}
    if any(('$' in w or '`' in w) and not _PATH_RE.match(w) for w in words):
        words = set(functions)
    return {n for w in words for n in functions.get(w, ())
            if not _is_argument(n)}


def _referred(args):
    """The names the operands of `declare -n` refer to."""
    names = set()
    for arg in args:
        for a in _choices(arg) if not arg.startswith('-') else ():
            m = _NAME_RE.match(split_assignment(a)[2]) \
                if a and ASSIGNMENT_RE.match(a) else None
            names.add(m.group() if m else EVERY_NAME)
    return names


# What bash may turn into other words, or into none, outside quotes.
_REWORDED_RE = re.compile(r'[$`*?[]|\{[^{\n]*(?:,|\.\.)')
_ANY_ARGUMENTS_RE = re.compile(r'\$@|\$\{@|\[@\]')


def _outside_quotes(tok):
    runs = getattr(tok, 'quoted_runs', ())
    if not runs and getattr(tok, 'quoted_from', None) is None:
        return tok
    out, at = [], 0
    for start, end, _ in runs:
        out.append(tok[at:start])
        at = end
    return ''.join(out) + tok[at:]


def _arguments(toks, env, ifs=None):
    """`(word, sure)` for each argument that `toks` give, as lexed, and whether
    there are no more. A word bash may split,
    drop or read as a pattern leaves the place of what follows it not sure."""
    out, sure = [], True
    known = {k: v for k, v in env.items() if k[:2] != '-u'}

    def one(value):
        return bool(value) and not _REWORDED_RE.search(value) \
            and not set(value) & set(DEFAULT_IFS if ifs is None else ifs)
    for tok in toks:
        bare = _outside_quotes(tok)
        given = _GIVEN_RE.fullmatch(tok)
        if given and given.group(1) in env:
            word = env[given.group(1)]
            sure = sure and not env.get(_moved(given.group(1))) and (
                not bare or all(map(one, _choices(word))))
            out.append((word, sure))
        elif _ANY_ARGUMENTS_RE.search(tok):
            sure = False
            out.append((tok, sure))
        elif not _REWORDED_RE.search(bare):
            out += [(w, sure) for w in expand_argv([tok], env, ifs)
                    if w or not isinstance(tok, MayVanish)]
        else:
            values = _choices(expand_vars(tok, known))
            words = expand_argv([tok], env, ifs)
            if len(values) > 1:
                sure = sure and all(map(one, values))
                words = [expand_vars(tok, env)] * len(words)
            out += [(w, sure) for w in words
                    if w or not isinstance(w, MayVanish)]
            sure = sure and not any(map(_REWORDED_RE.search, values))
    return out[:_ARGUMENTS_MAX], sure and len(out) <= _ARGUMENTS_MAX


def _with_arguments(given, env, limit):
    """`env` as a function sees it that is `given` what `_arguments` found,
    each word `_bounded` by `limit`. `$1` is unknown too where a word ahead of
    it may be more words or none. `${01}`, which `_spread` writes, is the word
    alone, since `"$@"` gives them all in order whatever `$1` holds, and it
    stays where it is at a `shift`."""
    args, sure = given
    env = {k: v for k, v in env.items() if not _is_argument(k)}
    for n, (word, placed) in enumerate(args, 1):
        env[str(n)] = _bounded(
            word if placed else Readings.of(word, {None}), limit)
        env[_lost(str(n))] = '1'
        env['0%d' % n] = _bounded(word, limit)
        if not placed:
            env[_moved('0%d' % n)] = '1'
        env[SHIFTED] = '0'
    if not sure:
        env[_lost(ARGUMENTS)] = '1'
    return env


# `"$@"`, `$*`, `${1+"$@"}` or `${@:2}`: the arguments from that one on.
_GIVEN_RE = re.compile(r'\$\{(0[1-9][0-9]*)\}')
_EVERY_ARGUMENT_RE = re.compile(
    r'\$(?:[@*]|\{[@*](?::\s*([1-9][0-9]*))?\}|\{1:?\+\$@\})')


def _count(env, form):
    """How many arguments `env` holds under the names `form` gives."""
    return next(n for n in itertools.count() if form % (n + 1) not in env)


def _offsets(env):
    """How many arguments `shift` may have dropped, least first."""
    held = _choices(env.get(SHIFTED, '0'))
    if held & {None, '?'}:
        return list(range(_count(env, '0%d') + 1))
    return sorted(map(int, held))


def _reworded(tok, start, end, text):
    """`tok` with `text` in place of `tok[start:end]`, quoted as that was."""
    def at(pos, inside):
        if pos <= start:
            return pos
        return inside if pos < end else pos + len(text) - (end - start)
    out = QuotedStr(tok[:start] + text + tok[end:])
    if isinstance(tok, QuotedStr):
        out.quotes, out.glued = tok.quotes, tok.glued
        out.quoted_from = tok.quoted_from
        out.quoted_runs = tuple((at(a, start), at(b, start + len(text)), c)
                                for a, b, c in tok.quoted_runs)
    return out


def _spread(group, env, dropped):
    """`group` with `"$1" "$2"` in place of `"$@"`, so a helper that runs its
    arguments is judged by the command they make (Q535), after a `shift` of
    `dropped`. A `${@:3}` behind them stands for any the guard lost track of.
    `"$*"` and an assignment join them with spaces."""
    def names(first, dropped):
        last = _count(env, '0%d')
        lost = ['${@:%d}' % (last + 1)] if env.get(_lost(ARGUMENTS)) else []
        return ['${0%d}' % n for n in range(dropped + first, last + 1)] + lost
    out = []
    for tok in group:
        at = 0
        while True:
            m = _EVERY_ARGUMENT_RE.search(tok, at)
            # Inside another `${…}` it is left, and the word is unknown.
            if not m or tok.rfind('${', 0, m.start()) > tok.rfind(
                    '}', 0, m.start()) or any(
                        a <= m.start() < b and c != '"'
                        for a, b, c in getattr(tok, 'quoted_runs', ())):
                out.append(tok)
                break
            start, end = m.span()
            first = int(m.group(1) or 1)
            words = names(first, dropped)
            if ASSIGNMENT_RE.match(tok) or '*' in m.group() \
                    and getattr(tok, 'quoted_from', None) is not None:
                words = [' '.join(words)]
                every = _offsets(env)
                if len(every) > 1:
                    # One name for them all, so no two are mixed.
                    env['00%d' % first] = Readings.of(
                        expand_vars(words[0], env),
                        {expand_vars(' '.join(names(first, n)), env)
                         for n in every})
                    words = ['${00%d}' % first]
            if end - start == len(tok):
                # One bash may have dropped is written so it may be here too.
                out += [n if isinstance(env.get(n[2:-1]), MayVanish)
                        else _reworded(tok, start, end, n) for n in words]
                break
            if len(words) > 1:
                out.append(_reworded(tok, start, len(tok), words[0]))
                out += [_reworded(tok, 0, len(tok), n) for n in words[1:-1]]
                tok, start = _reworded(tok, 0, end, words[-1]), 0
            else:
                tok = _reworded(tok, start, end, ''.join(words))
            at = start + len(''.join(words[-1:]))
    return out


def _shifted(args, env):
    """What `shift` with `args` changes in `env`, None for a name it drops."""
    by, count = args[0] if args else '1', _count(env, '%d')
    held = _choices(env.get(SHIFTED, '0'))
    now = {str(n): None for n in range(1, count + 1)}
    if len(args) > 1 or not re.fullmatch('[0-9]{1,3}', by):
        return {**now, '1': Readings.of('$()', {None}), _lost('1'): '1',
                _lost(ARGUMENTS): '1', SHIFTED: '?'}
    by = int(by)
    if by > count and not env.get(_lost(ARGUMENTS)):
        return {}   # bash moves nothing
    now.update({str(n - by): env[str(n)] for n in range(by + 1, count + 1)})
    held = {'?' if o in (None, '?', _DROPPED) else str(int(o) + by) for o in held}
    return {**now, SHIFTED: Readings.of(min(held), held)}


def _first_element(last, after, env, ifs):
    """`{NAME: a}` where `last` begins the array `NAME=(a b)` and `after` is
    the two tokens behind it, since `$NAME` reads the first element. An append
    adds one where there was none."""
    if last[-1:] != '=' or not is_assignment(last) or len(after) < 2 \
            or not _is_operator_token(after[0]) \
            or after[0].rstrip(';') != '(':
        return {}
    name, form, _ = split_assignment(last)
    if form == ASSIGN_APPEND and name in env:
        return {}
    first = after[1]
    if first[:1] == ')' and _is_operator_token(first):
        return {}
    if first[:1] == '[' or form == ASSIGN_APPEND and _may_hold_more(name, env):
        return {name: Readings.of('$()', {''})}   # not worked out
    (first, sure), *_ = _arguments([first], env, ifs)[0] or [('', False)]
    return {name: Readings.of(first, {''} if sure else {'', '$()'})}


def _trap_names(args, functions):
    """The names a `trap` body may assign while later commands run. Any bare
    word in it may be one, and a function it calls assigns its own."""
    args = [a for a in args if a != '--']
    if not {a.upper() for a in args[1:]} - {'EXIT', '0'} \
            or args[0].startswith('-'):
        return set()
    names = set()
    for body in filter(None, _choices(args[0])):
        if body.startswith(('$', '. ', 'source ')):
            names.add(EVERY_NAME)
        for word in _BARE_WORD_RE.findall(body):
            names |= {word, *functions.get(word, ())}
    return {EVERY_NAME if name == UNREAD else name for name in names}


def strip_keywords(group):
    """(reserved words, the simple command behind them) for one segment.

    `{`, `if`, `then`, `!`, `do` and the rest stand in command position ahead
    of the command bash runs, and left in place one becomes the head that no
    evaluator covers, so the segment defers (Q300). `function NAME` drops the
    name too, and the shared strip takes `time`'s `-p` and `--` with it, so an
    assignment behind them is peeled as one at the head would be (Q241).

    Where the strip stops on a word after `time` that starts with `-`, `time`
    goes back to the wrapper walk instead. bash reads `time -p -p cmd` as the
    keyword running `-p`, but under `--posix` and in dash `time` before an
    option is `/usr/bin/time`, which runs `cmd`."""
    body = strip_sh_keywords(group)
    # A body may open with another definition, `function g { function f {`.
    while body and len(body) < len(group) \
            and group[-len(body) - 1] == 'function':
        body = strip_sh_keywords(body[1:])
    cut = len(group) - len(body)
    if body and str(body[0]).startswith('-'):
        j = cut
        while j and group[j - 1] in ('-p', '--'):
            j -= 1
        if j and group[j - 1] == 'time' and is_reserved_word(group[j - 1]):
            cut = j - 1
    return group[:cut], group[cut:]


def extract_env_prefix(argv, base_env=None, limit=None):
    """Peel leading NAME=VALUE assignments off a simple command. Returns
    (env_dict, remaining_argv). The assignments matter twice over: they can
    pin a target (AWS_PROFILE=dev, TF_WORKSPACE=prod) and they can carry the
    PROD_GUARD_OVERRIDE escape hatch.

    Values come back expanded, left to right against `base_env` -- the env
    this segment inherits -- and the assignments before them, as the shell
    does, so `CTX=gke_${P}_${Z}` reads earlier ones. Passing `base_env` is
    also what keeps an append from narrowing a target to its suffix:
    `AWS_PROFILE+=-ro` against an ambient `prod` has to read `prod-ro`, not
    `-ro`."""
    base_env = base_env or {}
    env = {}
    i = 0
    if limit is None:
        limit = max(_VALUE_MAX, sum(map(len, argv)))
    while i < len(argv) and is_assignment(argv[i]):
        name, form, value = split_assignment(argv[i])
        if form == ASSIGN_SUBSCRIPT:
            # `NAME[0]=v cmd` runs cmd and leaves NAME alone -- bash rejects
            # `NAME[0]` as not a valid identifier -- so it can neither pin a
            # target nor arm an override (Q214).
            i += 1
            continue
        if form == ASSIGN_APPEND:
            # `NAME+=v` appends to whatever this segment inherits, so it
            # resolves against `base_env` -- an earlier assignment in the same
            # run first, then the shell env the caller passes. An unset name
            # gives just `v`, which is how `PROD_GUARD_OVERRIDE+=why` arms
            # (Q174); a set one keeps the prefix, so a target cannot be
            # narrowed to the suffix alone.
            # The prior is joined already expanded, as bash does, so a suffix
            # opening with a name character cannot extend `$P` into `$Px`
            # (Q180).
            held = {**base_env, **env}
            word = expand_word(argv[i], held, len(argv[i]) - len(value))
            env[name] = _appended(name, word, held)
        else:
            env[name] = expand_word(argv[i], {**base_env, **env},
                                    len(argv[i]) - len(value))
        env[name] = _bounded(env[name], limit)
        i += 1
    return env, argv[i:]


# A `$NAME` or `${NAME}` reference is expanded, and so, in one of the two
# readings `judge` takes, is one whose operator gives the value whole
# (`_SCAN_RE`). Every other `$` form is deliberately NOT matched, so it is left
# literal and the target stays UNKNOWN (→ prompt) rather than being silently
# mis-expanded: command substitution `$(...)`, arithmetic `$((...))`, the other
# `${...}` forms (`${V%x}`, `${#V}`, `${!V}`, …), and special params (`$@`,
# `$$`, `$?`). Only the second reading gives an argument such as `$1` a value.
VAR_REF_RE = re.compile(r'\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))')
_OPERATOR_RE = re.compile(r'\$\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+):?[-=?]')
# What only the second reading follows: those defaults, arguments, functions.
_SECOND_LOOK_RE = re.compile(
    _OPERATOR_RE.pattern + r'|\$\{?[@*1-9]|\(\s*\)|\bfunction\s')
# The same, and `${NAME:-x}` with each operator that gives the value unchanged
# where there is one, beside what it takes to find the `}` that ends it.
_SCAN_RE = re.compile(
    r'\\[}()`]|\$\{(?:([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(\}|:?[-=?]))?'
    r'|\$([A-Za-z_][A-Za-z0-9_]*|[0-9])|\$\(|[()}`]')
# Every name a word may read, over-reading: any `$NAME` or `${NAME`.
_REFERENCED_RE = re.compile(r'\$\{?([A-Za-z_][A-Za-z0-9_]*|[0-9]+)')
# A `$` the shell leaves as text, which the lexer hands on as a bare `$`: one
# escaped, or one a closing quote ends (`"$"X`). Driven on bash 5.3.15.
_LEFT_DOLLAR_RE = re.compile(r'\\\$|\$"')


def _expanded_by_parent(names, words, texts):
    """The `names` a word not quoted singly references live, as `$NAME` rather
    than `\\$NAME`. The shell expands those before a prefix assignment applies,
    so they take its value and not the prefix's (Q321)."""
    def ref(n, s, before=''):
        return re.search(before + r'\$(?:\{%s(?:\}%s)|%s(?![A-Za-z0-9_]))' % (
            n, '|:?[-=?]' if _operators else '', n), s)
    # In the text an odd run of backslashes escapes the `$`. The lexer has
    # already spent those, so a backslash left in a word is literal.
    even = r'(?<!\\)(?:\\\\)*'
    return {n for n in names
            if any(ref(n, str(w)) for w in words
                   if "'" not in getattr(w, 'quotes', frozenset("'")))
            and any(ref(n, s, even) for s in texts)}


def _single_quoted_in_bodies(value):
    """The (start, end) spans of `value`'s substitution bodies that the body's
    own shell reads in single quotes, each from one quote to the other."""
    if "'" not in value or ('$(' not in value and '`' not in value):
        return ()
    spans, held = [], []
    for body, (start, end) in zip(
            command_substitutions(value, quotes=False, spans=spans), spans):
        at = value.find(body, start, end)
        if at < 0:
            continue
        i, double = 0, False
        while i < len(body):
            c = body[i]
            if c == '\\':
                i += 1
            elif c == '"':
                double = not double
            elif c == "'" and not double:
                j = body.find("'", i + 1)
                if j < 0:
                    break
                held.append((at + i, at + j))
                i = j
            i += 1
    return held


def expand_word(tok, env, start=0):
    """`expand_vars` for `tok[start:]`, where `tok` is a lexed word. bash
    leaves a `$NAME` it read in single quotes as text, which a shell that
    re-reads it may expand to the same value, so the word takes the text as
    written beside the expanded one (Q365). The lexer records which quotes a
    word used, not where each run sat, so the whole word is the text."""
    text = tok[start:]
    if getattr(tok, 'quoted_runs', ()):
        text = QuotedStr(text)
        text.quoted_runs = tuple((a - start, b - start, c)
                                 for a, b, c in tok.quoted_runs if a >= start)
    if "'" not in getattr(tok, 'quotes', ()) or not _var_refs(text):
        return expand_vars(text, env)
    return Readings.of(expand_vars(text, env), {text})


def _expand_outside_single_quotes(tok, env):
    """`tok` with each reference the shell expands in it replaced: every one
    outside a single-quoted run (Q424). A token holding single quotes whose
    runs are unknown is left as written."""
    if "'" not in getattr(tok, 'quotes', ()):
        return expand_vars(tok, env)
    runs = getattr(tok, 'quoted_runs', None)
    if runs is None:
        return tok
    single = [(a, b) for a, b, c in runs if c == "'"]
    return _filled(tok, [ref for ref in _var_refs(tok) if not any(
        a <= ref.start < b for a, b in single)], env)


class Unset(str):
    """The empty value of a name the command is known to have unset. `${C-x}`
    gives `x` for it, and nothing for a name set to the empty string."""


def _cuts(refs, env):
    """`(start, end, text)` for each stretch that `refs` replace. Where an
    operator gives its default, that is what stands around the default."""
    cuts, done = [], 0
    for ref in refs:
        if ref.start < done or ref.name not in env:
            continue
        text = env[ref.name]
        if ref.op and (isinstance(text, Unset)
                       or not text and ref.op[0] == ':'):
            if ref.op[-1] != '?':   # bash stops there, and runs nothing
                cuts += [(ref.start, ref.at, None), (ref.stop, ref.end, None)]
            continue
        cuts.append((ref.start, ref.end, str(text)))
        done = ref.end
    return sorted(cuts, key=lambda c: c[:2])


def _filled(value, refs, env):
    """`value` with each of `refs` that `env` holds replaced. A value that
    names itself grows to the square of its length, so where the names add
    more than four of the longest, or of `_VALUE_MAX`, each reads as dropped."""
    cuts = _cuts(refs, env)
    sizes = [len(text or '') for _, _, text in cuts]
    over = sum(sizes) > 4 * max([_VALUE_MAX, *sizes])
    out, at = [], 0
    for start, end, text in cuts:
        out += [value[at:start],
                '' if text is None else _DROPPED if over else text]
        at = end
    return ''.join(out) + value[at:]


def _loosened(env, refs):
    """The names in `refs` that an operator gives its default where they are
    empty, and that may be, since each holds an expansion: each with that
    reading added. One the guard lost track of has it added too, beside an
    unknown value, written as the reference it is."""
    names = {r.name for r in refs if r.op[:1] == ':' and r.name in env}
    found = {n: Readings.of(env[n], {env[n], ''}) for n in names
             if any(map(_may_be_empty, _choices(env[n])))}
    for r in refs:
        held = env.get(r.name)
        if not r.op or isinstance(held, Unset) \
                or not _may_hold_more(r.name, env):
            continue
        value = found.get(r.name, held)
        default = '' if r.op[0] == ':' else None
        if None in _choices(held):
            found[r.name] = Readings.of('${%s}' % r.name, {
                *(_choices(value) - {None}), default})
        elif env.get(_lost(r.name)):
            # A word of a `for` or a call: the text stays beside it, so that
            # knowing the word only ever adds a reading.
            found[r.name] = Readings.of(value, {default, None})
    return found


@functools.lru_cache(maxsize=1024)
def _may_be_empty(value):
    """Whether `value` is empty where every name it reads is."""
    if value is None:
        return False   # unset, which is a reading of its own
    refs = _var_refs(value)
    return (_filled(value, refs, {r.name: '' for r in refs}) or '$')[0] in '$`'


def expand_vars(value, env):
    """Expand the references `_var_refs` finds in `value` against `env`.

    Conservative by construction: an undefined name is left LITERAL (`$CTX`
    stays `$CTX`) rather than blanked, so an unresolvable target stays UNKNOWN
    and still prompts — expansion only ever makes classification *more*
    specific, never silently allows. `env` values are assumed already resolved
    (extract_env_prefix folds them left-to-right), so one pass suffices.

    A reference a substitution body holds in single quotes is that body's
    text, which the shell running the body may expand again, so the value
    takes both readings (Q365)."""
    held = _single_quoted_in_bodies(value)
    out = _expand(value, env, held)
    if held:
        out = Readings.of(out, _choices(_expand(value, env, ())))
    return out


# Whether `${NAME:-x}` reads as the value of NAME, and the clock time by which
# reading it that way has to end. `judge` sets both.
_operators, _deadline = False, None
# Whether a substitution is read with its heredocs' text taken out, and that
# text on its own. `judge` sets it.
_stripped = False
# Whether an unquoted value is split inside its substitutions too, and whether
# one was kept whole that this would split. `evaluate_whole` sets both.
_cut_inside, _kept_whole = False, False
# A reference: its span, its name, and for `${NAME:-x}` the operator and the
# span of `x`. `nested` says a command substitution holds it.
Ref = collections.namedtuple('Ref', 'start end name op at stop nested')


class OutOfTime(Exception):
    """Reading the values took longer than `judge` allows."""


def _in_time():
    if _deadline is not None and time.monotonic() > _deadline:
        raise OutOfTime


def _var_refs(value):
    """A `Ref` for each reference in `value` that gives a name's whole value,
    in order, with those a default holds after the one it belongs to. Where the
    lexer stripped a quote or escape from just after a bare name, a quoted
    run begins or ends inside the match, and the name ends there, as the
    shell's did: `$X"x"` reads `$X` (Q424)."""
    _in_time()
    if '$' not in value:
        return []
    edges = sorted({p for a, b, _ in getattr(value, 'quoted_runs', ())
                    for p in (a, b)})
    # What is open, innermost last: the text that closes it, and for a `${` its
    # index in `refs`, or None where it is not one of them.
    refs, opened, bodies = [], [], 0
    for m in _SCAN_RE.finditer(value):
        text, (start, end) = m.group(), m.span()
        braced, op, bare = m.groups()
        closer, at = opened[-1] if opened else (None, None)
        if text == closer:
            opened.pop()
            if closer != '}':
                bodies -= 1
            elif at is not None:
                refs[at] = refs[at]._replace(stop=start, end=end)
        elif bare:
            cut = min([*edges[(at := bisect.bisect(edges, start + 1)):at + 1],
                       end])
            refs.append(Ref(start, cut, value[start + 1:cut], '', cut, cut,
                            bodies > 0))
        elif op == '}':
            refs.append(Ref(start, end, braced, '', end, end, bodies > 0))
        elif text[:2] == '${':
            opened.append(('}', len(refs) if braced else None))
            if braced:
                refs.append(Ref(start, None, braced, op, end, None, bodies > 0))
        elif text in ('$(', '`') or text == '(' and closer == ')':
            opened.append(('`' if text == '`' else ')', None))
            bodies += 1
    # The lexer ends an unquoted word at a space inside the braces, so one left
    # open there runs to the end of the word.
    if not _operators:
        return [r for r in refs if not r.op]
    whole = None if re.search(r'\s', value) else len(value)
    return [r if r.end is not None else r._replace(stop=whole, end=whole)
            for r in refs if r.end is not None or whole is not None]


def _expand(value, env, held):
    refs = [r for r in _var_refs(value)
            if not any(a < r.start < b for a, b in held)]
    changed = _loosened(env, refs)
    # A bare `$1`, or the `$C` of a `for C`, keeps its text in the same way.
    changed.update({r.name: Readings.of(changed.get(r.name, env[r.name]), {None})
                    for r in refs if not r.op and r.name in env
                    and env.get(_lost(r.name))})
    if changed:
        env = {**env, **changed}

    def sub(env):
        return _filled(value, refs, env)
    out = sub(env)
    # A name with several readings gives a value with several (Q301).
    forked = sorted({r.name for r in refs
                     if isinstance(env.get(r.name), Readings)})
    if not forked:
        return out
    alts = _alternatives(env, forked)
    if alts is None:
        alts, _ = _singles(env, forked, [r.name for r in refs])
        out = sub(alts[0])
    return Readings.of(out, {sub(a) for a in alts})


# Builtins that carry persisting `NAME=val` operands (`export FOO=bar`).
ASSIGN_BUILTINS = frozenset({'export', 'declare', 'typeset', 'readonly', 'local'})

# Builtins that set or unset the names they are handed, with no `=val` to read
# the value from (Q299): the options that take a value, the ones of those whose
# value is a name set, whether every operand is a name set or only the one at
# an index, and the names set when none is given.
REASSIGN_BUILTINS = {
    'read': ('adinNptu', 'a', all, ('REPLY',)),
    'mapfile': ('CcdnOu', '', 0, ('MAPFILE',)),
    'readarray': ('CcdnOu', '', 0, ('MAPFILE',)),
    'printf': ('v', 'v', None, ()),
    'getopts': ('', '', 1, ('OPTARG', 'OPTIND')),
    'unset': ('', '', all, ()),
}
# `source`/`.` and a `BASH_ENV` file run a script the guard cannot read, which
# can set any name.
SOURCE_BUILTINS = frozenset({'source', '.'})
EVERY_NAME = '*'
# Beside the names a function assigns: its body, as written, runs such a script.
UNREAD = '-*'
_NAME_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


# A word that is not itself an expansion.
_BARE_WORD_RE = re.compile(
    r'(?<![A-Za-z0-9_$])(?<!\$\{)[A-Za-z_][A-Za-z0-9_]*')


def reassigned_names(tool, args):
    """The names `tool` may set or unset, read off its options and operands
    the way the builtin parses them. Over-reading is the safe direction: a
    name read wrongly only becomes unknown, so its target prompts. A name
    operand the guard cannot read, such as `"$(echo C)"`, may be any name."""
    valued, naming, operands, names = REASSIGN_BUILTINS[tool]
    picked, rest, i = [], [], 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == '--' or not a.startswith('-') or a == '-':
            rest = args[i:] if a == '--' else args[i - 1:]
            break
        for k, letter in enumerate(a[1:], 1):
            if letter in valued:
                value = a[k + 1:]
                if not value and i < len(args):
                    value, i = args[i], i + 1
                if letter in naming:
                    picked.append(value)
                break
    if operands is all:
        picked += rest
    elif operands is not None:
        picked += rest[operands:operands + 1]
    names = set(names)
    for a in picked:
        m = _NAME_RE.match(a)
        if not m or a[m.end():] and not a[m.end():].startswith('['):
            return {EVERY_NAME}
        names.add(m.group(0))
    return names


class Readings(str):
    """A value bash may or may not have assigned: the str is one reading and
    `others` the rest, with None for unset. An assignment after `&&` or `||`
    leaves its name holding both, and each later command is judged under every
    reading, so a production value on either side still denies (Q301)."""

    @classmethod
    def of(cls, value, others):
        """`value` with `others`, flattened; a plain str when they agree."""
        choices = set(_choices(value))
        for o in others:
            choices |= _choices(o)
        choices.discard(str(value))
        if not choices:
            return str(value)
        if len(choices) > _SINGLES_MAX:
            choices = {None, _DROPPED, *sorted(
                choices - {None}, key=lambda v: (len(v), v))[:_SINGLES_MAX]}
        r = cls(value)
        r.others = frozenset(choices)
        return r


def _choices(value):
    if value is None:
        return {None}
    if isinstance(value, Unset):
        return {'', None}
    return {str(value)} | set(getattr(value, 'others', ()))


def _appended(name, value, env):
    """What `NAME+=value` leaves, for each reading of the two. An unset name
    gives `value` alone, and an unknown value leaves the name unknown, as does
    a name the guard lost track of."""
    prior = env.get(name)
    out = Readings.of((prior or '') + value, {
        None if v is None else (p or '') + v
        for p in _choices(prior) for v in _choices(value)})
    lost = env.get(_lost(name)) or env.get(_lost(EVERY_NAME))
    return Readings.of(out, {None}) if lost and None in _choices(prior) \
        else out


# Combinations of readings past this many are not judged. Each name is then
# read on its own, up to `_SINGLES_MAX` values in all.
_READINGS_MAX = 8
_SINGLES_MAX = 64
# A script that builds up a string in a name gives it another reading at each
# append, and a longer one. So a name holds at most `_SINGLES_MAX`, and none
# longer than the command itself or `_VALUE_MAX`. What is over either is
# dropped, and this stands in for it: text no command writes, so the name reads
# as unknown, and the command that reads it asks (Q444). It is no NUL, which a
# path cannot hold.
_VALUE_MAX = 4096
_DROPPED = '$\1'


def _bounded(value, limit):
    if all(v is None or len(v) <= limit for v in _choices(value)):
        return value
    cut = [v if v is None or len(v) <= limit else _DROPPED
           for v in (str(value), *_choices(value))]
    return Readings.of(cut[0], cut)


def _drops(value):
    return any(_DROPPED in v for v in _choices(value) if v)


# Commands judged under another reading, for one hook run, each command of a
# body they run counted. They multiply at each call and `eval` inside another,
# so those draw on a budget apart from the outermost commands'.
_READINGS_BUDGET = 2000
# Commands judged in all, past which a nested body is not read and asks. Calls
# inside calls multiply, and the hook's timeout lets a command run unjudged.
_WORK_MAX = 20000
# Bodies a function may have where bash settles which one it kept. A call to
# one with more reads the last of them and asks.
_BODIES_MAX = 8


def _bodies(held):
    """`held` without repeats, and no longer than a call needs to ask. An empty
    body, which bash does not allow, stands for a name that may be no function
    when it is called."""
    kept = []
    for b in held:
        if b not in kept:
            kept.append(b)
    return [b for b in kept if not b] \
        + [b for b in kept if b][-_BODIES_MAX - 1:]

# How many seconds after the hook starts `judge` stops reading `${NAME:-x}`
# values. One scan can overrun it by about as long as the first pass took, and
# past the timeout in `hooks.json` the command runs unjudged.
_READ_SECONDS = 25

# Commands that do the same, as far as the guard judges, whatever a variable
# holds. A script is mostly these, so they leave the budget alone. So does a
# call, whose body is judged with every reading of each name, unless the
# function takes the name of a command that is judged beside it.
_IDLE = ASSIGN_BUILTINS | frozenset(REASSIGN_BUILTINS) | frozenset({
    'echo', ':', 'true', 'false', 'test', '[', '[[', 'for', 'select', 'cd',
    'sleep', 'return', 'exit', 'break', 'continue', 'shift', 'wait'})


class _Watched(dict):
    """An environment that records the names looked up in it."""

    def __init__(self, env):
        super().__init__(env)
        self.read = set()

    def __contains__(self, name):
        self.read.add(name)
        return super().__contains__(name)

    def __getitem__(self, name):
        self.read.add(name)
        return super().__getitem__(name)

    def get(self, name, default=None):
        self.read.add(name)
        return super().get(name, default)


def _defaults_assigned(words, env):
    """`(name, value)` for each `${NAME:=x}` in `words` that may assign, with
    `x` as one reading beside those the name has. One in single quotes is text,
    and one in a command substitution assigns in a shell of its own. Defaults
    inside defaults are read again at each level, so past a length they read as
    dropped."""
    length = 0
    for word in words:
        single = _within([run for run in getattr(word, 'quoted_runs', ())
                          if run[2] == "'"])
        for ref in _var_refs(word):
            if ref.op[-1:] != '=' or ref.nested or single(ref.start):
                continue
            seen = _choices(env.get(ref.name))
            if None in seen or ref.op == ':=' and any(map(_may_be_empty, seen)):
                length += ref.stop - ref.at
                value = _DROPPED if length > 4 * _VALUE_MAX \
                    else expand_vars(word[ref.at:ref.stop], env)
                yield ref.name, Readings.of(value, seen)


def _idle(group, functions):
    return all(map(is_assignment, group)) or group[0] in _IDLE or (
        group[0] in functions and group[0] not in {
            'eval', 'env', 'sudo', 'xargs', 'find', *SHELL_NAMES, *EVALUATORS,
            *WRAPPER_GRAMMAR, *OPERAND_WRAPPERS, *PLAIN_WRAPPERS})


# A nest of loops deeper than this is not judged again with the values it
# assigns: each level costs two more passes over all it holds.
_LOOPS_MAX = 8


def _plain(value):
    return str(value) if isinstance(value, Readings) else value


def _alternatives(env, names):
    """Each copy of `env` that picks another reading for one or more of
    `names`, every value flattened to a plain str, or None when there are too
    many to judge."""
    per = [sorted({None if v == _DROPPED else v for v in _choices(env[n])},
                  key=lambda v: (v is None, v or '')) for n in names]
    # Counted before any are built: they double with each name of two readings.
    if math.prod(map(len, per)) > _READINGS_MAX + 1:
        return None
    base = {k: _plain(v) for k, v in env.items()}
    out = []
    for combo in itertools.product(*per):
        if all(c == str(env[n]) for c, n in zip(combo, names)):
            continue
        alt = dict(base)
        for c, n in zip(combo, names):
            if c is None:
                alt.pop(n, None)
            else:
                alt[n] = c
        out.append(alt)
    return out


def _singles(env, names, read, limit=_SINGLES_MAX):
    """What stands in for `_alternatives` past its cap: `env` with all of
    `names` unknown, so a target that needs one prompts, and a copy for each
    value of each name in `read` with the rest unknown, so a production value
    still denies (Q444). They come in the order of `read`, at most `limit`.
    Returns the copies, and whether any were left out."""
    base = {k: _plain(v) for k, v in env.items() if k not in names}
    single = [(n, v) for n in dict.fromkeys(read) if n in names
              for v in sorted(_choices(env[n]) - {None, _DROPPED})]
    return [base] + [{**base, n: v} for n, v in single[:limit]], \
        len(single) > limit


class MayVanish(str):
    """A word that may expand to nothing: written unquoted and made only of
    `$NAME` / `${NAME}` references, each unresolved or resolved to empty. Bash
    drops such a word, and the word after it becomes the command (Q298)."""


_VAR_REFS_RE = re.compile('(?:%s)*' % VAR_REF_RE.pattern)
DEFAULT_IFS = ' \t\n'
# What `env -S` expands in its string: the braced form only. Both env
# implementations refuse a bare `$NAME` there and run nothing.
_BRACED_REFS_RE = re.compile(r'(?:\$\{[A-Za-z_][A-Za-z0-9_]*\})+')


class Expanded(str):
    """A word expanded from a quoted token, which `raw` holds as lexed."""


def _with_raw(word, tok):
    if type(word) is str:
        word = Expanded(word)
    word.raw = tok
    return word


def split_fields(pieces, ifs=None):
    """bash's field splitting of one word, given as `(text, expanded)` pieces:
    only the characters an expansion produced can delimit. IFS whitespace
    runs merge and are trimmed at either end; any other IFS character ends a
    field on its own, so two in a row leave an empty one between them, but a
    trailing one adds none. An empty piece that is not expanded is a quoted
    empty string, which keeps its field. None where nothing delimits (Q423,
    Q424). The text of a substitution the guard did not run is not what bash
    splits, so it stays whole (Q522)."""
    global _kept_whole
    if ifs is None:
        ifs = DEFAULT_IFS
    chars = []
    for text, expanded in pieces:
        spans = []
        if expanded and not _cut_inside and ('$(' in text or '`' in text or '${' in text):
            command_substitutions(text, quotes=False, spans=spans)
        whole = {k for start, end in spans for k in range(start, end)}
        _kept_whole = _kept_whole or any(text[k] in ifs for k in whole)
        chars += [(c, expanded and k not in whole)
                  for k, c in enumerate(text)] if text or expanded \
            else [(None, False)]

    def ws(k):
        return k < len(chars) and chars[k][1] and chars[k][0] in ifs \
            and chars[k][0] in DEFAULT_IFS

    def delim(k):
        return chars[k][1] and chars[k][0] in ifs

    if not any(delim(k) for k in range(len(chars))):
        return None
    fields, cur, held, i = [], [], False, 0
    while ws(i):
        i += 1
    while i < len(chars):
        if not delim(i):
            if chars[i][0] is not None:
                cur.append(chars[i][0])
            held = True
            i += 1
            continue
        while ws(i):
            i += 1
        if i < len(chars) and delim(i):
            i += 1
            while ws(i):
                i += 1
            fields.append(''.join(cur))
        elif held:
            fields.append(''.join(cur))
        cur, held = [], False
    if held:
        fields.append(''.join(cur))
    return fields


def _within(runs):
    """A test of whether a position is inside one of `runs`, the `(start, end,
    ...)` spans of a word in order, none overlapping."""
    starts = [run[0] for run in runs]

    def inside(pos):
        at = bisect.bisect(starts, pos) - 1
        return at >= 0 and pos < runs[at][1]
    return inside


def _expansion_pieces(tok, env, word):
    """`tok` expanded as `(text, expanded)` pieces, where only an expansion
    outside every quoted run of the token counts as expanded, or None where
    the pieces cannot be told apart. A word from an unquoted token that the
    pieces do not rebuild is one expanded piece, as it always split."""
    runs = getattr(tok, 'quoted_runs', None)
    if runs is None and getattr(tok, 'quoted_from', None) is not None:
        return None
    runs = runs or ()
    refs = [(start, (end, text))
            for start, end, text in _cuts(_var_refs(tok), env)]
    marks = [(a, None) for a, b, _ in runs if a == b]
    quoted, pieces, at = _within(runs), [], 0
    for pos, ref in sorted(refs + marks,
                           key=lambda r: (r[0], r[1] is not None)):
        if tok[at:pos]:
            pieces.append((tok[at:pos], False))
        if ref is None:
            pieces.append(('', False))
            at = pos
            continue
        pieces.append((ref[1] or '', not quoted(pos)))
        at = ref[0]
    if tok[at:]:
        pieces.append((tok[at:], False))
    if ''.join(text for text, _ in pieces) != word:
        return None if runs else [(str(word), True)]
    return pieces


def expand_argv(argv, env, ifs=None):
    """Expand simple variable references in every token of `argv`, marking
    each word that may expand to nothing as a `MayVanish`. A word splits on
    `ifs` where an expansion outside its quotes holds some, as bash splits an
    unquoted expansion (Q382, Q423, Q424); an assignment-shaped word does not.
    A word from a quoted token keeps the token as `raw`, so a reader that
    expands the text itself can tell what bash left alone (Q385)."""
    out = []
    for tok in argv:
        # Only an assignment's value persists for a later word to re-expand.
        if ASSIGNMENT_RE.match(tok):
            word = expand_word(tok, env)
        else:
            word = expand_vars(tok, env)
            pieces = _expansion_pieces(tok, env, word) if word != tok else None
            fields = None if pieces is None else split_fields(pieces, ifs)
            if fields is not None:
                out += fields
                continue
        if (tok and getattr(tok, 'quoted_from', None) is None
                and (_operators or _VAR_REFS_RE.fullmatch(tok))
                and _VAR_REFS_RE.fullmatch(word)):
            word = MayVanish(word)
        elif getattr(tok, 'quoted_from', None) is not None:
            word = _with_raw(word, tok)
        out.append(word)
    return out


def is_command_lookup(operands):
    """Whether `command`'s flags make this a lookup rather than an invocation.

    `-v` and `-V` both report where a name resolves and execute nothing. Flags
    may be bundled (`-pv`), and `--` ends them, after which a `-v` is an operand
    of whatever runs."""
    for tok in operands:
        if not tok.startswith('-') or tok in ('-', '--'):
            return False
        if 'v' in tok[1:] or 'V' in tok[1:]:
            return True
    return False


# Every wrapper prints its usage or version for these and runs nothing: the GNU
# tools print and exit 0, and the BSD ones reject the word and exit non-zero.
# A shell builtin (`command`, `exec`, `builtin`) prints its help (Q181).
PRINT_ONLY_LONG = frozenset({'--help', '--version'})


def long_option(head, tok):
    """The long option word `tok` names for wrapper `head`: its exact
    spelling, else the one option it is a unique prefix of, as getopt_long
    matches. None when it names none or several."""
    name = tok.partition('=')[0]
    longs = ['--' + o for o in WRAPPER_GRAMMAR[head].long]
    matches = [o for o in longs if o == name] or [
        o for o in longs if o.startswith(name)]
    return matches[0] if len(matches) == 1 else None


def wrapper_prints_only(head, tok):
    """Whether option word `tok` makes wrapper `head` print its help or version
    and run nothing, so the operands behind it are not a command (Q181). A
    wrapper with no long options takes the two spellings exactly: getopt
    rejects them, and a builtin prints its help."""
    if not tok.startswith('--') or tok == '--':
        return False
    if not WRAPPER_GRAMMAR[head].long:
        return tok in PRINT_ONLY_LONG
    return long_option(head, tok) in PRINT_ONLY_LONG


def wrapper_prints_only_before(head, operands, value_opts):
    """Whether a help or version word stands among the options at the front of
    `operands`, before `--` or the first operand ends them."""
    while operands and operands[0].startswith('-') and operands[0] != '--':
        if wrapper_prints_only(head, operands[0]):
            return True
        operands = operands[wrapper_option(operands, value_opts)[0]:]
    return False


def env_reshape_child(argv, child, unset=None):
    """Apply what the `env` option word at argv[0] does to the environment the
    command inherits: `-i`, `-` and `--ignore-environment` empty it, and
    `-u NAME` drops NAME. Both GNU and BSD env clear before they unset and
    assign after either, so applying each word in turn gives the same env.

    A name known to be gone is kept as set empty, which is how the child
    expands it: `env -u C bash -c '... "$C"'` reads `""`, where a name left out
    would stay `$C`, unknown. One the hook never saw stays unknown. A set
    passed as `unset` gets each name `-u` drops."""
    tok = argv[0]
    used, opt, value = wrapper_option(argv, WRAPPER_VALUE_OPTS['env'])
    if tok.startswith('--'):
        clears = long_option('env', tok) == '--ignore-environment'
    else:
        letters = tok[1:] if opt is None else tok[1:tok.index(opt[1], 1)]
        clears = tok == '-' or 'i' in letters
    if clears:
        child.update(dict.fromkeys(child, Unset() if _operators else ''))
    if opt in ('-u', '--unset') and value is not None:
        child[value] = Unset() if _operators else ''
        if unset is not None:
            unset.add(value)


def env_split_string(argv):
    """(words, rest) for an `env` split-string flag at argv[0], else None.

    `env -S STRING` splits STRING into words and runs them, so the command is
    inside the string. It is not a shell: operators come out as literal words,
    and operands after STRING are appended to the command rather than becoming
    positional parameters. That is why the caller splices instead of recursing
    into evaluate_command_string, which would do both differently (Q159).

    The option is read through the shared `wrapper_option` walk, so every
    spelling env takes is covered: `-S STRING` and `-SSTRING`, a bundle
    ending in `S` (`-iS STRING`, Q287), and `--split-string` attached,
    detached or abbreviated to any prefix from `--s` up (Q228). A value that
    will not tokenize is env's error to report, not ours to guess at, so it
    returns None and the flag is left alone."""
    used, opt, value = wrapper_option(argv, WRAPPER_VALUE_OPTS['env'])
    if opt not in ('-S', '--split-string') or value is None:
        return None
    try:
        return shlex.split(value), argv[used:]
    except ValueError:
        return None


def env_string_readings(argv, words, envs, left_dollar=False):
    """The readings of the `env -S` string at argv[0], whose words the parent
    expanded into `words`: the words env runs, and a list of other readings.

    env expands each `${NAME}` in the string itself, against the environment
    it started with (Q385). GNU env 9.11 does that before `-i` and `-u` apply,
    and BSD env after `-u` but before `-i`, so `envs` holds one environment
    per reading. Written wholly in single quotes, the string reaches env as
    text, so env's readings are the only ones. Written wholly in double
    quotes, or with no quoting, the parent expanded it first and its reading
    stands, unless the command holds a `$` the shell left as text. Any other
    quoting, or an escape, may have left only part of it alone, so env's
    readings are judged with the parent's beside them."""
    raw = [getattr(t, 'raw', t) for t in argv]
    used, _, value = wrapper_option(raw, WRAPPER_VALUE_OPTS['env'])
    tok = raw[used - 1]
    if getattr(tok, 'quoted_from', None) is None:
        return words, []
    whole = (getattr(tok, 'quoted_chars', 0) == len(value)
             and tok.quoted_from == len(tok) - len(value))
    if whole and tok.quotes == {'"'} and not left_dollar:
        return words, []
    try:
        split = shlex.split(value)
    except ValueError:
        return words, []
    readings = []
    for env in envs:
        expanded = [expand_vars(w, env) for w in split]
        if expanded not in readings:
            readings.append(expanded)
    if not (whole and tok.quotes == {"'"}):
        readings.append(words)
    return readings[0], readings[1:]


# sudo modes that run no command, so the operands behind them are not one to
# classify. `-l` lists privileges -- a command given to it is checked, never
# run -- `-v` refreshes the timestamp, `-e` edits its operands as files, `-K`
# may not be given a command at all, and `-U` is documented as valid only
# alongside `-l`, so it is list mode either way. Flags bundle: `sudo -kl` is
# list mode.
#
# `-k` is deliberately absent. Lowercase RUNS the command when given one,
# which is the opposite answer to `-K` and differs from it only in case.
# `-h` spells both `--help` and `--host`. sudo reads it as the host when the
# value is attached (`-hmyhost`) or a plain word follows, and as help when
# nothing or an option does, which runs nothing (Q158). Sudo's own parse takes
# a bundled `-nh WORD` and `-h NAME=value` as help too; reading those as a host
# denies where sudo prints usage, which costs a rewrite where the other error
# lets a command reach the cluster on a sudo before 1.9.17p1.
# `-V` prints the version, and `--help`/`--version` are the class every wrapper
# shares (Q181).
SUDO_RUN_NOTHING = frozenset('lveKUV')
SUDO_RUN_NOTHING_LONG = frozenset({
    '--list', '--validate', '--edit', '--remove-timestamp', '--other-user'})


def sudo_option_runs_nothing(tok, nxt=None):
    """Whether sudo option word `tok`, with `nxt` the word after it, puts sudo
    in a mode that runs no command (Q157). The sudo-side twin of
    `is_command_lookup`.

    Flags bundle, so a short word is walked one character at a time rather
    than tested whole: a value-taking flag ends the walk, because what follows
    it in the word is that flag's value and a username or prompt is free to
    contain a mode letter. `sudo -uKarl` is the case -- reading the `K` as
    `--remove-timestamp` would defer a command sudo really runs."""
    if tok.startswith('--'):
        return long_option('sudo', tok) in SUDO_RUN_NOTHING_LONG | PRINT_ONLY_LONG
    for pos, char in enumerate(tok[1:], start=2):
        if char in SUDO_RUN_NOTHING:
            return True
        if '-' + char in WRAPPER_VALUE_OPTS['sudo']:
            return (char == 'h' and pos == len(tok)
                    and (nxt is None or nxt.startswith('-')))
    return False


def peel_sudo(operands):
    """(command, assignments) for the words after `sudo`, or None when its
    options put it in a mode that runs no command.

    sudo goes back to getopt_long after each `NAME=value` operand, so options
    and assignments can come in any order (`sudo A=1 -u root cmd`), and one
    walk takes both until neither matches. An operand assigns by sudo's own
    rule, its `is_envar`: it holds `=` and starts with neither `/` nor `=`, so
    `sudo 'a b=c' cmd` assigns where bash would not (Q218). `--` ends both,
    and after it sudo assigns nothing: `sudo -- A=1 cmd` runs `A=1` (Q240)."""
    value_flags = WRAPPER_VALUE_OPTS['sudo']
    assigned = {}
    i = 0
    while i < len(operands):
        tok = operands[i]
        if tok == '--':
            return operands[i + 1:], assigned
        if tok.startswith('-'):
            if sudo_option_runs_nothing(
                    tok, operands[i + 1] if i + 1 < len(operands) else None):
                return None
            i += wrapper_option(operands[i:], value_flags)[0]
        elif '=' in tok and tok[0] not in '/=':
            name, _, value = tok.partition('=')
            assigned[name] = value
            i += 1
        else:
            break
    return operands[i:], assigned


FIND_EXEC_PRIMARIES = frozenset({'-exec', '-execdir', '-ok', '-okdir'})


def find_actions(argv):
    """The commands a `find` argv runs, one per `-exec`-family primary, each
    up to its `;` or a `+` straight after a `{}` (Q389). find refuses a
    primary with no terminator; its words still count, to the end. A word
    spelled like a primary can be another primary's operand (`-path -exec`),
    so each one starts a command of its own."""
    out, i = [], 1
    while i < len(argv):
        if argv[i] not in FIND_EXEC_PRIMARIES:
            i += 1
            continue
        j = i + 1
        while j < len(argv) and argv[j] != ';' and not (
                argv[j] == '+' and j > i + 1 and argv[j - 1] == '{}'):
            j += 1
        if j > i + 1:
            out.append(argv[i + 1:j])
        i += 1
    return out


def strip_wrappers(argv, env, alternates=None, child=None, left_dollar=False):
    """Remove leading launcher commands (sudo, env, timeout, xargs, ...) so
    the covered tool underneath is classified, not the wrapper. `env`
    assignments found behind `env`/`sudo` merge into the segment env.

    A dict passed as `child` starts as the environment the segment hands its
    command and ends as the one the command behind the wrappers inherits:
    their assignments added, and what `env -i`/`-u` removes gone (Q269).

    A list passed as `alternates` gets each second reading the walk could not
    rule out, and each later command a `find` runs, as `(argv, child env)`:
    the caller judges those too. `left_dollar` says the command holds a `$`
    the shell left as text, which no token records (Q348)."""
    if child is None:
        child = {}
    while argv:
        head = os.path.basename(argv[0])
        value_flags = WRAPPER_VALUE_OPTS.get(head, frozenset())
        if head == 'sudo':
            # A run-nothing mode makes the operands behind it something other
            # than a command, so leaving `sudo` in place defers the segment --
            # the same move `command -v` makes below (Q142, Q157).
            peeled = peel_sudo(argv[1:])
            if peeled is None:
                break
            argv, assigned = peeled
            env.update(assigned)
            child.update(assigned)
        elif head == 'env':
            argv = argv[1:]
            entry, unset = dict(child), set()
            assigned = False
            ended = False
            while argv:
                # Options stop at the first NAME=val operand: `env A=1 -S ...`
                # runs a program called `-S` and fails, so there is nothing
                # behind it to classify.
                if argv[0].startswith('-') and not assigned:
                    # `--help` leaves `env` at the head, so the segment defers
                    # the way `command -v` does below. After `--` it is the
                    # program env runs.
                    if not ended and wrapper_prints_only('env', argv[0]):
                        return ['env'] + argv
                    ended = ended or argv[0] == '--'
                    env_reshape_child(argv, child, unset)
                    split = env_split_string(argv)
                    if split is not None:
                        words, rest = split
                        # A string holding `$` or a backtick is known only at
                        # run time, and env expands `${NAME}` in it itself: it
                        # may split into nothing or a bare option, and env then
                        # runs the operands after it. Both readings are judged.
                        if (alternates is not None and rest
                                and any(set('$`') & set(w) for w in words)):
                            alternates.append((['env'] + rest, dict(child)))
                        words, others = env_string_readings(
                            argv, words,
                            (entry, {**entry, **dict.fromkeys(unset, '')}),
                            left_dollar)
                        for other in others if alternates is not None else ():
                            alternates.append((other + rest, dict(child)))
                        argv = [MayVanish(w) if _BRACED_REFS_RE.fullmatch(w)
                                else w for w in words] + rest
                        continue
                    argv = argv[wrapper_option(argv, value_flags)[0]:]
                elif '=' in argv[0]:
                    # Any operand holding `=` assigns, whatever bash would make
                    # of the name: `env 1=x cmd` runs cmd, and GNU env runs it
                    # behind `=x` too (Q218).
                    # `env` is a program, so its operands reach it after quote
                    # removal: `env 'A=1' cmd` really does set A (Q170). It is
                    # also not the shell -- it splits on the first `=` and takes
                    # the rest as a name verbatim, so `env NAME+=v` exports
                    # `NAME+` and leaves `NAME` alone (Q174).
                    name, _, value = split_assignment(
                        argv[0], append_is_operator=False)
                    env[name] = value
                    child[name] = value
                    assigned = True
                    argv = argv[1:]
                else:
                    break
        elif head in OPERAND_WRAPPERS:
            if wrapper_prints_only_before(head, argv[1:], value_flags):
                break
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[wrapper_option(argv, value_flags)[0]:]
            if argv:
                argv = argv[1:]
        elif head == 'xargs':
            # Skip xargs and everything up to the first covered tool; if none
            # appears the segment holds nothing we guard.
            rest = argv[1:]
            if wrapper_prints_only_before(head, rest, value_flags):
                return []
            for i, t in enumerate(rest):
                if os.path.basename(t) in COVERED_TOOLS or os.path.basename(t) in SHELL_NAMES:
                    return rest[i:]
            return []
        elif head == 'find':
            # The first command is walked on; each later one is judged too.
            actions = find_actions(argv)
            if not actions:
                break
            if alternates is not None:
                alternates.extend((a, dict(child)) for a in actions[1:])
            argv = actions[0]
        elif head in PLAIN_WRAPPERS:
            # `command -v`/`-V` reports where a name resolves and runs
            # nothing, so its operands are names rather than a command to
            # guard. Stripped like a wrapper, the first operand becomes the
            # tool and the rest its verb: `command -v kubectl kubeconform`
            # reads as `kubectl kubeconform`, a verb in no read-only table and
            # so mutating (Q142). Leaving `command` in place defers instead.
            # `command` is the only one of these wrappers with a flag that
            # means "do not run"; a `-v` elsewhere still runs the command.
            if head == 'command' and is_command_lookup(argv[1:]):
                break
            if wrapper_prints_only_before(head, argv[1:], value_flags):
                break
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[wrapper_option(argv, value_flags)[0]:]
        elif isinstance(argv[0], MayVanish) and alternates is not None:
            # The word stays the command here. Where it expands to nothing,
            # bash runs the word after it instead, so each reading with a
            # leading run of such words gone is judged too (Q298).
            k = 1
            while k < len(argv):
                alternates.append((argv[k:], dict(child)))
                if not isinstance(argv[k], MayVanish):
                    break
                k += 1
            break
        else:
            break
    return argv


# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------

def flag_values(argv, names):
    """Collect values for the given long/short flags, handling both
    `--flag value` and `--flag=value`. Returns {flag_name: value}."""
    out = {}
    nameset = set(names)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in nameset and i + 1 < len(argv):
            out[tok] = argv[i + 1]
            i += 2
            continue
        if '=' in tok:
            head, _, val = tok.partition('=')
            if head in nameset:
                out[head] = val
        i += 1
    return out


def first_flag_value(argv, names):
    vals = flag_values(argv, names)
    for n in names:
        if n in vals:
            return vals[n]
    return None


def shell_bodies(argv):
    """The words a shell's `argv` may run as its `-c` string (Q389).

    The `c` can sit in any short cluster, `+c` included, and options can follow
    it: the body is the first operand after it, and a `--` or `-` ends the
    options, so the word after one is the body even when it is `--`. Each `o`
    or `O` in a cluster takes the next word as its argument in bash, while ksh
    and zsh run that word instead in some clusters, so both readings are
    returned."""
    start = next((i for i, w in enumerate(argv[1:], 1) if w[:1] in '-+'
                  and w[1:2] not in ('', '-') and 'c' in w[1:]), None)
    if start is None:
        return []
    found = []
    for takes in (True, False):
        owed = 0
        for j in range(start, len(argv)):
            w = argv[j]
            if owed:
                owed -= 1
            elif w in ('-', '--'):
                found.append(j + 1)
                break
            elif w[:1] in '-+' and len(w) > 1:
                if takes and not w.startswith('--'):
                    owed = sum(ch in 'oO' for ch in w[1:])
            else:
                found.append(j)
                break
    return [argv[j] for j in dict.fromkeys(found) if j < len(argv)]


def all_flag_values(argv, names):
    """Every value of the given flags, in order — for repeatable flags like
    docker's `-t` (flag_values keeps only the last occurrence per flag)."""
    out = []
    nameset = set(names)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in nameset and i + 1 < len(argv):
            out.append(argv[i + 1])
            i += 2
            continue
        if '=' in tok:
            head, _, val = tok.partition('=')
            if head in nameset:
                out.append(val)
        i += 1
    return out


def words_of(argv, value_flags=()):
    """Non-flag tokens of a simple command, with the values of known
    value-taking flags removed so `-n foo` doesn't surface `foo` as a verb.
    Unknown value-taking flags leak their value into the word list; that only
    ever errs toward 'mutating' (the conservative direction)."""
    vf = set(value_flags)
    out = []
    i = 1  # skip argv[0], the tool itself
    while i < len(argv):
        tok = argv[i]
        if tok in vf:
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


# ---------------------------------------------------------------------------
# Ambient context readers — pure local file reads, no subprocesses except a
# single `git config` lookup for gh (local, no network), no cluster calls.
# ---------------------------------------------------------------------------

def _kubeconfig_paths(seg_env):
    """Every kubeconfig file to consult: all `:`-separated $KUBECONFIG paths
    (kubectl merges them), else ~/.kube/config. Empty if $HOME is unset and no
    $KUBECONFIG is given."""
    if 'KUBECONFIG' in seg_env:
        kc = seg_env['KUBECONFIG']   # set empty, kubectl reads the default
    else:
        kc = os.environ.get('KUBECONFIG')
    if kc:
        return [p for p in kc.split(':') if p]
    home = os.environ.get('HOME')
    if home:
        return [os.path.join(home, '.kube', 'config')]
    return []


def kube_current_context(seg_env):
    """current-context from $KUBECONFIG (first path) or ~/.kube/config."""
    paths = _kubeconfig_paths(seg_env)
    if not paths:
        return None
    try:
        with _open_text(paths[0]) as f:
            for line in f:
                m = re.match(r'^current-context:\s*["\']?([^"\'\n#]+)', line)
                if m:
                    return m.group(1).strip() or None
    except OSError:
        return None
    return None


def _kube_yaml_field(item_lines, key):
    """First inline `key: value` in a kubeconfig list item, quotes stripped.
    Block keys (`cluster:` with no inline value, i.e. a nested map) don't
    match, so the same key name resolves to the scalar field, never the map."""
    rx = re.compile(r'^\s*(?:-\s+)?' + re.escape(key) + r':\s*(.+?)\s*$')
    for line in item_lines:
        m = rx.match(line)
        if m:
            return m.group(1).strip('"\'') or None
    return None


def _parse_kubeconfig(path):
    """(ctx_to_cluster, cluster_to_server) from one kubeconfig file.

    Line-oriented parse of the block-style subset `kubectl config` writes:
    track the top-level `clusters:` / `contexts:` section, split each into list
    items on `- ` lines, and read the scalar fields from each item. Anything it
    can't parse (flow style, unreadable file) yields empty maps — the caller
    falls back to name-only classification, so this only ever *adds* a chance
    to classify, never removes one."""
    ctx_to_cluster, cluster_to_server = {}, {}
    try:
        with _open_text(path) as f:
            lines = f.readlines()
    except OSError:
        return ctx_to_cluster, cluster_to_server

    section = None
    item = []

    def flush():
        if not item:
            return
        name = _kube_yaml_field(item, 'name')
        if not name:
            return
        if section == 'clusters':
            server = _kube_yaml_field(item, 'server')
            if server and name not in cluster_to_server:  # first-wins merge
                cluster_to_server[name] = server
        elif section == 'contexts':
            cluster = _kube_yaml_field(item, 'cluster')
            if cluster and name not in ctx_to_cluster:
                ctx_to_cluster[name] = cluster

    for line in lines:
        top = re.match(r'^([A-Za-z0-9_-]+):', line)
        if top:  # a new top-level key ends the current section/item
            flush()
            item = []
            section = top.group(1) if top.group(1) in ('clusters', 'contexts') else None
            continue
        if section is None:
            continue
        if re.match(r'^\s*-\s', line) or re.match(r'^\s*-\s*$', line):
            flush()
            item = [line]
        elif item:
            item.append(line)
    flush()
    return ctx_to_cluster, cluster_to_server


def kube_context_server(name, seg_env):
    """Resolve a context name to its cluster's server URL, merging every
    kubeconfig file. None if the context, its cluster, or the server can't be
    resolved (parse failure, split-across-unread-files, etc.)."""
    if not name:
        return None
    ctx_to_cluster, cluster_to_server = {}, {}
    for path in _kubeconfig_paths(seg_env):
        c2c, c2s = _parse_kubeconfig(path)
        for k, v in c2c.items():
            ctx_to_cluster.setdefault(k, v)
        for k, v in c2s.items():
            cluster_to_server.setdefault(k, v)
    cluster = ctx_to_cluster.get(name)
    if not cluster:
        return None
    return cluster_to_server.get(cluster)


def classify_kube(name, seg_env):
    """Classify a kube-context by the worst (most prod-leaning) of its name
    and its cluster's server URL, on the prod > nonprod > unknown lattice.
    Additive to name-only classify(): a prod server upgrades an innocuously
    named context to prod; an unresolvable server leaves the name verdict
    untouched."""
    name_cls = classify(name)
    if name_cls == 'prod':
        return 'prod'  # prod wins; no need to resolve the server
    server_cls = classify(kube_context_server(name, seg_env))
    if server_cls == 'prod':
        return 'prod'
    if name_cls == 'nonprod' or server_cls == 'nonprod':
        return 'nonprod'
    return 'unknown'


def gcloud_active_project():
    """Project of the active gcloud configuration, read from the local config
    files (never `gcloud config list`, which is slow and can hit the net)."""
    cfg_dir = os.environ.get('CLOUDSDK_CONFIG')
    if not cfg_dir:
        home = os.environ.get('HOME')
        if not home:
            return None
        cfg_dir = os.path.join(home, '.config', 'gcloud')
    name = os.environ.get('CLOUDSDK_ACTIVE_CONFIG_NAME')
    if not name:
        try:
            with _open_text(os.path.join(cfg_dir, 'active_config')) as f:
                name = f.read().strip()
        except OSError:
            name = 'default'
    try:
        with _open_text(os.path.join(cfg_dir, 'configurations', 'config_' + name)) as f:
            for line in f:
                m = re.match(r'^\s*project\s*=\s*(\S+)', line)
                if m:
                    return m.group(1)
    except OSError:
        return None
    return None


def docker_current_context():
    """currentContext from ~/.docker/config.json (or $DOCKER_CONFIG)."""
    cfg_dir = os.environ.get('DOCKER_CONFIG')
    if not cfg_dir:
        home = os.environ.get('HOME')
        if not home:
            return None
        cfg_dir = os.path.join(home, '.docker')
    name = _read_json(os.path.join(cfg_dir, 'config.json')).get('currentContext')
    return name if isinstance(name, str) else None


def argocd_current_context():
    """current-context from the argocd CLI config."""
    home = os.environ.get('HOME')
    if not home:
        return None
    path = os.path.join(home, '.config', 'argocd', 'config')
    try:
        with _open_text(path) as f:
            for line in f:
                m = re.match(r'^current-context:\s*["\']?([^"\'\n#]+)', line)
                if m:
                    return m.group(1).strip() or None
    except OSError:
        return None
    return None


def az_default_subscription():
    """Name of the default subscription in ~/.azure/azureProfile.json, which
    the Azure CLI writes with a UTF-8 byte order mark."""
    home = os.environ.get('HOME')
    if not home:
        return None
    path = os.path.join(home, '.azure', 'azureProfile.json')
    subs = _read_json(path).get('subscriptions')
    for sub in subs if isinstance(subs, list) else ():
        if isinstance(sub, dict) and sub.get('isDefault'):
            name = sub.get('name') or sub.get('id')
            return name if isinstance(name, str) else None
    return None


# Fields of an aws profile / sso-session that name *where* it reaches and are
# safe to echo in a decision message — never a credential. Ordered by display
# preference so the first present one is the most identifying.
_AWS_ECHOABLE_KEYS = (
    'sso_start_url', 'role_arn', 'sso_session', 'sso_account_id',
    'sso_role_name', 'source_profile', 'sso_region', 'region',
)


def _parse_ini_sections(path):
    """`{section_name: {lower_key: value}}` from an INI file (the AWS config
    shape). Full-line `#`/`;` comments skipped; inline comments are left in the
    value (AWS does not strip them). Unreadable/missing -> {} (fail OPEN)."""
    sections = {}
    try:
        with _open_text(path) as f:
            cur = None
            for line in f:
                s = line.strip()
                if not s or s.startswith('#') or s.startswith(';'):
                    continue
                if s.startswith('[') and s.endswith(']'):
                    cur = s[1:-1].strip()
                    sections.setdefault(cur, {})
                    continue
                if cur is not None and '=' in line:
                    key, _, val = line.partition('=')
                    sections[cur][key.strip().lower()] = val.strip()
    except OSError:
        return {}
    return sections


def aws_profile_fields(name, seg_env):
    """(named, extra) classifiable strings from a profile section in
    ~/.aws/config (or $AWS_CONFIG_FILE), following an `sso_session` reference
    into its `[sso-session NAME]` block.

    The section is `[default]` when name == 'default', else `[profile NAME]`
    (the AWS config convention: only the default profile is bare).

    - named = echoable identifiers (sso_start_url/role_arn/...), in display
      preference order so named[0] is the most identifying present field.
    - extra = every other key's value (classify-only, never echoed — a
      credential_process command may live here).

    None when the file or the profile's section is missing/unreadable, i.e.
    there is no profile to resolve (fail OPEN -> caller's generic ask)."""
    path = seg_env.get('AWS_CONFIG_FILE') or os.environ.get('AWS_CONFIG_FILE')
    if not path:
        home = os.environ.get('HOME')
        if not home:
            return None
        path = os.path.join(home, '.aws', 'config')
    sections = _parse_ini_sections(path)
    section = 'default' if name == 'default' else 'profile ' + name
    profile = sections.get(section)
    if profile is None:
        return None
    merged = dict(profile)
    sso = profile.get('sso_session')
    if sso:
        merged.update(sections.get('sso-session ' + sso, {}))
    named = [merged[k] for k in _AWS_ECHOABLE_KEYS if merged.get(k)]
    extra = [v for k, v in merged.items()
             if k not in _AWS_ECHOABLE_KEYS and v]
    return named, extra


def aws_default_profile(seg_env):
    """(named, extra) for the ambient `[default]` profile — see
    aws_profile_fields. None when there is no default profile to resolve."""
    return aws_profile_fields('default', seg_env)


def aws_named_profile_prod(name, seg_env):
    """Deny description if an explicit `--profile NAME`'s `[profile NAME]`
    section resolves a prod account (a prod sso_start_url/role_arn/... echoes
    that field; a prod value in any other key denies without echo), else None.

    Additive over name-only classification: only a prod signal turns the
    explicit-profile ask into a deny; a nonprod/unknown/unresolvable profile
    resolves nothing here and the caller keeps its by-name verdict."""
    resolved = aws_profile_fields(name, seg_env)
    if resolved is None:
        return None
    named, extra = resolved
    for v in named:
        if classify(v) == 'prod':
            return "aws profile '%s' (%s)" % (name, v)
    for v in extra:
        if classify(v) == 'prod':
            return "aws profile '%s'" % name
    return None


def git_remote_url(cwd):
    """origin URL of the repo at cwd — gh's implied target. A local `git
    config` read (worktree-aware), never a network call."""
    try:
        r = subprocess.run(
            ['git', '-C', cwd or '.', 'config', '--get', 'remote.origin.url'],
            capture_output=True, text=True, errors='replace', timeout=3,
            check=False)
        url = r.stdout.strip()
        return url or None
    except (OSError, subprocess.SubprocessError):
        return None


def terraform_workspace(cwd):
    """Workspace pinned by the working directory's .terraform/environment
    file (what `terraform workspace select` writes). Absent -> None."""
    try:
        with _open_text(os.path.join(cwd or '.', '.terraform', 'environment')) as f:
            ws = f.read().strip()
            return ws or None
    except OSError:
        return None


# Well-known "where the state lives" fields per backend type. These name the
# remote state location (a bucket/key/org/workspace) and are safe to echo in a
# decision message — never a credential.
_TF_BACKEND_FIELDS = {
    's3': ('bucket', 'key'),
    'gcs': ('bucket', 'prefix'),
    'azurerm': ('storage_account_name', 'container_name', 'key'),
    'oss': ('bucket', 'prefix'),   # alibaba
    'cos': ('bucket', 'prefix'),   # tencent
}


def terraform_backend(cwd):
    """The remote state location `terraform init` recorded in
    .terraform/terraform.tfstate, as (type, named, extra):

    - named  = echoable state-location strings (bucket/key/org/workspace) for
      the known backend types.
    - extra  = every string leaf of an unknown/future backend's config
      (classify-only; never echoed, since it may include a credential).

    None when there is no initialized remote backend: missing/unreadable file,
    malformed JSON, no `backend` object, or a `local` backend. Fail OPEN."""
    path = os.path.join(cwd or '.', '.terraform', 'terraform.tfstate')
    be = _read_json(path).get('backend')
    if not isinstance(be, dict):
        return None
    btype = be.get('type')
    cfg = be.get('config')
    if not isinstance(btype, str) or not isinstance(cfg, dict):
        return None
    if btype == 'local':
        return None
    if btype in ('remote', 'cloud'):
        named = []
        org = cfg.get('organization')
        if isinstance(org, str):
            named.append(org)
        ws = cfg.get('workspaces')
        if isinstance(ws, dict):
            for key in ('name', 'prefix'):
                val = ws.get(key)
                if isinstance(val, str):
                    named.append(val)
            tags = ws.get('tags')
            if isinstance(tags, list):
                named += [t for t in tags if isinstance(t, str)]
        return (btype, named, [])
    fields = _TF_BACKEND_FIELDS.get(btype)
    if fields is not None:
        named = [cfg[k] for k in fields if isinstance(cfg.get(k), str)]
        return (btype, named, [])
    # Unknown/future backend: classify every string leaf as a secure catch-all,
    # but report only the type — an incidental credential must never be echoed.
    extra = [v for v in cfg.values() if isinstance(v, str)]
    return (btype, [], extra)


def terraform_backend_prod(cwd):
    """Deny description if the initialized backend's state location matches a
    prod pattern, else None. Known types echo the matched location; the
    unknown-type catch-all reports only the backend type. Purely additive:
    only the PROD verdict affects policy (see the Q3 plan doc)."""
    be = terraform_backend(cwd)
    if be is None:
        return None
    btype, named, extra = be
    for val in named:
        if classify(val) == 'prod':
            return "the terraform %s backend (%s)" % (btype, val)
    for val in extra:
        if classify(val) == 'prod':
            return "the terraform %s backend" % btype
    return None


def _pulumi_home_dir(seg_env):
    """`$PULUMI_HOME` (segment env then process env), else `~/.pulumi`. None
    when neither is resolvable (no $HOME)."""
    home = seg_env.get('PULUMI_HOME') or os.environ.get('PULUMI_HOME')
    if home:
        return home
    h = os.environ.get('HOME')
    if h:
        return os.path.join(h, '.pulumi')
    return None


# Project-file extensions in pulumi's `encoding.Exts` order — the first one that
# exists in a directory is THE project file, and its absolute path is the string
# pulumi sha1-hashes to key the workspace file. Order matters: `.json` wins.
_PULUMI_PROJECT_EXTS = ('.json', '.yaml', '.yml')


def _pulumi_project_name(path, ext):
    """The `name` field of a pulumi project file. JSON: the top-level `name`
    key. YAML: the first top-level `name:` scalar (quotes/inline-comment
    stripped, block maps skipped). None if unreadable or unnamed — fail OPEN."""
    try:
        if ext == '.json':
            name = _read_json(path).get('name')
            return name if isinstance(name, str) and name else None
        with _open_text(path) as f:
            for line in f:
                m = re.match(r'^name:\s*["\']?([^"\'\n#]+)', line)
                if m:
                    return m.group(1).strip() or None
    except (OSError, ValueError):
        return None
    return None


def _pulumi_find_project(cwd):
    """(projectpath, name) for the nearest `Pulumi.{json,yaml,yml}` at or above
    cwd — pulumi's `DetectProjectPathFrom`, walking up and stopping at the first
    directory that holds a project file (extensions tried in `encoding.Exts`
    order). `projectpath` is the absolute, cleaned path pulumi hashes. None when
    no project file is found or its name can't be read (fail OPEN)."""
    d = os.path.abspath(cwd or '.')
    while True:
        for ext in _PULUMI_PROJECT_EXTS:
            p = os.path.join(d, 'Pulumi' + ext)
            if os.path.isfile(p):
                name = _pulumi_project_name(p, ext)
                return (p, name) if name else None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def pulumi_selected_stack(seg_env, cwd):
    """The currently-selected stack for the project at cwd, read from pulumi's
    per-project workspace settings file
    `<home>/workspaces/<name>-<sha1hex(projectpath)>-workspace.json` (`stack`
    field). None when there is no project, no workspace file, or no selection
    recorded. Pure local read; fail OPEN on any error."""
    phome = _pulumi_home_dir(seg_env)
    if not phome:
        return None
    found = _pulumi_find_project(cwd)
    if not found:
        return None
    path, name = found
    digest = hashlib.sha1(path.encode('utf-8')).hexdigest()  # noqa: S324
    wfile = os.path.join(phome, 'workspaces',
                         '%s-%s-workspace.json' % (name, digest))
    stack = _read_json(wfile).get('stack')
    return stack if isinstance(stack, str) and stack else None


# ---------------------------------------------------------------------------
# Session-scoped override grants
# ---------------------------------------------------------------------------
# A PROD_GUARD_SESSION_OVERRIDE=<reason> prefix asks like PROD_GUARD_OVERRIDE
# does, but once the human approves and the command actually runs (detected by
# the PostToolUse hook — it never fires for a denied ask), the explicit prod
# targets it hit are granted for the rest of the session. Later prefixed
# commands whose deny findings are fully covered by grants defer silently.
# Grants are exact-string, per-session, and bounded by a TTL; only explicit
# targets are ever grantable (ambient state can be repointed mid-session, and
# shared-state switches clobber every parallel session).

SESSION_GRANT_TTL = 8 * 3600      # a grant outlives a workday session, not a resumed one

# The store itself is lib/bouncer_grants.py, shared with the other guards; what
# a grant *means* stays here, because the guards do not agree on that. Under
# this namespace a grant is an exact prod target string.
GRANT_NAMESPACE = 'prod-guard'


def _session_grants_path(session_id):
    """This guard's grant file for one session. A thin alias over the shared
    store, kept because the store's own tests address it by this name."""
    return grants_path(GRANT_NAMESPACE, session_id)


def load_session_grants(session_id, now=None):
    """The session's unexpired granted targets as a set."""
    return load_grants(GRANT_NAMESPACE, session_id, now=now,
                       ttl=SESSION_GRANT_TTL)


def record_session_grants(session_id, targets, reason, now=None):
    """Record grants for the explicit prod targets a command actually hit."""
    record_grants(GRANT_NAMESPACE, session_id, targets, reason, now=now, ttl=SESSION_GRANT_TTL)


# ---------------------------------------------------------------------------
# Findings and policy
# ---------------------------------------------------------------------------

ASK, DENY = 1, 2

# A tail fragment of the reasons below, never emitted alone, so its 'prod-guard'
# always sits behind an opener. check-hook-attribution.py counts literals rather
# than emit paths and flags it as naming the plugin off position 0; expected.
CONFIG_HINT = ('Patterns: built-ins plus .claude/prod-guard.json '
               '(see the prod-guard README).')

# Every reason below opens 'prod-guard: ', and that opener is a cross-guard
# contract rather than decoration: Claude Code names the plugin in neither the
# permission prompt a human answers nor the error text handed back to the agent,
# so the reason's own wording is the only in-band trace of which guard decided —
# on an ask as much as on a deny. Sibling guards read it as
# `^(?:Error:\s*)?([a-z0-9-]+-guard):\s` (foreground-guard 0.5.1
# scripts/friction-report.py), and a reason that misses it is uncountable under
# --plugin all. Reword a reason freely; keep the opener, colon included.
# ReasonAttributionTests in tests/test_prod_guard.py holds this over every path
# that can emit a decision, on both verdicts.


def deny_prod(action, target_desc, grant_targets=None):
    """`grant_targets` (tuple of target strings) marks the finding as
    session-grantable: it is passed only when the prod classification came
    from an explicit pin, never for ambient resolutions or shared-state
    switches — those must re-prompt every time. It also gates the session
    clause below: the reason offers the batch form only where a grant could
    actually be recorded, so the other deny builders — which pass none — go
    on advertising the per-command form alone."""
    session_hint = ''
    if grant_targets:
        session_hint = (
            ' For a batch against this target, PROD_GUARD_SESSION_OVERRIDE=<reason> '
            'prompts once and then admits later commands carrying that same '
            'prefix for %d h.' % (SESSION_GRANT_TTL // 3600))
    return (DENY,
            'prod-guard: `%s` targets %s, which matches a production pattern. '
            'Mutating commands against production targets are blocked. If this '
            'is intentional, prefix the command with PROD_GUARD_OVERRIDE=<reason> '
            'to downgrade the block to a confirmation prompt.%s %s'
            % (action, target_desc, session_hint, CONFIG_HINT),
            tuple(grant_targets) if grant_targets else None)


def ask_unknown(action, target_desc):
    return (ASK,
            'prod-guard: `%s` targets %s, which matches neither a production '
            'nor a non-production pattern — unknown targets are never silently '
            'allowed. Confirm it is safe, or add a nonprod pattern to '
            '.claude/prod-guard.json to classify it. %s'
            % (action, target_desc, CONFIG_HINT),
            None)


def deny_ambient(action, ambient_desc, pin_hint):
    return (DENY,
            'prod-guard: `%s` relies on %s — shared mutable state that a '
            'parallel session can repoint before this command runs, so the '
            'true target is ambiguous at run time. Mutating commands must pin '
            'their target explicitly: add %s and retry. To run against the '
            'ambient target anyway, prefix the command with '
            'PROD_GUARD_OVERRIDE=<reason> for a confirmation prompt.'
            % (action, ambient_desc, pin_hint),
            None)


def deny_switch(action, what, pin_hint):
    """A command whose whole purpose is to repoint the shared active target.
    Denied regardless of what the new target classifies as: the repoint
    clobbers every parallel session, and a per-command pin flag makes it
    unnecessary."""
    return (DENY,
            'prod-guard: `%s` repoints %s, which is shared by every session '
            'on this machine — parallel sessions relying on ambient context '
            'will silently follow it. Switching shared state is blocked: pin '
            'the target per command with %s instead. If the switch is '
            'genuinely intended, prefix the command with '
            'PROD_GUARD_OVERRIDE=<reason> for a confirmation prompt.'
            % (action, what, pin_hint),
            None)


def ask_switch(action, what):
    """Shared-state writers with no per-command pin alternative (credential
    logins, kubeconfig writers, default-namespace switches): confirm rather
    than block."""
    return (ASK,
            'prod-guard: `%s` writes %s, which is shared by every session '
            'on this machine — parallel sessions relying on ambient context '
            'will silently follow it. Prefer per-command pinning '
            '(--context/--project/--profile) over switching shared state.'
            % (action, what),
            None)


def policy(action, explicit_value, explicit_desc,
           ambient_value, ambient_desc, pin_hint, classify_fn=classify):
    """The shared decision matrix for a mutating verb, given how the target
    resolved. Returns a finding tuple or None (defer). `classify_fn` lets a
    tool refine classification (e.g. kube resolves the context's server URL);
    it defaults to the plain name-based classify()."""
    if explicit_value is not None:
        cls = classify_fn(explicit_value)
        if cls == 'prod':
            return deny_prod(action, explicit_desc, (explicit_value,))
        if cls == 'nonprod':
            return None
        return ask_unknown(action, explicit_desc)
    # No explicit pin: the target is whatever the shared ambient state says.
    if ambient_value is not None:
        if classify_fn(ambient_value) == 'prod':
            return deny_prod(action, ambient_desc + ' (ambient)')
        return deny_ambient(action, ambient_desc, pin_hint)
    return deny_ambient(action, ambient_desc, pin_hint)


# ---------------------------------------------------------------------------
# Per-tool verb tables and evaluators
# ---------------------------------------------------------------------------

def action_of(argv, words):
    """Human-readable label for a finding: the tool plus its first verbs,
    with flags elided so `kubectl --context prod-x delete ns` reads as
    `kubectl delete ns`."""
    return ' '.join([os.path.basename(argv[0])] + list(words[:3]))


# kubectl verbs that only read. Everything else — including verbs this table
# has never heard of — is treated as mutating (unsure => mutating).
KUBECTL_READONLY = frozenset({
    'get', 'describe', 'logs', 'top', 'explain', 'api-resources',
    'api-versions', 'version', 'cluster-info', 'diff', 'events', 'wait',
    'auth', 'completion', 'options', 'kustomize',
    # oc (OpenShift) shares this evaluator; its read-only extras:
    'status', 'whoami', 'projects', 'process',
})
KUBECTL_CONFIG_READONLY = frozenset({
    'view', 'get-contexts', 'get-clusters', 'get-users', 'current-context',
})
# kube flags whose value must not be mistaken for a verb.
KUBE_VALUE_FLAGS = (
    '--context', '--kube-context', '--kubeconfig', '-n', '--namespace',
    '-o', '--output', '-f', '--filename', '-l', '--selector', '--cluster',
    '--user', '--server',
)

HELM_LOCAL_OR_READONLY = frozenset({
    'list', 'ls', 'status', 'get', 'history', 'show', 'inspect', 'search',
    'template', 'lint', 'version', 'env', 'verify', 'pull', 'fetch',
    'dependency', 'repo', 'registry', 'plugin', 'create', 'package',
    'completion', 'docs', 'help',
})

# helm verbs whose `--dry-run` writes nothing to the cluster. `client` (and a
# bare flag, which means it) never connects; `server` only reads. `none` and
# `false` are a real run.
HELM_DRY_RUN_VERBS = frozenset({
    'install', 'upgrade', 'uninstall', 'delete', 'del', 'un', 'rollback',
})
HELM_DRY_RUN_VALUES = frozenset({'', 'client', 'server', 'true'})
# Boolean flags that can sit right before `--dry-run` without taking it as
# their value. After any other bare flag, `--dry-run=client` may be that
# flag's value (`--set --dry-run=client` installs for real), so it counts as
# no dry run.
HELM_BOOL_FLAGS = frozenset({
    '--atomic', '--rollback-on-failure', '--wait', '--wait-for-jobs',
    '--install', '-i', '--create-namespace', '--force', '--reuse-values',
    '--reset-values', '--reset-then-reuse-values', '--skip-crds',
    '--dependency-update', '--devel', '--generate-name', '-g', '--replace',
    '--debug', '--no-hooks', '--cleanup-on-fail', '--keep-history',
    '--disable-openapi-validation', '--render-subchart-notes', '--hide-notes',
    '--take-ownership', '--skip-schema-validation', '--enable-dns',
    '--insecure-skip-tls-verify', '--plain-http', '--verify',
})


def helm_dry_run(argv):
    """True only when every `--dry-run` before a `--` is unambiguously a flag
    and the last one, which wins, names a mode that writes nothing."""
    value = None
    for i, tok in enumerate(argv[1:], 1):
        if tok == '--':
            break
        head, eq, val = tok.partition('=')
        if head != '--dry-run':
            continue
        prev = argv[i - 1]
        if (prev.startswith('-') and '=' not in prev
                and prev not in HELM_BOOL_FLAGS):
            return False
        value = val if eq else ''
    return value in HELM_DRY_RUN_VALUES


FLUX_READONLY = frozenset({
    'get', 'logs', 'version', 'check', 'tree', 'events', 'stats', 'trace',
    'export', 'diff', 'build', 'completion',
})

TF_READONLY = frozenset({
    'plan', 'validate', 'fmt', 'show', 'output', 'graph', 'version', 'init',
    'get', 'console', 'providers', 'metadata',
})

DOCKER_READONLY = frozenset({
    'ps', 'images', 'inspect', 'logs', 'version', 'info', 'history', 'top',
    'stats', 'diff', 'events', 'search', 'port', 'save', 'wait',
})

GH_READONLY = frozenset({
    'list', 'view', 'status', 'checks', 'diff', 'download', 'search',
    'browse', 'version', 'auth', 'help', 'completion', 'clone', 'checkout',
})

# Every gh verb that mutates. Detection only — treated as mutating unless the
# (resource, verb) pair lands in the collaboration tier below. Anything not
# listed defers (unsure => not mutating is acceptable here: gh is denylist-only,
# so an unrecognized verb was never going to deny anyway).
GH_MUTATING_VERBS = frozenset({
    'delete', 'merge', 'close', 'edit', 'create', 'comment', 'review',
    'ready', 'lock', 'unlock', 'transfer', 'archive', 'unarchive', 'rename',
    'set', 'run', 'rerun', 'cancel', 'enable', 'disable', 'sync', 'fork',
    'reopen', 'upload', 'develop',
})

# Collaboration-metadata tier: mutating gh verbs with no path to an outage —
# they never touch code, CI, releases, or infrastructure and are reversible
# (close/edit/reopen). Keyed by the gh command (resource, `words[0]`); the value
# is the set of subcommands that are collaboration-safe. A mutating gh command
# in this tier DEFERS even against a prod-matching repo, because under-matching
# a `gh issue create` costs nothing so the deny buys no safety (issue #18).
# This is an allowlist, mirroring the read-only verb tables: any mutating
# (resource, verb) NOT listed here stays prod-classified (deny on prod). The
# opt-in `gh_strict` knob disables the whole tier for issue-ops shops that wire
# comments to deploys. Verbs deliberately NOT here stay strict: `pr merge`,
# `issue delete`/`transfer`/`lock`, `repo edit`, and everything under `release`,
# `secret`, `variable`, `workflow`, `run`, `ruleset`, plus `lock`/`fork`/`sync`.
GH_COLLAB_VERBS = {
    'issue': frozenset({'create', 'edit', 'comment', 'close', 'reopen'}),
    'pr': frozenset({'create', 'edit', 'comment', 'review', 'ready',
                     'close', 'reopen'}),
    'gist': frozenset({'create'}),
    'label': frozenset({'create', 'edit', 'delete', 'clone'}),
}

ARGOCD_MUTATING = frozenset({
    'sync', 'create', 'delete', 'set', 'unset', 'rollback', 'patch', 'edit',
    'terminate-op', 'update', 'add', 'rm', 'remove', 'run',
})
ARGOCD_READONLY = frozenset({
    'list', 'get', 'version', 'logs', 'history', 'resources', 'manifests',
    'diff', 'wait',
})

EKSCTL_READONLY = frozenset({'get', 'version', 'info', 'completion', 'help'})

DOCTL_MUTATING = frozenset({
    'create', 'delete', 'rm', 'update', 'resize', 'reboot', 'power-on',
    'power-off', 'power-cycle', 'shutdown', 'rebuild', 'restore', 'migrate',
    'upgrade', 'save', 'set', 'remove', 'add', 'attach', 'detach',
})
DOCTL_READONLY = frozenset({'list', 'ls', 'get', 'version', 'help'})

# gcloud/aws/az verbs are matched by token scan: a mutating match anywhere in
# the command wins over a read-only match (conservative on mixed signals).
GCLOUD_MUTATING_PREFIXES = (
    'create', 'delete', 'update', 'deploy', 'set-', 'add-', 'remove-',
    'import', 'restart', 'resize', 'promote', 'failover', 'rotate', 'reset',
    'cancel', 'submit', 'patch', 'enable', 'disable', 'attach', 'detach',
    'migrate', 'ssh', 'scp', 'apply', 'start', 'stop', 'restore', 'purge',
    'drain', 'suspend', 'resume', 'upgrade', 'rollback', 'abandon', 'copy-',
    'run-', 'execute', 'invoke', 'trigger',
)
# `read`/`tail` are the verbs of `gcloud logging read`/`gcloud logging tail`,
# both read-only log queries. No gcloud surface uses them as mutating verbs,
# and a mutating token anywhere else in the command still wins the scan, so
# listing them here can't downgrade a genuinely mutating command (issue #16).
GCLOUD_READONLY = frozenset({
    'list', 'describe', 'help', 'info', 'version', 'topic', 'export',
    'config-helper', 'read', 'tail',
})
GCLOUD_READONLY_PREFIXES = ('print-', 'get-')

AWS_MUTATING_PREFIXES = (
    'create-', 'delete-', 'update-', 'put-', 'terminate-', 'stop-', 'start-',
    'reboot-', 'modify-', 'attach-', 'detach-', 'associate-', 'disassociate-',
    'run-', 'invoke', 'publish', 'purge-', 'set-', 'tag-', 'untag-',
    'register-', 'deregister-', 'enable-', 'disable-', 'restore-', 'reset-',
    'rotate-', 'cancel-', 'revoke-', 'authorize-', 'import-', 'copy-',
    'promote-', 'replace-', 'reencrypt', 'batch-write', 'batch-delete',
    'send-', 'execute-', 'admin-',
)
AWS_MUTATING = frozenset({'cp', 'mv', 'sync', 'rm', 'mb', 'rb'})
AWS_READONLY_PREFIXES = ('describe-', 'list-', 'get-', 'batch-get-', 'head-')
AWS_READONLY = frozenset({'ls', 'help', 'wait', 'presign'})

AZ_MUTATING = frozenset({
    'create', 'delete', 'update', 'set', 'add', 'remove', 'start', 'stop',
    'restart', 'deallocate', 'purge', 'import', 'deploy', 'assign', 'revoke',
    'invoke', 'exec', 'scale', 'upgrade', 'rotate', 'regenerate', 'reset',
    'cancel', 'approve', 'reject', 'enable', 'disable', 'attach', 'detach',
    'move', 'recover', 'restore', 'failover', 'run-command', 'repair',
})
AZ_READONLY = frozenset({
    'list', 'show', 'version', 'find', 'help', 'browse', 'wait', 'export',
})
AZ_READONLY_PREFIXES = ('get-', 'check-', 'list-')


def _scan_verb(tokens, mutating_exact=frozenset(), mutating_prefixes=(),
               readonly_exact=frozenset(), readonly_prefixes=()):
    """Token-scan verb classifier for multi-level CLIs (gcloud/aws/az/doctl).
    Returns ('mutating', token) / ('readonly', token) / ('unknown', None).
    Mutating matches win: on mixed signals the command is treated as
    mutating. Unknown is the caller's problem — and callers treat it as
    mutating too."""
    ro_hit = None
    mut_prefixes = tuple(mutating_prefixes)
    ro_prefixes = tuple(readonly_prefixes)
    for t in tokens:
        tl = t.lower()
        # str.startswith(()) is False, so empty prefix tuples are inert.
        if tl in mutating_exact or (mut_prefixes and tl.startswith(mut_prefixes)):
            return 'mutating', t
        if ro_hit is None and (
                tl in readonly_exact
                or (ro_prefixes and tl.startswith(ro_prefixes))):
            ro_hit = t
    if ro_hit is not None:
        return 'readonly', ro_hit
    return 'unknown', None


def kube_env(argv, seg_env):
    """(env, named) for a kubeconfig-based tool. `env` is what its readers
    see, with a `--kubeconfig` flag standing in for $KUBECONFIG, which it
    overrides. `named` is the route by which the command itself named the
    file -- '--kubeconfig' or 'KUBECONFIG' -- or None (Q168).

    A named file pins the target the way `--context` does: no parallel session
    can repoint a file it does not also name. So it counts only where the
    guard is certain which file runs -- every path absolute and fully
    expanded, a flag value with no `:` -- and never for the shared
    ~/.kube/config or the session's own $KUBECONFIG, which are the ambient
    state the pin rule exists for."""
    flag = first_flag_value(argv, ('--kubeconfig',))
    if flag is not None:
        env, named = {**seg_env, 'KUBECONFIG': flag}, '--kubeconfig'
        if ':' in flag:
            return env, None   # one literal path to kubectl, a list to us
    elif seg_env.get('KUBECONFIG'):
        env, named = seg_env, 'KUBECONFIG'
    else:
        return seg_env, None
    paths = _kubeconfig_paths(env)
    shared = _kubeconfig_paths({})
    home = os.environ.get('HOME')
    if home:
        shared.append(os.path.join(home, '.kube', 'config'))
    shared = {os.path.realpath(p) for p in shared}
    if not paths or any(not os.path.isabs(p) or '$' in p
                        or os.path.realpath(p) in shared for p in paths):
        return env, None
    return env, named


def _kube_target(argv, seg_env, context_flags, named=None):
    """(explicit_value, explicit_desc, ambient_value, ambient_desc) for a
    kubeconfig-based tool. The desc names the resolved context and, when an
    explicit `-n`/`--namespace` is present, the namespace the mutation lands in
    — so the deny/ask prompt always displays where it goes (issue #10).
    `named` is kube_env's: the current-context of a file the command names is
    explicit, not ambient."""
    ns = first_flag_value(argv, ('-n', '--namespace'))
    ns_suffix = ("; namespace '%s'" % ns) if ns else ''
    ctx = first_flag_value(argv, context_flags)
    if ctx:
        return (ctx, "kube-context '%s' (from %s%s)"
                % (ctx, context_flags[0], ns_suffix), None, '')
    ambient = kube_current_context(seg_env)
    if named and ambient is not None:
        return (ambient, "kube-context '%s' (current-context of %s '%s'%s)"
                % (ambient, named, seg_env['KUBECONFIG'], ns_suffix), None, '')
    if ambient is not None:
        desc = "the ambient kube-context (currently '%s'%s)" % (ambient, ns_suffix)
    else:
        desc = ('the ambient kube-context (unresolvable at hook time%s)'
                % ns_suffix)
    return None, '', ambient, desc


def eval_kubectl(argv, seg_env, ctx):
    seg_env, named = kube_env(argv, seg_env)
    words = words_of(argv, KUBE_VALUE_FLAGS)
    action = action_of(argv, words)
    verb = words[0] if words else None
    if verb is None:
        return []
    if verb == 'config':
        sub = words[1] if len(words) > 1 else None
        if sub in KUBECTL_CONFIG_READONLY:
            return []
        # `config set current-context <ctx>` is `use-context` by another name.
        is_set_current = (sub == 'set' and len(words) > 2
                          and words[2] == 'current-context')
        if sub == 'use-context' or is_set_current:
            name_idx = 3 if is_set_current else 2
            name = words[name_idx] if len(words) > name_idx else None
            if name and classify_kube(name, seg_env) == 'prod':
                return [deny_prod(action, "kube-context '%s'" % name)]
            return [deny_switch(action, 'the shared kubeconfig current-context',
                                'kubectl --context <ctx>')]
        # set/set-context/delete-context/rename-context/unset/...: mutations
        # of the shared kubeconfig itself (but not of which context is
        # current), with no per-command pin alternative.
        return [ask_switch(action, 'the shared kubeconfig')]
    if verb in KUBECTL_READONLY:
        return []
    if verb == 'rollout' and len(words) > 1 and words[1] in ('status', 'history'):
        return []
    # oc (OpenShift) shares this evaluator; its extra shared-state verbs:
    if verb == 'login':
        # `oc login <server>` writes credentials and a context into the
        # shared kubeconfig (kubectl has no such verb, so no collision).
        return [ask_switch(action, 'the shared kubeconfig (login writes a new context)')]
    if verb == 'project':
        name = words[1] if len(words) > 1 else None
        if name is None:
            return []  # bare `oc project` only prints the current project
        return [ask_switch(action, 'the shared kubeconfig (current project of the context)')]
    explicit, edesc, ambient, adesc = _kube_target(argv, seg_env, ('--context',), named)
    f = policy(action, explicit, edesc, ambient, adesc, 'kubectl --context <ctx>',
               classify_fn=lambda v: classify_kube(v, seg_env))
    return [f] if f else []


def eval_helm(argv, seg_env, ctx):
    seg_env, named = kube_env(argv, seg_env)
    words = words_of(argv, KUBE_VALUE_FLAGS)
    action = action_of(argv, words)
    verb = words[0] if words else None
    if verb is None:
        return []
    if verb == 'push':
        # helm push CHART REMOTE — the remote registry ref is the target.
        remote = words[-1] if len(words) >= 3 else None
        cls = classify(remote)
        if cls == 'prod':
            return [deny_prod(action, "registry '%s'" % remote, (remote,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "registry '%s'" % (remote or '<unresolved>'))]
    if verb in HELM_LOCAL_OR_READONLY:
        return []
    if verb in HELM_DRY_RUN_VERBS and helm_dry_run(argv):
        return []
    explicit, edesc, ambient, adesc = _kube_target(argv, seg_env, ('--kube-context',), named)
    f = policy(action, explicit, edesc, ambient, adesc, 'helm --kube-context <ctx>',
               classify_fn=lambda v: classify_kube(v, seg_env))
    return [f] if f else []


def eval_flux(argv, seg_env, ctx):
    seg_env, named = kube_env(argv, seg_env)
    words = words_of(argv, KUBE_VALUE_FLAGS)
    action = action_of(argv, words)
    verb = words[0] if words else None
    if verb is None or verb in FLUX_READONLY:
        return []
    explicit, edesc, ambient, adesc = _kube_target(argv, seg_env, ('--context',), named)
    f = policy(action, explicit, edesc, ambient, adesc, 'flux --context <ctx>',
               classify_fn=lambda v: classify_kube(v, seg_env))
    return [f] if f else []


def eval_kubectx(argv, seg_env, ctx):
    # A lone `-` is the "previous context" operand, not a flag.
    args = [a for a in argv[1:] if a == '-' or not a.startswith('-')]
    flags = [a for a in argv[1:] if a != '-' and a.startswith('-')]
    if '-d' in flags:
        return [ask_switch('kubectx -d', 'the shared kubeconfig')]
    if not args or '-c' in flags or '--current' in flags:
        return []
    name = args[0]
    if name == '-':
        return [deny_switch('kubectx -', 'the shared kubeconfig current-context',
                            'kubectl --context <ctx>')]
    if classify_kube(name, seg_env) == 'prod':
        return [deny_prod('kubectx %s' % name, "kube-context '%s'" % name)]
    return [deny_switch('kubectx %s' % name, 'the shared kubeconfig current-context',
                        'kubectl --context <ctx>')]


def eval_kubens(argv, seg_env, ctx):
    args = [a for a in argv[1:] if not a.startswith('-')]
    flags = [a for a in argv[1:] if a.startswith('-')]
    if not args or '-c' in flags or '--current' in flags:
        return []
    return [ask_switch('kubens %s' % args[0],
                       "the shared kubeconfig (default namespace of the current context)")]


def eval_gcloud(argv, seg_env, ctx):
    words = words_of(argv, ('--project', '--zone', '--region', '--account',
                            '--configuration', '--impersonate-service-account'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    # Special cases first: commands that mutate shared local state.
    if 'get-credentials' in lw:
        return [ask_switch(action, 'the shared kubeconfig (writes a new context)')]
    if words[:2] == ['config', 'set'] or words[:2] == ['config', 'unset']:
        value = words[3] if len(words) > 3 else None
        if value and classify(value) == 'prod':
            return [deny_prod(action, "gcloud config value '%s'" % value)]
        return [deny_switch(action, 'the shared active gcloud configuration',
                            'the matching per-command flag (gcloud --project '
                            '<id> / --zone / --region / --account)')]
    if words[:2] == ['config', 'configurations']:
        if len(words) > 2 and words[2] in ('list', 'describe'):
            return []
        # activate repoints the active configuration; create activates the
        # new one by default; delete/rename mutate which configs exist.
        return [deny_switch(action, 'the shared active gcloud configuration',
                            'the matching per-command flag (gcloud --project '
                            '<id> / --zone / --region / --account)')]
    if words[:1] == ['auth'] and len(words) > 1 and words[1] not in ('list', 'print-access-token', 'print-identity-token'):
        return [ask_switch(action, 'the shared gcloud credentials')]
    kind, _ = _scan_verb(lw, mutating_prefixes=GCLOUD_MUTATING_PREFIXES,
                         readonly_exact=GCLOUD_READONLY,
                         readonly_prefixes=GCLOUD_READONLY_PREFIXES)
    if kind == 'readonly':
        return []
    # Mutating or unknown (unknown => mutating). Resolve the project.
    flags = flag_values(argv, ('--project', '--zone', '--region', '--account'))
    env_proj = seg_env.get('CLOUDSDK_CORE_PROJECT') or os.environ.get('CLOUDSDK_CORE_PROJECT')
    if flags or env_proj:
        # Explicit pin: classify every provided locator; prod anywhere wins.
        values = list(flags.values()) + ([env_proj] if env_proj else [])
        descs = ', '.join("'%s'" % v for v in values)
        classes = [classify(v) for v in values]
        if 'prod' in classes:
            return [deny_prod(action, 'the gcloud project/locator %s' % descs,
                              tuple(values))]
        if 'nonprod' in classes:
            return []
        return [ask_unknown(action, 'the gcloud project/locator %s' % descs)]
    ambient = gcloud_active_project()
    if ambient is not None and classify(ambient) == 'prod':
        return [deny_prod(action, "the active gcloud config project '%s' (ambient)" % ambient)]
    desc = ("the ambient gcloud active configuration (project '%s')" % ambient
            if ambient else 'the ambient gcloud active configuration (unresolvable at hook time)')
    return [deny_ambient(action, desc, 'gcloud --project <id>')]


def ambient_aws_default_profile_decision(action, seg_env, pin,
                                         generic_desc, named_desc):
    """Escalate the ambient ~/.aws/config [default] profile to a decision: a
    prod signal in any resolved field denies; otherwise a naming (or generic)
    ambient ask. Shared by eval_aws and eval_eksctl, which both reach AWS
    through the same default-profile chain. Additive-only: content moves the
    call unknown -> deny, never unknown -> defer.

    named_desc is a %-format template taking the most-identifying resolved
    field; generic_desc is used when nothing echoable resolved."""
    resolved = aws_default_profile(seg_env)
    if resolved is not None:
        named, extra = resolved
        for v in named:
            if classify(v) == 'prod':
                return deny_prod(action,
                                 "the default aws profile (%s) (ambient)" % v)
        for v in extra:
            if classify(v) == 'prod':
                return deny_prod(action, 'the default aws profile (ambient)')
        if named:
            return deny_ambient(action, named_desc % named[0], pin)
    return deny_ambient(action, generic_desc, pin)


def eval_aws(argv, seg_env, ctx):
    words = words_of(argv, ('--profile', '--region', '--output', '--query'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    if lw[:1] == ['configure']:
        return [ask_switch(action, 'the shared aws config/credentials files')]
    if 'update-kubeconfig' in lw:
        return [ask_switch(action, 'the shared kubeconfig (writes a new context)')]
    kind, _ = _scan_verb(lw, mutating_exact=AWS_MUTATING,
                         mutating_prefixes=AWS_MUTATING_PREFIXES,
                         readonly_exact=AWS_READONLY,
                         readonly_prefixes=AWS_READONLY_PREFIXES)
    if kind == 'readonly':
        return []
    profile = (first_flag_value(argv, ('--profile',))
               or seg_env.get('AWS_PROFILE') or os.environ.get('AWS_PROFILE')
               or seg_env.get('AWS_DEFAULT_PROFILE') or os.environ.get('AWS_DEFAULT_PROFILE'))
    region = first_flag_value(argv, ('--region',))
    if profile:
        desc = "aws profile '%s'" % profile
        targets = (profile,)
        cls = classify(profile)
        if cls == 'unknown' and region:
            cls = classify(region)
            desc = "aws profile '%s' / region '%s'" % (profile, region)
            targets = (profile, region)
        if cls == 'prod':
            return [deny_prod(action, desc, targets)]
        if cls == 'nonprod':
            return []
        # Name (and region) told us nothing. Resolve where `[profile NAME]`
        # in ~/.aws/config actually reaches — a prod sso_start_url/role_arn/...
        # denies. Additive: this only escalates unknown -> deny; a
        # nonprod/unknown/unresolvable profile keeps the by-name ask below.
        named_prod = aws_named_profile_prod(profile, seg_env)
        if named_prod:
            return [deny_prod(action, named_prod, (profile,))]
        return [ask_unknown(action, desc)]
    # No explicit profile pinned: the target is the `[default]` profile, whose
    # sso_start_url / role_arn / sso_session in ~/.aws/config name the account
    # it reaches. A prod default profile denies; anything else still asks
    # (ambient), now naming what resolved. Purely additive over the prior
    # always-ask — a missing/unreadable config resolves nothing.
    pin = 'aws --profile <name> (or AWS_PROFILE=<name>)'
    return [ambient_aws_default_profile_decision(
        action, seg_env, pin,
        'the ambient default aws profile',
        "the ambient default aws profile (%s)")]


def eval_az(argv, seg_env, ctx):
    words = words_of(argv, ('--subscription', '--resource-group', '-g',
                            '--name', '-n', '--output', '-o', '--query'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    if lw[:2] == ['account', 'set']:
        sub = first_flag_value(argv, ('--subscription', '-s'))
        if sub and classify(sub) == 'prod':
            return [deny_prod(action, "azure subscription '%s'" % sub)]
        return [deny_switch(action, 'the shared active azure subscription',
                            'az --subscription <id>')]
    if lw[:1] == ['login'] or lw[:1] == ['logout'] or lw[:2] == ['account', 'clear']:
        return [ask_switch(action, 'the shared azure credentials')]
    kind, _ = _scan_verb(lw, mutating_exact=AZ_MUTATING,
                         readonly_exact=AZ_READONLY,
                         readonly_prefixes=AZ_READONLY_PREFIXES)
    if kind == 'readonly':
        return []
    sub = first_flag_value(argv, ('--subscription', '-s'))
    if sub:
        cls = classify(sub)
        if cls == 'prod':
            return [deny_prod(action, "azure subscription '%s'" % sub, (sub,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "azure subscription '%s'" % sub)]
    ambient = az_default_subscription()
    if ambient is not None and classify(ambient) == 'prod':
        return [deny_prod(action, "the active azure subscription '%s' (ambient)" % ambient)]
    desc = ("the ambient azure subscription (currently '%s')" % ambient
            if ambient else 'the ambient azure subscription (unresolvable at hook time)')
    return [deny_ambient(action, desc, 'az --subscription <id>')]


def eval_terraform(argv, seg_env, ctx):
    words = words_of(argv, ('-chdir',))
    action = action_of(argv, words)
    verb = words[0].lower() if words else None
    if verb is None:
        return []
    if verb == 'workspace':
        sub = words[1] if len(words) > 1 else None
        if sub in ('list', 'show'):
            return []
        name = words[2] if len(words) > 2 else None
        if name and classify(name) == 'prod':
            return [deny_prod(action, "terraform workspace '%s'" % name)]
        return [ask_switch(action, "the directory's selected terraform workspace")]
    if verb == 'state':
        sub = words[1] if len(words) > 1 else None
        if sub in ('list', 'show', 'pull'):
            return []
        # state rm/mv/push/replace-provider rewrite the backend state.
    elif verb == 'login':
        return [ask_switch(action, 'the shared terraform credentials')]
    elif verb in TF_READONLY:
        return []
    # apply/destroy/import/taint/refresh/state-rewrite/unknown: mutating.
    # The backend state location is the real target — a prod bucket/TFC
    # workspace denies regardless of the (weak-proxy) workspace name. Purely
    # additive: it only escalates to deny, never silences an ask.
    cwd = ctx.get('cwd')
    ws = seg_env.get('TF_WORKSPACE') or os.environ.get('TF_WORKSPACE')
    if ws:
        cls = classify(ws)
        if cls == 'prod':
            return [deny_prod(action, "terraform workspace '%s' (TF_WORKSPACE)" % ws,
                              (ws,))]
        backend = terraform_backend_prod(cwd)
        if backend:
            return [deny_prod(action, backend)]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "terraform workspace '%s' (TF_WORKSPACE)" % ws)]
    ambient = terraform_workspace(cwd)
    if ambient is not None and classify(ambient) == 'prod':
        return [deny_prod(action, "the selected terraform workspace '%s'" % ambient)]
    backend = terraform_backend_prod(cwd)
    if backend:
        return [deny_prod(action, backend)]
    desc = ("the selected terraform workspace ('%s') and its backend" % ambient
            if ambient else 'an unresolved terraform workspace/backend')
    return [deny_ambient(action, desc, 'TF_WORKSPACE=<workspace> terraform ...')]


# Docker context names that mean "the local daemon" — mutating the local
# daemon is a workstation concern, not a prod concern, so they defer.
DOCKER_LOCAL_CONTEXTS = frozenset({
    'default', 'desktop-linux', 'docker-desktop', 'colima', 'orbstack',
    'rancher-desktop',
})


def eval_docker(argv, seg_env, ctx):
    words = words_of(argv, ('--context', '-H', '--host', '--connection'))
    # The standalone docker-compose binary is `docker compose` without the
    # `docker` prefix; normalize so both spell the same word sequence.
    if os.path.basename(argv[0]) == 'docker-compose':
        words = ['compose'] + words
    action = action_of(argv, words)
    verb = words[0].lower() if words else None
    if verb is None:
        return []
    if verb == 'context':
        sub = words[1] if len(words) > 1 else None
        if sub == 'use':
            name = words[2] if len(words) > 2 else None
            if name and classify(name) == 'prod':
                return [deny_prod(action, "docker context '%s'" % name)]
            return [deny_switch(action, 'the shared docker context',
                                'docker --context <ctx>')]
        return []  # ls/show/inspect/create/rm: no daemon mutation
    if verb == 'push':
        ref = words[1] if len(words) > 1 else None
        cls = classify(ref)
        if cls == 'prod':
            return [deny_prod(action, "image ref '%s'" % ref, (ref,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "image ref '%s'" % (ref or '<unresolved>'))]
    if verb == 'compose':
        sub = words[1] if len(words) > 1 else None
        if sub in ('config', 'ps', 'ls', 'logs', 'images', 'version',
                   'events', 'top', 'port'):
            return []
        if sub == 'push' or (sub == 'build' and '--push' in argv):
            # The registry lives in the compose file's image: keys, which the
            # hook does not parse — unresolvable target, so fail closed.
            return [ask_unknown(action,
                                'images defined in the compose file '
                                '(registry unresolvable at hook time)')]
        if sub == 'build':
            return []  # local build
        # up/down/rm/stop/kill/exec/run/...: daemon mutations — fall through
        # to the context resolution below.
    elif verb in ('build', 'buildx', 'bake'):
        if '--push' in argv:
            # Classify EVERY -t/--tag: one prod tag among several must deny
            # even when the first tag is a dev registry.
            tags = all_flag_values(argv, ('-t', '--tag'))
            classes = [classify(t) for t in tags]
            if 'prod' in classes:
                bad = tags[classes.index('prod')]
                return [deny_prod(action, "image tag '%s'" % bad, (bad,))]
            if tags and all(c == 'nonprod' for c in classes):
                return []
            unknowns = [t for t, c in zip(tags, classes) if c == 'unknown']
            return [ask_unknown(action, "pushed image tag(s) %s" %
                                (', '.join("'%s'" % t for t in unknowns)
                                 or '<unresolved>'))]
        return []  # local build
    if verb in DOCKER_READONLY:
        return []
    if verb in ('image', 'volume', 'network', 'system', 'container') and \
            len(words) > 1 and words[1] in ('ls', 'list', 'inspect', 'df', 'events', 'logs'):
        return []
    # Mutating daemon verb (rm/rmi/prune/run/exec/stop/kill/...): where?
    # `--connection` is podman's remote-target flag (shares this evaluator);
    # docker has no such flag, so including it is inert there.
    explicit = first_flag_value(argv, ('--context', '--connection')) \
        or seg_env.get('DOCKER_HOST') or os.environ.get('DOCKER_HOST') \
        or seg_env.get('CONTAINER_HOST') or os.environ.get('CONTAINER_HOST')
    if explicit:
        cls = classify(explicit)
        if cls == 'prod':
            return [deny_prod(action, "docker context/host '%s'" % explicit,
                              (explicit,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "docker context/host '%s'" % explicit)]
    ambient = docker_current_context()
    if ambient is None or ambient in DOCKER_LOCAL_CONTEXTS:
        return []  # local daemon: a workstation concern, not a prod one
    cls = classify(ambient)
    if cls == 'prod':
        return [deny_prod(action, "the ambient docker context '%s'" % ambient)]
    if cls == 'nonprod':
        return []
    return [deny_ambient(action, "the ambient docker context ('%s')" % ambient,
                        'docker --context <ctx>')]


def eval_gh(argv, seg_env, ctx):
    """gh deviates from the ambient rule deliberately: its implied target —
    the cwd repo's origin remote — is pinned by the worktree, not shared
    clobberable state, and prompting on every `gh pr create` would be pure
    noise. So gh gets denylist-only treatment: a mutating gh command whose
    resolved repo matches a prod pattern is denied; everything else defers.

    Mutating verbs are tiered (issue #18): collaboration metadata (`gh issue
    create`, `gh pr comment`, label ops) has no path to an outage — reversible,
    never touches code/CI/releases/infra — so it defers even against a prod
    repo, buying no safety from a deny. Only the strict tier (`pr merge`, `repo
    delete`, releases, secrets, workflows, `api` writes) prod-classifies. The
    opt-in `gh_strict` knob folds the collaboration tier back into strict for
    issue-ops shops that wire comments to deploys."""
    words = words_of(argv, ('-R', '--repo', '-t', '--title', '-b', '--body',
                            '-F', '--body-file', '-m', '--method', '-f', '-H'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    resource = lw[0] if lw else None
    if resource is None or resource in GH_READONLY:
        return []
    if resource == 'api':
        method = (first_flag_value(argv, ('-X', '--method')) or 'GET').upper()
        if method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
            return []
        # `api` can hit any endpoint, so a write is always prod-classified.
    else:
        if not any(w in GH_MUTATING_VERBS for w in lw):
            return []
        # Tier by the (resource, verb) pair — gh's grammar puts the verb at
        # words[1] deterministically, so an unknown pair falls through to the
        # strict tier (the secure default).
        verb = lw[1] if len(lw) > 1 else None
        collab = verb in GH_COLLAB_VERBS.get(resource, frozenset())
        if collab and not gh_strict_enabled(seg_env):
            return []
    candidates = [first_flag_value(argv, ('-R', '--repo'))
                  or seg_env.get('GH_REPO') or os.environ.get('GH_REPO')
                  or git_remote_url(ctx.get('cwd'))]
    if resource == 'repo' and len(words) > 2:
        candidates.append(words[2])  # `gh repo delete OWNER/REPO` is positional
    for repo in candidates:
        if repo and classify(repo) == 'prod':
            return [deny_prod(action, "repository '%s'" % repo, (repo,))]
    return []


# ssh flags that consume the following token as their value, so it is never
# mistaken for the destination host. Boolean flags (-v, -N, -t, -4, ...) take
# no value and are simply skipped. All are single-dash (ssh has no --long form).
SSH_VALUE_FLAGS = frozenset({
    '-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J', '-L', '-l', '-m',
    '-O', '-o', '-p', '-Q', '-R', '-S', '-W', '-w',
})


def _ssh_host(dest):
    """Bare hostname from an ssh destination: strip a `ssh://` scheme and any
    path, a `user@` prefix, and a trailing `:port`. Bracketed IPv6 literals
    (`[::1]:22`) keep their brackets so they still match the loopback pattern;
    an unbracketed IPv6 literal is left whole (it has several colons, so the
    port strip below leaves it untouched)."""
    if not dest:
        return None
    d = dest
    if d.startswith('ssh://'):
        d = d[len('ssh://'):].split('/', 1)[0]
    if '@' in d:
        d = d.rsplit('@', 1)[1]
    if d.startswith('['):
        end = d.find(']')
        if end != -1:
            d = d[:end + 1]  # [::1]:22 -> [::1]
    elif d.count(':') == 1:
        d = d.split(':', 1)[0]  # host:port -> host
    return d or None


def eval_ssh(argv, seg_env, ctx):
    """ssh gets denylist-only treatment like gh: the destination host is
    pinned on the command line, not clobber-prone ambient state, so only the
    prod-blast-radius model applies. Any ssh into a prod host is treated as
    mutating — an interactive prod shell is the blast radius, and a read-only
    remote command can't be told from a destructive one — so a prod
    destination (or `-J` jump host) is denied and everything else defers."""
    hosts = []
    dest = None
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in SSH_VALUE_FLAGS:
            if tok == '-J' and i + 1 < len(argv):
                # `-J [user@]host[:port][,...]` — each hop is a host we transit.
                hosts += [_ssh_host(p) for p in argv[i + 1].split(',')]
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        dest = tok  # first bare operand is the destination; the rest is the
        break       # remote command, whose flags must not be reparsed as ssh's
    if dest is not None:
        hosts.append(_ssh_host(dest))
    action = 'ssh %s' % dest if dest else 'ssh'
    for h in hosts:
        if h and classify(h) == 'prod':
            return [deny_prod(action, "host '%s'" % h, (h,))]
    return []


def eval_argocd(argv, seg_env, ctx):
    words = words_of(argv, ('--server', '--grpc-web-root-path', '--project'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    if lw[:1] == ['login']:
        return [ask_switch(action, 'the shared argocd CLI context')]
    if lw[:1] == ['context']:
        name = words[1] if len(words) > 1 else None
        if not name:
            return []
        if classify(name) == 'prod':
            return [deny_prod(action, "argocd context '%s'" % name)]
        return [ask_switch(action, 'the shared argocd CLI context')]
    kind, _ = _scan_verb(lw, mutating_exact=ARGOCD_MUTATING,
                         readonly_exact=ARGOCD_READONLY)
    if kind == 'readonly':
        return []
    server = first_flag_value(argv, ('--server',))
    if server:
        cls = classify(server)
        if cls == 'prod':
            return [deny_prod(action, "argocd server '%s'" % server, (server,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "argocd server '%s'" % server)]
    ambient = argocd_current_context()
    if ambient is not None and classify(ambient) == 'prod':
        return [deny_prod(action, "the ambient argocd context '%s'" % ambient)]
    desc = ("the ambient argocd context ('%s')" % ambient
            if ambient else 'the ambient argocd context (unresolvable at hook time)')
    return [deny_ambient(action, desc, 'argocd --server <host>')]


def eval_eksctl(argv, seg_env, ctx):
    words = words_of(argv, ('--cluster', '--name', '--region', '--profile'))
    action = action_of(argv, words)
    verb = words[0].lower() if words else None
    if verb is None or verb in EKSCTL_READONLY:
        return []
    if verb == 'utils' and len(words) > 1 and words[1] == 'write-kubeconfig':
        return [ask_switch(action, 'the shared kubeconfig (writes a new context)')]
    flags = flag_values(argv, ('--cluster', '--name', '--region', '--profile'))
    profile = (seg_env.get('AWS_PROFILE') or os.environ.get('AWS_PROFILE')
               or seg_env.get('AWS_DEFAULT_PROFILE')
               or os.environ.get('AWS_DEFAULT_PROFILE'))
    values = list(flags.values()) + ([profile] if profile else [])
    if values:
        descs = ', '.join("'%s'" % v for v in values)
        classes = [classify(v) for v in values]
        if 'prod' in classes:
            return [deny_prod(action, 'the eks cluster/profile %s' % descs,
                              tuple(values))]
        if 'nonprod' in classes:
            return []
        return [ask_unknown(action, 'the eks cluster/profile %s' % descs)]
    # Nothing pinned (no flags, no AWS_PROFILE/AWS_DEFAULT_PROFILE): eksctl
    # reaches AWS through the ~/.aws/config [default] profile, so resolve it
    # like eval_aws does -> a prod default profile denies, else ambient ask.
    return [ambient_aws_default_profile_decision(
        action, seg_env, 'eksctl --cluster <name> --profile <name>',
        'the ambient aws profile/region',
        'the ambient aws profile/region (default profile %s)')]


def eval_doctl(argv, seg_env, ctx):
    words = words_of(argv, ('--context', '--region', '--output'))
    action = action_of(argv, words)
    lw = [w.lower() for w in words]
    if 'kubeconfig' in lw and 'save' in lw:
        return [ask_switch(action, 'the shared kubeconfig (writes a new context)')]
    kind, _ = _scan_verb(lw, mutating_exact=DOCTL_MUTATING,
                         readonly_exact=DOCTL_READONLY)
    if kind == 'readonly':
        return []
    ctx_name = first_flag_value(argv, ('--context',))
    if ctx_name:
        cls = classify(ctx_name)
        if cls == 'prod':
            return [deny_prod(action, "doctl context '%s'" % ctx_name, (ctx_name,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "doctl context '%s'" % ctx_name)]
    return [deny_ambient(action, 'the ambient doctl auth context',
                        'doctl --context <name>')]


# pulumi verbs that only read or act locally — everything else (up/update,
# destroy, refresh, import, cancel, watch, state ..., unknown) is mutating.
PULUMI_READONLY = frozenset({
    'preview', 'about', 'version', 'whoami', 'logs', 'console', 'plugin',
    'convert', 'install', 'schema', 'help', 'completion',
})
# pulumi `stack` subcommands that only read.
PULUMI_STACK_READONLY = frozenset({'ls', 'output', 'export', 'history', 'graph'})
# Value-taking flags, so a value placed before the verb isn't read as one.
PULUMI_VALUE_FLAGS = (
    '--stack', '-s', '--cwd', '-C', '--color', '--tracing', '--profiling',
    '--config-file', '--policy-pack', '--secrets-provider', '-m', '--message',
)


def _pulumi_decide(action, explicit, seg_env, ctx):
    """Classify an explicit pulumi stack (flag or positional); no stack pinned
    -> resolve the per-project selected stack from disk. A prod selection denies
    (ambient); nonprod/unknown/unresolved keep the ambient ask — the selection
    is clobber-prone shared state, so only prod escalates (additive; see the
    pulumi-ambient-stack plan doc)."""
    if explicit is not None:
        cls = classify(explicit)
        if cls == 'prod':
            return [deny_prod(action, "pulumi stack '%s'" % explicit, (explicit,))]
        if cls == 'nonprod':
            return []
        return [ask_unknown(action, "pulumi stack '%s'" % explicit)]
    ambient = pulumi_selected_stack(seg_env, ctx.get('cwd'))
    if ambient is not None and classify(ambient) == 'prod':
        return [deny_prod(action, "the selected pulumi stack '%s' (ambient)" % ambient)]
    desc = ("the ambient selected pulumi stack (currently '%s')" % ambient
            if ambient else 'the ambient selected pulumi stack (unresolved at hook time)')
    return [deny_ambient(action, desc, 'pulumi --stack <name>')]


def eval_pulumi(argv, seg_env, ctx):
    words = words_of(argv, PULUMI_VALUE_FLAGS)
    action = action_of(argv, words)
    verb = words[0].lower() if words else None
    if verb is None or verb in PULUMI_READONLY:
        return []
    if verb in ('login', 'logout'):
        return [ask_switch(action, 'the shared pulumi credentials/backend')]
    if verb == 'stack':
        sub = words[1].lower() if len(words) > 1 else None
        if sub is None or sub in PULUMI_STACK_READONLY:
            return []
        name = words[2] if len(words) > 2 else first_flag_value(argv, ('--stack', '-s'))
        if sub in ('select', 'unselect'):
            if name and classify(name) == 'prod':
                return [deny_prod(action, "pulumi stack '%s'" % name)]
            return [ask_switch(action, 'the selected pulumi stack')]
        # init/rm/rename/tag/import/change-secrets-provider: mutate the stack.
        return _pulumi_decide(action, name, seg_env, ctx)
    if verb == 'config':
        sub = words[1].lower() if len(words) > 1 else None
        if sub is None or sub == 'get':
            return []
        # set/rm/set-all/rm-all/cp/refresh: mutate the selected stack's config.
    return _pulumi_decide(action, first_flag_value(argv, ('--stack', '-s')),
                          seg_env, ctx)


# ansible ad-hoc modules that only read remote state (no change).
ANSIBLE_READONLY_MODULES = frozenset({'ping', 'setup', 'debug', 'gather_facts'})
# Inspection flags that make even ansible-playbook read-only (never connect).
ANSIBLE_READONLY_FLAGS = ('--syntax-check', '--list-hosts', '--list-tasks',
                          '--list-tags')
# Value-taking flags, so their values aren't mistaken for the host pattern.
ANSIBLE_VALUE_FLAGS = frozenset({
    '-i', '--inventory', '--inventory-file', '-l', '--limit',
    '-m', '--module-name', '-a', '--args', '-e', '--extra-vars',
    '-u', '--user', '--become-user', '--become-method',
    '-c', '--connection', '-T', '--timeout', '-f', '--forks',
    '-M', '--module-path', '-t', '--tree', '--start-at-task',
    '--tags', '--skip-tags', '--vault-id', '--vault-password-file',
    '--private-key', '--key-file', '--ssh-common-args', '--ssh-extra-args',
    '--scp-extra-args', '--sftp-extra-args', '-P', '--poll', '-B', '--background',
})


def _ansible_pattern(argv):
    """First positional token of an ad-hoc `ansible` command — the host
    pattern — skipping flags and their values."""
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in ANSIBLE_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        return tok
    return None


def _ini_inventory(path):
    """`inventory = <value>` under `[defaults]` in an ansible.cfg (INI). None
    if absent/unreadable — fail OPEN."""
    try:
        with _open_text(path) as f:
            section = None
            for line in f:
                s = line.strip()
                if s.startswith('[') and s.endswith(']'):
                    section = s[1:-1].strip().lower()
                    continue
                if section == 'defaults':
                    m = re.match(r'inventory\s*=\s*(.+?)\s*(?:[;#].*)?$', s)
                    if m:
                        return m.group(1).strip() or None
    except OSError:
        return None
    return None


def ansible_ambient_inventory(seg_env, cwd):
    """The inventory ansible would use with no `-i`: ANSIBLE_INVENTORY, then
    the `[defaults] inventory` of ANSIBLE_CONFIG / ./ansible.cfg. None if
    unresolved (the default /etc/ansible/hosts is unnamed — nothing to
    classify)."""
    inv = seg_env.get('ANSIBLE_INVENTORY') or os.environ.get('ANSIBLE_INVENTORY')
    if inv:
        return inv
    cfg = seg_env.get('ANSIBLE_CONFIG') or os.environ.get('ANSIBLE_CONFIG')
    paths = ([cfg] if cfg else []) + [os.path.join(cwd or '.', 'ansible.cfg')]
    for p in paths:
        val = _ini_inventory(p)
        if val:
            return val
    return None


def eval_ansible(argv, seg_env, ctx):
    """ansible / ansible-playbook target the *inventory* (which hosts a play
    runs against). The inventory is authoritative for classification; the host
    pattern and `--limit` can only escalate a decision to deny, never force an
    ask when the inventory itself resolves nonprod."""
    adhoc = os.path.basename(argv[0]) == 'ansible'
    if any(f in argv for f in ANSIBLE_READONLY_FLAGS):
        return []  # --syntax-check/--list-* never connect or change anything
    if adhoc:
        module = first_flag_value(argv, ('-m', '--module-name'))
        if module and module.split('.')[-1] in ANSIBLE_READONLY_MODULES:
            return []  # ping/setup/debug: read-only even against prod
    invs = all_flag_values(argv, ('-i', '--inventory', '--inventory-file'))
    limits = all_flag_values(argv, ('-l', '--limit'))
    pattern = _ansible_pattern(argv) if adhoc else None
    escalators = list(limits) + ([pattern] if pattern else [])
    action = ('ansible %s' % pattern if adhoc and pattern
              else os.path.basename(argv[0]))
    for t in invs + escalators:
        if classify(t) == 'prod':
            return [deny_prod(action, "the ansible target '%s'" % t, (t,))]
    if invs:
        for v in invs:
            if classify(v) == 'unknown':
                return [ask_unknown(action, "the ansible inventory '%s'" % v)]
        return []  # every -i inventory classifies nonprod
    ambient = ansible_ambient_inventory(seg_env, ctx.get('cwd'))
    if ambient is not None:
        cls = classify(ambient)
        if cls == 'prod':
            return [deny_prod(action, "the ambient ansible inventory '%s'" % ambient)]
        if cls == 'nonprod':
            return []
    return [deny_ambient(action, 'the ambient ansible inventory '
                        '(ANSIBLE_INVENTORY / ansible.cfg / /etc/ansible/hosts)',
                        '-i <inventory>')]


def eval_kustomize(argv, seg_env, ctx):
    # kustomize only renders/edits local files; the cluster mutation happens
    # in whatever kubectl/helm it pipes into, which gets its own segment.
    return []


EVALUATORS = {
    'kubectl': eval_kubectl,
    'oc': eval_kubectl,            # OpenShift CLI: kubectl's verb/flag model
    'helm': eval_helm,
    'flux': eval_flux,
    'kubectx': eval_kubectx,
    'kubens': eval_kubens,
    'gcloud': eval_gcloud,
    'aws': eval_aws,
    'az': eval_az,
    'terraform': eval_terraform,
    'tofu': eval_terraform,
    'docker': eval_docker,
    'podman': eval_docker,         # daemonless but shares docker's CLI shape
    'nerdctl': eval_docker,
    'docker-compose': eval_docker,  # standalone compose v1 binary
    'gh': eval_gh,
    'ssh': eval_ssh,
    'argocd': eval_argocd,
    'eksctl': eval_eksctl,
    'doctl': eval_doctl,
    'pulumi': eval_pulumi,
    'ansible': eval_ansible,
    'ansible-playbook': eval_ansible,
    'kustomize': eval_kustomize,
}
COVERED_TOOLS = frozenset(EVALUATORS)


# ---------------------------------------------------------------------------
# Segment evaluation and main
# ---------------------------------------------------------------------------

# A help flag makes the CLI print usage and exit — no config is read, no target
# is contacted, nothing mutates — so a mutating verb's help page is not a
# mutating command. Terraform spells its long form `-help`.
HELP_LONG_FLAGS = frozenset({'--help', '-help'})
# Tools where `--help` is NOT a help flag. OpenSSH has no long options: `ssh
# host --help` runs `--help` on the remote, so the connection to the target
# still happens and must still be judged.
NO_HELP_FLAG = frozenset({'ssh'})
# Tools where `-h` is not help: on docker/podman/nerdctl it is `--hostname`,
# so `docker run -h box image` is an ordinary mutating run.
NO_SHORT_HELP = frozenset({'docker', 'podman', 'nerdctl', 'docker-compose'})
# A version flag prints the CLI's own version and exits. Unlike a help flag it
# only counts as the *sole* argument: elsewhere `--version` takes a value on a
# mutating subcommand (`helm install … --version 2.0.0`, `eksctl create cluster
# --version 1.29`, `flux install --version=v2.0.0`). With nothing else in the
# command there is no target token at all, so nothing is left to classify —
# which is why this needs no per-tool exclusion, not even ssh.
VERSION_FLAGS = frozenset({'--version', '-version', '-V', '-v'})


def is_help_invocation(tool, argv):
    """True when this segment only asks the CLI for its usage text."""
    if tool in NO_HELP_FLAG:
        return False
    args = argv[1:]
    if HELP_LONG_FLAGS.intersection(args):
        return True
    if tool not in NO_SHORT_HELP and '-h' in args:
        return True
    return args[0] == 'help'


def _runs_in_one_shell(raw):
    """True when nothing in `raw` can run outside the invoking shell: no
    parenthesis, backtick or `<`, and no `|` or `&` that is not half of `||`
    or `&&`. Those start a subshell, a pipeline stage, a background job, a
    substitution or a heredoc, whose assignments die with it -- and `tokenize`
    hoists substitution and heredoc bodies into plain segments, so the segment
    stream alone cannot say which ones did. Coarse by design: a redirect such
    as `2>&1` reads as not-one-shell too, which only leaves a variable
    unresolved."""
    rest = raw.replace('&&', '').replace('||', '')
    return not any(c in rest for c in '()`<|&')


def ask_unbounded():
    return (ASK, 'prod-guard: this command nests more calls and bodies than '
            'the guard reads, so what it runs may be unknown. Confirm it is '
            'safe.', None)


def ask_unread(group):
    return (ASK, 'prod-guard: `%s` reads a variable that may hold more values '
            'than the guard judges, so what it runs may be unknown. Confirm it '
            'is safe.' % ' '.join(group)[:80].replace(_DROPPED, '$…'), None)


def evaluate_command_string(raw, ctx, depth=0, exported=None, shell=None,
                            out=None, tokens=None, known=None, reading=None,
                            early=False, settled=False):
    """Findings for a full command string: tokenize, split into simple
    commands, evaluate each. Recurses (bounded) into `sh -c '...'` and
    `eval ...` bodies so a quoted nested command can't ride past the guard.
    `sh -c` starts a child, so its body is evaluated against the invoking
    segment's exported env; `eval` starts none, so its body gets the same
    shell's vars, exported or not (Q151). Returns (findings, override_seen,
    session_reason) — session_reason is the value of the first inline
    PROD_GUARD_SESSION_OVERRIDE assignment, or None when the prefix is
    absent. A dict passed as `out` gets the shell and exported env the string
    leaves behind, under 'shell' and 'exported', and only once every segment
    has been read -- an unparseable or too-deep string leaves it empty.
    `early` says a `return` may end it part-way, so each name it assigns is
    left with every value it held. `settled` says `tokens` is one command and
    `shell` one of the readings of it, so no more are added."""
    findings = []
    override = False
    session_reason = None
    if depth > 3:
        return findings, override, session_reason
    work = ctx.setdefault('work', [0])
    _in_time()
    if depth and work[0] > _WORK_MAX:
        return [ask_unbounded()], override, session_reason
    size = 0
    if raw is not None:
        size = len(raw) // 256 + raw.count('$') // 16
    if tokens is None:
        if not depth:
            # As typed, `${01}` is `$1`. In a body it is a name `_spread` gave.
            raw = re.sub(r'\$\{0+(?=[1-9])', '${', raw)
        raw = readable_lines(raw)
        tokens = tokenize(raw)
    if tokens is None:
        return findings, override, session_reason  # unparseable: fail-open
    if getattr(tokens, 'too_deep', False):
        # Past `_DEEP_BODY_BUDGET` a body is not read at all, and `tokenize`
        # cannot say which deep body went unread, so this asks on depth alone.
        # A deny found in what was read still wins (Q342, Q396).
        findings.append((ASK, 'prod-guard: a command substitution is nested '
                         'more than %d levels deep, deeper than the guard '
                         'reads reliably, so what it runs may be unknown. '
                         'Confirm it is safe.' % MAX_SUBST_DEPTH, None))
    if raw is None:
        raw = ' '.join(tokens)
    # Two scopes, both seeded from what this shell inherited (os.environ at the
    # top level, the invoking segment's exported env for a nested `sh -c` body
    # and its same-shell env for an `eval` one):
    #   shell_env  — variables visible to same-shell `$VAR` expansion. A bare
    #     `P=x` segment (a shell var, not exported) accumulates here so a later
    #     segment on the same line resolves it.
    #   exported   — what a CHILD process inherits. Bare assignments do NOT go
    #     here; only `export NAME=val` does. A SINGLE-QUOTED nested `sh -c`
    #     body is expanded against this, never against bare shell vars —
    #     under-expanding a nested body is safe (unresolved target →
    #     prompt/deny); over-expanding it could turn a genuinely-unpinned
    #     command into a false defer. A body written in double quotes is a
    #     different case: the parent expands it against `shell_env` while
    #     building the argument, so the resolved value reaches the tool whether
    #     or not the name was exported (Q131). The `-c` branch below reads the
    #     quoting off the token to tell the two apart.
    if exported is None:
        exported = dict(os.environ)
    shell_env = dict(exported if shell is None else shell)
    if shell is None:
        # A new shell sets IFS itself and never imports it.
        shell_env.pop('IFS', None)
    exported = dict(exported)
    # Open compound commands, innermost last. A plain `{ …; }` always runs, so
    # what it assigns stays assigned. A conditional or a loop may not run, so a
    # name assigned in one holds there and keeps both readings after it
    # (Q444). A function body runs where the function is called, so what it
    # assigns is recorded against the name and taken up at each call. Its
    # commands are judged where they are written, against the values in scope
    # there.
    # A segment that runs apart assigns nothing the later segments see. Inside
    # `( … )`, or a block that runs apart, the scopes are copies, so an
    # assignment there reaches the rest of that subshell and nothing past its
    # end (Q323).
    # `known` carries the caller's functions into a body it judges (Q299).
    functions, bodies = map(dict, known or ({}, {}))
    # A frame is a stretch bash may not run: the and-or list after `&&` or
    # `||`, or the body of an `if`, `case` or loop. It holds what each name
    # assigned in it was before. Inside the list a later `&&` runs only where
    # the assignment did, and so does the rest of a body, so the value stands
    # there; where the stretch ends the scopes keep both readings (Q301).
    blocks, outer, inside, frames = [], [], (), []
    # Each name declared local: what it held before, which is what it holds
    # again after the function, and whether the declaration certainly ran.
    local = {}
    budget = ctx.setdefault('budget', [_READINGS_BUDGET] * 2)
    # A body costs by its length and the references in it too.
    work[0] += size
    limit = max(_VALUE_MAX, len(ctx.get('command') or ''))
    leaves = _leaves(tokens)
    places = {id(t): i for i, t in enumerate(tokens)} if _operators else {}
    if 'left_dollar' not in ctx:
        ctx['left_dollar'] = bool(
            _LEFT_DOLLAR_RE.search(ctx.get('command') or ''))
    left_here = bool(_LEFT_DOLLAR_RE.search(raw))

    if early:
        frames.append({'sub': (), 'blocks': 0, 'kind': 'call', 'leaves': True,
                       'scopes': (shell_env, exported), 'held': ({}, {}),
                       'snap': ({}, {})})

    def certain(seg_apart, subshells):
        """Whether bash surely runs a command here, in this shell."""
        return not seg_apart and not subshells and not frames \
            and all(b == 'runs' for b in blocks)

    def unreadable(tok, env, runs=False):
        """`_unread`, left to the second reading where there is one: only it
        follows an argument."""
        return (_operators or not ctx.get('twice')) \
            and _unread(tok, env, runs)

    def run_unread():
        """The command at hand runs text the guard cannot read in this shell,
        so it may assign any name, and define any command as a function
        (Q336, Q459). In a function's body, `UNREAD` notes that, since each
        call judges the body again with the values it has there."""
        if defining is not None:
            _unset({UNREAD}, defining, live, functions)
        elif live is not None:
            _lose({EVERY_NAME}, None, live, functions, shell_env, exported)
            functions[EVERY_NAME] = set()

    def define(name, body, seg_apart, subshells):
        """Record a function's body. One bash may not define, or may define
        in a shell that ends, stands beside what the name had (Q523)."""
        had = [] if certain(seg_apart, subshells) else bodies.get(name, [[]])
        bodies[name] = _bodies(had + [body])

    def merge(frame):
        """Give each name assigned in `frame` every reading it may hold."""
        for scope, held, was in zip(frame['scopes'], frame['held'],
                                    frame['snap']):
            for name in was:
                if scope.get(name) is not was[name]:
                    held.setdefault(name, _choices(was[name]))
            for name, seen in held.items():
                now = scope.get(name)
                seen |= _choices(now)
                kept = now if now is not None else min(
                    (v for v in seen if v is not None), default=None)
                if kept is not None:
                    scope[name] = Readings.of(kept, seen)

    def settle(frame):
        frames.remove(frame)
        merge(frame)
        if frame['kind'] != 'loop' or not frame['body'] \
                or not any(frame['held']) or ctx.get('again') \
                or frame.get('deep'):
            return
        around = [f for f in frames if f['kind'] == 'loop' and f['body']]
        if len(around) < _LOOPS_MAX:
            run_again(frame)
        else:
            for f in around:
                f['deep'] = True
            findings.append((ASK, 'prod-guard: a loop is nested more than %d '
                             'deep, deeper than the guard follows what a loop '
                             'assigns, so what it runs may be unknown. Confirm '
                             'it is safe.' % _LOOPS_MAX, None))

    def run_again(frame):
        """Judge a loop's body once more, starting from what it assigns: a
        later pass runs an early command after a late assignment. A pass that
        leaves a value the one before did not may be followed by any number
        more, so the names are unknown too in the last one judged (Q444)."""
        for final in (False, True):
            left = {}
            findings.extend(evaluate_command_string(
                None, {**ctx, 'again': True}, depth, dict(frame['scopes'][1]),
                dict(frame['scopes'][0]), left, tokens=frame['body'],
                known=(functions, bodies))[0])
            ends = left.get('shell', {}), left.get('exported', {})
            grown = [{n for n, v in end.items()
                      if not _choices(v) <= _choices(scope.get(n))}
                     for scope, end in zip(frame['scopes'], ends)]
            if final or not any(grown):
                return
            for scope, held, end, new in zip(frame['scopes'], frame['held'],
                                             ends, grown):
                for name in new | set(held):
                    seen = _choices(scope.get(name)) | _choices(end.get(name))
                    for v in sorted(seen - {None})[:1]:
                        _put(frames, scope, name, Readings.of(v, seen | {None}))

    files = _redirect_files(tokens)
    for whole, words, group, changes, seg_apart, subshells, (lead, up) in \
            segment_layout(tokens):
        for f in [f for f in reversed(frames)
                  if f['sub'] != subshells[:len(f['sub'])]]:
            settle(f)   # its subshell has ended, and its scopes with it
        # Settle before a subshell copies the scopes, so it sees both
        # readings.
        level = len(subshells) - up
        here = [f for f in frames if f['kind'] in ('&&', '||')
                and f['sub'] == subshells[:level] and f['blocks'] == len(blocks)]
        if lead in _LIST_OPS - _PIPE_OPS and here \
                and not (lead == '&&' and here[-1]['kind'] == '&&'):
            settle(here[-1])
        if lead == ';;' or 'else' in words or 'elif' in words:
            # Another branch starts from what stood before this one, or, past
            # `;&`, from what this one left.
            for f in [f for f in frames if f['kind'] == 'maybe'
                      and f['blocks'] == len(blocks)]:
                merge(f)
        # What a condition leaves can be what stands after the body it guards,
        # since the body may not run. A command ahead of `&&` is one too.
        guards = [f for f in frames if f['kind'] in ('maybe', 'loop')
                  and f['blocks'] == len(blocks)] \
            if 'do' in words or 'then' in words else []
        if lead == '&&':
            guards += [f for f in here[-1:] if f in frames]
        for f in guards:
            for scope, held in zip(f['scopes'], f['held']):
                for name, seen in held.items():
                    seen |= _choices(scope.get(name))
        keep = 0
        while keep < min(len(inside), len(subshells)) \
                and inside[keep] == subshells[keep]:
            keep += 1
        while len(outer) > keep:
            shell_env, exported, functions = outer.pop()
        for change in [c for c in changes if c[0] == 'def']:
            functions.setdefault(change[1], set())
            define(*change[1:], subshells[:-1])
        # A block that runs apart may open at the head of the function body
        # this segment opens, and the function is defined outside it.
        around = [functions]
        while len(outer) < len(subshells):
            if subshells[len(outer)][0] == 'block':
                around.append(functions)
            else:
                around = []
            outer.append((shell_env, exported, functions))
            shell_env, exported = dict(shell_env), dict(exported)
            functions = dict(functions)
        inside = subshells
        if lead in ('&&', '||') and not (here and here[-1] in frames):
            scopes = (shell_env, exported) if level == len(outer) \
                else outer[level][:2]
            frames.append({'sub': subshells[:level], 'blocks': len(blocks),
                           'kind': lead, 'leaves': False, 'scopes': scopes,
                           'held': ({}, {}),
                           'snap': tuple(dict(x) for x in scopes)})
        for change in changes:
            if change[0] == 'def':
                continue
            if change[0] == 'pop':
                if blocks:
                    blocks.pop()
                for f in [f for f in reversed(frames)
                          if f['blocks'] > len(blocks)]:
                    settle(f)
                continue
            if change[1][0] == 'fn':
                for known_here in (*around, functions):
                    known_here.setdefault(change[1][1], set())
                define(*change[1][1:], subshells)
            blocks.append(change[1])
            if change[1][0] != 'fn' and change[1] != 'runs':
                kind, again = ('maybe', None) if change[1] == 'maybe' \
                    else change[1]
                frames.append({'sub': subshells, 'blocks': len(blocks),
                               'kind': kind, 'body': again,
                               'leaves': kind == 'loop' and leaves
                               and (again is None or _leaves(again)),
                               'scopes': (shell_env, exported),
                               'held': ({}, {}), 'snap': ({}, {})})
        defining = next((b[1] for b in reversed(blocks)
                         if b[0] == 'fn'), None)
        live = frames
        if seg_apart:
            live, defining = None, None
        if not group:
            continue
        work[0] += 1
        if depth and work[0] > _WORK_MAX:
            return findings + [ask_unbounded()], override, session_reason
        at = places.get(id(group[-1]), len(tokens))
        written = group
        if _operators:
            every = _offsets(shell_env)
            group = _spread(written, shell_env, every[0])
            if len(every) > 1 and list(map(str, group)) != list(
                    map(str, written)):
                for n in every[1:]:
                    findings += evaluate_command_string(
                        None, ctx, depth, dict(exported), dict(shell_env),
                        tokens=_spread(written, shell_env, n),
                        known=(functions, bodies))[0]
            if not group:
                continue
        after = tokens[at + 1:at + 3]
        if _operators and len(every) == 1:
            after[1:] = _spread(after[1:], shell_env, every[0])[:1] \
                or after[1:]
        first = {n: _bounded(v, limit) for n, v in _first_element(
            group[-1], after, shell_env, shell_env.get('IFS')).items()}
        # Only the names this segment can read: the exported ones and those
        # its words reference. The rest wait for a segment that reads them,
        # so they do not count toward the cap (Q377).
        text = ' '.join(group)
        named = _REFERENCED_RE.findall(text)
        loosened, unknown = {}, ()
        if '${' in text and not settled:
            for name, value in _defaults_assigned(group, shell_env):
                _assign_var({name: _bounded(value, limit)}, None, defining,
                            live, functions, shell_env, exported)
            loosened = _loosened(
                shell_env, [r for w in group for r in _var_refs(w)])
            unknown = [n for n in loosened if _may_hold_more(n, shell_env)]
        read = {n for n in exported if n[:1] != '-'} | set(named)
        # Every word is split on IFS, so it is read wherever a word expands.
        # A value holding a substitution the guard did not run may be the
        # default.
        ifs = shell_env.get('IFS')
        if ifs is not None and not isinstance(ifs, Readings) and (
                '$' in ifs or '`' in ifs):
            shell_env['IFS'] = Readings.of(ifs, {None})
        read.add('IFS')
        held = {n: shell_env.get(n, exported.get(n))
                for n in (set(shell_env) | set(exported)) & read}
        held.update(loosened)
        forked = sorted(n for n, v in held.items()
                        if isinstance(v, Readings) or _DROPPED in v)
        # Names with a value this command is not judged with.
        unread = {n for n in forked if _drops(held[n])}
        idle = _idle(group, functions)
        if forked and not idle:
            # Judge the command once more under each other reading (Q301).
            view = {**exported, **shell_env, **loosened}
            alts = _alternatives(view, forked)
            if alts is None or budget[depth > 0] < len(alts):
                alts, cut = _singles(
                    view, forked, [*named, 'IFS'],
                    max(0, min(_SINGLES_MAX, budget[depth > 0])))
                # A name the command does not mention is judged as unknown.
                unread |= set(forked) if cut else set(forked) - set(named)
            for n, alt in enumerate(alts):
                if n and budget[depth > 0] <= 0:
                    # Its body cost more than the budget held.
                    unread |= set(forked)
                    break
                before = work[0]
                alt_shell = {k: alt[k] for k in shell_env if k in alt}
                alt_shell.update({k: alt.get(k, Unset()) for k in unknown})
                alt_exported = {k: alt[k] if k in forked else _plain(v)
                                for k, v in exported.items() if k in alt}
                findings += evaluate_command_string(
                    None, ctx, depth, alt_exported, alt_shell,
                    tokens=list(group), known=(functions, bodies),
                    settled=True)[0]
                budget[depth > 0] -= work[0] - before
        seg_env, argv_raw = extract_env_prefix(group, shell_env, limit)
        # This segment's inline `A=x cmd` assignments, already resolved. They
        # export to this command's own children but do not persist to the
        # chain.
        seg_inline = dict(seg_env)
        same_shell = {**shell_env, **seg_inline}   # for this command's args
        child_env = {**exported, **seg_inline}     # for its `eval` body
        # bash expands the words before the prefix applies, so a word naming
        # a prefixed name gets the shell's value. The segment is judged under
        # that reading too, and the prefix's reading stands (Q321).
        prefixed = {k for k, v in seg_inline.items() if shell_env.get(k) != v}
        words_env = shell_env if reading == 'shell' else same_shell
        if reading is None and _expanded_by_parent(
                prefixed, argv_raw, (ctx.get('command') or '', raw)):
            findings += evaluate_command_string(
                None, ctx, depth, dict(exported), dict(shell_env),
                tokens=list(group), known=(functions, bodies),
                reading='shell', settled=settled)[0]
        called = argv_raw[0] if argv_raw else ''
        if _operators and functions and live is not None \
                and defining is None and ('$' in called or '`' in called):
            may = _maybe_called(called, words_env, functions)
            if UNREAD in may:
                may.remove(UNREAD)
                run_unread()
            for scope in (shell_env, exported):
                for n in may:
                    if n in scope:
                        _put(live, scope, n, Readings.of(scope[n], {None}))
                    _put(live, scope, _lost(n), '1')
        # What the command behind the wrappers inherits: child_env as `env`
        # and `sudo` reshape it. Not merged into same_shell, which the parent
        # expands the arguments against before `env` runs (Q269).
        child = dict(child_env)
        # Expanded view for classification; raw view (nested-body extraction)
        # is left unexpanded so the child re-expands it against `child`.
        alternates = []
        left_dollar = ctx['left_dollar'] or left_here
        argv = strip_wrappers(expand_argv(argv_raw, words_env, ifs), seg_inline,
                              alternates, child, left_dollar)
        # A word bash splits is several in the raw view too, so a `-c` or
        # `eval` body is read from the word that holds it (Q382).
        split_raw = []
        for t in argv_raw:
            fields = expand_argv([t], words_env, ifs)
            # One field takes its value where it may be the `-c` itself.
            if len(fields) == 1 and (fields[0] == t or (
                    getattr(t, 'quoted_from', None) is not None
                    and fields[0][:1] not in ('-', '+'))):
                fields = [t]
            split_raw += fields
        # IFS may hold a value the guard cannot read, so the word as written
        # is judged too.
        unsplit_raw = strip_wrappers(list(argv_raw), {})
        head = unsplit_raw[0] if unsplit_raw else ''
        if not idle and (not unread.isdisjoint(named) or any(
                _DROPPED in w for w in argv)) and (
                not head or '$' in head or os.path.basename(head) in
                {'eval', *SHELL_NAMES, *EVALUATORS}):
            # A dropped value may be the command, or hold a flag that names
            # the target, and an unknown one of either gets no verdict.
            findings.append(ask_unread(written))
        argv_raw = strip_wrappers(split_raw, {})
        for alt, alt_env in alternates:
            # Already expanded, so the child's env is all it needs (Q287). An
            # override among its operands is in effect only for that command:
            # in an `env -S` string's other reading env passes it to the
            # command as an argument, and a later `find` command is another
            # command. So it downgrades this one's denies and reaches nothing
            # else.
            sub_f, sub_o, sub_s = evaluate_command_string(
                shlex.join(alt), ctx, depth + 1, alt_env,
                words_env)
            if sub_o or sub_s is not None:
                sub_f = [(ASK if sev == DENY else sev,
                          'prod-guard: override acknowledged for one of the '
                          'commands this segment may run -- downgraded from '
                          'deny to a confirmation prompt. ' + r
                          if sev == DENY else r,
                          gts) for sev, r, gts in sub_f]
            findings += sub_f
        # Read after the walk, which merges `env NAME=v` operands into
        # seg_inline, so `env PROD_GUARD_OVERRIDE=why cmd` arms like the bare
        # prefix (Q176). An exported name is in neither and still does not.
        if 'PROD_GUARD_OVERRIDE' in seg_inline:
            override = True
        if 'PROD_GUARD_SESSION_OVERRIDE' in seg_inline and session_reason is None:
            session_reason = seg_inline['PROD_GUARD_SESSION_OVERRIDE']
        if not argv:
            # Assignment-only segment (`P=x`): a shell var, exported only
            # where the name already is. `P[0]=x` sets `$P` and `P[1]=x` does
            # not, so either leaves both values.
            for t in filter(is_assignment, group):
                name, form, value = split_assignment(t)
                if form == ASSIGN_SUBSCRIPT:
                    seg_inline[name] = Readings.of(
                        expand_word(t, words_env, len(t) - len(value)),
                        {None, *_choices(words_env.get(name))})
            _assign_var({**seg_inline, **first}, None, defining, live,
                        functions, shell_env, exported)
            continue
        tool = os.path.basename(argv[0])
        # Neither a redirect's file nor a `case` pattern runs.
        if id(whole[0]) not in files and lead != ';;' and unreadable(
                head if called in ('command', 'builtin') else called,
                words_env, runs=True):
            run_unread()
        # Splitting a word picks one reading of it, so a call's words are read
        # as lexed, save where the call itself came out of one.
        lexed = unsplit_raw if head == argv[0] else argv_raw
        if tool in REASSIGN_BUILTINS or tool in SOURCE_BUILTINS:
            # `read C`, `unset C`, `source x.sh`: the value is no longer the
            # one the guard holds (Q299).
            forget = _unset if tool == 'unset' else _lose
            if tool == 'unset':
                for name in bodies.keys() & set(argv[1:]):
                    bodies[name] = _bodies(bodies[name] + [[]])
            if tool in SOURCE_BUILTINS:
                run_unread()
                if live is not None:
                    # In a helper too, since a loop or a trap may call it.
                    functions.setdefault(EVERY_NAME, set())
            else:
                forget(reassigned_names(tool, argv[1:]), defining, live,
                       functions, shell_env, exported)
            continue
        if tool in ('for', 'select') and group[0] == tool \
                and getattr(group[0], 'quoted_from', None) is None:
            # The loop variable takes each word in turn, in the body and
            # after it.
            names = {str(t) for t in group[1:2]}
            _lose(names, defining, live, functions, shell_env, exported)
            if not any(unreadable(w, words_env) for w in lexed[3:] or ['$@']):
                _assign({_listed(n): '1' for n in names}, defining, live,
                        functions, shell_env)
            # `for a; do` takes the arguments.
            words = [w for w, _ in _arguments(
                (lexed[3:] if len(lexed) > 2 else _spread(
                    ['$@'], shell_env, _offsets(shell_env)[0]))
                if _operators else (), shell_env, ifs)[0]]
            if 0 < len(words) <= _READINGS_MAX:
                value = Readings.of(words[0], words)
                _assign(dict.fromkeys(names, value), defining, live, functions,
                        shell_env)
            continue
        if tool in ASSIGN_BUILTINS:
            # `export NAME=val …`: operands persist, and are exported where
            # the options say so. argv is already expanded, so the values are
            # resolved.
            # A builtin parses its own operands after quote removal, so
            # `export 'A=1'` assigns where a bare `'A=1'` would not (Q170).
            export = _export_flag(tool, argv[1:])
            if tool in ('local', 'declare', 'typeset') and not inside \
                    and not any(t[:1] == '-' and 'g' in t for t in argv[1:]):
                for t in argv[1:]:
                    name = split_assignment(t)[0] if ASSIGNMENT_RE.match(t) \
                        else str(t)
                    local.setdefault(name, (_choices(shell_env.get(name)),
                                            len(frames) == early))
            for tok in argv[1:]:
                if export is not None and _NAME_RE.fullmatch(tok):
                    # `export C` sets the attribute alone: the value it has
                    # now reaches a child, and so does every later one.
                    if export:
                        _assign({_mark(tok): '1'}, defining, live, functions,
                                shell_env)
                        if tok in shell_env:
                            _assign({tok: shell_env[tok]}, defining, live,
                                    functions, exported)
                    else:
                        _unset({tok}, defining, live, functions, exported)
                        _unset({_mark(tok)}, defining, live, functions,
                               shell_env)
                elif assignment_end(tok) >= 0:
                    name, form, value = split_assignment(tok)
                    # An operand expanded from a name with several readings
                    # assigns each of them (Q377). One that splits to another
                    # name leaves this one unknown.
                    others = set()
                    for o in getattr(tok, 'others', ()):
                        n, _, v = split_assignment(o) if ASSIGNMENT_RE.match(o) \
                            else (None, None, None)
                        others.add(v if n == name else None)
                    # `export NAME+=v` appends to the inherited value; unset
                    # gives just `v` (Q174).
                    value = Readings.of(value, others)
                    if form == ASSIGN_APPEND:
                        value = _appended(name, value, shell_env)
                    elif form == ASSIGN_SUBSCRIPT:
                        value = Readings.of(value, {
                            None, *_choices(shell_env.get(name))})
                    value = _bounded(value, limit)
                    flag = export
                    if export is False and tool != 'export':
                        # `declare +x` clears the attribute and then assigns,
                        # so `set -a` gives it back; `export -n` does not.
                        _assign_var({name: value}, False, defining, live,
                                    functions, shell_env, exported)
                        flag = None
                    _assign_var({name: value}, flag, defining, live,
                                functions, shell_env, exported)
                elif unreadable(tok, {}):
                    # `export $(cat f)` may assign any name (Q532).
                    _lose({EVERY_NAME}, defining, live, functions, shell_env,
                          exported)
            if tool not in ('export', 'readonly') and any(
                    t[:1] == '-' and 'n' in t for t in argv[1:]):
                _loosen(_referred(argv[1:]), defining, live, functions,
                        shell_env, exported)
            _assign_var(first, None, defining, live, functions, shell_env,
                        exported)
            continue
        if tool in SHELL_NAMES:
            # bash -c 'kubectl ...': evaluate the -c body as its own command,
            # inheriting only exported vars. That holds for a single-quoted
            # body, which reaches the child verbatim. A body with no
            # single-quoted run was expanded by the PARENT while building the
            # argument, so its `$C` resolves against this shell's vars whether
            # or not the name was exported -- do that here and let the child
            # re-expand what is left, save a `$` the parent left as text.
            # Mixed quoting keeps the child's env:
            # only some runs were parent-expanded, and under-expanding is the
            # safe direction (unresolved target -> prompt).
            c_bodies = []
            for b in shell_bodies(argv_raw) + shell_bodies(unsplit_raw):
                if b and b not in c_bodies:
                    c_bodies.append(b)
            if c_bodies and depth >= 3:
                # A body this deep is not read, so what it runs is unknown (Q340).
                findings.append((ASK, 'prod-guard: `%s -c` runs a body nested '
                                 'deeper than the guard reads, so what it runs '
                                 'is unknown. Confirm it is safe.' % tool, None))
            for written in c_bodies:
                body = written
                # The default stands in for a body that reached here as a
                # plain str rather than a token (an `env -S` string splits
                # into those): unknown quoting reads as single, so it
                # expands in the child and nothing new resolves.
                quotes = getattr(body, 'quotes', frozenset("'"))
                # What `env`/`sudo` add reaches the body only where the child
                # does the expanding: a body written wholly in single quotes.
                # Anywhere else the parent expands a live `$C` itself, so that
                # name stays out and it prompts (Q269). One it leaves as text
                # reaches the child, but mixed quoting hides which, so the name
                # takes the operand's value beside unknown.
                texts = (ctx.get('command') or '', raw)
                body_env = child
                if not (quotes == {"'"} and getattr(body, 'quoted_chars', 0)
                        == len(body)):
                    read = {n for s in _choices(expand_vars(body, words_env))
                            | {str(body)} for n in _REFERENCED_RE.findall(s)}
                    read -= _expanded_by_parent(read, (body,), texts)
                    body_env = {k: v if child_env.get(k) == v
                                else Readings.of(v, {None})
                                for k, v in child.items()
                                if k in read or child_env.get(k) == v}
                others = ()
                if "'" not in quotes:
                    # `"\$X"` and `"$"X` reach the child as `$X`, which the
                    # lexer cannot tell from a live `"$X"`. Where the command
                    # holds either, a name also takes the value the child
                    # would give it (Q348).
                    word = body
                    if any(_LEFT_DOLLAR_RE.search(s) for s in texts):
                        body = expand_vars(body, {
                            k: Readings.of(v, {body_env.get(k)})
                            for k, v in words_env.items()})
                    else:
                        body = expand_vars(body, words_env)
                    others = getattr(body, 'others', ())
                    # A live `$X` of a prefix-only name is the parent's value,
                    # unknown here, which the child must not read as the
                    # prefix's.
                    if reading == 'shell':
                        body_env = {**body_env, **{
                            k: Readings.of(body_env[k], {None})
                            for k in _expanded_by_parent(
                                prefixed - set(shell_env), (word,), texts)
                            if k in body_env}}
                # bash runs a `BASH_ENV` file before the body, which can set
                # any name the body reads (Q299) and define any command (Q336).
                sourced = tool == 'bash' and child.get('BASH_ENV')
                sub_shell = None
                if sourced:
                    sub_shell = dict(body_env)
                    sub_shell.pop('IFS', None)
                    _lose({EVERY_NAME}, None, (), functions, sub_shell)
                sub_known = ({EVERY_NAME: set()}, {}) if sourced else None
                # What follows the body is its `$0`, `$1` and so on.
                operands = next((
                    words[i + 2:] for words in (unsplit_raw, argv_raw)
                    for i, w in enumerate(words) if w is written), ())
                if operands and _operators:
                    if sub_shell is None:
                        sub_shell = dict(body_env)
                        sub_shell.pop('IFS', None)
                    sub_shell = _with_arguments(
                        _arguments(operands, words_env, ifs), sub_shell, limit)
                sub_f, sub_o, sub_s = evaluate_command_string(
                    body, ctx, depth + 1, body_env, sub_shell,
                    known=sub_known)
                findings += sub_f
                for other in sorted(others):
                    findings += evaluate_command_string(
                        other, ctx, depth + 1, body_env, sub_shell,
                        known=sub_known)[0]
                override = override or sub_o
                session_reason = session_reason if session_reason is not None else sub_s
            continue
        if tool in ('eval', *functions) and depth >= 3 and len(argv) > (
                tool == 'eval'):
            # A body this deep is not read, so what it runs is unknown (Q299).
            findings.append((ASK, 'prod-guard: `%s` runs a body nested deeper '
                             'than the guard reads, so what it runs is unknown. '
                             'Confirm it is safe.' % tool, None))
        if tool == 'eval':
            # No child, so the body expands in this shell under either quoting:
            # single quotes stop only the PARENT, and `eval` expands the same
            # text itself. `child_env` rides on for a real child inside (Q151).
            left = {}
            text = ' '.join(argv_raw[1:])
            sub_f, sub_o, sub_s = evaluate_command_string(
                text, ctx, depth + 1, child_env, words_env,
                left, known=(functions, bodies))
            findings += sub_f
            # The parent expands a word outside single quotes before `eval`
            # re-reads it, so a `$X` holding `a; b` runs two commands (Q382).
            # That reading is judged too.
            parent = ' '.join(_expand_outside_single_quotes(t, words_env)
                              for t in argv_raw[1:])
            if parent != text:
                findings += evaluate_command_string(
                    parent, ctx, depth + 1, child_env, words_env,
                    known=(functions, bodies))[0]
            override = override or sub_o
            session_reason = session_reason if session_reason is not None else sub_s
            unread_here = left.get('unread') or any(
                unreadable(t, words_env) for t in argv_raw[1:])
            # And what the body assigns stays assigned (Q165), where it
            # certainly ran here. A prefix on `eval` itself does not persist,
            # even when the body reassigns that name.
            # Where it may not have, what it changed is unknown, and so is a
            # name it unset or read in (Q299).
            # In a function's body, `UNREAD` covers what text lost.
            if left and not (unread_here and defining is not None):
                one_shell = _runs_in_one_shell(raw)
                for scope, start, end in (
                        (shell_env, same_shell, left['shell']),
                        (exported, child_env, left['exported'])):
                    changed = {k: v for k, v in end.items()
                               if k not in seg_inline
                               and _choices(start.get(k)) != _choices(v)}
                    gone = {k for k in start
                            if k not in end and k not in seg_inline}
                    # Text that may set any name may also leave it alone.
                    kept = {k: v for k, v in changed.items() if k in start
                            and _choices(start[k]) | {None} <= _choices(v)}
                    _assign(kept, defining, live, functions, scope)
                    if defining is None and live is not None:
                        for k in kept:
                            _put(live, scope, _lost(k), '1')
                    changed = {k: v for k, v in changed.items()
                               if k not in kept}
                    if one_shell:
                        _assign(changed, defining, live, functions, scope)
                    else:
                        gone.update(changed)
                    _lose(gone, defining, live, functions, scope)
            if unread_here:
                run_unread()
            continue
        if tool in functions and tool in bodies:
            # The body runs here, with the values in scope at the call and
            # the call's own prefix, so it is judged again against them
            # (Q299).
            if _operators:
                same_shell = _with_arguments(
                    _arguments(lexed[1:], words_env, ifs), same_shell, limit)
            lefts = []
            if sum(map(bool, bodies[tool])) > _BODIES_MAX:
                findings.append(ask_unbounded())
            for body in bodies[tool]:
                lefts.append({})
                sub_f, sub_o, sub_s = evaluate_command_string(
                    ' '.join(body), ctx, depth + 1, child_env, same_shell,
                    lefts[-1], tokens=body, known=(functions, bodies),
                    early=any('return' in t for t in body))
                findings += sub_f
                override = override or sub_o
                session_reason = session_reason \
                    if session_reason is not None else sub_s
            # `command f` and `env f` run no function, and `$F` may be another.
            sure = len(lefts) == 1 and called == tool \
                and certain(seg_apart, subshells)
            for left in lefts:
                for name, held in left.get('bodies', {}).items():
                    had = bodies.get(name, [[]])
                    if held is not had:
                        bodies[name] = held if sure else _bodies(had + held)
            if defining is not None and UNREAD in functions[tool]:
                _unset({UNREAD}, defining, live, functions)
            # And what it assigns stays assigned beside unknown, unless the
            # call itself runs apart, where it reaches nothing (Q444).
            if defining is None and live is not None:
                if any(left.get('unread') for left in lefts):
                    run_unread()
                for scope, start, key in ((shell_env, same_shell, 'shell'),
                                          (exported, child_env, 'exported')):
                    names = functions[tool] | {
                        k for left in lefts
                        for k, v in left.get(key, {}).items()
                        if start.get(k) is not v}
                    names = {k for k in names if not _is_argument(k)}
                    # The call's own prefix ends with it, so the old value is back.
                    old = {k: _choices(scope.get(k))
                           for k in names & seg_inline.keys()}
                    _forget(names, live, scope)
                    for k in names:
                        seen = {None, *old.get(k, ())}
                        for left in lefts:
                            before, sure = left.get('local', {}).get(
                                k, ((), False))
                            seen.update(before)
                            if not sure:
                                seen |= _choices(left.get(key, {}).get(k))
                        known_as = min(seen - {None}, default=None)
                        _put(live, scope, k, known_as if known_as is None
                             else Readings.of(known_as, seen))
        elif tool == 'trap' or EVERY_NAME in functions:
            if EVERY_NAME in functions:
                # A sourced file may have defined it, so it may set any name.
                _unset({EVERY_NAME}, defining, live, functions, shell_env,
                       exported)
            if tool == 'trap':
                _loosen(_trap_names(argv[1:], functions), defining, live,
                        functions, shell_env, exported)
        elif tool == 'set':
            on = _allexport(argv[1:])
            if on is False:
                _unset({ALLEXPORT}, defining, live, functions, shell_env)
            elif on:
                _assign({ALLEXPORT: '1' if on is True
                         else Readings.of('1', {None})},
                        defining, live, functions, shell_env)
        if _operators and tool in ('set', 'shift') and tool not in functions:
            args, ended = lexed[1:], False
            gone = {k for k in shell_env if _is_argument(k)}
            if tool == 'shift':
                now = _shifted(argv[1:], shell_env)
                gone = {k for k, v in now.items() if v is None}
                now = {k: v for k, v in now.items() if v is not None}
            else:
                while args and args[0][:1] in ('-', '+') and not ended:
                    ended = args[0] == '--'
                    args = args[2 if args[0][-1] == 'o' else 1:]
                if not args and not ended:
                    continue
                now = _with_arguments(
                    _arguments(args, words_env, ifs), {}, limit)
            _unset(gone - set(now), defining, live, functions, shell_env)
            _assign(now, defining, live, functions, shell_env)
        evaluator = EVALUATORS.get(tool)
        if evaluator is None:
            continue  # uncovered tool: defer
        if len(argv) == 1:
            continue  # bare tool name prints help; nothing to guard
        if is_help_invocation(tool, argv) or (
                len(argv) == 2 and argv[1] in VERSION_FLAGS):
            continue
        # The env a child inherits: an `export` earlier in the command counts
        # like the inline prefix, and a never-exported `P=x` does not (Q168).
        # The walk's `child`, so it carries the `env NAME=v` operands and
        # drops what `env -i`/`-u` removed; a reader falls back to the hook's
        # own environment for a name it lacks.
        child = _Watched(child)
        findings += evaluator(argv, child, ctx)
        if not unread.isdisjoint(child.read):
            findings.append(ask_unread(written))
    for f in [f for f in reversed(frames) if not f['sub']]:
        settle(f)
    if outer:
        shell_env, exported, functions = outer[0]
    if out is not None:
        out.update(shell=shell_env, exported=exported, local=local,
                   bodies=bodies, unread=functions.get(EVERY_NAME)
                   is not (known or ({},))[0].get(EVERY_NAME))
    return findings, override, session_reason


def judge(command, ctx):
    """`judge_reading` for the whole command. One with a heredoc is judged
    twice: with each substitution holding its heredocs, as bash reads it, and
    with their text taken out. Text bash cannot parse, or that the guard cannot
    follow, may show a command in only one, so either may object (Q526)."""
    global _stripped, _deadline
    started = time.monotonic()
    result = judge_reading(command, ctx, started)
    if '<<' not in command or result[2] is None and any(
            sev == DENY for sev, _r, _t in result[0]):
        return result
    tokenize.cache_clear()
    _stripped, _deadline = True, started + _READ_SECONDS
    try:
        return both(result, judge_reading(command, ctx, started))
    finally:
        _stripped, _deadline = False, None
        tokenize.cache_clear()


def both(one, two):
    """What two readings of a command found. Each has to carry an override."""
    return (two[0] + one[0], one[1] and two[1],
            one[2] if two[2] is not None else None)


def evaluate_whole(command, ctx, started):
    """`evaluate_command_string`, and what it denies where the text of a
    substitution is split as if it were the output. `$(echo --context prod)`
    may print the words it holds (Q522)."""
    global _cut_inside, _kept_whole, _deadline
    _kept_whole = False
    result = evaluate_command_string(command, dict(ctx))
    if not _kept_whole or result[2] is None and any(
            sev == DENY for sev, _r, _t in result[0]):
        return result
    limit = _deadline
    _cut_inside, _deadline = True, started + _READ_SECONDS
    try:
        found, also, reason = evaluate_command_string(command, dict(ctx))
    finally:
        _cut_inside, _deadline = False, limit
    denies = [f for f in found if f[0] == DENY]
    return both(result, (denies, also, reason)) if denies else result


def judge_reading(command, ctx, started):
    """`evaluate_command_string` for the whole command. One that holds a
    `${NAME:-x}` is judged twice: with each left as text, so a word in the
    default decides, and with each read as the value NAME has. Either may
    object. The guard can be wrong about a value -- `sudo` drops it, a file the
    command sources may set it -- so reading one never lifts what the text
    earned (Q507)."""
    global _operators, _deadline
    twice = _SECOND_LOOK_RE.search(command) is not None
    result = evaluate_whole(command, dict(ctx, twice=twice), started)
    findings, override, session_reason = result
    if not twice or session_reason is None and any(
            sev == DENY for sev, _r, _t in findings):
        return result
    _operators, _deadline = True, started + _READ_SECONDS
    try:
        more, also, reason = evaluate_whole(command, ctx, started)
    except Exception as error:  # noqa: BLE001 — what the text earned stands
        # Left to run on, the hook times out and the command goes through.
        late = isinstance(error, OutOfTime)
        if not late and (os.environ.get('PROD_GUARD_DEBUG') == '1'
                         or named_tool(command)):
            raise
        return findings + [(
            ASK, 'prod-guard: could not work out the `${NAME:-default}` values '
            'in this command%s; write the target out literally'
            % (' in time' if late else ''), ())], override, session_reason
    finally:
        _operators, _deadline = False, None
    return both(result, (more, also, reason))


# A backslash and what it takes: an octal, hex or Unicode number, `\cX`, or the
# one character after it. Inside double quotes the backslash is doubled.
_ESCAPE = re.compile(
    r'\\+(?:[0-7]{1,4}|x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}'
    r'|c.|.)', re.S)


def named_tool(command):
    """The first covered tool the text of `command` names, or None. Read
    without the lexer, for when judging it failed. An escape is read twice: as
    nothing, for `k\\ubectl`, and as the end of a word, for the `\\n` in
    `$'cd x\\nkubectl …'`. An `S` may come right before, for `env -Skubectl`."""
    texts = (re.sub(r'\\\n|["\'\\]', '', command),
             _ESCAPE.sub(' ', command))
    m = re.search(r'(?:(?<![\w-])|(?<=S))(?:%s)(?![\w-])' % '|'.join(
        sorted(map(re.escape, COVERED_TOOLS), key=len, reverse=True)),
        '\n'.join(texts))
    return m and m[0]


def judging_failed(command, mode, error):
    """The verdict on a command that names a covered tool and could not be
    judged: a deny, or a prompt where the command opens with the override."""
    tool = named_tool(command)
    if tool is None:
        return
    answered = mode != 'bypassPermissions'
    asked = answered and leading_override(
        command, 'PROD_GUARD_OVERRIDE', 'PROD_GUARD_SESSION_OVERRIDE')
    reason = unread_reason(
        'prod-guard', 'which names `%s`, so it cannot tell whether it changes '
        'production' % tool, error,
        'PROD_GUARD_OVERRIDE' if answered else None, asked)
    if not asked:
        try:
            reason = note_discarded_writes(reason, command)
        except Exception:  # noqa: BLE001 — the deny matters more than the note
            pass
    emit('ask' if asked else 'deny', reason)


def emit(decision, reason):
    print(json.dumps({'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': decision,
        'permissionDecisionReason': reason}}))


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return  # unparseable input: fail-open
    if data.get('tool_name') != 'Bash':
        return
    command = (data.get('tool_input') or {}).get('command') or ''
    if not command.strip():
        return
    if os.environ.get('PROD_GUARD_DISABLE') == '1':
        return

    ctx = {'cwd': data.get('cwd') or os.getcwd(), 'command': command}

    if data.get('hook_event_name') == 'PostToolUse':
        # The command RAN — so if PreToolUse downgraded a deny to an ask, the
        # human approved it. Record session grants for the explicit prod
        # targets it hit; nothing is ever emitted from this branch.
        if 'PROD_GUARD_SESSION_OVERRIDE' not in command:
            return
        findings, _, session_reason = judge(command, ctx)
        if session_reason is None:
            return
        targets = {t for sev, _r, gts in findings if sev == DENY and gts
                   for t in gts}
        record_session_grants(data.get('session_id'), targets, session_reason)
        return

    try:
        decide(data, command, ctx)
    except Exception as error:  # noqa: BLE001 — a silent hook lets it run
        if os.environ.get('PROD_GUARD_DEBUG') == '1':
            raise
        judging_failed(command, data.get('permission_mode'), error)


def decide(data, command, ctx):
    """Judge `command` and emit the verdict it earns, if any."""
    findings, override, session_reason = judge(command, ctx)
    if not findings:
        return  # nothing to object to: defer to normal permissions

    grantable = []
    if session_reason is not None:
        granted = load_session_grants(data.get('session_id'))
        # Drop deny findings whose explicit prod targets were ALL granted
        # earlier this session; what survives decides as usual.
        findings = [f for f in findings
                    if not (f[0] == DENY and f[2]
                            and all(t in granted for t in f[2]))]
        if not findings:
            return  # every finding covered by a session grant: silent defer
        grantable = sorted({t for sev, _r, gts in findings
                            if sev == DENY and gts for t in gts})

    severity = max(sev for sev, _r, _t in findings)
    # De-duplicate reasons while keeping order; cap so the prompt stays readable.
    reasons, seen = [], set()
    for sev, reason, _t in sorted(findings, key=lambda f: -f[0]):
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)
    reason = ' | '.join(reasons[:3])

    if severity == DENY and session_reason is not None:
        severity = ASK
        if grantable:
            grant_note = (
                'Approving records a session grant for target(s) %s: further '
                'PROD_GUARD_SESSION_OVERRIDE-prefixed commands against them '
                'in this session will not re-prompt (expires after %d h). '
                % (', '.join("'%s'" % t for t in grantable),
                   SESSION_GRANT_TTL // 3600))
        else:
            grant_note = (
                'No session grant applies here — only explicit production '
                'targets are session-grantable; ambient-context and '
                'shared-state-switch blocks confirm every time. ')
        reason = ('prod-guard: session override acknowledged '
                  '(PROD_GUARD_SESSION_OVERRIDE is set) — downgraded from '
                  'deny to a confirmation prompt. ' + grant_note + reason)
    elif severity == DENY and override:
        severity = ASK
        reason = ('prod-guard: override acknowledged (PROD_GUARD_OVERRIDE is '
                  'set) — downgraded from deny to a confirmation prompt. '
                  + reason)

    decision = 'deny' if severity == DENY else 'ask'
    # In bypassPermissions / full-auto mode there is no one to answer an ask;
    # deny blocks identically but feeds the reason back so the agent can
    # route around the target instead of stalling on an unanswerable prompt.
    if decision == 'ask' and data.get('permission_mode') == 'bypassPermissions':
        decision = 'deny'
    if decision == 'deny':
        reason = note_discarded_writes(reason, command)
    emit(decision, note_open_quote(reason, command))


if __name__ == '__main__':
    try:
        main()
    except Exception:  # noqa: BLE001 — fail-open on any infrastructure error
        if os.environ.get('PROD_GUARD_DEBUG') == '1':
            raise
        sys.exit(0)
