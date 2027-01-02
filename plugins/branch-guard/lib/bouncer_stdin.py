# ---------------------------------------------------------------------
# VENDORED COPY -- do not edit. Source: lib/bouncer_stdin.py
# Regenerate with: python3 scripts/sync-lib.py
# ---------------------------------------------------------------------
"""A script fed to a shell on stdin, rewritten as the `-c` string it amounts to.

A shell given no `-c` and no script operand reads its script from stdin, so
`bash <<< 'cmd'`, a heredoc into `bash` and `echo 'cmd' | bash` all run `cmd`
(Q378). Every guard already judges a `-c` body, each with its own reading of
the directory, the environment, the wrappers and the exit status around it.
`shell_stdin_as_c` hands them that form instead of a second kind of body, so
what a guard concludes about the script stays its own.

Only a script whose text is in the command is rewritten: a here-string's word,
a heredoc's body, or what a literal `echo` or `printf` writes down the pipe.
Anything else, and any text this module cannot read with confidence, comes
back as it was, which leaves the guard the verdict it had without it.

This file is vendored. The canonical copy is `lib/bouncer_stdin.py` at the
repository root; edit that one and run `make sync`.
"""
import os
import re

from bouncer_parse import (
    DUP, MAX_SUBST_DEPTH, PIPE_OPS, REDIR, SEPARATORS, _ansi_c_decode,
    _arith_end, _consume_heredoc_body_ex, _funsub_body_start,
    _scan_dollar_paren, _scan_heredoc_delim, _skip_balanced_parens,
    _skip_quoted, command_substitutions, coproc_start, lex,
    process_substitutions, strip_env_prefix, strip_sh_keywords, word_states,
)
from bouncer_wrappers import WRAPPER_VALUE_OPTS, wrapper_option

SHELLS = frozenset({'sh', 'bash', 'dash', 'zsh', 'ksh', 'mksh', 'ash'})
# Script operands that name the shell's own stdin.
STDIN_PATHS = frozenset({'/dev/stdin', '/dev/fd/0', '/proc/self/fd/0'})
SHELL_ARG_OPTS = frozenset({'--rcfile', '--init-file'})

# Wrappers that hand the command they run their own stdin, and how many
# operands of their own come before it. `xargs` reads stdin itself.
RUNNERS = {name: 0 for name in WRAPPER_VALUE_OPTS if name != 'xargs'}
RUNNERS.update(timeout=1, flock=1, taskset=1, chrt=1)

_OPS = tuple(sorted(SEPARATORS | REDIR | DUP | {'<>'}, key=len, reverse=True))
_STDIN_OPS = frozenset({'<', '<<', '<<<', '<&', '<>'})
_FD_RE = re.compile(r'[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\}')
_CANDIDATE_RE = re.compile(r'\b(?:%s)\b' % '|'.join(sorted(SHELLS)))
# An expansion or heredoc holding text of its own, and what a body needs
# escaped to say the same in double quotes: group 1 is an escape already.
_NESTED_RE = re.compile(r'`|<<|\$[({\[](?!\w+\})')
_HEREDOC_ESCAPE_RE = re.compile(r'(\\[$`\\\n])|["\\]')
_CONVERSION_RE = re.compile(r'%(?:%|[-+ #0]*[0-9]*(?:\.[0-9]+)?([A-Za-z]))')


class _Redirect:
    """One redirect: its operator, the fd it names ('' where none is
    written), and the spans of the whole thing, its target and its body."""

    def __init__(self, op, fd, start):
        self.op, self.fd, self.start = op, fd, start
        self.end = self.target = self.body = self.span = None
        self.quoted = self.strip_tabs = False


class _Command:
    """One simple command: the spans of its words, its redirects, and the
    operator and command directly ahead of it."""

    def __init__(self, before, prior):
        self.before, self.prior = before, prior
        self.words, self.redirects = [], []


def shell_stdin_as_c(cmd, depth=0):
    """``cmd`` with each shell that reads a literal script from stdin given
    that script as a `-c` string instead."""
    if not _CANDIDATE_RE.search(cmd) or not ('<' in cmd or '|' in cmd) \
            or depth > MAX_SUBST_DEPTH:
        return cmd
    try:
        cmd = _rewrite_substitutions(cmd, depth)
        commands = _scan(cmd)
        edits = [e for c in commands or () for e in _edits(cmd, c)]
    except RecursionError:
        return cmd
    return _apply(cmd, edits)


