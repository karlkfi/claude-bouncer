# ---------------------------------------------------------------------
# VENDORED COPY -- do not edit. Source: lib/bouncer_parse.py
# Regenerate with: python3 scripts/sync-lib.py
# ---------------------------------------------------------------------
"""Shell-command parsing shared by the claude-bouncer guards.

Every guard in this marketplace answers a different question -- which files a
command touches, which branch it pushes to, which cluster it mutates, whether
its exit status survives, how long it holds the foreground -- but all five must
first agree on what the command *is*. They each grew their own copy of that
lexer, and the copies drifted: on 2026-08-20 workspace-guard and
exit-status-guard fixed the same heredoc bug, on the same day, with different
mechanisms and different residual gaps. This module is the single copy they now
share.

The rule for what lives here is deliberately narrow: a primitive belongs in this
module when the guards need it to behave IDENTICALLY. Tokenizing a command is
one such primitive. Deciding what a token means is not -- each guard keeps its
own segmentation and classification, because their contracts genuinely differ
(exit-status-guard needs the operator that joined two commands; foreground-guard
needs to know which segment was backgrounded). Sharing those would force one
guard's answer onto another's question.

Layers, in the order a command passes through them:

  raw string  -> strip_comments, strip_heredoc_bodies   (text bash never lexes)
              -> command_substitutions                   (bodies to recurse into)
              -> lex                                     (shlex, POSIX quoting)
  tokens      -> split_operator_runs, glue_dollar_paren  (operator repair)
              -> strip_env_prefix, strip_sh_keywords     (find the real argv[0])
              -> is_assignment, is_reserved_word         (bash's quote rule)

`lex` returns `QuotedStr` tokens, which carry how the word was written before
posix shlex stripped its quotes. Bash decides what a word IS before quote
removal, so that record is the only thing that can tell a `NAME=v` assignment
from a `'NAME=v'` the shell looks for as a program (Q170), or an `if` from
an `'if'` -- and posix shlex hands back the same string either way.

Fail-safe direction: a parse that cannot be completed returns less, never more.
`lex` raises ValueError on unbalanced quotes so callers defer rather than guess,
and an unterminated substitution or heredoc contributes nothing.

This file is vendored. The canonical copy is `lib/bouncer_parse.py` at the
repository root; `scripts/sync-lib.py` copies it into each plugin, and CI fails
if a copy has drifted. Edit the root copy, never a vendored one.
"""
import collections
import functools
import io
import itertools
import json
import re
import shlex
import sys
import time


# ---------------------------------------------------------------- constants

# `NAME=v` and `NAME+=v` are both assignments in command position -- `+=`
# appends rather than replaces, and bash decides it is an assignment either
# way. The `+` is part of the operator, never of the name, so anything
# recovering a name from the token goes through `split_assignment` (Q174).
#
# Command position also accepts `NAME[sub]=v`, which this does not match: bash
# matches a subscript's brackets by depth, so no regex finds the closing `]`.
# `is_assignment` walks it. What still matches here is the operand of a
# builtin or of `env`/`sudo`, which parse their own words.
ASSIGNMENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*\+?=')
NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*')

# The forms `split_assignment` reports; its docstring says what each means.
ASSIGN_PLAIN = 'plain'
ASSIGN_APPEND = 'append'
ASSIGN_SUBSCRIPT = 'subscript'

# Shell keywords that can precede the real command word in a compound statement.
SH_KEYWORDS = frozenset({
    'while', 'until', 'if', 'then', 'elif', 'else', 'do', 'done', 'fi',
    'case', 'esac', 'in', 'time', 'function', '!', '{', '}', '[[', ']]',
})

# Command separators and redirect operators, after shlex punctuation grouping.
# `|&` is bash's pipe-both-streams operator; omitting it splits `a |& b` into a
# `|` and a stray `&`, which reads as a backgrounded command that never ran.
SEPARATORS = {'|', '|&', '||', '&&', '&', ';', '\n', '(', ')'}
REDIR = {'>', '>>', '<', '<<', '<<<', '>|', '&>', '&>>'}
DUP = {'>&', '<&'}

PIPE_OPS = {'|', '|&'}
CHAIN_OPS = PIPE_OPS | {'&&', '||'}

# Each reserved word that opens a compound command, and the one that ends it.
_COMPOUND_ENDS = {'for': 'done', 'select': 'done', 'while': 'done',
                  'until': 'done', 'if': 'fi', 'case': 'esac', '{': '}',
                  '[[': ']]'}
END_OPS = {';', '\n', '&'}

# Every char shlex treats as punctuation. `\n` is included so a newline command
# boundary surfaces as its own token instead of being eaten as whitespace,
# merging the commands on either side.
PUNCT_CHARS = frozenset(';()<>|&\n')

# Longest-first, so `&&` is matched before `&` when splitting an operator run.
_OPERATORS = tuple(sorted(SEPARATORS | REDIR | DUP, key=len, reverse=True))

# Characters after which an unquoted `#` starts a comment, per bash: a `#` that
# begins a word. Mid-word (`file#1`) it is ordinary text.
COMMENT_PRECEDERS = frozenset(' \t\n;|&()<>')

# One escape pair, so a `\`-newline continuation is told from an escaped `\`.
_CONTINUATION_RE = re.compile(r'\\(.)', re.S)

# Backstop on substitution recursion. A command nested deeper than this is not
# analysed rather than risking unbounded work on a pathological input.
MAX_SUBST_DEPTH = 25

# The `last` value that leaves the scanner at a command position, where a `#`
# starts a comment -- what bash sees just inside a `$(` or a backtick.
SUBST_OPEN = '('
# How deep `strip_heredoc_bodies` looks ahead for each substitution's close.
# Every level reads what it holds again.
MAX_SCANNED = 8

# Reserved words after which bash reads another command, so a `case` following
# one is the keyword and not an argument (`if x; then case $y in ...`). Any
# other word ends command position: in `echo case`, `case` is a plain operand.
_CMD_POS_KEYWORDS = frozenset({
    'if', 'then', 'elif', 'else', 'while', 'until', 'do', 'time',
})

# Closers, after which bash still reads a reserved word: `fi then case ...`.
_CLOSE_KEYWORDS = frozenset({'fi', 'done', 'esac'})
_PUNCT_KEYWORDS = '!{}'

_WORD_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# What opens the subscript of `a[1]=x`, or of one in `a=([1]=x)`.
_SUBSCRIPTED_RE = re.compile(r'(?:[A-Za-z_][A-Za-z0-9_]*)?\[')

# The same, for the lexer deciding whether an assignment word can follow.
_ASSIGN_POS_KEYWORDS = _CMD_POS_KEYWORDS | {'!', '{'}