def _apply(text, edits):
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def _rewrite_substitutions(text, depth):
    """``text`` with the bodies of its outermost substitutions rewritten. One
    in a heredoc is left: a guard judges that body as a command of its own.
    A changed backtick body comes back as `$(…)`, since the scan unescaped
    it."""
    commands = _scan(text)
    if commands is None:
        return text
    masked, spans, edits = text, [], []
    for start, end in (r.span for c in commands for r in c.redirects if r.span):
        masked = masked[:start] + re.sub('[^\n]', ' ', text[start:end]) \
            + masked[end:]
    for body, (start, end) in zip(
            command_substitutions(masked, spans=spans), spans):
        new = shell_stdin_as_c(body, depth + 1)
        if new == body:
            continue
        if text.startswith('${', start):
            edits.append((_funsub_body_start(text, start), end - 1, new))
        else:
            edits.append((start, end, '$(%s)' % new))
    spans = []
    for body, (start, end) in zip(
            process_substitutions(masked, spans=spans), spans):
        new = shell_stdin_as_c(body, depth + 1)
        if new != body:
            edits = [e for e in edits if not start < e[0] < end]
            edits.append((start + 2, end - 1, new))
    return _apply(text, edits)


# ------------------------------------------------------------------ scanning

def _word_end(text, i):
    """The index past the word starting at ``text[i]``, or -1 when a quote or
    an expansion in it never closes."""
    n, start = len(text), i
    while i < n:
        c = text[i]
        if c in '<>' and text.startswith('(', i + 1):
            body, i = _scan_dollar_paren(text, i + 2)
            if body is None:
                return -1
        elif c == '(' and i > start and text[i-1] in '=?*+@!':
            i = _skip_balanced_parens(text, i)     # an array or an extglob
        elif c in ' \t\n;|&()<>':
            return i
        elif c in '\\\'"`$':
            i = _skip_quoted(text, i)
            if i < 0:
                return -1
        else:
            i += 1
    return n


def _scan(text):
    """The simple commands in ``text``, or None where it cannot be read."""
    commands, cur, i, n = [], _Command(None, None), 0, len(text)
    pending = []

    while i < n:
        c = text[i]
        if c in ' \t':
            i += 1
            continue
        if text.startswith('\\\n', i):
            i += 2
            continue
        if c == '#':
            i = text.find('\n', i)
            if i < 0:
                break
            continue
        if text.startswith('((', i):
            end = _arith_end(text, i)
            if end > 0:
                commands.append(cur)
                cur = _Command(')', cur)
                i = end
                continue
        op = next((o for o in _OPS if text.startswith(o, i)), None)
        if op in ('<', '>') and text.startswith('(', i + 1):
            op = None                              # a process substitution
        if op is None:
            end = _word_end(text, i)
            if end <= i:
                return None
            cur.words.append((i, end))
            i = end
            continue
        if op in SEPARATORS:
            if op == '\n' and cur.before in PIPE_OPS and not (
                    cur.words or cur.redirects):
                i += 1                             # a pipe continues past it
            else:
                commands.append(cur)
                cur = _Command(op, cur)
                i += len(op)
            if op == '\n':
                for r in pending:
                    end, closed = _consume_heredoc_body_ex(
                        text, i, r.target, r.strip_tabs)
                    body = text[i:end]
                    if closed:                     # drop the terminator line
                        body = body[:body.rstrip('\n').rfind('\n') + 1]
                    r.body, r.span = body, (i, end)
                    i = end
                pending = []
            continue
        fd, start = '', i
        if cur.words and cur.words[-1][1] == i and _FD_RE.fullmatch(
                text[slice(*cur.words[-1])]):
            start = cur.words.pop()[0]
            fd = text[start:i]
        r = _Redirect(op, fd, start)
        cur.redirects.append(r)
        i += len(op)
        if op == '<<':
            r.target, r.strip_tabs, r.quoted, i = _scan_heredoc_delim(text, i)
            if r.target:
                pending.append(r)
        else:
            while i < n and text[i] in ' \t':
                i += 1
            end = _word_end(text, i)
            if end <= i:
                return None
            r.target, i = (i, end), end
        r.end = i
    commands.append(cur)
    _drop_headers(text, commands)
    return commands


def _drop_headers(text, commands):
    """Start each command at the last place in it where bash starts one with no
    separator in front: a reserved word, or what a `coproc` runs."""
    toks, at = [], []
    for c in commands:
        toks.append(c.before or ';')
        toks += [text[start:end] for start, end in c.words]
        at += [(c, c.words, k) for k in range(len(c.words) + 1)]
    for i, t, state in word_states(toks):
        if state == 'head' and t == 'coproc':
            i = coproc_start(toks, i)
        elif state != 'gap':
            continue
        if i is not None:
            c, words, k = at[i - 1]
            c.words = words[k:]


# ------------------------------------------------------------------- reading

def _tokens(text, words):
    """The lexed word at each span, or None when one is not a single word."""
    out = []
    for start, end in words:
        got = _lexed(text[start:end])
        if len(got) != 1:
            return None
        out.append(got[0])
    return out


def _command_word(toks):
    """The index in ``toks`` of the word that runs, past keywords,
    assignments and wrappers, or None."""
    at = len(toks) - len(strip_env_prefix(strip_sh_keywords(toks)))
    while at < len(toks):
        name = os.path.basename(toks[at])
        if name not in RUNNERS:
            return at
        at += 1
        while at < len(toks) and toks[at].startswith('-') and toks[at] != '-':
            if name == 'command' and set('vV') & set(toks[at]):
                return None                        # names the command only
            used = wrapper_option(toks[at:], WRAPPER_VALUE_OPTS[name])[0]
            at += used
            if toks[at - used] == '--':
                break
        at += RUNNERS[name]
        while at < len(toks) and name in ('env', 'sudo', 'doas') \
                and '=' in toks[at]:
            at += 1
    return None


def _edits(text, command):
    """The edits that turn ``command`` into its `-c` form, or ()."""
    if not command.redirects and command.before not in PIPE_OPS:
        return ()
    toks = _tokens(text, command.words)
    at = _command_word(toks) if toks else None
    if at is None or os.path.basename(toks[at]) not in SHELLS:
        return ()
    edits, reads_stdin, noexec, i = [], False, False, at + 1
    while i < len(toks):
        t = toks[i]
        if t in ('-', '--') or len(t) < 2 or t[0] not in '-+':
            break
        word = command.words[i]
        i += 1
        if t.startswith('--'):
            if t in ('--help', '--version'):
                return ()
            i += t in SHELL_ARG_OPTS
            continue
        if 'c' in t:
            return ()
        for ch in t[1:]:
            if ch in 'oO':
                if ch == 'o' and toks[i:i + 1] == ['noexec']:
                    noexec = t[0] == '-'
                i += 1
            elif ch == 'n':
                noexec = t[0] == '-'
        if 's' in t:
            reads_stdin = True
            left = t.replace('s', '')
            edits.append(word + (left if len(left) > 1 else '',))
    if noexec or i > len(toks):
        return ()
    last = command.words[i - 1][1]
    if toks[i:i + 1] in (['-'], ['--']):
        edits.append(command.words[i] + ('',))
        i += 1
    if i < len(toks) and not reads_stdin:
        if toks[i] not in STDIN_PATHS:
            return ()                              # a script file
        edits.append(command.words[i] + ('',))
        i += 1
    script, dropped = _script(text, command)
    if not script or not ''.join(_lexed(script)).strip():
        return ()
    # What follows the string is its `$0` and arguments, so a `-s` operand
    # needs a name ahead of it to stay `$1`.
    operands = command.words[i:]
    argv = [command.words[at]] + operands if operands else []
    edits.append((last, last, ' '.join(
        [' -c', script] + [text[slice(*w)] for w in argv])))
    return edits + [w + ('',) for w in operands] + dropped


def _script(text, command):
    """(the script as one shell word, the edits that take it off stdin) for
    the text ``command`` reads on fd 0, or (None, ()). The last redirect of
    fd 0 wins, and any of them wins over a pipe."""
    source = next((r for r in reversed(command.redirects)
                   if r.op in _STDIN_OPS and r.fd in ('', '0')), None)
    if source is None:
        if command.before in PIPE_OPS:
            return _written(text, command.prior), []
        return None, ()
    edits = [(source.start, source.end, '')]
    if source.op == '<<<':
        return text[slice(*source.target)], edits
    if source.op != '<<' or source.body is None:
        return None, ()
    body = source.body
    if source.strip_tabs:
        body = re.sub(r'(?m)^\t+', '', body)
    body = body.strip('\n')
    if source.quoted:
        return _quote(body), edits + [source.span + ('',)]
    # The parent expands this one, so it stays for the guard to scan as any
    # other. The script goes in double quotes only for a guard to resolve the
    # parent's `$NAME` in it: a guard can misread a word that holds a `$(…)`
    # or a heredoc, or find no end to it.
    if '$' in _HEREDOC_ESCAPE_RE.sub('', body) and not _NESTED_RE.search(body):
        return '"%s"' % _HEREDOC_ESCAPE_RE.sub(_escape, body), []
    return _quote(_script_text(body)), []


def _lexed(text):
    try:
        return lex(text)
    except ValueError:
        return []


def _quote(text):
    return "'%s'" % text.replace("'", "'\\''")


def _escape(m):
    """A `"`, or a backslash the heredoc leaves alone, escaped for the
    double-quoted word that says the same."""
    return m.group() if m.group(1) else '\\' + m.group()