# -------------------------------------------------- raw-string preprocessing
def _skip_balanced_parens(text, start):
    """Step over a run of balanced parens beginning at ``start`` (a ``(``).

    Returns the index just past the matching close, or end-of-string on
    imbalance. Used to skip an extglob group; arithmetic is ``_arith_end``'s,
    since a quoted paren there counts for nothing.
    """
    i, n, depth = start, len(text), 0
    while i < n:
        c = text[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n

def _ansi_c_end(text, i):
    """The index just past the ANSI-C string ``$'…'`` opening at ``text[i]``,
    or -1 when ``text[i]`` opens none or it never closes.

    Inside one a backslash escapes the next character, ``'`` included, so
    ``$'\\''`` is a single apostrophe to bash. Read as an ordinary single quote
    it closed early and the next ``'`` opened a quoted run that inverted every
    quote after it (Q225). Callers check this only where bash would: outside
    double quotes, which leave ``$'`` literal.
    """
    if not text.startswith("$'", i):
        return -1
    i, n = i + 2, len(text)
    while i < n:
        if text[i] == '\\':
            i += 2
            continue
        if text[i] == "'":
            return i + 1
        i += 1
    return -1


_ANSI_C_SIMPLE = {'a': '\a', 'b': '\b', 'e': '\x1b', 'E': '\x1b', 'f': '\f',
                  'n': '\n', 'r': '\r', 't': '\t', 'v': '\v', '\\': '\\',
                  "'": "'", '"': '"', '?': '?'}
_ANSI_C_NUMERIC = (('x', 16, 2), ('u', 16, 4), ('U', 16, 8))


def _ansi_c_decode(body):
    """The string bash makes of the inside of ``$'…'``: ``\\n``, ``\\x41``,
    ``\\101``, ``\\u00e9`` and ``\\cA`` decode, an unknown escape keeps its
    backslash, and ``\\0`` ends the string. Driven on bash 5.3.15.

    Two read as U+FFFD: half of a surrogate pair, which Python cannot encode,
    so a guard that looked for the path would fail, and ``\\c`` before a
    character that is not ASCII, which bash splits into bytes."""
    out, i, n = [], 0, len(body)
    while i < n:
        c = body[i]
        if c != '\\' or i + 1 >= n:
            out.append(c); i += 1
            continue
        e = body[i + 1]
        if e in _ANSI_C_SIMPLE:
            out.append(_ANSI_C_SIMPLE[e]); i += 2
            continue
        if e in '01234567':
            j = i + 1
            while j < n and j < i + 4 and body[j] in '01234567':
                j += 1
            code = int(body[i + 1:j], 8) & 0xff
            if code == 0:
                break
            out.append(chr(code)); i = j
            continue
        if e == 'c' and i + 2 < n:
            c = body[i + 2]
            code = (0x7f if c == '?' else ord(c.upper()) & 0x1f) \
                if c.isascii() else 0xfffd
            if code == 0:
                break
            out.append(chr(code))
            i += 3 + (body[i + 2:i + 4] == '\\\\')
            continue
        if e == 'x' and body[i + 2:i + 3] == '{':     # `\x{2e}`, of any length
            digits = re.match('[0-9a-fA-F]*', body[i + 3:]).group()
            code = int(digits or '0', 16) & 0xff
            if code == 0:
                break
            out.append(chr(code)); i += 3 + len(digits)
            i += body[i:i + 1] == '}'
            continue
        for letter, base, width in _ANSI_C_NUMERIC:
            if e == letter:
                j = i + 2
                while j < n and j < i + 2 + width \
                        and body[j] in '0123456789abcdefABCDEF':
                    j += 1
                if j > i + 2:
                    code = int(body[i + 2:j], base)
                    if code == 0:
                        return ''.join(out)
                    out.append('\ufffd' if 0xd800 <= code <= 0xdfff
                               else chr(min(code, 0x10ffff)))
                    i = j
                    break
        else:
            out.append(c + e); i += 2
            continue
        if j == i + 2:                            # `\x` with no digits is text
            out.append(c + e); i += 2
    return ''.join(out)


def requote(text, commenters=''):
    """Rewrite what POSIX quoting cannot read the way bash does, so a lexer
    that knows only POSIX quoting reads the same words.

    Each ``$'…'`` becomes the single-quoted word it decodes to. Each backtick
    substitution becomes a double-quoted run holding it verbatim, so it stays
    one word with what is glued to it: bash parses its body separately, and
    split on whitespace and operators it reached a guard as fragments, each
    judged as a path or a command of its own (Q274). Only an unquoted one of
    either is rewritten: inside double quotes ``$'`` is text and a backtick
    span is already one word, inside single quotes everything is. A character
    in ``commenters`` at a word start skips to the newline, the way the
    caller's lexer will.

    Inside double quotes bash drops the backslash before `$`, a backtick and a
    newline, and the newline with it; POSIX shlex keeps all three, so a
    `bash -c "\\$X …"` body reached a guard as `\\$X …` and an escaped
    backtick substitution in one as text (Q322). They are dropped here.

    Inside double quotes bash parses a `$(…)`, backtick or `${…}` on its own,
    so a `"` inside one does not close the outer string. POSIX quoting closes
    it there, and on `"$(echo '"')"` the real closing `"` is then unbalanced
    and the lexer raises (Q257). On `"$(echo "it's")"` the `'` is left open and
    pairs with any later one, which hides the commands between them (Q520).
    Only then is each one copied with its `"` and `\\` escaped. Where the flat
    reading holds, it is kept: it spills a nested body's commands into the
    outer words, which is what judges a body nested past ``MAX_SUBST_DEPTH``.
    """
    spilled = []
    held = _requote(text, commenters, spilled)
    if spilled:
        return held
    flat = _requote(text, commenters)
    return flat if _shlex_balanced(flat, commenters) else held


def _close_trailing_escape(text, commenters=''):
    """``text`` with its last character doubled where that is a backslash
    escaping nothing. bash reads one there as itself, so `rm x \\` hands rm
    a last argument of `\\`, where posix shlex raises `No escaped character`
    and the guard would defer (Q349). Inside a quote that never closes it is
    left alone, since bash rejects that input too, and a backslash before a
    newline is not the last character, so a continuation is untouched."""
    if (text.endswith('\\') and not _shlex_balanced(text, commenters)
            and _shlex_balanced(text + '\\', commenters)):
        return text + '\\'
    return text


def _shlex_balanced(text, commenters):
    """Whether posix shlex reads ``text`` without `No closing quotation` or
    `No escaped character`. A commenter outside quotes ends the line for
    shlex, mid-word too."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '\\':
            if i + 1 >= n:
                return False
            i += 2
        elif c == "'":
            i = text.find("'", i + 1)
            if i < 0:
                return False
            i += 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == '\\' else 1
            if i >= n:
                return False
            i += 1
        elif c in commenters:
            i = text.find('\n', i)
            if i < 0:
                return True
        else:
            i += 1
    return True


def _ends_in_double(text, i, end):
    """Whether posix shlex, inside double quotes at ``i``, is inside them again
    at ``end``."""
    in_double = True
    while i < end:
        c = text[i]
        if c == '\\':
            i += 1
        elif c == '"':
            in_double = not in_double
        elif c == "'" and not in_double:
            i = text.find("'", i + 1)
            if not 0 <= i < end:
                return False
        i += 1
    return in_double


def _requote(text, commenters, spilled=None):
    """`requote`'s flat reading. With a list in ``spilled``, the one that holds
    each substitution in double quotes as text, and the list gains the start of
    each that the flat one ends outside them."""
    out, i, n = [], 0, len(text)
    in_double, arith_ends, hold = False, {}, spilled is not None
    while i < n:
        c = text[i]
        if c == '\\':
            if in_double and text[i+1:i+2] in ('$', '`', '\n'):
                out.append(text[i+1].strip('\n'))   # bash drops the `\` (Q322)
            else:
                out.append(text[i:i + 2])
            i += 2
            continue
        if in_double:
            end = -1
            if hold and (c == '`' or c == '$' and text[i+1:i+2] in ('(', '{')):
                end = _dq_expansion_end(text, i, arith_ends)
                # One that never closes takes in the rest, so bash runs none
                # of it, and a scan from each later one is a scan to the end.
                arith = arith_ends.get(i + 1, (0, 0))[1] if end < 0 else 0
                hold = end > 0 or arith > 0
                if arith > 0 and not _ends_in_double(text, i, arith):
                    end = arith                   # `"$((m "it's"))"` is a word
            if end > 0:                           # escaped to read as text (Q257)
                if not _ends_in_double(text, i, end):
                    spilled.append(i)
                out.append(text[i:end].replace('\\', '\\\\').replace('"', '\\"'))
                i = end
                continue
            out.append(c); i += 1
            in_double = c != '"'
            continue
        if c == '"':
            in_double = True
            out.append(c); i += 1
            continue
        if c == "'":
            j = text.find("'", i + 1)
            j = n if j < 0 else j + 1
            out.append(text[i:j]); i = j
            continue
        if c in commenters and (i == 0 or text[i - 1] in ' \t\n;|&()<>'):
            j = text.find('\n', i)
            j = n if j < 0 else j
            out.append(text[i:j]); i = j
            continue
        end = _ansi_c_end(text, i)
        if end > 0:
            out.append("'%s'" % _ansi_c_decode(text[i + 2:end - 1])
                       .replace("'", "'\\''"))
            i = end
            continue
        if c == '`':
            body, end = _scan_backticks(text, i + 1)
            if body is not None:
                out.append('"%s"' % text[i:end].replace('\\', '\\\\')
                           .replace('"', '\\"'))
                i = end
                continue
        out.append(c); i += 1
    return ''.join(out)


def _consume_heredoc_body(text, i, delim, strip_tabs):
    """Skip a heredoc body starting at ``i`` (first char after the command
    line's newline) up to and including the terminator line, or end-of-input.

    Body lines are compared RAW — no quote/expansion parsing — so an apostrophe,
    an unbalanced quote, `</div>`, or `func(` in the body can never affect the
    scan. A line equals the terminator when it is exactly ``delim`` (for
    ``<<-``, after stripping leading tabs). Returns the index just past the
    terminator's newline; on an unterminated body, ``len(text)`` (matching bash,
    which swallows to end-of-input)."""
    return _consume_heredoc_body_ex(text, i, delim, strip_tabs)[0]


def _consume_heredoc_body_ex(text, i, delim, strip_tabs):
    """``_consume_heredoc_body`` plus whether the terminator was actually found.

    Callers that judge a malformed command need the distinction: bash hands an
    unterminated body to the command as data, but a guard reading a command
    that could never have run this way may prefer to keep inspecting the text
    rather than assume the friendlier reading.
    """
    n = len(text)
    if i >= n or '\n' in delim or strip_tabs and delim[:1] == '\t':
        return n, False
    if strip_tabs:
        close = re.compile(r'\t*%s(?:\n|\Z)' % re.escape(delim))
        found = close.match(text, i) or re.compile(
            r'\n' + close.pattern).search(text, i)
        return (found.end(), True) if found else (n, False)
    if text.startswith(delim, i) and text[i+len(delim):i+len(delim)+1] in (
            '', '\n'):
        return min(i + len(delim) + 1, n), True
    at = text.find('\n%s\n' % delim, i)
    if at >= 0:
        return at + len(delim) + 2, True
    return n, text.endswith('\n' + delim) and n - len(delim) > i

def strip_comments(cmd):
    """Remove unquoted `#` comments and fold backslash-newline continuations.

    shlex's built-in comment handling swallows the comment AND its trailing
    newline, merging the next line into the commented line's segment; it also
    starts a comment at a mid-word `#` (`file#1`), which bash does not. So
    comments are stripped here with bash's actual rule and shlex's own comment
    processing is disabled. The newline that ends a comment is kept.

    A continuation is dropped outright, the way POSIX joins a continued line
    before tokenizing. `tokenize` makes a newline a command boundary, so one
    left in place splits an `&&` chain written across lines into two statements
    and the chain reads as a `;` sequence (#8). This branch is the one place
    this function diverges from workspace-guard's copy, which has no equivalent.

    An assignment's subscript is text, since bash reads `FOO[a #b]=x`
    as one word and no comment starts inside it (Q217), but for a `$(…)` in
    it, which is a list. So is one in a `(( … ))`. Only a subscript
    followed by `=` or `+=` is, because outside an assignment bash does start
    one there.

    The close of a `$(…)`, `<(…)`, `>(…)` or `$((…))` does not end a word, so
    a `#` straight after one is text: bash reads `$(a)#b` as one word, where
    `(a)#b` ends a subshell (Q264). Each opener's close is found with the
    substitution scanner and only a close found that way joins the word.

    A backtick substitution is copied whole, in or out of double quotes, since
    bash ends a comment in `` `true # c` `` at the closing backtick (Q254). So
    is a `$(…)` or a `${…}` in double quotes, where a `"` inside it does not
    end the outer string (Q257). A copied body's own comments are the
    caller's, when it recurses into the body.

    The word of an unquoted `${…}` is text, so the `#` in `${x:- #}` stays,
    but a `$(…)`, `<(…)` or `>(…)` in it is a list whose comments go, and so
    is a funsub `${ …; }`: left in, the `'` of `${x:-<(a # it's⏎)}` opens a
    quote that hides the rest of the command (Q514).

    An extglob group is text to its balanced close, and its close does not
    end a word: bash 5.3 prints `@(a #b)`, `@(a|#b)` and `@(a)#b` whole (Q293).
    A `!(` in command position is a negated subshell instead, which is what
    bash runs it as unless `shopt -s extglob` has run. Inside `[[ … ]]` a `#`
    still starts a comment after a blank or a grouping `(`; only in a `=~`
    operand is one not after a blank text, as in `[[ a =~ (#x) ]]`. A `[[`
    opens a test only in command position; `echo [[` is a word. Holding
    the whole `[[` span instead keeps a comment bash strips, and a `'` in one
    then hides the lines after it. A `(( … ))` arithmetic command holds no
    comment either: `(( 1 #2 )); id` fails its arithmetic and runs `id`. bash
    reads `((` as one only when its two closes are adjacent; `((cmd) #c` is
    two subshells, and the `#` there starts a comment. A `$((…))` in one of
    those lists is a word as a `${…}` is; elsewhere the `#` in `$((1 #2))` is
    still read as a comment (Q482).
    """
    out = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    closes = set()        # indices of the `)` that close a substitution
    glued = -1            # len(out) just past such a `)`
    quiet = 0             # no comment before this index: an extglob group
    sums = 0              # the end of a `$((…))`, where `*(` multiplies
    dbracket = False      # inside `[[ … ]]`
    regex = None          # a `=~` operand: None, 'op', 'next', paren depth
    arith_ends, ends = {}, {}
    word = None           # True directly in a `${…}`, the `quoted` its close
                          # was found with in a `$((…))`, None in a list
    spans = []            # (end, state to restore) of each span walked into
    while i < n:
        while spans and i >= spans[-1][0]:
            quiet, word, dbracket, regex = spans.pop()[1]
            in_single = in_double = False
        c = cmd[i]
        if in_single:
            out.append(c)
            in_single = c != "'"
            i += 1
            continue
        if regex is not None and not in_double and i >= quiet:
            regex = _regex_step(regex, cmd, i)
        if not in_double and c == "'":
            in_single = True
            out.append(c); i += 1
            continue
        end = -1 if in_double else _ansi_c_end(cmd, i)
        if end > 0:
            out.append(cmd[i:end]); i = end
            continue
        if c == '\\' and i + 1 < n:                # escape survives both modes
            if cmd[i+1] == '\n':                   # continuation -> one logical line
                i += 2
                continue
            out.append(cmd[i:i+2]); i += 2         # `\ ` opens no word (Q324)
            continue
        if in_double:
            end = _dq_expansion_end(cmd, i, arith_ends)
            if end < 0 and cmd.startswith('$((', i):
                end = arith_ends[i + 1][1]
                end = end if end > 0 and not _ends_in_double(cmd, i, end) else -1
        elif c == '`':
            end = _scan_backticks(cmd, i + 1)[1]
        elif cmd.startswith('${', i):
            end = _brace_end(cmd, i, ends)
            if end > 0 and (word is not None or i >= quiet):
                spans.append((end, (quiet, word, dbracket, regex)))
                word = None if _funsub_at(cmd, i) else True
                quiet, dbracket, regex = end if word else 0, False, None
                end = -1
        else:
            end = -1
        if end > i + 1:                            # copied whole (Q254)
            out.append(_CONTINUATION_RE.sub(
                lambda m: '' if m.group(1) == '\n' else m.group(0), cmd[i:end]))
            i = end
            continue
        if c == '"':
            in_double = not in_double
            out.append(c); i += 1
            continue
        end = -1
        if spans and (word is not None or i >= quiet) and not in_double \
                and cmd.startswith('$((', i - 1):
            quoted = bool(word)
            end = _memoized(ends, ('a', i, quoted),
                            _arith_end_steps(cmd, i, quoted))
        if end > 0 and cmd.startswith('))', end - 2):
            closes.add(end - 1)
            spans.append((end, (quiet, word, dbracket, regex)))
            quiet, word = end, quoted
        elif c == '(' and not in_double and i and cmd[i-1] in (
                '$' if word is False else '$<>'):      # `1 <(2)` compares
            body, end = _memoized(ends, ('p', i + 1),  # `$((` nests in it
                                  _scan_dollar_paren_steps(cmd, i + 1))
            if body is not None:
                closes.add(end - 1)
                if word is not None:
                    spans.append((end, (quiet, word, dbracket, regex)))
                    quiet, word = 0, None
        at_word = (not out or out[-1] in COMMENT_PRECEDERS) and len(out) != glued
        if not in_double and i >= quiet:
            if i >= sums and cmd.startswith('$((', i - 1):
                sums = _memoized(ends, ('a', i, False),
                                 _arith_end_steps(cmd, i, False))
            if c == '(' and i and cmd[i-1] in '?*+@!' and i >= sums and not (
                    cmd[i-1] == '!' and _at_command_start(out[:-1])):
                quiet = _skip_balanced_parens(cmd, i)       # extglob group
                closes.add(quiet - 1)
            elif at_word and cmd.startswith('((', i) and _arith_end(cmd, i) > 0:
                spans.append((_arith_end(cmd, i),           # `(( … ))`
                              (quiet, word, dbracket, regex)))
                quiet, word = spans[-1][0], False
            if at_word and cmd[i+2:i+3] in ('', ' ', '\t', '\n'):
                if cmd.startswith('[[', i):
                    dbracket = dbracket or _command_position(cmd, i, closes)
                elif dbracket and cmd.startswith('=~', i):
                    regex = 'op'
            if dbracket and regex is None and at_word \
                    and cmd.startswith(']]', i) \
                    and cmd[i+2:i+3] in ('', ' ', '\t', '\n', ';', '&', '|', ')'):
                dbracket = False
        if not in_double and c == '#' and at_word and i >= quiet \
                and not (isinstance(regex, int) and out[-1] not in ' \t\n'):
            stop = spans[-1][0] - 1 if spans else n
            while i < stop and cmd[i] != '\n':     # keep the newline itself
                i += 1
            continue
        m = _WORD_RE.match(cmd, i) if at_word and not in_double else None
        if m and cmd[m.end():m.end() + 1] == '[':
            end = _subscript_end(cmd, m.end())   # `FOO[a #b]=x` (Q217)
            if end > 0 and cmd.startswith(('=', '+='), end) and i >= quiet:
                spans.append((end, (quiet, word, dbracket, regex)))
                quiet, word = end, False
        out.append(c)
        if i in closes:
            glued = len(out)
        i += 1
    return ''.join(out)

def _at_command_start(out):
    """Whether the text in ``out`` leaves the next word in command position:
    nothing yet, or a separator or an opening `(` or `{` before any blanks."""
    text = ''.join(out).rstrip(' \t')
    return not text or text[-1] in ';&|(\n{'

_COMMAND_WORDS = frozenset(('!', '{', 'coproc', 'do', 'elif', 'else', 'if',
                            'then', 'time', 'until', 'while'))

def _command_position(text, i, closes=()):
    """Whether a word at ``i`` in raw ``text`` is in command position: after a
    separator, a `(`, a `)` that ends a case pattern, or a reserved word that
    is itself in command position, so `if ! [[` opens a test and `echo [[`
    does not (Q346). A name counts before a `{` or `[[` body when `function`
    or `coproc` leads it. ``closes`` holds the index of each `)` that closes a
    substitution or an extglob group, after which the word is an argument."""
    after, need = '[[', None      # the word just passed; what must lead it
    while True:
        j = i
        while j and (text[j-1] in ' \t' or text[j-2:j] == '\\\n'):
            j -= 1 if text[j-1] in ' \t' else 2
        if not j or text[j-1] in ';&|\n(':
            return need is None
        if text[j-1] == ')':
            return need is None and j - 1 not in closes
        k = j
        while k and text[k-1] not in ' \t\n;&|()<>':
            k -= 1
        word = text[k:j]
        if need:
            if word not in need:
                return False
            need = None
        elif word == '-p':
            need = ('time',)
        elif word not in _COMMAND_WORDS:
            if after not in ('{', '[['):
                return False
            need = ('function', 'coproc')
        after, i = word, k

def _regex_step(state, text, i):
    """The `=~` operand state after ``text[i]``, for the `[[` comment rule:
    'op' on the operator, 'next' once a blank follows it, then the paren depth
    until a blank at depth 0 ends the operand (None). A caller steps it ahead
    of its quote and substitution branches, since those start an operand too.
    An extglob `(` is not counted, since the scanners skip its group whole."""
    c = text[i]
    if state == 'op':
        return 'next' if c in ' \t\n' else 'op'
    if c in ' \t\n':
        return None if state == 0 else state
    depth = 0 if state == 'next' else state
    opens = c == '(' and not (i and text[i-1] in '?*+@!')
    return depth + opens - (c == ')' and depth > 0)

def _scan_heredoc_delim(text, i):
    """Read a heredoc delimiter at ``i`` -- the index just past the ``<<``.

    Returns ``(delim, strip_tabs, quoted, end)``, ``end`` being just past the
    delimiter word. ``quoted`` records whether any quoting appeared in it,
    which is bash's expansion switch: `` <<'EOF' `` makes the body literal
    where `` <<EOF `` leaves its ``$(…)`` live. An empty ``delim`` arms
    nothing, matching bash on a ``<<`` with no word after it.

    Both raw-string scanners need this grammar -- ``strip_heredoc_bodies`` to
    drop the body, ``_scan_dollar_paren`` to step over it -- so it lives here
    once. Two copies would be two readings of where a body starts.
    """
    n = len(text)
    strip_tabs = False
    if i < n and text[i] == '-':
        i += 1
        strip_tabs = True
    while i < n and text[i] in ' \t':             # optional space before delim
        i += 1
    chars = []
    quoted = False                                # any quoting -> literal body
    while i < n and text[i] not in ' \t\n;|&()<>':
        d = text[i]
        end = _ansi_c_end(text, i)
        if end > 0:                               # `<<$'EOF'` ends at `EOF`
            quoted = True
            chars.append(_ansi_c_decode(text[i + 2:end - 1]))
            i = end
        elif d == "'":
            quoted = True
            i += 1
            while i < n and text[i] != "'":
                chars.append(text[i]); i += 1
            if i < n:
                i += 1
        elif d == '"':
            quoted = True
            i += 1
            while i < n and text[i] != '"':
                if text[i] == '\\' and i + 1 < n:
                    chars.append(text[i+1]); i += 2
                    continue
                chars.append(text[i]); i += 1
            if i < n:
                i += 1
        elif d == '\\' and i + 1 < n:
            quoted = True
            chars.append(text[i+1]); i += 2
        else:
            chars.append(d); i += 1
    return ''.join(chars), strip_tabs, quoted, i

def strip_heredoc_bodies(cmd, expanded=None, unterminated=None,
                         own_level_only=False, bodies=None, places=None,
                         keep_process=False):
    """Remove heredoc body text from the raw command string, before shlex.

    Bash slurps everything between the newline after a `<<WORD` / `<<-WORD`
    redirection and a line equal to WORD as literal stdin data. That body can
    hold anything — apostrophes, `</div>`, `func(`, an odd number of quotes —
    none of it shell syntax. Left in place, shlex either mis-tokenizes it (body
    text becomes phantom commands / file arguments) or, on an unbalanced quote,
    aborts the *entire* parse with ``ValueError`` so a real outside-workspace
    redirect on the command line goes unchecked (issue 83).

    Stripping the body from the RAW string up front (like ``strip_comments``)
    keeps shlex's input to shell syntax only. The `<<WORD` operator and its
    delimiter stay on the command line, so the redirect handling in
    ``files_in_command`` and the `<<`-delimiter skip there are unchanged; a
    trailing `<<EOF > out` redirect still parses. The body and its terminator
    line are dropped — which is what lets literal variable propagation stay live
    across a heredoc (Q67): no body line ever reaches the group loop.

    Command-line quote state is tracked so a `<<` inside a quoted string is not
    mistaken for a heredoc. A `$(…)` or backtick body opens a FRESH quote
    context, as it does in bash, so a heredoc inside one is found even when the
    substitution itself sits in double quotes — the shape a multi-paragraph
    commit message takes (``git commit -F "$(cat <<'MSG' … MSG\n)"``). Tracked
    flat, the enclosing `"` hid that `<<`, the body survived into shlex, and an
    odd number of `"` in it aborted the parse of the WHOLE command, so a
    guarded outside-workspace path later on the line went unchecked (issue 169).
    The `(` depth of each context is counted so a subshell's `)` does not end
    the substitution early. An unquoted `#` comment is skipped for `<<`
    detection (its text is left for ``strip_comments`` to remove). Arithmetic
    `$((a<<b))` / `((a<<b))` regions hold none of their own — their `<<` is a
    shift, not a redirection, so they never arm a bogus delimiter. A `<<`, `#`
    or newline in a `${…}` is text as well, `${x:-<<E}` being one word. Either
    may hold a substitution that has one: `${x:-$(cat <<E …)}` (Q486). `<<<`
    here-strings are a distinct operator and never match. A `<<` with no
    delimiter word arms nothing; an unterminated body swallows to end-of-input,
    both matching bash.

    Pass a list as ``unterminated`` to collect the bodies whose terminator line
    never appeared, quoted or not. Bash swallows such a body to end-of-input and
    hands it over as data, which is what this function does; a guard that would
    rather keep judging text from a command that could never have run this way
    reads them back out and scans them itself.

    Every body is dropped either way; pass a list as ``expanded`` to also
    collect, in order, the raw text of the ones whose delimiter carries no
    quote and no backslash (`` <<EOF ``, not `` <<'EOF' ``). That is bash's own
    expansion rule — a quoted delimiter makes the body literal, an unquoted one
    leaves `$(…)` live — so the command-substitution scan in ``analyze_command``
    sees exactly the bodies bash would evaluate (Q35). They come back separately
    rather than left in the returned string because a body is data, not syntax:
    inline, the apostrophe in a `don't` would open a quote for the rest of the
    scan and hide a live `$(…)` after it, in that body or on a later command
    line (Q50).

    Pass ``own_level_only`` to consume only the bodies armed at the top level of
    ``cmd`` and copy a substitution's own heredocs through untouched. A caller
    re-scanning the raw string for substitution bodies needs both halves: the
    top level's data gone, since an apostrophe in one opens a quoted run that
    swallows the rest of the scan, and each body whole, since its terminator is
    what lets the next strip disarm it cleanly (Q119). A funsub is copied
    through whole for the same reason (Q357). A ``<(…)`` counts as the top
    level's own unless ``keep_process`` is set. The returned string is
    not itself re-strippable — the top level's own `<<WORD` comes back disarmed,
    as it does by default — so re-scan the bodies, never the result. The default
    strips every level, because the callers that hand it to shlex need all of it
    gone.

    Pass a list as ``bodies`` to collect ``(body, quoted)`` for EVERY heredoc
    consumed, in order, whatever its delimiter's quoting. ``expanded`` reports a
    subset — the unquoted ones — so it cannot be counted against the `<<WORD`
    operators the tokenizer still sees: one quoted heredoc earlier in the string
    shifts every later body by one. A caller pairing a body with the command it
    was written on needs the full sequence to index into (Q169), and a list
    passed as ``places``, which collects the index in the returned string just
    past the `<<` of each. Counting the `<<` tokens does not pair them: one in
    arithmetic or in a `${…}` has no body.

    A line's bodies start after the newline that ends it, and a newline inside a
    substitution is not that one: the body of `cat <<F $(a⏎b)` starts after the
    `)`. So each substitution's close is looked up as it opens, with the
    scanners that find its body.
    """
    if '<<' not in cmd:
        return cmd
    out = []
    i, n = 0, len(cmd)
    in_single = in_double = False
    last = ''                                     # last emitted char (word start)
    pending = []                                  # (delim, strip_tabs) in order
    depth = 0                                     # unclosed `(` in this context
    brace, outer = 0, False                       # in a `${…}` before `brace`,
                                                  # opened with `outer` in_double
    arith = set()                                 # the `brace`s of arithmetic
    closes = {}                                   # `_arith_end`'s, each (quoted, end)

    def arith_close(at, quoted=False):
        if closes.get(at, (None,))[0] is not quoted:
            closes[at] = quoted, _arith_end(cmd, at, quoted, closes)
        return closes[at][1]

    ends = {}                                     # `_brace_end`'s memo
    stack = []                                    # (term, in_double to outer)
    whole = True                                  # until one never closes
    # The default mode steps into a backtick span, so a '`' there may close one.
    openers = '$`<>' if own_level_only else '$<>'
    while i < n:
        c = cmd[i]
        if stack and isinstance(stack[-1][0], int) and i >= stack[-1][0]:
            end, in_double, pending, depth, brace, outer = stack.pop()
            in_single = False
            out.append(cmd[i:end+1]); last = 'x'; i = max(i, end + 1)
            continue
        if brace and i >= brace:                  # no quote in it outlasts it
            in_single, in_double, brace = False, outer, 0
        if in_single:
            out.append(c); last = c
            if c == "'":
                in_single = False
            i += 1
            continue
        if c == '\\' and i + 1 < n:               # escapes, quoted or not
            out.append(c); out.append(cmd[i+1]); i += 2
            if any(t == '`' for t, *_ in stack):  # bash halves `\\` there first
                last = cmd[i-1]
            elif cmd[i-1] != '\n':                # a continuation joins words
                last = c                          # `\ ` opens no word (Q324)
            continue
        end = _substitution_end(cmd, i, in_double) \
            if whole and c in openers and len(stack) < MAX_SCANNED and not (
                cmd.startswith('$((', i)
                and arith_close(i + 1, in_double) > 0) else -1
        whole = whole and end != 0
        if end > 0 and own_level_only and (
                keep_process or brace or c not in '<>'):
            out.append(cmd[i:end]); last = 'x'; i = end
            continue
        if end > 0:
            stack.append((end - 1, in_double, pending, depth, brace, outer))
            in_double = False; pending = []; depth = brace = 0
            j = _funsub_body_start(cmd, i) if cmd[i+1] == '{' else i + 2
            out.append(cmd[i:j]); last = SUBST_OPEN; i = j
            continue
        # A substitution body is parsed in its own quote context, so these two
        # openers are recognised whether or not a `"` is still open.
        if c == '$' and i + 2 < n and cmd[i+1] == '(' and (
                cmd[i+2] != '(' or arith_close(i + 1, in_double) < 0):
            stack.append((')', in_double, pending, depth, brace, outer))
            in_double = False; pending = []; depth = brace = 0
            out.append('$('); last = SUBST_OPEN; i += 2
            continue
        if c == '`':
            if stack and stack[-1][0] == '`':     # closes the body it opened
                _, in_double, pending, depth, brace, outer = stack.pop()
                out.append(c); last = c; i += 1
                continue
            stack.append(('`', in_double, pending, depth, brace, outer))
            in_double = False; pending = []; depth = brace = 0
            out.append(c); last = SUBST_OPEN; i += 1
            continue
        if cmd.startswith('${', i) and not _funsub_at(cmd, i):
            end = max(_brace_end(cmd, i, ends), 0)
            if brace and end:                     # its quotes are its own
                stack.append((end - 1, in_double, pending, depth, brace, outer))
            if end or not brace:
                brace, outer = end, in_double
        end = -1
        if in_double and cmd.startswith('$((', i):
            end, j = arith_close(i + 1, True), i + 3
            end = end if cmd.startswith('))', max(end, 1) - 2) else -1
        elif cmd.startswith('$[', i) and brace not in arith:
            end, j = _subscript_end(cmd, i + 1), i + 2
        if end > 0:                               # its quotes are its own too
            stack.append((end - 1, in_double, pending, depth, brace, outer))
            in_double = False; pending = []; depth = 0
            arith.add(end)
            brace, outer = end, False
            out.append(cmd[i:j]); last = '('; i = j
            continue
        if in_double:
            out.append(c); last = c
            if c == '"':
                in_double = False
            i += 1
            continue
        end = _ansi_c_end(cmd, i)
        if end > 0:
            out.append(cmd[i:end]); last = "'"; i = end
            continue
        if c == "'":
            in_single = True; out.append(c); last = c; i += 1
            continue
        if c == '"':
            in_double = True; out.append(c); last = c; i += 1
            continue
        if brace:
            if c in '<>' and cmd[i+1:i+2] == '(' and brace not in arith:
                stack.append((')', in_double, pending, depth, brace, outer))
                pending = []; depth = brace = 0
                out.append(cmd[i:i+2]); last = SUBST_OPEN; i += 2
                continue
            j = i + (3 if cmd.startswith('<<<', i) else 1)
            out.append(cmd[i:j]); last = c; i = j
            continue
        if c == '#' and (last == '' or last in COMMENT_PRECEDERS):
            while i < n and cmd[i] != '\n':       # comment: no `<<` detection
                out.append(cmd[i]); i += 1
            last = ')'                            # arbitrary non-word-start char
            continue
        m = _SUBSCRIPTED_RE.match(cmd, i) \
            if last == '' or last in COMMENT_PRECEDERS else None
        if m:                                     # `a[1<<2]=x` shifts too
            end = _subscript_end(cmd, m.end() - 1)
            if end > 0 and cmd.startswith(('=', '+='), end):
                arith.add(end)
                brace, outer = end, False
                out.append(m[0]); last = '['; i = m.end()
                continue
        end = arith_close(i) if cmd.startswith('((', i) else -1
        if end > 0:                               # `((…))` / `$((…))` arithmetic
            if not cmd.startswith('))', end - 2):  # never closes: runs none
                out.append(cmd[i:])
                break
            arith.add(end)
            brace, outer = end, False
            out.append('(('); last = '('; i += 2
            continue
        if c == '(':
            depth += 1                            # subshell — not our terminator
            out.append(c); last = c; i += 1
            continue
        if c == ')':
            if depth:
                depth -= 1
            elif stack and stack[-1][0] == ')':
                _, in_double, pending, depth, brace, outer = stack.pop()
            out.append(c); last = c; i += 1
            continue
        if c == '<' and i + 1 < n and cmd[i+1] == '<':
            if i + 2 < n and cmd[i+2] == '<':     # `<<<` here-string, not heredoc
                out.append('<<<'); last = '<'; i += 3
                continue
            delim, strip_tabs, quoted, end = _scan_heredoc_delim(cmd, i + 2)
            out += ('<<', cmd[i+2:end])
            i = end
            if delim:
                pending.append((delim, strip_tabs, quoted, len(out) - 1))
            last = 'x'
            continue
        if c == '\n':
            out.append('\n'); last = '\n'; i += 1
            if own_level_only and stack and stack[-1][0] in (')', '`'):
                continue
            while pending and i < n:
                delim, strip_tabs, quoted, piece = pending.pop(0)
                end, closed = _consume_heredoc_body_ex(
                    cmd, i, delim, strip_tabs)
                if bodies is not None:
                    bodies.append((cmd[i:end], quoted))
                if places is not None:
                    places.append(piece)
                if expanded is not None and not quoted:
                    expanded.append(cmd[i:end])
                if unterminated is not None and not closed:
                    unterminated.append(cmd[i:end])
                i = end
            continue
        out.append(c); last = c; i += 1
    if places:
        starts = [0, *itertools.accumulate(map(len, out))]
        places[:] = [starts[p] for p in places]
    return ''.join(out)


# ------------------------------------------- command substitution scanning

def _scan_case_pattern(text, start):
    """Scan a ``case`` pattern list from ``start`` to the ``)`` that ends it.

    Returns the index just past that ``)``, or ``None`` when the text runs out
    first. A leading ``(`` is bash's optional pattern opener and is consumed
    without nesting, so ``(a)`` and ``a)`` end at the same place; parens written
    INSIDE the pattern -- an extglob ``@(a|b)`` -- do nest.
    """
    i, n, depth = start, len(text), 0
    if i < n and text[i] == '(':
        i += 1
    in_single = in_double = False
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == '\\':
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == '\\':
            i += 2
            continue
        end = _ansi_c_end(text, i)
        if end > 0:
            i = end
            continue
        if c == "'":
            in_single = True
        elif c == '"':
            in_double = True
        elif c == '(':
            depth += 1
        elif c == ')':
            if depth == 0:
                return i + 1
            depth -= 1
        i += 1
    return None


def _trampoline(steps, memo=None):
    """Run a ``*_steps`` generator to its return value.

    Each one yields a nested scan it needs the result of, and is sent that
    result back, so a nested ``${`` or ``$(`` costs a list entry rather than
    a Python frame. Recursing, a thousand nested ``${y:-`` raised
    ``RecursionError`` and the hook exited 1, which Claude Code reads as no
    decision (Q337).

    A step may yield ``(key, steps)`` instead, and a key already run is
    answered from memory: every scan is a function of the text and its start,
    and rescanning each ``${`` that failed made every unclosed ``${x:-$(``
    level double the cost (Q370). Pass one dict as ``memo`` to keep those
    answers across calls over the same text.
    """
    stack, result = [(steps, None)], None
    memo = {} if memo is None else memo
    while True:
        try:
            nested = stack[-1][0].send(result)
        except StopIteration as done:
            key = stack.pop()[1]
            if key is not None:
                memo[key] = done.value
            if not stack:
                return done.value
            result = done.value
            continue
        key = None
        if isinstance(nested, tuple):
            key, nested = nested
            if key in memo:
                result = memo[key]
                continue
        stack.append((nested, key))
        result = None


def _memoized(memo, key, steps):
    """`_trampoline`'s answer for ``steps``, kept in ``memo`` under ``key`` as
    it keeps a nested scan's."""
    if key not in memo:
        memo[key] = _trampoline(steps, memo)
    return memo[key]


def _scan_dollar_paren(text, start):
    """Scan a ``$(`` body from ``start`` (just past ``$(``) to its matching ``)``.

    Returns ``(body, end)`` — the inner substring and the index just past the
    close — or ``(None, start)`` if no balanced terminator is found. Paren
    nesting, single/double quotes, and backslash escapes inside the body are
    tracked so a ``)`` inside a quoted string or a nested ``(…)``/``$(…)`` does
    not close early. Outside double quotes, quote tracking is flat (it does not
    recurse into nested substitutions); on the exotic input where that
    mis-locates the close, the body handed to shlex is unbalanced and analysis
    defers for it — fail-safe.

    A ``case`` clause is tracked too, because its pattern's ``)`` needs no
    opener: in ``$(case $x in a) cmd;; esac)`` the first ``)`` ends the pattern
    and only the last closes the substitution. Untracked, the body came back as
    ``case $x in`` and nothing the clause ran was ever scanned (Q81). Only bash
    3.2 agrees with that reading; 5.x and zsh run the clause. The parenthesised
    form ``(a)`` already worked, since its opener balanced the terminator, which
    is what kept the gap to the bare form.

    A heredoc body is stepped over rather than read (Q109). It is data to bash,
    so an apostrophe in one is text -- read as syntax it opened a quoted run
    that never closed, and the scan ran off the end and returned no
    substitution at all. ``strip_heredoc_bodies`` does not always get there
    first: inside a ``case`` clause its own context tracking ends the
    substitution at the pattern's ``)``, so the ``<<`` is never reached. A
    ``<<<`` here-string arms nothing, and ``((…))`` is stepped over whole so a
    shift is not mistaken for a redirection.

    Only a body whose terminator line is actually present is stepped over, and
    that is load-bearing rather than tidy. Callers run ``strip_heredoc_bodies``
    first, so by the time this sees a ``<<WORD`` the body is usually already
    gone and the operator is all that is left; eating to end-of-input there --
    which is what bash does to a genuinely unterminated body -- would swallow
    the ``)`` that closes the substitution and lose it entirely. Declining
    leaves the scan where it was, so the close is still found.

    ``case`` counts only in command position, so the operand in ``echo case``
    stays an operand -- mistaking one for the keyword would swallow the real
    close and drop a substitution that reads fine today. A ``)`` at depth 0
    still closes whatever the clause state says, which keeps a missed ``esac``
    costing nothing. ``esac`` likewise, so ``echo esac`` in a clause ends no
    clause. Command position reopens after ``!`` and ``{`` and after a closer
    -- ``}``, ``fi``, ``done``, ``esac`` -- as well as after the words in
    ``_CMD_POS_KEYWORDS``: missed there, the ``case`` in
    ``$( ! case a in a) cmd;; esac )`` was an operand and its pattern's ``)``
    closed the substitution before ``cmd``.

    A comment is stepped over to its newline, which is kept because it puts
    the next line in command position (Q230). Read as syntax, a ``)`` in the
    comment closed the substitution there and an apostrophe opened a quoted run
    that never closed. A ``#`` starts one only at a word start, as in
    ``strip_comments``, and the close of a ``$(…)``, ``$((…))``, ``<(…)`` or
    ``>(…)`` is not one: bash reads ``$(a)#b`` and ``<(a)#b`` as single words,
    where ``(a)#b`` ends a subshell.

    A ``${…}`` and a backtick span are stepped over whole (Q292), in double
    quotes too, where a quote inside one nests. bash reads a
    ``#`` in one as text, or ends its comment at the closing backtick, and a
    ``)`` in one closes nothing: ``"$(echo ${y:- #}; cmd)"`` and
    ``"$(echo `echo )`; cmd)"`` both run ``cmd``. A ``${`` that never closes
    leaves the substitution unterminated, since bash reads on to the end for
    its ``}``: ``echo $(echo ${x) ; cmd`` runs nothing (Q421). In double
    quotes it is read again with a ``'`` as text, as zsh 5.9 reads one there,
    since ``"$(cmd; echo "${x-it's}")"`` runs ``cmd`` in zsh. A nested
    ``$(…)`` in double quotes is scanned as a body of its own (Q325), so the
    ``"`` in ``"$(echo "$(echo ")")" ; cmd)"`` closes nothing. Its state is pushed on
    ``frames`` rather than recursed into, because any depth cap leaves a
    reading past it that misplaces the close. A ``$((…))`` there is stepped
    over to the close ``_arith_end`` finds, and one it reads as ``$( (`` is
    pushed like any ``$(`` (Q338).
    """
    return _trampoline(_scan_dollar_paren_steps(text, start))

def _scan_dollar_paren_steps(text, start, brace=False):
    i, n = start, len(text)
    in_single = in_double = False
    braces = 0 if brace else None   # open `{` groups in a funsub body
    cmd_pos = True        # bash reads a command just past the `$(`
    clauses = []          # one entry per open `case`: 'in' | 'pat' | 'body'
    pending = []          # heredoc delimiters armed, awaiting their bodies
    parens = []           # one per open `(`: what `pending` held outside a
                          # `$(`, `<(` or `>(`, or None for a plain `(`
    brk = True            # a `#` here would start a word, so a comment
    dollar = -2           # index of the last unquoted, unescaped `$`
    frames = []           # the state around each open double-quoted `$(`
    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == '\\':
                i += 2
                continue
            end = -1
            if c == '"':
                in_double = False
            elif text.startswith('$((', i):
                end = yield ('a', i + 1, True), _arith_end_steps(text, i + 1, True)
            if end < 0 and text.startswith('$(', i):
                frames.append((cmd_pos, clauses, pending, parens, brk, dollar,
                               braces))
                in_double = False
                cmd_pos = brk = True
                clauses, pending, parens, dollar = [], [], [], -2
                braces = None
                i += 2
                continue
            if text.startswith('${', i):
                end = yield ('b', i), _brace_end_steps(text, i)
                if end < 0:
                    end = yield ('z', i), _brace_end_steps(text, i, False)
                if end < 0:
                    return (None, start)
            if end < 0 and c == '`':
                end = _scan_backticks(text, i + 1)[1]
            i = max(end, i + 1)
            continue
        if c in ' \t\n':
            i += 1
            brk = True
            if c == '\n':
                cmd_pos = True
                while pending and i < n:          # bodies start after this line
                    delim, strip_tabs = pending.pop(0)
                    end, closed = _consume_heredoc_body_ex(
                        text, i, delim, strip_tabs)
                    if not closed:
                        break                     # see below -- not ours to eat
                    i = end
            continue
        if c == '#' and brk:
            while i < n and text[i] != '\n':      # keep the newline itself
                i += 1
            continue
        if clauses and clauses[-1] == 'pat':
            m = _WORD_RE.match(text, i)
            if m and m.group(0) == 'esac':        # `case $x in esac` -- no clauses
                clauses.pop()
                cmd_pos = True
                i = m.end()
                continue
            end = _scan_case_pattern(text, i)
            if end is None:
                return (None, start)
            clauses[-1] = 'body'
            cmd_pos = brk = True
            i = end
            continue
        if text.startswith('\\\n', i):           # joins the lines; `brk` holds
            i += 2
            continue
        brk = c in ';(<>|&'
        if c == '\\':
            i += 2
            continue
        end = _ansi_c_end(text, i)
        if end < 0 and text.startswith('${', i):
            end = yield ('b', i), _brace_end_steps(text, i)
            if end < 0:
                return (None, start)
        elif end < 0 and c == '`':
            end = _scan_backticks(text, i + 1)[1]
        if end > 0:
            cmd_pos = False
            i = end
            continue
        if c == "'":
            in_single = True
            cmd_pos = False
            i += 1
            continue
        if c == '"':
            in_double = True
            cmd_pos = False
            i += 1
            continue
        if c == ';':
            cmd_pos = True
            if clauses and clauses[-1] == 'body':
                for term in (';;&', ';;', ';&'):  # longest first
                    if text.startswith(term, i):
                        clauses[-1] = 'pat'
                        i += len(term)
                        break
                else:
                    i += 1
                continue
            i += 1
            continue
        m = _WORD_RE.match(text, i)
        if m:
            word = m.group(0)
            state = clauses[-1] if clauses else None
            if state == 'in':
                if word == 'in':
                    clauses[-1] = 'pat'
            elif word == 'esac':
                if state == 'body' and cmd_pos:
                    clauses.pop()
            elif word == 'case' and cmd_pos:
                clauses.append('in')
            cmd_pos = cmd_pos and (word in _CMD_POS_KEYWORDS
                                   or word in _CLOSE_KEYWORDS)
            i = m.end()
            continue
        if c == '(' and i + 1 < n and text[i+1] == '(':
            end = yield ('a', i, False), _arith_end_steps(text, i)
            if end > 0:                           # `((…))` / `$((…))` arithmetic
                brk = dollar != i - 1             # `$((1))#x` is one word
                i = end
                cmd_pos = False
                continue
        if c == '(':
            opens = dollar == i - 1 or text[i-1:i] in ('<', '>')
            parens.append(pending if opens else None)
            pending = [] if opens else pending
            cmd_pos = True
            i += 1
            continue
        if c == ')':
            if not parens and frames:
                (cmd_pos, clauses, pending, parens, brk, dollar,
                 braces) = frames.pop()
                in_double = True
                i += 1
                continue
            if not parens:
                if braces is not None:
                    return (None, start)          # `${ echo ); }`
                return (text[start:i], i + 1)
            outer = parens.pop()
            brk = outer is None                   # `$(a)#b` is one word too
            pending = pending if brk else outer
            cmd_pos = True
            i += 1
            continue
        if c == '<' and i + 1 < n and text[i+1] == '<':
            if i + 2 < n and text[i+2] == '<':    # `<<<` here-string, not heredoc
                i += 3
                continue
            delim, strip_tabs, _, i = _scan_heredoc_delim(text, i + 2)
            if delim:
                pending.append((delim, strip_tabs))
            cmd_pos = False
            continue
        if c == '$':
            dollar = i
        if braces is not None and cmd_pos and not parens and (
                c == '}' or c == '{' and text[i+1:i+2] in ('', ' ', '\t', '\n')):
            if c == '{':
                braces += 1
            elif braces:
                braces -= 1
            else:
                return (text[start:i], i + 1)     # `}b` closes too
        # only standing alone in command position: `echo {` and `!case` are words
        cmd_pos = c in '&|' or (cmd_pos and c in _PUNCT_KEYWORDS
                                and text[i+1:i+2] in ('', ' ', '\t', '\n'))
        i += 1
    return (None, start)

def _scan_backticks(text, start):
    """Scan a backtick body from ``start`` (just past the opening `` ` ``) to the
    next unescaped `` ` ``. Returns ``(body, end)`` or ``(None, start)`` when the
    body is unterminated."""
    i, n = start, len(text)
    while i < n:
        c = text[i]
        if c == '\\':
            i += 2
            continue
        if c == '`':
            return (text[start:i], i + 1)
        i += 1
    return (None, start)

def _brace_end(text, i, memo=None):
    """The index just past the ``}`` closing the ``${`` at ``text[i]``, or -1
    when it never closes.

    Driven on bash 5.3.15: quotes inside one quote a ``}``, outer double quotes
    or not (``"${x:-'}'}"`` prints ``'}'``), and a nested ``${``, ``$(`` or
    backtick holds its own. A bare ``{`` does not nest -- ``${x:-{a}`` ends at
    the first ``}``.

    A bash 5.3 funsub, ``${ list; }`` or ``${| list; }``, is a list rather
    than a parameter (Q357), so it is scanned as a ``$(…)`` body is and ends at
    the ``}`` standing in command position: ``${ echo }; }`` prints ``}``, and
    ``${ { echo a; }; }`` holds its own group.

    A walk that asks for every nested ``${`` passes one dict as ``memo``.
    """
    if memo and ('b', i) in memo:
        return memo[('b', i)]
    return _trampoline(_brace_end_steps(text, i), memo)

def _funsub_at(text, i):
    """Whether a funsub opens at ``text[i]``: ``${`` followed by a blank, a
    newline or ``|``. Before bash 5.3 the same text is a bad substitution."""
    return text.startswith('${', i) and text[i+2:i+3] in (' ', '\t', '\n', '|')

def _funsub_body_start(text, i):
    """Where the list of the funsub at ``text[i]`` starts: past the ``|`` of
    ``${|``, which substitutes ``$REPLY`` rather than the output."""
    return i + 3 if text[i+2:i+3] == '|' else i + 2

def _substitution_end(text, i, in_double):
    """The index just past the command or process substitution opening at
    ``text[i]``, 0 when it never closes, or -1 when none opens there."""
    if text[i] == '`':
        body, end = _scan_backticks(text, i + 1)
        return 0 if body is None else end
    if _funsub_at(text, i):
        return max(_brace_end(text, i), 0)
    if text[i+1:i+2] != '(' or not (
            text[i] == '$' or text[i] in '<>' and not in_double
            and text[i-1:i] not in ('<', '>', '&')):
        return -1
    if text.startswith('$((', i) and _arith_end(text, i + 1, in_double) > 0:
        return -1
    body, end = _scan_dollar_paren(text, i + 2)
    return 0 if body is None else end

def _brace_end_steps(text, i, squote=True):
    if _funsub_at(text, i):
        start = _funsub_body_start(text, i)
        body, end = yield ('f', start), _scan_dollar_paren_steps(
            text, start, brace=True)
        return -1 if body is None else end
    i, n = i + 2, len(text)
    in_double = False
    while i < n:
        c = text[i]
        if c == '\\':
            i += 2
            continue
        if c == '"':
            in_double = not in_double
            i += 1
            continue
        end = -1 if in_double or not squote else _ansi_c_end(text, i)
        if end > 0:
            pass
        elif c == "'" and not in_double and squote:
            end = text.find("'", i + 1) + 1 or -1
        elif text.startswith('$(', i):
            end = -1
            if text.startswith('$((', i):
                end = yield ('a', i + 1, True), _arith_end_steps(text, i + 1, True)
            if end < 0:
                end = (yield ('p', i + 2), _scan_dollar_paren_steps(text, i + 2))[1]
                end = -1 if end == i + 2 else end
        elif text.startswith('${', i):
            end = yield ('b' if squote else 'z', i), _brace_end_steps(
                text, i, squote)
        elif c == '`':
            end = _scan_backticks(text, i + 1)[1]
            end = -1 if end == i + 1 else end
        elif c in '<>' and text[i+1:i+2] == '(' and squote and not in_double:
            end = (yield ('p', i + 2), _scan_dollar_paren_steps(text, i + 2))[1]
        elif c == '}' and not in_double:
            return i + 1
        else:
            i += 1
            continue
        if end < 0:
            return -1
        i = end
    return -1

def _arith_end(text, i, quoted=False, ends=None):
    """The index just past the ``))`` closing the ``((`` at ``text[i]``, -1
    when bash reads the ``((`` as two parens instead, or ``len(text)`` when
    nothing closes it.

    bash decides by the delimiter, not by whether the text is arithmetic
    (Q338). It counts parens from past the ``((``, and the first ``)`` with
    none open to close ends the scan: followed by ``)`` it closes arithmetic,
    and followed by anything else the ``((`` was a subshell, or ``$(`` opening
    on one. Driven on bash 5.3.15, ``echo $((echo x))`` is an arithmetic error
    and ``echo $((1)+(2))`` runs ``(1)+(2)`` as a command. A paren in a quote,
    a backtick span or a nested ``$(…)`` is not counted (Q361), and one in a
    ``${…}`` is. Unquoted, a ``#`` starts no comment.

    Pass ``quoted`` for a ``$((`` in double quotes, an unquoted heredoc body
    or a ``${…}`` (Q375). bash scans one there twice, once as above and once
    reading a ``#`` after a blank as a comment to the newline, and it is
    arithmetic only when both scans close on the same ``))``. Driven on bash
    5.3.15, ``"$(( 1 # ))⏎) ; cmd)"`` and ``"$(( 1 # (⏎) ; cmd ))"`` both run
    ``cmd`` as ``$( (``. A ``#`` glued to a word, a ``(`` or a ``;`` is text,
    and so is one in a quote or a ``${…}``. In the comment a backslash takes
    the next character, so ``\\⏎`` continues it. A first scan that never closes is
    a parse error that runs nothing, so it is not scanned again.

    Pass a dict as ``ends`` to collect this close and every nested
    ``$((`` close found on the way, keyed by the ``((`` index, as
    ``(quoted, end)``.
    """
    return _trampoline(_arith_end_steps(text, i, quoted, ends))

def _arith_end_steps(text, i, quoted=False, ends=None):
    end = yield _arith_span_steps(text, i, quoted, ends)
    if quoted and 0 < end < len(text) and text.find('#', i, end) >= 0 and (
            yield _arith_span_steps(text, i, quoted, ends, True)) != end:
        end = -1
    if ends is not None:
        ends[i] = (quoted, end)
    return end

def _arith_span_steps(text, i, quoted, ends, comments=False, close=False):
    i, n = i + 2, len(text)
    depth, in_double = 0, False
    blank = False         # the last character was a blank, so `#` comments
    quiet = 0             # no comment starts before this index: a `${…}`
    while i < n:
        c = text[i]
        if comments and c == '#' and blank and i >= quiet:
            while i < n and text[i] != '\n':      # `\` takes the next one,
                i += 2 if text[i] == '\\' else 1  # a newline too
            continue
        blank = c in ' \t\n' and not in_double
        if c == '\\':
            i += 2
            continue
        if c == '"':
            in_double = not in_double
            i += 1
            continue
        end = -1 if in_double else _ansi_c_end(text, i)
        if end > 0:
            pass
        elif c == "'" and not in_double:
            end = text.find("'", i + 1) + 1 or n
        elif text.startswith('$(', i):
            end = -1
            if text.startswith('$((', i):
                q = quoted or in_double
                end = yield ('a', i + 1, q), _arith_end_steps(
                    text, i + 1, q, ends)
            if end < 0:
                end = (yield ('p', i + 2), _scan_dollar_paren_steps(
                    text, i + 2))[1]
                end = n if end == i + 2 else end
        elif text.startswith('${', i) and in_double:
            end = yield ('b', i), _brace_end_steps(text, i)
            end = n if end < 0 else end
        elif c == '`':
            end = _scan_backticks(text, i + 1)[1]
            end = n if end == i + 1 else end
        elif in_double or c not in '()':
            if comments and text.startswith('${', i) and i >= quiet:
                quiet = yield ('b', i), _brace_end_steps(text, i)
                quiet = n if quiet < 0 else quiet
            i += 1
            continue
        elif c == '(':
            depth += 1
            i += 1
            continue
        elif depth:
            depth -= 1
            i += 1
            continue
        elif close:
            return i + 1
        else:
            return i + 2 if text.startswith('))', i) else -1
        i = end
    return -1 if close else n

def _comment_comsub(text, i, braced=False):
    r"""The body bash runs, and the index past it, for a quoted ``$((`` at
    ``text[i]`` that a comment made a ``$( (``, or ``(None, i)``.

    bash reads that body with the comment rule of the scan that decided it,
    where a ``\`` takes the next character and a ``\⏎`` is dropped before
    the body is parsed. Driven on bash 5.3.15,
    ``"$(( 1 # \⏎ echo A ))⏎) ; echo RAN)"`` runs ``RAN`` and not ``echo A``,
    where ``"$( ( 1 # \⏎ echo A ))⏎) ; echo RAN)"`` runs ``echo A``.
    The ``\⏎`` goes in single quotes too, unless the ``$((`` is ``braced``:
    written in a ``${…}`` word rather than in double quotes inside one.
    """
    end = _trampoline(_arith_span_steps(text, i, True, None, True, True))
    if end < 0:
        return (None, i)
    out, j, quote = [], i + 2, ''
    while j < end - 1:
        c = text[j]
        if c == '\\' and (quote != "'" or not braced):
            if text[j+1:j+2] != '\n':
                out.append(text[j:j+2])
            j += 2
            continue
        if c in '"\'' and quote in ('', c):
            quote = '' if quote else c
        out.append(c)
        j += 1
    return (''.join(out), end)

def _dq_expansion_end(text, i, ends):
    """The index just past the ``$(…)``, backtick span or ``${…}`` opening at
    ``text[i]`` inside double quotes, or -1 when none opens or closes there.

    bash parses each on its own, so a ``"`` inside one does not close the
    outer string: ``"$(echo '"')"`` is one word. An arithmetic ``$((…))`` is
    left to the caller; a ``$((`` bash reads as ``$( (`` is not one.
    ``ends`` is a dict one walk over ``text`` keeps, as `_arith_end` fills it."""
    if text.startswith('$((', i):
        if ends.get(i + 1, (False,))[0] is not True:
            _arith_end(text, i + 1, True, ends)
        if ends[i + 1][1] > 0:
            return -1
    if text.startswith('$(', i):
        end = _scan_dollar_paren(text, i + 2)[1]
        return end if end > i + 2 else -1
    if text.startswith('${', i):
        return _brace_end(text, i)
    if text.startswith('`', i):
        end = _scan_backticks(text, i + 1)[1]
        return end if end > i + 1 else -1
    return -1

def _unescape_backticks(body, in_double):
    """The command bash runs for a backtick body: a backslash before a
    backtick, ``$`` or backslash is dropped, and before ``"`` too when the
    substitution sits in double quotes. Driven on bash 5.3.15, where
    ``echo `echo \\`cmd\\``` runs ``cmd`` (Q226)."""
    special = '`$\\"' if in_double else '`$\\'
    out, i, n = [], 0, len(body)
    while i < n:
        if body[i] == '\\' and i + 1 < n and body[i + 1] in special:
            out.append(body[i + 1]); i += 2
            continue
        out.append(body[i]); i += 1
    return ''.join(out)


def command_substitutions(text, quotes=True, spans=None, funsubs=None):
    """Extract the command-substitution bodies bash would evaluate in ``text``.

    Returns the inner command string of each ``$(…)`` and backtick ``` `…` ```
    substitution appearing in an UNQUOTED or DOUBLE-QUOTED context — the two
    contexts where bash performs command substitution. A substitution inside
    single quotes is a literal and is skipped, matching bash.

    A ``$((…))`` body expands the way an unquoted heredoc body does (Q362):
    driven on bash 5.3.15, ``echo $(( '$(cmd)' ))`` and
    ``echo "$(( 1 # $(cmd)⏎ ))"`` both run ``cmd``, and ``\\$(cmd)`` does not.
    So its substitutions are returned, with quotes and comments read as text.
    A ``$[…]`` body and an arithmetic command's ``((…))`` expand the same way
    (Q415): ``(( '$(cmd)' ))`` and ``echo $[ '$(cmd)' ]`` run ``cmd`` too.

    Scans the RAW command string, never the post-shlex tokens: shlex strips the
    quotes, losing the single-vs-double distinction that decides whether a
    ``$(…)`` even substitutes. Only the OUTERMOST substitutions are returned —
    a nested ``$(… $(…) …)`` is found by re-scanning the returned body (the
    caller recurses). A substitution with no balanced terminator before
    end-of-input contributes nothing (fail-safe: a possible missed offender,
    never a fabricated one).

    With ``quotes=False`` a ``'`` or ``"`` is ordinary text and every
    substitution is live. That is how bash reads an unquoted heredoc body —
    quoting does not apply inside one — so the apostrophe in a `don't` must not
    switch the scanner off for the rest of the body (Q50). Backslash still
    escapes the next character, matching the body's own rule that a backslash
    quotes a following `$`, backtick, backslash, or newline.

    With ``quotes`` on, an unquoted `#` at a word start begins a comment to the
    newline, and no substitution or quote opens inside one (Q258). Without it, a
    `$(` in a comment ran to a `)` lines later, hiding the lines between, and
    an apostrophe opened a quote that hid everything after it. The word rule is
    `strip_comments`'s: a `#` glued to a quote, an escape, or the close of a
    substitution or `<(…)` is text. So is one in a `${…}`, `$[…]`, `((…))` or
    assignment subscript, and in a heredoc body whose terminator is present.

    Pass a list as ``spans`` to also collect, in order, the ``(start, end)``
    half-open span each returned body's WHOLE substitution occupies in ``text``
    -- the `$` or opening backtick through the closing `)` or backtick. A caller
    that must know which directory was in force where a body sat needs a
    position: the body text alone cannot say, and two identical bodies written
    at different points in the string are indistinguishable without one (Q169).
    The span covers the substitution rather than the body so the caller can
    replace the whole construct, which is what keeps the body out of a tokenizer
    that would otherwise read its text as the enclosing command's own.

    A bash 5.3 funsub, ``${ list; }`` or ``${| list; }``, is returned like any
    other body (Q357). It alone runs in the CURRENT shell, so a `cd` in it
    moves the commands after it; pass a list as ``funsubs`` to collect, per
    returned body, whether it came from one.
    """
    bodies = []
    i, n = 0, len(text)
    in_single = in_double = False
    brk = True            # a `#` here would start a word, so a comment (Q258)
    quiet = 0             # no comment starts before this index
    parens = []           # one per open `(`: True for a `<(` or `>(`
    pending = []          # heredoc delimiters armed, awaiting their bodies
    dbracket = False      # inside `[[ … ]]`
    regex = None          # a `=~` operand: None, 'op', 'next', paren depth
    closes = set()        # indices of the `)` that end a word
    braced = 0            # inside a `${…}` before this index
    words = []            # a `${…}` in "…" or arithmetic: [its `}`, a "…" open
                          # in it, the arithmetic depth it opened at, outer aq]
    arith = []            # per open `$((`, `((` or `$[`: where its close is,
                          # quoted, outer aq, the index past it, brk after it
    aq = ''               # a quote opened in arithmetic, where it is text
    arith_ends = {}       # `_arith_end`'s closes, so nesting is scanned once
    while i < n:
        if arith and i >= arith[-1][0]:
            _, _, aq, i, brk = arith.pop()         # `$((1))#x` is one word
            continue
        q = quotes and not arith
        close = arith[-1][0] if arith else n + 1
        c = text[i]
        if words and i >= words[-1][0]:
            end, _, depth, outer = words.pop()
            if depth:
                aq = outer
            i = max(i, end + 1)
            continue
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if regex is not None and q and not in_double and i >= quiet:
            regex = _regex_step(regex, text, i)
        if c == '\\':                              # escapes next char (not in '')
            brk = brk and text[i+1:i+2] == '\n'    # a continuation joins words
            i += 2
            continue
        end = _ansi_c_end(text, i) if q and not in_double else -1
        if end > 0:
            brk = False
            i = end
            continue
        inword = words and words[-1][2] == len(arith) > 0
        if inword and not aq and (c == '"' or c == "'" and words[-1][1]):
            if c == '"':
                words[-1][1] = not words[-1][1]
            i += 1
            continue
        if arith and c in '"\'':
            aq = '' if aq == c else aq or c
            i += 1
            continue
        if q and c == "'" and not in_double:
            in_single = True
            brk = False
            i += 1
            continue
        if q and c == '"':
            if words:
                words[-1][1] = not words[-1][1]
            else:
                in_double = not in_double
            brk = False
            i += 1
            continue
        if c == '$' and _funsub_at(text, i):
            end = _brace_end(text, i)
            if end < 0 or end > close:
                if arith:                          # bash finds it unclosed too
                    i = close
                    continue
                break                              # unterminated -> stop
            bodies.append(text[_funsub_body_start(text, i):end - 1])
            if spans is not None:
                spans.append((i, end))
            if funsubs is not None:
                funsubs.append(True)
            brk = False
            i = end
            continue
        if (q and in_double or arith) and text.startswith('${', i):
            end = _brace_end(text, i)
            if 0 < end <= close:
                words.append([end - 1, False, len(arith), aq])
                aq = ''
                i += 2
                continue
        if c == '$' and i + 1 < n and text[i + 1] == '(':
            brk = False                            # `$(a)#b` is one word
            quoted = arith[-1][1] or bool(aq) or bool(inword and words[-1][1]) \
                if arith else (in_double or not quotes or i < braced)
            end = -1
            if text[i+2:i+3] == '(':
                if arith_ends.get(i + 1, (None,))[0] != quoted:
                    _arith_end(text, i + 1, quoted, arith_ends)
                end = arith_ends[i + 1][1]
            if end > close:
                i = close
                continue
            if end > 0:
                closes.add(end - 1)
                arith.append((end - 2, quoted, aq, end, False))
                aq = ''
                i += 3                             # its body expands (Q362)
                continue
            body = None
            if quoted and text[i+2:i+3] == '(' and _arith_end(text, i + 1) > 0:
                body, end = _comment_comsub(text, i, (q and (
                    words and not words[-1][1] if in_double else i < braced))
                    or (inword and not words[-1][1] and not aq))
            if body is None:
                body, end = _scan_dollar_paren(text, i + 2)
            if body is None or end > close:
                if arith:
                    i = close
                    continue
                break                              # unterminated -> stop
            closes.add(end - 1)
            bodies.append(body)
            if spans is not None:
                spans.append((i, end))
            if funsubs is not None:
                funsubs.append(False)
            i = end
            continue
        if c == '`':
            body, end = _scan_backticks(text, i + 1)
            if body is None or end > close:
                if arith:
                    i = close
                    continue
                break                              # unterminated -> stop
            bodies.append(_unescape_backticks(body, in_double))
            if spans is not None:
                spans.append((i, end))
            if funsubs is not None:
                funsubs.append(False)
            brk = False
            i = end
            continue
        if q and not in_double:
            if i >= quiet:                         # strip_comments' `[[` rule
                if brk and text[i+2:i+3] in ('', ' ', '\t', '\n'):
                    if text.startswith('[[', i):
                        dbracket = dbracket or _command_position(
                            text, i, closes)
                    elif dbracket and text.startswith('=~', i):
                        regex = 'op'
                if dbracket and regex is None and brk \
                        and text.startswith(']]', i) and text[i+2:i+3] in (
                            '', ' ', '\t', '\n', ';', '&', '|', ')'):
                    dbracket = False
            if c == '#' and brk and i >= quiet and not (
                    isinstance(regex, int) and text[i-1] not in ' \t\n'):
                while i < n and text[i] != '\n':   # keep the newline itself
                    i += 1
                continue
            end = _arith_command_end(text, i, closes) \
                if i >= quiet and not dbracket else -1
            if text.startswith('$[', i):
                end = _subscript_end(text, i + 1)
            if end > 0:                            # expands as `$((` does (Q415)
                arith.append((end - 1 - (c == '('), i < braced, aq, end,
                              c == '('))
                aq = ''
                brk = False
                i += 2
                continue
            end = _comment_free_end(text, i, brk)
            if text.startswith('${', i):
                braced = max(braced, end)
            quiet = max(quiet, end)
            if c == '(':
                parens.append(i > 0 and text[i-1] in '<>?*+@!')
            elif c == ')':
                brk = not (parens and parens.pop())    # `<(a)#b`, `@(a)#b` too
                if not brk:
                    closes.add(i)
                i += 1
                continue
            elif text.startswith('<<', i) and i >= quiet:
                if text.startswith('<<<', i):      # here-string, not heredoc
                    i += 3
                    brk = True
                    continue
                delim, strip_tabs, _, i = _scan_heredoc_delim(text, i + 2)
                if delim:
                    pending.append((delim, strip_tabs))
                brk = False
                continue
            elif c == '\n' and pending:            # a body is data, not syntax
                j = i + 1
                for delim, strip_tabs in pending:
                    j, closed = _consume_heredoc_body_ex(
                        text, j, delim, strip_tabs)
                    if not closed:
                        break
                    quiet = max(quiet, j)
                pending = []
        brk = c in COMMENT_PRECEDERS
        i += 1
    return bodies


def _arith_command_end(text, i, closes):
    """The index just past the ``))`` of an arithmetic command or a ``for ((``
    opening at ``text[i]``, or -1.

    Only a ``((`` in command position is one. Driven on bash 5.3.15,
    ``(( '$(cmd)' ))`` and ``for (( i='$(cmd)'; ; ))`` run ``cmd``, where
    ``cat <(( '$(cmd)' ))`` is a subshell in a process substitution and prints
    nothing of it, and so is ``[[ a == @(('$(cmd)')) ]]``.
    """
    if not text.startswith('((', i):
        return -1
    word = j = i
    while j and text[j-1] in ' \t':
        j -= 1
    if text[j-3:j] == 'for' and (j == 3 or text[j-4] in ' \t\n;&|('):
        word = j - 3
    if not _command_position(text, word, closes):
        return -1
    end = _arith_end(text, i)
    return end if end > 0 and text[end-2:end] == '))' else -1


def _comment_free_end(text, i, brk):
    """The index before which no comment can start, for a construct at ``i``.

    bash reads a `#` as text inside a `${…}` expansion, a `$[…]` or `((…))`
    arithmetic, and an assignment's subscript (`FOO[a #b]=x`, Q217), so
    :func:`command_substitutions` opens no comment there (Q258). Nor does it
    inside an extglob group, where a `(` or `|` starts no word: bash parses
    extglob syntax in `[[ … ]]` always and elsewhere once `shopt -s extglob`
    has run, which a raw string cannot tell. A `[[ … ]]` is not held whole,
    since a `#` after a blank there starts a comment (Q320). The scan still
    walks the span, since a `$(…)` inside one runs. Unterminated, the span
    runs to the end, which is the reading before comments were known.
    Returns ``i`` when no such construct starts at ``i``.
    """
    if text.startswith('${', i):
        end = _brace_end(text, i)
        return len(text) if end < 0 else end
    if text.startswith('$[', i):
        end = _subscript_end(text, i + 1)
        return len(text) if end < 0 else end
    if text.startswith('((', i) and text[i-1:i] != '$':
        end = _arith_end(text, i)
        if end > 0:
            return end
    if text.startswith('(', i) and i > 0 and text[i-1] in '?*+@!':
        return _skip_balanced_parens(text, i)      # an extglob group
    m = _WORD_RE.match(text, i) if brk else None
    if m and text.startswith('[', m.end()):
        end = _subscript_end(text, m.end())
        if end > 0 and text.startswith(('=', '+='), end):
            return end
    return i


def process_substitutions(text, spans=None):
    """Extract the ``<(…)`` and ``>(…)`` bodies bash would run in ``text``.

    The companion to :func:`command_substitutions`, which returns none of them:
    a process substitution is a separate process whose output (or input) is a
    file name, so a caller that judges what a body *returns* needs to know it
    came from one. bash performs it only unquoted -- `"<(x)"` is literal -- and
    never in a heredoc body, so there is no ``quotes`` switch.

    A ``<`` or ``>`` led by another ``<``, ``>`` or ``&`` is a redirect operator
    (`>>`, `&>`), and bash rejects the ``(`` after one, so it opens nothing. Only
    the OUTERMOST bodies are returned: a ``$(…)``, a funsub or a backtick
    substitution is stepped over whole, and a process substitution inside one is
    found when the caller recurses into that body. ``spans`` behaves as it does
    there.
    """
    bodies, ends = [], {}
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
        end = _ansi_c_end(text, i) if not in_double else -1
        if end > 0:
            i = end
            continue
        if c == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = not in_double
            i += 1
            continue
        if c == '$' and i + 1 < n and text[i + 1] == '(':
            end = _arith_end(text, i + 1) if text[i+2:i+3] == '(' else -1
            if end > 0:
                i = end
                continue
            body, end = _scan_dollar_paren(text, i + 2)
            if body is None:
                break
            i = end
            continue
        if c == '`':
            body, end = _scan_backticks(text, i + 1)
            if body is None:
                break
            i = end
            continue
        end = _brace_end(text, i, ends) if _funsub_at(text, i) else -1
        if end > 0:
            i = end
            continue
        if (c in '<>' and not in_double and i + 1 < n and text[i + 1] == '('
                and (i == 0 or text[i - 1] not in '<>&')):
            body, end = _scan_dollar_paren(text, i + 2)
            if body is None:
                break
            bodies.append(body)
            if spans is not None:
                spans.append((i, end))
            i = end
            continue
        i += 1
    return bodies



# ------------------------------------------------------------------- lexing

class QuotedStr(str):
    """A token, carrying how it was written before posix shlex stripped quotes.

    posix-mode shlex strips quotes, so `'kubectl --context $C'` and
    `"kubectl --context $C"` come back as the same string -- and for a shell's
    `-c` body those two mean opposite things about who expands `$C`. Subclassing
    `str` keeps every existing token consumer working unchanged; only the caller
    that needs the quoting reads an attribute.

    `quotes` is the set of quote characters the token was built from.
    `quoted_from` is the offset into the STRIPPED token at which quoting or
    escaping first appeared, or None when the word was written plain -- which
    is what :func:`is_assignment` needs and `quotes` cannot answer, quoting on
    the value side of an assignment being ordinary (`SP="/x"` assigns).

    `quoted_chars` counts the stripped characters read inside quotes, so a
    word with `quotes == {"'"}` and `quoted_chars == len(word)` was written
    wholly in single quotes, which `'a'$C` and `'a$C'` alone cannot tell
    apart. A character escaped inside double quotes counts as unquoted.

    `quoted_runs` holds a `(start, end, char)` for each run of the stripped
    token read inside quotes or after an escape, `char` being the quote or
    escape character, so a reader can tell which characters were written
    unquoted. An empty run is a quoted empty string, as in `"$X"''`.

    `glued` is whether an operator character followed with no whitespace
    between, which is the only thing separating bash's `2>f`, a redirect of
    fd 2, from `2 > f`, an argument `2` and a redirect of stdout. None means
    the lexer could not tell.
    """
    quotes = frozenset()
    quoted_from = None
    quoted_chars = 0
    quoted_runs = ()
    glued = False


class QuoteTrackingLexer(shlex.shlex):
    """shlex that records, per token, the quoting it was built from.

    `read_token` assigns the quote (or escape) character to `self.state` on
    entering a quoted run and leaves it on exit, so recording every assignment
    across one call names that token's quoting. `self.token` holds the stripped
    text accumulated so far at that moment, which makes its length the offset
    the quoting began at.
    """

    def __init__(self, *args, **kwargs):
        self._seen_quotes = set()
        self._quoted_from = None
        self._quoted_chars = 0
        self._quote_start = None
        self._runs, self._run = [], None
        self._cmd_pos = True      # an assignment word may stand here
        self._redir_target = False
        self._frames = []         # open `(` and `case` constructs
        self._after_time = ()
        self._requoted = False
        super().__init__(*args, **kwargs)

    def _get_state(self):
        return self._state

    def _set_state(self, value):
        # `state` also takes 'a', 'c', ' ' and None (end of file); only a quote
        # or escape character says anything about how the token was written.
        if value and value in getattr(self, 'quotes', ''):
            self._seen_quotes.add(value)
        if value and value in (getattr(self, 'quotes', '')
                               + getattr(self, 'escape', '')):
            if self._quoted_from is None:
                self._quoted_from = len(getattr(self, 'token', ''))
        quotes = getattr(self, 'quotes', '')
        inside = bool(value) and value in quotes
        if inside and self._quote_start is None:
            self._quote_start = len(getattr(self, 'token', ''))
        elif not inside and self._quote_start is not None:
            self._quoted_chars += (len(getattr(self, 'token', ''))
                                   - self._quote_start)
            self._quote_start = None
        at = len(getattr(self, 'token', ''))
        if self._run is not None and value != self._run[1]:
            self._runs.append((self._run[0], at, self._run[1]))
            self._run = None
        if value and self._run is None and value in (
                quotes + getattr(self, 'escape', '')):
            self._run = (at, value)
        self._state = value

    state = property(_get_state, _set_state)

    def read_token(self):
        if not self._requoted:
            # Deferred to the first read so the caller's `commenters` is set.
            self._requoted = True
            if isinstance(self.instream, io.StringIO) and not self.instream.tell():
                self.instream = io.StringIO(_close_trailing_escape(requote(
                    self.instream.getvalue(), self.commenters),
                    self.commenters))
        prefix = self._read_subscript() if self._cmd_pos else ''
        self._seen_quotes = set()
        self._quoted_from = None
        self._quoted_chars = 0
        self._quote_start = None
        self._runs, self._run = [], None
        if prefix and not self._word_continues():
            token = ''
        else:
            token = super().read_token()
            if token is None or token is self.eof:
                if not prefix:
                    return token
                token = ''
        out = QuotedStr(prefix + token)
        out.quotes = frozenset(self._seen_quotes)
        if self._quoted_from is not None:
            out.quoted_from = len(prefix) + self._quoted_from
        out.quoted_chars = self._quoted_chars
        out.quoted_runs = tuple((len(prefix) + a, len(prefix) + b, c)
                                for a, b, c in self._runs)
        # shlex parks the punctuation character that ended a word here. It is
        # private, so a release without it leaves `glued` unknown rather than
        # breaking `lex`; LexTests pins the attribute.
        pending = getattr(self, '_pushback_chars', None)
        out.glued = None if pending is None else bool(pending)
        if prefix and not token:
            out.glued = self._peek(1) in self.punctuation_chars
        self._track_cmd_pos(out)
        return out

    # bash keeps `NAME[...]` one word wherever an assignment can stand, however
    # many spaces, operators or quotes the subscript holds (Q217). shlex splits
    # on those first, so the subscript is read here from the raw text before
    # shlex sees it, and only in command position: `echo FOO[a;b]` is two
    # commands to bash. Driven on bash 5.3.15, where `FOO[a b]=x cat f`,
    # `FOO[$(echo ])]=x cat f` and `FOO["a]b"]=x cat f` each print f.

    def _raw_pos(self):
        """Where the next unread character sits in the text, or None when the
        stream cannot be repositioned."""
        if self.pushback or not hasattr(self.instream, 'getvalue'):
            return None
        pending = getattr(self, '_pushback_chars', None) or ()
        return self.instream.tell() - len(pending)

    def _peek(self, k):
        pos = self._raw_pos()
        return '' if pos is None else self.instream.getvalue()[pos:pos + k]

    def _read_subscript(self):
        pos = self._raw_pos()
        if pos is None or self.state != ' ':
            return ''
        text = self.instream.getvalue()
        while pos < len(text) and text[pos] in self.whitespace:
            pos += 1
        m = _WORD_RE.match(text, pos)
        if not m or text[m.end():m.end() + 1] != '[':
            return ''
        end = _subscript_end(text, m.end())
        if end < 0:
            return ''
        if getattr(self, '_pushback_chars', None):
            self._pushback_chars.clear()
        self.instream.seek(end)
        return text[pos:end]

    def _word_continues(self):
        c = self._peek(1)
        return bool(c) and c not in self.whitespace \
            and c not in self.punctuation_chars

    def _track_cmd_pos(self, tok):
        # One stack holds both: a `(` frame keeps the position to restore at
        # its `)`, so `diff <(true) FOO[a;b]` leaves FOO an operand, and a
        # `case` frame reads its patterns, whose closing `)` has no opener and
        # must not pop one -- `$(case x in x) :;; esac) FOO[a;b]` otherwise
        # ended the `$(` at the pattern.
        top = self._frames[-1] if self._frames else None
        punct = tok.quoted_from is None and tok \
            and all(c in PUNCT_CHARS for c in tok)
        if top and top[0] == 'case' and top[1] != 'body':
            self._track_case_head(top, tok, punct)
            return
        if punct:
            for c in tok:
                if c == '(':
                    self._frames.append(['(', self._cmd_pos])
                    self._cmd_pos, self._redir_target = True, False
                elif c == ')':
                    if self._frames and self._frames[-1][0] == '(':
                        self._cmd_pos = self._frames.pop()[1]
                    else:
                        self._cmd_pos = True
            if top and top[0] == 'case' and tok in (';;', ';&', ';;&'):
                top[1:] = ['pat', True, 0]
            if any(c in ';|\n' for c in tok) or tok in ('&', '&&'):
                self._cmd_pos, self._redir_target = True, False
            elif ('<' in tok or '>' in tok) and '(' not in tok:
                self._redir_target = True
            self._after_time = ()
            return
        if self._redir_target:
            self._redir_target = False
            return
        if tok.isdigit() and tok.glued:           # the fd of `2>f`
            return
        if tok in self._after_time and tok.quoted_from is None:
            self._after_time = ('--',) if tok == '-p' else ()
            return                                # `time -p -- FOO[a;b]=x cmd`
        if self._cmd_pos and is_reserved_word(tok):
            if tok == 'case':
                self._frames.append(['case', 'subject', False, 0])
                self._cmd_pos = False
                return
            if tok == 'esac' and top and top[0] == 'case':
                self._frames.pop()
                self._cmd_pos = False
                return
        self._after_time = ('-p', '--') if self._cmd_pos and tok == 'time' \
            and is_reserved_word(tok) else ()
        self._cmd_pos = self._cmd_pos and (
            is_assignment(tok) or (is_reserved_word(tok)
                                   and tok in _ASSIGN_POS_KEYWORDS))

    def _track_case_head(self, frame, tok, punct):
        """Read the words of a `case` before a clause body: the subject,
        `in`, and each pattern list up to the `)` that ends it. A frame is
        ``['case', state, at_pattern_start, paren_depth]``."""
        state = frame[1]
        self._cmd_pos = False
        if not punct:
            if state == 'subject':
                frame[1] = 'in'
            elif state == 'in' and is_reserved_word(tok) and tok == 'in':
                frame[1:] = ['pat', True, 0]
            elif state == 'pat' and frame[2] and is_reserved_word(tok) \
                    and tok == 'esac':
                self._frames.pop()
            elif state == 'pat':
                frame[2] = False
            return
        if state != 'pat':
            return
        for c in tok:
            if c == '(':
                if frame[2]:
                    frame[2] = False              # `(x)`: the optional opener
                else:
                    frame[3] += 1                 # an extglob's own parens
            elif c == ')':
                if frame[3]:
                    frame[3] -= 1
                else:
                    frame[1] = 'body'
                    self._cmd_pos = True
                    return
            elif c == '|':
                frame[2] = False


def _subscript_end(token, open_at):
    """The offset just past the `]` closing the subscript that opens at
    ``token[open_at]``, or -1 when nothing closes it.

    Depth-counted, because bash's own scan is: `FOO[a[0]]=x` is one subscript,
    and the first `]` at depth 0 closes, so `FOO[a]b]=x` and `FOO[]]=x` are
    command names that open no file. A `]` that is quoted, escaped, or inside
    a `$(…)`, `${…}` or backtick expansion does not count, so `FOO["a]b"]=x`,
    `FOO[a\\]b]=x` and `FOO[${x:-]}]=x` each close at their last `]`. Driven
    on bash 5.3.15.
    """
    depth, i, n = 0, open_at, len(token)
    while i < n:
        c = token[i]
        if c in '\\\'"`$':
            i = _skip_quoted(token, i)
            if i < 0:
                return -1
            continue
        if c == '[':
            depth += 1
        elif c == ']':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _skip_quoted(text, i, quoted=False):
    """Step over the escape, quoted run or expansion starting at ``text[i]``.

    Returns the index just past it, or -1 when it never closes. A `$` that
    opens nothing is one character, as it is to bash, and so is the `$` of a
    `$'` inside double quotes.
    """
    n, c = len(text), text[i]
    if c == '\\':
        return min(i + 2, n)
    if text.startswith("$'", i):
        return _ansi_c_end(text, i)
    if c == "'":
        j = text.find("'", i + 1)
        return j + 1 if j >= 0 else -1
    if c == '`':
        body, end = _scan_backticks(text, i + 1)
        return -1 if body is None else end
    if c == '"':
        i += 1
        while i < n:
            if text[i] == '"':
                return i + 1
            if text[i] in '\\`$' and not text.startswith("$'", i):
                i = _skip_quoted(text, i, True)
                if i < 0:
                    return -1
                continue
            i += 1
        return -1
    end = _arith_end(text, i + 1, quoted) if text.startswith('$((', i) \
        else -1
    if end > 0:
        return end
    if text.startswith('$(', i):
        body, end = _scan_dollar_paren(text, i + 2)
        return -1 if body is None else end
    if text.startswith('${', i):
        depth, i = 0, i + 1
        while i < n:
            if text[i] in '\\\'"`$':
                i = _skip_quoted(text, i, True)
                if i < 0:
                    return -1
                continue
            if text[i] == '{':
                depth += 1
            elif text[i] == '}':
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return -1
    return i + 1


def assignment_end(token):
    """The offset just past the `=` of an assignment word, or -1 for a word
    bash reads as a command name.

    Three spellings, driven on bash 5.3.15: `NAME=v`, `NAME+=v`, and
    `NAME[sub]=v` with or without the `+`. The subscripted one is peeled like
    the others -- `FOO[0]=x cat f` prints f whether or not FOO is an array --
    so a reader behind it is a reader whose operands count.

    In command position `QuoteTrackingLexer` hands over the subscript as
    written, quotes and all, so `FOO["a]b"]=x`, `FOO[a b]=x` and
    `FOO[$(echo ])]=x` arrive whole and close where bash closes them (Q217).
    Elsewhere the token is shlex's, quotes already removed.
    """
    m = NAME_RE.match(token)
    if not m:
        return -1
    i = m.end()
    if i < len(token) and token[i] == '[':
        i = _subscript_end(token, i)
        if i < 0:
            return -1
    if i < len(token) and token[i] == '+':
        i += 1
    if i < len(token) and token[i] == '=':
        return i + 1
    return -1


def is_assignment(token):
    """Whether bash would set a variable from `token` in command position.

    `assignment_end` alone answers this for a raw word and not for a shlex
    token, because bash decides what a word IS before it removes the quotes:
    `'SP=/x'` looks for a program named `SP=/x`, fails, and leaves `SP` alone
    (Q170). Quoting anywhere in the name or on the `=` disarms the assignment;
    quoting after it does not, so `SP="/x"` and `SP='/x'` still assign -- which
    is how every break-glass reason with a space in it is written.

    `quoted_from` and that end are both offsets into the same stripped token,
    which is what makes comparing them well-founded. A per-word "was this
    quoted" flag cannot stand in, `QuotedStr.quotes` included: `SP='/x'`
    carries a quote and assigns, so only where the quoting starts separates it
    from `'SP=/x'`.

    A plain `str` carries no such record, so it is read as written plain, the
    pre-Q170 behaviour. What that costs depends on the reader. An override
    armed on a word bash would not have assigned gets no more than writing it
    plainly would; a variable a later expansion reads resolves to a value bash
    never set, which is fail-open. Provenance survives slicing, reordering and
    `glue_dollar_paren`, whose append moves no offset, and dies at a rebuild
    that changes the text: `substitute_vars` returns a new `str` for a token
    carrying `$`, and prod-guard's `expand_argv` rebuilds every token. So
    decide what a word is on the token the lexer produced, and carry the record
    only through a rebuild that leaves the word's prefix intact. prod-guard
    reads command position above `expand_argv`, and workspace-guard decides
    its peels on the raw tokens (Q175).

    A subscript is the exception to "quoting before the `=` disarms": bash
    peels `FOO["0"]=x` and `FOO['a']=x`. So quoting that starts strictly
    inside the subscript still assigns. Whether it ran on past the `]` is not
    recorded, so `FOO["0]"=x`, a syntax error to bash 5.3.15, peels here too -- the
    over-peel direction, which reads a command that never runs.
    """
    end = assignment_end(token)
    if end < 0:
        return False
    quoted_from = getattr(token, 'quoted_from', None)
    if quoted_from is None or quoted_from >= end:
        return True
    open_at = NAME_RE.match(token).end()
    if token[open_at:open_at + 1] != '[':
        return False
    return open_at < quoted_from < _subscript_end(token, open_at) - 1


def is_reserved_word(token):
    """Whether bash would recognise `token` as one of `SH_KEYWORDS`.

    Quoting ANYWHERE in the word disarms it, which is stricter than the
    assignment rule above: a reserved word has no `=` for the quoting to sit
    after, so `'if'`, `"if"`, `\\if` and `i"f"` all look for a program named
    `if` and none of them start a conditional. Measured on bash 5.3: after
    `cd /tmp`, `'if' cd /etc` prints `if: command not found` and leaves the
    shell in `/tmp`, while `time cd /etc` -- the real reserved word -- does
    change directory.

    So `quoted_from`, not `QuotedStr.quotes`: `\\if` carries no quote
    character and is still not the keyword. A plain `str` carries no record
    and is read as written plain, the same fail-open direction
    `is_assignment` documents -- here it drops a word bash would have run,
    which for a caller looking past a prefix means finding a command that is
    not there.
    """
    return token in SH_KEYWORDS and getattr(token, 'quoted_from', None) is None


def is_operator(token, vocab):
    """Whether bash would read `token` as an operator drawn from `vocab`.

    Membership alone answers this for a raw operator run and not for a shlex
    token: `cat ';' f` produces a word whose TEXT is `;`, and a caller
    comparing it against `SEPARATORS` cuts the command there, so `cat` is left
    with no operands and `f` is read as a command name. For a guard reading
    operands that is a positive allow rather than a missed prompt -- and no
    file named `;` has to exist, since bash reports the missing operand and
    reads the rest (`cat: ;: No such file or directory`, then `f`, rc=1 on
    bash 5.3.15).

    So `quoted_from`, the same test `is_reserved_word` uses: quoting or
    escaping anywhere in the run makes it a word, and shlex never glues a
    quoted run to an adjacent real operator, so the record covers the whole
    token. A plain `str` carries no record and is read as written plain, the
    fail-open direction the two functions above document.

    Use it for the vocab test that decides whether a token IS an operator.
    Tests made *after* that decision -- which separator this is, whether a
    redirect is a dup -- read the text, since the quoting question is already
    settled.
    """
    return token in vocab and getattr(token, 'quoted_from', None) is None


def lex(text):
    """shlex-tokenize `text` with bash's quoting and operator grouping.

    Raises ValueError on unbalanced quotes; every caller treats that as "defer",
    because a command this function cannot read is one no guard should judge.

    shlex's own comment handling is disabled: it swallows the newline that ends
    a comment (merging the next line into the commented command) and starts a
    comment at a mid-word `#`, which bash does not. `strip_comments` has already
    applied bash's actual rule.
    """
    return list(_lexer(text))


def _lexer(text):
    lx = QuoteTrackingLexer(text, posix=True, punctuation_chars=';()<>|&\n')
    lx.whitespace_split = True
    lx.whitespace = lx.whitespace.replace('\n', '')
    lx.commenters = ''
    return lx


def split_operator_runs(tokens):
    """Split a glued operator-run token into its individual operators.

    shlex's `punctuation_chars` returns a run of adjacent operator characters
    as ONE token: `(cd x); …` tokenizes `);`, `((echo …` tokenizes `((`,
    `(…));` tokenizes `));`, a newline boundary glues as `;\\n`/`|\\n`/`\\n\\n`.
    None of those compound runs match the `SEPARATORS`/`REDIR`/`DUP` vocab the
    group-splitting loop keys on, so the command boundary is missed and the two
    commands merge into one group — the guarded command is then never isolated
    and the whole string defers (Q27), or (for newlines, Q18) the next line's
    tokens are read as file args.

    Splitting is applied ONLY to pure operator runs (every char in
    `PUNCT_CHARS`) that bash itself read as operators. Text is not enough --
    `cat ';;' f` is a word, and splitting it costs `cat` its operands -- so the
    `quoted_from` test is the one `is_operator` documents. Each run is consumed
    greedily longest-first against `_OPERATORS`, so
    `&>>` wins over `&>` over `&` and `<<<` over `<<`. Every single operator
    char is itself in `_OPERATORS`, so the run always fully decomposes into
    valid `SEPARATORS`/`REDIR`/`DUP` tokens with no leftover.
    """
    out = []
    for t in tokens:
        if not t or getattr(t, 'quoted_from', None) is not None \
                or not all(c in PUNCT_CHARS for c in t):
            out.append(t)
            continue
        i, n = 0, len(t)
        while i < n:
            for op in _OPERATORS:                 # longest-first greedy match
                if t.startswith(op, i):
                    out.append(op)
                    i += len(op)
                    break
            else:
                # Unreachable while PUNCT_CHARS == the single-char operators in
                # _OPERATORS (see the comment there). Kept as a total-function
                # guard: if that invariant ever drifts, emit the remainder as
                # one token and stop rather than spin — a merged group defers,
                # which is fail-safe, never a silent allow.
                out.append(t[i:])
                break
    return out

def glue_dollar_paren(tokens):
    """Re-attach a `(` to a preceding word ending in `$`.

    `(` is a punctuation char, so `$(cmd)` tokenizes as `$` + `(` + … — the
    lone `$` looks like a literal filename (bash treats a `$` not followed by
    a name/brace/paren as literal, see EXPANSION_RE) and the command
    substitution would slip through as an allow. Gluing makes the word `$(`,
    which EXPANSION_RE recognises as a runtime expansion, while the `(` is
    kept in the stream so group splitting (and checking of guarded commands
    *inside* the substitution) is unchanged.

    The glued word keeps its `QuotedStr` record (Q175). Appending leaves every
    offset into the word where it was, so `quoted_from` still says whether
    the word was an assignment as written: `'FOO='$(x)` is a command.
    """
    out = []
    for t in tokens:
        if t == '(' and out and out[-1].endswith('$'):
            word = out[-1] + '('
            if isinstance(out[-1], QuotedStr):
                word = QuotedStr(word)
                vars(word).update(vars(out[-1]))
            out[-1] = word
        out.append(t)
    return out


# What ends the word a `(` belongs to, and the ones whose `( )` holds words
# rather than a command: an array and the extended globs.
_DATA_PARENS = ('=', '?', '*', '+', '@', '!')
_WORD_PARENS = ('$', '$(', '<', '>') + _DATA_PARENS
_CASE_PARTS = ('case', 'pattern', 'clause')


def _is_plain(token):
    return getattr(token, 'quoted_from', None) is None


def _is_operator_run(token):
    return bool(token) and _is_plain(token) \
        and all(c in PUNCT_CHARS for c in token)


def coproc_start(tokens, i):
    """Index of the command the `coproc` at ``i`` runs, or None for no command.

    Bash reads a name after `coproc` only ahead of a compound command, so
    `coproc git push` runs `git`.
    """
    def opens(k):
        t = tokens[k] if k < len(tokens) else ''
        return _is_operator_run(t) and t[0] == '(' \
            or _is_plain(t) and t in _COMPOUND_ENDS
    k = i + 1
    if k >= len(tokens) or _is_operator_run(tokens[k]) and not (
            opens(k) or tokens[k] in REDIR or tokens[k] in DUP):
        return None
    named = not opens(k) and not _is_operator_run(tokens[k]) \
        and not tokens[k].endswith(_WORD_PARENS) and opens(k + 1)
    return k + named


def word_states(tokens, start=0):
    """``(index, token, state)`` for each token from ``start``, ``state`` being
    what bash lets that token be.

    `head` is the start of a command and `words` its operands. `gap` is a
    reserved word bash takes with no separator in front: `do` straight after
    `for NAME` or `select NAME`, and any of them straight after the `]]` that
    closes a test. `pattern` is a `case` pattern, with the `(` and `)` around
    it.

    ``around`` holds what each open `(` follows, and for each open `case` the
    part it is in: 'case' up to its `in`, 'pattern', then 'clause'. A `(` that
    is part of a word, as in `$(a)`, `<(a)` and `x=(a)`, has operands after its
    `)`.
    """
    state, around, subject = 'head', [], 0
    for i in range(start, len(tokens)):
        t = tokens[i]
        plain = _is_plain(t)
        if state == 'pattern' and plain and t == 'esac' \
                and tokens[i-1] not in ('(', '|'):
            state = 'head'
        if state == 'do' and plain and t == 'do' \
                or state == 'tested' and is_reserved_word(t):
            yield i, t, 'gap'
            state = 'head'
        else:
            yield i, t, state
        if state == 'test':
            if plain and t == ']]':
                state = 'tested'
        elif _is_operator_run(t):
            before = tokens[i-1] if i else ''
            for op in split_operator_runs([t]):
                inside, top = False, around[-1] if around else ''
                if top == 'pattern' and op == ')':
                    around[-1] = 'clause'
                elif top == 'clause' and before == ';' and op in (';', '&'):
                    around[-1] = 'pattern'
                elif op == '(' and (top != 'pattern'
                                    or before.endswith(_WORD_PARENS)):
                    negates = before == '!' and state == 'head'
                    around.append(before[-1:] if not negates
                                  and before.endswith(_WORD_PARENS) else '')
                elif op == ')' and top not in _CASE_PARTS:
                    inside = around and around.pop()
                top = around[-1] if around else ''
                state = 'pattern' if top == 'pattern' \
                    else 'words' if inside or op in REDIR or op in DUP \
                    or top == 'case' or top in _DATA_PARENS else 'head'
                before = op
        elif state == 'pattern':
            pass
        elif state == 'words' and around[-1:] == ['case'] and plain \
                and t == 'in' and i > subject:
            state = around[-1] = 'pattern'
        elif state == 'name':
            state = 'do'
        elif state == 'skip':
            state = 'head'
        elif state != 'head' or not plain:
            state = 'words'
        elif t in ('for', 'select'):
            state = 'name'
        elif t == '[[':
            state = 'test'
        elif t == 'function' or t == 'coproc' \
                and coproc_start(tokens, i) == i + 2:
            state = 'skip'
        elif t in ('case', 'in') or not (
                is_reserved_word(t) or t == 'coproc'
                or t in ('-p', '--') and tokens[i-1:i] in (['time'], ['-p'])):
            state = 'words'
            if t == 'case':
                around.append(t)
                subject = i + 1
        elif t == 'esac' and around[-1:] in (['pattern'], ['clause']):
            around.pop()


def missing_separators(tokens):
    """Indexes of the reserved words bash takes with no separator in front."""
    return [i for i, _, state in word_states(tokens) if state == 'gap']


def separate_keywords(tokens):
    """``tokens`` as a guard can split them into commands.

    A `;` goes in front of each of :func:`missing_separators`, since a guard
    would read the command behind such a word as an operand of the loop header
    or the test. Each `coproc X` becomes the `{ X & }` it means.
    """
    out = list(tokens)
    for i in reversed(missing_separators(tokens)):
        out.insert(i, ';')
    return _background_coprocs(out) if 'coproc' in out else out


def _background_coprocs(tokens):
    """``tokens`` with each `coproc [NAME] X` written as `{ X & }`.

    Both run X in a background subshell and have status 0. ``around`` holds
    what ends each compound the current token is inside, and '&' for a coproc,
    which ends at the first separator outside any compound of its own, or at a
    `then`, `do`, `else` or `elif` there.
    """
    given, tokens, joined = tokens, [], set()
    for t in given:
        parts = split_operator_runs([t])
        if not SEPARATORS.issuperset(parts):      # `<(` and `<>` stay whole
            joined.update(range(len(tokens) + 1, len(tokens) + len(parts)))
        tokens += parts
    out, around, held, skip, size = [], [], collections.Counter(), 0, 0

    def enter(end):
        around.append(end)
        held[end] += 1

    def leave(end):
        """Close the innermost ``end`` and every coproc on the way to it."""
        while around and (around[-1] == '&' or held[end]):
            last = around.pop()
            held[last] -= 1
            if last == '&':
                out.extend(('&', '}'))
            elif last == end:
                break

    for i, t, state in word_states(tokens):
        if i < skip:
            continue
        top = around[-1] if around else None
        if _is_operator_run(t) and state != 'test':
            if t == '(' and top == 'esac':
                pass                              # it may open a pattern
            elif t == '(':
                enter(')')
            elif t == ')' and top == 'esac':
                enter(';;')                       # a clause, after its pattern
            elif t == ')':
                leave(')')
            elif t not in REDIR and t not in DUP:
                leave(None)
                if t == ';' and around[-1:] == [';;'] \
                        and tokens[i+1:i+2] in ([';'], ['&']):
                    leave(';;')
        elif state != 'head' or not _is_plain(t):
            pass
        elif t == 'coproc':
            start = coproc_start(tokens, i)
            if start is not None:
                enter('&')
                out.append('{')
                skip = start
                continue
        elif t in _COMPOUND_ENDS and t != '[[':
            enter(_COMPOUND_ENDS[t])
        elif held[t]:
            leave(t)
        elif t in ('then', 'do', 'else', 'elif'):
            leave(None)
        if i in joined and len(out) == size:
            out[-1] += t
        else:
            out.append(t)
        size = len(out)
    return out + ['&', '}'] * held['&'] if skip else given


# ------------------------------------------- a quote that never closes (Q520)

# Past this the cut is not looked for, and every line is judged.
_CUT_SECONDS = 3


_reading = {'whole': False, 'cut': False}        # see `stricter_reading`


def stricter_reading(main):
    """Run a guard's ``main``, and print the verdict it reaches.

    Where ``main`` judged a part of a text, run it on all of it as well and
    print the stricter verdict. A construct this module misreads can leave a
    quote open that bash closes, and the commands cut with it all run. What
    that costs is a verdict on a command bash rejects.

    A PostToolUse call is read once: a guard records there what a prompt
    approved, and only the first reading is known to have been shown.
    """
    stdin, stdout = sys.stdin, sys.stdout
    try:
        given = stdin.read()
    except ValueError:                            # not UTF-8
        return

    def verdict():
        sys.stdin, sys.stdout = io.StringIO(given), io.StringIO()
        try:
            main()
            return sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = stdin, stdout

    _reading['cut'] = False
    out = verdict()
    if _reading['cut'] and '"PostToolUse"' not in given:
        _reading['whole'] = True
        try:
            out = max(out, verdict(), key=_strictness)
        except Exception:                         # the first one stands
            pass
        finally:
            _reading['whole'] = False
    stdout.write(out)


def _strictness(out):
    decision = json.loads(out)['hookSpecificOutput'].get(
        'permissionDecision') if out.strip() else None
    return {'allow': 0, 'ask': 2, 'deny': 3}.get(decision, 1)


def readable_lines(cmd):
    """The lines of ``cmd`` a guard judges: see `_readable_lines`."""
    if _reading['whole']:
        return cmd
    lines = _readable_lines(cmd)
    _reading['cut'] = _reading['cut'] or lines != cmd
    return lines


@functools.lru_cache(maxsize=8)       # a guard asks again for its reason
def _readable_lines(cmd):
    """``cmd``, or the lines bash runs of it where a quote never closes.

    Bash reads a command line by line, so it has run what stands before the
    line, or the unfinished compound command, that holds the quote. That part
    is '' where the first line holds it. Where the part cannot be found, the
    quote is closed at the end, so a guard judges more than bash runs.
    """
    if '\n' not in cmd or not any(c in cmd for c in '\'"`'):
        return cmd
    if _tokens_read(cmd, requote)[1]:
        return cmd
    tokens, _ = _tokens_read(cmd)
    end = _without_newlines(tokens[:max(0, _last_line_end(tokens))])
    if not end:
        return ''
    deadline = time.monotonic() + _CUT_SECONDS
    ends = [i for i, c in enumerate(cmd) if c == '\n']
    low, high, step = 0, len(ends), 1
    while high - low > 1 and time.monotonic() < deadline:
        mid = max(high - step, (low + high) // 2)      # it is often near the end
        step *= 4
        tokens, whole = _tokens_read(cmd[:ends[mid]])
        if _without_newlines(tokens) < end + whole:
            low = mid
        else:
            high = mid
    part = cmd[:ends[low]]
    if high - low == 1:
        tokens, whole = _tokens_read(part)
        if whole and _without_newlines(tokens) == end:
            return part
    return next((cmd + q for q in '"\'' if _tokens_read(cmd + q, requote)[1]),
                part)


def _without_newlines(tokens):
    """How many of ``tokens`` are left with the newlines at the end dropped,
    so a heredoc body or a blank line adds none."""
    n = len(tokens)
    while n and tokens[n-1] == '\n':
        n -= 1
    return n


def _tokens_read(cmd, quoting=lambda text: _requote(text, '', [])):
    """The tokens of ``cmd`` up to a quote that never closes, each operator its
    own, and whether that is all of them. `requote` picks a reading by where
    the text ends, so a part of ``cmd`` could split into other tokens than the
    whole does; ``quoting`` is the one that reads both alike."""
    tokens = []
    text = quoting(strip_comments(strip_heredoc_bodies(cmd)))
    lx = _lexer(_close_trailing_escape(text))
    lx._requoted = True
    try:
        for token in lx:
            tokens.append(token)
    except ValueError:
        return split_operator_runs(tokens), False
    return split_operator_runs(tokens), True


def readable_tokens(cmd):
    """The tokens `readable_lines` found in the text it returned, each newline
    a `;`, or None where that text cannot be split. For a guard that rewrites
    the text before it splits it, which can leave a quote open (Q520)."""
    tokens, whole = _tokens_read(cmd, requote)
    if not whole:
        return None
    return separate_keywords(
        [';' if is_operator(t, ('\n',)) else t for t in tokens])


def _last_line_end(tokens):
    """Index of the last newline in ``tokens`` that ends a command, or -1."""
    around, last, before = [], -1, ''
    for i, t, state in word_states(tokens):
        top = around[-1] if around else ''
        operator = _is_operator_run(t)
        if state == 'test':
            if t == ']]' and _is_plain(t):
                around.pop()
        elif operator:
            if t == '\n':
                if not around and before not in ('&&', '||', '|', '|&'):
                    last = i
                continue
            if t == '(' and state != 'pattern':
                around.append(')')
            elif t == ')' and top == ')':
                around.pop()
        elif state in ('head', 'gap') and _is_plain(t):
            if t in _COMPOUND_ENDS:
                around.append(_COMPOUND_ENDS[t])
            elif t == top:
                around.pop()
        before = t if operator else ''
    return last


def note_open_quote(reason, cmd):
    """``reason``, saying so where a later line of ``cmd`` leaves a quote open."""
    if readable_lines(cmd) == cmd:
        return reason
    return reason + (' A later line of this command has a quote that never '
                     'closes, so that needs fixing too.')


# -------------------------------------------------- command-head normalising

def split_assignment(token, append_is_operator=True):
    """Split an assignment token into ``(name, form, value)``.

    `NAME=v` gives ``('NAME', ASSIGN_PLAIN, 'v')``, `NAME+=v` gives
    ``('NAME', ASSIGN_APPEND, 'v')`` and `NAME[0]=v` gives
    ``('NAME', ASSIGN_SUBSCRIPT, 'v')``. The `+` and the subscript both sit on
    the name's side of the `=`, so a caller that reached for `partition('=')`
    would track ``NAME+`` or ``NAME[0]`` and miss every read of ``NAME``
    (Q174, Q214).

    The form is a word rather than a bool because three questions get three
    answers. A tracked value drops the name for anything but plain: an append
    needs the old value, and `$NAME` is `${NAME[0]}`, so `P=/lit; P[0]=/arr`
    gives `/arr` and `P[1]=/arr` leaves `/lit` -- one shape, two answers,
    chosen by a subscript that can be arithmetic. "Did bash set something
    called NAME" refuses a subscript: as a command prefix bash 5.3.15 rejects
    ``NAME[0]`` as not a valid identifier and runs the command with NAME
    untouched (3.2 exports a variable literally called ``NAME[0]``, which
    leaves NAME untouched too). An override hatch armed on one would accept a
    spelling the shell never wrote.

    `append_is_operator=False` is the `env(1)` case. env is an external program
    with no append semantics: it splits on the first `=` and uses the rest as a
    name verbatim, so `env 'NAME+=v' cmd` really does export a variable called
    ``NAME+`` and leaves ``NAME`` alone. Measured on coreutils 9.x and bash
    5.3.15. The shell builtins that look identical -- `export`, `declare`,
    `local`, `readonly`, `typeset` -- do append, and take the default.
    """
    if not append_is_operator:
        name, _, value = token.partition('=')
        return name, ASSIGN_PLAIN, value
    end = assignment_end(token)
    if end < 0:
        name, _, value = token.partition('=')
        return name, ASSIGN_PLAIN, value
    name = NAME_RE.match(token).group()
    if token[len(name):len(name) + 1] == '[':
        return name, ASSIGN_SUBSCRIPT, token[end:]
    if token[end - 2] == '+':
        return name, ASSIGN_APPEND, token[end:]
    return name, ASSIGN_PLAIN, token[end:]


def newlines_to_semicolons(text):
    """``text`` with each unquoted newline a `;`. One in a quoted word stays:
    in a `sh -c` body it ends the child's comment, and after a backslash it
    continues the child's line. A quote that never closes holds nothing."""
    out, i, n = [], 0, len(text)
    while i < n:
        end = i + 1
        if text[i] in '\\\'"' or text.startswith("$'", i):
            end = _skip_quoted(text, i)
        if end > i + 1:
            out.append(text[i:end])
        else:
            end = i + 1
            out.append(';' if text[i] == '\n' else text[i])
        i = end
    return ''.join(out)


def strip_env_prefix(tokens):
    """Drop leading POSIX `NAME=VALUE` command-prefix assignments.

    `LC_ALL=C cat /etc/passwd` tokenizes with the assignment at index 0;
    without stripping, the SPEC lookup misses and the hook defers. Bash
    treats one or more such tokens at the start of a simple command as
    inline env exports — the real command begins at the first non-assignment
    token.
    """
    i = 0
    while i < len(tokens) and is_assignment(tokens[i]):
        i += 1
    return tokens[i:]

def strip_sh_keywords(tokens):
    """Drop leading shell reserved words that may prefix the real command.

    `until grep … /outside`, `if cat /outside`, `do tail /outside` (a loop-body
    group), `! grep …`, `time cat …`, `{ cat …; }`: bash recognises the reserved
    word in command position and the guarded command follows it. Left in place,
    the leading keyword becomes ``tokens[0]`` and the SPEC / dd / ln lookups miss,
    so the whole group defers — a silent gap in the guard (Q28). Mirrors the
    keyword-skip `poison_vars` already does before its assignment rules.

    Stripped BEFORE strip_env_prefix because bash's order in a simple command is
    reserved-word(s), then inline env assignments, then the command name
    (`until LC_ALL=C grep …`).

    A quoted word is not stripped: see `is_reserved_word`. Left quote-blind
    this peels a word bash executes, so the caller finds whatever follows and
    treats it as the command -- a `cd` that never runs, or an override
    assignment bash never made.

    `time` takes options of its own: one `-p`, then one `--`, in that order
    and unquoted (Q241). Measured on bash 5.3: `time -p cat f`, `time -- cat f`
    and `time -p -- cat f` all run `cat`, while `time -- -p cat f`,
    `time -p -p cat f` and `time "-p" cat f` each run a program named `-p`.
    """
    i = 0
    while i < len(tokens) and is_reserved_word(tokens[i]):
        i += 1
        if tokens[i - 1] == 'time':
            for opt in ('-p', '--'):
                if i < len(tokens) and tokens[i] == opt \
                        and getattr(tokens[i], 'quoted_from', None) is None:
                    i += 1
    return tokens[i:]


# ---------------------------------------------------------- discarded writes

# Output redirects. `<`, `<<` and `<<<` read, so they write nothing.
_WRITE_REDIR = frozenset({'>', '>>', '>|', '&>', '&>>'})

# Redirects a leading digit can number. `&>` takes none: `2&>f` is the
# argument `2`, then both streams to `f`.
_FD_REDIR = (REDIR | DUP) - {'&>', '&>>'}

# A `>&` target that duplicates or closes a descriptor rather than naming a file.
_FD_TARGET_RE = re.compile(r'^(?:[0-9]+-?|-)$')

# Programs a heredoc can hand a whole script to.
_INTERPRETER_RE = re.compile(
    r'^(?:python[0-9.]*|node|ruby|perl|bash|sh|zsh|dash|ksh)$')

_MAX_NOTED_WRITES = 5


def _writes_to(op, target):
    if not target or target.startswith('/dev/') \
            or is_operator(target, SEPARATORS | REDIR | DUP):
        return False
    if op == '>&':
        return not _FD_TARGET_RE.match(target)
    return op in _WRITE_REDIR


def _segment_writes(seg):
    """The writes one simple command makes, from its tokens."""
    found, argv = [], []
    heredoc = in_test = False
    fd = ''
    j = 0
    while j < len(seg):
        t = seg[j]
        if t in ('[[', ']]') and is_reserved_word(t):
            in_test = t == '[['                # `>` inside `[[ ]]` compares
            argv.append(t); j += 1
            continue
        nxt = seg[j + 1] if j + 1 < len(seg) else ''
        if t.isdigit() and getattr(t, 'quoted_from', None) is None \
                and is_operator(nxt, _FD_REDIR):
            glued = getattr(t, 'glued', None)
            if glued is None:
                return []                      # fd or operand: unknowable
            if glued:
                fd = t                         # `2>`: an fd, not an operand
                j += 1
                continue
        if not in_test and is_operator(t, REDIR | DUP):
            if t == '<<':
                heredoc = True
            elif _writes_to(t, nxt):
                found.append('`%s%s %s`' % (fd, t, nxt))
            fd = ''
            j += 2
            continue
        argv.append(t); j += 1
    argv = strip_env_prefix(strip_sh_keywords(argv))
    if not argv:
        return found
    name = argv[0].rsplit('/', 1)[-1]
    if heredoc and _INTERPRETER_RE.match(name):
        found.append('the heredoc script fed to `%s`' % name)
    opts, operands = [], []
    for k, a in enumerate(argv[1:], 1):
        if a == '--':
            operands += argv[k + 1:]
            break
        (opts if a.startswith('-') and a != '-' else operands).append(a)
    operands = [a for a in operands if not a.startswith('/dev/')]
    if name == 'tee':
        found += ['`tee %s`' % a for a in operands]
    elif name == 'sed' and any(o.startswith('-i') or o.startswith('--in-place')
                               for o in opts):
        found.append('`sed -i`')
    elif name in ('cp', 'mv') and operands:
        if any(o.startswith('-t') or o.startswith('--target-directory')
               for o in opts):
            found.append('`%s`' % name)
        elif len(operands) > 1:
            found.append('`%s` to `%s`' % (name, operands[-1]))
    return found


def discarded_writes(cmd):
    """Describe the file writes in `cmd`, for a guard denying the whole call.

    A deny refuses the entire Bash invocation, so a write bundled beside the
    statement a guard objects to never happens, and nothing in the reason says
    so -- the next read of that file then reports the old contents as though
    the edit had landed (Q204). Deliberately narrow, because the description
    is a disclosure appended to a reason that already carries its fix: a
    missed write leaves the reason as it was, while a phantom one is a false
    sentence. Recognised are an output redirect to anything outside `/dev/`, a
    heredoc fed to an interpreter, and `tee`, `sed -i`, `cp` and `mv`.
    Anything quoted whole -- a `"$(...)"`, a `bash -c '...'` -- is not looked
    inside.
    """
    try:
        tokens = split_operator_runs(
            lex(strip_heredoc_bodies(strip_comments(readable_lines(cmd)))))
    except ValueError:
        return []
    found, seg = [], []
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if not is_operator(t, SEPARATORS):
            seg.append(t); i += 1
            continue
        found += _segment_writes(seg)
        seg = []
        if t == '(' and i + 1 < n and tokens[i + 1] == '(' \
                and is_operator(tokens[i + 1], SEPARATORS):
            depth = 0                          # `((...))`: `>` compares
            while i < n:
                if is_operator(tokens[i], SEPARATORS):
                    depth += {'(': 1, ')': -1}.get(tokens[i], 0)
                i += 1
                if depth == 0:
                    break
            continue
        i += 1
    found += _segment_writes(seg)
    return list(dict.fromkeys(found))


def note_discarded_writes(reason, cmd):
    """`reason` with a sentence naming the writes a deny of `cmd` discards.

    Additive only: with nothing recognised, or on any failure, `reason` comes
    back unchanged, since this must never cost the deny it annotates.
    """
    try:
        writes = discarded_writes(cmd)
    except Exception:  # noqa: BLE001
        return reason
    if not writes:
        return reason
    shown = ', '.join(writes[:_MAX_NOTED_WRITES])
    if len(writes) > _MAX_NOTED_WRITES:
        shown += ', and %d more' % (len(writes) - _MAX_NOTED_WRITES)
    return ('%s Nothing in this call ran, so these did not happen either: %s. '
            'Any file they would have written is unchanged.' % (reason, shown))