def _script_text(body):
    """An unquoted heredoc's body with the escapes bash removes from it gone,
    outside the substitutions it runs, which stay as they are written."""
    spans = []
    command_substitutions(body, quotes=False, spans=spans)
    ends, out, i = dict(spans), [], 0
    while i < len(body):
        end = ends.get(i, i + 1)
        if body[i] == '\\' and body[i+1:i+2] and body[i+1] in '$`\\\n':
            out.append(body[i+1].strip('\n'))
            end = i + 2
        else:
            out.append(body[i:end])
        i = end
    return ''.join(out)


# ------------------------------------------------- what echo and printf write

def _written(text, command):
    """What a literal `echo` or `printf` writes to stdout, as one shell word
    whose expansions are still live, or None for any other command."""
    toks = _tokens(text, command.words)
    at = _command_word(toks) if toks else None
    if at is None or any(r.fd != '2' for r in command.redirects):
        return None
    name = os.path.basename(toks[at])
    words = [(t, text[slice(*w)])
             for t, w in zip(toks[at + 1:], command.words[at + 1:])]
    if name == 'echo':
        escapes = False
        while words and re.fullmatch('-[neE]+', words[0][0]):
            flags = words.pop(0)[0].replace('n', '')
            escapes = flags[-1] == 'e' if flags != '-' else escapes
        return '\\ '.join(_piece(w, _decode_echo if escapes else None)
                         for w in words) or None
    if name == 'printf':
        if words and words[0][0] == '--':
            words.pop(0)
        if not words or words[0][0].startswith('-'):
            return None
        return _printf(words[0], words[1:])
    return None


def _live(tok):
    """Whether ``tok`` holds a `$` or a backtick bash may expand."""
    held = {k for a, b, c in getattr(tok, 'quoted_runs', ())
            for k in range(a, b) if c in "'\\"}
    return any(c in '$`' and k not in held for k, c in enumerate(tok))


def _piece(word, decode):
    """A word echo or printf writes, its escapes read by ``decode``, or as
    they are written where that is None."""
    tok, raw = word
    if not decode or '\\' not in tok:
        return raw
    if _live(tok):                 # keep the expansion for the guard to read
        return re.sub(r'\\\\\\\\|\\\\?n',
                      lambda m: '\n' if m.group().endswith('n') else '\\\\', raw)
    return _quote(decode(tok))


def _decode(text, kept=''):
    """``text`` with the escapes a printf format reads decoded: the `$'…'`
    ones, less a backslash ahead of a character in ``kept``."""
    if kept:                                       # `\0nnn` holds four digits
        text = re.sub(
            r'(?s)\\(0[0-7]{0,3}|.)',
            lambda m: '\\%03o' % (int(m.group(1), 8) & 255)
            if m.group(1)[0] == '0'
            else '\\' * (m.group(1) in kept) + m.group(), text)
    return ''.join(map(_ansi_c_decode,
                       _PRINTF_RE.sub(_as_printf, text).split('\0')))


_PRINTF_RE = re.compile(r'(?s)\\(?:([0-7]{1,3})|[xuU]([0-9a-fA-F]+)|.)')


def _as_printf(m):
    """An escape `$'…'` reads another way. A zero ends that word, where a shell
    skips one on stdin, so it becomes a NUL to split at. `\\c` and `\\x{` are
    text."""
    octal, digits = m.groups()
    if m.group() in ('\\c', '\\x'):
        return '\\' + m.group()
    if octal and not int(octal, 8) & 255:
        return '\0'
    if digits:
        n = {'x': 2, 'u': 4, 'U': 8}[m.group()[1]]
        if not int(digits[:n], 16):
            return '\0' + digits[n:]
    return m.group()


def _decode_b(text):
    """The escapes `printf %b` reads."""
    return _decode(text, '\'"?')


def _decode_echo(text):
    """The escapes `echo -e` reads, which take an octal digit only after a
    `\\0`."""
    return _decode(text, '\'"?1234567')


def _printf(fmt, args):
    """What `printf` writes for ``fmt`` and ``args``, or None where a
    conversion's output is not in the text."""
    if _live(fmt[0]):
        return None if args else _piece(fmt, _decode)
    parts, last = [], 0
    for m in _CONVERSION_RE.finditer(fmt[0]):
        parts += [(None, fmt[0][last:m.start()]), (m.group(1), m.group())]
        last = m.end()
    parts.append((None, fmt[0][last:]))
    if any(kind and kind not in 'sbqdiu' for kind, _ in parts):
        return None
    out, args = [], list(args)
    while True:
        before = len(args)
        for kind, piece in parts:
            if kind:
                if args:
                    out.append(_piece(args.pop(0),
                                      _decode_b if kind == 'b' else None))
            elif piece:
                out.append(_quote('%' if piece == '%%'
                                  else _decode(piece)))
        if not args or len(args) == before:
            return ''.join(out) or None
