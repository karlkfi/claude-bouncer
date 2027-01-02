#!/usr/bin/env python3
"""PreToolUse hook: prompt (ask) when a guarded command targets a file
outside the workspace; allow when it only touches workspace files or pipes.

Reads the hook JSON on stdin, emits a PreToolUse decision on stdout.
"""
import sys, os, json, re, shlex, shutil, fnmatch, collections, functools, tempfile

# The parsing primitives every claude-bouncer guard shares -- lexing, comment
# and heredoc stripping, substitution scanning, command-head normalising. The
# copy under this plugin's `lib/` is vendored from the repository root; see
# scripts/sync-lib.py for why each plugin carries its own.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
from bouncer_parse import (                                    # noqa: E402
    ASSIGN_APPEND, ASSIGN_PLAIN, ASSIGN_SUBSCRIPT, ASSIGNMENT_RE,
    COMMENT_PRECEDERS, DUP, MAX_SUBST_DEPTH, PUNCT_CHARS, QuotedStr, QuoteTrackingLexer, REDIR, SEPARATORS, SUBST_OPEN,
    _DATA_PARENS, _OPERATORS, _WORD_PARENS, is_assignment, is_operator, is_reserved_word, split_assignment,
    _consume_heredoc_body, _scan_backticks, _scan_dollar_paren,
    _skip_balanced_parens, command_substitutions, glue_dollar_paren,
    note_discarded_writes, note_open_quote, process_substitutions, readable_lines, separate_keywords, split_operator_runs, stricter_reading, strip_comments,
    strip_env_prefix, strip_heredoc_bodies, strip_sh_keywords, word_states,
)
from bouncer_grants import load_grants, record_grants  # noqa: E402
from bouncer_session import (                                  # noqa: E402
    SHORT_SCRATCH_PARENT, claude_tmp_root, is_own_short_scratch,
    is_session_tmp_path, transcript_scratchpads,
)
import bouncer_wrappers  # noqa: E402
from bouncer_stdin import shell_stdin_as_c  # noqa: E402

# --- Literal variable propagation (issue 58) --------------------------------
# `SP=/path; tail $SP/x` binds SP to a literal earlier in the same command
# string; bash expands `$SP` deterministically, so the hook can too and run
# the resolved path through the normal workspace check instead of flagging it
# as runtime-expanded. Everything below only ever narrows what is propagated:
# any uncertainty drops (poisons) the variable, which restores the
# runtime-expanded `deny`.

# A plain `$NAME` / `${NAME}` use. Parameter-expansion operators (`${f:-x}`,
# `${f%.*}`, ...) deliberately don't match — the `$` stays in the token and
# keeps the runtime-expanded `deny`.
VAR_USE_RE = re.compile(r'\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))')

IDENT_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')

# Token that mutates a shell variable outside the plain-assignment form:
# `f=…` (command prefix), `f+=…` (append), `f[0]=…` (array element),
# `f++`/`f--` (arithmetic).
ASSIGNISH_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)(\+?=|\[|\+\+|--)')

# Chars that make an assignment RHS unsafe to treat as a literal, checked
# AFTER shlex quote removal: expansions (`$`, backticks), glob metachars
# (`*?[` — an unquoted use of the variable would glob), and word-splitting
# chars (whitespace for the default IFS; `:` so a PATH-style value can't be
# split by an IFS the hook didn't see into pieces the single-token check misses).
IMPURE_VALUE_CHARS = frozenset(' \t\n$`*?[:')

# The same test minus the glob metachars, for `for VAR in <list>` items only: a
# pattern there is its own proxy for the paths it expands to (see
# `literal_for_item`).
IMPURE_ITEM_CHARS = IMPURE_VALUE_CHARS - frozenset('*?[')

# The one `:` that isn't a PATH-style separator: a Windows drive prefix (Q48).
# Without an exemption every Windows absolute path is impure, so propagation is
# dead on the platform — including the `~/` form, whose expansion carries the
# drive letter. The separator must follow the colon because bash tilde-expands
# after a `:` in an assignment RHS (`f=C:~/x` -> `C:/Users/…`), which the
# leading-`~` rule in literal_assignment_value doesn't model.
DRIVE_PREFIX_RE = re.compile(r'^[A-Za-z]:[\\/]')

# ...and the exemption applies only where os.path resolves a drive. On POSIX
# `C:/x` is a relative directory literally named `C:`, so exempting it there
# would give up the PATH-style protection for nothing. splitdrive is the
# discriminator rather than os.name for the reason claude_tmp_root() uses
# hasattr: honouring the drive is the actual condition — it is what realpath and
# isabs downstream will do with the value.
DRIVE_PATHS = bool(os.path.splitdrive('C:/x')[0])

# Names bash treats specially — assigning them does not make `$NAME` expand
# to the assigned literal (dynamic values, readonly, or reset by the shell).
NEVER_PROPAGATE = frozenset({
    '_', 'IFS', 'PWD', 'OLDPWD', 'RANDOM', 'SRANDOM', 'SECONDS', 'LINENO',
    'BASHPID', 'PPID', 'UID', 'EUID', 'GROUPS', 'EPOCHSECONDS',
    'EPOCHREALTIME', 'BASH_SUBSHELL', 'BASH_COMMAND', 'PIPESTATUS',
    'FUNCNAME', 'DIRSTACK',
})

# Commands that can assign to ANY variable invisibly -> the whole map dies.
POISON_ALL_CMDS = frozenset({'eval', 'source', '.'})

# Builtins/keywords that assign to variables named by their arguments
# (`read f`, `for f in …`, `declare f=…`, `printf -v f …`, `unset f`, ...).
# `printf` only assigns under `-v`, so it is gated on printf_assigns (Q65).
ARG_ASSIGNER_CMDS = frozenset({
    'read', 'readarray', 'mapfile', 'getopts', 'declare', 'typeset',
    'local', 'readonly', 'export', 'unset', 'let', 'printf', 'for', 'select',
})

# A `$` introduces a bash expansion only when followed by a name char, digit,
# `{`, `(`, or a special-parameter char (`# ? $ ! @ * -`). Any other `$` —
# trailing, or before e.g. `.`/`/` — is literal, so a token containing only
# such dollars is a plain filename, not a runtime expansion. Command
# substitution split across tokens (`$` + `(`) is re-glued by
# glue_dollar_paren() before this is consulted. A backtick is a command
# substitution wherever it falls, and the tokenizer leaves its body split into
# words that each still hold one, so any backtick counts (Q274).
EXPANSION_RE = re.compile(r'\$[A-Za-z0-9_{(#?$!@*-]|`')

# SPEC commands that write or mutate files. The ALLOWED_READ_PREFIXES exemption
# (see allowed_read_prefixes()) does NOT apply to these commands, even if the
# target path is under an allowed prefix — write access to Claude-owned dirs
# is not exempt from the workspace check. Read-classified commands can also be
# flipped into write mode by a flag — see WRITE_MODE_FLAGS.
WRITE_COMMANDS = frozenset({'cp', 'mv', 'tee', 'rm'})

# Flags that flip an otherwise read-only SPEC command into file-writing mode
# (Q36): sed/yq in-place editing, gawk's `-i inplace` include, sort's `-o OUT`.
# When one is present the whole invocation is treated like a WRITE_COMMANDS
# member — the read-prefix exemption applies to none of its files. `short`
# letters match anywhere in a short-option cluster (`-ni`, `-i.bak`); `long`
# options match bare or with an `=value`. Matching is deliberately loose (gawk's
# `-i` counts even when the included library isn't `inplace`): a false positive
# only ever downgrades a silent allow to `ask` for files under an allowed
# prefix — never the reverse — and leaves in-workspace files untouched.
WRITE_MODE_FLAGS = {
    'sed':  {'short': 'i', 'long': ('--in-place',)},
    'awk':  {'short': 'i', 'long': ('--include',)},
    'yq':   {'short': 'i', 'long': ('--inplace',)},
    'sort': {'short': 'o', 'long': ('--output',)},
    # BSD `base64 -o OUT`, the same shape as `sort -o` (Q75). GNU base64 has
    # no output flag at all, short or long, so there is no long form to list.
    'base64': {'short': 'o', 'long': ()},
}


def has_write_mode_flag(cmd_name, tokens):
    """True when ``tokens`` (argv including the command word) carries a
    write-mode flag for ``cmd_name`` per WRITE_MODE_FLAGS. Scanning stops at
    the end-of-options ``--`` marker, after which everything is positional."""
    spec = WRITE_MODE_FLAGS.get(cmd_name)
    if not spec:
        return False
    for t in tokens[1:]:
        if t == '--':
            return False
        if len(t) < 2 or t[0] != '-':
            continue
        if t.startswith('--'):
            if t.split('=', 1)[0] in spec['long']:
                return True
        elif spec['short'] in t[1:]:
            return True
    return False

# Well-known device / FD paths that are safe to read or write regardless of
# workspace boundary. Matched against the raw token before realpath, because
# `/dev/stdin` resolves to `/dev/fd/0` on darwin and `/proc/self/fd/0` on Linux.
ALLOWED_DEVICES = frozenset({
    '/dev/null', '/dev/zero',
    '/dev/stdin', '/dev/stdout', '/dev/stderr',
    '/dev/tty', '/dev/random', '/dev/urandom',
})


def is_allowed_device(path):
    """True for well-known device paths and `/dev/fd/N` FD references."""
    if path in ALLOWED_DEVICES:
        return True
    if path.startswith('/dev/fd/'):
        rest = path[len('/dev/fd/'):]
        return rest.isdigit()
    return False


# --- Git Bash (MSYS) path forms ----------------------------------------------
# On native Windows the Bash tool is Git Bash, which resolves a leading-slash
# path through the MSYS mount table. The hook is a native Python process, where
# the same string is drive-relative — so the two disagree, and the guard named
# `D:\etc\passwd` in a prompt for a command that reads `C:\Program Files\Git\
# etc\passwd`, while MSYS-form configuration entries matched nothing at all
# (Q52). These rules are the table Git for Windows ships, read off a
# windows-latest runner (Git 2.55, MSYSTEM=MINGW64):
#
#     C:/Program Files/Git          on /
#     C:/Program Files/Git/usr/bin  on /bin
#     <%TMP%>                       on /tmp   (usertemp)
#     C: on /c, D: on /d, ...                 (cygdrive prefix `/`)
#
# The drive rule is generic rather than per-existing-drive: `/x/y` becomes
# `X:\y` on a machine with no X: drive, which is what Git Bash does too.
#
# A user-edited /etc/fstab can add mounts the hook can't see, and MSYS's virtual
# paths (`/proc`) have no native form. Both fall through to the `/` rule, which
# leaves the failure direction where it already was — an outside-workspace
# prompt naming a path that isn't quite right, never a silent allow.
MSYS_DRIVE_RE = re.compile(r'^/([A-Za-z])(?:/(.*))?$')

# Relative path of the MSYS bash inside its own root, used to confirm a
# candidate root actually is one. `bin/bash.exe` is a wrapper Git for Windows
# adds; `usr/bin/bash.exe` is the MSYS bash itself and is what marks the root.
_MSYS_ROOT_MARKER = os.path.join('usr', 'bin', 'bash.exe')

_msys_root_cached = ()          # () = not yet computed (None is a real answer)


def msys_root():
    """Native path of Git Bash's ``/``, or None when no Git Bash is found.

    Located from the bash Claude Code runs: ``CLAUDE_CODE_GIT_BASH_PATH`` when
    set (it names that bash exactly), else ``bash``/``git`` on PATH. Each
    candidate's ancestors are walked until one holds ``usr/bin/bash.exe``, which
    both finds the root from any depth (``bin/bash.exe``, ``usr/bin/bash.exe``,
    ``cmd/git.exe`` all land on it) and rejects a false positive — on a machine
    without Git for Windows, ``bash`` on PATH is the WSL launcher in
    ``C:\\Windows\\System32``, whose ancestors carry no such marker. Returning
    None there is the point: the guard keeps its old drive-relative reading
    rather than inventing a root.

    Cached for the life of the process — the PATH scan is a few dozen stats,
    and it only runs when a command actually names a non-drive MSYS path.
    """
    global _msys_root_cached
    if _msys_root_cached != ():
        return _msys_root_cached
    _msys_root_cached = None
    cands = [os.environ.get('CLAUDE_CODE_GIT_BASH_PATH'),
             shutil.which('bash'), shutil.which('git')]
    for exe in cands:
        if not exe:
            continue
        d = os.path.dirname(os.path.abspath(exe))
        while True:
            try:
                if os.path.isfile(os.path.join(d, _MSYS_ROOT_MARKER)):
                    _msys_root_cached = d
                    return d
            except OSError:
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return None


def msys_tmp():
    """Native path of Git Bash's ``/tmp`` — the ``usertemp`` mount, ``%TMP%``.

    Realpath'd, because ``%TMP%`` commonly arrives in 8.3 short form
    (``C:\\Users\\RUNNER~1\\AppData\\Local\\Temp``) while the file argument it
    has to compare against is realpath'd to the long form. The exact-prefix
    allowlist branch would survive that (it realpaths too), but the glob branch
    only normalizes — so a short name there exempted nothing at all.
    """
    return os.path.realpath(tempfile.gettempdir())


def msys_to_native(raw):
    """Rewrite a leading-slash Git Bash path into the native path it names.

    Returns ``raw`` unchanged on POSIX (where the string already means what it
    says), for anything that isn't a leading-slash path, and for a non-drive
    path when :func:`msys_root` finds no Git Bash.

    The result keeps forward slashes and is deliberately left un-normalized:
    ntpath reads either separator, and every caller hands the value to
    ``realpath``, which resolves ``..`` through symlinks rather than lexically.
    """
    if not DRIVE_PATHS or not raw.startswith('/'):
        return raw
    m = MSYS_DRIVE_RE.match(raw)
    if m:
        return m.group(1).upper() + ':/' + (m.group(2) or '')
    if raw == '/tmp' or raw.startswith('/tmp/'):
        return msys_tmp().rstrip('/\\') + raw[len('/tmp'):]
    root = msys_root()
    if root is None:
        return raw
    root = root.rstrip('/\\')
    if raw == '/bin' or raw.startswith('/bin/'):
        return root + '/usr/bin' + raw[len('/bin'):]
    return root + raw


def resolved_home():
    """Absolute path of the current user's home directory, or None.

    Resolved with ``expanduser`` rather than ``$HOME`` because the hook is
    launched through ``run-python-hook.cmd``, so on Windows it inherits a
    cmd.exe environment where ``HOME`` is unset (Q40, Q43). ``expanduser``
    reads ``USERPROFILE`` (then ``HOMEDRIVE``/``HOMEPATH``) there, matching the
    ``os.homedir()`` that Claude Code uses to pick where to write, and on POSIX
    falls back to the pwd database when ``HOME`` is unset. It returns ``~``
    unchanged when nothing resolves, hence the isabs check.
    """
    home = os.path.expanduser('~')
    return home if os.path.isabs(home) else None


def claude_projects_dir():
    """Realpath of Claude Code's per-user project-data dir, ``~/.claude/projects/``.

    Claude Code writes session and sub-agent data (workflow journals, task
    output indices, etc.) under this directory. Reading these files back is
    not the boundary this hook guards: the data is written by the harness
    itself, not by external inputs. Returns None if the home directory or the
    path cannot be resolved.

    Without a home directory the prefix would vanish and every read of Claude's
    own session data would prompt (Q40), so it resolves via
    :func:`resolved_home` rather than ``$HOME``.
    """
    home = resolved_home()
    if home is None:
        return None
    try:
        return os.path.realpath(os.path.join(home, '.claude', 'projects'))
    except OSError:
        return None


def claude_code_dirs():
    """Realpaths of Claude Code's installed-extension dirs, ``~/.claude/plugins/``
    and ``~/.claude/skills/``.

    Exempt from the workspace check for **reads** on the same trust boundary the
    plugin itself rests on: this code is installed by the user, deliberately, and
    a user who can rewrite it has already won (see `docs/security-notes.md`,
    "Hook input trust"). The exemption is load-bearing rather than a convenience
    — 82% of all outside-root interpreter script arguments in a measured corpus
    were plugin scripts a hook or skill launched (`pr-sentinel-watch.sh` and the
    like), so without it the interpreter check would prompt on the extension
    ecosystem constantly and be turned off.

    Reads only: a *write* into installed plugin code is not routine and keeps
    its prompt. Returns the dirs that resolve; an unresolvable home yields none.

    The exemption keys on where a file REALLY is, because every file argument is
    compared after ``realpath``, so the skills a user wrote need the extra pass
    in :func:`installed_skill_targets` to reach it.
    """
    home = resolved_home()
    if home is None:
        return []
    out = []
    for name in ('plugins', 'skills'):
        try:
            out.append(os.path.realpath(os.path.join(home, '.claude', name)))
        except OSError:
            pass
    out.extend(installed_skill_targets(home))
    return out


def installed_skill_targets(home):
    """Realpaths that the entries of ``~/.claude/skills/`` symlink out to.

    Developing a skill in a repo and symlinking it in
    (``~/.claude/skills/foo -> ~/workspace/skills/foo``) is how you install one
    you wrote yourself. Because file arguments are compared after ``realpath``,
    such a skill lands outside the dir above, so launching its own scripts
    prompts while a bundled skill's are silent — the exemption would cover the
    skills you got from someone else and not the ones you wrote (issue 167).
    Resolving the entries restores the symmetry.

    One level deep and resolved per invocation, so the exempt set is exactly the
    skills installed right now: uninstalling one drops its exemption with no
    stale state, and a link deeper inside a skill's tree widens nothing.

    A target only counts when it holds a ``SKILL.md``, which is what makes a
    directory a skill. Without that test the entry is a laundering slot — the
    exact hazard `docs/plan/entry-operands.md` names — and ``ln -s /etc
    ~/.claude/skills/x`` (``ln`` is unguarded, Q80) would exempt ``/etc`` for
    reads. If Claude Code ever stops naming skills that way the targets simply
    stop matching and revert to prompting, which is the safe direction.
    """
    out = []
    try:
        with os.scandir(os.path.join(home, '.claude', 'skills')) as entries:
            for e in entries:
                if not e.is_symlink():
                    continue
                rp = os.path.realpath(e.path)
                if os.path.isfile(os.path.join(rp, 'SKILL.md')):
                    out.append(rp)
    except OSError:
        pass
    return out


def allowed_read_prefixes(base):
    """Resolved list of absolute path prefixes exempt from the workspace check
    for **read-only** guarded commands (see WRITE_COMMANDS for exclusions).

    Default: Claude Code's per-user project-data dir (~/.claude/projects/).
    Additive extension via WORKSPACE_GUARD_READ_ALLOW_PREFIXES (split on
    ``os.pathsep`` or a comma). Each entry goes through :func:`resolve_from`
    against ``base`` (the tool's cwd) so platform symlinks (e.g. /tmp ->
    /private/tmp on macOS) resolve correctly and a drive-relative Windows entry
    lands on the drive its file arguments do. Entries that cannot be resolved
    are skipped (fail-open on config, fail-safe on the boundary: a bad entry
    just loses its exemption).
    """
    defaults = []
    cpd = claude_projects_dir()
    if cpd:
        defaults.append(cpd)
    defaults.extend(claude_code_dirs())
    extras = _split_pathlist(os.environ.get('WORKSPACE_GUARD_READ_ALLOW_PREFIXES', ''))
    out = []
    for p in defaults + extras:
        rp = resolve_from(base, p)
        if rp is not None:
            out.append(rp)
    return out


def claude_session_project_dir(session_id, tmp_root):
    """Resolved path of the current session's Claude-managed *project* scratch
    dir — the ``<tmp_root>/<project-slug>`` that contains this session.

    Claude Code lays out background-task scratch as
    ``<tmp_root>/<project-slug>/<session-uuid>/tasks/<id>.output``, and this
    session's ``scratchpad/`` sits beside ``tasks/``. We locate it by scanning ``tmp_root`` for the
    single ``<project-slug>`` child that already holds a ``<session_id>``
    subdirectory — ground truth from the filesystem, so it does NOT depend on
    Claude's undocumented slug-encoding (which differs between a worktree cwd
    and the main checkout, and could change without notice). This is a
    directory ``listdir``/``isdir`` scan only — no file contents are read.

    Returns None when ``session_id`` is empty, ``tmp_root`` can't be listed, or
    no project dir holds this session, in which case no scratchpad is named.
    """
    if not session_id:
        return None
    try:
        slugs = os.listdir(tmp_root)
    except OSError:
        return None
    for slug in slugs:
        proj_dir = os.path.join(tmp_root, slug)
        try:
            if os.path.isdir(os.path.join(proj_dir, session_id)):
                return os.path.realpath(proj_dir)
        except OSError:
            continue
    return None


def path_at_or_under(rp, root):
    """True when ``rp`` is ``root`` itself or lives below it. Uses the os.sep
    boundary so `/tmpfoo` is NOT considered under `/tmp`."""
    return rp == root or rp.startswith(root + os.sep)


# Host-wide temp roots. A guarded file argument that resolves at or under one of
# these — AFTER symlink and $TMPDIR resolution — is "host temp": shared across
# every session/process and every worktree, colliding between concurrent runs
# and living outside the project root. Such a path gets a stronger, constructive
# `deny` (steering to a repo-local gitignored scratch dir) instead of the usual
# outside-workspace `ask`. These are the POSIX names; the platform's own temp
# dir is added by host_temp_roots(), which is what covers Windows. The list is
# extensible; see host_temp_roots().
HOST_TEMP_DEFAULT_ROOTS = ('/tmp', '/var/tmp')


def _split_pathlist(raw):
    """Split a `:`/`,`-separated env list into non-empty, stripped entries."""
    if not raw:
        return []
    parts = []
    for chunk in raw.replace(os.pathsep, ',').split(','):
        chunk = chunk.strip()
        if chunk:
            parts.append(chunk)
    return parts


def resolve_from(base, raw):
    """Realpath ``raw``, resolving a non-absolute path against ``base``.

    Every configured path — a host-temp root, an allowlist entry, a read-allow
    prefix — is ultimately compared against a file argument, and file arguments
    resolve against the tool's cwd. Both sides must therefore be interpreted
    under the same rule.

    On POSIX ``/tmp`` is absolute, so ``base`` never changes the answer and this
    is exactly the old ``realpath``. On Windows it is not: a leading slash names
    a directory on *whichever drive is current*, and ``os.path.isabs`` reports
    False for it. Resolving such a root from the hook process's own cwd put it
    on a different drive than the file arguments, so the comparison silently
    never matched — a host-temp ``deny`` degraded to a plain ``ask``, and a
    configured allowlist entry stopped matching anything at all.

    A leading-slash entry is first read as Git Bash reads it (see
    :func:`msys_to_native`), so `/c/Users/me/shared` names the directory the
    user meant rather than a `c` folder on whichever drive is current.

    Returns None when the path can't be resolved (callers skip it: fail-open on
    config, fail-safe on the boundary)."""
    return _resolve_literal(base, msys_to_native(raw))


def _resolve_literal(base, raw):
    """:func:`resolve_from` without the MSYS reading — the raw string taken at
    face value. Only ``host_temp_roots`` wants this, to keep both readings."""
    if raw and not os.path.isabs(raw):
        raw = os.path.join(base, raw)
    try:
        return os.path.realpath(raw)
    except OSError:
        return None


# The readings of one command resolve the same paths. Emptied for each command.
cached_realpath = functools.lru_cache(maxsize=None)(os.path.realpath)


def entry_realpath(p):
    """``realpath`` with the final component left unresolved.

    An entry operand (see ENTRY_OPERANDS) names a directory entry, so following
    its last component reports a file the command never touches. Everything
    above it still resolves, which is what keeps a *directory* symlink in the
    middle of the path honest: `rm links/dirlink/root.txt` resolves `dirlink`
    and lands on the real file inside the checkout it names.

    Identical to ``realpath`` whenever the final component is not a symlink, so
    no ordinary path moves. A trailing slash, ``.`` and ``..`` all name a
    directory rather than an entry within one, and fall back to ``realpath``.
    """
    head, tail = os.path.split(p)
    if not tail or tail in (os.curdir, os.pardir):
        return cached_realpath(p)
    return os.path.join(cached_realpath(head or os.curdir), tail)


def host_temp_roots(base):
    """Resolved set of host-temp roots: the defaults, any extra roots from
    ``WORKSPACE_GUARD_TMP_ROOTS`` (additive — never replaces the defaults, so the
    boundary can't be weakened by clearing it), ``$TMPDIR`` if set, and on
    Windows the platform temp dir the POSIX names don't cover.

    Each root goes through :func:`resolve_from` against ``base`` (the tool's
    cwd), so a path under macOS's ``/tmp -> /private/tmp`` symlink or a
    ``$TMPDIR`` under ``/var/folders/...`` is matched after the file argument is
    itself resolved, and a drive-relative Windows root lands on the same drive
    the file arguments do. A root that can't be resolved is skipped
    (fail-open).

    A leading-slash root is added under BOTH readings: what Git Bash makes of it
    (``/tmp`` -> ``%TMP%``, the reading that matches a command's own arguments)
    and the drive-relative one it had before Q52 (``<drive>\\tmp``). An extra
    root only ever widens a ``deny`` tier, so keeping the second costs nothing
    and can't be a regression for whoever relied on it."""
    raw = list(HOST_TEMP_DEFAULT_ROOTS)
    raw += _split_pathlist(os.environ.get('WORKSPACE_GUARD_TMP_ROOTS', ''))
    tmpdir = os.environ.get('TMPDIR')
    if tmpdir:
        raw.append(tmpdir)
    # Windows has no $TMPDIR, and its host-wide temp dir is %TMP%/%TEMP% —
    # which the POSIX names above miss entirely, so a scratch write to the one
    # directory this tier exists to catch got a plain `ask` instead of the
    # steered `deny`. tempfile.gettempdir() is where that lands. Gated on the
    # same discriminator as claude_tmp_root() (which already pays for the call
    # there): the missing $TMPDIR is the actual condition, and on POSIX
    # gettempdir() would only re-derive $TMPDIR-or-/tmp while adding its probe
    # to every Bash call.
    if not hasattr(os, 'getuid'):
        raw.append(tempfile.gettempdir())
    out = set()
    for r in raw:
        if not r:
            continue
        for cand in (msys_to_native(r), r):
            rp = _resolve_literal(base, cand)
            if rp is not None:
                out.add(rp)
    return out


def is_host_temp(rp, roots):
    """True when resolved path ``rp`` is at or under any host-temp root."""
    return any(path_at_or_under(rp, r) for r in roots)


# The deny classes an operator can watch as prompts, and the environment
# variable each one reads. `hosttemp` is here under the name it already shipped
# with (Q84 generalized the knob rather than renaming it); `unparsed` is absent
# on purpose, for the reason decide() gives at the `unparsed_hit` line.
SUPERVISABLE_CATS = ('hosttemp', 'sibling', 'kill', 'crosssession')
# The subset `cat_actions` carries and `decide()`'s cross term consults.
CROSS_ACTION_CATS = ('sibling', 'kill', 'crosssession')
CATEGORY_ENV = {
    'hosttemp': 'WORKSPACE_GUARD_TMP_ACTION',
    'sibling': 'WORKSPACE_GUARD_SIBLING_ACTION',
    'kill': 'WORKSPACE_GUARD_KILL_ACTION',
    'crosssession': 'WORKSPACE_GUARD_CROSSSESSION_ACTION',
}


def guard_posture():
    """`enforce` (default) or `supervise`, from ``WORKSPACE_GUARD_POSTURE``.
    Any unrecognised value falls back to the secure default (`enforce`).

    `supervise` is the all-categories spelling of the per-category knobs: it
    moves their default from `deny` to `ask` so an operator can watch the deny
    classes land as prompts before deciding whether to keep them. It cannot let
    a blocked command run -- no permission mode auto-approves an `ask`, which
    ../docs/permission-modes.md re-confirms at 2.1.261 -- so it changes which
    blocking verdict is used and who can lift it, never whether the boundary
    holds."""
    v = (os.environ.get('WORKSPACE_GUARD_POSTURE') or 'enforce').strip().lower()
    return v if v in ('enforce', 'supervise') else 'enforce'


def category_action(cat):
    """`deny` or `ask` for one supervisable category.

    Its own ``WORKSPACE_GUARD_<CATEGORY>_ACTION`` wins; unset falls through to
    the posture. Anything unrecognised falls back to `deny`, so a typo under
    `supervise` fails toward the boundary rather than away from it -- and so
    that the pre-Q84 contract of ``WORKSPACE_GUARD_TMP_ACTION`` is unchanged."""
    raw = (os.environ.get(CATEGORY_ENV[cat]) or '').strip().lower()
    if not raw:
        return 'ask' if guard_posture() == 'supervise' else 'deny'
    return raw if raw in ('deny', 'ask') else 'deny'


def category_actions():
    """The three cross-checkout categories' actions, resolved once per
    invocation. `hosttemp` is absent because it already rides in ``tmp_action``,
    the Ctx field it had before this knob was generalized -- one category, one
    source, so the two cannot be set in disagreement."""
    return {c: category_action(c) for c in CROSS_ACTION_CATS}


def host_temp_action():
    """`deny` (default) or `ask` for host-temp paths, from
    ``WORKSPACE_GUARD_TMP_ACTION``, falling back to ``WORKSPACE_GUARD_POSTURE``
    when that is unset. Any unrecognised value falls back to the secure default
    (`deny`)."""
    return category_action('hosttemp')


def host_temp_allowlist():
    """Opt-in escape hatch: resolved paths matching one of these patterns are
    NOT treated as host temp (they fall through to normal handling, i.e. allowed
    when they'd otherwise only be flagged for being host temp). Empty by default
    — this is a documented trade-off for the rare tool that genuinely needs
    ``/tmp``. From ``WORKSPACE_GUARD_TMP_ALLOW``."""
    return _split_pathlist(os.environ.get('WORKSPACE_GUARD_TMP_ALLOW', ''))


def matches_allowlist(rp, patterns, base):
    """True when resolved path ``rp`` matches an allowlist entry. An entry with
    glob metacharacters is matched with ``fnmatch``; otherwise it's an exact or
    directory-prefix match, resolved first so a configured ``/tmp/ok`` matches
    the realpath ``/private/tmp/ok`` on macOS.

    Both forms are normalized against ``base`` (the tool's cwd) for the reason
    in :func:`resolve_from` — otherwise a Windows entry written ``/tmp/ok``
    resolves on a different drive than the path it is meant to exempt and the
    knob silently does nothing. The glob form is normalized rather than
    realpath'd so its metacharacters survive, and takes its own
    :func:`msys_to_native` pass for the same reason ``resolve_from`` does.

    Matching is tried against ``rp`` and, on macOS, against ``rp`` with the
    leading ``/private`` stripped — so a user-written glob like ``/tmp/build-*``
    still matches the resolved ``/private/tmp/build-42`` without forcing users to
    know about the platform symlink."""
    cands = [rp]
    if rp.startswith('/private/'):
        cands.append(rp[len('/private'):])
    for p in patterns:
        if not p:
            continue
        if any(c in p for c in '*?['):
            pat = msys_to_native(p)
            pat = pat if os.path.isabs(pat) else os.path.join(base, pat)
            if any(fnmatch.fnmatch(c, os.path.normpath(pat)) for c in cands):
                return True
            continue
        rp_pat = resolve_from(base, p) or p
        stem = rp_pat.rstrip(os.sep)
        if any(c == rp_pat or path_at_or_under(c, stem) for c in cands):
            return True
    return False


def scratch_dir_name():
    """Repo-local scratch dir named in the deny message (default ``tmp/``), from
    ``WORKSPACE_GUARD_SCRATCH_DIR``."""
    return (os.environ.get('WORKSPACE_GUARD_SCRATCH_DIR') or 'tmp/').strip() or 'tmp/'


def session_scratchpad(session_id, session_proj_dir, transcript_path=''):
    """Resolved path of the ``scratchpad/`` dir Claude Code hands THIS session,
    or None when it can't be located.

    Laid out as ``<tmp_root>/<project-slug>/<session-uuid>/scratchpad``, so it
    sits inside the tree :func:`is_session_tmp_path` exempts for reads *and*
    writes — the second legitimate destination for a temp file, alongside the
    repo-local scratch dir. Under the short layout the path names no session,
    so the newest one the transcript records is used instead. Gated on an
    ``os.path.isdir`` stat for the same reason :func:`build_scratch_hint` gates
    the repo-local name: steering an agent at a directory that isn't there just
    trades a deny for a "no such file or directory". (Q56)
    """
    def candidates():
        if session_id and session_proj_dir:
            yield os.path.join(session_proj_dir, session_id, 'scratchpad')
        # Only when the old layout has none, so a session on it never pays
        # for reading its transcript.
        for p in reversed(transcript_scratchpads(transcript_path)):
            yield p
    for path in candidates():
        try:
            if os.path.isdir(path):
                return path
        except OSError:
            continue
    return None


_SESSION_DIR_RE = re.compile(
    r'[0-9A-Za-z]{8}-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}-[0-9A-Za-z]{12}')


def is_other_session_scratch(rp, ctx):
    """True when ``rp`` is in a session's scratch that this session cannot
    show is its own: ``<tmp_root>/s/<n>/...`` outside the scratchpads its
    transcript records, or ``<tmp_root>/<slug>/<session-uuid>/...`` for any
    other session id. Callers run :func:`is_session_tmp_path` first, so the
    old layout's own tree never reaches here."""
    root = ctx.session_tmp_root
    if not rp.startswith(root + os.sep):
        return False
    parts = rp[len(root) + 1:].split(os.sep)
    if parts[0] == SHORT_SCRATCH_PARENT:
        return len(parts) > 1 and not is_own_short_scratch(
            rp, root, ctx.transcript_path)
    return len(parts) > 1 and bool(_SESSION_DIR_RE.fullmatch(parts[1]))


def build_scratch_hint(proj, scratch, scratchpad=None, bypass=False):
    """One-line guidance steering off host temp toward a repo-local scratch dir.

    Names the dir concretely when it already exists under the project root
    (an ``os.path.isdir`` stat — no file contents are read), otherwise tells the
    user to create and gitignore it. When ``scratchpad`` is given (see
    :func:`session_scratchpad`) it is named as the other allowed destination,
    so an agent denied on ``/tmp`` doesn't infer the harness-managed scratchpad
    is off-limits too and litter the worktree instead. Closes with the config
    knobs; under ``bypass`` only the exemption, since a prompt has nobody to
    answer it there."""
    name = scratch.rstrip('/') or 'tmp'
    rel = './' + name + '/'
    present = False
    try:
        present = os.path.isdir(os.path.join(proj, name))
    except OSError:
        present = False
    if present:
        where = "Use the repo-local scratch dir `%s` instead (keep it gitignored)." % rel
    else:
        where = ("Create a gitignored `%s` at the repo root (add `/%s/` to "
                 "`.gitignore`) and use `%s` instead." % (name, name, rel))
    if scratchpad:
        where += (" This session's own scratchpad `%s` is allowed read-write "
                  "too — prefer it for a throwaway that shouldn't outlive the "
                  "session." % scratchpad)
    knobs = (" To exempt a specific path set WORKSPACE_GUARD_TMP_ALLOW."
             if bypass else
             " To soften this to a prompt set WORKSPACE_GUARD_TMP_ACTION=ask; "
             "to exempt a specific path set WORKSPACE_GUARD_TMP_ALLOW.")
    return ("Host-wide temp is shared across every session and worktree and "
            "lives outside the project root, so concurrent runs collide and the "
            "write escapes the workspace. " + where + knobs)


# --- Sibling-checkout (git worktree) detection --------------------------------
# When a session runs inside a git worktree, a WRITE that lands in a *sibling
# checkout of the same repo* — the primary checkout or another worktree —
# silently targets the wrong branch (often `main`, or another session's in-flight
# branch). We detect this by resolving the offending path's enclosing checkout
# and comparing its git common-dir to the session's: same common-dir + a
# different checkout root == a sibling checkout. This is the `--git-common-dir`
# equivalence, done per-path so we never enumerate every worktree (a repo can
# have dozens). A path in an *unrelated* git repo has a different common-dir and
# is never treated as a sibling.
#
# Only tiny git metadata files are read (`.git`, `commondir`, `HEAD`) — never
# version-controlled file contents, no network. Any read/parse failure yields
# None (fail-safe: the path keeps its normal outside `ask`; the boundary is
# never weakened).

def _read_git_meta(path, limit=8192):
    """Read a small git metadata file, or None on any error. Size-capped."""
    try:
        with open(path, 'r') as f:
            return f.read(limit)
    except OSError:
        return None


def _resolve_checkout(start_dir):
    """Walk up from ``start_dir`` to the nearest enclosing git checkout.

    Returns ``{'root', 'admin', 'common'}`` (all realpaths) or None:
      * ``.git`` is a **directory** -> main checkout; admin == common == that dir.
      * ``.git`` is a **file** (``gitdir: <admin>``) -> linked worktree; the
        common-dir comes from ``<admin>/commondir`` (falling back to the
        ``<common>/worktrees/<name>`` layout).
      * no enclosing ``.git`` -> None (not a git repo).
    """
    d = start_dir
    seen = set()
    while d and d not in seen:
        seen.add(d)
        gitpath = os.path.join(d, '.git')
        try:
            is_dir = os.path.isdir(gitpath)
            is_file = os.path.isfile(gitpath)
        except OSError:
            is_dir = is_file = False
        if is_dir:
            common = os.path.realpath(gitpath)
            return {'root': os.path.realpath(d), 'admin': common, 'common': common}
        if is_file:
            content = _read_git_meta(gitpath)
            m = re.match(r'\s*gitdir:\s*(.+?)\s*$', content or '')
            if not m:
                return None                       # malformed -> fail-safe
            admin = m.group(1)
            if not os.path.isabs(admin):
                admin = os.path.join(d, admin)
            admin = os.path.realpath(admin)
            cc = _read_git_meta(os.path.join(admin, 'commondir'))
            if cc and cc.strip():
                cc = cc.strip()
                common = cc if os.path.isabs(cc) else os.path.join(admin, cc)
            else:
                common = os.path.join(admin, os.pardir, os.pardir)
            return {'root': os.path.realpath(d), 'admin': admin,
                    'common': os.path.realpath(common)}
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def resolve_session_worktree(proj):
    """Resolve the session's checkout from ``proj``.

    Returns the ``_resolve_checkout`` dict augmented with ``in_worktree`` (True
    when the session's ``.git`` is a linked-worktree admin dir, i.e. admin !=
    common), or None when ``proj`` isn't in a git repo. Sibling detection is a
    no-op unless ``in_worktree`` — this is the "no-op when the session isn't in
    a worktree" rule.
    """
    co = _resolve_checkout(proj)
    if co is None:
        return None
    co['in_worktree'] = (co['admin'] != co['common'])
    return co


def _branch_label(admin):
    """Human-readable branch of the checkout whose admin dir is ``admin``.

    ``ref: refs/heads/X`` -> ``X``; a detached SHA -> ``(detached <sha12>)``;
    unreadable -> None."""
    head = _read_git_meta(os.path.join(admin, 'HEAD'))
    if not head:
        return None
    head = head.strip()
    if head.startswith('ref:'):
        ref = head[len('ref:'):].strip()
        if ref.startswith('refs/heads/'):
            return ref[len('refs/heads/'):]
        return ref
    return '(detached %s)' % head[:12] if head else None


def sibling_checkout_for(rp, session):
    """If resolved path ``rp`` lies inside another checkout of the SAME repo as
    the session worktree, return ``(root, branch)``; else None.

    ``session`` is the ``resolve_session_worktree`` dict. Self-gates: returns
    None unless the session is itself a linked worktree, so callers can invoke
    it unconditionally.

    The walk starts at ``rp`` itself so a path that IS a checkout root finds its
    own ``.git``: starting at ``dirname`` looked one level too high, and
    ``rm -rf <sibling worktree>`` escaped the rule entirely while removing one
    file inside it was denied. For a file the two are the same walk, since
    ``<file>/.git`` matches neither test and the next iteration is the parent.

    A symlink ``rp`` is the exception, and only an entry operand produces one
    (:func:`entry_realpath` leaves the final component alone). Walking from it
    would follow the link into the checkout it names, which is exactly the file
    an unlink does not touch — so those walk from the parent.
    """
    if not session or not session.get('in_worktree'):
        return None
    co = _resolve_checkout(os.path.dirname(rp) if os.path.islink(rp) else rp)
    if co is None:
        return None
    if co['common'] != session['common']:
        return None                               # different repo -> not sibling
    if co['root'] == session['root']:
        return None                               # same checkout -> not sibling
    return (co['root'], _branch_label(co['admin']))


OVERRIDE_VAR = 'WORKSPACE_GUARD_OVERRIDE'


def env_override():
    """Reason string from ``WORKSPACE_GUARD_OVERRIDE`` in the hook's own
    environment, or None when unset.

    Downgrades the cross-workspace denies to ``ask`` — a write into a sibling
    checkout, any access to another session's scratch, and an unanchored
    process kill — for work that deliberately reaches past this session's own
    checkout. This is the operator's route: a settings.json ``env`` block, or a
    shell export before `claude` started."""
    v = (os.environ.get(OVERRIDE_VAR) or '').strip()
    return v or None


def command_override(cmd):
    """Reason from a ``WORKSPACE_GUARD_OVERRIDE=<reason>`` prefix on the shell
    command string, or None when it is absent or empty.

    This is the agent's route, and until Q156 it did not exist: the hook runs as
    a child of Claude Code rather than of the shell the command runs in, so an
    inline `NAME=value cmd` prefix never reaches :func:`env_override` — while
    the prefix is exactly what every deny hands back as the way out. The deny
    was therefore emitted unchanged on the one route it advertised, and an agent
    applying the repair spent a round trip to be told the same thing.

    Only the LEADING assignment run of a segment counts, which is what stops the
    name disarming anything when it is merely mentioned: a real prefix sits in
    command position, while the name in a commit message, a grep pattern or an
    `echo` argument is a positional and matches nothing here. An empty value
    does not count either — the point of the prefix is that the caller says why,
    and a bare `WORKSPACE_GUARD_OVERRIDE=` would be the switch-it-off form.

    prod-guard, exit-status-guard and branch-guard each keep this rule locally
    and return three different things (a dict, a bool, a reason string), so the
    primitives they genuinely share are the ones in ``lib/``: `ASSIGNMENT_RE`,
    and `is_assignment`, which adds bash's quote rule on top of it. A fourth
    copy of the *rule* is not a fourth caller of one function; worth re-asking
    if a fifth appears."""
    tokens = tokenize_command(cmd or '')
    if tokens is None:
        return None                               # unbalanced quotes -> no read
    at_head = True                                # start of a segment
    for tok in tokens:
        if is_operator(tok, SEPARATORS):
            at_head = True
            continue
        if not at_head:
            continue
        if is_reserved_word(tok):
            continue                              # `if`, `time`, `{`, ...
        # A QUOTED keyword is a command name, so bash never reaches an
        # assignment behind it: `'if' WORKSPACE_GUARD_OVERRIDE=x cmd` runs a
        # program called `if` and sets nothing. Skipping it here would arm the
        # override off a word the shell would not have honoured (Q170).
        if not is_assignment(tok):
            at_head = False                       # past the assignment run
            continue
        # `NAME+=reason` assigns in command position exactly as `NAME=reason`
        # does, so it arms too (Q174). `NAME[0]=reason` does not: bash runs the
        # command and leaves NAME unset (Q214).
        name, form, value = split_assignment(tok)
        if name == OVERRIDE_VAR and form != ASSIGN_SUBSCRIPT and value.strip():
            return value.strip()
    return None


# Per-command parsing spec:
#   consume:    flag -> N following tokens to skip (flag *values*, never files).
#               0 is a value only ever read attached (`-S.bak`), so its text is
#               not scanned for more flags; a detached word is still judged.
#   file_flags: flag -> (N_consumed, [indices among consumed that ARE files])
#   prog:       number of leading positionals that are program/pattern, not files
#   prog_suppressed_by: if any flag here is present, prog drops to 0
#   clusters:   False where only a word's first letter can be a flag, as for
#               `xxd`, whose long options take one dash (`-ps`)
SPEC = {
    'grep': {'consume': {'-e':1,'--regexp':1,'-m':1,'--max-count':1,'-A':1,
                         '-B':1,'-C':1,'-d':1,'-D':1,'--color':1,'--colour':1,
                         '--binary-files':1,'--include':1,'--exclude':1},
             'file_flags': {'-f':(1,[0]),'--file':(1,[0])},
             'prog':1, 'prog_suppressed_by':['-e','--regexp','-f','--file']},
    # ripgrep: flag set diverges from grep enough that aliasing mis-parses
    # `rg -g '*.py' PAT path` (Q3). Own row with rg's arg-taking flags;
    # no `--include`/`--exclude` (rg uses `-g`/`--glob`); no `-d`/`-D`.
    'rg':   {'consume': {'-e':1,'--regexp':1,'-m':1,'--max-count':1,
                         '-A':1,'--after-context':1,
                         '-B':1,'--before-context':1,
                         '-C':1,'--context':1,
                         '-g':1,'--glob':1,'--iglob':1,
                         '-t':1,'--type':1,'-T':1,'--type-not':1,
                         '--type-add':1,'--type-clear':1,
                         '-M':1,'--max-columns':1,
                         '--max-filesize':1,'--max-depth':1,
                         '-r':1,'--replace':1,
                         '-E':1,'--encoding':1,
                         '--engine':1,'--pre':1,
                         '--sort':1,'--sortr':1,
                         '--context-separator':1,
                         '--field-context-separator':1,
                         '--field-match-separator':1,
                         '--regex-size-limit':1,'--dfa-size-limit':1,
                         '--path-separator':1,
                         '--color':1,'--colors':1,
                         '--hostname-bin':1},
             'file_flags': {'-f':(1,[0]),'--file':(1,[0]),
                            '--ignore-file':(1,[0])},
             'prog':1, 'prog_suppressed_by':['-e','--regexp','-f','--file']},
    'sed':  {'consume': {'-e':1,'--expression':1,'-l':1,'--line-length':1,
                         '-i':0,'-I':0},
             'file_flags': {'-f':(1,[0]),'--file':(1,[0])},
             'prog':1, 'prog_suppressed_by':['-e','--expression','-f','--file']},
    # `-safe` is the one-dash long option of the awk macOS ships. The other 0s
    # are gawk's: `awk -e'…'` holds program text, not flags.
    'awk':  {'consume': {'-v':1,'--assign':1,'-F':1,'--field-separator':1,
                         '-safe':0,'-d':0,'-D':0,'-e':0,'-E':0,'-i':0,'-l':0,
                         '-L':0,'-o':0,'-p':0,'-W':0},
             'file_flags': {'-f':(1,[0]),'--file':(1,[0])},
             'prog':1, 'prog_suppressed_by':['-f','--file'],
             'skip_assignments':True},
    'jq':   {'consume': {'--indent':1,'--arg':2,'--argjson':2,'-L':0},
             'file_flags': {'-f':(1,[0]),'--from-file':(1,[0]),
                            '--slurpfile':(2,[1]),'--rawfile':(2,[1])},
             'prog':1, 'prog_suppressed_by':['-f','--from-file']},
    # Q10: yq (both kislyuk Python wrapper and mikefarah Go variants).
    # Sibling row to jq rather than alias — flag sets diverge.
    #
    # Single-value flags (mikefarah `-o yaml`, `-I 2`, `--expression .x`,
    # kislyuk `-w 80`) are deliberately NOT declared as consume. If they
    # were, mikefarah's expression-omitted form (`yq -o json /etc/passwd`)
    # would consume the value, treat the file as the prog positional, and
    # silently allow. Leaving them unknown means the value becomes prog and
    # the file is correctly identified — secure-by-default.
    #
    # Only 2-arg flags (--arg NAME VAL, --argjson NAME VAL, --slurpfile
    # VAR FILE, --rawfile VAR FILE) are declared so NAME/VAL don't leak as
    # positionals/files.
    #
    # `-f` is a file_flag (correct for kislyuk's jq-pass-through; for
    # mikefarah's `-f`/`--front-matter` string value the token resolves
    # cwd-relative — harmless allow). `--from-file` is identical in both
    # variants. mikefarah's `--split-exp-file` is also a file flag.
    'yq':   {'consume': {'--arg':2,'--argjson':2,'-L':0},
             'file_flags': {'-f':(1,[0]),'--from-file':(1,[0]),
                            '--slurpfile':(2,[1]),'--rawfile':(2,[1]),
                            '--split-exp-file':(1,[0])},
             'prog':1,
             'prog_suppressed_by':['-f','--from-file','--expression']},
    'cat':  {'consume':{}, 'file_flags':{}, 'prog':0},
    # The digits are the old count form: `tail -3c f` prints f's last 3 bytes,
    # so its `c` takes no value.
    'head': {'consume':{'-n':1,'-c':1,'--lines':1,'--bytes':1,
                        **{'-%d' % d: 0 for d in range(10)}},
             'file_flags':{},'prog':0},
    'tail': {'consume':{'-n':1,'-c':1,'--lines':1,'--bytes':1,
                        **{'-%d' % d: 0 for d in range(10)}},
             'file_flags':{},'prog':0},
    # Q9: cat-shape read-side commands that ALSO have file-naming flags.
    # Aliasing these to `cat` would silently drop the file flag (false
    # negative), so they get their own rows. Pure cat-clones with no
    # file-naming flag are listed in ALIASES below.
    'sort': {'consume':{'-S':1,'--buffer-size':1,
                        '-t':1,'--field-separator':1,
                        '-k':1,'--key':1,'-y':0,
                        '--batch-size':1,'--compress-program':1,
                        '--parallel':1},
             'file_flags':{'-o':(1,[0]),'--output':(1,[0]),
                           '-T':(1,[0]),'--temporary-directory':(1,[0]),
                           '--random-source':(1,[0]),
                           '--files0-from':(1,[0])},
             'prog':0},
    'wc':   {'consume':{}, 'file_flags':{'--files0-from':(1,[0])}, 'prog':0},
    'diff': {'consume':{'-D':1,'--ifdef':1,
                        '-F':1,'--show-function-line':1,
                        '-I':1,'--ignore-matching-lines':1,
                        '-L':1,'--label':1,
                        '-S':1,'--starting-file':1,
                        '-W':1,'--width':1,
                        '-x':1,'--exclude':1,
                        '-U':1,'--unified':1,
                        '-C':1,'--context':1,
                        '--horizon-lines':1,'--tabsize':1,
                        '--line-format':1,
                        '--old-line-format':1,'--new-line-format':1,
                        '--unchanged-line-format':1,
                        '--group-format':1,
                        '--old-group-format':1,'--new-group-format':1,
                        '--unchanged-group-format':1,
                        '--changed-group-format':1},
             'file_flags':{'--from-file':(1,[0]),'--to-file':(1,[0]),
                           '-X':(1,[0]),'--exclude-from':(1,[0])},
             'prog':0},
    'file': {'consume':{'-e':1,'--exclude':1,'--exclude-quiet':1,
                        '-F':1,'--separator':1,
                        '-P':1,'--parameter':1},
             'file_flags':{'-f':(1,[0]),'--files-from':(1,[0]),
                           '-m':(1,[0]),'--magic-file':(1,[0]),
                           '-M':(1,[0])},
             'prog':0},
    'hexdump':{'consume':{'-e':1,'-n':1,'-s':1,'-L':0},
               'file_flags':{'-f':(1,[0])},
               'prog':0},
    # Q75: `cut` reads its positional files like `cat` but takes flag values,
    # so aliasing would read `cut -d / -f1 f`'s delimiter as a file operand and
    # prompt on `/`. Own row with the value-taking flags declared. `prog` is 0,
    # so a flag declared wrongly can swallow only its own value — never a file
    # operand the row would then miss. Zero-arg flags (`-s`, `-n`, `-w`,
    # `--complement`, `-z`) fall through.
    'cut':  {'consume':{'-b':1,'--bytes':1,'-c':1,'--characters':1,
                        '-d':1,'--delimiter':1,'-f':1,'--fields':1,
                        '--output-delimiter':1,'-O':0},
             'file_flags':{}, 'prog':0},
    # Q75: `base64` (and the BSD variant macOS ships) reads a positional file,
    # but BSD also names input and output through `-i`/`-o`. Both are file
    # flags so the path participates in the check; `-o` additionally appears in
    # WRITE_MODE_FLAGS, so an outside `-o` is judged as the write it is rather
    # than picking up the read-prefix exemption. GNU spells `-i` as
    # `--ignore-garbage`, a zero-arg flag: declaring it here consumes the next
    # token, which is the positional input file GNU would have supplied — the
    # same path, checked either way. `-w`/`--wrap` (GNU) and `-b` (BSD) set the
    # line width.
    'base64':{'consume':{'-w':1,'--wrap':1,'-b':1},
              'file_flags':{'-i':(1,[0]),'-o':(1,[0])},
              'prog':0},
    # Q37: cat-shape readers whose SECOND positional is an OUTPUT file
    # (`uniq IN OUT`, `xxd IN OUT`). Aliasing them to `cat` classified every
    # operand as a read, so the read-prefix exemption silently allowed the
    # write. Own rows so their value-taking flags don't shift positional
    # indices; OUTPUT_POSITIONALS (below the row table) marks operand 1+ as
    # write-context. Keep file_flags empty and prog 0 — the per-operand write
    # classification in analyze_command assumes the returned file list is
    # exactly the positional operands in order.
    'uniq': {'consume':{'-f':1,'--skip-fields':1,
                        '-s':1,'--skip-chars':1,
                        '-w':1,'--check-chars':1},
             'file_flags':{}, 'prog':0},
    # xxd long options are single-dash (`-cols`, `-seek`); `-R` takes a
    # `when` value. It does not cluster, so `-ps` is one flag rather than a
    # `-p` and an `-s` that would take the next word.
    'xxd':  {'consume':{'-c':1,'-cols':1,'-g':1,'-groupsize':1,
                        '-l':1,'-len':1,'-s':1,'-seek':1,
                        '-o':1,'-n':1,'-name':1,'-R':1},
             'file_flags':{}, 'prog':0, 'clusters':False},
    # Q11: write/mutation commands. All positionals are file paths (sources
    # and destinations alike) — the workspace check doesn't care which is
    # which, so `prog:0` over the whole positional list is sufficient.
    #
    # `-t DIR`/`--target-directory` names the destination directory: file_flag
    # so DIR participates in the workspace check. `-T`/`--no-target-directory`
    # is a no-arg flag that affects bash's interpretation, not ours.
    # Other cp/mv flags (`-r`, `-R`, `-a`, `-p`, `-i`, `-f`, `-n`, `-v`,
    # `-d`, `-l`, `-s`, `-b`, `-u`, etc.) are zero-arg and fall through
    # harmlessly. Value-taking flags like `--suffix`/`-S` or `--reflink WHEN`
    # deliberately skip no word: a detached value (`.bak`, `always`) leaks as a
    # positional file token, which then resolves cwd-relative and is a
    # harmless allow — the secure-by-default direction.
    'cp':   {'consume':{'-S':0},
             'file_flags':{'-t':(1,[0]),'--target-directory':(1,[0])},
             'prog':0},
    'mv':   {'consume':{'-S':0},
             'file_flags':{'-t':(1,[0]),'--target-directory':(1,[0])},
             'prog':0},
    # `tee`: all positionals are output files. Zero-arg flags (`-a`,
    # `--append`, `-i`, `--ignore-interrupts`, `-p`) fall through.
    'tee':  {'consume':{}, 'file_flags':{}, 'prog':0},
    # `rm`: all positionals are removal targets. Every documented flag in
    # GNU/BSD rm (`-r`, `-R`, `--recursive`, `-f`, `--force`, `-i`, `-I`,
    # `--interactive`, `-v`, `--verbose`, `-d`, `--dir`, `-P`, `-x`,
    # `--one-file-system`, `--preserve-root`, `--no-preserve-root`) is
    # zero-arg, so neither `consume` nor `file_flags` is needed. Inline-value
    # forms like `--preserve-root=all` are split by `split_eq`; the unknown
    # `--preserve-root` key falls through and the value is discarded.
    'rm':   {'consume':{}, 'file_flags':{}, 'prog':0},
}
# Commands whose argument shape another row already describes exactly. Most are
# pure cat-shape readers — aliased to `cat`. cat's spec (no consume flags,
# no file flags, prog:0) matches every reader here: positional files only,
# no program/pattern token, no file-naming flags. Value-taking flags like
# `tac -s SEP` mean SEP is treated as a positional/file; in practice SEP
# resolves lexically inside cwd, so the false-positive risk is negligible.
#
# `unlink` is the one entry here that is not a reader: it aliases to `rm`, and
# the shapes match exactly (Q77). Every operand is a removal target, and every
# flag either variant documents (`--help`, `--version`) is zero-arg, so rm's
# empty `consume`/`file_flags` and `prog:0` describe it without a row of its
# own. Aliasing rather than adding a row is also what carries the rest of rm's
# treatment across: WRITE_COMMANDS and ENTRY_OPERANDS are keyed on the resolved
# name, so `unlink` picks up write context and by-the-name resolution for free.
ALIASES = {'egrep':'grep','fgrep':'grep','gawk':'awk','mawk':'awk',
           'gsed':'sed',
           'less':'cat','more':'cat',
           'tac':'cat','rev':'cat','nl':'cat',
           'od':'cat',
           'strings':'cat','cmp':'cat',
           'zcat':'cat','gzcat':'cat','bzcat':'cat','xzcat':'cat',
           'unlink':'rm'}

# Read-classified commands whose trailing positionals are OUTPUT files (Q37):
# value = index of the first output operand among the file positionals
# (`uniq IN OUT` / `xxd IN OUT` write operand 1). Those operands are checked
# as writes — no read-prefix exemption, and sibling-checkout writes deny —
# while earlier operands stay reads. Only valid for SPEC rows with no
# file_flags and prog 0, where files_in_command() returns exactly the
# positional operands in order (a unit test pins this row shape).
OUTPUT_POSITIONALS = {'uniq': 1, 'xxd': 1}
# Commands whose file operands name a directory ENTRY rather than the contents
# of what it points at. `rm` (and `unlink`, which aliases to it) unlinks the
# name it is given and `mv` renames it, so neither writes through a symlink
# operand — the link is what the command
# touches, and its target is a file the command never opens. Resolving such an
# operand to its target is what made `rm <link into a sibling checkout>` deny a
# removal that lands nothing on the wrong branch.
#   'all'     — every file operand (rm).
#   'sources' — every operand but the destination (mv). `mv src dirlink` moves
#               INTO the directory the link names, so a destination keeps
#               following links; under `-t DIR` the destination is the flag's
#               value and every positional is a source.
# Read commands are deliberately absent: `cat link` does follow the link, and
# exempting a final component on a read path would let a symlink launder itself
# into the claude_code_dirs() read exemption.
ENTRY_OPERANDS = {'rm': 'all', 'mv': 'sources'}


# Maximum candidates the loop-variable expansion will ever materialise — both
# the values a single loop variable may be bound to and the cross product a
# token using several of them stands for. A token naming k loop variables
# expands to the product of their candidate counts, so three nested `for`s over
# 256 literals each make `cat $a/$b/$c` 16.7M paths to realpath: the hook ran
# past two minutes, and a hook that doesn't answer is a non-blocking error, so
# the guard enforces nothing at all. Over-cap POISONS (the variable drops, the
# token stays runtime-expanded -> `ask`); it never truncates, which would check
# a prefix of the candidates and silently allow the rest.
MAX_LOOP_CANDIDATES = 256

BRACE_MAX_OPEN = 64
BRACE_MAX_LEN = 4096
BRACE_SEQ_RE = re.compile(
    r'(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?\Z'
    r'|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?\Z')


def _brace_sequence(body):
    """The members of a `{x..y[..step]}` body, or None if bash keeps it literal."""
    m = BRACE_SEQ_RE.match(body)
    if not m:
        return None
    if m.group(1) is not None:
        a, b, step = m.group(1), m.group(2), m.group(3)
        lo, hi, conv = int(a), int(b), str
        padded = any(len(x.lstrip('-')) > 1 and x.lstrip('-')[0] == '0'
                     for x in (a, b))
        if padded:
            width = max(len(a), len(b))

            def conv(n):
                return ('-' + str(-n).zfill(width - 1) if n < 0
                        else str(n).zfill(width))
    else:
        lo, hi, step, conv = ord(m.group(4)), ord(m.group(5)), m.group(6), chr
    step = abs(int(step or 1)) or 1
    rng = range(lo, hi + 1, step) if lo <= hi else range(lo, hi - 1, -step)
    if len(rng) > MAX_LOOP_CANDIDATES:
        return []
    return [conv(n) for n in rng]


def _brace_parts(word, start):
    """For the `{` at `start`, return (index of its `}`, its alternatives), or
    None where bash leaves that brace literal."""
    depth, commas = 0, []
    for i in range(start, len(word)):
        c = word[i]
        if c == '{':
            depth += 1
        elif c == ',' and depth == 1:
            commas.append(i)
        elif c == '}':
            depth -= 1
            if depth:
                continue
            if commas:
                cuts = [start] + commas + [i]
                return i, [word[cuts[k] + 1:cuts[k + 1]]
                           for k in range(len(cuts) - 1)]
            seq = _brace_sequence(word[start + 1:i])
            return None if seq is None else (i, seq)
    return None


def brace_expand(word):
    """The words bash's brace expansion makes of `word`, in bash's order, or
    None past MAX_LOOP_CANDIDATES. A `${` opens a parameter, not a list.

    A word past BRACE_MAX_OPEN braces or BRACE_MAX_LEN characters is None
    unread: each brace rescans the word and recurses once, so an unbounded
    one ran past the hook's timeout or out of stack.
    """
    if word.count('{') > BRACE_MAX_OPEN or len(word) > BRACE_MAX_LEN:
        return None
    for i, c in enumerate(word):
        if c != '{' or (i and word[i - 1] == '$'):
            continue
        found = _brace_parts(word, i)
        if not found:
            continue
        end, parts = found
        if not parts:
            return None
        out = []
        for part in parts:
            tails = brace_expand(part + word[end + 1:])
            if tails is None:
                return None
            out += [word[:i] + t for t in tails]
            if len(out) > MAX_LOOP_CANDIDATES:
                return None
        return out
    return [word]


def brace_words(tok):
    """The operands bash makes of `tok` by brace expansion, or None where the
    hook cannot say (over the cap, or a brace only partly quoted).

    A word written plain expands as bash does, dropping the empty words bash
    drops, which is what lets `{../x,}` name `../x` alone. A wholly quoted word
    stays literal. A plain `str` has lost its quoting record (an `--opt=val`
    value, a spliced variable), so both readings are judged.
    """
    if '{' not in tok or getattr(tok, 'quoted_chars', 0) == len(tok):
        return [tok]
    words = brace_expand(tok)
    if words is None:
        return None
    if words == [tok]:
        return words
    if not isinstance(tok, QuotedStr):
        return [tok] + words
    if tok.quoted_from is not None:
        return None
    return [w for w in words if w]


def literal_assignment_value(raw, allow_glob=False):
    """Return the literal an assignment RHS resolves to, or None if bash
    might expand or word-split it into something the hook can't predict.

    ``raw`` is post-shlex (quotes removed). A leading ``~``/``~/…`` is
    expanded like bash expands it in assignments; ``~user`` and an unresolvable
    home stay unresolvable. An empty value is rejected because ``f=(a b)``
    tokenizes as ``f=`` + a paren run — treating it as the scalar empty
    string would miss the array's real ``$f`` (its first element).

    ``allow_glob`` keeps ``*?[`` instead of rejecting them; only
    ``literal_for_item`` passes it, and only it carries the argument for why a
    pattern is safe to keep.

    On a drive-resolving platform a leading Windows drive prefix is exempt from
    the ``:`` rule (Q48); a second colon anywhere in the value still rejects it.
    """
    if not raw:
        return None
    if raw == '~' or raw.startswith('~/'):
        raw = expand_tilde(raw)
    if raw.startswith('~'):
        return None
    impure = IMPURE_ITEM_CHARS if allow_glob else IMPURE_VALUE_CHARS
    rest = raw[2:] if DRIVE_PATHS and DRIVE_PREFIX_RE.match(raw) else raw
    if any(c in impure for c in rest):
        return None
    return raw


def literal_for_item(raw):
    """Return the literal a `for VAR in <list>` item resolves to, or None when
    bash would expand it into paths the hook can't predict (issue 70).

    Reuses the assignment-RHS purity test (``literal_assignment_value``) — same
    tilde handling, same rejection of ``$``/backtick/whitespace — then
    ADDITIONALLY rejects brace items (``{a,b}``, ``a{1..3}``): unlike an
    assignment RHS, a for-list item IS brace-expanded by bash, so treating
    ``{a,b}`` as the literal string would miss the real ``a``/``b`` paths. A
    rejected item poisons the loop variable (today's runtime-expanded ``ask``).

    A glob item is kept, as the pattern itself (issue 99). ``*``, ``?`` and
    ``[…]`` never match ``/``, so every path bash expands the pattern into has
    the pattern's own segment structure and resolves against the same
    directory: realpath the pattern and the answer holds for the whole
    expansion. This is already how a glob written straight into a file argument
    is treated (``cat docs/*.md`` allows, ``cat /etc/*.conf`` asks), so the
    loop form now agrees with the direct form — including for a pattern that
    escapes (``../*.md``), which resolves outside and prompts rather than
    needing a separate containment rule. Braces are still rejected above, so
    ``x{,/../..}`` can't smuggle a shorter path past the proxy.

    The proxy holds only for patterns whose segment count is fixed. Under
    ``shopt -s globstar`` a ``**`` matches a variable number of segments,
    including zero (``docs/**`` expands to ``docs/`` as well as
    ``docs/sub/b.md``), so a trailing ``../`` in the loop body can climb higher
    at runtime than the pattern shows — a missed prompt, not an extra one.
    Globstar is off by default in bash; closing this needs match enumeration
    (Q47).
    """
    val = literal_assignment_value(raw, allow_glob=True)
    if val is None:
        return None
    if '{' in val or '}' in val:
        return None
    return val


def for_loop_binding(g, loopmap):
    """Classify a command group as a `for NAME in <list>; …` loop header.

    Returns:
      * ``(name, [values])`` — a list of literals and/or globs: record the
        candidate set so ``$NAME`` in a later file arg is validated against
        every value (issue 70), a glob standing for its whole expansion
        (issue 99).
      * ``(name, None)`` — a `for NAME in` whose list has any non-literal or
        brace item, an empty list, a list over MAX_LOOP_CANDIDATES values, or a
        `for NAME` with no `in` (iterates ``"$@"``): the caller drops NAME from
        the maps, keeping today's poison.
      * ``None`` — not a `for NAME in` header at all (the `for ((…))` arithmetic
        form tokenizes with ``(`` at ``g[1]``), so the caller's existing
        ``poison_vars`` path runs unchanged.

    Must be called on the post-substitution tokens: a list item like ``$SP/a``
    with ``SP`` a known literal has already been resolved, so the bound value
    matches what bash iterates.

    A list item may also use an enclosing loop's variable — ``for d in docs/*;
    do for f in "$d"/*.md`` — so items are first expanded over ``loopmap``, and
    the inner variable binds one candidate per (outer candidate, item) pair.
    The cross product is what bash actually visits, and each pair is a
    pattern-as-proxy in the issue 99 sense: the outer candidate contributes
    whole segments, so the concatenation still has the segment structure of
    every path it expands to. Expanding before the caller rebinds ``name``
    reads the outer value, which is what bash expands the list with even when
    the inner loop reuses the name.

    The value count is capped incrementally, per item as well as in total, so a
    list that would blow past MAX_LOOP_CANDIDATES stops being expanded at the
    cap rather than after materialising the whole cross product (Q46).
    """
    if len(g) < 2 or os.path.basename(g[0]) != 'for':
        return None
    name = g[1]
    if not IDENT_RE.fullmatch(name) or name in NEVER_PROPAGATE:
        return None
    if len(g) < 3 or g[2] != 'in':
        return (name, None)                       # `for NAME` over "$@"
    items = g[3:]
    if not items:
        return (name, None)                       # empty list -> body never runs
    values = []
    for it in items:
        cands = expand_loop_candidates(it, loopmap)
        if cands is None:
            return (name, None)                   # over-cap item -> poison
        for cand in cands:
            val = literal_for_item(cand)
            if val is None:
                return (name, None)               # non-literal item -> poison
            values.append(val)
            if len(values) > MAX_LOOP_CANDIDATES:
                return (name, None)               # over-cap list -> poison
    return (name, values)


def expand_loop_candidates(tok, loopmap):
    """Expand every `$NAME`/`${NAME}` whose NAME is a for-loop variable into the
    full set of concrete tokens bash iterates over (issue 70).

    ``loopmap`` maps a loop variable to its candidate list (recorded by
    ``for_loop_binding`` from a ``for NAME in …`` list of literals and globs). A
    token using such a variable stands for one path per candidate — and bash
    visits ALL of them — so the caller checks every expansion and prompts if ANY
    lands outside the workspace. The candidate set is bash's iteration list,
    with a glob candidate resolving where its whole expansion resolves
    (``literal_for_item``), so an outside path can never slip past; a
    stale/over-broad set only ever adds candidates, which can prompt but never
    wrongly allow.

    Returns ``[tok]`` unchanged when the token uses no loop variable (or holds a
    backtick the hook won't evaluate). Several distinct loop variables in one
    token expand as the cross product; order is deterministic (variable order,
    then candidate order) so reasons and tests stay stable.

    Returns None when that cross product would exceed MAX_LOOP_CANDIDATES — its
    size is the product of the per-variable candidate counts, so it is known
    before any expansion happens and the work is never done (Q46). Callers treat
    None as a poison: the token keeps the runtime-expanded ``deny`` it had before
    loop propagation existed. It is deliberately not a truncation to the first N
    candidates, which would check a prefix and silently allow the rest.
    """
    if not loopmap or '$' not in tok or '`' in tok:
        return [tok]
    names = []
    for m in VAR_USE_RE.finditer(tok):
        nm = m.group(1) or m.group(2)
        if nm in loopmap and nm not in names:
            names.append(nm)
    if not names:
        return [tok]
    total = 1
    for nm in names:
        total *= len(loopmap[nm])
        if total > MAX_LOOP_CANDIDATES:
            return None
    results = [tok]
    for nm in names:
        expanded = []
        for r in results:
            for val in loopmap[nm]:
                expanded.append(substitute_vars(r, {nm: val}))
        results = expanded
    return results


def substitute_vars(tok, varmap):
    """Replace plain `$NAME`/`${NAME}` uses whose literal value is known.

    Unknown names are left in place (the remaining `$` keeps today's
    runtime-expanded `deny`). Tokens containing backticks are returned
    untouched: they hold old-style command substitution the hook can't
    evaluate, and leaving the `$` alone keeps the secure default.
    """
    if not varmap or '$' not in tok or '`' in tok:
        return tok

    def repl(m):
        name = m.group(1) or m.group(2)
        return varmap[name] if name in varmap else m.group(0)

    out = VAR_USE_RE.sub(repl, tok)
    if out == tok:
        return tok                                # keep a QuotedStr's record
    if getattr(tok, 'quoted_chars', 0) == len(tok):
        # A value spliced into a wholly quoted word is quoted too (Q335).
        out = QuotedStr(out)
        out.quotes, out.quoted_from, out.glued = tok.quotes, 0, tok.glued
        out.quoted_chars = len(out)
    return out


def apply_assignment_group(g, varmap, persists, textmap=None):
    """If ``g`` is nothing but variable assignments — ``NAME=VAL ...`` or
    ``export [-flag] NAME=VAL ...`` — fold them into ``varmap`` and return
    the list of assigned names; else return None with ``varmap`` untouched.

    ``textmap`` takes the values ``varmap`` turns away for their whitespace or
    glob characters but that expand nothing: as a path they would split, but
    spliced into a double-quoted sed script they are exactly this text (Q335).

    Must be called on the PRE-substitution tokens: bash decides what is an
    assignment before expansion, so ``$f`` expanding to ``g=x`` runs a
    command named ``g=x`` rather than assigning ``g``.

    Values are substituted and applied left to right, matching bash
    (``a=x b=$a`` sets ``b`` from the new ``a``). A name is dropped from the
    map instead of set when its value isn't a provable literal, when the
    group can't persist to later commands (``persists`` False: inside a
    subshell, a pipeline segment, or backgrounded), or when bash treats the
    name specially (NEVER_PROPAGATE). Dropping only ever restores the
    runtime-expanded `deny`. A bare ``export NAME`` re-exports without
    changing the value, so it neither sets nor drops.
    """
    toks = g
    if toks and toks[0] == 'export':
        pairs = []
        for t in toks[1:]:
            if t.startswith('-'):
                continue
            # `export` is a builtin and parses its own operands after quote
            # removal, so `export 'A=1'` assigns where a bare `'A=1'` -- a
            # command bash looks for and fails to find -- does not (Q170).
            if ASSIGNMENT_RE.match(t):
                pairs.append(t)
            elif not IDENT_RE.fullmatch(t):
                return None
    else:
        if not toks or not all(is_assignment(t) for t in toks):
            return None
        pairs = toks
    names = []
    for t in pairs:
        name, form, raw = split_assignment(t)
        names.append(name)
        text = substitute_vars(raw, varmap)
        val = literal_assignment_value(text)
        if textmap is not None:
            textmap.pop(name, None)
            if val is None and text and form == ASSIGN_PLAIN and persists \
                    and name not in NEVER_PROPAGATE and not text.startswith('~') \
                    and '$' not in text and '`' not in text:
                textmap[name] = text
        # `NAME+=v` resolves to the old value plus `v`. Paths are resolved from
        # this map, and an append onto a value it cannot prove is not
        # resolvable -- so drop the name, which is what it already does for a
        # value it cannot prove (Q174). `NAME[sub]=v` too: `$NAME` is
        # `${NAME[0]}`, and the subscript can be arithmetic (Q214).
        if val is None or form != ASSIGN_PLAIN or not persists \
                or name in NEVER_PROPAGATE:
            varmap.pop(name, None)
        else:
            varmap[name] = val
    return names


def printf_assigns(args):
    """True when a ``printf`` invocation could assign to a variable.

    ``-v NAME`` is printf's only assigning form, and bash stops reading
    options at the first non-option word — so ``printf "%s" "$f"`` cannot
    assign however its arguments expand. Treating every printf as an
    arg-assigner cost the map on any ``$`` argument, dropping ``f`` and
    prompting on a later ``docs/$f`` (Q65).

    Only the leading option region is scanned: ``--`` ends it, ``-v`` and the
    glued ``-vNAME`` are the assigning form, and an option-region token still
    holding a ``$`` is unresolvable — unquoted, it word-splits into ``-v
    NAME`` and does assign — so it counts as one.
    """
    for t in args:
        if t == '--':
            return False
        if t.startswith('-v') or '$' in t:
            return True
        if not t.startswith('-'):
            return False
    return False


def unglue_printf_v(t):
    """Strip a leading ``-v`` from a glued ``printf -vNAME`` argument.

    bash accepts the name glued to the flag, and the assigned name is then
    behind a ``-`` that ``IDENT_RE`` won't match past — so the name-poisoning
    loops need it unstuck or ``printf -vf`` silently keeps ``f`` in the map.
    """
    return t[2:] if t.startswith('-v') and t != '-v' else t


def poison_vars(g, varmap):
    """Conservatively drop map entries a (non-assignment) command group might
    mutate. Called on the post-substitution tokens so an expanded builtin
    name (``R=read; $R f``) is still recognised.

    ``eval``/``source``/``.`` can assign anything — the whole map dies.
    Arg-assigner builtins (`read f`, `for f in …`, `declare f=…`, ...) poison
    every argument that could be a variable name; an argument still holding a
    ``$`` names a variable the hook can't identify, so the whole map dies
    (and ``read`` & co. also clobber their implicit result vars). Any token
    shaped like a mutation (``f=…`` command prefix, ``f+=…``, ``f[0]=…``,
    ``f++``, or an ``f`` immediately followed by an ``=…`` token from a torn
    ``(( f = x ))``) poisons that name. Poisoning only removes entries, so
    it can only cause an `ask`, never an `allow`.

    Inline env assignments come off before the dispatch too, or a prefix hides
    the command behind it — ``LC_ALL=C read f`` matched no rule and left ``f``
    on the map at its stale in-workspace literal, so a later ``cat $f/x``
    allowed where the bare ``read f`` asked (Q69). The prefix names are still
    poisoned: bash scopes such an assignment to the one command, but a special
    builtin under ``set -o posix`` keeps it.
    """
    if not varmap:
        return
    kw_g = strip_sh_keywords(g)
    rest = strip_env_prefix(kw_g)
    for t in kw_g[:len(kw_g) - len(rest)]:
        # `strip_env_prefix` peels `NAME+=v` too, so the name has to come off
        # the same way it does everywhere else -- splitting on `=` would poison
        # `NAME+` and leave `NAME` on the map at its stale value (Q174).
        varmap.pop(split_assignment(t)[0], None)
    if rest:
        name0 = os.path.basename(rest[0])
        if name0 in POISON_ALL_CMDS:
            varmap.clear()
            return
        args = rest[1:]
        if name0 in ARG_ASSIGNER_CMDS and (
                name0 != 'printf' or printf_assigns(args)):
            if name0 == 'printf':
                args = [unglue_printf_v(t) for t in args]
            for t in args:
                if '$' in t:
                    varmap.clear()
                    return
                m = IDENT_RE.match(t)
                if m:
                    varmap.pop(m.group(0), None)
            for n in ('REPLY', 'MAPFILE', 'OPTARG', 'OPTIND'):
                varmap.pop(n, None)
            return
    for j, t in enumerate(g):
        m = ASSIGNISH_RE.match(t)
        if m:
            varmap.pop(m.group(1), None)
        elif IDENT_RE.fullmatch(t) and j + 1 < len(g) \
                and g[j + 1].startswith('='):
            varmap.pop(t, None)


def clobbers_ifs(g):
    """True when group ``g`` may leave IFS holding a value the hook can't see.

    A changed IFS re-splits every later expansion, so a value the hook checks
    as one word can reach the command as several: under ``IFS=x``,
    ``f=docs/x/opt/secret`` resolves inside the workspace for the hook but
    reaches ``cat`` as ``docs/`` and ``/opt/secret`` (Q49).

    ``apply_assignment_group`` catches the plain and ``export NAME=`` forms.
    This catches the rest — ``eval``/``source``/``.``, which can set it
    invisibly, and the arg-assigner builtins whose arguments name it
    (``declare IFS=x``, ``read IFS``, ``printf -v IFS``, and the ``for IFS in
    …`` header ``for_loop_binding`` refuses to bind). An argument still holding
    a ``$`` names a variable the hook can't identify, so it counts too.

    Dispatch mirrors ``poison_vars`` so the two can't disagree about what a
    group assigns. That costs a ``select`` list containing a ``$`` an early end
    to propagation, which can only cause an `ask`.

    ``unset`` is exempt: bash word-splits on the default IFS while IFS is
    unset, and the default is what the hook already models.

    An inline env assignment is scoped to its own command and bash splits that
    command's words with the old IFS, so an ``IFS=x cat …`` prefix leaves
    nothing for later groups to mis-split. It still has to come off before the
    dispatch, or it hides a command that does persist — ``LC_ALL=C read IFS``
    (Q69).
    """
    rest = strip_env_prefix(strip_sh_keywords(g))
    if not rest:
        return False
    name0 = os.path.basename(rest[0])
    if name0 in POISON_ALL_CMDS:
        return True
    if name0 == 'unset' or name0 not in ARG_ASSIGNER_CMDS:
        return False
    args = rest[1:]
    if name0 == 'printf':
        if not printf_assigns(args):
            return False
        args = [unglue_printf_v(t) for t in args]
    for t in args:
        if '$' in t:
            return True
        m = IDENT_RE.match(t)
        if m and m.group(0) == 'IFS':
            return True
    return False


def split_eq(tok):
    """--opt=val -> ('--opt','val'); otherwise (tok, None)."""
    if tok.startswith('--') and '=' in tok:
        k, v = tok.split('=', 1)
        return k, v
    return tok, None


def _split_short_flags(tok, spec):
    """Read a short-option word the way getopt does: `-rt/x` is `-r`, then `-t`
    with the value `/x`.

    Returns `(flags, key, value)`: every flag in the word, the one that takes a
    value (None when none does) and the text attached to it (None when the value
    is the next word). A character that cannot name an option ends the read,
    because `tail -$n f` holds an expansion there and not a `-n`.
    """
    flags = []
    for j, ch in enumerate(tok[1:], 1):
        if not (ch.isalnum() or ch == '.'):
            break
        key = '-' + ch
        flags.append(key)
        if key in spec['file_flags'] or key in spec['consume']:
            return flags, key, tok[j + 1:] or None
        if not spec.get('clusters', True):
            break
    return flags, None, None


def expand_tilde(tok):
    """Expand a leading `~` or `~/…` to the home directory (bash does this
    deterministically).

    Returns the expanded absolute path, or the token unchanged when it can't be
    resolved here: a `~user`/`~+`/`~-` prefix (no plain `~` or `~/`) or no
    resolvable home. Callers still defer on a returned token that begins with
    `~` or contains an expanding `$` (see EXPANSION_RE), so only the
    deterministic, fully-resolvable cases are expanded
    — `~user`'s pwd lookup and `~+`/`~-`'s dir-stack state stay out of scope.

    The home comes from :func:`resolved_home`, not `$HOME`: on Windows the hook
    runs under cmd.exe with `HOME` unset, so reading the variable left `~/x`
    unexpanded and the hook deferred while bash expanded it anyway (Q43).
    """
    if tok == '~' or tok.startswith('~/'):
        home = resolved_home()
        if home:
            return home if tok == '~' else os.path.join(home, tok[2:])
    return tok


def ln_operands(tokens):
    """For an `ln ...` command, return `(sources, destination, dest_is_link)`.

    Returns None when the command isn't `ln`. Every operand `ln` touches is in
    one of the two halves, so a caller that checks both has covered the whole
    command — including the multi-source form (`ln a b destdir/`) and the
    `-t DIR` form, which `classify_ln` declines to stage.

    The destination is the `-t`/`--target-directory` value when one is given,
    else the last positional when there are two or more, else None: a lone
    positional (`ln SRC`) has no destination operand, because POSIX puts the
    link at `basename(SRC)` in the current directory and that is a name this
    function has no token for.

    `dest_is_link` is True only when the destination is the link's own path —
    the `ln SRC LINK` form. Under `-t DIR`, and in the multi-source form, the
    destination is a directory the links are created *inside*.

    `-S`/`--suffix` and `--backup` are consumed so their values don't surface
    as positionals; other flags fall through harmlessly.
    """
    if not tokens or os.path.basename(tokens[0]) != 'ln':
        return None
    consume = {'-S': 1, '--suffix': 1, '--backup': 1}
    target_dir_flags = {'-t': 1, '--target-directory': 1}
    spec = {'consume': consume, 'file_flags': target_dir_flags}
    positionals, target_dir = [], None
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        if not end_opts and tok == '--':
            end_opts = True; i += 1; continue
        if not end_opts and tok.startswith('-') and tok != '-':
            key, inline = split_eq(tok)
            if not tok.startswith('--'):
                _, key, inline = _split_short_flags(tok, spec)
            if key in target_dir_flags:
                if inline is not None:
                    target_dir = inline; i += 1; continue
                if i + 1 < n:
                    target_dir = tokens[i+1]
                i += 2; continue
            if key in consume:
                i += 1 + (0 if inline is not None else consume[key]); continue
            i += 1; continue
        positionals.append(tok); i += 1
    if target_dir is not None:
        return (positionals, target_dir, False)
    if len(positionals) >= 2:
        return (positionals[:-1], positionals[-1], len(positionals) == 2)
    return (positionals, None, False)


def ln_is_symbolic(tokens):
    """True when an `ln ...` command makes symbolic links (`-s`/`--symbolic`).

    Only the plain spellings count: `-s` alone or inside a cluster of flags
    that take no value, `--symbolic`, and an abbreviation of it down to `--sy`
    (`--s` is ambiguous with `--suffix`). A value-taking flag, or an
    abbreviation of one, consumes its value, so `-S -s` and `--suf -s` are
    suffixes rather than the flag. Anything unrecognised reads as a hard link,
    which keeps the stricter judgement.
    """
    return ln_has_flag(tokens, 's', '--symbolic')


def ln_has_flag(tokens, short, long=None):
    """True when `ln`'s options carry the short flag `short`, or `long` or an
    abbreviation of it down to four characters, read as `ln_is_symbolic`
    describes."""
    i, n = 1, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == '--':
            break
        if tok.startswith('--'):
            key, inline = split_eq(tok)
            if long and len(key) >= 4 and long.startswith(key):
                return True
            # GNU takes any unambiguous abbreviation, so `--suf -s` is a suffix.
            if inline is None and any(
                    o.startswith(key) for o in
                    ('--suffix', '--backup', '--target-directory')):
                i += 1
        elif tok.startswith('-') and tok != '-':
            for j, ch in enumerate(tok[1:], 1):
                if ch == short:
                    return True
                if ch in 'St':
                    if j == len(tok) - 1:
                        i += 1
                    break
        i += 1
    return False


def classify_ln(tokens):
    """For an `ln ...` command, return `(target_token, link_token_or_None)` for
    the forms whose link path is a token the staging logic can pin down.

    Returns None when the command isn't `ln`, when it uses the multi-source
    form (3+ positionals — `ln a b destdir/`), or when `-t DIR` names the
    destination directory. Both of those put the link at
    `DIR/basename(SRC)`, a path built at runtime rather than written in the
    command, so there is no link token to record.

    Both the symbolic-link form (`ln -s`) and the hard-link form (`ln SRC LINK`
    without `-s`) are recognised — the threat model is identical: a later read
    through LINK reaches a file that may resolve outside the workspace, and the
    lexical `realpath` check would otherwise miss it because bash hasn't
    created LINK yet. Hard links can't cross filesystems, so the exposure is
    narrower in practice, but the bypass shape is the same on a single volume.
    """
    ops = ln_operands(tokens)
    if ops is None:
        return None
    sources, dest, dest_is_link = ops
    if len(sources) != 1:
        return None
    if dest is None:
        return (sources[0], None)
    return (sources[0], dest) if dest_is_link else None


def classify_dd(tokens):
    """For a `dd` command, return the list of file operands (`if=`/`of=` values).

    Returns None when the command isn't `dd`. Returns `[]` when `dd` is invoked
    with no `if=`/`of=` operands (still guarded, just no files to check).

    `dd` doesn't take POSIX-style flags — every argument is `KEY=VALUE`. Only
    `if=PATH` (read source) and `of=PATH` (write destination) name files; other
    operands (`bs=`, `count=`, `conv=`, `iflag=`, `oflag=`, `seek=`, `skip=`,
    `status=`) are values, not paths. The prefix check is strict: `iflag=` does
    not start with `if=`, and `oflag=` does not start with `of=`.
    """
    if not tokens or os.path.basename(tokens[0]) != 'dd':
        return None
    files = []
    for t in tokens[1:]:
        if t.startswith('if=') or t.startswith('of='):
            files.append(t.split('=', 1)[1])
    return files


# --- Process kills (issue 125) -----------------------------------------------
# `pkill`/`killall` address a process by *pattern*, not by path, so a pattern
# naming only the program ("make check", "ginkgo") matches the same process in
# every checkout on the host — including sibling worktrees of this repo running
# their own sessions. That is a write to another session's work, addressed the
# one way the path checks above cannot see.
#
# A kill passes only when some operand ANCHORS the pattern to this workspace:
# the project root's directory name as a whole path component with a path
# separator on at least one side. A bare word does not count however distinctive
# it looks — the pattern is a substring match against a command line, not a path,
# and the hook has no way to judge whether `api` excludes a sibling.

# Flags whose *value* is the following token, so it is not a pattern operand.
# Both misparse directions are safe: swallowing a real pattern leaves nothing
# anchored (deny), and mistaking a value for an operand yields an unanchored
# operand (deny). Precision here buys fewer false denies, never a hole. The
# union of the procps-ng and BSD/macOS option sets is used, since the hook
# can't tell which implementation is on PATH.
KILL_CONSUME = {
    'pkill': frozenset({
        '-F', '--pidfile', '-G', '--group', '-J', '-M', '-N', '-P', '--parent',
        '-T', '-U', '--uid', '-g', '--pgroup', '-j', '-s', '--session',
        '-t', '--terminal', '-u', '--euid', '--signal', '--ns', '--nslist'}),
    'killall': frozenset({
        '-c', '-n', '--ns', '-o', '--older-than', '-s', '--signal',
        '-t', '-u', '--user', '-y', '--younger-than', '-Z', '--context'}),
}

# What counts as a path-component name character. A root named `repo` must not
# anchor inside `repo-branch1`, so `-`, `.` and `_` bind rather than separate.
KILL_ANCHOR_NAME = 'A-Za-z0-9._-'


def classify_pkill(tokens):
    """For a `pkill`/`killall` command, return `(name, [pattern operands])`.

    Returns None when the command isn't one of them. The operand list is empty
    for an invocation selecting purely by uid/ppid/session (`pkill -u karl`,
    `pkill -P 1234`) — still a kill with nothing tying it to this workspace, so
    the caller denies that too.

    Value-taking flags come off via `KILL_CONSUME`; `--opt=val` splits; `--`
    ends options; a signal flag (`-9`, `-TERM`) falls through as an ordinary
    flag and is skipped.
    """
    if not tokens:
        return None
    name = os.path.basename(tokens[0])
    consume = KILL_CONSUME.get(name)
    if consume is None:
        return None
    operands = []
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        if not end_opts and tok == '--':
            end_opts = True; i += 1; continue
        if not end_opts and tok.startswith('-') and tok != '-':
            key, inline = split_eq(tok)
            if key in consume and inline is None:
                i += 2; continue
            i += 1; continue
        operands.append(tok); i += 1
    return (name, operands)


# --- Windows `taskkill` (Q58) ------------------------------------------------
# Windows' own host-wide kill, and reachable from BOTH frontends — Git Bash
# spawns it as a native exe, PowerShell as a native command. `taskkill /IM
# node.exe` is `killall node`, so it earns the same verdict; it needs its own
# classifier because neither `KILL_CONSUME` nor a PS_SPEC row describes its
# grammar. Flags take a `/` or a `-` prefix (taskkill accepts both), or `//` once
# Git Bash's MSYS path mangling has had its say, and their names are
# case-insensitive. Nothing is positional: every selector is flagged, so a bare
# word is a syntax error rather than a pattern.
TASKKILL_CMDS = frozenset({'taskkill'})

# Value-taking flags. `/S` `/U` `/P` address a remote host and are not selection;
# the other three are.
TASKKILL_SELECTORS = frozenset({'fi', 'im', 'pid'})
TASKKILL_CONSUME = TASKKILL_SELECTORS | frozenset({'s', 'u', 'p'})

# A flag rather than an operand. `[A-Za-z?]+` is deliberately tight: it leaves a
# path-shaped token like `/tmp/x` to be read as an operand, and matches `/?`.
TASKKILL_FLAG_RE = re.compile(r'^(?:/{1,2}|-)([A-Za-z?]+)$')


def native_cmd_name(tok):
    """Command word normalized the way Windows resolves one: basename,
    lowercased, `.exe` dropped. `TASKKILL.EXE` and `taskkill` are one command to
    cmd.exe and to PowerShell alike."""
    name = os.path.basename(tok).lower()
    return name[:-4] if name.endswith('.exe') else name


def classify_taskkill(words):
    """For a `taskkill` command, return `(mode, [operand indices])`; else None.

    `mode` is 'pid' when every selector is a literal `/PID <digits>` — the by-pid
    kill left alone exactly as `kill 1234` and `Stop-Process -Id 1234` are, since
    it is the rewrite the deny recommends — and 'other' for anything else: an
    `/IM` image name, an `/FI` filter, a `/PID` the shell expands, or no selector
    at all. The caller denies an 'other' unless one of the operands anchors.

    Operands come back as INDICES into `words` so each frontend keeps its own
    token representation: PowerShell's anchor check needs the tokenizer's
    `expandable` flag, which a list of plain strings would drop.

    Returns None for a help invocation (`taskkill /?`), which kills nothing —
    the same reason `classify_mktemp` returns None for `--version`.
    """
    if not words or native_cmd_name(words[0]) not in TASKKILL_CMDS:
        return None
    kinds, operands = set(), []
    i, n = 1, len(words)
    while i < n:
        m = TASKKILL_FLAG_RE.match(words[i])
        if m is None:
            kinds.add('other')
            operands.append(i)
            i += 1
            continue
        key = m.group(1).lower()
        if key == '?':
            return None
        if key not in TASKKILL_CONSUME:
            i += 1                            # a switch (`/T`, `/F`) or unknown
            continue
        if key in TASKKILL_SELECTORS and i + 1 < n:
            if key == 'pid' and words[i + 1].isdigit():
                kinds.add('pid')
            else:
                kinds.add('other')
                operands.append(i + 1)
        i += 2
    if 'other' in kinds or not kinds:
        return ('other', operands)
    return ('pid', [])


# --- Pattern-fed kills (issue 125 follow-up) ---------------------------------
# The deny above names the kill command. The same blind kill dodges it by
# deriving pids from a pattern instead: `pgrep -f ginkgo | xargs kill`,
# `kill $(pgrep -f ginkgo)`, `ps … | grep ginkgo | awk '{print $1}' | xargs kill`.
# Worse, `grep` and `awk` are clean guarded commands, so the whole string used to
# come back `allow` — the guard green-lit the laundered kill rather than merely
# missing it.
#
# Two rules close it. A signalling command anywhere in the string suppresses the
# blanket `allow` (a clean guarded command must never speak for a kill); and the
# pattern operands of the pid *sources* run through the same
# `kill_operand_anchored` check the kill command's own pattern does.
#
# Q60 widened both. The pid source is `ps` itself, not the filter reading it — so
# a pipeline is caught whatever it filters with, and one with no filter at all
# (`ps -eo pid= | xargs kill`) is caught too. And `sh -c '<body>'` joins the
# constructs the hook refuses to vouch for, since the body is one opaque token.

SIGNAL_CMDS = frozenset({'kill', 'pkill', 'killall', 'taskkill'})

# An operand that was demonstrably not derived from a pattern: a literal pid or a
# job spec (`%1`, `%+`, `%make`). A `kill` whose operands are all of this shape
# can't be laundering anything, which is what keeps the common safe forms —
# `kill 1234`, `kill -0 4321` — clear of the rule even when they share a command
# string with a `pgrep`.
LITERAL_PID_RE = re.compile(r'^(?:\d+|%[-+%A-Za-z0-9_]*)$')

# grep-family rows whose leading positional is a pattern (see SPEC). `awk` and
# the other filters are deliberately absent: none of them is the pid source. `ps`
# is (see below), and the filter only decides which of its rows survive — so a
# pipeline is caught whatever it filters with, and reading an awk program is
# never needed. (Q60)
GREP_LIKE = frozenset({'grep', 'rg'})

# Shells whose `-c` operand is a command string. The body is one token to the
# tokenizer, so a group carrying one clears `guarded` and the string defers
# instead of emitting the blanket `allow` — same principle as the
# signalling-command suppression above, applied to a second opaque construct
# (Q60). The body is additionally re-analyzed as its own command string when the
# group runs it on this host; see `shell_c_bodies` (Q61).
SHELL_C_CMDS = frozenset({'sh', 'bash', 'zsh', 'dash', 'ksh'})

# Interpreters that run code the hook cannot read. They are deliberately NOT in
# SPEC — guarding an interpreter's file arguments is the documented non-goal
# (`docs/design.md`), and a bare `python3 x.py` still defers to normal
# permission rules. They are listed here for the narrower question of whether a
# clean guarded command elsewhere in the string may speak for them; see
# `interp_code_source`.
INTERP_CMDS = frozenset({
    'python', 'python2', 'python3', 'node', 'ruby', 'perl', 'php',
    'deno', 'bun', 'Rscript', 'osascript',
})

# How each interpreter reads its own options, so the operand walk in
# `interp_code_source` can tell an option's argument from the script (Q402).
# Each row is read off the interpreter's man page or `--help`, and checked
# against the binary where one was on hand: bash's and dash's `-o` takes the
# next word even from inside a cluster (`-eo pipefail`, `-oo a b`), zsh's and
# ksh's an attached one (`-oerrexit`), and perl's `-C` and ruby's `-W` only an
# attached one, so `perl -C 7 t.pl` runs `7`.
#
# A short letter maps to how it takes its argument:
#   flag    none
#   next    the next word, while the rest of the cluster stays letters
#   value   the rest of the cluster, else the next word
#   tail    the rest of the cluster only, which may be empty
#   digits  the digits that follow (`perl -0777pi`)
#   path    a `value` naming a file the interpreter loads, checked as a read
#   script  a `value` that IS the script (`php -f`)
#   cd      a `value` naming the directory the script resolves under
#   cdtail  a `tail` doing the same when it is not empty (`perl -x[dir]`)
#   code    code the hook cannot read: a `-c` body, a module, stdin
#   body    a shell's `-c`: the body is the first operand after the options
#   query   prints and exits, running nothing
# A letter or long option the row does not name is unknown. The walk then
# cannot say which word is the script, so every later word is a checked read.
# An unknown `--name=value` consumes no word, so the walk reads its value and
# goes on.
#
# Letters Q72 read as code stay code where the man page says otherwise --
# perl's and ruby's `-c` check syntax, php's `-c` names an ini file and its
# `-e` is profiling -- because un-reading one withdraws a defer.
InterpOptions = collections.namedtuple(
    'InterpOptions', 'short long short_default long_default plus dash dashdash')


def _interp_row(flags='', short=None, long=None, short_default=None,
                long_default=None, plus=False, dash='stdin', dashdash='end'):
    s = dict.fromkeys(flags, 'flag')
    s.update(short or {})
    lo = {'help': 'query', 'version': 'query'}
    lo.update(long or {})
    return InterpOptions(s, lo, short_default, long_default, plus, dash,
                         dashdash)


_BASH_LONG = dict.fromkeys(
    ('debug', 'debugger', 'dump-po-strings', 'dump-strings', 'login',
     'noediting', 'noprofile', 'norc', 'posix', 'pretty-print', 'restricted',
     'verbose'), 'flag')
_BASH_LONG.update({'init-file': 'value', 'rcfile': 'value'})
_SHELL = {'c': 'body', 's': 'code'}
_PYTHON = _interp_row('bBdEiIOPqsSuvxR3t', {
    'W': 'value', 'X': 'value', 'Q': 'value', 'c': 'code', 'e': 'code',
    'm': 'code', 'V': 'query', 'h': 'query', '?': 'query'}, {
    'check-hash-based-pycs': 'value', 'help-env': 'query',
    'help-xoptions': 'query', 'help-all': 'query'})
_NODE_VALUE = ('conditions', 'input-type', 'title', 'inspect-port',
               'icu-data-dir', 'openssl-config', 'redirect-warnings',
               'report-dir', 'report-directory', 'report-filename',
               'diagnostic-dir', 'disable-warning', 'dns-result-order',
               'unhandled-rejections', 'max-http-header-size',
               'test-reporter', 'test-reporter-destination',
               'test-name-pattern', 'test-skip-pattern', 'test-concurrency',
               'test-timeout', 'watch-path')
_NODE_FLAG = ('no-warnings', 'enable-source-maps', 'trace-warnings',
              'trace-deprecation', 'trace-uncaught', 'throw-deprecation',
              'no-deprecation', 'pending-deprecation', 'experimental-vm-modules',
              'experimental-strip-types', 'experimental-transform-types',
              'experimental-require-module', 'test', 'watch', 'inspect',
              'inspect-brk', 'inspect-wait', 'expose-gc', 'preserve-symlinks',
              'preserve-symlinks-main', 'abort-on-uncaught-exception',
              'frozen-intrinsics', 'interactive')
_NODE_LONG = dict.fromkeys(_NODE_VALUE, 'value')
_NODE_LONG.update(dict.fromkeys(_NODE_FLAG, 'flag'))
_NODE_LONG.update(dict.fromkeys(
    ('require', 'import', 'loader', 'experimental-loader', 'env-file',
     'env-file-if-exists'), 'path'))
_NODE_LONG.update(dict.fromkeys(('eval', 'print', 'check'), 'code'))
_PHP_LONG = dict.fromkeys(
    ('interactive', 'no-chdir', 'no-header', 'no-php-ini', 'usage', 'info',
     'syntax-check', 'modules', 'syntax-highlight', 'syntax-highlighting',
     'strip', 'ini'), 'flag')
_PHP_LONG.update(dict.fromkeys(
    ('bindpath', 'timing', 'define', 'server', 'rf', 'rfunction', 'rc',
     'rclass', 're', 'rextension', 'rz', 'rzendextension', 'ri', 'rextinfo'),
    'value'))
_PHP_LONG.update({'docroot': 'path', 'file': 'script', 'process-file': 'script'})
_PHP_LONG.update(dict.fromkeys(
    ('php-ini', 'profile-info', 'run', 'process-begin', 'process-code',
     'process-end'), 'code'))
_SH_BASH = _interp_row('abefhkmnptuvxBCEHPTilrD', dict(
    _SHELL, o='next', O='next'), _BASH_LONG, plus=True, dash='end')
INTERP_OPTIONS = {
    'bash': _SH_BASH,
    # Whichever shell `sh` is on the host -- bash, dash -- the flags of
    # either are safe, since the other rejects them and runs nothing. `-O` is
    # bash's shopt argument and zsh's plain letter, so it is left unknown.
    'sh': _interp_row('abefhkmnptuvxBCEHPTilrDIqV', dict(_SHELL, o='next'),
                      _BASH_LONG, plus=True, dash='end'),
    'dash': _interp_row('aCefnuvxIimqVEbl', dict(_SHELL, o='next'),
                        plus=True, dash='end'),
    # Every zsh letter is a no-argument option or an error, and every long
    # option an option name, but for `-o` and `--emulate`.
    'zsh': _interp_row('', dict(_SHELL, o='value'), {'emulate': 'next'},
                       short_default='flag', long_default='flag', plus=True,
                       dash='end'),
    'ksh': _interp_row('ilrDEabefhkmnprtuvxBCGH', dict(
        _SHELL, o='value', R='value'), plus=True, dash='end'),
    'python': _PYTHON, 'python2': _PYTHON, 'python3': _PYTHON,
    'perl': _interp_row('afhnpsStTuUwWXg', {
        '0': 'digits', 'l': 'digits', 'C': 'tail', 'd': 'tail', 'D': 'tail',
        'F': 'tail', 'i': 'tail', 'm': 'tail', 'M': 'tail', 'x': 'cdtail',
        'I': 'path', 'c': 'code', 'e': 'code', 'E': 'code', 'v': 'query',
        'V': 'query'}),
    'ruby': _interp_row('adlnpsSUvwy', {
        '0': 'digits', 'F': 'tail', 'i': 'tail', 'K': 'tail', 'W': 'tail',
        'x': 'cdtail', 'C': 'cd', 'E': 'value', 'I': 'path', 'r': 'path',
        'c': 'code', 'e': 'code', 'h': 'query'}, dict(
            dict.fromkeys(('jit', 'yjit', 'verbose', 'copyright',
                           'disable-gems'), 'flag'),
            **dict.fromkeys(('enable', 'disable', 'encoding', 'dump',
                             'external-encoding', 'internal-encoding'),
                            'value'))),
    'node': _interp_row('i', {
        'C': 'value', 'r': 'path', 'c': 'code', 'e': 'code', 'p': 'code',
        'h': 'query', 'v': 'query'}, _NODE_LONG),
    'php': _interp_row('aCqnlsHw', {
        'b': 'value', 'T': 'value', 'd': 'value', 'S': 'value', 't': 'path',
        'f': 'script', 'F': 'script', 'c': 'code', 'e': 'code', 'r': 'code',
        'B': 'code', 'R': 'code', 'E': 'code', 'h': 'query', '?': 'query',
        'i': 'query', 'm': 'query', 'v': 'query'}, _PHP_LONG,
        dashdash='stdin'),
    'osascript': _interp_row('i', {'l': 'value', 's': 'value', 'c': 'code',
                                   'e': 'code'}),
    'Rscript': _interp_row('', {'c': 'code', 'e': 'code'}, dict.fromkeys(
        ('verbose', 'vanilla', 'no-environ', 'no-site-file', 'no-init-file',
         'no-restore', 'no-save', 'save', 'restore', 'no-echo', 'slave',
         'quiet', 'silent'), 'flag')),
    # Both take a subcommand first, which no options row describes.
    'deno': _interp_row('', {'c': 'code', 'e': 'code'}),
    'bun': _interp_row('', {'c': 'code', 'e': 'code'}),
}

# An octal run, or `x` and hex: what perl's `-0` and `-l` and ruby's `-0` take.
_OPTION_DIGITS_RE = re.compile(r'x[0-9A-Fa-f]*|[0-7]*')

InterpWalk = collections.namedtuple('InterpWalk',
                                    'stop at reads unknown body moved')

# Command words that run a shell `-c` body in THIS filesystem. The body is only
# re-analyzed under one of these, because a path in it means nothing unless the
# shell it names is the host's: `docker exec c sh -c 'cat /var/lib/…'` and
# `kubectl exec p -- sh -c …` name paths inside a container, and `ssh h sh -c …`
# a path on another machine. Naming the local wrappers rather than the remote
# ones is what keeps a container runtime nobody has heard of yet from reading as
# local — an unlisted wrapper leaves the body unanalyzed, which is where it
# started. (Q61)
LOCAL_SHELL_WRAPPERS = frozenset({
    'env', 'find', 'ionice', 'nice', 'nohup', 'setsid', 'stdbuf', 'time',
    'timeout', 'xargs',
})

# Command wrappers peeled off the head so the command they run is judged as if
# typed bare (Q219): `env cat /etc/hosts` reads `/etc/hosts`, and left in place
# the wrapper takes the head and every lookup below misses. Each row is the
# wrapper's closed option grammar from `lib/bouncer_wrappers.py` (Q233),
# because the peel has to know where the command starts, and guessing an arity
# is how a value gets read as the command. A flag outside the row is not
# guessed at: see `peel_wrappers`.
WRAPPER_GRAMMAR = {name: bouncer_wrappers.WRAPPER_GRAMMAR[name] for name in (
    'env', 'nice', 'nohup', 'timeout', 'stdbuf', 'setsid', 'ionice', 'time',
    'xargs', 'command', 'builtin', 'exec', 'sudo', 'doas', 'caffeinate',
    'chrt', 'taskset', 'flock')}

# Short flags spelled as their long option, so one table says what each does.
# `doas` has no long options, so its letters are named for what they do here.
_WRAPPER_SHORT_LONG = {
    'env': {'C': 'chdir', 'S': 'split-string'},
    'time': {'o': 'output', 'V': 'version'},
    'xargs': {'a': 'arg-file'},
    'ionice': {'p': 'pid', 'P': 'pgid', 'u': 'uid'},
    'command': {'v': 'lookup', 'V': 'lookup'},
    'sudo': {'D': 'chdir', 'R': 'chroot', 'i': 'login', 'e': 'edit',
             'l': 'list', 'U': 'other-user', 'v': 'validate',
             'K': 'remove-timestamp', 'V': 'version'},
    'doas': {'C': 'config', 'L': 'remove-timestamp', 's': 'shell-alone'},
    'chrt': {'p': 'pid', 'm': 'max'},
    'taskset': {'p': 'pid'},
}

# Options after which the wrapper runs no command: the operands are names to
# look up (`command -v`) or process ids (`ionice -p`), or it prints and exits.
# `sudo -l` checks a command without running it, and `-U` is valid only beside
# it; `-v` and `-K` refresh or drop the timestamp. `doas -s` runs a shell and
# refuses a command beside it. Lowercase `sudo -k` runs the command.
_WRAPPER_RUNS_NOTHING = frozenset({'help', 'version', 'lookup', 'pid', 'pgid',
                                   'uid', 'list', 'other-user', 'validate',
                                   'remove-timestamp', 'shell-alone', 'max'})

# A scheduling priority, which `chrt` takes before the command.
_PRIORITY_RE = re.compile(r'^[+-]?\d+$')

# `nice -5` and `nice --5` are the obsolete adjustment spelling, still taken by
# both GNU and BSD `nice`.
_NICE_LEGACY_RE = re.compile(r'^-[-+]?\d+$')

# Bounds the peel, which an `env -S` splice could otherwise keep growing.
MAX_WRAPPER_PEEL = 16

def _unreadable_word(t):
    """True when the shell rewrites ``t`` before the wrapper sees it -- an
    expansion, a backtick, or a substitution the loop marked -- so it may
    become no word or several."""
    return bool(EXPANSION_RE.search(t)) or '`' in t or SUBST_MARK in t


# Commands whose operands this guard judges as paths, so an operand a wrapper
# hides from it is one it would have checked. `gh run view {}` behind `xargs`
# hides nothing the guard reads, and suppressing there is co-occurrence.
WRAPPED_OPERAND_HEADS = (frozenset(SPEC) | frozenset(ALIASES) | SHELL_C_CMDS
                         | {'ln', 'dd', 'mktemp'})


WrapperPeel = collections.namedtuple(
    'WrapperPeel', 'argv opaque appends external chdirs files')


def _long_option(key, table):
    """The long option ``key`` names in ``table``: an exact match, or a prefix
    of exactly one, which is what getopt_long accepts. None otherwise."""
    if key in table:
        return key
    hits = [k for k in table if k.startswith(key)]
    return hits[0] if key and len(hits) == 1 else None


def _peel_one(name, w, args, chdirs, files):
    """Read one wrapper's options and operands off ``args``.

    Returns ``(rest, True)`` with the command it runs, ``(None, True)`` when it
    runs none, or ``(rest, False)`` from the word it could not read. A `None`
    in ``chdirs`` is a directory the hook cannot know.
    """
    canon = _WRAPPER_SHORT_LONG.get(name, {})
    i, n, edit = 0, len(args), False

    def lost(words=()):
        if name == 'env':
            chdirs.append(None)                   # it may have been a `-C`
        return list(words) + args[i:], False

    while i < n:
        t = args[i]
        if t.startswith(('$', '`', SUBST_MARK)):
            return lost()                         # may expand to a flag
        if t == '--':
            i += 1
            break
        if t == '-' and name == 'env':            # `env -` is `env -i`
            i += 1
            continue
        if not t.startswith('-') or t == '-':
            break
        if name == 'nice' and _NICE_LEGACY_RE.match(t):
            i += 1
            continue
        if t.startswith('--'):
            key, eq, val = t[2:].partition('=')
            opt = _long_option(key, w.long)
            if opt is None:
                return lost()
            arity = w.long[opt]
            if arity == 'none' and eq:
                return lost()
            if arity == 'req' and not eq:
                if i + 1 >= n:
                    return None, True             # the wrapper errors out
                val = args[i + 1]
                i += 1
            i += 1
        else:
            opt = val = None
            for j, ch in enumerate(t[1:], 1):
                if ch in w.short_none:
                    flag = canon.get(ch)
                    if flag in _WRAPPER_RUNS_NOTHING:
                        return None, True
                    if flag == 'login':
                        chdirs.append(None)       # the target user's home
                    edit = edit or flag == 'edit'
                    continue
                if ch in w.short_opt:
                    break
                if ch not in w.short_val:
                    return lost()
                opt, val = canon.get(ch, ch), t[j + 1:]
                if not val:
                    if i + 1 >= n:
                        return None, True
                    val = args[i + 1]
                    i += 1
                break
            i += 1
        if opt in _WRAPPER_RUNS_NOTHING:
            return None, True
        if val is not None and _unreadable_word(val):
            # An `env -S` value is the command itself, so scan its words.
            return lost(val.split() if opt == 'split-string' else ())
        if opt == 'config':
            files.append((val, True, len(chdirs)))
            return None, True                     # `doas -C` checks, then exits
        if opt == 'chroot':
            # No path behind `sudo -R` means what it says on this disk,
            # absolute or relative, so no path can earn the command `allow`.
            return lost()
        if opt == 'login':
            chdirs.append(None)
        elif opt == 'edit':
            edit = True
        elif opt == 'chdir':
            chdirs.append(val)
        elif opt == 'output':
            files.append((val, False, len(chdirs)))
        elif opt == 'arg-file':
            files.append((val, True, len(chdirs)))
        elif opt == 'split-string':
            # `env -S` splits its value into words and runs them, so the
            # command is inside it. A value carrying an escape or an expansion
            # is split by env's own rules, which are not the shell's.
            if '\\' in val:
                return lost(val.split())
            try:
                words = shlex.split(val)
            except ValueError:
                return lost(val.split())
            args = words + args[i:]
            i, n = 0, len(args)
    if edit:
        # `sudo -e` runs no command: it edits each operand as a file.
        files.extend((f, False, len(chdirs)) for f in args[i:])
        return None, True
    if name in ('env', 'sudo'):
        # env(1) is not the shell: any operand holding `=` is an assignment,
        # whatever bash would make of its name (Q218). sudo's `is_envar` is
        # the same rule, except that a word starting with `/` or `=` is the
        # command.
        while i < n and '=' in args[i] and not (
                name == 'sudo' and args[i][0] in '/='):
            if _unreadable_word(args[i]):
                return args[i:], False
            i += 1
    elif name in ('timeout', 'taskset', 'chrt', 'flock'):
        # The DURATION, the CPU mask, the priority, or the lock file.
        if i >= n:
            return None, True
        if _unreadable_word(args[i]):
            return args[i:], False
        if name == 'chrt' and not _PRIORITY_RE.match(args[i]):
            return args[i:], True                 # no priority to skip
        if name == 'flock':
            if i + 1 >= n:
                return None, True                 # `flock FD` locks, runs nothing
            # flock creates the lock file it is handed (`O_CREAT`).
            files.append((args[i], False, len(chdirs)))
            if args[i + 1] in ('-c', '--command'):
                if n != i + 3:
                    return None, True             # usage error
                return ['sh', '-c', args[i + 2]], True
        i += 1
    return (args[i:] or None), True


def _scan_for_command(tokens):
    """``tokens`` from the first word naming a command the hook judges, else
    ``[]``. Used once a wrapper's grammar is lost: taking the first such word
    can only start the command too early, which reads more words as operands."""
    heads = (SPEC.keys() | ALIASES.keys() | SIGNAL_CMDS | SHELL_C_CMDS
             | INTERP_CMDS | WRAPPER_GRAMMAR.keys()
             | {'ln', 'dd', 'mktemp', 'ps', 'pgrep', 'find'})
    for i, t in enumerate(tokens):
        if not _unreadable_word(t) and native_cmd_name(t) in heads:
            return tokens[i:]
    return []


def strip_keywords(tokens):
    """`strip_sh_keywords`, except that a `time` the strip stops behind on a
    word starting with `-` goes back to the wrapper peel (Q319). bash reads
    `time -p -p cat f` as the keyword running `-p`, but under `--posix` and in
    dash `time` before an option is `/usr/bin/time`, which runs `cat`."""
    body = strip_sh_keywords(tokens)
    if body and body[0].startswith('-'):
        j = len(tokens) - len(body)
        while j and tokens[j - 1] in ('-p', '--'):
            j -= 1
        if j and tokens[j - 1] == 'time' and is_reserved_word(tokens[j - 1]):
            return tokens[j - 1:]
    return body


def peel_wrappers(tokens):
    """The command a group runs once its wrappers are peeled, as a
    :data:`WrapperPeel`.

    ``argv`` is that command, ``[]`` when the wrappers run none. ``opaque`` is
    True when its operands are not all in the string -- `xargs` appends its
    input -- or when a wrapper's grammar was lost to a flag outside its row or
    a word the shell expands. Lost grammar is never guessed past: the command
    is taken from the first later word naming one the hook judges, and the
    caller withholds `allow`, so a wrong guess costs a defer and never a silent
    read. ``appends`` marks an `xargs` among the wrappers. ``chdirs`` are
    `env -C` targets, in order; ``files`` are ``(token, is_read, n)`` for files
    the wrappers open themselves, from the cwd after the first ``n`` chdirs.
    """
    argv, lost, appends, external = list(tokens), False, False, False
    chdirs, files = [], []
    for _ in range(MAX_WRAPPER_PEEL):
        if not argv:
            break
        name = native_cmd_name(argv[0])
        w = WRAPPER_GRAMMAR.get(name)
        if w is None:
            break
        external = external or w.external
        appends = appends or name == 'xargs'
        rest, ok = _peel_one(name, w, argv[1:], chdirs, files)
        if rest is None:
            argv = []
            break
        if not ok:
            lost = True
            rest = _scan_for_command(rest)
        argv = rest
    return WrapperPeel(argv, lost or appends, appends, external, chdirs,
                       files)

# `find` runs a command from inside its own expression (Q237), after the start
# points and up to a `;`, or a `+` straight after a `{}`, so neither the lookup
# nor the wrapper peel reaches it. The value says whether the command runs in
# the directory of the match rather than find's own.
FIND_EXEC_PRIMARIES = {'-exec': False, '-ok': False,
                       '-execdir': True, '-okdir': True}

# Primaries writing the file they name. `-fprintf` takes a format after it,
# which the scan steps over as an ordinary word.
FIND_WRITE_PRIMARIES = frozenset({'-fprint', '-fprint0', '-fprintf', '-fls'})

# Options ahead of the start points, GNU and BSD together. BSD's `-f PATH`
# names a start, attached or not, and GNU's `-D LIST` takes a value; a GNU
# primary spelled `-f…` is not BSD's attached form.
_FIND_FLAG_RE = re.compile(r'^-(?:[HLPEXdsx]+|O\d*)$')
_FIND_F_PRIMARIES = frozenset({'-false', '-fls', '-follow', '-fprint',
                               '-fprint0', '-fprintf', '-fstype',
                               '-files0-from'})

FindParts = collections.namedtuple(
    'FindParts', 'starts opaque commands deletes writes reads')


def find_parts(argv):
    """What a `find` invocation ``argv`` touches, as :data:`FindParts`.

    ``starts`` are the start points, `.` when none is written (GNU's default;
    BSD refuses to run). ``opaque`` is True when start points come from a file
    the string does not show, which is GNU's `-files0-from`. ``commands`` are
    ``(argv, in_match_dir, plus)`` per `-exec`-family primary, ``deletes`` is
    True under `-delete`, and ``writes``/``reads`` are files find opens itself.

    A primary's value is not told apart from a primary, so `-name -delete`
    reads as a delete. That direction only ever finds more to check.
    """
    starts, opaque, cmds, deletes, writes, reads = [], False, [], False, [], []
    n, i = len(argv), 1
    while i < n:
        t = argv[i]
        if t == '--':
            i += 1
            break
        if t in ('-f', '-D') and i + 1 < n:
            if t == '-f':
                starts.append(argv[i+1])
            i += 2
        elif t.startswith('-f') and t not in _FIND_F_PRIMARIES:
            starts.append(t[2:])
            i += 1
        elif _FIND_FLAG_RE.match(t):
            i += 1
        else:
            break
    while i < n and not (argv[i].startswith('-') and argv[i] != '-') \
            and argv[i] not in ('(', ')', '!', ','):
        starts.append(argv[i])
        i += 1
    while i < n:
        t = argv[i]
        if t in FIND_EXEC_PRIMARIES:
            j = i + 1
            while j < n and argv[j] != ';' and not (
                    argv[j] == '+' and j > i + 1 and argv[j-1] == '{}'):
                j += 1
            cmds.append((argv[i+1:j], FIND_EXEC_PRIMARIES[t],
                         j < n and argv[j] == '+'))
            i = j + 1
            continue
        if t == '-delete':
            deletes = True
        elif t in FIND_WRITE_PRIMARIES and i + 1 < n:
            writes.append(argv[i+1])
            i += 1
        elif t == '-files0-from' and i + 1 < n:
            opaque = True
            reads.append(argv[i+1])
            i += 1
        i += 1
    if not starts and not opaque:
        starts = ['.']
    return FindParts(starts, opaque, cmds, deletes, writes, reads)


def find_bodies(fp, cwd, cwd_unknown):
    """``(body, cwd, cwd_unknown)`` for each command a :data:`FindParts` runs.

    Every `{}` becomes a start point, since each match is one or sits under
    one, and both finds substitute it inside a larger word too (`X{}Y`). Under
    `+` only the `{}` before it is replaced -- BSD leaves any other literal and
    GNU refuses the command -- and it stands for every start at once.

    `-execdir` runs each command in its match's directory, which for every
    match but the start sits at or under the start. The start itself runs in
    the directory part of its own spelling under GNU findutils (`/w` from `/`,
    `b/..` from `b`) and in find's own cwd under BSD find, so each of those
    three gets a body of its own, with `{}` the start made absolute. The start
    is the shallowest directory under it, which is the one a relative operand
    climbs furthest from.
    """
    def fill(argv, plus, vals):
        if plus:
            return argv[:-1] + vals
        return [t.replace('{}', vals[0]) for t in argv]

    def body(words):
        return ' '.join(shlex.quote(t) for t in words)

    out = []
    for argv, in_dir, plus in fp.commands:
        if not argv:
            continue
        starts = fp.starts or ['{}']
        if in_dir:
            for s in starts:
                a = expand_tilde(s)
                if cwd_unknown or s == '{}' or a.startswith('~') \
                        or _unreadable_word(a):
                    out.append((body(fill(argv, plus, [s])), cwd, True))
                    continue
                dirs = [os.path.normpath(os.path.join(cwd, p)) for p in
                        (a, os.path.dirname(a) or '.', '.')]
                # An absolute start keeps its spelling, which is what the
                # hook reads a leading-slash path from on Windows.
                if not (os.path.isabs(a) or a.startswith('/')):
                    a = dirs[0]
                b = body(fill(argv, plus, [a]))
                out.extend((b, d, False) for d in dict.fromkeys(dirs))
        elif plus:
            out.append((body(fill(argv, plus, starts)), cwd, cwd_unknown))
        elif any('{}' in t for t in argv):
            out.extend((body(fill(argv, plus, [s])), cwd, cwd_unknown)
                       for s in starts)
        else:
            out.append((body(argv), cwd, cwd_unknown))
    return out

# Stand-in for a grep-family pattern the hook cannot read — `grep -f patterns.txt`
# takes its patterns from a file, and an invocation may carry no pattern operand
# at all. It can never anchor, which is the whole point: a grep filtering `ps`
# output whose pattern is invisible is precisely the case the hook cannot clear,
# and reporting nothing there would read as "not a pid source".
UNREADABLE_PATTERN = '(pattern the hook cannot read)'


def signals_zero(args):
    """True when a `kill`'s arguments `args` select signal 0 and nothing else.

    Signal 0 sends no signal — it is the liveness/permission probe behind
    `while kill -0 $(pgrep -f x)`, so however its pids were derived it can't be
    laundering a kill. Both spellings count: the bare `-0` and the POSIX
    `-s 0`/`-n 0`.

    A second signal selector of any kind forfeits the exemption, because which
    one bash honors depends on its spelling: a later `-s`/`-n` overrides an
    earlier bare spec (`kill -0 -s 9` really does SIGKILL, measured), while a
    later bare spec is read as a pid instead (`kill -0 -9 4321` signals nothing
    and reports `-9` as no such process). Rather than model that per shell, take
    the exemption only when there is nothing to arbitrate. (Q62)
    """
    selectors, i = [], 0
    while i < len(args):
        t = args[i]
        if not t.startswith('-') or t in ('-', '--'):
            break                             # first operand, or end of options
        if t in ('-s', '-n'):                 # value form: the next token names it
            i += 1
            if i < len(args):
                selectors.append(args[i])
        elif t not in ('-l', '-L'):           # listing signals, not selecting one
            selectors.append(t[1:])
        i += 1
    return bool(selectors) and all(s == '0' for s in selectors)


def signal_command(tokens):
    """For a group that signals a process, return `(name, launderable)`; else None.

    `launderable` marks a kill whose target could have come from a pattern —
    everything except a `kill` that sends no signal (see `signals_zero`) or whose
    operands are all literal pids or job specs.
    `pkill`/`killall`/`taskkill` are never launderable: they carry their own
    anchor rule (`classify_pkill`, `classify_taskkill`), and folding them in here
    would let an unrelated unanchored pattern elsewhere in the string deny a
    correctly anchored one.

    A signal-0 probe still returns a name, so it suppresses the blanket `allow`
    the way every other signalling command does. Only the deny is lifted.

    An `xargs` group is inspected for a signal command word among its tokens
    rather than parsed for it. Both misparse directions of a real xargs option
    table are holes (over- and under-consuming can each hide the command word),
    whereas a plain scan can only over-report — which costs a defer, never a
    silent allow. A kill hidden inside a quoted `sh -c 'kill …'` is one token and
    is missed either way; see README Limitations.
    """
    if not tokens:
        return None
    head = native_cmd_name(tokens[0])
    if head in SIGNAL_CMDS:
        if head != 'kill':
            return (head, False)
        if signals_zero(tokens[1:]):
            return (head, False)
        operands = [t for t in tokens[1:] if not t.startswith('-')]
        launderable = bool(operands) and not all(
            LITERAL_PID_RE.match(t) for t in operands)
        return (head, launderable)
    if head == 'xargs':
        for i, t in enumerate(tokens[1:], 1):
            name = native_cmd_name(t)
            if name in SIGNAL_CMDS:
                # Only the arguments AFTER the kill are its own: `xargs -0 kill`
                # is a real kill reading NUL-delimited pids, not a probe.
                return (name, not (name == 'kill' and signals_zero(tokens[i+1:])))
    return None


def shell_c_group(tokens):
    """True when the group runs a shell `-c` command string (see SHELL_C_CMDS).

    Every token is scanned rather than just the command word, because the shell
    is usually not it: `timeout 5 bash -c …`, `xargs -I{} sh -c …` and
    `find . -exec sh -c … \\;` all carry a body the hook cannot read. A plain
    scan can only over-report, which costs a defer rather than a silent allow.

    Only a short-option cluster counts as the flag, so `-c`, `-lc` and `-euc`
    fire while `bash --version` and a long `--config=…` do not.
    """
    for i, t in enumerate(tokens):
        if os.path.basename(t) not in SHELL_C_CMDS:
            continue
        if any(u.startswith('-') and not u.startswith('--') and 'c' in u[1:]
               for u in tokens[i+1:]):
            return True
    return False


def eval_body(tokens):
    """The command string an `eval` runs, or None when ``tokens`` is no
    `eval` or an operand still holds a substitution's mask.

    `eval` joins its operands with spaces and runs the result in this shell,
    so the body is read the way a `-c` body is (Q399), expansions included.
    The command `eval "$X"` or `eval "$(…)"` expands to gets no verdict.
    """
    if not tokens or tokens[0] != 'eval':
        return None
    args = tokens[2:] if tokens[1:2] == ['--'] else tokens[1:]
    if not args or any(SUBST_MARK in t for t in args):
        return None
    return ' '.join(args)


def shell_c_bodies(tokens):
    """Bodies of the shell `-c` commands this group runs on this host.

    The caller re-analyzes each as its own command string, so extraction is far
    stricter than `shell_c_group`'s scan: that one only has to suppress `allow`,
    and over-reporting costs it a defer, whereas a wrongly picked body is fed to
    the tokenizer and can invent offenders out of text that is not a command at
    all (`bash x.sh | grep -c FAIL` has both a shell and a `-c` in it). So the
    `-c` must be an option of the shell ITSELF, read by `interp_walk` over the
    shell's row, and the body is the first operand after the options, which is
    where bash takes it from: `bash -c -o errexit 'cmd'` runs `cmd` (Q402).

    The group must also run the shell locally: its command word is a shell or one
    of LOCAL_SHELL_WRAPPERS. Anything else (a container runtime, `ssh`, `sudo`)
    yields nothing and the body stays unanalyzed.
    """
    if not tokens:
        return []
    head = os.path.basename(tokens[0])
    if head not in SHELL_C_CMDS and head not in LOCAL_SHELL_WRAPPERS:
        return []
    out, n = [], len(tokens)
    for i, t in enumerate(tokens):
        base = os.path.basename(t)
        if base not in SHELL_C_CMDS:
            continue
        w = interp_walk(INTERP_OPTIONS[base], tokens[i+1:])
        k = i + 1 + w.at
        if w.body and w.stop is None and not w.unknown and k < n:
            out.append(tokens[k])
    return out


def _short_cluster(row, u):
    """The kinds of the letters in cluster ``u``, and the attached argument
    the last one takes, if any. An unknown letter ends the cluster."""
    kinds, attached, j = [], [], 1
    while j < len(u):
        kind = row.short.get(u[j], row.short_default)
        j += 1
        kinds.append(kind)
        if kind == 'digits':
            j = _OPTION_DIGITS_RE.match(u, j).end()
        elif kind not in ('flag', 'next', 'body'):
            if kind is not None and (j < len(u) or kind in ('tail', 'cdtail')):
                attached.append(u[j:])
            break
    return kinds, attached


def interp_walk(row, args):
    """Walk ``args``, the words after an interpreter, over its options row.

    ``stop`` is None when the options ran out at ``args[at]``, the first
    operand (``len(args)`` when there is none), and otherwise the kind that
    ended the walk: 'query', 'code' or 'script'. ``reads`` are option
    arguments naming a file the interpreter loads, the script itself last for
    'script'. ``unknown`` says the walk stopped at an option outside the row:
    every later word not starting with `-` is then in ``reads``, since any of
    them may be the script, and ``at`` is ``len(args)``. ``body`` is set by a
    shell's `-c`, and ``moved`` by an option that moves where a relative
    script resolves.
    """
    reads, body, moved, i, n = [], False, False, 0, len(args)
    while i < n:
        u = args[i]
        i += 1
        if u in ('--', '-'):
            if (row.dashdash if u == '--' else row.dash) == 'stdin':
                return InterpWalk('code', i, reads, False, body, moved)
            return InterpWalk(None, i, reads, False, body, moved)
        if u.startswith('--'):
            name, eq, val = u[2:].partition('=')
            kinds = [row.long.get(name, row.long_default)]
            if kinds == [None] and eq:
                # Consumes no word, so the walk stays aligned past it.
                if val:
                    reads.append(val)
                continue
            args_for = [val] if eq else []
        elif u[:1] == '-' or (row.plus and u[:1] == '+'):
            kinds, args_for = _short_cluster(row, u)
        else:
            return InterpWalk(None, i - 1, reads, False, body, moved)
        if None in kinds:
            reads.extend(t for t in args[i:] if not t.startswith('-'))
            return InterpWalk(None, n, reads, True, body, moved)
        for kind in kinds:
            if kind in ('query', 'code'):
                return InterpWalk(kind, i, reads, False, body, moved)
            elif kind == 'body':
                body = True
            elif kind not in ('flag', 'digits', 'tail'):
                if args_for:
                    arg = args_for.pop(0)
                elif kind != 'cdtail' and i < n:
                    arg, i = args[i], i + 1
                else:
                    continue
                if not arg:
                    continue
                if kind in ('path', 'script', 'cd', 'cdtail'):
                    reads.append(arg)
                moved = moved or kind in ('cd', 'cdtail')
                if kind == 'script':
                    return InterpWalk('script', i, reads, False, body, moved)
    return InterpWalk(None, n, reads, False, body, moved)


def interp_code_source(tokens, name=None):
    """What an interpreter group runs, when `allow` must not speak for it.

    Returns None when the group runs no interpreter, or is not running one on
    this host. Otherwise ``('inline', reads)`` for code the hook can never read —
    a `-c`/`-e` operand, a Python `-m` module, a heredoc, a bare stdin `-`, a
    REPL, or a script it cannot pick out past an option outside
    `INTERP_OPTIONS` — or ``('script', reads)`` ending in a script path the
    caller resolves, since a script *inside* the workspace is repo-resident
    code the boundary already trusts (`docs/design.md`, "Sandboxing the
    workspace from itself" is a non-goal). Either way ``reads`` are paths the
    interpreter reads, which the caller checks.

    This is `shell_c_group`'s rule one layer out. A shell's `-c` body is not the
    only opaque token a clean guarded command can end up vouching for:
    `cat README.md && python3 -c '…'` returned `allow`, and `allow` speaks for
    the WHOLE string, so the hook was short-circuiting the user's own permission
    settings on arbitrary code. Interpreters are not in `SPEC` and deferring on
    them is the documented threat model; *vouching* for them never was.

    Locality is decided the same way `shell_c_bodies` decides it, and for the
    same reason: the group's command word must be the interpreter itself or a
    LOCAL_SHELL_WRAPPERS entry, so `kubectl exec p -- python3 -c …` and
    `ssh h python3 …` — whose code runs on another filesystem — are left alone.

    `name` reduces a token to the command name to match on, defaulting to
    `os.path.basename`. The PowerShell frontend passes `ps_command_name`, which
    also splits a backslash path and drops a `.exe`: the question this answers
    is identical on both frontends, and the spelling of a command word is not
    (Q73). Only the name-matching goes through it — a script operand is
    returned raw, because the caller resolves it as a path.
    """
    if not tokens:
        return None
    namer = name or os.path.basename
    head = namer(tokens[0])
    if head not in INTERP_CMDS and head not in SHELL_C_CMDS \
            and head not in LOCAL_SHELL_WRAPPERS:
        return None
    for i, t in enumerate(tokens):
        base = namer(t)
        if base not in INTERP_CMDS and base not in SHELL_C_CMDS:
            continue
        # A query flag runs no code at all, so there is nothing to vouch for.
        # It has to be named: after heredoc stripping `bash --version` and
        # `python3 <<'PY'` both reduce to a bare command word, and the
        # operand-less case below has to keep reading the second as stdin.
        w = interp_walk(INTERP_OPTIONS[base], tokens[i+1:])
        if w.stop == 'query':
            return None
        rest = tokens[i + 1 + w.at:]
        script = rest[:1] if w.stop is None and not (w.unknown or w.body) \
            else []
        # No operand is a REPL or a `python3 <<'PY'` heredoc, whose body was
        # stripped from the string before shlex ever saw it. A moved directory
        # leaves a relative script unresolvable here, so it cannot vouch.
        if w.stop == 'code' or w.unknown or w.body or w.moved \
                or not (script or w.stop == 'script'):
            return ('inline', w.reads + script)
        return ('script', w.reads + script)
    return None


def pgrep_operands(tokens):
    """Pattern operands of a `pgrep`, or None when the command isn't one.

    `pgrep` and `pkill` share procps-ng's option set — they are one program and
    one man page — so the extraction is `classify_pkill`'s with `pkill`'s table.
    """
    if not tokens or os.path.basename(tokens[0]) != 'pgrep':
        return None
    return classify_pkill(['pkill'] + list(tokens[1:]))[1]


def grep_pattern_operands(tokens):
    """Pattern operands of a grep-family command, or None when it isn't one.

    Flags come off the same `SPEC` row `files_in_command` uses, so the two agree
    about which tokens are values. `-e`/`--regexp` values are collected, and the
    leading positional counts as a pattern only when no `prog_suppressed_by`
    flag fired — with `-e` or `-f` present that positional is a FILE, and
    mistaking a file for a pattern is the unsafe direction: it would let
    `grep foo wt-a/list.txt` anchor a pipeline it has nothing to do with.

    An **inverting** grep (`-v`) contributes no pattern of its own, only the
    stand-in: `-v` excludes rather than selects, so its pattern is not what the
    kill will receive. Counting it would be a hole — `ps … | grep ginkgo |
    grep -v wt-a/skip | xargs kill` would read as anchored by the exclusion
    while killing every OTHER checkout's ginkgo.

    Never returns an empty list for a grep-family command: an invocation whose
    patterns live in a `-f` file (or that carries none at all) yields the
    `UNREADABLE_PATTERN` stand-in, which can never anchor.
    """
    name = ALIASES.get(os.path.basename(tokens[0]), os.path.basename(tokens[0]))
    if name not in GREP_LIKE:
        return None
    spec = SPEC[name]
    pats, positionals, flags_seen, invert = [], [], set(), False
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        if not end_opts and tok == '--':
            end_opts = True; i += 1; continue
        if not end_opts and tok.startswith('-') and tok != '-':
            key, inline = split_eq(tok)
            if not tok.startswith('--') and key not in spec['file_flags'] \
                    and key not in spec['consume']:
                flags, key, inline = _split_short_flags(tok, spec)
                flags_seen.update(flags)
            else:
                flags_seen.add(key)
            # `-v` anywhere in a short cluster (`-iv`, `-rv`), and any long form
            # long enough to be unambiguous (`--inv…`, which GNU grep accepts as
            # an abbreviation of `--invert-match`).
            if tok.startswith('--'):
                invert = invert or key.startswith('--inv')
            else:
                invert = invert or 'v' in tok[1:]
            if key in ('-e', '--regexp'):
                if inline is not None:
                    pats.append(inline); i += 1
                else:
                    pats += tokens[i+1:i+2]; i += 2
                continue
            if key in spec['file_flags']:
                cnt = spec['file_flags'][key][0]
                i += 1 + (0 if inline is not None else cnt); continue
            if key in spec['consume']:
                i += 1 + (0 if inline is not None else spec['consume'][key]); continue
            i += 1; continue
        positionals.append(tok); i += 1
    if positionals and not any(f in flags_seen
                               for f in spec.get('prog_suppressed_by', [])):
        pats.append(positionals[0])
    if invert:
        return [UNREADABLE_PATTERN]
    return pats or [UNREADABLE_PATTERN]


def workspace_anchor_re(proj):
    """Regex for a path fragment that pins a kill pattern to workspace `proj`.

    Matches the project root's directory name as a whole path component with a
    path separator on at least one side — `<root>/…`, `…/<root>`, `…/<root>/…`.
    Returns None when the root has no basename (a filesystem root), which leaves
    every pattern unanchored.
    """
    base = os.path.basename(proj.rstrip('/\\' + os.sep))
    if not base:
        return None
    b = re.escape(base)
    sep = '[/\\\\]'
    return re.compile('(?:%s%s(?![%s]))|(?:(?<![%s])%s%s)'
                      % (sep, b, KILL_ANCHOR_NAME, KILL_ANCHOR_NAME, b, sep))


def kill_operand_anchored(tok, anchor, group_cwd, group_cwd_unknown):
    """True when kill-pattern operand `tok` anchors to this workspace.

    `~`/`~/…` and a leading `$(pwd)` / `$(git rev-parse --show-toplevel)` resolve
    first — the same forms the file checks resolve — so a pattern written that
    way anchors like the literal it expands to. A token still carrying an
    expansion afterwards (`$VAR`, `~user`) can never anchor, however much
    workspace-shaped text surrounds it: bash decides at runtime where
    `$HOME/repo/bin` lands, so the `/repo/` in it proves nothing. This is the
    same unresolvable-means-outside rule `resolve_token` applies to file args.
    """
    if anchor is None:
        return False
    tok = expand_tilde(tok)
    if not group_cwd_unknown:
        tok = resolve_subst_prefix(tok, group_cwd)
    if tok.startswith('~') or EXPANSION_RE.search(tok):
        return False
    return anchor.search(tok) is not None


def default_temp_dir():
    """Directory ``mktemp`` (and bash) fall back to when none is given
    explicitly: ``$TMPDIR`` if set, else ``/tmp``. Both are among
    ``host_temp_roots()``, so returning a path here lets the normal host-temp
    check classify it — and correctly *allow* the rare in-workspace ``$TMPDIR``
    (``classify_outside`` returns in-workspace before it reaches the host-temp
    tier)."""
    return os.environ.get('TMPDIR') or '/tmp'


def inline_tmpdir(tokens):
    """Return the literal value of a leading ``TMPDIR=`` command-prefix
    assignment (the last one wins, mirroring bash), or None when there is none
    — or when the value isn't a trustworthy literal.

    ``TMPDIR=./scratch mktemp`` sets mktemp's default location to ``./scratch``
    for that one command; :func:`strip_env_prefix` drops the assignment before
    :func:`classify_mktemp` sees it, so without capturing it the default
    resolves to the ambient host temp and false-denies an in-workspace target
    (Q34). A value carrying an unexpanded ``$`` / backtick can't be resolved
    lexically (bash would expand it), so it degrades to None -> the host-temp
    default (deny direction), never a trusted allow. `tokens` is the
    keyword-stripped group (assignments still at the front)."""
    value = None
    for tok in tokens:
        if not is_assignment(tok):
            break                                  # first real word ends the prefix
        name, form, val = split_assignment(tok)
        if name == 'TMPDIR' and form != ASSIGN_SUBSCRIPT:
            # `TMPDIR+=x` appends to whatever the ambient value is, which is not
            # knowable here -- fall back to the host-temp default (deny
            # direction) rather than trusting the suffix alone (Q174).
            # `TMPDIR[0]=x` sets no TMPDIR at all, so it changes nothing (Q214).
            value = None if form == ASSIGN_APPEND else val
    if not value or '$' in value or '`' in value:
        return None
    return value


def classify_mktemp(tokens, default_dir=None):
    """For a ``mktemp ...`` command, return the list of path tokens it will
    create (files or directories) so ``check_file`` can classify them, or None
    when the command isn't ``mktemp`` (or is a pure informational invocation
    that creates nothing).

    mktemp's whole hazard is that its *default* location is host temp — a bare
    ``mktemp``, ``mktemp -d``, ``mktemp foo.XXXX`` (no directory component) all
    write under ``$TMPDIR``/``/tmp``. We surface that default as a concrete path
    (``default_temp_dir()``) so the same host-temp ``deny`` / repo-local steering
    fires as for ``cat /tmp/x``, while an explicit in-workspace directory
    (``-p ./scratch``) or a slashed template (``mktemp ./x.XXXX``) is allowed
    like any other in-root write.

    Flag handling is explicit (never inferred at runtime) and spans GNU + BSD.
    Short flags may be clustered (``-dp DIR`` == ``-d -p DIR``): each character
    is decoded in turn, with ``-p`` taking the rest of the cluster (or the next
    token) as its directory and terminating the run.
      * ``-p DIR`` / ``-pDIR`` / ``--tmpdir=DIR``: DIR is the target directory
        (GNU ``-p`` requires the value; ``--tmpdir`` takes it only glued with
        ``=`` — a bare ``--tmpdir`` uses the default location per GNU's
        optional-argument rule, leaving a following token as a template).
      * ``-t``: GNU (no argument) and BSD (``-t prefix``, one argument) both
        resolve to the default host-temp location, so its presence alone marks
        the target host temp regardless of any following token.
      * ``-V`` / ``--version`` / ``--help``: informational, create nothing ->
        return None (defer to normal permissions rather than deny an info call).
      * ``-d``/``--directory``, ``-u``/``--dry-run``, ``-q``/``--quiet``,
        ``--suffix=S`` and unknown flags take no path argument. ``-u`` still
        yields a classified path (its intent is a host-temp path even though no
        file is written) — the secure-by-default direction.
      * a template with a ``/`` names its own location; a bare-name template (or
        none at all) uses the default location.

    ``default_dir`` overrides the fallback location for the default-location
    branch (bare / ``-t`` / bare-name template) — it carries a literal inline
    ``TMPDIR=`` prefix captured by :func:`inline_tmpdir`. An explicit ``-p`` /
    ``--tmpdir=`` still wins over it, mirroring real mktemp's precedence.
    """
    if not tokens or os.path.basename(tokens[0]) != 'mktemp':
        return None
    tmpdir = None            # explicit directory from -p / --tmpdir=
    force_default = False    # -t / bare --tmpdir -> default host-temp location
    templates = []
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        if not end_opts and tok == '--':
            end_opts = True; i += 1; continue
        if not end_opts and tok.startswith('-') and tok != '-':
            key, inline = split_eq(tok)
            if key in ('-V', '--version', '--help'):
                return None                        # informational -> defer
            if tok.startswith('--'):               # long options
                if key == '--tmpdir':
                    if inline is not None:
                        tmpdir = inline
                    else:
                        force_default = True       # bare --tmpdir (optional arg)
                i += 1; continue                   # --directory/--suffix=/unknown
            # Short-option cluster: decode each character so combined flags like
            # -dp DIR / -dpDIR / -du behave as -d -p DIR / -d -u. -p takes a
            # directory value (rest of the cluster if glued, else the next
            # token) and terminates the cluster; -t marks the default host-temp
            # location; -d/-u/-q and any other short flag are boolean.
            j = 1
            consumed_next = False
            while j < len(tok):
                ch = tok[j]
                if ch == 'p':                      # -p DIR: value-taking, ends cluster
                    rest = tok[j + 1:]
                    if rest:                       # glued: -pDIR / -dpDIR
                        tmpdir = rest
                    elif i + 1 < n:                # separate: -p DIR / -dp DIR
                        tmpdir = tokens[i + 1]; consumed_next = True
                    break
                if ch == 't':                      # -t -> default host-temp location
                    force_default = True
                j += 1                             # -d/-u/-q/other: no value
            if consumed_next:
                i += 1
            i += 1; continue
        templates.append(tok); i += 1

    targets = []
    if tmpdir is not None:
        targets.append(tmpdir)                     # DIR is the target location;
                                                   # any template lands inside it
    else:
        default_needed = force_default or not templates
        if not force_default:
            for t in templates:
                if '/' in t:
                    targets.append(t)              # slashed template names its dir
                else:
                    default_needed = True          # bare name -> default location
        if default_needed:
            targets.append(default_dir if default_dir is not None
                           else default_temp_dir())
    return targets


# Closed whitelist of pure, deterministic command substitutions accepted as a
# cd/pushd target (issue 59). Keys are the canonical whitespace-normalized
# token after shlex quote-stripping; values name the resolution strategy
# applied in main() against the tracked group cwd. The hook computes the same
# value bash will — it NEVER executes the substitution text — so anything not
# matching a key exactly keeps the untracked-cd behavior (secure default).
CD_SUBST = {
    '$(git rev-parse --show-toplevel)': 'toplevel',
    '$(pwd)': 'pwd',
}


def normalize_subst(tok):
    """Whitespace-normalize a candidate substitution token for CD_SUBST lookup:
    collapse internal whitespace runs and drop the optional spaces bash allows
    just inside `$( ... )`. Pure canonicalization for a closed-list match —
    a token that still doesn't match a key is simply not whitelisted."""
    t = ' '.join(tok.split())
    if t.startswith('$( '):
        t = '$(' + t[3:]
    if t.endswith(' )'):
        t = t[:-2] + ')'
    return t


def git_toplevel(start):
    """Nearest ancestor of `start` (inclusive) containing a `.git` entry — the
    value `git rev-parse --show-toplevel` prints from `start`. The `.git` entry
    may be a directory (normal repo) or a file (worktree/submodule gitdir
    pointer); both mark the toplevel.

    Returns None — leaving the cd untracked — when no `.git` boundary is found,
    or when a git-discovery env var (GIT_DIR, GIT_WORK_TREE,
    GIT_CEILING_DIRECTORIES) is set, since those can change git's answer away
    from the plain walk-up. Purely a filesystem walk: git is never executed.
    """
    if any(os.environ.get(v) for v in
           ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_CEILING_DIRECTORIES')):
        return None
    d = start
    while True:
        try:
            if os.path.exists(os.path.join(d, '.git')):
                return d
        except OSError:
            return None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def classify_cd(tokens):
    """Classify a command group as a cwd-shifting builtin.

    Returns:
      ('arg', path)      — cd/pushd with a resolvable positional path
      ('subst', kind)    — cd/pushd whose target is a whitelisted pure
                           substitution (see CD_SUBST); resolved in main()
                           against the tracked group cwd
      ('unknown', None)  — cd/pushd/popd whose effect we can't track precisely
                           (no arg, `cd -`, `pushd +N`, popd, `~`/`$` arg, etc.)
      (None, None)       — not a cd-family command
    """
    if not tokens:
        return (None, None)
    name = os.path.basename(tokens[0])
    if name not in ('cd', 'pushd', 'popd'):
        return (None, None)
    if name != 'cd' and '-n' in tokens[1:]:
        return (None, None)                       # changes the stack alone
    if name == 'popd':
        return ('unknown', None)                  # stack not tracked
    for t in tokens[1:]:
        if t.startswith('-'):
            continue                              # option flag, keep looking
        words = brace_words(t)
        if not words or len(words) != 1:
            return ('unknown', None)              # bash cds to the one word left
        t = words[0]
        sub = CD_SUBST.get(normalize_subst(t))
        if sub is not None:
            return ('subst', sub)
        arg = expand_tilde(t)                     # `cd ~/proj` tracks via home
        if arg.startswith('+') or arg.startswith('~') or '$' in arg:
            return ('unknown', None)
        return ('arg', msys_to_native(arg))       # `cd /c/proj` tracks the drive
    return ('unknown', None)                      # bare `cd` -> $HOME


def resolve_subst_prefix(tok, group_cwd):
    """Replace a leading whitelisted pure command substitution (CD_SUBST) with
    the concrete path bash would produce, resolved against ``group_cwd``; return
    ``tok`` unchanged when it doesn't start with a resolvable whitelisted
    substitution (issue 84).

    Extends the issue-59 cd-target resolution to file operands and redirect
    targets: ``cp x "$(git rev-parse --show-toplevel)/backup/"`` — the prefix is
    the same deterministic value bash computes, so the hook substitutes it and
    lets the concatenated remainder classify normally. Only a substitution at
    the START of the token is handled. The resolved value is STRING-concatenated
    with the remainder (matching bash — no path separator is inserted, so
    ``$(pwd)x`` becomes ``<pwd>x`` not ``<pwd>/x``), which means any ``$``/``~``
    or further substitution left in the remainder still trips the caller's
    ``EXPANSION_RE`` / tilde checks and keeps the runtime-expanded ``deny``. An
    unresolvable substitution (no ``.git`` boundary, git-discovery env vars set)
    returns ``tok`` unchanged, keeping the secure default. The caller gates this
    on a known ``group_cwd`` — ``pwd``/toplevel both depend on it.
    """
    if not tok.startswith('$('):
        return tok
    body, end = _scan_dollar_paren(tok, 2)
    if body is None:
        return tok                                # unterminated -> leave as-is
    kind = CD_SUBST.get(normalize_subst('$(' + body + ')'))
    if kind is None:
        return tok                                # not whitelisted -> leave as-is
    base = group_cwd if kind == 'pwd' else git_toplevel(group_cwd)
    if base is None:
        return tok                                # no .git boundary -> leave as-is
    return base + tok[end:]


def _split_args(tokens, spec):
    """Walk a simple command's arguments once against `spec`.

    Returns `(flag_files, flags_seen, positionals)`. Split out so
    `entry_operand_mask` can see where flag values end and the positional list
    begins without re-deriving it — the two must agree, or the mask stops
    lining up with `files_in_command`'s return.
    """
    files, flags_seen, positionals = [], set(), []
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        if not end_opts and tok == '--':
            end_opts = True; i += 1; continue
        if not end_opts and tok.startswith('-') and tok != '-':
            key, inlineval = split_eq(tok)
            if not tok.startswith('--') and key not in spec['file_flags'] \
                    and key not in spec['consume']:
                flags, key, inlineval = _split_short_flags(tok, spec)
                flags_seen.update(flags)
            else:
                flags_seen.add(key)
            if key in spec['file_flags']:
                cnt, fidx = spec['file_flags'][key]
                if inlineval is not None:
                    if 0 in fidx: files.append(inlineval)
                    i += 1; continue
                args = tokens[i+1:i+1+cnt]
                files += [a for j, a in enumerate(args) if j in fidx]
                i += 1 + cnt; continue
            if key in spec['consume']:
                i += 1 + (0 if inlineval is not None else spec['consume'][key]); continue
            i += 1; continue                      # unknown flag -> assume no arg
        positionals.append(tok); i += 1
    return files, flags_seen, positionals


# BSD sed's arg-less short options, which may share a cluster ending in `-i`.
SED_BSD_BARE_FLAGS = frozenset('Eanrsu')
# An `s` or `y` command with all three delimiters: `s/a/b/`, `s|a|b|g`.
SED_SUBST_RE = re.compile(r'[sy]([^\w\s\\])(?:(?!\1).)*\1(?:(?!\1).)*\1')


def sed_detached_empty_suffix(tokens):
    """True when the first operand is a `''` written straight after `-i` (or a
    cluster ending in it, `-ni`) — BSD sed's backup suffix, `sed -i '' SCRIPT F`.

    GNU sed reads the same argv as an empty script followed by files, so the
    token after the `''` is BSD's script and GNU's first file. The caller keeps
    judging it as a file, which catches a GNU file; only an `s`/`y` command
    holding an expansion is dropped, because that is the script
    `sed -i '' "s/x/$v/"` and it cannot be read as a path. A bare `"$f"` keeps
    its deny — see README Limitations.
    """
    for i, t in enumerate(tokens[1:-1], 1):
        if t == '--' or not t.startswith('-'):
            return False
        if t.endswith('i') and set(t[1:-1]) <= SED_BSD_BARE_FLAGS \
                and tokens[i + 1] == '':
            return True
    return False


# sed commands by what follows the letter, GNU's and BSD's sets together.
SED_FILE_CMDS = {'r': True, 'R': True, 'w': False, 'W': False}    # -> is_read
SED_TEXT_CMDS = frozenset('aic')          # text to end of line, `\`+newline continues
SED_LABEL_CMDS = frozenset(':btTv')       # a label (or `v`'s version) to `;`/newline
SED_PLAIN_CMDS = frozenset('=dDgGhHlLnNpPqQxzF')  # at most a number follows
SED_S_FLAGS = frozenset('gpiImMe0123456789 \t')


def _sed_bracket_end(text, i):
    """Index past the `]` closing the bracket expression opening at `i`, or None
    when it never closes. `[:alpha:]`-style classes are stepped over whole."""
    j = i + 1
    if text[j:j + 1] == '^':
        j += 1
    if text[j:j + 1] == ']':
        j += 1
    while j < len(text):
        if text[j] == '[' and text[j + 1:j + 2] in (':', '.', '='):
            k = text.find(text[j + 1] + ']', j + 2)
            if k < 0:
                return None
            j = k + 2
        elif text[j] == ']':
            return j + 1
        else:
            j += 1
    return None


def _sed_delimited(text, i, delim, brackets):
    """Index past the `delim` ending the part of an address, `s` or `y` that
    starts at `i`, or None when the script ends first. `brackets` lets a `[…]`
    hide the delimiter, which BSD sed does and GNU sed does not."""
    while i < len(text):
        c = text[i]
        if c == '\\':
            i += 2
        elif c == delim:
            return i + 1
        elif brackets and c == '[' and _sed_bracket_end(text, i) is not None:
            i = _sed_bracket_end(text, i)
        else:
            i += 1
    return None


def _sed_address(text, i, brackets, second=False):
    """Index past the address at `i` (`i` itself when there is none), or None
    on one sed would reject."""
    n = len(text)
    if i < n and (text[i].isdigit() or (second and text[i] in '+~')):
        i += 1
        while i < n and (text[i].isdigit() or text[i] == '~'):
            i += 1
    elif i < n and text[i] == '$':
        i += 1
    elif i < n and text[i] in '/\\':
        if text[i] == '\\':
            if i + 1 >= n or text[i + 1] in '\n\\':
                return None
            i += 1
        i = _sed_delimited(text, i + 1, text[i], brackets)
        while i is not None and i < n and text[i] in 'IM':
            i += 1
    elif second:
        return None
    return i


def _sed_eol(text, i):
    j = text.find('\n', i)
    return len(text) if j < 0 else j


def sed_script_reads(text, brackets):
    """Read a sed script for the files it names and whether it runs a command.

    Returns `(files, runs)`, `files` a list of `(name, is_read)`. Reading stops
    at the first command sed would reject, keeping the files named before it:
    sed opens a `w` file as it compiles, so one ahead of the error is still
    created. Where the two seds' grammars differ the reading takes the one that
    goes on to read more commands, so a misreading can only add a file.
    """
    files, runs, i, n = [], False, 0, len(text)
    while True:
        while i < n and text[i] in ' \t\n;':
            i += 1
        if i >= n:
            break
        if text[i] == '#':
            i = _sed_eol(text, i)
            continue
        start = i
        i = _sed_address(text, i, brackets)
        if i is not None and i > start:
            while i < n and text[i] in ' \t':
                i += 1
            if i < n and text[i] == ',':
                i += 1
                while i < n and text[i] in ' \t':
                    i += 1
                i = _sed_address(text, i, brackets, second=True)
        if i is None:
            break
        while i < n and text[i] in ' \t!':
            i += 1
        if i >= n:
            break
        c, i = text[i], i + 1
        if c in '{}':
            continue
        if c in SED_FILE_CMDS or c == 'e':
            while i < n and text[i] in ' \t':
                i += 1
            end = _sed_eol(text, i)
            if c == 'e':
                runs = True
            elif end > i:
                files.append((text[i:end], SED_FILE_CMDS[c]))
            else:
                break
            i = end
            continue
        if c in SED_TEXT_CMDS:
            while i < n and text[i] != '\n':
                i += 2 if text[i] == '\\' else 1
            continue
        if c in SED_LABEL_CMDS:
            while i < n and text[i] not in ';\n':
                i += 1
            continue
        if c in 'sy':
            if i >= n or text[i] in '\n\\':
                break
            delim = text[i]
            i = _sed_delimited(text, i + 1, delim, brackets and c == 's')
            if i is not None:
                i = _sed_delimited(text, i, delim, False)
            if i is None:
                break
            while c == 's' and i < n and text[i] in SED_S_FLAGS:
                runs = runs or text[i] == 'e'
                i += 1
            if c == 's' and i < n and text[i] == 'w':
                i += 1
                while i < n and text[i] in ' \t':
                    i += 1
                end = _sed_eol(text, i)
                if end == i:
                    break
                files.append((text[i:end], False))
                i = end
                continue
        elif c in SED_PLAIN_CMDS:
            while i < n and (text[i].isdigit() or text[i] in ' \t'):
                i += 1
        else:
            break
        while i < n and text[i] in ' \t':
            i += 1
        if i < n and text[i] not in ';\n}#':
            break
    return files, runs


def _sed_scripts(tokens, bsd):
    """The words `sed` joins into its script for `tokens`, under GNU's reading
    of the argv or (`bsd`) BSD's: there `-i` always takes the next word as its
    suffix and the first operand ends the options."""
    exprs, positionals, from_file = [], [], False
    i, n, end_opts = 1, len(tokens), False
    while i < n:
        tok = tokens[i]
        i += 1
        if end_opts or tok == '-' or not tok.startswith('-'):
            positionals.append(tok)
            end_opts = end_opts or bsd
            continue
        if tok == '--':
            end_opts = True
            continue
        if tok.startswith('--'):
            # GNU takes any unambiguous prefix of a long option.
            key, val = split_eq(tok)
            if len(key) < 3 or not any(
                    o.startswith(key) for o in ('--expression', '--file',
                                                '--line-length')):
                continue
            if val is None and i < n:
                val, i = tokens[i], i + 1
            if '--expression'.startswith(key) and val is not None:
                exprs.append(val)
            from_file = from_file or '--file'.startswith(key)
            continue
        for j, ch in enumerate(tok[1:], 1):
            if ch in 'ef' or (ch == 'l' and not bsd) or (ch in 'iI' and bsd):
                val = tok[j + 1:]
                if not val and i < n:
                    val, i = tokens[i], i + 1
                if ch == 'e':
                    exprs.append(val)
                from_file = from_file or ch == 'f'
                break
            if ch == 'i':
                break
    if exprs or from_file:
        return exprs
    return positionals[:1]


def sed_script_words(tokens):
    """Every word either sed reads as script text."""
    words = []
    for bsd in (False, True):
        words += [w for w in _sed_scripts(tokens, bsd) if w not in words]
    return words


# An expansion in a sed script: a `$(…)` or a backtick, `${…}`, or `$NAME` and
# the one-character parameters. `$((…))` is arithmetic, a number, and is left out.
SED_EXPANSION_RE = re.compile(
    r'`|\$\((?!\()|\$\{([^}]*)\}?|\$([A-Za-z_][A-Za-z0-9_]*|[0-9@*_!#?$-])')
# A `$NAME` the source follows with quotes or a backslash and then more name
# characters, which quote removal merges into a longer name: `"$p"x`, `$p\x`,
# `"$p"$'x'`.
GLUED_NAME_RE = re.compile(
    r'\$([A-Za-z_][A-Za-z0-9_]*)(?=(?:["\'\\]|\$[\'"])+[A-Za-z0-9_])')
# Names bash fills with no `NAME=` the hook could see in the string.
SED_IMPLICIT_VARS = frozenset({'_', 'BASH_REMATCH', 'REPLY', 'OPTARG', 'OPTIND',
                               'MAPFILE'})


def sed_expansion_names(text):
    """The plain names `text` expands, as `$NAME` or `${NAME}`."""
    names = set()
    for m in SED_EXPANSION_RE.finditer(text):
        name = m.group(1) if m.group(1) is not None else m.group(2)
        if name and IDENT_RE.fullmatch(name):
            names.add(name)
    return names


def output_assigned(cmd):
    """The names `cmd` only ever sets to a value that is wholly one command
    substitution, `NAME=$(cmd)` or `` NAME=`cmd` ``: README, Limitations.

    Read from the marked source, not the tokens, which drop whatever follows an
    unquoted `$(…)`: `p=$(true)'w x'` reaches a group as `p=$(`, as does the
    arithmetic `p=$((1))`, which is never marked.
    """
    marked, _, texts = mark_substitutions(
        strip_heredoc_bodies(cmd, own_level_only=True, bodies=[]))
    tokens = tokenize_command(marked, heredocs=False) if texts is not None else None
    whole, other = set(), set()
    for t in tokens or ():
        if is_assignment(t):
            name, _, raw = split_assignment(t)
            (whole if MARK_RE.fullmatch(raw) else other).add(name)
    return whole - other


def sed_script_hides(word, bound, glued=frozenset(), fields=False):
    """True when sed script `word` holds an expansion that takes its text from
    the command in a way the hook does not read (Q335): a `$(…)`, a backtick, a
    `${…}` operator, indirection, a positional parameter, `$_` or a name like
    `BASH_REMATCH` that bash fills itself. Any of them can add a `w` command or
    end an `s` part early.

    So does a plain `$NAME` or `${NAME}` left in the word when the command
    binds NAME (`bound`): the hook substitutes the literals it can, and a value
    that reached no map on the way is as unread as an operator's. Quote removal
    turns `"$p"x` into `$px`, so a bound prefix of NAME counts too where the
    source glues text to it that way (`glued`). A plain name
    the command never binds, or binds only by `read` or `$(…)`, is read as
    written (README, Limitations), and so is `$((…))`. A
    word wholly in single quotes expands nothing, so `sed -n '$p'` is sed's
    last-line address. A bare `$(` is where an unquoted substitution was split
    off, its body judged on its own; `$((…))` arithmetic arrives the same way.

    With `fields`, a `$1` is left alone: in a double-quoted awk program it is
    usually an escaped `\\$1`, an awk field, and the token cannot tell the two
    apart (Q391).
    """
    if word == '$(' or (getattr(word, 'quoted_chars', 0) == len(word)
                        and getattr(word, 'quotes', None) == {"'"}):
        return False
    for m in SED_EXPANSION_RE.finditer(word):
        name = m.group(1) if m.group(1) is not None else m.group(2)
        if name is not None and (name in '#?$!-' or (fields and name.isdigit())):
            continue                              # a number or the flags
        if name is None or not IDENT_RE.fullmatch(name) \
                or name in SED_IMPLICIT_VARS or name in bound \
                or any(name[:k] in bound and name[:k] in glued
                       for k in range(1, len(name))):
            return True
    return False


def sed_script_files(tokens):
    """`(files, runs)` for a `sed` command: every file its script names and
    whether it runs a command, read under both seds' argv and bracket rules and
    unioned, since the hook cannot see which sed will run. A script read from
    `-f FILE` is not read; FILE itself is judged as a read like any operand."""
    files, runs = [], False
    for bsd in (False, True):
        for brackets in (False, True):
            f, r = sed_script_reads('\n'.join(_sed_scripts(tokens, bsd)),
                                    brackets)
            files += [x for x in f if x not in files]
            runs = runs or r
    return files, runs


def sed_script_slot(tokens):
    """Index into `files_in_command(tokens)` of the token after a detached `''`
    that BSD sed reads as the script and GNU sed as the first file, or None.

    None too where that token is not a script the sed parser can clear: one it
    reads as naming a file or running a command, or an `s`/`y` script holding an
    expansion, which `files_in_command` has already dropped. The caller turns
    an outside verdict on the token into the `-e` rewrite (Q232): `/^#/d` is an
    absolute path to the hook and a script to macOS sed.
    """
    name = os.path.basename(tokens[0])
    if ALIASES.get(name, name) != 'sed' or not sed_detached_empty_suffix(tokens):
        return None
    spec = SPEC['sed']
    files, flags_seen, positionals = _split_args(tokens, spec)
    if any(f in flags_seen for f in spec.get('prog_suppressed_by', [])):
        return None
    prog = spec.get('prog', 0)
    if len(positionals) <= prog:
        return None
    first = positionals[prog]
    if EXPANSION_RE.search(first) and SED_SUBST_RE.match(first):
        return None
    for brackets in (False, True):
        named, runs = sed_script_reads(first, brackets)
        if named or runs:
            return None
    return len(files)


# An awk program's own file access (Q334). A `/` after one of these names opens
# a regex; after any other name it divides, `getline / 2` included.
AWK_REGEX_AFTER = frozenset({'print', 'printf', 'return', 'case', 'else', 'do',
                             'exit'})
# A newline after one of these continues the statement rather than ending it.
AWK_CONTINUES = frozenset({',', '{', '&&', '||', '?', ':', 'do', 'else'})
AWK_OPS = ('**=', '>>', '>=', '<=', '==', '!=', '&&', '||', '|&', '++', '--',
           '+=', '-=', '*=', '/=', '%=', '^=', '**', '!~')
AWK_ASSIGN_OPS = frozenset({'=', '+=', '-=', '*=', '/=', '%=', '^=', '**=',
                            '++', '--'})
AWK_ESCAPES = {'"': '"', '\\': '\\', 'a': '\a', 'b': '\b', 'f': '\f',
               'n': '\n', 'r': '\r', 't': '\t', 'v': '\v'}
AWK_NUMBER_RE = re.compile(r'0[xX][0-9A-Fa-f]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?')


def _awk_tokens(text):
    """awk program `text` as `(kind, value, start, end)` tuples, or None when a
    string or regex never closes.

    `kind` is `name`, `num`, `str` (value: the text between the quotes),
    `regex`, `nl` (a newline that ends a statement), `post` (a postfix `++` or
    `--`), `hdr` (the `)` closing an `if`, `while` or `for` header) or `op`.
    Whether a `/` divides or opens a regex turns on the token before it, and
    reading a regex as a division can open a string or a comment that hides
    the rest of the program, so the rules follow what the awks were measured
    doing rather than the grammar.
    """
    toks, headers, i, n = [], [], 0, len(text)
    while i < n:
        c, prev = text[i], toks[-1] if toks else None
        if c in ' \t\r':
            i += 1
        elif c == '\\' and text[i + 1:i + 2] == '\n':
            i += 2
        elif c == '#':
            i = _sed_eol(text, i)
        elif c == '\n':
            if prev is not None and prev[0] != 'nl' and not (
                    prev[0] in ('op', 'name') and prev[1] in AWK_CONTINUES):
                toks.append(('nl', c, i, i + 1))
            i += 1
        elif c == '"':
            j = i + 1
            while j < n and text[j] not in '"\n':
                j += 2 if text[j] == '\\' else 1
            if j >= n or text[j] != '"':
                return None
            toks.append(('str', text[i + 1:j], i, j + 1))
            i = j + 1
        elif c == '/' and (prev is None or prev[0] in ('nl', 'hdr')
                           or (prev[0] == 'name' and prev[1] in AWK_REGEX_AFTER)
                           or (prev[0] == 'op' and prev[1] not in (')', ']'))):
            j = i + 1
            while j < n and text[j] not in '/\n':
                if text[j] == '\\':
                    j += 2
                elif text[j] == '[':
                    j = _sed_bracket_end(text, j) or n
                else:
                    j += 1
            if j >= n or text[j] != '/':
                return None
            toks.append(('regex', text[i + 1:j], i, j + 1))
            i = j + 1
        elif c.isdigit() or (c == '.' and text[i + 1:i + 2].isdigit()):
            m = AWK_NUMBER_RE.match(text, i)
            toks.append(('num', m.group(), i, m.end()))
            i = m.end()
        elif IDENT_RE.match(text, i):
            m = IDENT_RE.match(text, i)
            toks.append(('name', m.group(), i, m.end()))
            i = m.end()
        else:
            op = next((o for o in AWK_OPS if text.startswith(o, i)), c)
            kind = 'op'
            if op == '(':
                headers.append(prev is not None and prev[0] == 'name'
                               and prev[1] in ('if', 'while', 'for'))
            elif op == ')' and headers and headers.pop():
                kind = 'hdr'
            elif op in ('++', '--') and prev is not None and (
                    prev[0] in ('num', 'str', 'post')
                    or (prev[0] == 'name' and prev[1] not in AWK_REGEX_AFTER)
                    or (prev[0] == 'op' and prev[1] in (')', ']'))):
                kind = 'post'
            toks.append((kind, op, i, i + len(op)))
            i += len(op)
    return toks


def awk_literal_names(raws):
    """The file names the awk string literals `raws` concatenate to, or None
    when an escape in them cannot be read.

    One name per reading of an unknown escape: macOS awk and gawk drop its
    backslash (`"\\q"` is `q`) and mawk keeps it. A NUL ends the name, as it
    does for the `open` call that receives it. A `\\x` with three or more hex
    digits is left unread, since how far each awk takes it was not measured.
    """
    names = []
    for keep in (False, True):
        out = []
        for raw in raws:
            i = 0
            while i < len(raw):
                if raw[i] != '\\':
                    out.append(raw[i])
                    i += 1
                    continue
                d = raw[i + 1:i + 2]
                hexes = re.match(r'[0-9A-Fa-f]*', raw[i + 2:]).group() \
                    if d == 'x' else ''
                if d in AWK_ESCAPES:
                    out.append(AWK_ESCAPES[d])
                    i += 2
                elif d and d in '01234567':
                    m = re.match(r'[0-7]{1,3}', raw[i + 1:]).group()
                    out.append(chr(int(m, 8) & 0xFF))
                    i += 1 + len(m)
                elif len(hexes) > 2:
                    return None
                elif hexes:
                    out.append(chr(int(hexes, 16)))
                    i += 2 + len(hexes)
                elif d in ('', '\n'):
                    return None
                else:
                    out.append('\\' + d if keep else d)
                    i += 2
        name = ''.join(out).split('\0', 1)[0]
        if name and name not in names:
            names.append(name)
    return names


def awk_program_reads(text):
    """Read awk program `text` for the files it opens and whether it runs a
    command.

    Returns `(files, unread, runs)`. `files` lists `(name, is_read)` for each
    target written as string literals: a `print`/`printf` redirection, a
    `getline <` and a gawk `@include`. `unread` holds the text of each target
    named any other way, a variable, a field or a concatenation with one, and
    of each write to `ARGV` or `ARGC`, which names the files awk reads next,
    including `ARGV` handed over whole and gawk's `SYMTAB`. A
    program the lexer cannot finish is unread whole. `runs` is a pipe,
    `system`, gawk's `@load` or an indirect `@f(…)` call.

    A `getline <` target followed by more string literals is judged both ways:
    macOS awk reads `< "i" "n"` as `in`, gawk and mawk as `i`.
    """
    toks = _awk_tokens(text)
    if toks is None:
        return [], [text], False
    files, unread, runs = [], [], False
    depth, calls, print_at, target = 0, [], None, None

    def judge(span, is_read):
        if not span:
            return
        lits = [t[1] for t in span if t[0] == 'str']
        names = awk_literal_names(lits) if lits and all(
            t[0] == 'str' or t[1] in ('(', ')') for t in span) else None
        if names is None:
            unread.append(text[span[0][2]:span[-1][3]])
        else:
            files.extend((nm, is_read) for nm in names)

    def balanced(j, opener, closer):
        level = 0
        for j in range(j, len(toks)):
            level += (toks[j][1] == opener) - (toks[j][1] == closer)
            if level == 0:
                return j + 1
        return len(toks)

    def lvalue_end(j):
        # Index past an lvalue at `j`: a name with an optional `[…]`, or `$`
        # and the operand it applies to.
        dollar = j < len(toks) and toks[j][1] == '$'
        while j < len(toks) and toks[j][1] == '$':
            j += 1
        if j < len(toks) and toks[j][0] in ('name', 'num'):
            j += 1
        elif dollar and j < len(toks) and toks[j][1] == '(':
            j = balanced(j, '(', ')')
        if j < len(toks) and toks[j][1] == '[' and toks[j - 1][0] == 'name':
            j = balanced(j, '[', ']')
        return j

    for k, (kind, val, start, end) in enumerate(toks):
        prev = toks[k - 1] if k else None
        if kind == 'nl' or (kind == 'op' and val in (';', '{', '}')):
            if target is not None:
                judge(toks[target:k], False)
            print_at = target = None
            continue
        if kind == 'op' and val in ('(', '['):
            calls.append(prev[1] if prev is not None and prev[0] == 'name'
                         else None)
            depth += 1
        elif val in (')', ']') and kind in ('op', 'hdr'):
            if calls:
                calls.pop()
            depth -= 1
            if print_at is not None and depth < print_at:
                if target is not None:
                    judge(toks[target:k], False)
                print_at = target = None
        if kind == 'name' and val in ('print', 'printf') and print_at is None:
            print_at = depth
        elif kind == 'op' and val in ('>', '>>') and print_at == depth \
                and target is None:
            target = k + 1
        elif kind == 'op' and val in ('|', '|&'):
            runs = True
            if target is None:
                print_at = None
        elif kind == 'name' and val == 'system':
            runs = True
        elif kind == 'name' and val == 'getline':
            j = lvalue_end(k + 1)
            if j < len(toks) and toks[j][1] == '<' and toks[j][0] == 'op':
                run = j + 1
                while run < len(toks) and toks[run][0] == 'str':
                    run += 1
                if run == j + 1:
                    judge(toks[j + 1:j + 2], True)
                    continue
                judge(toks[j + 1:j + 2], True)
                judge(toks[j + 1:run], True)
                if run < len(toks) and (toks[run][0] in ('name', 'num')
                                        or toks[run][1] in ('$', '(')):
                    unread.append(text[toks[j + 1][2]:toks[run][3]])
        elif kind == 'op' and val == '@' and k + 1 < len(toks):
            word = toks[k + 1]
            if word[1] == 'include' and word[0] == 'name':
                judge(toks[k + 2:k + 3], True)
            elif word[1] == 'load' and word[0] == 'name':
                runs = True
            elif word[0] == 'name' and k + 2 < len(toks) and toks[k + 2][1] == '(':
                runs = True
        elif kind == 'name' and val in ('ARGV', 'ARGC', 'SYMTAB'):
            # A bare ARGV is the array handed over whole, which a function or
            # gawk's `match`/`asort` can fill; gawk's SYMTAB reaches it by name.
            j = lvalue_end(k)
            nxt = toks[j] if j < len(toks) else None
            bare = val == 'ARGV' and (k + 1 == len(toks) or toks[k + 1][1] != '[')
            if val == 'SYMTAB' or (bare and not (
                    prev is not None and prev[0] == 'name'
                    and prev[1] in ('in', 'delete'))) \
                    or (nxt is not None and nxt[1] in AWK_ASSIGN_OPS
                        and nxt[0] in ('op', 'post')) \
                    or (prev is not None and (
                        prev[1] in ('++', '--')
                        or (prev[0] == 'name' and prev[1] == 'getline')
                        or (prev[1] == ',' and calls and calls[-1] in (
                            'split', 'sub', 'gsub', 'patsplit')))):
                unread.append(text[start:toks[j - 1][3]])
    if target is not None:
        judge(toks[target:], False)
    return files, unread, runs


# What macOS ships reads some options differently from the row, so these
# commands are judged both ways. BSD sed's `-l` takes no argument, so
# `sed -l p ../x` reads `../x` (Q374). Its awk ignores a whole word whose first
# letter it does not know, so `awk -nF PROG ../x` runs PROG over `../x`.
MACOS_SPECS = {
    'sed': dict(SPEC['sed'], consume={
        k: v for k, v in SPEC['sed']['consume'].items() if k != '-l'}),
    'awk': dict(SPEC['awk'], clusters=False),
}


def awk_program_words(tokens):
    """The words an `awk` command may take as its program, one per reading of
    its options. A reading where `-f FILE` supplies the program adds none, and
    FILE is judged as a read."""
    words = []
    for spec in (SPEC['awk'], MACOS_SPECS['awk']):
        _, flags_seen, positionals = _split_args(tokens, spec)
        if positionals and positionals[0] not in words \
                and not any(f in flags_seen for f in spec['prog_suppressed_by']):
            words.append(positionals[0])
    return words


def files_in_command(tokens):
    """Return list of file-arg tokens for a simple command, or None if unguarded."""
    name = ALIASES.get(os.path.basename(tokens[0]), os.path.basename(tokens[0]))
    spec = SPEC.get(name)
    if spec is None:
        return None
    files = _files_under_spec(tokens, name, spec)
    if name in MACOS_SPECS and os.path.basename(tokens[0]) != 'gsed':
        files += [f for f in _files_under_spec(tokens, name, MACOS_SPECS[name])
                  if f not in files]
    return files


def _files_under_spec(tokens, name, spec):
    files, flags_seen, positionals = _split_args(tokens, spec)
    prog = 0 if any(f in flags_seen for f in spec.get('prog_suppressed_by', [])) \
             else spec.get('prog', 0)
    file_positionals = positionals[prog:]
    if name == 'sed' and prog and sed_detached_empty_suffix(tokens) \
            and file_positionals and EXPANSION_RE.search(file_positionals[0]) \
            and SED_SUBST_RE.match(file_positionals[0]):
        file_positionals = file_positionals[1:]
    if spec.get('skip_assignments'):              # awk: drop var=val operands
        file_positionals = [p for p in file_positionals
                            if '=' not in p.split('/')[0]]
    return files + file_positionals


def entry_operand_mask(tokens):
    """Booleans parallel to `files_in_command(tokens)`: True where the operand
    names a directory ENTRY rather than the contents of what it points at.

    All-False for a command outside ENTRY_OPERANDS, and `[]` for an unguarded
    one, so a caller that gets a length it doesn't expect can fall back to
    today's resolve-everything rule.
    """
    name = ALIASES.get(os.path.basename(tokens[0]), os.path.basename(tokens[0]))
    spec = SPEC.get(name)
    if spec is None:
        return []
    flag_files, _, positionals = _split_args(tokens, spec)
    mode = ENTRY_OPERANDS.get(name)
    if mode is None:
        return [False] * (len(flag_files) + len(positionals))
    # Both ENTRY_OPERANDS rows have prog 0 and no skip_assignments, so every
    # positional survives into `files` and the two lists line up one-to-one.
    # A flag-named file is the destination in both (`-t DIR`), never a source.
    mask = [False] * len(flag_files) + [True] * len(positionals)
    if mode == 'sources' and not flag_files and mask:
        mask[-1] = False                          # positional destination
    return mask


def copy_into_operands(tokens):
    """For a `cp`/`mv` whose last operand may be a directory to copy INTO,
    `(index, sources)`: the destination's index in `files_in_command(tokens)`
    and the source operands. None for any other command, for a single operand,
    and under `-T`/`--no-target-directory`, which replaces the destination.
    """
    name = os.path.basename(tokens[0])
    if name not in ('cp', 'mv'):
        return None
    flag_files, flags_seen, positionals = _split_args(tokens, SPEC[name])
    if any(f.startswith('--no-t') or (f[1:2] != '-' and 'T' in f)
           for f in flags_seen):
        return None
    if len(flag_files) == 1 and positionals:      # `-t DIR`
        return 0, positionals
    if not flag_files and len(positionals) > 1:
        return len(positionals) - 1, positionals[:-1]
    return None


def override_hint(what, prefixable):
    """The sentence a cross-workspace deny closes with: how to reach the
    override from HERE.

    `what` names the work the override is for. An inline
    `WORKSPACE_GUARD_OVERRIDE=<reason> cmd` prefix is the form an agent can
    apply in the turn it was denied — and it needs a command string to sit on,
    which an `Edit`, a `Write` or a `NotebookEdit` does not have. Naming it
    there sent the caller at a route their own tool could not take, so those
    are pointed at the one that works instead (Q156).

    None is the PowerShell tool: a command string the hook reads no prefix
    from. A Bash re-issue does not help there — the Bash handler judges no
    cmdlet and reads no `pwsh -c` body, so it defers, and in `auto` a defer
    runs — so the only route is the operator's environment (Q315).
    """
    if prefixable is None:
        return (" For %s, the override is the operator's: "
                "WORKSPACE_GUARD_OVERRIDE=<reason> in the shell Claude Code is "
                "launched from, or a settings.json `env` block, downgrades it to "
                "a prompt for sessions started after. Do not re-issue it through "
                "the Bash tool: that tool does not judge a cmdlet, so it would "
                "skip this check rather than prompt." % what)
    if prefixable:
        return (" For %s, prefix the command with "
                "WORKSPACE_GUARD_OVERRIDE=<reason> to downgrade this to a "
                "prompt." % what)
    return (" For %s, re-issue this through the Bash tool prefixed with "
            "WORKSPACE_GUARD_OVERRIDE=<reason>, which downgrades it to a "
            "prompt — this tool has no command string to carry the prefix, and "
            "a variable assigned inside the session never reaches the hook."
            % what)


def override_route(what, prefixable, override, bypass):
    """The closing sentence of a cross-workspace deny: :func:`override_hint`,
    or under ``bypassPermissions`` none, since the prompt the override
    downgrades to has nobody to answer it there (Q333). An override already set
    is named, so an operator who set it is not left reading the deny as the
    override failing to load."""
    if not bypass:
        return override_hint(what, prefixable)
    if override is None:
        return ""
    return (" WORKSPACE_GUARD_OVERRIDE is set (%s) but changes nothing under "
            "bypassPermissions, which has nobody to answer a prompt."
            % override)


def build_sibling_hint(siblings, override=None, prefixable=False,
                       bypass=False):
    """One-line guidance for writes into a sibling checkout of the same repo.

    `siblings` is a list of `(token, detail)` where `detail` carries the
    offending checkout `root`, its `branch`, and the `corrected` path under the
    session's own checkout (same relative path). When `override` is set the
    write is downgraded to a prompt rather than blocked, so the wording adjusts
    — except under `bypass`, which denies anyway (see :func:`override_route`).
    `prefixable` says whether this invocation has a command string the override
    can ride on; see :func:`override_hint`.

    The corrected path is stated rather than prescribed, and the two ways out
    are named as a pair. Leading with the rewrite is right for an accidental
    write and wrong for a session that made the second worktree on purpose —
    there the corrected path names a file it does not want, so the promoted
    route is the one it must ignore (Q155). Which case this is turns on intent
    the hook cannot see, and Q144 settled that it should not try: it asks the
    caller instead of guessing. The prompting variant drops the tail, and its
    body improves by the same change — telling an operator who has just set the
    override to write somewhere else contradicts the override.
    """
    seen, parts = set(), []
    for tok, d in siblings:
        key = (tok, d.get('root'), d.get('corrected'))
        if key in seen:
            continue
        seen.add(key)
        parts.append(
            "`%s` is inside another checkout of this repo (%s, on branch %s), "
            "whose same relative path here is `%s`"
            % (tok, d.get('root'), d.get('branch') or '(unknown)',
               d.get('corrected')))
    body = "; ".join(parts) + "."
    if override and not bypass:
        lead = ("Sibling-checkout write(s) — prompting because "
                "WORKSPACE_GUARD_OVERRIDE is set (%s): " % override)
        tail = ""
    else:
        lead = ("Sibling-checkout write(s) blocked: writing into a different "
                "checkout of this repo lands your change on the wrong branch. ")
        if bypass:
            tail = (" For this session's own tree, write to the in-session "
                    "path above; a write meant for the other checkout cannot "
                    "go through under bypassPermissions.")
        else:
            tail = (" Which way out is right turns on which tree you meant. "
                    "For this session's own, write to the in-session path "
                    "above.")
        tail += override_route("a write meant to land in the other checkout",
                               prefixable, override, bypass)
    return lead + body + tail


def build_kill_hint(kills, override=None, prefixable=False, bypass=False):
    """One-line guidance for a process kill with no workspace anchor.

    `kills` is a list of `(token, detail)` where `detail` carries the kill
    command `cmd`, the offending `pattern` (None when the invocation selects by
    uid/ppid/session — or over a pipeline — with no pattern at all), the
    workspace `root` to anchor to, and the `shell` whose rewrites to name. A
    `taskkill` names its own rewrite whichever shell ran it. When
    `override` is set the kill is downgraded to a prompt rather than blocked, so
    the wording adjusts — except under `bypass`, which denies anyway.
    """
    seen, parts, root, shell = set(), [], '', 'bash'
    for _, d in kills:
        root = root or d.get('root') or ''
        shell = d.get('shell') or shell
        key = (d.get('cmd'), d.get('pattern'))
        if key in seen:
            continue
        seen.add(key)
        if d.get('pattern') is None:
            parts.append("`%s` selects processes with no pattern at all"
                         % d.get('cmd'))
        else:
            parts.append("`%s` pattern `%s` names no path in this workspace"
                         % (d.get('cmd'), d.get('pattern')))
    body = "; ".join(parts) + "."
    if override and not bypass:
        lead = ("Unanchored process kill(s) — prompting because "
                "WORKSPACE_GUARD_OVERRIDE is set (%s): " % override)
        tail = ""
    else:
        lead = ("Unanchored process kill(s) blocked: a pattern that names no "
                "path in this workspace matches the same process in every "
                "checkout on this host, so it can kill another session's work. ")
        if any(d.get('cmd') == 'taskkill' for _, d in kills):
            # Neither of the other two rewrites is `taskkill`'s: it has no
            # `pgrep`, and `Stop-Process` is a different command.
            fix = ('Fix: run `tasklist /FI "IMAGENAME eq <name>"` and '
                   "`taskkill /PID <pid>` for the one(s) you meant — `/IM` and "
                   "`/FI` reach that image in every checkout on this host.")
        elif shell == 'powershell':
            fix = ("Fix: run `Get-Process <name> | Select-Object Id, Path` and "
                   "`Stop-Process -Id <pid>` for the one(s) you meant, or filter "
                   "the pipeline to this workspace first (`Get-Process | "
                   "Where-Object { $_.Path -like '%s' } | Stop-Process`)."
                   % os.path.join(root, '*'))
        else:
            fix = ("Fix: run `pgrep -fl <pattern>` and kill the pid(s) you "
                   "meant, or put this workspace's path in the pattern "
                   "(`%s/…`)." % root)
        tail = " " + fix + override_route(
            "a deliberate cross-workspace kill", prefixable, override, bypass)
    return lead + body + tail


def build_crosssession_hint(crosses, scratch, override=None, prefixable=False,
                            bypass=False):
    """One-line guidance for access to another session's scratch dir.

    `crosses` is a list of `(token, detail)` where `detail` carries the
    `corrected` path — this session's own scratchpad, or None when
    :func:`session_scratchpad` couldn't find one. Without it there is nothing
    concrete to steer at, so the repo-local `scratch` dir is named instead;
    pointing an agent at a scratchpad that isn't there just trades a deny for a
    "no such file or directory". When `override` is set the write is downgraded
    to a prompt rather than blocked, so the wording adjusts — except under
    `bypass`, which denies anyway. (Q97)
    """
    seen, parts, corrected = set(), [], None
    for tok, d in crosses:
        corrected = corrected or d.get('corrected')
        if tok in seen:
            continue
        seen.add(tok)
        parts.append("`%s`" % tok)
    body = ", ".join(parts) + "."
    if override and not bypass:
        lead = ("Cross-session scratch access — prompting because "
                "WORKSPACE_GUARD_OVERRIDE is set (%s): " % override)
        return lead + body
    lead = ("Cross-session scratch access blocked: each Claude Code session's "
            "scratch is private to it, for reads and writes alike, and a "
            "resume or a compaction gives this session a new one — so a path "
            "carried over from earlier in the conversation may name somebody "
            "else's: ")
    fixes = []
    if any(not d.get('read') for _, d in crosses):
        if corrected:
            fixes.append("write to `%s`, this session's own scratchpad."
                         % corrected)
        else:
            fixes.append("use the repo-local scratch dir `./%s/` — this "
                         "session's own scratchpad isn't there to steer at."
                         % (scratch.rstrip('/') or 'tmp'))
    # Always, not only for a read: a `cp` source is judged as a write, so a
    # copy out of another session's scratch arrives here without the flag.
    fixes.append("to get another session's output, ask it with "
                 "SendMessage, have a side session leave it in its "
                 "side-session notes folder, or share it through git.")
    fix = "Fix: " + " And ".join(fixes)
    return (lead + body + " " + fix
            + override_route("a deliberate cross-session access", prefixable,
                             override, bypass))


def offender_display(tok, rp):
    """Display form of an offending file token for the decision reason.

    A relative token is suffixed with the absolute path it resolved to
    (``notes.txt -> /outside/dir/notes.txt``) so a prompt issued after an
    in-chain ``cd`` names where the path actually lands (issue 85). An
    absolute token already says so and is shown as-is.
    """
    if os.path.isabs(tok) or rp is None:
        return tok
    return '%s -> %s' % (tok, rp)


def build_reason(offenders, scratch_hint='', override=None, prefixable=False,
                 bypass=False):
    """Build the permissionDecisionReason for a blocked command.

    `bypass` is `bypassPermissions`, where every offender denies, so no
    category may name a prompt as a way through (Q333).

    `offenders` is a list of `(token, category[, detail])` items from
    `check_file` / `handle_edit`. The message names the offending token(s) AND
    tells the agent how to avoid the prompt, tailored per category:

      * 'sibling'   — a WRITE into a sibling checkout of the same repo (primary
                      checkout or another worktree). `detail` carries the
                      checkout root, branch, and corrected in-session path.
      * 'crosssession' — a read or write in another session's scratch dir,
                      either layout. `detail` carries this session's own
                      scratchpad to steer at, or None when it can't be found,
                      and whether the access was a read.
      * 'kill'      — a `pkill`/`killall`, or a PowerShell `Stop-Process`, with
                      nothing naming a path in this workspace. `detail` carries
                      the command, the pattern, the workspace root to anchor to,
                      and the shell whose rewrites to name.
      * 'hosttemp'  — a path under a host-wide temp root (`/tmp`, `/var/tmp`,
                      `$TMPDIR`). Steered to a repo-local gitignored scratch dir
                      via `scratch_hint` (see build_scratch_hint).
      * 'outside'   — a path that genuinely resolves outside the project root.
      * 'expand'    — a `~`/`$VAR`/`$(...)` token bash expands at runtime; the
                      hook can't see where it lands, so it may in fact be
                      in-root and fixable by writing a literal path.
      * 'untracked' — a relative path after a `cd` the hook couldn't follow.
      * 'sedscript' — the token after `sed -i ''`, which BSD sed reads as the
                      script and GNU sed as a file (Q232).
      * 'sedexpand' — a sed script completed by an expansion the hook cannot
                      read, which can add a `w`/`r` command to it (Q335).
      * 'awktarget' — a file an awk program opens under a name the hook cannot
                      read, or a program built from such an expansion (Q334).

    Categories are emitted in a stable order; tokens within each are sorted and
    de-duplicated.
    """
    buckets = {'hosttemp': [], 'outside': [], 'expand': [], 'untracked': [],
               'sedscript': [], 'sedexpand': [], 'awktarget': []}
    siblings, kills, crosses = [], [], []
    for item in offenders:
        tok, cat = item[0], item[1]
        detail = item[2] if len(item) > 2 else None
        if cat == 'sibling':
            siblings.append((tok, detail or {}))
        elif cat == 'kill':
            kills.append((tok, detail or {}))
        elif cat == 'crosssession':
            crosses.append((tok, detail or {}))
        else:
            buckets[cat].append(tok)

    hints = []
    if siblings:
        hints.append(build_sibling_hint(siblings, override, prefixable, bypass))
    if kills:
        hints.append(build_kill_hint(kills, override, prefixable, bypass))
    if crosses:
        hints.append(build_crosssession_hint(crosses, scratch_dir_name(),
                                             override, prefixable, bypass))
    if buckets['hosttemp']:
        hints.append(
            "Host-wide temp path(s): "
            + ", ".join(sorted(set(buckets['hosttemp'])))
            + ". " + scratch_hint)
    if buckets['outside']:
        hints.append(
            "Outside-workspace path(s): "
            + ", ".join(sorted(set(buckets['outside'])))
            + ". Fix: use a path inside the project root. "
            + ("Under bypassPermissions there is no prompt to approve one "
               "outside it" if bypass else
               "If you genuinely need a file outside the root, approve this "
               "prompt")
            + " — the native Read/Grep/Glob tools run the same check, so "
            "switching tools won't avoid it.")
    if buckets['expand']:
        hints.append(
            "Runtime-expanded arg(s) bash resolves but the hook can't: "
            + ", ".join(sorted(set(buckets['expand'])))
            + ". Fix: if this lands inside the project root, write the literal "
            "path, one command per call (drop the $VAR / $(...) / `...` / "
            "leading ~, and spell out a partly quoted {a,b} list as one path "
            "per operand); otherwise use the Read/Grep tools.")
    if buckets['untracked']:
        hints.append(
            "Relative path(s) after an untracked cd: "
            + ", ".join(sorted(set(buckets['untracked'])))
            + ". Fix: give cd a literal target — bare cd, cd -, cd $HOME, and "
            "unrecognized $(...) targets drop tracking, as do eval, source, a "
            "trap and a call to a function that runs cd; pass an absolute path "
            "or use the Read/Grep tools. A record-separator byte (0x1E) "
            "anywhere in the command drops it for every substitution after a "
            "cd, so remove one if the command carries it.")
    if buckets['sedscript']:
        hints.append(
            "sed script read as a path: "
            + ", ".join(sorted(set(buckets['sedscript'])))
            + ". Fix: after `sed -i ''`, macOS (BSD) sed takes the next "
            "argument as the script, while GNU sed takes it as a file, so the "
            "hook cannot tell which. Pass the script with -e: "
            "`sed -i '' -e SCRIPT FILE` is the same edit on macOS sed. GNU sed "
            "makes the edit too but then exits 2 on the empty '' operand; "
            "there, write `sed -i -e SCRIPT FILE`.")
    if buckets['sedexpand']:
        hints.append(
            "sed script built from a value the hook cannot read: "
            + ", ".join(sorted(set(buckets['sedexpand'])))
            + ". Fix: a $(...), a `...`, a ${...} operator, $1 or $_ in a sed "
            "script can add a w or r command that names a file. Write the "
            "script literally, one command per call.")
    if buckets['awktarget']:
        hints.append(
            "awk program opens a file the hook cannot name: "
            + ", ".join(sorted(set(buckets['awktarget'])))
            + ". The target is a variable, a field or a concatenation, or the "
            "program is built from a shell expansion, so the file awk opens is "
            "decided when it runs. Fix: write the target as a string literal "
            "(print > \"out.txt\") and the hook checks it"
            + ("." if bypass else
               "; approve this prompt if the name can only land inside the "
               "project root."))
    return " ".join(hints)


def emit(decision, reason):
    """Print a PreToolUse decision as the hook's stdout JSON."""
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason}}))


def finish(decision, reason, offenders, data):
    """Emit a PreToolUse decision, record a PostToolUse approval, or stay quiet.

    The one exit every handler takes, so the grant rules cannot drift between
    them. Only an `ask` is ever remembered: a `deny` never reached a human, so
    there is no approval to record, and an `allow` had nothing to object to.
    """
    if data.get('tool_name') != 'PowerShell':
        cmd = (data.get('tool_input') or {}).get('command') or ''
        if decision == 'deny':
            reason = note_discarded_writes(reason, cmd)
        reason = note_open_quote(reason, cmd)
    post = data.get('hook_event_name') == 'PostToolUse'
    if not session_grants_enabled():
        if not post:
            emit(decision, reason)
        return
    shapes = grant_shapes(offenders, data.get('cwd') or os.getcwd()) \
        if offenders else None
    if post:
        # The tool ran, so an `ask` on these shapes was approved.
        if decision == 'ask' and shapes:
            record_grants(GRANT_NAMESPACE, data.get('session_id'), shapes,
                          'approved outside-workspace access', ttl=SESSION_GRANT_TTL)
        return
    if decision == 'ask' and shapes:
        granted = load_grants(GRANT_NAMESPACE, data.get('session_id'),
                              ttl=SESSION_GRANT_TTL)
        if shapes <= granted:
            return                 # approved earlier this session -> defer
    emit(decision, reason)


# --- Session-scoped grants ---------------------------------------------------
# A PreToolUse hook is never told whether its own `ask` was approved, so it
# records nothing here and everything in PostToolUse, which fires only when the
# tool actually ran. Two grant kinds, deliberately in different namespaces:
#
#   * shape grants (this guard's own) -- 'outside:/Users/karl/.claude' and the
#     like, so an approval covers the directory rather than the one file, which
#     is what stops the same question arriving 21 times a week.
#   * worktree grants (shared with branch-guard, hence the shared namespace) --
#     an absolute path branch-guard recorded when the operator approved the
#     `git worktree add` that created it. Its whole subtree is then this
#     session's to read and write.
#
# Both are OFF unless WORKSPACE_GUARD_SESSION_GRANTS=1: looser behaviour ships
# opt-in and the secure default does not move. A covered call DEFERS rather than
# returning `allow` -- an `allow` speaks for the whole command and short-circuits
# the operator's own permission rules, which is a wider grant than the one they
# gave.

GRANT_NAMESPACE = 'workspace-guard'
WORKTREE_NAMESPACE = 'bouncer'
SESSION_GRANT_TTL = 8 * 3600


def session_grants_enabled():
    return os.environ.get('WORKSPACE_GUARD_SESSION_GRANTS') == '1'


def _rooted(token):
    """True when a token names a location rather than a relative step: it has
    a drive, or it starts at a separator."""
    drive, rest = os.path.splitdrive(token)
    return bool(drive) or rest[:1] in ('/', os.sep)


def grant_shape(token, cat, detail, cwd):
    """The key an approval is remembered under: the decision's category plus
    the directory it landed in, never the command string, which differs on
    every call and would remember nothing. Categories the hook merely failed to
    parse are unkeyable -- their token has no resolved home -- and return None,
    which keeps them asking."""
    if cat in UNPARSED_CATS:
        return None
    if cat == 'sibling' and detail:
        root = detail.get('root')
        return 'sibling:%s' % root if root else None
    if not _rooted(token):
        # A relative token resolves against whatever cwd the command had after
        # any `cd`, which this function cannot see. Refusing to key one is the
        # conservative direction: it costs a prompt, where guessing the wrong
        # directory would grant one the operator never approved.
        return None
    # join(), not isabs(): on Windows a leading-slash path is DRIVE-relative,
    # and since Python 3.13 os.path.isabs() reports it False -- which silently
    # keyed nothing at all there, so no approval was ever remembered. Joining
    # against cwd roots it on the right drive and is a no-op for a genuinely
    # absolute path on either platform.
    rp = os.path.realpath(os.path.join(cwd, token))
    return '%s:%s' % (cat, os.path.dirname(rp))


def granted_worktrees(session_id):
    """Absolute paths of checkouts this session created and the operator
    approved. branch-guard records them when it asks on the `git worktree add`;
    this guard is the one that has to honour them, which is why they sit in a
    namespace neither guard owns alone."""
    if not session_grants_enabled():
        return frozenset()
    return frozenset(load_grants(WORKTREE_NAMESPACE, session_id,
                                 ttl=SESSION_GRANT_TTL))


def grant_shapes(offenders, cwd):
    shapes = {grant_shape(tok, cat, detail, cwd) for tok, cat, detail in offenders}
    return None if None in shapes else shapes


# --- Shared decision core ----------------------------------------------------
# The per-invocation config and the resolved-path classification live here, at
# module level, so every tool handler (Bash, the Read/Grep/Glob readers, and the
# Edit/Write writers) reaches an identical verdict for the same path. The Bash
# handler additionally owns the shell-specific machinery (tokenizer, cd/var
# tracking, ln-staging, the 'expand'/'untracked' categories); the native-tool
# handlers get a concrete path straight from `tool_input` and skip all of it.

# Bundle of everything a path check depends on, resolved once per invocation.
Ctx = collections.namedtuple('Ctx', [
    'proj', 'cwd', 'session_id', 'session_tmp_root', 'session_proj_dir',
    'tmp_roots', 'tmp_allow', 'tmp_action', 'read_prefixes', 'session_wt',
    'override', 'kill_anchor', 'worktree_grants', 'prefixable',
    'cat_actions', 'transcript_path'],
    # Absent means no grants and no command string, which is the safe reading
    # of each: a caller that has not loaded grants gets today's boundary rather
    # than a wider one, and one that supplied no command gets the deny wording
    # for a caller that has no command to put a prefix on. No transcript means
    # no short-layout scratchpad is this session's.
    defaults=(frozenset(), False, None, ''))


def build_context(data, cmd=None):
    """Resolve the shared per-invocation context from the hook payload.

    Fields (all resolved once so the handlers can't drift):
      * ``proj`` / ``cwd`` — project root and the tool's working directory.
      * ``session_id`` — this session's UUID; scopes the Claude-managed-temp
        allow to THIS session's own task output (empty on older CLIs -> allow off).
      * ``session_tmp_root`` — ``/tmp/claude-<uid>`` realpath.
      * ``session_proj_dir`` — ``<tmp_root>/<slug>`` holding this session, for
        naming this session's ``scratchpad/`` in a deny (Q56); None when not
        locatable.
      * ``tmp_roots`` / ``tmp_allow`` / ``tmp_action`` — host-temp config.
      * ``cat_actions`` — `deny`/`ask` per cross-checkout category (Q84), from
        each one's own env var over ``WORKSPACE_GUARD_POSTURE``. Absent means
        every category denies, which is the posture the guard shipped with.
      * ``read_prefixes`` — prefixes always allowed for READS (never writes).
      * ``session_wt`` — the session's own checkout, for the sibling-checkout
        deny; a no-op unless the session is itself a linked worktree.
      * ``override`` — WORKSPACE_GUARD_OVERRIDE reason, or None. Read off
        ``cmd``'s leading assignment run first and the hook's own environment
        second, so the inline prefix every deny hands back is the route that
        works (Q156). ``cmd`` is the shell string for the two shell tools and
        absent for the native file tools, which have none.
      * ``prefixable`` — whether this invocation HAS a command string, so a
        deny can name the inline prefix rather than a route the caller cannot
        take from an ``Edit`` or a ``Write``. The PowerShell handler sets None
        (see :func:`override_hint`).
      * ``kill_anchor`` — compiled regex a ``pkill``/``killall`` pattern must
        match to count as scoped to this workspace (issue 125).
    """
    cwd = data.get('cwd') or os.getcwd()
    proj = os.path.realpath(os.environ.get('CLAUDE_PROJECT_DIR') or cwd)
    session_id = data.get('session_id') or ''
    session_tmp_root = claude_tmp_root()
    return Ctx(
        proj=proj, cwd=cwd, session_id=session_id,
        session_tmp_root=session_tmp_root,
        session_proj_dir=claude_session_project_dir(session_id, session_tmp_root),
        tmp_roots=host_temp_roots(cwd),
        tmp_allow=host_temp_allowlist(),
        tmp_action=host_temp_action(),
        read_prefixes=allowed_read_prefixes(cwd),
        session_wt=resolve_session_worktree(proj),
        override=command_override(cmd) or env_override(),
        prefixable=cmd is not None,
        kill_anchor=workspace_anchor_re(proj),
        worktree_grants=granted_worktrees(session_id),
        cat_actions=category_actions(),
        transcript_path=data.get('transcript_path') or '')


def path_is_outside(rp, proj):
    """True when resolved path ``rp`` is neither ``proj`` nor below it. Uses the
    os.sep boundary so `/projfoo` is NOT considered under `/proj`."""
    return rp != proj and not rp.startswith(proj + os.sep)


def classify_outside(rp, ctx, is_read):
    """Classify a RESOLVED realpath ``rp`` against the workspace boundary.

    Returns ``(category, detail)`` — category one of 'sibling' (carrying a detail
    dict of ``{root, branch, corrected}``), 'crosssession' (carrying
    ``{corrected, read}``), 'hosttemp', or 'outside' — or ``None``
    when the path is in-workspace or covered by an exemption. This is the shared
    core: ``handle_bash`` (after its ln-staging / expand tracking),
    ``handle_edit``, and ``handle_read_tool`` all route resolved paths through
    here, so a native ``Read`` and ``cat`` reach the identical verdict. The
    ordering mirrors the original in-``check_file`` logic exactly.
    """
    # Claude Code's own per-session task-output/scratch — the agent reading back
    # its own background output, not the boundary we guard. (Q21)
    if is_session_tmp_path(rp, ctx.session_id, ctx.session_tmp_root):
        return None
    # A checkout this session created and the operator approved. Above the
    # outside test, so it covers the write deny as well as the read ask: the
    # approval was for the tree, and half a tree is no use. This is an
    # EXEMPTION -- it puts the path in-workspace, like the session scratchpad
    # above it -- so a bash command with nothing else outside then allows.
    # That differs from a shape grant in `finish`, which withdraws one
    # objection and defers, and the difference is the act rather than an
    # inconsistency: this says where the workspace is, that says which
    # question was already answered. (Q144)
    if ctx.worktree_grants \
            and any(path_at_or_under(rp, w) for w in ctx.worktree_grants):
        return None
    if not path_is_outside(rp, ctx.proj):
        return None
    # Read-only: well-known Claude-owned paths (~/.claude/projects/ + configured
    # extras). Write access is never exempt here.
    if is_read and any(path_at_or_under(rp, p) for p in ctx.read_prefixes):
        return None
    # Read-only: skills and notes trees Claude Code wrote, resolved only for a
    # read that would otherwise ask. (Q311)
    if is_read and any(path_at_or_under(rp, p)
                       for p in installed_read_trees(ctx.session_tmp_root)):
        return None
    # Writes inside a side-session notes run folder: the app has told this
    # session to leave files there, and a person at the prompt cannot judge
    # what the file says.
    if not is_read and is_notes_run_path(rp):
        return None
    # Every other session's Claude-managed scratch is private to it, for reads
    # as well as writes and in either layout. A write is usually a path carried
    # across a resume or a compaction, which mints a new scratch dir; a read is
    # a session opening another's output instead of asking for it. Both get a
    # category of their own so the reason can name this session's scratchpad
    # and the channels meant for sharing. (Q97)
    if is_own_short_scratch(rp, ctx.session_tmp_root, ctx.transcript_path):
        return None
    if is_other_session_scratch(rp, ctx):
        return ('crosssession', {
            'corrected': session_scratchpad(ctx.session_id,
                                            ctx.session_proj_dir,
                                            ctx.transcript_path),
            'read': is_read})
    # Write into a sibling checkout of the same repo -> wrong-branch deny.
    if not is_read:
        sib = sibling_checkout_for(rp, ctx.session_wt)
        if sib is not None:
            root, branch = sib
            corrected = os.path.join(
                ctx.session_wt['root'], os.path.relpath(rp, root))
            return ('sibling', {'root': root, 'branch': branch,
                                'corrected': corrected})
    # Host-wide temp (/tmp, /var/tmp, $TMPDIR) -> steered deny — unless under the
    # Claude-managed temp root, whose non-session paths keep the outside ask,
    # or explicitly allowed.
    if is_host_temp(rp, ctx.tmp_roots) \
            and not path_at_or_under(rp, ctx.session_tmp_root):
        if matches_allowlist(rp, ctx.tmp_allow, ctx.cwd):
            return None
        return ('hosttemp', None)
    return ('outside', None)


# Blocking reasons lead with the guard's own name. Claude Code names the plugin
# in neither the `ask` prompt nor the text handed back from a `deny`, so for both
# verdicts this opener is the only trace of which hook stopped the command — the
# operator answering a prompt and the agent reading a refusal are in the same
# position. `allow` keeps the bare reason: nothing is surfaced to either of them,
# and the decision stream that does carry it also carries `hookName` and the hook
# `command`. The `<name>-guard: ` shape is a cross-guard convention
# (foreground-guard's friction report parses it as `DENY_TEXT`), so a guard that
# words its opener differently under-counts itself there.
ATTRIBUTION = 'workspace-guard: '


# Categories the hook failed to *parse*, as against ones it judged. Both name a
# token whose destination the hook can't see — a shape it can't expand (`$f`,
# `$TMPDIR/out.log`), or a relative path after a `cd` it couldn't follow — and
# for both, `build_reason` already spells out the literal rewrite that resolves
# it. The operator at an `ask` prompt sees the same unexpanded string the agent
# does and holds no fact it lacks, so routing this class to a human buys a wait
# and no information. It denies instead: the agent applies the rewrite in its
# own loop, and a literal that then lands outside the root comes back as an
# 'outside' ask on a path a person can actually judge. That moves the boundary
# question to where it can be answered rather than removing it.
#
# 'sedscript' joins them for the same reason (Q232): the token after `sed -i ''`
# is a script to BSD sed and a file to GNU sed, the hook cannot see which sed
# runs, and the person at the prompt is being asked about a "path" that is
# usually a script. The `-e` rewrite settles the reading either way.
# 'sedexpand' joins them too (Q335): the person at the prompt sees the same
# unexpanded script, and writing it literally settles what it does.
UNPARSED_CATS = frozenset({'expand', 'untracked', 'sedscript', 'sedexpand'})


# Modes where a defer RUNS the command (`docs/permission-modes.md`). A
# suppression — the hook withholding `allow` for a string it admits it cannot
# read — hands the decision back to the mode, and in these three the command can
# run: `bypassPermissions` checks nothing more, `auto` runs what its classifier
# does not refuse, and `acceptEdits` runs the commands on its list. So the one
# class of string the guard has DECLARED it cannot vouch for is the class it
# stays silent on, exactly where silence can run. Named for the measured
# property rather than for the mode names: `dontAsk` refuses a command the
# operator's rules do not already permit, despite its name, and is deliberately
# not in here. (Q74)
DEFER_RUNS_MODES = frozenset({'auto', 'acceptEdits', 'bypassPermissions'})

# Modes where a clean string defers instead of allowing (Q407). An `allow`
# speaks for the whole string, and in `auto` it also skips the classifier that
# would have judged the commands this guard does not: a force-push joined to an
# in-repo `cat` ran on the allow and was refused without it. The guard judges
# where files are, not whether a command is destructive, so it leaves that
# call to the classifier. Under `bypassPermissions` an `allow` and a defer both
# run, so the hook stops vouching there too.
ALLOW_DEFERS_MODES = frozenset({'auto', 'bypassPermissions'})

# The one suppression `scoped` — the default — leaves alone. `sh -c` and every
# kill spelling name shell-level constructs this guard already judges (it
# recurses into `-c` bodies and anchors kills), so putting a prompt back where
# the fallback cannot is the suppression finishing its own job.
#
# The interpreter suppression is left deferring, and the cost is why. Measured
# 2026-09-09 by replaying 89,133 corpus commands from 1,962 local transcripts
# through `_analyze_command`: 4,243 suppress (4.76%), and 4,160 of those —
# 98.0% — are the interpreter signal, against 64 for `sh -c` and 19 for a kill.
# Escalating all three in an attended mode spends 4.67% of every command on a
# prompt; escalating these two spends 0.09%. An interpreter's own file access is
# a documented non-goal (README, Limitations) and a bare `python3 -c` defers in
# every mode, so the escalation would fire only where such code shares a string
# with a guarded command — co-occurrence rather than the hazard. `all` opts in.
INTERPRETER_SIGNAL = 'interpreter'

# A guarded command behind a wrapper whose operands the hook cannot all read:
# an `xargs` appending its input, or a wrapper flag outside its grammar (see
# `peel_wrappers`). It is raised only when the command the peel exposes is one
# this guard judges, so `ls | xargs echo` stays silent. Unlike the interpreter
# it escalates in the default scope: the hidden operands are reads and writes
# this guard exists to judge, which is Q74's ground for escalating `sh -c` and
# kills. Over 195,692 distinct corpus commands (2026-10-04) it fired on 132,
# 0.067%, against 71 (0.036%) for `sh -c` and kills together, so the default
# scope escalates about three times as often as before. It yields to their
# labels when they co-occur.
WRAPPER_SIGNAL = 'wrapper'
_LOW_SIGNALS = (None, INTERPRETER_SIGNAL, WRAPPER_SIGNAL)  # weakest first


def merge_nested_signal(signal, nested):
    """Fold another suppression signal into the one a string has so far.

    `interpreter` yields to `wrapper`, and both yield to anything else; between
    two others the first wins. `interpreter` is outside the default `scoped`
    escalation scope, and a shell word labels its own group with it, so it would
    hide a `kill` or an `xargs rm` after it, or inside that word's `-c` body.
    """
    def rank(s):
        return (_LOW_SIGNALS.index(s) if s in _LOW_SIGNALS
                else len(_LOW_SIGNALS))
    return nested if rank(nested) > rank(signal) else signal


def escalation_scope():
    """`scoped` (default), `all`, or `off`, from ``WORKSPACE_GUARD_ESCALATE``.

    `all` adds the interpreter suppression; `off` restores the silence every
    mode had before Q74. Any unrecognised value falls back to the default."""
    v = (os.environ.get('WORKSPACE_GUARD_ESCALATE') or 'scoped').strip().lower()
    return v if v in ('scoped', 'all', 'off') else 'scoped'


def escalate_suppression(signal, mode, override=None, prefixable=True):
    """Map a withheld `allow` to a ``(decision, reason)`` pair, or None to keep
    deferring.

    ``signal`` is what suppressed — `'sh -c'`, `'interpreter'`, `'wrapper'`, or
    the name of a signalling command — and None when nothing did. Only a mode
    in :data:`DEFER_RUNS_MODES` escalates: everywhere else the defer already
    blocks, so this would buy a prompt and no protection.

    The verdict turns on whether the reason can carry a rewrite the caller
    applies itself. A wrapper hiding its operands and a kill hiding its targets
    both can — name the files, run `kill <pid>` on its own — so those deny
    in every escalating mode, and a person is never asked a question whose
    answer is already written in the reason (Q310, reversing Q74's ask for
    these two). An
    unreachable `sh -c` body can too: the escalation fires only when the body
    shares a string with a guarded command, and the call holding the body,
    run on its own, defers and runs anyway, so the split is the fix and an
    `ask` on the joined string protected nothing the split does not also
    release. Interpreter code splits on who is at the
    prompt instead, since an operator opts into it to watch it: `ask` in
    `auto` and `acceptEdits`, `deny` under `bypassPermissions`, where an
    `ask` blocks and strands the agent.

    ``override`` is the way through for a deny the caller really needs as
    written. It downgrades one to `ask`, the way it does for the cross-workspace
    categories in :func:`decide`, and clears nothing: allowing would run a body
    the hook has just said it cannot read, on the caller's word. Under
    `bypassPermissions` it changes nothing, because that `ask` would have
    nobody to answer it (Q210)."""
    scope = escalation_scope()
    if signal is None or scope == 'off' or mode not in DEFER_RUNS_MODES:
        return None
    if signal == INTERPRETER_SIGNAL and scope != 'all':
        return None
    if signal == 'sh -c':
        what = ("a shell `-c` body it could not reach (a container or remote "
                "wrapper)")
        fix = ("Fix: run the command holding the `-c` body (the `docker exec`, "
               "`kubectl run`, `ssh`) as its own call, so the rest of the "
               "string can be vouched for. Where the body is read from a file, "
               "as in `sh -c \"$(cat f)\"`, give the shell the file instead: "
               "`docker exec -i <container> sh < f`")
    elif signal == 'sh -c loop':
        what = ("a shell `-c` body that runs in a directory it cannot work out, "
                "because a loop changes it from one pass to the next")
        fix = ("Fix: run the command holding the `-c` body as its own call, "
               "outside the loop")
    elif signal == 'sh -c cwd':
        what = ("a shell `-c` body that runs in a directory it cannot work out "
                "(a `cd` to a path it cannot read, or a function, `eval` or "
                "`source` that may run one)")
        fix = ("Fix: give the `cd` a literal path, or run the command holding "
               "the `-c` body as its own call")
    elif signal == INTERPRETER_SIGNAL:
        what = "interpreter code it cannot read (an inline body, a heredoc, -m)"
        fix = ("Fix: move the code into a file inside the project root and run "
               "that (a repo-resident script vouches)")
    elif signal == WRAPPER_SIGNAL:
        what = ("an `xargs`, or a wrapper flag it cannot read, that hides "
                "operands that command will act on")
        fix = ("Fix: name the files on the command itself (`git grep`, "
               "`grep -r`)")
    elif signal == 'taskkill':
        what = "a `taskkill`, which signals a process the hook cannot judge"
        fix = ("Fix: run `taskkill /PID <pid>` as its own call, so the rest of "
               'the string can be vouched for (`tasklist /FI "IMAGENAME eq '
               '<name>"` finds the pid)')
    elif signal == 'Stop-Process':
        what = ("a `Stop-Process`, which signals a process the hook cannot "
                "judge")
        fix = ("Fix: run `Stop-Process -Id <pid>` as its own call, so the rest "
               "of the string can be vouched for (`Get-Process <name> | "
               "Select-Object Id, Path` finds the pid)")
    else:
        what = "a `%s`, which signals a process the hook cannot judge" % signal
        fix = ("Fix: signal the literal pid with `kill <pid>` as its own call, "
               "so the rest of the string can be vouched for (`pgrep -fl` finds "
               "the pid)")
    rewritable = signal != INTERPRETER_SIGNAL
    lead = ""
    if mode == 'bypassPermissions':
        decision = 'deny'
    elif rewritable and override is None:
        decision = 'deny'
    else:
        decision = 'ask'
        if rewritable:
            lead = ("Prompting because WORKSPACE_GUARD_OVERRIDE is set (%s). "
                    % override)
    # A deny's reason reaches the agent and an ask's reaches a person, so each
    # names only the routes its reader can take (Q210). Nobody can approve a
    # deny, and the agent cannot set a variable in the hook's environment.
    if decision == 'ask':
        fix += ", or approve this one."
        knob = " Set WORKSPACE_GUARD_ESCALATE=off to restore the silence."
    else:
        fix += "."
        if mode != 'bypassPermissions':
            fix += override_hint("a command you need as written", prefixable)
        knob = (" WORKSPACE_GUARD_ESCALATE=off restores the silence, but only "
                "where the operator sets it: the shell Claude Code is launched "
                "from, or a settings.json `env` block, for sessions started "
                "after. It cannot be set from inside this session.")
    return (decision,
            ATTRIBUTION + lead + "This command mixes a guarded command with "
            "%s, so the hook will not vouch for the whole string. Withholding "
            "`allow` normally hands the question to your own permission rules; "
            "in `%s` it can still run, so the hook puts the decision back. "
            "%s%s" % (what, mode, fix, knob))


def decide(offenders, ctx, bypass):
    """Map a non-empty ``offenders`` list to a ``(decision, reason)`` pair.

    Shared final step for every handler. ``deny`` when running under
    ``bypassPermissions`` (no human to answer an ask), when a host-temp path is
    hit and the configured action is ``deny``, when a sibling-checkout write, a
    cross-session scratch access, or an unanchored process kill is hit without an
    override and its own configured action is ``deny`` (Q84), or when ANY
    offender is one the hook merely failed to parse (``UNPARSED_CATS``);
    otherwise ``ask``.
    Both decisions block equally — this is a recoverability/steering choice, not
    a weakening of the boundary. Both are prefixed with ``ATTRIBUTION``, since
    neither the prompt nor the refusal text names the plugin on its own."""
    cats = {cat for _, cat, _ in offenders}
    host_temp_hit = 'hosttemp' in cats
    cross_cats = cats & set(CROSS_ACTION_CATS)
    actions = ctx.cat_actions or {}
    # The strictest category governs. A command hitting a supervised class and
    # an enforced one still denies, so softening `sibling` cannot quietly
    # soften the unanchored kill sharing the string with it.
    cross_deny = (bool(cross_cats) and ctx.override is None
                  and any(actions.get(c, 'deny') == 'deny' for c in cross_cats))
    # Any offender, not every. This read `cats <= UNPARSED_CATS` when the
    # unparsed deny arrived, on the reasoning that a command also naming a
    # genuinely outside path keeps the `ask` that path is owed. The ask is
    # still owed — it just arrives one step later, on a command whose every
    # token is literal, which is the only version a person can actually judge.
    # Asking first spends someone's attention on a string half of which nobody
    # at the prompt can resolve, and leaves the rewrite unapplied.
    #
    # It also made the rule non-monotonic: `cat $f` denied while
    # `cat $f /etc/hosts` asked, so adding an offender SOFTENED the verdict.
    #
    # Same reasoning keeps this term out of the supervising posture (Q84).
    # The other classes deny because the fix is mechanical, and a posture lets
    # an operator watch that judgement land as a prompt instead. Here there is
    # no judgement to watch: the operator at the prompt sees the same
    # unexpanded `$f` the hook did, so a prompt would carry nothing the hook
    # did not already have.
    unparsed_hit = bool(cats & UNPARSED_CATS)
    deny_now = bypass or (host_temp_hit and ctx.tmp_action == 'deny') \
        or cross_deny or unparsed_hit
    decision = "deny" if deny_now else "ask"
    # Visible when it acts, or the operator cannot tell a supervised deny from
    # an `outside` path that always asked -- which is the whole point of the
    # posture. Only on the classes it actually softened: `hosttemp` reached
    # this shape first and its wording is left as it shipped.
    softened = (decision == "ask" and bool(cross_cats)
                and ctx.override is None)
    # Built only when a host-temp path will use it: naming the scratchpad can
    # read the whole transcript, and every other ask and deny would pay for it.
    scratch_hint = build_scratch_hint(
        ctx.proj, scratch_dir_name(),
        session_scratchpad(ctx.session_id, ctx.session_proj_dir,
                           ctx.transcript_path), bypass) if host_temp_hit else ''
    reason = build_reason(offenders, scratch_hint,
                          override=ctx.override,
                          prefixable=ctx.prefixable,
                          bypass=bypass)
    if softened:
        reason += (" This normally denies; it is a prompt because "
                   "WORKSPACE_GUARD_POSTURE or the category's own "
                   "WORKSPACE_GUARD_*_ACTION is supervising. Unset it to "
                   "restore the deny.")
    return decision, ATTRIBUTION + reason


def resolve_native_path(raw, cwd):
    """Resolve a native tool's path field to a realpath, or None to defer.

    Native tools pass literal paths (no shell expansion), so beyond the
    deterministic ``~``/``~/…`` that ``expand_tilde`` handles, a leftover ``~``
    or any ``$`` is treated as unresolvable and the caller defers to builtin
    permissions — the posture the edit handler has used since the sibling deny.

    No :func:`msys_to_native` pass: these tools are not the shell, so on Windows
    they read a leading slash as drive-relative themselves, and the guard has to
    agree with the tool whose call it is judging."""
    if not raw or not isinstance(raw, str):
        return None
    p = expand_tilde(raw)
    if p.startswith('~') or '$' in p:
        return None
    return os.path.realpath(p if os.path.isabs(p) else os.path.join(cwd, p))


# What one command string said about process signalling, merged across its
# command-substitution bodies (issue 125 follow-up):
#   signal    — name of a signalling command seen anywhere, else None. Its mere
#               presence suppresses the blanket `allow`. Also set to `'sh -c'`
#               by an unreadable shell `-c` body, which the hook must not speak
#               for either (Q60).
#   launder   — name of a signalling command whose target could have come from a
#               pattern (see signal_command), else None.
#   patterns  — (text, anchored) for every pid-source pattern collected.
#   guarded   — whether a guarded command was seen anywhere, a body included.
#               The `guarded` returned beside this leaves bodies out, since one
#               must not earn the string an `allow`; a withheld `allow` is put
#               back as a deny on this one (Q549).
KillFacts = collections.namedtuple(
    'KillFacts', ['signal', 'launder', 'patterns', 'guarded'],
    defaults=(False,))


class ScriptWrites:
    """Paths a string writes and the in-workspace scripts it runs, gathered
    across every recursion of one `analyze_command` call.

    An in-workspace script vouches as repo-resident code, which it is not when
    the same string writes it: then it is code the agent has just authored.
    Order is not tracked, since a loop or a `&` runs a textually later write
    first. A write to a directory covers every script beneath it, which is what
    `cp x dir/` does. Paths compare casefolded, since `T.SH` and `t.sh` are one
    file on APFS and NTFS and `realpath` cannot fold a path not yet created. A
    run whose operand could not be resolved (`unknown`) is covered by any write.
    """

    def __init__(self):
        self.writes, self.runs, self.unknown = set(), [], False

    def authored(self):
        if self.unknown and self.writes:
            return True
        writes = [w.casefold().rstrip(os.sep) for w in self.writes]
        return any(r == w or r.startswith(w + os.sep)
                   for r in (r.casefold() for r in self.runs) for w in writes)


def tokenize_command(cmd, heredocs=True):
    r"""Shell tokens for a command string, or None when the quoting is unbalanced.

    `\n` is a punctuation char so a newline command boundary surfaces as a
    token (it is otherwise eaten as whitespace, merging the commands on either
    side). Removing it from `whitespace` stops shlex re-swallowing it; quoted
    newlines stay inside their word token regardless. The runs this produces
    (`;\n`, `|\n`, ...) are split back apart by the caller.

    Heredoc bodies are stripped from the raw string BEFORE shlex (see
    strip_heredoc_bodies) so body text — which is arbitrary data, possibly with
    unbalanced quotes — never reaches the tokenizer. Comments are then stripped
    (see strip_comments) and shlex's own comment handling is disabled — it would
    swallow the newline after a comment and merge the next line into the
    commented command's group. Heredoc stripping runs first so an unbalanced
    quote in a body can't throw off strip_comments' own quote tracking for the
    rest of the command.

    One function rather than two so :func:`command_override` reads the same
    tokens the boundary check does: an override the two disagreed about would
    be granted for a string the guard parsed some other way.

    Pass ``heredocs=False`` for a string whose bodies have already been taken
    out. Stripping twice is not idempotent — the first pass leaves the `<<WORD`
    operator behind disarmed, and a second one re-arms it and swallows whatever
    follows — so a caller that stripped its own bodies to get at what they
    contained must say so (Q169).
    """
    try:
        cleaned = strip_comments(strip_heredoc_bodies(cmd) if heredocs else cmd)
        lex = QuoteTrackingLexer(cleaned, posix=True,
                                 punctuation_chars=';()<>|&\n')
        lex.whitespace_split = True
        lex.whitespace = lex.whitespace.replace('\n', '')
        lex.commenters = ''
        return glue_dollar_paren(separate_keywords(split_operator_runs(list(lex))))
    except ValueError:
        return None


# --- Where a substitution body sat (Q169) -----------------------------------
# A relative path inside a command substitution resolves against the directory
# in force at the point the substitution SITS, which a `cd` earlier in the same
# string has already moved. Neither half of the parse can say where that is:
# the group loop tracks the cwd over post-shlex tokens, which carry no
# position, and `command_substitutions` scans the RAW string, which is what
# reads quoting correctly.
#
# Marking joins them. Each substitution is replaced, in the raw string, by a
# word standing in for it, so the token stream itself carries the position and
# the group loop's own `cd` tracking answers for it — no offset arithmetic to
# survive two strip passes, and no keying on body text, which collapses two
# identical bodies written at different points into one. The PowerShell
# frontend has masked its subexpressions this way since Q64
# (`ps_subexpressions`), with an anonymous `$`; numbering the mask is the whole
# of what carrying a position adds.
#
# `\x1e` is the sentinel because a command rarely holds one. A string that does
# is left unmarked, and its bodies are placed only as far as the walk can say
# without positions (Q266, in `substitution_bodies`).
SUBST_MARK = '\x1e'
MARK_RE = re.compile(SUBST_MARK + r'(\d+)' + SUBST_MARK)
FUNSUB_MARK_RE = re.compile(r'\$\{' + SUBST_MARK + r'(\d+)' + SUBST_MARK + r'\}')


def apply_cd(kind, arg, cwd, unknown):
    """The cwd a `cd`-family group leaves behind, as ``(cwd, unknown)``.

    A whitelisted pure substitution computes the same value bash will, from the
    tracked cwd: `$(pwd)` is the identity, `$(git rev-parse --show-toplevel)`
    the nearest `.git` ancestor. Unresolvable — no `.git` boundary,
    git-discovery env vars set — leaves the cd untracked, as does every other
    shape `classify_cd` could not read, a relative target from a cwd that is
    already unknown, and a directory past `MAX_CWD_CHARS`.
    """
    if kind == 'arg' and (os.path.isabs(arg) or not unknown):
        to = cached_realpath(
            arg if os.path.isabs(arg) else os.path.join(cwd, arg))
        return (to, False) if len(to) <= MAX_CWD_CHARS else (cwd, True)
    if kind == 'subst' and not unknown:
        nxt = cwd if arg == 'pwd' else git_toplevel(cwd)
        return (cwd, True) if nxt is None else (nxt, False)
    return cwd, True


def all_substitutions(text):
    """Each outermost command or process substitution in ``text``, in order, as
    ``(body, span)``. bash runs a `<(…)` body as surely as a `$(…)` one (Q276).
    A `$(…)` inside a `<(…)` belongs to that body, and is hidden here so the
    two spans never overlap; the recursion finds it there. So is a quote in a
    heredoc there, which the second scan would read as syntax."""
    ps, cs, rest, last = [], [], [], 0
    procs = list(zip(process_substitutions(text, spans=ps), ps))
    for start, end in ps:
        rest += (text[last:start], '_' * (end - start))
        last = end
    cmds = zip(command_substitutions(''.join(rest) + text[last:], spans=cs), cs)
    return sorted([*procs, *cmds], key=lambda pair: pair[1][0])


def mask_funsubs(text):
    """Replace each outermost funsub with a ``${…}`` word standing in for it.

    Returns ``(masked, bodies)``, or None when the string holds a funsub and
    already carries the sentinel. The body is the caller's to run (Q357), not
    words of the command it sits in, and the stand-in still reads as an
    expansion, so an operand built from one is unresolvable.
    """
    spans, flags = [], []
    found = command_substitutions(text, spans=spans, funsubs=flags)
    picked = [(b, sp) for b, sp, f in zip(found, spans, flags) if f]
    if not picked:
        return text, []
    if SUBST_MARK in text:
        return None
    out, last = [], 0
    for k, (_, (start, end)) in enumerate(picked):
        out.append(text[last:start])
        out.append('${%s%d%s}' % (SUBST_MARK, k, SUBST_MARK))
        last = end
    out.append(text[last:])
    return ''.join(out), [b for b, _ in picked]


def mark_substitutions(text):
    """Replace every outermost command or process substitution with a marker.

    Returns ``(marked, bodies, texts)``: the marked string, each substitution's
    inner command, and the original source slice it was cut from. The marker is
    a bare word, so shlex keeps it whole and it lands in the group the
    substitution was written in; ``texts`` puts the original back before
    :func:`classify_cd` reads the group, which is what keeps a whitelisted
    ``cd "$(git rev-parse --show-toplevel)"`` recognisable.
    """
    if SUBST_MARK in text:
        # The string already carries the sentinel, so a marker inserted here
        # could not be told from the caller's own byte. Mark nothing, and say so
        # with a ``texts`` of None: every body is still analysed, with the cwd
        # `substitution_bodies` can give it unplaced (Q266). Returning no bodies
        # would switch substitution scanning off outright -- an out-of-root read
        # or write silent from one stray byte, which is looser than main rather
        # than equal to it.
        return text, [b for b, _ in all_substitutions(text)], None
    pairs = all_substitutions(text)
    bodies, spans = [b for b, _ in pairs], [span for _, span in pairs]
    out, texts, last = [], [], 0
    for i, (start, end) in enumerate(spans):
        out.append(text[last:start])
        out.append('%s%d%s' % (SUBST_MARK, i, SUBST_MARK))
        texts.append(text[start:end])
        last = end
    out.append(text[last:])
    return ''.join(out), bodies, texts


def mark_heredocs(text, places):
    """``text`` with each heredoc's number put in front of its delimiter word,
    and the pattern that finds one. ``places`` is what `strip_heredoc_bodies`
    gives."""
    mark = next(chr(c) for c in range(0xe000, 0xf900) if chr(c) not in text)
    out, last = [], 0
    for at, i in sorted((at, i) for i, at in enumerate(places)):
        while text[at:at+1] in (' ', '\t'):
            at += 1
        out += (text[last:at], '%s%d%s' % (mark, i, mark))
        last = at
    return ''.join(out) + text[last:], re.compile('%s([0-9]+)%s' % (mark, mark))


def substitution_bodies(cmd, base_cwd, base_cwd_unknown, stable_vars=None,
                        inherited=None, funcs=(), lastpipe=False, end=None,
                        others=None):
    """Every command a substitution in ``cmd`` runs, with the cwd bash runs it in.

    Returns ``(body, cwd, cwd_unknown)`` triples. A body whose position the scan
    could not place keeps ``base_cwd``, which is what the recursion used before
    Q169 — a marker lost inside a comment is answered no worse than it was. A
    string already carrying the sentinel is walked unmarked: where no `cd`
    moves the cwd, ``base_cwd`` is every body's cwd, and where one does, every
    body's cwd is unknown, since none can be placed (Q266).

    Heredoc bodies are read at their own level only. A `` <<'EOF' `` body is
    literal to bash, so a `$(…)` written in one never runs (Q35); an expanded
    one does, with the cwd of the command its `<<` was armed on. A substitution
    that carries heredocs of its own keeps them, so its terminator is intact
    when the recursion strips that body in its own right (Q119) — which is also
    why the bodies come back raw, with no reconciliation against a second scan.

    ``stable_vars`` is the literal-variable map the group loop settled on, and
    the walk below substitutes from it before reading a `cd` target — without
    it, `d=sub; cd $d; echo "$(cat x)"` loses the cwd the same string resolves
    fine for `cat x`, and the two spellings disagree the wrong way round.

    It is consumed **positionally**, not whole. That map is the state at the
    *end* of the string, and the argument that licenses over-approximating it
    ("checking a superset can only find more paths") is an argument about
    operands. A `cd` target runs the other way — resolving one makes the
    cwd known, which *removes* prompts. Consumed whole it resolves a `cd $d`
    from an assignment written after it, and `cd $d; echo "$(cat ../x)"; d=sub`
    goes silent where the same read spelled plainly denies. ``inherited`` names
    come from an enclosing string, so they were assigned before this one ran
    and are usable from the start.

    ``funcs`` names the functions an enclosing string defined whose call moves
    the cwd (Q265); a call to one here leaves the cwd unknown. ``lastpipe``
    says an enclosing string may have turned `lastpipe` on (Q272).

    A funsub runs in this shell, so the cwd its body leaves behind is the one
    every later word and group sees (Q357). Pass a list as ``end`` to receive
    the ``(cwd, cwd_unknown, funcs)`` the whole string leaves behind, which is
    how a funsub's own body answers that.

    Pass a dict as ``others`` to receive, by place in the result, the other
    states a body may start in (see :class:`PossibleCwds`).
    """
    heredocs, places = [], []
    own = strip_heredoc_bodies(cmd, own_level_only=True, bodies=heredocs,
                               places=places, keep_process=True)
    own, number_re = mark_heredocs(own, places)
    marked, bodies, texts = mark_substitutions(own)
    # Unmarked, a funsub's effect has no position either. Only a funsub's
    # span opens with `${`.
    blind = texts is None and any(
        marked.startswith('${', s) for _, (s, _) in all_substitutions(marked))
    fallback = (base_cwd, base_cwd_unknown)
    sub_cwd = [fallback] * len(bodies)
    hd_cwd = [(base_cwd, True)] * len(heredocs)
    sub_group, hd_group, starts, steps = {}, {}, None, []

    # ``texts`` None means nothing was marked, so there are no positions to
    # read. The walk still runs, for the heredocs and to learn whether the cwd
    # moved at all.
    tokens = tokenize_command(marked, heredocs=False)
    moved = False
    if tokens is not None:
        cwd, unknown = base_cwd, base_cwd_unknown
        usable = set(inherited or ())
        scopes, saved_shells, hs, loops, events = [], [], [], [], []
        groups = split_groups(tokens, scopes, hs, lastpipe, loops,
                              events=events)

        def funsubs_in(tokens):
            for tok in tokens if texts is not None else ():
                for m in MARK_RE.finditer(tok):
                    idx = int(m.group(1))
                    if idx < len(bodies) and texts[idx].startswith('${'):
                        yield bodies[idx]

        def moves(g):
            return any(funsub_moves(b, funcs, lastpipe) for b in funsubs_in(g))

        def restore(g):
            out = [t if texts is None else MARK_RE.sub(
                lambda m: texts[int(m.group(1))]
                if int(m.group(1)) < len(texts) else m.group(0), t) for t in g]
            live = {n: v for n, v in (stable_vars or {}).items() if n in usable}
            return [substitute_vars(t, live) for t in out] if live else out
        funcs = cd_functions(groups, scopes, funcs, moves=moves,
                             lastpipe=lastpipe)
        passes = LoopPasses(loops, groups, scopes, moves, lastpipe)
        left_unknown, ended = False, set()
        defined = defined_functions(scopes)
        for k, ((g, g_redir, _persists, _pipe, delims), (shells, own), g_hs) \
                in enumerate(zip(groups, scopes, hs)):
            # A `lastpipe` stage before this one left the cwd unknown.
            unknown = unknown or left_unknown
            left_unknown = own is None
            cwd, unknown = enter_shell(saved_shells, shells, cwd, unknown)
            unknown = passes.enter(k, cwd, unknown or passes.runs_on(k, ended),
                                   restore, funcs, ended)
            # Read the positions before applying this group's own `cd`: a
            # substitution is expanded to build the command line the `cd` then
            # runs on, so `cd $(dirname x)` resolves `x` where the string
            # started, not where it lands.
            here, fun, cd = (cwd, unknown), None, None
            for tok in (g + g_redir + g_hs) if texts is not None else ():
                for m in MARK_RE.finditer(tok):
                    idx = int(m.group(1))
                    if idx < len(sub_cwd):
                        sub_cwd[idx], sub_group[idx] = here, k
                        if texts[idx].startswith('${'):
                            live = {k: v for k, v in (stable_vars or {}).items()
                                    if k in usable}
                            c, u, adds = funsub_cwd(
                                bodies[idx], *here, live, funcs, lastpipe)
                            here, funcs = (c, u), funcs | adds
            if own:
                if here != (cwd, unknown):
                    fun = step_between((cwd, unknown), here)
                cwd, unknown = here
            # A `<<` in arithmetic is a shift, and no number stands behind it.
            mine = [int(m.group(1)) for m in map(number_re.match, delims) if m]
            for i in mine:
                hd_cwd[i], hd_group[i] = (cwd, unknown), k
            restored = restore(g)
            # Decide the peel on `g`, then apply it to `restored` by index.
            # `MARK_RE.sub` and `substitute_vars` both hand back a plain `str`
            # -- `re.sub` does so even when nothing matches -- so `restored`
            # carries no record of how its words were written, and
            # `is_assignment` would degrade to the pre-Q170 reading and peel a
            # quoted `'d=sub'`. That gives `classify_cd` a `cd` bash never
            # runs, and applying it resolves a read back inside the root:
            # fail-open. Both helpers drop a leading run only, and `restored`
            # is built element-wise from `g`, so the count indexes it exactly.
            head = len(g) - len(strip_env_prefix(strip_sh_keywords(g)))
            # A `cd` behind `command` or `builtin` moves the shell; behind a
            # separate program it moves nothing (Q219).
            wrap = peel_wrappers(restored[head:])
            kind, arg = (None, None) if wrap.external or not own \
                else classify_cd(wrap.argv)
            if kind is not None:
                cd = (kind, arg)
                cwd, unknown = apply_cd(kind, arg, cwd, unknown)
            elif own and (calls_cd_function(wrap, funcs)
                          or runs_in_shell(wrap, funcs, lastpipe)):
                unknown, fun = True, untracked
            argv = [''] * bool(wrap.external) + list(wrap.argv)
            calls = {}
            if defined:
                procs = [bodies[i] for t in g + g_redir if texts is not None
                         for i in map(int, MARK_RE.findall(t))
                         if texts[i][0] in '<>']
                words = [t if texts is None else MARK_RE.sub(
                    lambda m: texts[int(m.group(1))], t)
                         for t in g + g_hs]
                words += [heredocs[i][0] for i in mine if not heredocs[i][1]]
                calls = called_functions(defined, argv, words, procs, funcs)
            steps.append((fun, cd, argv, calls))
            unknown = unknown or k in ended
            moved = moved or (cwd, unknown) != fallback
            # Recorded after this group's own `cd`, so a `cd $d` cannot read an
            # assignment standing beside it. Still filtered through
            # `stable_vars`, so a name reassigned or poisoned anywhere in the
            # string is absent from that map and never substitutes.
            for tok in g:
                # Command position, so a quoted `'d=sub'` names a program bash
                # fails to find and assigns nothing (Q170). Reading it as an
                # assignment would make `d` usable before the real one later in
                # the string, which is the out-of-order resolve `usable` exists
                # to stop -- and resolving a cwd removes prompts.
                if is_assignment(tok):
                    usable.add(split_assignment(tok)[0])

        if others is not None or end is not None:
            starts = PossibleCwds(events, groups, scopes, steps).follow(
                base_cwd, base_cwd_unknown)

    if texts is None and (moved or blind):
        sub_cwd = [(base_cwd, True)] * len(bodies)
    if end is not None:
        if tokens is None:
            end.append((base_cwd, True, set(funcs)))
        else:
            if saved_shells:                      # the string ends at top level
                cwd, unknown = saved_shells[0][1], saved_shells[0][2]
            sure = starts[-1] <= {(cached_realpath(cwd), False)}
            end.append((cwd, unknown or left_unknown or blind or not sure, funcs))

    def note_others(at, k, cwd, unknown):
        """Record the other states a body in group ``k`` may start in."""
        if others is None or unknown or k is None:
            return
        states = sorted(starts[k] - {(cached_realpath(cwd), False)})
        if states:
            others[at] = states

    out = [(b,) + sub_cwd[i] for i, b in enumerate(bodies)]
    for i in range(len(bodies)):
        note_others(i, sub_group.get(i), *sub_cwd[i])
    for i, (body, quoted) in enumerate(heredocs):
        if quoted:
            continue
        # No quoting applies inside a heredoc body, so an apostrophe in a
        # `don't` is text rather than the start of a run that would swallow a
        # later `$(…)` (Q50).
        for b in command_substitutions(body, quotes=False):
            note_others(len(out), hd_group.get(i), *hd_cwd[i])
            out.append((b,) + hd_cwd[i])
    return out


def every_cwd(bodies, others, budget):
    """`substitution_bodies`' result with a copy of each body for each other
    state it may start in. One the ``budget`` does not cover is judged from an
    unknown cwd alone, since a body nested in it would double again."""
    for i, (body, cwd, unknown) in enumerate(bodies):
        states = [(cwd, unknown)] + others.get(i, [])
        if len(states) > 1 and not spend(budget, len(states) - 1):
            states = [(cwd, True)]
        for state in states:
            yield (body,) + state


def funsub_cwd(body, cwd, unknown, stable_vars=None, funcs=(), lastpipe=False):
    """The ``(cwd, unknown, funcs)`` a funsub body leaves its shell with
    (Q357): ``funcs`` adds the functions it defines whose call moves the cwd."""
    end = []
    substitution_bodies(body, cwd, unknown, stable_vars, stable_vars, funcs,
                        lastpipe, end)
    return end[0]


def step_between(start, end):
    """The function from a state to the one a group's words leave, from what
    they did in ``start``. A funsub that moved it is not followed again from
    another state, since each level of nesting would double the work."""
    start, end = [(cached_realpath(cwd), lost) for cwd, lost in (start, end)]

    def step(cwd, unknown):
        if (cwd, unknown) == start:
            return end
        return cwd, unknown or start != end
    return step


def funsub_moves(body, funcs=(), lastpipe=False):
    """Whether a funsub body can leave its shell somewhere else, from any cwd."""
    probe = os.path.join(os.sep, 'q357-probe')
    return funsub_cwd(body, probe, False, None, funcs, lastpipe)[:2] \
        != (probe, False)


def funsub_poison(body, varmap):
    """Drop the names a funsub body may assign from ``varmap`` (Q357), by the
    rules the group loop applies to its own groups. A nested funsub or a body
    the tokenizer cannot read drops them all."""
    tokens = tokenize_command(body)
    if tokens is None or mask_funsubs(body) != (body, []):
        varmap.clear()
        return
    for g, *_ in split_groups(tokens):
        for t in g:
            if is_assignment(t):
                varmap.pop(split_assignment(t)[0], None)
        poison_vars(g, varmap)


def loop_assigned(span, names, varmap):
    """The ``names`` a loop's body may assign, by the rules the group loop
    applies to each group (Q406). ``span`` runs from the loop's own header,
    which runs first on every pass and so is skipped. A nested `for` or
    `select` header assigns its variable alone. A body that may change IFS, or
    holds a funsub, may assign any of them."""
    probe = dict.fromkeys(names, '')
    for g, *_ in span[1:]:
        kw = strip_sh_keywords(g)
        if kw[:1] in (['for'], ['select']) and len(kw) > 1 \
                and IDENT_RE.fullmatch(kw[1]):
            probe.pop(kw[1], None)
            continue
        sub_g = [substitute_vars(t, varmap) for t in g]
        if clobbers_ifs(sub_g) or any(FUNSUB_MARK_RE.search(t) for t in g):
            return set(names)
        for t in g:
            if is_assignment(t):
                if split_assignment(t)[0] == 'IFS':
                    return set(names)
                probe.pop(split_assignment(t)[0], None)
        poison_vars(sub_g, probe)
    return set(names) - probe.keys()


# Past either of these a loop is taken to move the cwd: the nesting bounds the
# recursion in `LoopPasses.drift`, and the count of commands it walks bounds the
# time, since a hook that times out enforces nothing.
MAX_LOOP_NESTING = 50
MAX_LOOP_WORK = 20000


class LoopPasses(object):
    """Where a string's loops leave the shell (Q447).

    bash runs a loop's body again from the directory the previous pass left, so
    a `cd` below a read in the body moves that read. A `break`, a `continue` or
    a `while` condition can also end the loop from the middle of a pass, which
    moves what follows the `done`. ``loops``, ``groups`` and ``scopes`` are what
    `split_groups` records, and ``moves`` says whether a group holds a funsub
    that moves the cwd.
    """

    def __init__(self, loops, groups, scopes, moves, lastpipe):
        self.groups, self.scopes, self.moves = groups, scopes, moves
        self.lastpipe, self.steps, self.found = lastpipe, {}, {}
        self.work = 0
        self.starting = {}
        for loop in sorted(loops, key=lambda lp: (lp[0], -lp[1])):
            self.starting.setdefault(loop[0], []).append(loop)

    def enter(self, k, cwd, unknown, words, funcs, ended, within=None, depth=0):
        """Whether the cwd is unknown in the loops that open at group ``k``.
        Adds to ``ended`` the last group of each one the cwd is unknown after,
        which a loop that is a shell of its own never is. ``within`` limits it
        to the loops inside that one."""
        for loop in self.starting.get(k, ()):
            if within is not None and (loop == within or loop[1] > within[1]):
                continue
            again, after = (True, True) if unknown \
                else self.drift(loop, cwd, words, funcs, depth)
            unknown = unknown or again
            if after and self.scopes[loop[1]][0] == self.shells(loop):
                ended.add(loop[1])
        return unknown

    def runs_on(self, k, ended):
        """Whether group ``k`` closes a loop in ``ended`` and goes on to a
        command of its own, as in `done then cat x`."""
        return k in ended and any(
            t not in COMPOUND_CLOSERS.values() for t in self.groups[k][0])

    def shells(self, loop):
        """The shells a loop's body is written in, the loop's own included."""
        return min((self.scopes[k][0] for k in range(loop[0], loop[1])),
                   key=len, default=())

    def step(self, k, words, funcs):
        """What group ``k`` does to the cwd or the loop, as a pair: what
        `apply_cd` takes, `break` or `continue` with whether it names a level,
        or ``('any', None)`` for code the string does not spell out. None for
        neither."""
        g, own = self.groups[k][0], self.scopes[k][1]
        fixed = not any('$' in t for t in g)
        if fixed and (k, len(funcs)) in self.steps:
            return self.steps[k, len(funcs)]
        head = len(g) - len(strip_env_prefix(strip_sh_keywords(g)))
        wrap = peel_wrappers(words(g)[head:])
        kind, arg = (None, None) if wrap.external else classify_cd(wrap.argv)
        if own is None or self.moves(g) \
                or runs_in_shell(wrap, funcs, self.lastpipe):
            out = ('any', None)
        elif calls_cd_function(wrap, funcs):
            out = ('unknown', None)
        elif not wrap.external and wrap.argv[:1] in (['break'], ['continue']):
            out = (wrap.argv[0], len(wrap.argv) > 1)
        else:
            out = (kind, arg) if kind is not None else None
        if fixed:
            self.steps[k, len(funcs)] = out
        return out

    def drift(self, loop, cwd, words, funcs, depth=0):
        """``(again, after)`` for a ``loop`` entered in ``cwd``: whether a later
        pass can start anywhere else, and whether the loop can end anywhere
        else. ``words`` fills in the names a `cd` target may be read through."""
        if depth > MAX_LOOP_NESTING or self.work > MAX_LOOP_WORK:
            return True, True
        if not depth:
            # ``words`` may read more names by now, which can clear a loop that
            # drifted and cannot make one drift that did not.
            self.found = {at: was for at, was in self.found.items()
                          if was == (False, False)}
        cwd = cached_realpath(cwd)                # `apply_cd` resolves links
        if (loop, cwd) not in self.found:
            self.found[loop, cwd] = self._drift(loop, cwd, words, funcs, depth)
        return self.found[loop, cwd]

    def _drift(self, loop, cwd, words, funcs, depth):
        first, last, do = loop
        scopes, start = self.scopes, (cwd, False)
        nested = [lp for k in range(first, last) for lp in
                  self.starting.get(k, ()) if lp != loop and lp[1] <= last]
        shells = self.shells(loop)                # a `cd` in a deeper one is undone
        here, unknown, saved, ended, after = cwd, False, [], set(), False
        for k in range(first, last):
            self.work += 1
            unknown = unknown or k - 1 in ended
            here, unknown = enter_shell(saved, scopes[k][0], here, unknown)
            unknown = unknown or self.runs_on(k, ended)
            # A `while` ends where its condition does. With no `do` found, that
            # may be at any group.
            if do in (k, None) and (here, unknown) != start:
                after = True
            unknown = self.enter(k, here, unknown, words, funcs, ended, loop,
                                 depth + 1)
            did = self.step(k, words, funcs) if scopes[k][1] is not False else None
            if did is None:
                continue
            if did[0] == 'any':
                if scopes[k][0] == shells:
                    return True, True             # it may `continue` as well
                unknown = True
            elif did[0] not in ('break', 'continue'):
                here, unknown = apply_cd(*did, here, unknown)
            elif (here, unknown) != start and scopes[k][0] == shells and (
                    did[1] or not any(lp[0] <= k < lp[1] for lp in nested)):
                if did[0] == 'continue':
                    return True, True
                after = True
        unknown = unknown or not ended.isdisjoint((last - 1, last))
        if enter_shell(saved, shells, here, unknown) != start:
            return True, True
        return False, after


PIPE_OPS = ('|', '|&')

# The reserved word that opens each compound command, mapped to its closer.
# `for` and `select` are too, though `SH_KEYWORDS` leaves them out.
COMPOUND_CLOSERS = {'{': '}', 'if': 'fi', 'case': 'esac', 'for': 'done',
                    'select': 'done', 'while': 'done', 'until': 'done'}
# Reserved words after which the next word is still in command position. A
# closer is one too: `{ { a; } }` and `then { a; } fi` are both valid bash.
LEADING_WORDS = frozenset({'if', 'then', 'else', 'elif', 'do', 'while', 'until',
                           '!', 'time', '{'}) | frozenset(COMPOUND_CLOSERS.values())


def function_scope(shells):
    """The function whose body a group sits directly in, or None (Q265)."""
    if shells and isinstance(shells[-1], tuple):
        return shells[-1][1]
    return None


def defined_functions(scopes):
    """The functions whose bodies hold a group in ``scopes``."""
    return {sh[1] for shells, _ in scopes for sh in shells
            if isinstance(sh, tuple)}


def cd_functions(groups, scopes, known=(), moves=None, lastpipe=False):
    """Names of the functions a call to which moves the caller's cwd (Q265).

    A body runs in the shell that calls it, so a `cd` written at the body's own
    level moves the caller at every call and moves nothing at the definition.
    A body calling one of these moves its caller too. ``known`` names the ones
    an enclosing string defined, which a substitution inherits. ``moves``, when
    given, says whether a group holds a funsub that moves the cwd (Q357).
    ``lastpipe`` is for the trap bodies a group sets.
    """
    funcs, grew = set(known), True
    while grew:
        grew = False
        for (g, *_), (shells, own) in zip(groups, scopes):
            name = function_scope(shells)
            if name is None or name in funcs or own is False:
                continue
            if own is None or moves and moves(g):  # Q272, Q357
                funcs.add(name)
                grew = True
                continue
            wrap = peel_wrappers(strip_env_prefix(strip_sh_keywords(g)))
            if wrap.external or not wrap.argv:
                continue
            if (classify_cd(wrap.argv)[0] is not None
                    or wrap.argv[0] in funcs
                    or runs_in_shell(wrap, funcs, lastpipe)):
                funcs.add(name)
                grew = True
    return funcs


def computes_name(text):
    """Whether ``text``, a string of commands, has one named by an expansion."""
    ready = False                                 # can a command start here?
    for word, gap in re.findall(r'(\S*)(\s*)', text):
        word = ';' * ready + word
        if COMPUTED_NAME.search(word):
            return True
        ready = '\n' in gap or bool(BEFORE_NAME.search(word))
    return False


def called_functions(names, argv, words, funsubs, movers):
    """Which of ``names``, functions this string defines, a group may call.

    Maps each to whether a `cd` may come before the call in a string the group
    runs: one of ``funsubs``, a substitution in ``words``, or an argument of a
    command that runs its words. Any mention there counts as a call, and a
    command name the hook cannot read, recorded as None, may be any of them.
    ``movers`` names the functions that move the cwd.
    """
    name = (argv or [''])[0]
    calls = {name: False} if name in names else {}
    runs = name in RUNS_WORDS or any(re.match(r'-\w*c', w) for w in words) \
        and any(os.path.basename(w) in SHELL_C_CMDS for w in words)
    texts = [';' + b for b in funsubs] + [
        ';' * runs + w for w in words
        if runs or '`' in w or '$(' in w or '${' in w]
    if re.search(r'[$`]', name) or any(map(computes_name, texts)):
        calls[None] = False
    said = collections.Counter(
        w for t in texts for w in re.split(r'[\s;&|(){}<>"\'`$\\]+', t))
    moving = (movers | {'cd', 'pushd', 'popd', 'trap'} - {name}) & said.keys()
    for f in calls.keys() | names & said.keys():
        calls[f] = bool(moving - {f} or f in moving and said[f] > 1)
    return calls


def calls_cd_function(wrap, funcs):
    """Whether a peeled group runs a function from `cd_functions` (Q265)."""
    return bool(funcs) and not wrap.external and bool(wrap.argv) \
        and wrap.argv[0] in funcs


def runs_in_shell(wrap, funcs=(), lastpipe=False):
    """Whether a peeled group runs a list in this shell that the string does
    not spell out -- `eval`, `source`, `.`, a trap that can fire before exit,
    a `mapfile -C` callback -- so a `cd` in it moves the caller (Q356).

    A trap whose action is literal is spelled out, so its body is read as a
    funsub body is, with ``funcs`` and ``lastpipe`` as `funsub_moves` takes
    them, and only a body that can move the cwd counts."""
    if wrap.external or not wrap.argv:
        return False
    name, args = wrap.argv[0], wrap.argv[1:]
    if name in POISON_ALL_CMDS:
        return True
    if name == 'trap':
        if args[:1] == ['--']:
            args = args[1:]
        if len(args) < 2 or args[0] in ('', '-') or args[0].startswith('-'):
            return False                          # -p, -l, a reset, an ignore
        return any(s.upper() not in ('EXIT', 'SIGEXIT', '0')
                   for s in args[1:]) and trap_action_moves(
                       args[0], funcs, lastpipe)
    if name in ('mapfile', 'readarray'):
        it = iter(args)
        for a in it:
            if a == '--' or a == '-' or not a.startswith('-'):
                return False
            for j, ch in enumerate(a[1:], 1):
                if ch == 'C':
                    return True
                if ch in 'dnOsuc':                # the value is the rest or next
                    if j == len(a) - 1:
                        next(it, None)
                    break
    return False


def trap_action_moves(action, funcs=(), lastpipe=False):
    """Whether a trap's action can leave the shell in another directory.

    Bash expands the word once when the trap is set and parses the result when
    it fires, so a `$` or backtick outside single quotes, or an unquoted glob,
    brace or tilde, makes a body the string does not spell out. A word read
    back from a substitution has lost its quoting record and counts as unquoted.
    A body that defines a function or turns `lastpipe` on changes what the
    commands after it do, which reading it from a probe directory cannot see.
    """
    whole = getattr(action, 'quoted_chars', 0) == len(action)
    single = whole and getattr(action, 'quotes', frozenset()) == {"'"}
    if not single and (re.search(r'[$`]', action)
                       or not whole and re.search(r'[*?[{~]', action)):
        return True
    tokens = tokenize_command(action)
    if tokens is None:
        return True
    scopes = []
    groups = split_groups(tokens, scopes)
    if any(function_scope(shells) is not None for shells, _ in scopes) \
            or any(lastpipe_setting(g) for g, *_ in groups):
        return True
    return funsub_moves(action, funcs, lastpipe)


def lastpipe_setting(words):
    """True or False for a `shopt` that sets or unsets `lastpipe`, else None."""
    w = strip_sh_keywords(words)
    if not w or w[0] != 'shopt' or 'lastpipe' not in w[1:]:
        return None
    flags = ''.join(x[1:] for x in w[1:] if x.startswith('-'))
    if 's' in flags:
        return True
    return False if 'u' in flags else None


def stage_own(lead, sep, last_close, lastpipe):
    """The ``own`` `split_groups` reports for a group (Q173, Q272).

    True when a `cd` in the group moves the shell it is written in. False for
    a pipeline stage or a backgrounded command, which bash runs in a subshell.
    None for a pipeline's last stage while `lastpipe` may be on: bash then runs
    that stage in the current shell, so where it leaves the cwd is unknown.
    ``last_close`` says the group closes a compound that is a later stage.
    """
    if sep in PIPE_OPS + ('&',):
        return False
    if lead in PIPE_OPS or last_close:
        return None if lastpipe else lead not in PIPE_OPS
    return True


# What bash passes for a `<(…)` or `>(…)`; the fd number varies and no reader
# cares which. `is_allowed_device` skips it as an operand.
PROC_SUBST_WORD = '/dev/fd/63'


def resumes_after_substitution(words):
    """Whether ``words``, a command up to a substitution's open, runs on past it.

    Only where it names a plain command. A substitution can expand to nothing,
    so one at the head or behind a wrapper leaves the words after it to run as
    the command: `$(true) cat f` and `env $(true) cat f` both read `f`. So does
    one behind `$X`, or a command word it glues to, as in `$(echo /bin)/cat f`,
    and `eval` runs its words whatever they are. A leading redirect hides which
    of these it is. Those keep the split, which is what judges the `cat`.
    A wrapper is peeled with its grammar first, so `env grep <(…) f` resumes
    on the `grep` it already named (Q360).
    """
    head = strip_env_prefix(strip_sh_keywords(words))
    if not head or head[0] in REDIR or re.search(r'[$`(]', head[0]):
        return False
    name = native_cmd_name(head[0])
    if name in WRAPPER_GRAMMAR:
        return resumes_after_substitution(peel_wrappers(head).argv)
    return name != 'eval'


def resume_interrupted_commands(tokens):
    """Move each substitution's body behind the rest of the command it sits in.

    `$(` and `<(` reach `split_groups` with a `(` the group splits at, which is
    right for the body and wrong for what follows its `)`: the words of
    `cat <(echo a) /etc/x` after the close formed a group of their own, so
    `/etc/x` was a command name and the read got an `allow`, and `echo $(date)
    cat /etc/x`, which opens nothing, asked. Here the words after the close go
    in front of the open, so they stay operands of their own command. A `<(`
    moves with its operator, or that operator would take the next word as a
    redirect target (Q355), and leaves behind the word bash puts in its place,
    or the next word takes its slot: `grep -v <(echo x) f` reads `f` as a file,
    not as the pattern (Q354).
    """
    out, words, bodies, i = [], [], [], 0
    while i < len(tokens):
        t = tokens[i]
        if t == '(' and words and is_operator(t, SEPARATORS):
            proc = is_operator(words[-1], {'<', '>'})
            if proc or words[-1].endswith('$('):
                end = _substitution_close(tokens, i)
                if end is not None and resumes_after_substitution(words):
                    if proc:
                        cut = -2 if words[-2:-1] and words[-2].isdigit() else -1
                        bodies.extend(words[cut:])
                        words[cut:] = [PROC_SUBST_WORD]
                    bodies.extend(resume_interrupted_commands(tokens[i:end + 1]))
                    i = end + 1
                    continue
        if is_operator(t, SEPARATORS):
            out.extend(words + bodies + [t])
            words, bodies = [], []
        else:
            words.append(t)
        i += 1
    return out + words + bodies


def _substitution_close(tokens, start):
    """The index of the `)` matching the `(` at ``start``, or None."""
    depth = 0
    walk = word_states(tokens, start) if 'case' in tokens \
        else ((i, tokens[i], '') for i in range(start, len(tokens)))
    for i, t, state in walk:
        if state == 'pattern' and (
                t == ')' or not tokens[i - 1].endswith(_WORD_PARENS)):
            continue                              # the pattern's own `(` or `)`
        if is_operator(t, {'('}):
            depth += 1
        elif is_operator(t, {')'}):
            depth -= 1
            if not depth:
                return i
    return None


# How many more readings of one string's `&&` and `||` lists the hook judges past
# the first, and how much text those may re-read in all. A hook that times out
# enforces nothing.
MAX_LIST_READINGS = 16
MAX_LIST_TEXT = 200000
# Commands that run what their words spell out.
RUNS_WORDS = POISON_ALL_CMDS | {'trap', 'mapfile', 'readarray', 'coproc'}
# A command name in a word that is an expansion, then what a word ends with where
# the next can be a command: an operator, a keyword, or an assignment.
COMPUTED_NAME = re.compile(r'[;&|(`!]"?[\w./-]*\$[\w@*{]')
BEFORE_NAME = re.compile(r'[;&|(`!](?:$|\w+=)|\{$|'
                         r'\b(?:do|then|else|if|elif|while|until|time)$')
# How many directories `PossibleCwds` follows before it calls the cwd unknown.
MAX_CWDS = 8
# How often it goes over a string whose loops or calls start somewhere new.
ROUNDS = 6
# Resolving a path takes a system call per part, so a string of `cd sub` could
# hold the hook until its timeout. No longer path can be opened by name on Linux.
MAX_CWD_CHARS = 4096
# Commands that create no directory they name.
READING_CMDS = frozenset((
    'test', '[', 'ls', 'cat', 'head', 'tail', 'echo', 'printf', 'grep', 'rg',
    'find', 'stat', 'file', 'wc', 'du', 'diff', 'readlink', 'realpath', 'sed',
    'awk', 'jq', 'sort', 'command', 'type', 'which', 'true', 'false', ':', 'cd',
    'pushd', 'popd'))


class ListReading:
    """Which operands of a string's `&&` and `||` lists ran, in one reading of it.

    ``fixed`` are the answers a caller wants, in the order the analysis asks.
    Past those each operand is taken to have run, and ``taken`` records it so
    the caller can go back for the reading where it did not. ``budget`` is a
    one-item list every recursion shares. Once it is spent nothing is recorded
    and ``spent`` is set. ``fixed`` of None answers that nobody can say.
    """

    def __init__(self, fixed, budget):
        self.unsaid, self.taken = fixed is None, list(fixed or ())
        self.asked, self.budget, self.spent = 0, budget, False

    def ran(self):
        """Whether the next operand ran, None where nobody can say."""
        if self.unsaid:
            return None
        if self.asked == len(self.taken):
            if self.budget[0] <= 0:
                self.spent = True
                return True
            self.budget[0] -= 1
            self.taken.append(True)
        self.asked += 1
        return self.taken[self.asked - 1]

    def again(self):
        """The same reading, to take over."""
        return ListReading(None if self.unsaid else self.taken, self.budget)


def spend(budget, n):
    """Take ``n`` readings from a :class:`ListReading`'s ``budget``, if it has
    them."""
    if budget is None or budget[0] < n:
        return False
    budget[0] -= n
    return True


class PossibleCwds:
    """The directories a string's conditions and failures may leave the shell in.

    A walk over the groups follows one path, where each one runs and succeeds.
    This keeps the ``(cwd, unknown)`` states of every path, split by the status
    each command returns: `&&` goes on from the states where the list succeeded,
    `||` and `else` from those where it failed, and `exit` leaves none (Q466).
    ``events`` is what `split_groups` records, and ``moves`` holds four
    things per group: a function from a state to the one its words leave, and
    what `apply_cd` takes, each None where it does not apply.
    The third is the command it ran, behind its wrappers and with the names the
    hook knows filled in, or None; it opens with '' behind a program of its own.
    The last is what `called_functions` returns. A function's body starts where
    it is defined or at any call to it (Q465).
    `follow` returns the states each group may start in, then those the string
    may end in. A state is dropped only where bash cannot be in it, so a status
    counts as known only for the few commands `ran` names. `set -e` ends no
    path: Claude Code runs the string in an `eval` ahead of `&&`, where bash
    ignores it.
    """

    def __init__(self, events, groups, scopes, moves):
        self.events, self.moves = events, moves
        self.groups, self.scopes = groups, scopes

    def follow(self, cwd, unknown):
        if not any(fun or cd or any(calls.values())
                   for fun, cd, _, calls in self.moves):
            return [{(cached_realpath(cwd), unknown)}] * (len(self.groups) + 1)
        # A loop whose next pass may start somewhere the first did not is
        # followed again from an unknown cwd, which can do the same to one in
        # it. A call found somewhere new has its function's body followed again
        # too. Past a few rounds every loop and body is taken as unknown.
        lost, self.called, self.left = set(), {}, {}
        self.leads = [g[:len(g) - len(strip_env_prefix(strip_sh_keywords(g)))]
                      for g, *_ in self.groups]
        for _ in range(ROUNDS):
            was = [{f: set(at) for f, at in d.items()}
                   for d in (self.called, self.left)]
            starts, drifted = self.once(cwd, unknown, lost)
            if drifted <= lost and was == [self.called, self.left]:
                return starts
            lost |= drifted
        for d in self.called, self.left:
            d.update(dict.fromkeys(self.called, {(cwd, True)}))
        return self.once(cwd, unknown, None)[0]

    def once(self, cwd, unknown, lost):
        self.body, self.trapped = None, set()
        self.frames, self.closed, self.last = [], None, None
        self.named, self.testing, self.went = {}, False, set()
        self.lost, self.drifted = lost, set()
        self.skip_ok = self.skip_err = frozenset()
        self.start({(cached_realpath(cwd), unknown)})
        starts, at = [], 0
        for k in range(len(self.groups) + 1):
            while at < len(self.events) and self.events[at][0] <= k:
                self.event(*self.events[at])
                at += 1
            starts.append(self.ok | self.err)
            if k < len(self.groups):
                self.ran(k, *self.moves[k])
        # An `exit` may run a trap wherever the shell is.
        for f in self.trapped:
            self.called[f].update(self.went)
        return starts, self.drifted

    def start(self, states):
        """Begin a command in ``states``, with none run yet."""
        if len(states) > MAX_CWDS:
            states = {(min(states)[0], True)}
        self.ok = self.err = frozenset(states)
        self.went |= self.ok
        self.idle = True

    def end_list(self):
        """Join the paths of the open list, those that left it early included."""
        if self.idle:
            return
        self.last = self.ok | self.skip_ok, self.err | self.skip_err
        self.skip_ok = self.skip_err = frozenset()
        self.start(self.last[0] | self.last[1])

    def open(self, word, k):
        enter = caller = self.ok | self.err
        body, self.body = self.body, None
        if body is not None:
            enter = enter.union(*(self.called.get(f, ()) for f in (body, None)))
        self.frames.append({
            'word': word, 'enter': enter, 'caller': caller, 'body': body,
            'first': k, 'out': set(),
            'again': set(), 'skip': (self.skip_ok, self.skip_err),
            # The states that pass over the branch being read.
            'over': enter if word in ('for', 'case') else set()})
        self.skip_ok = self.skip_err = frozenset()
        if COMPOUND_CLOSERS.get(word) == 'done' and (
                self.lost is None or k in self.lost):
            enter |= {(cwd, True) for cwd, _ in enter}
        self.start(enter)

    def close(self, states):
        self.closed = self.frames.pop()
        self.skip_ok, self.skip_err = self.closed['skip']
        self.start(states)
        self.idle = False

    def event(self, k, word):
        if word in ('&&', '||'):
            ok, err = self.ok | self.skip_ok, self.err | self.skip_err
            self.skip_ok, self.skip_err = (frozenset(), err) if word == '&&' \
                else (ok, frozenset())
            self.start(ok if word == '&&' else err)
            return
        if word in PIPE_OPS:
            self.ok = self.err = self.ok | self.err
            return
        if word == 'subshell':                    # the compound just closed
            self.start(self.closed['enter'])
            self.idle = False
            return
        if isinstance(word, tuple):
            self.body, = word
            return
        if word in COMPOUND_CLOSERS or word == '(':
            self.open(word, k)
            return
        self.end_list()
        if word in (';', '\n', '&') or not self.frames:
            return
        top, here = self.frames[-1], self.ok | self.err
        if word == ')':
            if top['body'] is not None:
                self.left.setdefault(top['body'], set()).update(
                    here, top['out'], top['again'], top['over'])
            self.close(top['caller'])
        elif word == '}':
            self.close(here)
        elif word in ('then', 'do') and self.last and top['word'] != 'for':
            # A brace body's own `{` stands in for a `for` loop's `do`.
            ok, err = self.last[::-1] if top['word'] == 'until' else self.last
            top['over'] = err
            self.start(ok)
        elif word in ('else', 'elif'):
            top['out'] |= here
            self.start(top['over'])
            top['over'] = set()
        elif word == 'clause':
            self.start(top['enter'] | top['again'])
            top['again'] = set()
        elif word == 'default':
            top['over'] = set()
        elif word in (';;', ';&'):
            top['out'] |= here
            if word == ';&':                      # or `;;&`, which may match no more
                top['again'] |= here
            self.start(set())
        elif word == 'done':
            if not here | top['again'] <= top['enter']:
                self.drifted.add(top['first'])
            self.close(here | top['again'] | top['out'] | top['over'])
        elif word in ('fi', 'esac'):
            self.close(here | top['out'] | top['over'])

    def ran(self, k, fun, cd, argv, calls):
        """Take group ``k``'s move, as in ``moves``."""
        g, redir = self.groups[k][:2]
        (shells, own), states = self.scopes[k], self.ok | self.err
        for f, moved in calls.items():
            self.called.setdefault(f, set()).update(
                {(cwd, True) for cwd, _ in states} if moved else states)
        name, words = (argv or [''])[0], (argv or [''])[1:]
        if name == 'trap':
            self.trapped.update(calls)
        lead = self.leads[k]
        testing = self.testing or '[[' in lead
        self.testing = testing and ']]' not in g
        if len(lead) == len(g) and not redir \
                and all(is_reserved_word(t) for t in g):
            return                                # only a `then` or a `}`
        if fun is untracked and name in calls:    # or the call never ran
            states = states | self.left.setdefault(name, set())
        elif fun is not None:
            states = {fun(*st) for st in states}
        sure = all(t.startswith('/dev/') for t in redir)
        loops = [f for f in self.frames
                 if COMPOUND_CLOSERS.get(f['word']) == 'done'
                 and self.scopes[f['first']][0] == shells]
        ok = err = states
        if own is None:
            ok = err = {(cwd, True) for cwd, _ in states}
        elif not own or testing:
            pass
        elif cd is not None:
            to = {st: apply_cd(*cd, *st) for st in states}
            ok = to.values()
            sure = sure and len([w for w in words if w[:1] != '-']) < 2
            err = {st for st, (cwd, unknown) in to.items()
                   if not sure or unknown or not self.there(st[0], cd[1], cwd)}
        elif not sure:
            pass
        # `exec {fd}>f` and `exec $EMPTY` run nothing.
        elif name == 'exit' or g[len(lead):][:1] == ['exec'] \
                and g[len(lead) + 1:] and g[len(lead) + 1][:1] not in '-{$':
            ok = err = ()
        elif always_succeeds(self.groups[k]) or name in ('true', ':'):
            err = ()
        elif name == 'false':
            ok = ()
        elif name == 'return' and any(isinstance(sh, tuple) for sh in shells):
            for frame in self.frames[::-1]:
                if frame['body'] is not None:
                    frame['out'].update(states)
                    break
            ok = err = ()
        elif name in ('break', 'continue') and loops:
            for loop in loops if words else loops[-1:]:
                loop['out' if name == 'break' else 'again'] |= states
            ok = err = ()
        if '!' in lead:
            if '{' in lead:                       # it may negate the whole group
                ok = err = {*ok, *err}
            elif lead.count('!') % 2:
                ok, err = err, ok
        self.start(ok)
        good = self.ok
        self.start(err)
        self.ok, self.idle = good, False
        prog = os.path.basename(name or ''.join(words[:1]))
        if not testing and prog not in READING_CMDS:
            for cwd in {cwd for cwd, _ in states}:
                self.name(prog, words or g, cwd)

    def name(self, cmd, words, cwd):
        """Record what ``cmd``, run in ``cwd``, may have made or removed of the
        paths it names. One it makes may bring the directories above it, though
        not ``cwd``, which may be where a `cd` that failed would have gone."""
        paths = [os.path.normpath(os.path.join(cwd, w)) for w in words]
        gone = paths if cmd in ('rm', 'rmdir') else paths[:-1] \
            if cmd == 'mv' else ()
        for p in gone:
            self.named = {q: made for q, made in self.named.items()
                          if not q.startswith(p + os.sep)}
            self.named[p] = False
        for p in paths:
            for q in () if p in gone else self.above(p):
                if q == cwd or self.named.get(q):
                    break
                self.named[q] = True

    @staticmethod
    def above(path):
        """``path`` and each directory it is in."""
        yield path
        while os.path.dirname(path) != path:
            path = os.path.dirname(path)
            yield path

    def there(self, cwd, arg, to):
        """Whether a `cd` from ``cwd`` to ``arg`` finds a directory, ``to``."""
        path = os.path.normpath(os.path.join(cwd, arg or '.'))
        if self.named.get(path):
            return True
        return not any(self.named.get(q) is False for q in self.above(path)) \
            and os.path.isdir(to)


class ListOperands:
    """Finds the operands of the `&&` and `||` lists as `split_groups` reads.

    ``out`` receives ``(first, last, op, list)`` per operand after the first of
    a list: its group indexes, the operator ahead of it and a number for the
    list, inner operands before the ones they sit in (Q445).
    """

    def __init__(self, out):
        self.out, self.open, self.lists = out, {}, 0

    def separator(self, t, depth, k):
        """Read separator ``t`` after ``k`` groups. ``depth`` counts the
        compounds and subshells around it, which a list never crosses."""
        for d in sorted(self.open, reverse=True):
            first, op, number = self.open[d]
            # A newline straight after the operator continues the list.
            if d < depth or d == depth and (k == first or t not in (
                    '&&', '||', ';', '\n', '&', ')')):
                break
            self.out.append((first, k - 1, op, number))
            del self.open[d]
            if d == depth and t in ('&&', '||'):
                self.open[d] = (k, t, number)
        if t in ('&&', '||') and depth not in self.open:
            self.lists += 1
            self.open[depth] = (k, t, self.lists)


def split_groups(tokens, scopes=None, herestrings=None, lastpipe=False,
                 loops=None, operands=None, events=None):
    """Split a token list into `(cmd_tokens, redir_targets, persists, pipe,
    heredocs)` groups.

    A redirect target is collected into the group it textually appears in, so
    it later resolves against THAT group's cwd rather than the chain's original
    cwd — this is what lets `cd /tmp && cat /dev/null > evil` flag `/tmp/evil`
    (Q16). `persists` is True only when a variable assignment in the group
    survives into later commands of the same string: at paren depth 0 (not a
    subshell — `(f=x); cat $f` doesn't set f), not a pipeline segment (each side
    of `|` runs in a subshell), and not backgrounded (`f=x & …` assigns in the
    background copy only). `pipe` numbers the pipeline the group belongs to,
    which is what tells a `grep` filtering `ps` output apart from a `grep`
    reading ordinary files. `heredocs` holds the word after each `<<` in the
    group, whose body bash expands with this group's cwd in force (Q169). After
    a shift in arithmetic it is an operand and has no body.

    ``scopes``, when given, receives one ``(shells, own)`` pair per group (Q173).
    ``shells`` numbers each `(` the group sits inside, outermost first, so two
    sibling subshells at the same depth still read as different shells; a
    bare `$(` reaches here as `$(` then `(`, so a substitution counts too.
    ``own`` is False for a pipeline segment or a backgrounded command, which
    bash runs in a subshell of its own.

    A `{ … }` group, loop, `if` or `case` piped or backgrounded as a whole is a
    subshell too, so its groups get a scope numbered like a `(` (Q272). Where it
    is a later pipeline stage the opener says so, and its first group is no
    stage of its own; where it is an earlier stage or backgrounded, only the
    separator after its closer says so, and the scope is added to its groups
    then.

    `shopt -s lastpipe` runs a pipeline's last stage in the current shell, so
    while it may be on -- from ``lastpipe``, which an enclosing string passes
    down, or from a `shopt` earlier in this one -- that stage's ``own`` is None
    rather than False, and the caller leaves the cwd unknown after it (Q272).
    A `shopt -u lastpipe` turns it off only where it runs unconditionally: at
    the top level, outside any compound, and not behind `&&` or `||`.

    A `case` pattern is no command and its parens are no subshell (Q273): the
    `)` ending `x)` has no `(` of its own, and read as one it closed the
    subshell around the `case`, so a later `cd` in that subshell escaped it.
    Pattern words are dropped, and a pattern's `(` and `|` are skipped.

    A function body is a scope too, numbered by an ``(n, name)`` pair rather
    than an int (Q265). Defining a function runs none of its body, so a `cd` in
    it must not move what follows the definition; it does move the rest of the
    body, which is what the body's own scope gives. The header -- `f ()` or
    `function f` -- is consumed rather than kept as a group, since it runs
    nothing either. `cd_functions` reads these scopes to find the calls that
    move the cwd.

    ``herestrings``, when given, receives one list per group of the `<<<`
    operands written in it (Q177). An operand is string content, not a path, so
    it joins neither list above -- but a substitution inside one runs with the
    group's cwd, and placing it needs the word. A caller asking for them also
    gets a group for a bare `<<<"$(…)"` with no command word, which bash still
    expands.

    ``loops``, when given, receives a ``(first, last, do)`` triple of group
    indexes per `for`, `select`, `while` or `until`, from its header to its
    `done`, or to the `}` of a `for` or `select` written with a brace body.
    ``do`` is the group a `while` or `until` condition ends before, None where
    the `do` was not found, and ``first`` for the other two, which have none.

    ``operands``, when given, receives what `ListOperands` finds.

    ``events``, when given, receives ``(group, word)`` for each separator and
    reserved word that decides which group runs next, ahead of the group it
    comes before. A function's body has ``(name,)`` ahead of the word opening it. `;;` and `;&` end a clause, ``'clause'`` starts one and
    ``'default'`` says it takes every word; a compound that is a shell of its
    own closes with `)`, or with ``'subshell'`` once the separator says so.
    """
    lists = ListOperands([] if operands is None else operands)

    def note(word):
        if events is not None:
            events.append((len(groups), word))
    groups, cur, cur_redir, i = [], [], [], 0
    paren, prev_sep, pipe, delims = 0, '', 0, []
    shells, opened, cur_hs = [], 0, []
    # One `[closer, scope, first_group, depth, part]` per compound command
    # still open, where the closer of a `( … )` body is the shell number of its
    # paren and `scope` is the shell the compound opened, if any. `part` is
    # where a `case` stands: 0 before its word, 1 before `in`, 2 in a pattern
    # and 3 in a clause (Q273); `pdepth` counts the parens a pattern opened
    # itself, and `pstarted` whether one has a word yet. `fn` names a
    # function whose header has been read and whose body has not opened yet.
    # `lead` is the separator `own` judges the group by, which a compound
    # opening the group takes over (Q272); `closed` holds the first group and
    # depth of the compound closed last in this group, whose subshell the next
    # separator decides.
    frames, fn, cmd_pos, lead, closed = [], None, True, '', None
    last_close = False
    pdepth, pstarted = 0, False
    # A `for` or `select` frame with no `do` yet, and each `{` frame that
    # opened in place of one, paired with the loop frame its `}` also closes.
    headers, brace_bodies = [], []
    # Whether each open `(` holds words, as an array's does, and no command.
    data = []
    while i < len(tokens):
        t = word = tokens[i]
        top = frames[-1] if frames and frames[-1][0] == 'esac' else None
        if top is not None and top[4] == 2:
            # A `case` pattern runs nothing, and its parens and `|` are pattern
            # syntax: the `)` with no `(` of its own ends it, not a subshell.
            if is_operator(t, {')'}) and not pdepth:
                top[4], t = 3, '\n'               # ends the group as a newline
                word = 'clause'
            elif is_operator(t, {'('}):
                pdepth += pstarted
                pstarted = True
                i += 1; continue
            elif is_operator(t, {')'}):
                pdepth -= 1
                i += 1; continue
            elif is_operator(t, {'|', '\n'}):
                i += 1; continue
            elif t == 'esac' and not pstarted and is_reserved_word(t):
                cmd_pos = True
            else:
                if t == '*' and getattr(t, 'quoted_from', None) is None \
                        and tokens[i + 1:i + 2] == [')'] \
                        and (not pstarted or is_operator(tokens[i - 1], {'|'})):
                    note('default')
                pstarted = True
                i += 1; continue
        elif top is not None and top[4] < 2 \
                and not is_operator(t, SEPARATORS | REDIR | DUP):
            if top[4] == 0 or (t == 'in' and is_reserved_word(t)):
                top[4] += 1
            pdepth, pstarted = 0, False
        if (t == '(' and tokens[i + 1:i + 2] == [')']
                and len(strip_sh_keywords(cur)) == 1
                # Behind a keyword, a new `cd` still loses the directory.
                and (len(cur) == 1 or cur[-1] not in ('cd', 'pushd', 'popd'))
                and not (cur_redir or cur_hs)
                and not re.search(r'[=$`(]', cur[-1])):
            fn = cur.pop()                        # `f ()` heads a definition
            i += 2; cmd_pos = True; continue
        if is_operator(t, SEPARATORS):
            if cur or cur_redir or cur_hs or delims:
                persists = (paren == 0 and prev_sep != '|'
                            and t in (';', '\n', '&&', '||'))
                groups.append((cur, cur_redir, persists, pipe, delims))
                if scopes is not None:
                    scopes.append((tuple(shells),
                                   stage_own(lead, t, last_close, lastpipe)))
                if herestrings is not None:
                    herestrings.append(cur_hs)
                setting = lastpipe_setting(cur)
                if setting or setting is False and not (frames or shells) \
                        and prev_sep not in ('&&', '||') \
                        and t not in ('&&', '||', '&') + PIPE_OPS:
                    lastpipe = setting
                cur, cur_redir, delims, cur_hs = [], [], [], []
            lists.separator(t, len(frames) + len(shells), len(groups))
            last_close = False
            if closed and scopes is not None and t in PIPE_OPS + ('&',):
                # A compound piped or backgrounded as a whole runs in a
                # subshell, which only the separator after its closer says.
                first, depth = closed
                opened += 1
                for k in range(first, len(scopes)):
                    sh, ow = scopes[k]
                    scopes[k] = (sh[:depth] + (opened,) + sh[depth:], ow)
                note('subshell')
            closed = None
            if t == '(' and fn is not None:
                note((fn,))
            note(word)
            if t == '(':
                data.append(fn is None and i > 0 and tokens[i - 1].endswith(_DATA_PARENS)
                            and not (tokens[i - 1] == '!' and cmd_pos))
                if fn is not None:                # `f () ( … )`
                    opened += 1
                    shells.append((opened, fn))
                    frames.append([opened + 1, shells[-1], None, None, None])
                    fn = None
                paren += 1
                opened += 1
                shells.append(opened)
            elif t == ')':
                del data[-1:]
                paren = max(0, paren - 1)
                if shells:
                    if frames and frames[-1][0] == shells[-1]:
                        shells.pop()
                        frames.pop()
                    shells.pop()
            if t != '|':
                pipe += 1
            prev_sep, lead, cmd_pos = t, t, not (data and data[-1])
            if top is not None and top[4] == 3 and t == ';' \
                    and tokens[i + 1:i + 2] in ([';'], ['&']):
                # `;;`, `;&` or `;;&` ends a clause; a pattern comes next.
                i += 1
                while i + 1 < len(tokens) and tokens[i + 1] in (';', '&') \
                        and is_operator(tokens[i + 1], SEPARATORS):
                    i += 1
                top[4], pdepth, pstarted = 2, 0, False
                note(';&' if tokens[i] == '&' else ';;')
            i += 1; continue
        if closed and is_reserved_word(t) and is_reserved_word(tokens[i - 1]):
            # `} then cd x | y` pipes the `cd`. Anything else bash takes after
            # a closer is a redirect, `<>` and `{fd}>` included, and it takes
            # no reserved word after one: `<> then` names a file.
            closed = None
        if cmd_pos and (is_reserved_word(t) or t in ('for', 'select')
                        and getattr(t, 'quoted_from', None) is None):
            if t == 'function' and i + 1 < len(tokens):
                fn = tokens[i + 1]                # `function f [()]`
                i += 4 if tokens[i + 2:i + 4] == ['(', ')'] else 2
                continue
            if t in COMPOUND_CLOSERS:
                if fn is not None:
                    note((fn,))
                note('for' if t == 'select' else t)
                # A loop whose `do` was read as a word is in `headers` for good.
                body_of = headers.pop() if t == '{' and headers and frames \
                    and headers[-1] is frames[-1] else None
                frames.append([COMPOUND_CLOSERS[t], None, len(groups),
                               len(shells), 0])
                if t in ('while', 'until'):
                    frames[-1][4] = None          # its `do`, not read yet
                elif t in ('for', 'select'):
                    frames[-1][4] = len(groups)
                    headers.append(frames[-1])
                elif body_of is not None:
                    brace_bodies.append((frames[-1], body_of))
                if fn is not None:
                    opened += 1
                    shells.append((opened, fn))
                    frames[-1][1] = shells[-1]
                elif lead in PIPE_OPS:
                    # A later pipeline stage: the compound is the subshell,
                    # and the group it opens is no stage of its own.
                    opened += 1
                    shells.append(opened)
                    frames[-1][1] = opened
                lead = ''
            elif frames and frames[-1][0] == t:
                ends = [frames.pop()]
                if brace_bodies and brace_bodies[-1][0] is ends[0]:
                    ends.append(frames.pop())     # the loop under its `{ … }`
                    brace_bodies.pop()
                if loops is not None and ends[-1][0] == 'done':
                    loops.append((ends[-1][2], len(groups), ends[-1][4]))
                for closer, scope, *_ in ends:
                    note(')' if scope in shells else closer)
                    if scope in shells:
                        del shells[shells.index(scope):]
                        last_close = last_close or isinstance(scope, int)
                # Only the outermost of the compounds a group closes can be
                # piped or backgrounded, and it takes the others with it.
                _, scope, first, depth, _ = ends[-1]
                closed = (first, depth) if scope is None else None
            elif t in ('then', 'else', 'elif'):
                note(t)
            elif t == 'do' and frames and frames[-1][0] == 'done':
                note(t)
                if headers and headers[-1] is frames[-1]:
                    headers.pop()
                elif frames[-1][4] is None:
                    frames[-1][4] = len(groups)
            fn = None
            cmd_pos = t in LEADING_WORDS
        elif not is_operator(t, REDIR) and not is_operator(t, DUP):
            # `time` takes `-p` and `--` of its own, and a command after them.
            fn, cmd_pos = None, cmd_pos and t in ('-p', '--') \
                and not strip_sh_keywords(cur + [t])
        if is_operator(t, REDIR) or is_operator(t, DUP):
            # An fd number written immediately before a redirect/dup operator
            # (`2>file`, `2>&1`) tokenizes as a bare digit token glued to the
            # operator. shlex drops the adjacency, so it lands as the previous
            # `cur` token; pop it so it doesn't leak as a positional file arg.
            # (A literal file *named* `2` right before a redirect is
            # indistinguishable post-tokenization — see Limitations.)
            if cur and cur[-1].isdigit():
                cur.pop()
            if t in DUP:
                # `2>&1`, `2>&-`, `<&3`: the target is a bare fd number or `-`
                # (a duplication/close target, not a path) — skip it. But
                # `>&file` (target isn't a bare fd) redirects to a file, so
                # treat that target like any other redirect target.
                if i + 1 < len(tokens):
                    nxt = tokens[i+1]
                    if not nxt.isdigit() and nxt != '-':
                        cur_redir.append(nxt)
                    i += 2; continue
                i += 1; continue
            if i + 1 < len(tokens):
                # `<(` and `>(` open a subshell, as `$(` does, so a `cd` in the
                # body stays in it (Q282). The `(` is no redirect target.
                if t in ('<', '>') and is_operator(tokens[i+1], {'('}):
                    i += 1; continue
                # `<<TAG` heredoc delimiter and `<<<STR` here-string content
                # are not file paths — skip without recording a redirect target.
                if t in ('<<', '<<<'):
                    if t == '<<':
                        delims.append(tokens[i+1])
                    elif herestrings is not None:
                        cur_hs.append(tokens[i+1])
                    i += 2; continue
                cur_redir.append(tokens[i+1]); i += 2; continue
            i += 1; continue
        cur.append(t); i += 1
    if cur or cur_redir or cur_hs or delims:
        groups.append((cur, cur_redir, paren == 0 and prev_sep != '|', pipe,
                       delims))
        if scopes is not None:
            scopes.append((tuple(shells),
                           stage_own(lead, None, last_close, lastpipe)))
        if herestrings is not None:
            herestrings.append(cur_hs)
    lists.separator(';', 0, len(groups))
    return groups


def always_succeeds(group):
    """Whether a group only assigns, from values that run no substitution. Bash
    then returns 0, so an `&&` after it always goes on. A redirect can fail, and
    under `pipefail` so can an earlier pipeline stage."""
    g, redir, persists = group[:3]
    return bool(g) and persists and not redir \
        and all(is_assignment(t) for t in g) \
        and not any(re.search(r'`|\$[({]', t) for t in g)


def untracked(cwd, _unknown):
    """The state a command leaves when it moves the cwd nobody can say where."""
    return cwd, True


def enter_shell(saved, shells, cwd, unknown):
    """The cwd a group starts in, given the subshells it sits inside (Q173).

    ``saved`` is the caller's stack of ``(shell, cwd, unknown)``, one per
    subshell entered and not yet left, holding the cwd in force when it was
    entered. Leaving a subshell restores that cwd, because a `cd` bash ran
    inside one never reached the shell outside it. Entering one records the
    current cwd for that restore. Returns the ``(cwd, unknown)`` to use.
    """
    k = 0
    while k < len(saved) and k < len(shells) and saved[k][0] == shells[k]:
        k += 1
    if k < len(saved):
        cwd, unknown = saved[k][1], saved[k][2]
        del saved[k:]
    for sh in shells[k:]:
        saved.append((sh, cwd, unknown))
    return cwd, unknown


def analyze_command(cmd, ctx, base_cwd, depth=0, suppressed=None):
    """Analyze one command string against the workspace boundary.

    Returns ``(offenders, guarded)``: the list of ``check_file`` offender tuples
    and whether any guarded command was seen (so the caller can emit ``allow``
    for a guarded-but-clean command). ``base_cwd`` is the cwd file arguments
    resolve against (the tool's cwd at top level).

    This is the public entry point; :func:`_analyze_command` does the work and
    additionally reports what the string said about process signalling. Two
    things happen with that here, both of them once for the whole string:

    * ``guarded`` is cleared when anything in the string signals a process, or
      hides one behind a shell ``-c`` body. A clean guarded command must never
      speak for either — ``allow`` speaks for the WHOLE string and
      short-circuits the user's own permission settings, so ``grep x f | xargs
      kill`` and ``grep x f && sh -c '…'`` defer instead. An out-parameter
      list passed as ``suppressed`` collects what did the clearing, so a caller
      can tell that defer from the one meaning "nothing here to catch" — the
      two are identical at the emit site, and only the first is a verdict the
      hook withheld. Extended additively: a caller passing nothing is
      unaffected. (Q74)
    * A launderable kill whose pid-source patterns ALL fail the workspace anchor
      test becomes one ``'kill'`` offender, the same category and message
      ``pkill`` produces. "Any pattern anchors ⇒ no offender" mirrors the
      ``pkill`` rule, and is what keeps the bare-word pattern of a
      ``grep -v grep`` stage from denying an otherwise anchored pipeline.
    """
    cached_realpath.cache_clear()
    scripts = ScriptWrites()
    offenders, guarded, kf = _analyze_command(cmd, ctx, base_cwd, depth,
                                              scripts=scripts)
    if not kf.signal and scripts.authored():
        kf = kf._replace(signal=INTERPRETER_SIGNAL)
    # A shell word alone carries the interpreter's signal, so a readable body
    # would stand in for both halves.
    if suppressed is not None and kf.signal and (
            guarded or kf.guarded and kf.signal != INTERPRETER_SIGNAL):
        suppressed.append(kf.signal)
    if kf.launder and kf.patterns and not any(a for _, a in kf.patterns):
        texts = list(dict.fromkeys(t for t, _ in kf.patterns))
        named = [t for t in texts if t != UNREADABLE_PATTERN]
        offenders.append((kf.launder, 'kill', {
            'cmd': kf.launder, 'root': ctx.proj,
            'pattern': ', '.join(named or texts)}))
    return offenders, guarded and not kf.signal


def _analyze_command(cmd, ctx, base_cwd, depth=0, in_subst=False, scripts=None,
                     budget=(), **seeds):
    """Analyze one command string; returns ``(offenders, guarded, KillFacts)``.

    An operand of `&&` or `||` may not run, so a value it assigns may not be the
    one a later command reads. The string is analyzed once per way its lists can
    go, as far as ``budget`` allows, and every reading's offenders are kept
    (Q445). Where that runs out, one more reading forgets every name an operand
    changed; ``budget`` is None in it and in the bodies it holds. The first takes
    every operand to have run, and it alone answers ``guarded``: another's `cat`
    must not earn an ``allow`` for `C=cat; which bat && C=bat; $C f`, which may
    run a program nothing here judged. See `_analyze_reading` for the rest.

    A `cd` may not run either, or may fail, so a reading is taken again from
    each other directory a group may start in (Q466). There are as many as the
    group with the most has, since each goes over every group at once. Where
    ``budget`` does not cover them, one stands in for them all: the cwd is
    unknown in every group that has another.
    """
    cmd = readable_lines(cmd)
    if scripts is None:
        scripts = ScriptWrites()
    if budget == ():
        budget = [min(MAX_LIST_READINGS, MAX_LIST_TEXT // (len(cmd) + 1))]
    outside, guarded, facts = [], None, []
    todo, spent = [None if budget is None else []], budget is None
    while todo:
        fixed = todo.pop()
        reading = ListReading(fixed, None if fixed is None else budget)
        found, was_guarded, kf = _analyze_reading(
            cmd, ctx, base_cwd, depth, in_subst, scripts=scripts,
            reading=reading, cwds=(cwds := []), **seeds)
        outside += [o for o in found if o not in outside]
        guarded = was_guarded if guarded is None else guarded
        facts.append(kf)
        more = max(map(len, cwds), default=1) - 1
        if more and not spend(reading.budget, more):
            cwds = [[st[0], (st[0][0], True)] if len(st) > 1 else st
                    for st in cwds]
            more = 1
        for place in range(1, more + 1):
            found, _, kf = _analyze_reading(
                cmd, ctx, base_cwd, depth, in_subst, scripts=scripts,
                reading=reading.again(), cwds=cwds, place=place, **seeds)
            outside += [o for o in found if o not in outside]
            facts.append(kf)
        todo += [reading.taken[:i] + [False]
                 for i in range(len(fixed or ()), len(reading.taken))]
        if reading.spent and not spent:
            spent = True
            todo.insert(0, None)
    signal = launder = None
    for kf in facts:
        signal = merge_nested_signal(signal, kf.signal)
        launder = launder or kf.launder
    # One anchored pattern clears a kill, so a reading with none keeps its own.
    bare = [kf for kf in facts
            if kf.patterns and not any(a for _, a in kf.patterns)]
    return outside, guarded, KillFacts(
        signal, launder, [p for kf in bare or facts for p in kf.patterns],
        facts[0].guarded)


def _analyze_reading(cmd, ctx, base_cwd, depth, in_subst, seed_vars=None,
                     seed_loops=None, base_cwd_unknown=False, seed_funcs=(),
                     seed_lastpipe=False, seed_unsure=(), scripts=None,
                     reading=None, cwds=None, place=0):
    """`_analyze_command` for one reading of the string's lists.

    Command-substitution bodies (``"$(…)"`` and backtick ``` `…` ```, plus the
    bare ``$(…)`` the group loop also splits out) and shell ``-c`` bodies are
    recursively analyzed and their offenders folded in — but their ``guarded``
    flag is DISCARDED, so a clean guarded command inside one never flips a
    deferring outer command into an ``allow``. Both recursions are strictly
    friction-adding.

    Their KillFacts DO fold in, because the two halves of a laundered kill can
    sit on opposite sides of the recursion: in ``kill "$(pgrep -f ginkgo)"`` the
    quoting hides the source from the outer tokenizer, and neither half is an
    offender on its own.

    ``in_subst`` says the string being analyzed is a command-substitution body,
    whose output the enclosing command consumes by definition. Only that gives a
    bare ``ps`` its provenance; a shell ``-c`` body inherits the flag rather than
    setting it, since running a command string is not piping its output anywhere.

    ``seed_vars`` pre-loads the literal-variable map, so a ``$f`` a substitution
    body inherits from the enclosing string resolves there too (Q66). Only the
    substitution recursion passes it, and only the string-wide stable names
    (see ``track_stable``); a shell ``-c`` body instead carries whatever
    ``substitute_vars`` already put in its token, at its own position.

    ``seed_loops`` does the same for loop bindings, and for the same reason: a
    substitution inherits the loop variable it sits inside, so without it
    ``for f in docs/*.md; do echo "$(wc -l < "$f")"; done`` blocks on an ``$f``
    the enclosing string had already resolved — while the same command without
    the ``$( )`` allows. See ``stable_loops`` for what qualifies.

    ``base_cwd_unknown`` says ``base_cwd`` is a guess rather than the directory
    the string will run in, which happens when an untrackable `cd` precedes the
    substitution this body came from. Every relative operand then resolves as
    ``untracked`` — the same answer the enclosing string already gives one
    written outside a substitution (Q169).

    ``seed_funcs`` names the functions whose call moves the cwd, which a
    substitution inherits from the string that defined them (Q265), and
    ``seed_lastpipe`` says the enclosing string may have turned `lastpipe` on,
    which a substitution inherits too (Q272).

    ``scripts`` is the :class:`ScriptWrites` every recursion shares, so a write
    inside a body still counts against a script the outer string runs.
    ``seed_unsure`` names what the enclosing string may have set to a value the
    hook cannot read, and ``reading`` says which list operands ran.

    ``cwds`` lists the states each group may start in, the one this loop reaches
    by itself first (Q466). An empty list is filled in; a full one comes with
    the ``place`` in it to judge each group from, or the first where a group
    has none there.
    """
    proj, cwd = ctx.proj, base_cwd
    # Alias for readability at the two use sites far below; the group loop's own
    # nesting counter is `paren` so that neither can shadow the other (Q63).
    subst_depth = depth
    if not cmd.strip():
        return [], False, KillFacts(None, None, [])

    cmd = shell_stdin_as_c(cmd)
    stripped = strip_heredoc_bodies(cmd)
    masked = mask_funsubs(stripped)
    # The bodies come from a string that kept their heredocs, which the full
    # strip above leaves half-armed (Q357); the two scans pair one to one.
    whole = mask_funsubs(strip_heredoc_bodies(cmd, own_level_only=True))
    if masked is None or whole is None or len(whole[1]) != len(masked[1]):
        masked, base_cwd_unknown = (stripped, []), True
    stripped, fun_bodies = masked[0], whole[1] if masked[1] else []
    tokens = tokenize_command(stripped, heredocs=False)
    if tokens is None:
        return [], False, KillFacts(None, None, [])   # unbalanced quotes -> defer

    def funsubs_in(toks):
        return [fun_bodies[int(m.group(1))] for t in toks if fun_bodies
                for m in FUNSUB_MARK_RE.finditer(t)
                if int(m.group(1)) < len(fun_bodies)]

    scopes, loops, operands, events, herestrings = [], [], [], [], []
    groups = split_groups(resume_interrupted_commands(tokens), scopes,
                          herestrings=herestrings,
                          lastpipe=seed_lastpipe, loops=loops,
                          operands=operands, events=events)
    loop_bodies = {}
    for first, last, _do in loops:
        loop_bodies.setdefault(first, []).append(groups[first:last + 1])
    # Whether `lastpipe` may be on anywhere in the string, for the bodies it
    # runs; a superset, since a body's position is not tracked here.
    lastpipe = seed_lastpipe or any(lastpipe_setting(g) for g, *_ in groups)

    def moves(g):
        return any(funsub_moves(b, seed_funcs, seed_lastpipe)
                   for b in funsubs_in(g))
    cd_funcs = cd_functions(groups, scopes, seed_funcs, moves=moves,
                            lastpipe=lastpipe)

    def is_outside(rp):
        return path_is_outside(rp, proj)

    def resolve_token(f, group_cwd, group_cwd_unknown, entry=False):
        """Resolve a file token. Returns one of:
          ('skip', None)         — '-', flag, or allowlisted device
          ('expand', None)       — runtime-expanded (`~`/`$`); shlex can't
                                   resolve it, so secure-by-default outside.
                                   Distinct from 'untracked' so the decision
                                   reason can tailor the fix (the path may in
                                   fact land inside the root).
          ('untracked', None)    — relative path with an unknown cwd (after a
                                   `cd` we couldn't follow); secure-by-default
                                   outside.
          ('path', abspath)      — caller compares against the workspace and
                                   the staged-outside set
        Both 'expand' and 'untracked' block like a resolved outside path, but
        as a `deny` carrying the literal rewrite rather than an `ask` (see
        UNPARSED_CATS) — the hook failed to read them, and a human at a prompt
        can't expand them either. They differ from each other only in the
        advice the reason string surfaces.

        `entry=True` marks an operand that names a directory entry rather than
        the contents of what it points at (see ENTRY_OPERANDS), and resolves it
        with :func:`entry_realpath` so its final component isn't followed.
        """
        realpath = entry_realpath if entry else cached_realpath
        if not f or f == '-' or f.startswith('-'):
            return ('skip', None)
        if is_allowed_device(f):
            return ('skip', None)
        # Bash expands `~`/`~/…` to the home dir deterministically — resolve it
        # here so an in-workspace home path isn't needlessly flagged.
        # `~user`/`~+`/`~-`, an unresolvable home, and any `$VAR`/`$(...)` stay
        # 'expand' (unresolvable).
        # A `$` bash keeps literal (trailing, or before e.g. `.`/`/` — see
        # EXPANSION_RE) is part of the filename and falls through to realpath.
        f = expand_tilde(f)
        # A leading whitelisted pure substitution (`$(git rev-parse
        # --show-toplevel)/…`, `$(pwd)/…`) is the same deterministic value bash
        # computes, so resolve it against the tracked cwd and let the remainder
        # classify normally (issue 84). Gated on a known cwd — both kinds depend
        # on it. Non-whitelisted `$(...)` is returned unchanged and still hits
        # EXPANSION_RE below.
        if not group_cwd_unknown:
            f = resolve_subst_prefix(f, group_cwd)
        if f.startswith('~') or EXPANSION_RE.search(f):
            return ('expand', None)
        # Last, so a `$VAR` is never rewritten before it's recognised as one:
        # read a leading-slash path the way Git Bash will (a no-op elsewhere).
        f = msys_to_native(f)
        if os.path.isabs(f):
            return ('path', realpath(f))
        if group_cwd_unknown:
            return ('untracked', None)
        return ('path', realpath(os.path.join(group_cwd, f)))

    # Symlinks and hard links staged by an earlier `ln OUTSIDE LINK` in the
    # same chain (with or without `-s`). Tracks the resolved abspath of each
    # `LINK` whose target is outside the workspace, so a later `cat link` can
    # be flagged before bash materialises the link and breaks the
    # lexical-realpath check (Q8 + Q17). Each maps to the target's resolved
    # path, or None where the target is a token the hook cannot resolve, so a
    # later WRITE through the link is judged where it lands (Q208).
    staged_links = {}

    def check_file(f, group_cwd, group_cwd_unknown, is_read=False, entry=False):
        """Return `(token, category, detail)` if the file resolves outside the
        workspace (directly, or via a link staged by an earlier `ln` —
        symbolic or hard — in this chain), else None.

        `category` is one of 'sibling' (a WRITE into a sibling checkout of the
        same repo), 'crosssession' (a read or write in another session's
        scratch dir), 'outside' (a resolved path outside the root), 'expand' (a
        runtime-expanded `~`/`$` token), or 'untracked' (a relative path after a
        `cd` we couldn't follow). All block; the category steers both the
        advice and the verdict — the two the hook merely failed to parse deny
        with a rewrite (UNPARSED_CATS), the rest ask — and 'sibling' and
        'crosssession' additionally carry a `detail` dict (else None).

        `is_read=True` enables the ALLOWED_READ_PREFIXES exemption for
        commands that only read files (see WRITE_COMMANDS). Redirect
        targets and write commands pass is_read=False.

        `entry=True` is set per operand from ENTRY_OPERANDS and stops the final
        component being followed. Never set on a read path: doing so would let
        a symlink launder itself into the claude_code_dirs() read exemption.

        A `$VAR` bound to a `for VAR in <literal list>` loop expands to one
        concrete path per candidate (issue 70); every candidate is checked and
        the first that lands outside is returned (naming that resolved
        candidate, not the `$VAR` token). Tokens with no loop variable are a
        single candidate — the original single-path check. A token whose
        candidate set is over the cap is reported as 'expand' — it IS a
        runtime-expanded token, and enumerating it is what hung the hook (Q46).
        A brace list or sequence expands first, as bash does it, and every
        word it makes is a candidate (``brace_words``).
        """
        words = brace_words(f)
        if words is None:
            return (f, 'expand', None)
        cands = []
        for word in words:
            more = expand_loop_candidates(word, loopmap)
            if more is None:
                return (f, 'expand', None)
            cands += more
        for cand in cands:
            kind, rp = resolve_token(cand, group_cwd, group_cwd_unknown, entry)
            if kind == 'skip':
                continue
            if kind in ('expand', 'untracked'):
                return (cand, kind, None)
            if not is_read:
                # Both spellings, since `cp x link` writes through the link
                # that a script operand's realpath lands on.
                scripts.writes.add(rp)
                scripts.writes.add(resolve_token(
                    cand, group_cwd, group_cwd_unknown, not entry)[1])
            # A path staged outside by an earlier `ln` (symbolic or hard) is
            # flagged even when it physically lives under the session temp dir —
            # checked BEFORE the session-tmp allow so the ln-staging defense
            # (Q8/Q17) can't be bypassed by pointing a link inside the allowed
            # scratch dir.
            if rp in staged_links:
                trp = staged_links[rp]
                res = None if is_read or trp is None \
                    else classify_outside(trp, ctx, False)
                if res is not None:
                    return (offender_display(cand, rp), res[0], res[1])
                return (offender_display(cand, rp), 'outside', None)
            # Everything past resolution — the session-tmp allow, read-prefix
            # and sibling-session exemptions, sibling-checkout / host-temp /
            # outside tiers — is the shared core (classify_outside), so a `cat`
            # and a native `Read` of the same path can't diverge. The ln-staging
            # defense above runs FIRST so a link planted inside an allowed
            # scratch dir can't launder an outside target.
            res = classify_outside(rp, ctx, is_read)
            if res is not None:
                return (offender_display(cand, rp), res[0], res[1])
        return None

    def copied_into_notes_run(dest, sources, group_cwd, group_cwd_unknown):
        """True when `cp SRC... DEST` only creates entries strictly inside a
        side-session notes run folder: DEST is the run folder, and each
        `DEST/<basename of SRC>` passes the check a write naming it would."""
        kind, rp = resolve_token(dest, group_cwd, group_cwd_unknown)
        if kind != 'path' or not is_notes_run_folder(rp):
            return False
        for src in sources:
            base = os.path.basename(src)
            # `dir/` copies contents on BSD, and an expansion has no one name.
            if base in ('', '.', '..') or any(c in base for c in '$`~*?[{}\\'):
                return False
            if check_file(os.path.join(rp, base), group_cwd,
                          group_cwd_unknown) is not None:
                return False
        return True

    def stage_ln(target, link, group_cwd, group_cwd_unknown, bases):
        """If `ln TARGET LINK` (symbolic or hard) points outside, record
        LINK's resolved path. LINK may be None (omitted) — then the link name
        is `basename(TARGET)` in the current group cwd, matching POSIX `ln`
        semantics. TARGET resolves from each of `bases` (see `link_bases`), and
        the first that lands outside is the one recorded."""
        for tcwd, tunknown in bases:
            tkind, trp = resolve_token(target, tcwd, tunknown)
            if tkind != 'path' or is_outside(trp):
                break
        if tkind == 'skip':
            return
        if tkind == 'path' and not is_outside(trp):
            return                                # target is inside workspace
        link_tok = link if link is not None else os.path.basename(target.rstrip('/'))
        if not link_tok:
            return
        lkind, lrp = resolve_token(link_tok, group_cwd, group_cwd_unknown)
        if lkind != 'path':
            return                                # link itself unresolvable;
                                                  # later check_file catches it
                                                  # via $/~/unknown rule
        staged_links[lrp] = trp if tkind == 'path' else None

    def link_bases(g, dest, dest_is_link, group_cwd, group_cwd_unknown):
        """The `(dir, unknown)` pairs an `ln` source resolves from. A hard
        link's source is a path from the cwd; a symbolic link stores a string
        the kernel reads from the link's own directory (Q326). Where the
        destination is a link to a directory, `-n`/`-T` put the new link beside
        it and the default puts it inside, and BSD's `-F` deletes a real
        directory to put the link in its place, so both are returned."""
        if dest is None or not ln_is_symbolic(g):
            return [(group_cwd, group_cwd_unknown)]
        kind, rp = resolve_token(dest, group_cwd, group_cwd_unknown, True)
        if kind != 'path':
            return [(group_cwd, True)]
        if not os.path.isdir(rp):
            return [(os.path.dirname(rp), False)]
        bases = [(os.path.realpath(rp), False)]
        if dest_is_link and (os.path.islink(rp) or ln_has_flag(g, 'F')):
            bases.append((os.path.dirname(rp), False))
        return bases

    # Per-group cwd tracking. A `cd`/`pushd` in an earlier group of the same
    # chain shifts the runtime cwd for later guarded groups; `popd` or an
    # unresolvable `cd` arg (`cd -`, `$HOME`, etc.) loses tracking.
    outside, guarded = [], False
    group_cwd, group_cwd_unknown, looped = cwd, base_cwd_unknown, False
    # Literal variable propagation (issue 58): values of `NAME=literal`
    # assignments seen so far in this command string. A heredoc used to disable
    # the whole feature, because body lines tokenized as commands and one shaped
    # like an assignment would pollute the map with a value bash never assigns.
    # `strip_heredoc_bodies` now drops every body from the raw string before
    # shlex, so no body line reaches this loop and the map survives a heredoc
    # (Q67). The `<<` left on the command line is the operator itself, or an
    # arithmetic shift the stripper copies verbatim — neither carries data.
    varmap, propagate = dict(seed_vars) if seed_vars else {}, True
    # The subset of `varmap` the command-substitution recursion is allowed to
    # start from (Q66). That scan runs once for the whole string, after this
    # loop, so it has no position at which to snapshot the live map — it gets
    # only the names holding the same literal at every point in the string. A
    # name reassigned to a different value, or dropped by a poisoning command,
    # is blacklisted for good, so a stale value can never stand in for the real
    # one: `f=/outside/x; cat "$(cat $f)"; f=docs/ok` keeps its `ask` instead of
    # resolving `$f` to the later, in-workspace literal.
    stable_vars, unstable_vars = {}, set()
    # Values `varmap` turns away that a quoted sed script splices in as text
    # (Q335); see `apply_assignment_group`. `bound_vars` is every name of
    # `watch_vars` the string binds before the point reached, by any binder in
    # any scope, bar a `read` or a value that is wholly a command substitution:
    # a sed script splicing one in that was not substituted is not readable.
    textmap, watch_vars, bound_vars = {}, sed_expansion_names(cmd), set()
    subst_vars, glued_vars = output_assigned(cmd), set(GLUED_NAME_RE.findall(cmd))

    def track_stable():
        """Fold the live `varmap` into `stable_vars`. Called before each group
        and once after the last, so every intermediate state is seen."""
        for name in list(stable_vars):
            if varmap.get(name) != stable_vars[name]:
                del stable_vars[name]
                unstable_vars.add(name)
        for name, val in varmap.items():
            if name not in unstable_vars:
                stable_vars[name] = val

    # Loop-variable propagation (issue 70): a `for NAME in <all-literal list>`
    # records NAME's candidate value set here instead of poisoning it, so a
    # later `$NAME` in a file arg is checked against every value bash iterates.
    # Poisoned by the same reassignment/`read`/`eval` rules as varmap (below).
    loopmap = dict(seed_loops) if seed_loops else {}
    # The subset the substitution recursion may start from — `stable_vars`'
    # discipline, with a union where that uses equality. The scan runs once for
    # the whole string, so a name two loops bind has to answer for both value
    # sets; the union is a superset of either, and checking a superset can only
    # find more paths, never fewer. Over the cap it poisons rather than
    # truncating, for the reason MAX_LOOP_CANDIDATES gives.
    #
    # A name that is ever poisoned or reassigned as a scalar is blacklisted
    # outright instead: once no binding describes it, leaving the token
    # unexpanded is what blocks it, and carrying a stale candidate list would
    # answer for a value bash never takes.
    stable_loops, unstable_loops = {}, set()

    def blacklist_loops(names):
        for nm in names:
            unstable_loops.add(nm)
            stable_loops.pop(nm, None)

    def record_loop(name, values):
        if name in unstable_loops:
            return
        seen = stable_loops.setdefault(name, [])
        seen.extend(v for v in values if v not in seen)
        if len(seen) > MAX_LOOP_CANDIDATES:
            blacklist_loops([name])
    # Process-signalling facts for this string (issue 125 follow-up). Grep
    # patterns are held with their pipeline number and only promoted to pid
    # sources after the loop, so a `ps` segment counts wherever in its pipeline
    # it sits rather than only before the grep.
    signal, launder, patterns = None, None, []
    # `kill_pipes` numbers the pipelines holding a launderable kill, so a `ps`
    # only counts as that kill's pid source when pids can actually reach it.
    ps_pipes, grep_pats, kill_pipes = set(), [], set()
    # `(body, cwd)` for every shell `-c` body this string runs locally, recursed
    # into after the loop so each resolves against the cwd of its own group.
    shell_bodies = []
    # The same for the commands a `find` runs, each with its own cwd state.
    find_runs = []
    saved_shells, left_unknown, restore = [], False, None
    passes, ended = LoopPasses(loops, groups, scopes, moves, lastpipe), set()
    # How each group moved the cwd, as `PossibleCwds` takes it.
    fun, cd, argv, steps = None, None, None, []
    defined, in_heredocs = defined_functions(scopes), {}
    if defined:
        strip_heredoc_bodies(cmd, expanded=(heredocs := []))
        in_heredocs = called_functions(defined, None, heredocs, (), cd_funcs)

    def step(k):
        """Record how group ``k`` moved the cwd and what it called."""
        g, _, _, _, delims = groups[k]
        words, calls = g + herestrings[k], {}
        if defined:
            calls = called_functions(defined, argv, words, funsubs_in(words),
                                     cd_funcs)
        if in_heredocs and (delims or any('<<' in w for w in words)):
            # Which body is whose is not tracked here.
            calls = {f: calls.get(f) or in_heredocs.get(f)
                     for f in calls.keys() | in_heredocs.keys()}
        steps.append((fun, cd, argv, calls))

    # The operands by where they start and end, what each name held before each
    # one still open, how each list whose last operand did not run stands, the
    # last group of an operand that does not run, and the lists that have
    # succeeded if their last operand did.
    starting, ending, before, succeeded, skipping = {}, {}, {}, {}, -1
    reached = {operand[3] for operand in operands}
    for operand in operands:
        starting.setdefault(operand[0], []).append(operand)
        ending.setdefault(operand[1], []).append(operand)
    # The names the string gave a value the hook cannot read, and every name it
    # assigns. One it never set before is in neither the maps nor `unsure`.
    maps, unsure, known = (varmap, textmap, loopmap), set(seed_unsure), set()
    named = {split_assignment(t)[0] for g, *_ in groups for t in g
             if is_assignment(t)}
    named.update(w[1] for w in (strip_sh_keywords(g) for g, *_ in groups)
                 if w[:1] == ['for'] and len(w) > 1)

    def held(nm):
        return tuple(names.get(nm) for names in maps)

    def note_unsure():
        """Move a name between the maps and `unsure` as the last group left it."""
        now = set().union(*maps)
        unsure.update(known - now)
        unsure.difference_update(now)
        known.clear()
        known.update(now)

    def end_operands(k):
        """Put back the values the operands ending at group ``k`` replaced,
        where this reading says they did not run. A name the string had not set
        before keeps its new value: `cd sub && D=x` is too common to doubt."""
        for operand in ending.get(k, ()):
            _first, _last, op, number = operand
            was = before.pop(operand, {})         # none if its outcome is known
            moved = {nm: old for nm, old in was.items() if held(nm) != old}
            if not propagate or not moved:
                continue
            ran = reading.ran()
            if ran:
                reached.add(number)
                continue
            unsure.update(moved)                  # `note_unsure` has already run
            for nm, old in moved.items():
                for names, value in zip(maps, old):
                    names.pop(nm, None)
                    if value is not None and ran is False:
                        names[nm] = value
            if ran is False:
                succeeded[number] = op == '||'

    for k, ((g, g_redir, persists, pipe, _delims), (shells, own)) in enumerate(
            zip(groups, scopes)):
        if k:
            step(k - 1)
        fun, cd, argv = None, None, None
        if not place:
            cwds.append([])
        note_unsure()
        end_operands(k - 1)
        for operand in starting.get(k, ()):
            if k <= skipping:
                continue
            op, number = operand[2:]
            ok = succeeded.pop(number, None)
            if ok is not None and ok != (op == '&&'):
                # The reading where the operand before it ran judges it.
                skipping, succeeded[number] = operand[1], ok
                continue
            runs = ok is not None or op == '&&' and number in reached \
                and always_succeeds(groups[k - 1])
            if not runs:
                before[operand] = {nm: held(nm) for nm in unsure.union(*maps)}
            (reached.add if runs or op == '||' else reached.discard)(number)
        if k <= skipping:
            continue
        for body in loop_bodies.get(k, ()):
            # bash runs the body again, so a use above an assignment in it
            # sees that assignment on every pass after the first (Q406).
            names = set(varmap) | set(textmap) | set(loopmap)
            gone = loop_assigned(body, names, varmap)
            for nm in gone:
                varmap.pop(nm, None)
                textmap.pop(nm, None)
                loopmap.pop(nm, None)
            blacklist_loops(gone)
        if restore is not None:
            group_cwd, group_cwd_unknown = restore
            restore = None
        # A `lastpipe` stage before this one left the cwd unknown (Q272).
        group_cwd_unknown = group_cwd_unknown or left_unknown or k - 1 in ended
        left_unknown = own is None
        group_cwd, group_cwd_unknown = enter_shell(
            saved_shells, shells, group_cwd, group_cwd_unknown)
        was_unknown = group_cwd_unknown
        group_cwd_unknown = passes.enter(
            k, group_cwd, group_cwd_unknown or passes.runs_on(k, ended),
            lambda ws: [substitute_vars(t, varmap) for t in ws], cd_funcs, ended)
        looped = group_cwd_unknown and (looped or not was_unknown)
        if not place:
            cwds[k] = [(cached_realpath(group_cwd), group_cwd_unknown)]
        else:
            group_cwd, group_cwd_unknown = \
                cwds[k][place if place < len(cwds[k]) else 0]
        track_stable()
        # A funsub's body runs as the words are expanded, so the command and
        # its redirects see the cwd it left, and only this group does when the
        # group is a subshell of its own (Q357).
        fun_here = funsubs_in(g + g_redir)
        if fun_here:
            start = (group_cwd, group_cwd_unknown)
            if own is False:
                restore = start
            for body in fun_here:
                group_cwd, group_cwd_unknown, adds = funsub_cwd(
                    body, group_cwd, group_cwd_unknown, dict(varmap), cd_funcs,
                    seed_lastpipe)
                cd_funcs |= adds
                funsub_poison(body, varmap)
                had = set(loopmap)
                funsub_poison(body, loopmap)
                blacklist_loops(had - set(loopmap))
            if own is not False:
                fun = step_between(start, (group_cwd, group_cwd_unknown))
        # Substitute known literals for path checking. The pre-substitution
        # tokens are kept for assignment parsing below — bash decides what is
        # an assignment before expansion.
        if varmap:
            sub_g = [substitute_vars(t, varmap) for t in g]
            g_redir = [substitute_vars(t, varmap) for t in g_redir]
        else:
            sub_g = g
        # Redirect targets attach to this group, so resolve them against the
        # group's cwd *before* any `cd` this group performs takes effect — bash
        # opens a redirect relative to the cwd in force when the redirection is
        # set up. A group never contains a `cd` plus another command (cd is its
        # own group, split by `&&`/`;`/`|`), so for the common case the group
        # cwd is simply the cwd a preceding `cd` left us in. (Q16)
        for f in g_redir:
            o = check_file(f, group_cwd, group_cwd_unknown)
            if o is not None:
                outside.append(o)
        # A nested loop's header shares its group with the enclosing `do`, so
        # the reserved words come off before the for-header check too.
        kw_g = strip_sh_keywords(sub_g)
        if propagate:
            assigned = apply_assignment_group(g, varmap, persists, textmap)
            if assigned is not None:
                bound_vars.update(set(assigned) - subst_vars)
                unsure.update(assigned)
                # A name set as a scalar literal is no longer a loop variable.
                for nm in assigned:
                    loopmap.pop(nm, None)
                blacklist_loops(assigned)
                if 'IFS' in assigned:
                    # See clobbers_ifs: a changed IFS re-splits every later
                    # expansion, so stop propagating for the rest of the string.
                    varmap.clear()
                    loopmap.clear()
                    blacklist_loops(list(stable_loops))
                    propagate = False
                continue                          # assignment-only group
            forbind = for_loop_binding(kw_g, loopmap)
            if forbind is not None:
                name, values = forbind
                varmap.pop(name, None)            # a loop var isn't a scalar
                textmap.pop(name, None)
                bound_vars.add(name)
                unsure.add(name)
                if values is None:
                    loopmap.pop(name, None)       # unresolvable list -> poison
                    blacklist_loops([name])
                else:
                    loopmap[name] = values
                    record_loop(name, values)
                continue                          # for-header: nothing to check
            if clobbers_ifs(sub_g):
                varmap.clear()
                loopmap.clear()
                blacklist_loops(list(stable_loops))
                propagate = False
                textmap.clear()
                bound_vars |= watch_vars
            else:
                poison_vars(sub_g, varmap)
                poison_vars(sub_g, textmap)
                # The empty name goes only where every name does, which says
                # nothing about one the string had not set.
                probe = dict.fromkeys(named | {''}, '')
                poison_vars(sub_g, probe)
                if probe:
                    unsure |= named - probe.keys()
                rest = strip_env_prefix(strip_sh_keywords(sub_g))
                if not rest or os.path.basename(rest[0]) != 'read':
                    # The same rules name what this group may set, mapped or not.
                    probe = dict.fromkeys(watch_vars - bound_vars, '')
                    poison_vars(sub_g, probe)
                    bound_vars |= watch_vars - bound_vars - probe.keys()
                had = set(loopmap)
                poison_vars(sub_g, loopmap)       # same rules invalidate loops
                blacklist_loops(had - set(loopmap))
        # Count the peel on the raw group, apply it to the substituted one by
        # index. `sub_g` is rebuilt element-wise by `substitute_vars`, which
        # returns a new `str` for any token carrying `$`, so a peel decided on
        # `kw_g` reads a token stripped of the record of how it was written and
        # falls back to the pre-Q170 answer -- peeling a quoted `'d=$H'` and
        # letting the `cd` behind it apply. Deciding on `g`, which still
        # carries the record, is also closer to bash: it settles what a word IS
        # before expansion, keywords included.
        head = len(g) - len(strip_env_prefix(strip_keywords(g)))
        g = sub_g[head:]
        if not g: continue                        # keyword/env-only or redirect-only group
        # Judge the command a wrapper runs rather than the wrapper (Q219).
        # `env -C DIR` moves only the command it runs, so `cmd_cwd` is this
        # group's alone; a redirect above already resolved against the shell's.
        raw_g, wrap = g, peel_wrappers(g)
        g = wrap.argv
        argv = [''] * bool(wrap.external) + list(g)
        cmd_cwd, cmd_cwd_unknown = group_cwd, group_cwd_unknown
        dirs = [(cmd_cwd, cmd_cwd_unknown)]
        for d in wrap.chdirs:
            kind, arg = ('unknown', None) if d is None \
                else classify_cd(['cd', d])
            cmd_cwd, cmd_cwd_unknown = apply_cd(
                kind, arg, cmd_cwd, cmd_cwd_unknown)
            dirs.append((cmd_cwd, cmd_cwd_unknown))
        for f, f_is_read, at in wrap.files:
            # A file the wrapper opens itself (`time -o`, `xargs -a`), from
            # the directory it runs in. It never sets `guarded`: the command
            # behind the wrapper may be one the hook does not judge.
            o = check_file(f, *dirs[at], is_read=f_is_read)
            if o is not None:
                outside.append(o)
        if g and native_cmd_name(g[0]) == 'find':
            # The commands `find` runs are judged by recursion below, and the
            # files it opens itself here (Q237). Like `wrap.files`, none of it
            # sets `guarded`. Start points it reads elsewhere, or that `xargs`
            # appends, hide what `{}` and `-delete` reach.
            fp = find_parts(g)
            for f in fp.reads:
                o = check_file(f, cmd_cwd, cmd_cwd_unknown, is_read=True)
                if o is not None:
                    outside.append(o)
            for f in fp.writes + (fp.starts if fp.deletes else []):
                o = check_file(f, cmd_cwd, cmd_cwd_unknown)
                if o is not None:
                    outside.append(o)
            if (fp.opaque or wrap.appends) and (fp.deletes or any(
                    '{}' in t for c in fp.commands for t in c[0])):
                signal = merge_nested_signal(signal, WRAPPER_SIGNAL)
            find_runs.extend(find_bodies(fp, cmd_cwd, cmd_cwd_unknown))
            continue
        if wrap.opaque and g and native_cmd_name(g[0]) in WRAPPED_OPERAND_HEADS:
            signal = merge_nested_signal(signal, WRAPPER_SIGNAL)
        # Signalling and pid-source classification runs before every `continue`
        # below, so no command shape can skip past it. `xargs` is read on the
        # raw group, where `signal_command` finds the kill among its words.
        sig = signal_command(raw_g)
        if sig is None:
            sig = signal_command(g)
            if sig is not None and wrap.appends:
                # Behind a nested `xargs` the kill's operands arrive on stdin.
                sig = (sig[0], not (sig[0] == 'kill' and signals_zero(g[1:])))
        if sig is not None:
            signal = merge_nested_signal(signal, sig[0])
            if sig[1]:
                launder = launder or sig[0]
                kill_pipes.add(pipe)
        elif shell_c_group(g) and (cmd_cwd_unknown or not shell_c_bodies(g)):
            # An unjudged command string: suppress `allow` the same way a
            # signalling command does. Checked in the `elif` so a group that is
            # BOTH (`xargs sh -c 'kill …'`) keeps its signal classification.
            #
            # Only where the body is out of reach, under a container or remote
            # wrapper, or where the cwd is untracked; each has its own reason.
            # Any other body `shell_c_bodies` hands back is re-analyzed a few
            # lines down, so its paths are checked and neither reason would be
            # true. The `allow` is withheld either way: `interp_code_source`
            # fires on the same shell word and suppresses as `interpreter`,
            # which is Q60's guarantee arriving under the label that says what
            # happened. That label is what stops the escalation, since
            # `interpreter` sits outside the default `scoped` scope (Q211).
            signal = merge_nested_signal(
                signal, 'sh -c' if not shell_c_bodies(g)
                else 'sh -c loop' if looped else 'sh -c cwd')
        # Same suppression for an interpreter, which is opaque for the same
        # reason a `-c` body is. A script operand is exempt while it resolves
        # inside the workspace: that is repo-resident code, which the boundary
        # already trusts, and exempting it is what keeps this from costing an
        # order of magnitude more friction than it buys. An unresolvable operand
        # (untracked cwd, a runtime-expanded token) cannot be shown to be
        # in-workspace, so it suppresses. A script the string also writes is
        # not repo-resident, which `ScriptWrites` settles once every write in
        # the string has been seen.
        src = interp_code_source(g)
        if src is not None:
            kind, toks = src
            if kind == 'inline':
                signal = signal or 'interpreter'
            for tok in toks:
                # A script operand is a file the interpreter reads, so it is
                # checked like any other read. That matters far more than the
                # suppression beside it: an offender emits `ask`/`deny`, which
                # block in EVERY permission mode, while a suppression only
                # withholds `allow` — and a withheld `allow` still runs under
                # `auto`, `acceptEdits`, and `bypassPermissions`
                # (`docs/permission-modes.md`). Read exemptions apply, which is
                # what keeps installed plugin and skill code quiet.
                o = check_file(tok, cmd_cwd, cmd_cwd_unknown, is_read=True)
                if o is not None:
                    outside.append(o)
                    signal = signal or 'interpreter'
                    continue
                # Exempt or in-workspace. Vouch only for the workspace case:
                # an exempt prefix earns silence, not the hook's word for
                # everything else in the string.
                k, rp = resolve_token(tok, cmd_cwd, cmd_cwd_unknown)
                if k != 'path' or path_is_outside(rp, ctx.proj):
                    signal = signal or 'interpreter'
                else:
                    scripts.runs.append(rp)
        elif g and (('/' in g[0] and not g[0].endswith('/'))
                    or os.path.basename(g[0]) in ('source', '.')):
            # A script run by path or sourced never needed the exemption, but
            # it runs the same authored code when the string writes it.
            ops = g[1:2] if '/' not in g[0] else [g[0]]
            if ops == ['--']:
                ops = g[2:3]
            if ops:
                k, rp = resolve_token(ops[0], cmd_cwd, cmd_cwd_unknown)
                if k == 'path':
                    scripts.runs.append(rp)
                elif k != 'skip':
                    scripts.unknown = True
        # The body is readable after all when it is a command string this host
        # runs — queued whatever the classification above landed on, since the
        # two answer different questions. An untracked cwd is untracked for the
        # body too, so a relative path in it denies as it would outside one.
        shell_bodies.extend((b, cmd_cwd, cmd_cwd_unknown)
                            for b in shell_c_bodies(g))
        # An `eval` body runs in this shell at this point in the string, so it
        # takes the cwd the next command would.
        body = None if wrap.external else eval_body(g)
        if body is not None:
            shell_bodies.append((body, cmd_cwd, cmd_cwd_unknown))
        if not g: continue                        # the wrappers run nothing
        if os.path.basename(g[0]) == 'ps':
            ps_pipes.add(pipe)
        pg = pgrep_operands(g)
        gp = grep_pattern_operands(g) if pg is None else None
        for p in (pg or []):
            patterns.append((p, kill_operand_anchored(
                p, ctx.kill_anchor, cmd_cwd, cmd_cwd_unknown)))
        for p in (gp or []):
            grep_pats.append((pipe, p, kill_operand_anchored(
                p, ctx.kill_anchor, cmd_cwd, cmd_cwd_unknown)))
        # A `cd` behind a separate program (`env cd`) moves that program only,
        # and one in a pipeline segment or backgrounded moves its own subshell
        # only (Q173). A call to a function whose body runs a `cd` moves the
        # cwd somewhere the definition does not say (Q265), and so can an
        # `eval`, `source` or trap.
        if own and (calls_cd_function(wrap, cd_funcs)
                    or runs_in_shell(wrap, cd_funcs, lastpipe)):
            group_cwd_unknown = True
            fun = untracked
        kind, arg = (None, None) if wrap.external else classify_cd(g)
        if kind is not None:
            if own:
                cd = (kind, arg)
                group_cwd, group_cwd_unknown = apply_cd(
                    kind, arg, group_cwd, group_cwd_unknown)
            continue
        lnop = ln_operands(g)
        if lnop is not None:
            # Q80: `ln`'s own operands are checked, not just staged. Staging
            # (Q8/Q17) only ever caught a later read *through* the new link in
            # the same chain; `ln -s OUTSIDE link` on its own named an outside
            # path and deferred.
            #
            # Sources are judged in write context — the same rule `cp`
            # applies to its sources. A hard link hands the source inode a
            # second name inside the workspace, and a later write through that
            # name resolves to a path the guard reads as in-workspace, so
            # treating the source as a read would let the boundary be crossed
            # once and then never seen again.
            #
            # A symbolic link's source is only a string stored in the link, so
            # it drops to read context where the link itself is blocked (Q208):
            # the command prompts or denies on the link anyway, and a later
            # write through it is judged where it lands — by realpath once the
            # link exists, by `staged_links` before. That needs a link this
            # hook stages, so the source keeps the write judgement under
            # `-t DIR`, the multi-source form, and a destination that is an
            # existing directory (the link lands at `DIR/basename(SRC)`, or
            # `-n` replaces the entry rather than writing into it). The link is
            # judged as an entry, so `-n` over an in-workspace link to an
            # outside directory counts as in-workspace.
            guarded = True
            sources, dest, dest_is_link = lnop
            bases = link_bases(g, dest, dest_is_link, cmd_cwd, cmd_cwd_unknown)
            dest_o = None if dest is None \
                else check_file(dest, cmd_cwd, cmd_cwd_unknown)
            ln = classify_ln(g)
            src_read = False
            if dest_o is not None and ln is not None and ln[1] is not None \
                    and ln_is_symbolic(g):
                lkind, lrp = resolve_token(ln[1], cmd_cwd, cmd_cwd_unknown,
                                           True)
                src_read = lkind == 'path' and not os.path.isdir(lrp) \
                    and check_file(ln[1], cmd_cwd, cmd_cwd_unknown,
                                   entry=True) is not None
            for f in sources:
                for bcwd, bunknown in bases:
                    o = check_file(f, bcwd, bunknown, is_read=src_read)
                    if o is not None:
                        outside.append(o)
                        break
            if dest_o is not None:
                outside.append(dest_o)
            # Staged after the checks: staging records the link's resolved path
            # in `staged_links`, and checking the destination against a
            # set it had just been added to would report the same link twice.
            if ln is not None:
                stage_ln(ln[0], ln[1], cmd_cwd, cmd_cwd_unknown, bases)
            continue
        dd = classify_dd(g)
        if dd is not None:
            guarded = True
            for f in dd:
                o = check_file(f, cmd_cwd, cmd_cwd_unknown)
                if o is not None:
                    outside.append(o)
            continue
        mk = classify_mktemp(g, inline_tmpdir(kw_g))
        if mk is not None:
            # mktemp creates a file/dir -> write context (is_read default False).
            # An empty list (e.g. `mktemp -p ./scratch`, all-in-workspace) still
            # marks the command guarded so a clean invocation emits `allow`.
            guarded = True
            for f in mk:
                o = check_file(f, cmd_cwd, cmd_cwd_unknown)
                if o is not None:
                    outside.append(o)
            continue
        kl = classify_pkill(g)
        if kl is not None:
            # A kill is not a file op, so it never sets `guarded`: an anchored
            # pattern DEFERS rather than emitting `allow`, leaving the user's own
            # permission settings to have their say on a destructive command.
            # An unanchored one is an offender the decision layer denies.
            name, operands = kl
            if not any(kill_operand_anchored(o, ctx.kill_anchor, cmd_cwd,
                                             cmd_cwd_unknown)
                       for o in operands):
                outside.append((g[0], 'kill', {
                    'cmd': name, 'root': proj,
                    'pattern': ' '.join(operands) if operands else None}))
            continue
        tk = classify_taskkill(g)
        if tk is not None:
            # Same category and the same reason `guarded` stays clear as the
            # `pkill` branch above. The anchor scan is this command's own tokens:
            # `taskkill` reads no pipeline, so an anchor written upstream of it
            # cannot be what selects the processes.
            mode, idx = tk
            operands = [g[i] for i in idx]
            if mode != 'pid' and not any(
                    kill_operand_anchored(o, ctx.kill_anchor, cmd_cwd,
                                          cmd_cwd_unknown)
                    for o in operands):
                outside.append((g[0], 'kill', {
                    'cmd': 'taskkill', 'root': proj,
                    'pattern': ' '.join(operands) if operands else None}))
            continue
        fs = files_in_command(g)
        if fs is None: continue
        guarded = True
        cmd_name = ALIASES.get(os.path.basename(g[0]), os.path.basename(g[0]))
        is_read = cmd_name not in WRITE_COMMANDS \
            and not has_write_mode_flag(cmd_name, g)
        # Q37: for OUTPUT_POSITIONALS commands (`uniq IN OUT`, `xxd IN OUT`)
        # the operands at index >= out_from are output files — write context.
        # Indexing into `fs` is positional order because those SPEC rows have
        # no file_flags and prog 0 (files_in_command appends flag-files first,
        # which would otherwise shift indices).
        out_from = OUTPUT_POSITIONALS.get(cmd_name)
        # ENTRY_OPERANDS marks the operands `rm`/`mv` act on by name rather than
        # by content. A mask that doesn't line up with `fs` is not one to guess
        # at: fall back to resolving everything, which is the stricter rule.
        entry_mask = entry_operand_mask(g)
        if len(entry_mask) != len(fs):
            entry_mask = [False] * len(fs)
        script_at = sed_script_slot(g)
        into = copy_into_operands(g)
        for i, f in enumerate(fs):
            f_is_read = is_read and (out_from is None or i < out_from)
            o = check_file(f, cmd_cwd, cmd_cwd_unknown, is_read=f_is_read,
                           entry=entry_mask[i])
            if o is not None and o[1] == 'outside' and into \
                    and i == into[0] and copied_into_notes_run(
                        f, into[1], cmd_cwd, cmd_cwd_unknown):
                o = None
            if o is not None and i == script_at and o[1] == 'outside':
                o = (f, 'sedscript', None)
            if o is not None:
                outside.append(o)
        if cmd_name == 'sed':
            # A script's `w`/`r` filenames are operands too (Q328), and its `e`
            # runs a command the hook does not read, like an interpreter's code.
            # A quoted word takes the literals `textmap` holds, and a loop
            # variable's script is read once per value bash gives it.
            words = sed_script_words(g)
            variants = [list(g)]
            for i, t in enumerate(g):
                if t not in words:
                    continue
                if getattr(t, 'quoted_chars', 0) == len(t) \
                        and getattr(t, 'quotes', None) != {"'"}:
                    t = substitute_vars(t, textmap)
                alts = expand_loop_candidates(t, loopmap)
                if alts is None or len(variants) * len(alts) > MAX_LOOP_CANDIDATES:
                    outside.append((g[i], 'sedexpand', None))
                    continue
                variants = [v[:i] + [a] + v[i + 1:] for v in variants for a in alts]
            outside += [(w, 'sedexpand', None) for v in variants
                        for w in sed_script_words(v)
                        if sed_script_hides(w, bound_vars, glued_vars)]
            for v in variants:
                sfiles, runs = sed_script_files(v)
                for f, f_is_read in sfiles:
                    o = check_file(f, cmd_cwd, cmd_cwd_unknown, is_read=f_is_read)
                    if o is not None:
                        outside.append(o)
                if runs:
                    signal = signal or 'interpreter'
        for prog in awk_program_words(g) if cmd_name == 'awk' else ():
            # An awk program's redirections name files too (Q334), and its
            # pipes and `system()` run commands, like sed's `e`. A program
            # completed by an expansion is unread, but not substituted, since
            # the token cannot tell `\$b` from `$b` (Q391).
            afiles, unread, runs = awk_program_reads(prog)
            if sed_script_hides(prog, bound_vars, glued_vars, fields=True):
                unread.append(prog)
            for f, f_is_read in afiles:
                o = check_file(f, cmd_cwd, cmd_cwd_unknown, is_read=f_is_read)
                if o is not None:
                    outside.append(o)
            outside += [(u, 'awktarget', None) for u in unread]
            if runs:
                signal = signal or 'interpreter'
    end_operands(len(groups) - 1)
    track_stable()                                # state after the last group

    # A grep's pattern is a pid source only when it filters `ps` output, which is
    # a property of the whole pipeline — resolved here so a `ps` segment counts
    # wherever in its pipeline it sits, not only before the grep.
    for grep_pipe, text, anchored in grep_pats:
        if grep_pipe in ps_pipes:
            patterns.append((text, anchored))

    # `ps` is itself a pid source, and an unreadable one — the hook is not going
    # to parse `-eo` format strings. Contributing the stand-in is what catches a
    # pipeline whose filter is not a grep (`awk '/x/ {print $1}'`, `sed -n`,
    # `cut -f1`) and one with no filter at all (`ps -eo pid= | xargs kill`),
    # without reading any filter program. A readable grep pattern in the same
    # pipeline still ANCHORS it, under the unchanged any-pattern-anchors rule.
    #
    # Unlike a grep pattern, which is promoted string-wide, this needs the pids
    # to be able to REACH the kill: a grep pattern is readable, so an unanchored
    # one is evidence of intent to select processes by name wherever it sits,
    # whereas a bare `ps` says nothing until it is wired to a kill. So it counts
    # in the launderable kill's own pipeline, or anywhere inside a substitution
    # body (whose output the enclosing command consumes by definition, which is
    # what catches `kill $(ps -eo pid= | head -1)`).
    #
    # That requirement is load-bearing: without it the rule denies the commonest
    # debugging idiom there is — `./run.sh & p=$!; kill $p; ps -p $p` — where the
    # `ps` is a CONSUMER of an already-known pid, in its own group. (Q60)
    if (ps_pipes & kill_pipes) or (in_subst and ps_pipes):
        patterns.append((UNREADABLE_PATTERN, False))

    if groups and not place:
        step(len(groups) - 1)
        starts = PossibleCwds(events, groups, scopes, steps).follow(
            base_cwd, base_cwd_unknown)
        for states, start in zip(cwds, starts):
            if states and not states[0][1]:
                states.extend(sorted(start.difference(states)))

    # Recurse into command-substitution bodies — `"$(mktemp)"`, backtick
    # `` `cat /outside` ``, and the bare `$(…)` the group loop also split out
    # (harmless double-analysis, deduped by the reason builder). A guarded
    # command hidden in a quoted/backtick substitution isn't tokenized as its
    # own command by shlex (the metacharacters are inside quotes), so its file
    # ops would otherwise be invisible. Only its OFFENDERS bubble up — its
    # `guarded` is dropped, so a clean substitution never produces an `allow`.
    # (Q33)
    #
    # Each body resolves against the cwd in force where it was WRITTEN, which
    # `substitution_bodies` reads off the string. Resolving them all against
    # `base_cwd` was wrong in both directions: after a `cd` out of the root a
    # backtick or heredoc-body read of `x` landed back inside it and vanished,
    # and after a `cd` into a subdirectory `$(cat ../x)` named a path one level
    # above the root that the command never touches (Q169).
    #
    # Each body also starts from the string's stable literal variables, since a
    # substitution inherits them: without that, `f=docs/x; echo "$(grep p "$f")"`
    # prompts on an unresolvable `$f` where the same command without the `$( )`
    # allows (Q66).
    #
    # A reading that skips an operand leaves this to the one that skips none:
    # no name is stable in it that is not stable, or unset, in the other. So
    # does one that judges the groups from another cwd: the walk finds its own.
    seen = guarded
    if subst_depth < MAX_SUBST_DEPTH and all(reading.taken) and not place:
        for body, body_cwd, body_cwd_unknown in every_cwd(substitution_bodies(
                cmd, base_cwd, base_cwd_unknown, stable_vars,
                inherited=seed_vars, funcs=cd_funcs, lastpipe=lastpipe,
                others=(others := {})), others, reading.budget):
            sub_off, _, sub_kf = _analyze_command(body, ctx, body_cwd,
                                                  subst_depth + 1, in_subst=True,
                                                  seed_vars=stable_vars,
                                                  seed_loops=stable_loops,
                                                  base_cwd_unknown=body_cwd_unknown,
                                                  seed_funcs=cd_funcs,
                                                  seed_lastpipe=lastpipe,
                                                  seed_unsure=unsure,
                                                  scripts=scripts,
                                                  budget=reading.budget)
            outside.extend(sub_off)
            signal = merge_nested_signal(signal, sub_kf.signal)
            launder = launder or sub_kf.launder
            patterns.extend(sub_kf.patterns)
            seen = seen or sub_kf.guarded

    # Shell `-c` and `eval` bodies (Q61, Q399). A body is an ordinary command
    # string that arrived inside one token, so it gets the same treatment as a
    # substitution body: offenders and KillFacts fold in, `guarded` is dropped.
    # Dropping it is what keeps Q60 intact — a body reading only in-workspace
    # files still leaves the string deferring rather than earning it an `allow`,
    # so the hook never vouches for a string on the strength of a construct it
    # reads at one remove. What carries in is the group's cwd, and whatever
    # `substitute_vars` already put in the body token — over-substituting a
    # single-quoted body errs toward FINDING a path, which is the safe way to be
    # wrong; the body's own assignments are then the recursion's business.
    # Past the cap a body goes unread, as a `find` body does below.
    for body, body_cwd, body_cwd_unknown in shell_bodies:
        if subst_depth >= MAX_SUBST_DEPTH:
            signal = merge_nested_signal(signal, WRAPPER_SIGNAL)
            break
        b_off, _, b_kf = _analyze_command(body, ctx, body_cwd, subst_depth + 1,
                                          in_subst,
                                          base_cwd_unknown=body_cwd_unknown,
                                          seed_unsure=unsure,
                                          scripts=scripts,
                                          budget=reading.budget)
        outside.extend(b_off)
        signal = merge_nested_signal(signal, b_kf.signal)
        launder = launder or b_kf.launder
        patterns.extend(b_kf.patterns)
        seen = seen or b_kf.guarded

    # A command `find` runs (Q237) is a command string rebuilt from its words,
    # treated as a shell `-c` body is. Past the cap it goes unread, so the
    # string does not get the `allow` that would speak for it.
    for body, body_cwd, body_cwd_unknown in find_runs:
        if subst_depth >= MAX_SUBST_DEPTH:
            signal = merge_nested_signal(signal, WRAPPER_SIGNAL)
            break
        f_off, _, f_kf = _analyze_command(body, ctx, body_cwd, subst_depth + 1,
                                          in_subst,
                                          base_cwd_unknown=body_cwd_unknown,
                                          seed_unsure=unsure,
                                          scripts=scripts,
                                          budget=reading.budget)
        outside.extend(f_off)
        signal = merge_nested_signal(signal, f_kf.signal)
        launder = launder or f_kf.launder
        patterns.extend(f_kf.patterns)
        seen = seen or f_kf.guarded
    return outside, guarded, KillFacts(signal, launder, patterns, seen)


def handle_bash(data):
    whole = (data.get('tool_input') or {}).get('command', '') or ''
    cmd = readable_lines(whole)
    ctx = build_context(data, cmd)
    if not cmd.strip():
        return
    suppressed = []
    outside, guarded = analyze_command(cmd, ctx, ctx.cwd, suppressed=suppressed)
    guarded = guarded and cmd == whole    # an `allow` speaks for every line
    # Emit only when there's something to say. A real offender (`outside`
    # non-empty) blocks; a guarded command whose targets are all clean emits an
    # explicit `allow`, outside `ALLOW_DEFERS_MODES`; a string with neither — an unguarded command and no
    # offending redirect — defers so normal permissions apply. `outside` can be
    # non-empty even when `guarded` is False: a redirect target is a shell-level
    # write the hook resolves regardless of the command word, so `echo secret >
    # /tmp/x` (host-temp) and `ls > /outside` are honored here rather than
    # discarded by an earlier guarded-only gate (Q26). An unanchored `pkill`
    # arrives the same way — it has no file argument to guard, and an anchored
    # one deliberately leaves `guarded` False so it defers instead of allowing.
    # For the same reason `analyze_command` clears `guarded` whenever anything in
    # the string signals a process: `allow` speaks for the WHOLE string, so a
    # clean `grep` must never carry an `xargs kill` past the user's own
    # permission settings.
    if not outside and not guarded:
        # Nothing to catch, or a verdict the hook withheld — the two arrive
        # here identically and are not the same fact. A withheld `allow` falls
        # back to the operator's own rules, and in the three modes
        # `DEFER_RUNS_MODES` names those rules say yes. Escalating is that
        # suppression finishing its job where the fallback has no teeth. (Q74)
        esc = escalate_suppression(suppressed[0] if suppressed else None,
                                   data.get("permission_mode"),
                                   ctx.override, ctx.prefixable)
        if esc is not None:
            finish(esc[0], esc[1], [], data)
        return

    if outside:
        # Two reasons to block with `deny` rather than `ask`:
        #
        #  1. Host-temp paths (/tmp, /var/tmp, $TMPDIR). These get a constructive
        #     `deny` by default (WORKSPACE_GUARD_TMP_ACTION) that steers the agent
        #     to a repo-local gitignored scratch dir — host temp collides across
        #     sessions/worktrees and lives outside the root, so prompting to
        #     approve it is the wrong nudge.
        #  2. `bypassPermissions` / full-auto runs, where there is no human to
        #     answer an `ask`. Verified behavior (CLI 2.1.159): `ask` still
        #     *blocks* there, but only feeds the model an unanswerable approval
        #     prompt it stalls on. `deny` blocks identically *and* feeds the
        #     reason back, so the model can route around the path instead of
        #     stalling. (Q17)
        #
        # Interactive/headless `default` mode keeps `ask` for plain outside
        # paths so a human still gets the approve/reject prompt. Both decisions
        # are equally blocking — this is a recoverability/steering choice, not a
        # weakening of the boundary.
        #
        # Three more deny drivers reach past this session's own checkout: a
        # WRITE into a sibling checkout of the same repo (the 'sibling'
        # category), a WRITE into a sibling session's Claude scratch (the
        # 'crosssession' category), and a `pkill`/`killall` whose pattern names
        # no path in this workspace (the 'kill' category). All three deny by
        # default — they self-heal in one agent round trip — unless
        # WORKSPACE_GUARD_OVERRIDE is set, which downgrades them to `ask` for
        # deliberate cross-workspace work.
        bypass = data.get("permission_mode") == "bypassPermissions"
        decision, reason = decide(outside, ctx, bypass)
    elif data.get("permission_mode") in ALLOW_DEFERS_MODES:
        return
    else:
        decision, reason = "allow", "Guarded commands target workspace/pipe only"
    finish(decision, reason, outside, data)


def handle_edit(data):
    """Guard the file-writing tools (Edit, Write, MultiEdit, NotebookEdit).

    These tools always WRITE, so the file arg is checked with is_read=False: it
    gets the full outside/host-temp/sibling-checkout/cross-session treatment,
    identical to a bash write of the same path. An in-workspace target, an unresolvable
    ``~``/``$`` path, or a path covered by an exemption defers (emits nothing) so
    builtin permissions apply.
    """
    ti = data.get('tool_input') or {}
    raw = ti.get('file_path') or ti.get('notebook_path') or ''
    rp = resolve_native_path(raw, data.get('cwd') or os.getcwd())
    if rp is None:
        return                                    # unresolved / absent -> defer
    ctx = build_context(data)
    res = classify_outside(rp, ctx, is_read=False)
    if res is None:
        return                                    # in-workspace / exempt -> defer
    bypass = data.get("permission_mode") == "bypassPermissions"
    decision, reason = decide([(raw, res[0], res[1])], ctx, bypass)
    finish(decision, reason, [(raw, res[0], res[1])], data)


def handle_read_tool(data):
    """Guard the native read/search tools (Read, Grep, Glob).

    These only READ, so the target is checked with is_read=True: an outside path
    prompts (`ask`), but the read-prefix (~/.claude/projects/) and
    session-tmp / sibling-session-scratch exemptions apply — so the agent reading
    back its own or a sibling worker's output is not prompted, exactly as for a
    bash `cat`/`grep`. Read's path is `file_path`; Grep/Glob use `path`.
    """
    ti = data.get('tool_input') or {}
    raw = ti.get('file_path') or ti.get('path') or ''
    rp = resolve_native_path(raw, data.get('cwd') or os.getcwd())
    if rp is None:
        return                                    # unresolved / absent -> defer
    ctx = build_context(data)
    res = classify_outside(rp, ctx, is_read=True)
    if res is None:
        return                                    # in-workspace / exempt -> defer
    bypass = data.get("permission_mode") == "bypassPermissions"
    decision, reason = decide([(raw, res[0], res[1])], ctx, bypass)
    finish(decision, reason, [(raw, res[0], res[1])], data)


# --- PowerShell tool --------------------------------------------------------
# Claude Code ships two shell tools. A Windows session without Git for Windows
# — or any session with CLAUDE_CODE_USE_POWERSHELL_TOOL=1 — gets `PowerShell`
# instead of `Bash`, and until Q51 nothing below matched it: the plugin loaded,
# reported itself active, and checked no shell command at all. The native file
# tools stayed guarded throughout, which is what made it easy to miss.
#
# This is a separate frontend, not a SPEC row. PowerShell is not a POSIX shell
# and every difference falls in the unsafe direction — most of all the escape
# character, which is a backtick. `shlex` reads `C:\Users\x` as escapes and
# yields `C:Usersx`, a path that resolves INSIDE the project root. That is a
# silent allow on the commonest Windows path form, so the tokenizer, the cmdlet
# table, and the parameter grammar are all its own. Only `classify_outside` /
# `decide` are shared, so a PowerShell `Get-Content` and a bash `cat` of the
# same path can't reach different verdicts.
#
# Posture: parse a known subset, defer on the rest. An `ask` on everything
# unparsed is the stricter reading, but the table covers little enough that
# nearly every command would prompt, and a guard that noisy gets switched off.
# The honest cost is in README's Limitations: the unparsed tail is unguarded and
# the gap is invisible to the user.

# CommonParameters. Present on every cmdlet, so they belong in every row's name
# space or prefix resolution mis-resolves against an incomplete set.
_PS_COMMON_CONSUME = frozenset({
    'erroraction', 'warningaction', 'informationaction', 'progressaction',
    'errorvariable', 'warningvariable', 'informationvariable',
    'outvariable', 'outbuffer', 'pipelinevariable'})
_PS_COMMON_SWITCHES = frozenset({'verbose', 'debug', 'whatif', 'confirm'})

# Every guarded row names its file parameters, its value-taking parameters, and
# its switches. The asymmetry that matters: failing to declare a value-taking
# parameter leaks its value into the positional list, which for a row with
# role-differentiated positionals SHIFTS every later operand — `Set-Content
# -Encoding UTF8 C:\out\x` would bind `UTF8` as the target and `C:\out\x` as the
# value, a silent allow. Wrongly declaring one only swallows a token that then
# resolves cwd-relative, a harmless prompt. So `consume` is enumerated in full
# from the cmdlet signature; guessing is what breaks it, in the bad direction.
def _ps_row(files, consume=(), switches=(), positional=(), entry=()):
    """One PS_SPEC row. `entry` names the parameters whose operand is a
    directory ENTRY rather than the contents of what it points at (Q76) — the
    PowerShell half of ENTRY_OPERANDS, spelled per parameter because that is
    what a cmdlet binds by."""
    consume = frozenset(consume) | _PS_COMMON_CONSUME
    switches = frozenset(switches) | _PS_COMMON_SWITCHES
    return {'files': files, 'consume': consume,
            'positional': list(positional), 'entry': frozenset(entry),
            'names': frozenset(files) | consume | switches}


# `-Path`/`-LiteralPath` name the operand on nearly every provider cmdlet; the
# role differs per row, so the dict is spelled out rather than shared.
PS_SPEC = {
    # Reads. `positional` gives the role of each positional operand in order;
    # operands past the end repeat the last entry, which is what makes
    # `-Path`'s array binding (`Remove-Item a b c`) come out right.
    'get-content': _ps_row(
        {'path': 'read', 'literalpath': 'read'},
        consume=('readcount', 'totalcount', 'head', 'tail', 'filter',
                 'include', 'exclude', 'credential', 'delimiter', 'encoding',
                 'stream'),
        switches=('force', 'wait', 'raw', 'asbytestream'),
        positional=('path',)),
    # PowerShell's grep. Position 0 is -Pattern, not a file — binding it as one
    # would resolve the regex cwd-relative and mask the real operand at 1.
    'select-string': _ps_row(
        {'path': 'read', 'literalpath': 'read'},
        consume=('pattern', 'inputobject', 'include', 'exclude', 'encoding',
                 'context', 'culture'),
        switches=('simplematch', 'casesensitive', 'quiet', 'list', 'raw',
                  'notmatch', 'allmatches', 'noemphasis'),
        positional=('pattern', 'path')),
    'import-csv': _ps_row(
        {'path': 'read', 'literalpath': 'read'},
        consume=('delimiter', 'header', 'encoding'),
        switches=('useculture',),
        positional=('path',)),
    'import-clixml': _ps_row(
        {'path': 'read', 'literalpath': 'read'},
        consume=('skip', 'first'),
        switches=('includetotalcount',),
        positional=('path',)),
    # Writes. Position 1 of Set-Content/Add-Content is -Value, not a path.
    'set-content': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('value', 'filter', 'include', 'exclude', 'credential',
                 'encoding', 'stream'),
        switches=('passthru', 'force', 'nonewline', 'asbytestream'),
        positional=('path', 'value')),
    'add-content': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('value', 'filter', 'include', 'exclude', 'credential',
                 'encoding', 'stream'),
        switches=('passthru', 'force', 'nonewline', 'asbytestream'),
        positional=('path', 'value')),
    'out-file': _ps_row(
        {'filepath': 'write', 'literalpath': 'write'},
        consume=('encoding', 'width', 'inputobject'),
        switches=('append', 'force', 'noclobber', 'nonewline'),
        positional=('filepath',)),
    'tee-object': _ps_row(
        {'filepath': 'write', 'literalpath': 'write'},
        consume=('inputobject', 'variable'),
        switches=('append',),
        positional=('filepath',)),
    'export-csv': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('inputobject', 'delimiter', 'encoding', 'quotefields',
                 'usequotes'),
        switches=('append', 'force', 'noclobber', 'notypeinformation',
                  'includetypeinformation', 'useculture', 'noheader'),
        positional=('path',)),
    'export-clixml': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('inputobject', 'depth', 'encoding'),
        switches=('force', 'noclobber'),
        positional=('path',)),
    # Mutations. Source and destination are both checked; the boundary doesn't
    # care which is which, but the read/write split does — a read of the source
    # keeps the read-prefix exemption, a write of the destination doesn't.
    'copy-item': _ps_row(
        {'path': 'read', 'literalpath': 'read', 'destination': 'write'},
        consume=('filter', 'include', 'exclude', 'credential', 'fromsession',
                 'tosession'),
        switches=('container', 'force', 'recurse', 'passthru'),
        positional=('path', 'destination')),
    # `-Destination` is NOT an entry: `Move-Item x dirlink` moves INTO the
    # directory the link names, so a destination keeps following links. That is
    # the `mv: sources` half of ENTRY_OPERANDS.
    'move-item': _ps_row(
        {'path': 'read', 'literalpath': 'read', 'destination': 'write'},
        consume=('filter', 'include', 'exclude', 'credential'),
        switches=('force', 'passthru'),
        positional=('path', 'destination'),
        entry=('path', 'literalpath')),
    'remove-item': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('filter', 'include', 'exclude', 'credential', 'stream'),
        switches=('recurse', 'force'),
        positional=('path',),
        entry=('path', 'literalpath')),
    # -NewName is a name, not a path: it can't carry the operand out of root.
    'rename-item': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('newname', 'credential'),
        switches=('force', 'passthru'),
        positional=('path', 'newname'),
        entry=('path', 'literalpath')),
    # Creation (Q103). This is the row for every item type BUT a link: `-Value`
    # is the new file's content, so it is consumed rather than checked. `-Name`
    # is a leaf name appended to `-Path`, like `Rename-Item`'s `-NewName`.
    # `New-Item` binds only `-Path` positionally, so a second positional is
    # another element of its array rather than the value.
    'new-item': _ps_row(
        {'path': 'write', 'literalpath': 'write'},
        consume=('itemtype', 'type', 'value', 'target', 'name', 'credential'),
        switches=('force',),
        positional=('path',)),
    # `mkdir` is a FUNCTION over `New-Item -ItemType Directory`, not an alias of
    # it, so `PS_ALIASES` never saw it and neither did the row above -- the
    # spelling a session reaches for first was the one still deferring (Q121).
    # Its parameter set is `New-Item`'s minus `-LiteralPath` and `-ItemType`,
    # measured on both hosts by `tests/test_windows_mkdir_binding.py`: naming
    # either here would invent a binding the function rejects. `-Name` IS
    # present and is consumed, as it is on `New-Item` -- a leaf name appended to
    # `-Path` rather than a path of its own.
    #
    # One positional slot, and that is the half worth measuring rather than
    # reading: `mkdir two three` is a binding error ("A positional parameter
    # cannot be found that accepts argument 'three'") on 5.1 and 7 alike, so
    # `-Value` is named-only. A second operand therefore repeats `-Path` and is
    # checked, which over-checks a statement PowerShell refuses to run -- the
    # safe direction, and the reason this is a row rather than the alias entry
    # Q3 warns against.
    'mkdir': _ps_row(
        {'path': 'write'},
        consume=('value', 'name', 'credential'),
        switches=('force',),
        positional=('path',)),
}

# The same row for a link, where `-Value` -- and `-Target`, which the FileSystem
# provider takes as its alias -- names the path the link will point at. That is
# `ln`'s source operand, so it is checked, and checked in WRITE context for the
# reason Q80 gives on the bash side: a hard link hands the source inode a second
# name inside the workspace, and a later write through that name resolves to a
# path the guard reads as in-workspace.
#
# Two write slots in one row is new, and `ps_bind_args` closes every slot
# sharing a role when it binds one -- so `-Target` marks `-Path` bound. It comes
# out right because `-Path` is the only positional slot and the loop repeats the
# last one, and named binding never consults the bound set at all. A second
# positional slot here would need that conflation fixed first.
#
# Staging is deliberately absent. `classify_ln`'s half of Q80 records the link's
# resolved path so a later read THROUGH it is caught, and the PowerShell
# frontend has no staging at all -- porting it is its own item, not a rider on
# this one.
PS_NEW_ITEM_LINK_SPEC = _ps_row(
    {'path': 'write', 'literalpath': 'write',
     'value': 'write', 'target': 'write'},
    consume=('itemtype', 'type', 'name', 'credential'),
    switches=('force',),
    positional=('path',))

# A symbolic link's target is a string stored in the link rather than an inode
# it shares, so Q80's argument does not reach it: this row binds the target as a
# read, and `ps_analyze_segment` keeps it only where the link's own path is
# already blocked and the `New-Item` is the whole string
# (`ps_symlink_target_is_read`, Q208). Everywhere else the target goes back to
# write context: with no staging, a later write through the link would be
# judged at the link's path rather than where it lands. The two
# roles differing also leaves `-Path` unbound by `-Target`, which is how
# PowerShell binds them.
PS_NEW_ITEM_SYMLINK_SPEC = _ps_row(
    {'path': 'write', 'literalpath': 'write',
     'value': 'read', 'target': 'read'},
    consume=('itemtype', 'type', 'name', 'credential'),
    switches=('force',),
    positional=('path',))

# `-ItemType File` and `-ItemType Directory` are the two the FileSystem provider
# fills from `-Value`. Everything else leaves `-Value`/`-Target` naming a path:
# the three link types, an abbreviation of one, another provider's type, or a
# value the hook cannot expand. Deciding it that way round means an unreadable
# `-ItemType $t` costs a prompt on content that looks like an outside path,
# rather than losing a link target silently.
PS_NEW_ITEM_CONTENT_TYPES = ('file', 'directory')
PS_NEW_ITEM_LINK_TYPES = ('symboliclink', 'hardlink', 'junction')

# Not guarded — `Set-Location` reads no file — but tracked, because without it
# `Set-Location C:\out; Get-Content secrets.txt` resolves the relative operand
# against the session cwd and silently allows it. Mirrors the bash cd tracking.
PS_LOCATION_SPEC = _ps_row(
    {'path': 'read', 'literalpath': 'read'},
    consume=('stackname',), switches=('passthru',), positional=('path',))
PS_LOCATION_CMDS = frozenset({'set-location', 'push-location', 'pop-location'})

# PowerShell resolves aliases before parameters, and several collide with the
# POSIX names in SPEC while meaning something with a different flag set — `cat`
# is Get-Content, `sc` is Set-Content, `rm` is Remove-Item. Routing those to the
# SPEC row of the same name is exactly the aliasing mistake Q3 recorded.
PS_ALIASES = {
    'gc': 'get-content', 'cat': 'get-content', 'type': 'get-content',
    'sls': 'select-string',
    'ipcsv': 'import-csv', 'epcsv': 'export-csv',
    'sc': 'set-content', 'set': 'set-content',
    'ac': 'add-content',
    'tee': 'tee-object',
    'cpi': 'copy-item', 'copy': 'copy-item', 'cp': 'copy-item',
    'mi': 'move-item', 'move': 'move-item', 'mv': 'move-item',
    'ri': 'remove-item', 'rm': 'remove-item', 'del': 'remove-item',
    'erase': 'remove-item', 'rd': 'remove-item', 'rmdir': 'remove-item',
    'rni': 'rename-item', 'ren': 'rename-item',
    'ni': 'new-item',
    'md': 'mkdir',
    'cd': 'set-location', 'sl': 'set-location', 'chdir': 'set-location',
    'pushd': 'push-location', 'popd': 'pop-location',
    'spps': 'stop-process', 'kill': 'stop-process',
}

# --- PowerShell process kills (Q57) ------------------------------------------
# `Stop-Process` is this shell's `pkill`, and the bash section on issue 125 gives
# the reasoning: a kill selected by process name, or fed by an unfiltered
# pipeline, reaches that process in every checkout on the host. Its own rule
# rather than a PS_SPEC row, because nothing here is a file path — selection is
# by name, by pid, or by piped object.
PS_KILL_CMDS = frozenset({'stop-process'})

# The three selectors, and the verdict each earns:
#   -Id           kill by pid. Untouched, exactly as the bash side leaves
#                 `kill <pid>` alone — it is the rewrite the deny recommends.
#   -Name         `killall`. Denied outright: a process name carries no path, so
#                 nothing in the statement can scope it to this workspace.
#   -InputObject  the processes came from somewhere the hook can see, so the
#                 rest of the statement is where an anchor may appear. Bare
#                 pipeline input (no selector at all) reads the same way.
PS_KILL_SELECTORS = frozenset({'id', 'name', 'inputobject'})
PS_KILL_SPEC = _ps_row(
    {},                                   # nothing here names a file
    consume=tuple(PS_KILL_SELECTORS),
    switches=('force', 'passthru'))

# A kill is judged over the whole STATEMENT, not one pipeline segment: the
# anchored rewrite is `Get-Process | Where-Object { $_.Path -like '<root>\*' } |
# Stop-Process`, where the anchor sits two segments upstream of the kill. So `|`,
# `(`/`)` and `{`/`}` all stay inside the scope and only these end it.
PS_STATEMENT_OPS = frozenset({';', '\n', '&&', '||', '&'})


# `@"` / `@'` opens a here-string; the body ends at a line whose first
# non-blank characters are the closing delimiter.
PS_HERE_OPEN_RE = re.compile(r"@([\"'])[ \t]*\r?\n")


def ps_strip_here_strings(text, literal_only=False, keep_marks=False):
    """Replace here-string bodies with an empty literal, or None if one is open.

    Body text is arbitrary data — it may hold unbalanced quotes, `#`, or
    anything else that would derail the tokenizer — so it never reaches it.
    `literal_only` keeps the expandable (`@"`) form intact for the subexpression
    scan, since PowerShell *does* run a `$(…)` written there; the literal (`@'`)
    form is inert and drops either way. Same split as the bash heredoc handling
    in Q35.

    `keep_marks` keeps the subexpression markers a body holds, appended to the
    empty literal, so a `$(…)` written in an `@"` here-string still lands in
    the word the here-string stood for (Q172).
    """
    out, i = [], 0
    while True:
        m = PS_HERE_OPEN_RE.search(text, i)
        if not m:
            out.append(text[i:])
            return ''.join(out)
        close = re.compile(r"\r?\n[ \t]*" + re.escape(m.group(1)) + r"@")
        e = close.search(text, m.end() - 1)
        if not e:
            return None                       # unterminated -> caller defers
        if literal_only and m.group(1) == '"':
            out.append(text[i:e.end()])
        else:
            out.append(text[i:m.start()])
            out.append("''")
            if keep_marks:
                out.extend(mk.group(0)
                           for mk in MARK_RE.finditer(text, m.end(), e.start()))
        i = e.end()


def _ps_scan_paren(text, start):
    """Index just past the `)` balancing the `(` at `start`, or None.

    Single-quoted runs are opaque. Double-quoted runs are not: PowerShell
    expands `$(…)` inside them, so a nested subexpression is scanned rather than
    skipped — otherwise a `)` in ordinary quoted prose would close the wrong
    paren and truncate the body.
    """
    depth, i, n = 0, start, len(text)
    while i < n:
        c = text[i]
        if c == '`':
            i += 2
            continue
        if c == "'":
            i += 1
            while i < n and text[i] != "'":
                i += 1
            i += 1
            continue
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == '`':
                    i += 2
                    continue
                if text[i] == '$' and i + 1 < n and text[i + 1] == '(':
                    j = _ps_scan_paren(text, i + 1)
                    if j is None:
                        return None
                    i = j
                    continue
                i += 1
            i += 1
            continue
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def ps_subexpressions(text, mark=False):
    """Split `$(…)` / `@(…)` out of `text`.

    Returns `(masked, bodies)`. Each subexpression is replaced by a bare `$` so
    the token that contained it still reads as runtime-expanded, and its body is
    returned for analysis in its own right — the same strictly-friction-adding
    treatment bash command substitutions get, and for the same reason: a guarded
    cmdlet written inside one is invisible to the outer tokenizer.

    `mark` numbers the mask: the `$` is followed by the body's index between
    two `SUBST_MARK`s, so the word it lands in says which body sat there
    (Q172).

    Only the OUTERMOST subexpressions are returned, matching
    `command_substitutions`: a nested `$(… $(…) …)` is found by re-scanning the
    returned body, which `_ps_analyze_command` already does when it recurses.
    Returning descendants here too made that recursion re-flatten them at every
    level, so a body `n` deep was analyzed once per ancestor — 20 nested `$(…)`
    cost a million analyses and about 9 seconds, and a hook that stalls is one
    Claude Code gives up on as a non-blocking error, leaving the guard enforcing
    nothing. (Q64)
    """
    out, bodies, i, n = [], [], 0, len(text)

    def mask():
        return '$%s%d%s' % (SUBST_MARK, len(bodies) - 1, SUBST_MARK) \
            if mark else '$'

    while i < n:
        c = text[i]
        if c == '`':
            out.append(text[i:i + 2])
            i += 2
            continue
        if c == "'":
            j = i + 1
            while j < n and text[j] != "'":
                j += 1
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if c in '$@' and i + 1 < n and text[i + 1] == '(':
            j = _ps_scan_paren(text, i + 1)
            if j is None:
                out.append(c)
                i += 1
                continue
            bodies.append(text[i + 2:j - 1])
            out.append(mask())
            i = j
            continue
        if c == '"':
            j, seg, closed = i + 1, ['"'], False
            while j < n:
                if text[j] == '"':
                    closed = True
                    break
                if text[j] == '`':
                    seg.append(text[j:j + 2])
                    j += 2
                    continue
                if text[j] == '$' and j + 1 < n and text[j + 1] == '(':
                    k = _ps_scan_paren(text, j + 1)
                    if k is None:
                        break
                    bodies.append(text[j + 2:k - 1])
                    seg.append(mask())
                    j = k
                    continue
                seg.append(text[j])
                j += 1
            # Never close the run that the input left open: fabricating the
            # quote here would hand the tokenizer a balanced string, and an
            # unbalanced command has to defer rather than half-parse.
            if closed:
                seg.append('"')
                j += 1
            out.append(''.join(seg))
            i = j
            continue
        out.append(c)
        i += 1
    return ''.join(out), bodies


def ps_tokenize(text):
    """Tokenize a PowerShell command line in argument mode.

    Returns `(kind, value, expandable, quoted)` tuples — kind is 'word', 'op'
    (a command separator) or 'redir' — or None when a quote is left open, which
    defers the whole command.

    `expandable` records a `$` seen outside single quotes: the value is decided
    at runtime, so the caller reports the token rather than resolving it.
    `quoted` records that some part of the value came from quotes, which is what
    stops an array operand (`-Path a,b`) from being split inside a quoted name.
    """
    toks = []
    buf, expandable, quoted, started = [], False, False, False

    def flush():
        if started:
            toks.append(('word', ''.join(buf), expandable, quoted))
        del buf[:]
        return False, False, False

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in ' \t\r':
            expandable, quoted, started = flush()
            i += 1
            continue
        if c == '\n':
            expandable, quoted, started = flush()
            toks.append(('op', '\n', False, False))
            i += 1
            continue
        if c == '#' and not started:                     # line comment
            while i < n and text[i] != '\n':
                i += 1
            continue
        if not started and text.startswith('<#', i):     # block comment
            end = text.find('#>', i + 2)
            i = n if end < 0 else end + 2
            continue
        if c == '`':
            if i + 1 >= n:
                i += 1
                continue
            if text[i + 1] == '\n':                      # line continuation
                i += 2
                continue
            buf.append(text[i + 1])
            started = True
            i += 2
            continue
        if c == "'":
            started, quoted = True, True
            i += 1
            while True:
                if i >= n:
                    return None
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(text[i])
                i += 1
            continue
        if c == '"':
            started, quoted = True, True
            i += 1
            while True:
                if i >= n:
                    return None
                ch = text[i]
                if ch == '`' and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                if ch == '$':
                    expandable = True
                buf.append(ch)
                i += 1
            continue
        if c == '>':
            # `2>` / `*>` glue the stream selector onto the operator; without
            # this the selector flushes as a word and becomes a file operand.
            pending = ''.join(buf)
            if started and not quoted and (pending.isdigit() or pending == '*'):
                op = pending + c
                del buf[:]
                expandable, quoted, started = False, False, False
            else:
                op = c
                expandable, quoted, started = flush()
            i += 1
            if i < n and text[i] == '>':
                op += '>'
                i += 1
            toks.append(('redir', op, False, False))
            continue
        if c in '|&':
            expandable, quoted, started = flush()
            op = c
            if i + 1 < n and text[i + 1] == c:
                op += c
                i += 1
            toks.append(('op', op, False, False))
            i += 1
            continue
        if c in ';(){}':
            # Script-block braces and grouping parens are separators, so a
            # `ForEach-Object { Get-Content … }` body is analyzed as its own
            # command instead of vanishing into the caller's operands.
            expandable, quoted, started = flush()
            toks.append(('op', c, False, False))
            i += 1
            continue
        if c == '$':
            expandable = True
        buf.append(c)
        started = True
        i += 1
    flush()
    return toks


def ps_expand_tilde(tok):
    """Expand a leading `~`, `~/` or `~\\` — PowerShell accepts both separators."""
    if tok == '~' or tok[:2] in ('~/', '~\\'):
        home = resolved_home()
        if home:
            return home if tok == '~' else os.path.join(home, tok[2:])
    return tok


def ps_is_absolute(p):
    """True for the path forms PowerShell resolves without the current directory:
    drive-qualified (`C:\\x`), UNC (`\\\\host\\share`), and root-relative."""
    return bool(DRIVE_PREFIX_RE.match(p)) or p.startswith('\\') \
        or p.startswith('/')


def ps_realpath(p, cwd):
    """Resolve a PowerShell path token to a comparable absolute path.

    No :func:`msys_to_native` pass, for the reason ``resolve_native_path`` gives:
    the guard has to agree with the tool whose call it is judging. That mount
    table is Git Bash's, and PowerShell has never heard of it — a leading slash
    there is the root of the current drive, not `/c/…` or `%TMP%`.
    """
    full = p if ps_is_absolute(p) else os.path.join(cwd, p)
    if DRIVE_PATHS:
        return os.path.realpath(full)
    # The PowerShell tool only exists on Windows, so a non-drive host here means
    # the test suite. `os.path` does not consider `C:\x` absolute on POSIX, and
    # handing it to realpath would resolve it against the process directory and
    # land it INSIDE the project root — the fixture would then assert a silent
    # allow and call it a pass. Normalize the native forms lexically instead; no
    # POSIX root can contain a drive-qualified or UNC path. The test runs after
    # the join, so a relative operand read under a tracked `Set-Location C:\…`
    # is caught too.
    if DRIVE_PREFIX_RE.match(full) or full.startswith('\\'):
        return os.path.normpath(full.replace('\\', '/'))
    return os.path.realpath(full)


def ps_entry_realpath(p, cwd):
    """`ps_realpath` with the final component left unresolved (Q76).

    An entry operand names a directory entry, so resolving its last component
    reports a file the cmdlet never touches: `Remove-Item ./link` unlinks the
    link and cannot reach the target. Everything above it still resolves, which
    is what keeps a *directory* link in the middle of the path honest —
    `Remove-Item ./dirlink/x` still lands on the real file inside whatever
    `dirlink` names.

    Identical to `ps_realpath` when the last component is not a symlink, so no
    ordinary path moves; identical on a drive-qualified path too, where
    resolution is lexical and no link can be followed anyway. A trailing
    separator, `.` and `..` all name a directory rather than an entry within
    one, and fall back.
    """
    full = p if ps_is_absolute(p) else os.path.join(cwd, p)
    head, tail = os.path.split(full.replace('\\', '/'))
    if not tail or tail in (os.curdir, os.pardir):
        return ps_realpath(p, cwd)
    return os.path.join(ps_realpath(head or os.curdir, cwd), tail)


def ps_resolve_param(name, spec):
    """Resolve a parameter name the way PowerShell does — exact match, else an
    unambiguous prefix. An ambiguous or unknown name falls back to itself, where
    it reads as a switch: the value behind it stays a positional operand and
    still gets checked, which is the safe direction to be wrong in."""
    if name in spec['names']:
        return name
    hits = [k for k in spec['names'] if k.startswith(name)]
    return hits[0] if len(hits) == 1 else name


def _ps_is_param(val, exp):
    """True when an argument token is a parameter name rather than an operand.

    A leading `-` followed by a digit or a `.` is a negative number, and an
    expandable token is a value the hook cannot read as a name.
    """
    return len(val) > 1 and val[0] == '-' and not exp \
        and not val[1].isdigit() and val[1] != '.'


def ps_new_item_makes_link(args, spec):
    """True when a `New-Item` could be creating a link, so `-Value`/`-Target`
    names a path rather than the new file's content.

    False only where `-ItemType` resolves unambiguously to a content type: it is
    a prefix of `File` or `Directory` and of no link type, which is how
    PowerShell's own abbreviation reads (`-ItemType d`). Absent `-ItemType` is
    False too -- the FileSystem provider cannot create a link without one, so
    there is nothing uncertain about that case.

    Everything else is True, including an `-ItemType $t` the hook cannot expand.
    See PS_NEW_ITEM_CONTENT_TYPES for why that direction.

    The scan does not consume other parameters' values, so a value that is
    itself spelled `-ItemType` would be read as the parameter. That reads a
    content type as a link, which costs a prompt rather than a miss.
    """
    i, n = 0, len(args)
    while i < n:
        _, val, exp, _quoted = args[i]
        if val == '--%':
            break                       # stop-parsing: the rest is verbatim
        if _ps_is_param(val, exp):
            name, attached = val[1:], None
            if ':' in name:
                name, attached = name.split(':', 1)
            if ps_resolve_param(name.lower(), spec) in ('itemtype', 'type'):
                if attached is None:
                    if i + 1 >= n:
                        return True     # `-ItemType` with nothing after it
                    _, attached, vexp, _q = args[i + 1]
                    if vexp:
                        return True     # unexpandable -> treat as a link
                v = attached.lower()
                return not (v and any(t.startswith(v)
                                      for t in PS_NEW_ITEM_CONTENT_TYPES)
                            and not any(t.startswith(v)
                                        for t in PS_NEW_ITEM_LINK_TYPES))
        i += 1
    return False


def ps_new_item_is_symlink(args, spec):
    """True when `-ItemType` resolves unambiguously to `SymbolicLink`: a prefix
    of it and of no other item type. An unreadable or absent type is False, as
    is `Junction`, so both keep the link row's write judgement (Q208)."""
    types = PS_NEW_ITEM_CONTENT_TYPES + PS_NEW_ITEM_LINK_TYPES
    for i, (_, val, exp, _quoted) in enumerate(args):
        if val == '--%':
            break
        if not _ps_is_param(val, exp):
            continue
        name, attached = val[1:], None
        if ':' in name:
            name, attached = name.split(':', 1)
        if ps_resolve_param(name.lower(), spec) not in ('itemtype', 'type'):
            continue
        if attached is None:
            if i + 1 >= len(args) or args[i + 1][2]:
                return False
            attached = args[i + 1][1]
        v = attached.lower()
        return bool(v) and [t for t in types if t.startswith(v)] \
            == ['symboliclink']
    return False


def ps_symlink_target_is_read(args, spec, bound, ctx, cwd, cwd_unknown):
    """True when a `New-Item -ItemType SymbolicLink`'s target may be judged as
    a read: the link's own path is blocked, so the command prompts on it
    anyway (Q208). Not where `-Name` puts the link under `-Path`, or where
    `-Path` is an existing directory, since the hook then has no path for the
    link. The caller also requires the segment to be the whole string,
    because this frontend has no staging to catch a later write through it.
    """
    for _, val, exp, _quoted in args:
        if _ps_is_param(val, exp) and ps_resolve_param(
                val[1:].split(':', 1)[0].lower(), spec) == 'name':
            return False
    links = [b for b in bound if b[3] == 'write']
    if not links:
        return False
    for tok, exp, quoted, _role, _entry in links:
        if exp or cwd_unknown:
            return False
        for part in ps_path_parts(tok, quoted):
            if os.path.isdir(ps_entry_realpath(ps_expand_tilde(part), cwd)):
                return False
    return bool(ps_file_offenders(
        [b[:4] + (True,) for b in links], ctx, cwd, cwd_unknown))


def ps_bind_args(args, spec):
    """Bind a segment's argument tokens to file roles.

    Returns `(token, expandable, quoted, role, entry)` for each operand that
    names a file — role being 'read' or 'write', and `entry` True where the
    parameter it bound to names a directory entry rather than the contents of
    what it points at (Q76).

    Two passes, because PowerShell binds by name first and only then fills the
    positional slots that are still free. `Select-String -Pattern foo <file>`
    puts the file in slot 1 (-Path) however the two are ordered; a single
    left-to-right pass would hand it slot 0 (-Pattern), classify a real read as
    a non-file operand, and allow it silently.
    """
    # `-Recurse` used to withdraw entry treatment for the whole segment, on the
    # premise that a recursive delete might walk into what a directory link
    # points at. It does not: `Remove-Item -Recurse` unlinks the entry and
    # leaves the target's directory and file intact, on both hosts and for both
    # link kinds. Measured in CI run 32692159539 by
    # `tests/test_windows_link_semantics.py` -- eight observations, all `rc=0`
    # with the target intact, and an inverted copy of each assertion went red on
    # the same run (Q114). So `-Recurse` takes the entry role like any other
    # operand, and `Remove-Item -Recurse ./dirlink` matches `rm -rf ./dirlink`.
    named, positionals, bound, i, n = [], [], set(), 0, len(args)
    while i < n:
        _, val, exp, quoted = args[i]
        if val == '--%':
            break                       # stop-parsing: the rest is verbatim
        if _ps_is_param(val, exp):
            name, attached = val[1:], None
            if ':' in name:             # `-Path:C:\x` binds without a space
                name, attached = name.split(':', 1)
            key = ps_resolve_param(name.lower(), spec)
            role = spec['files'].get(key)
            if role:
                # -Path and -LiteralPath are alternates for one slot, so
                # binding either has to close it.
                bound.update(k for k, v in spec['files'].items() if v == role)
                is_entry = key in spec['entry']
                if attached is not None:
                    named.append((attached, exp, quoted, role, is_entry))
                elif i + 1 < n:
                    _, nval, nexp, nquoted = args[i + 1]
                    named.append((nval, nexp, nquoted, role, is_entry))
                    i += 1
            else:
                bound.add(key)
                if key in spec['consume'] and attached is None:
                    i += 1
            i += 1
            continue
        positionals.append((val, exp, quoted))
        i += 1

    slots, pos = spec['positional'], 0
    for val, exp, quoted in positionals:
        while pos < len(slots) and slots[pos] in bound:
            pos += 1
        # Operands past the last slot repeat it — that is what makes -Path's
        # array binding (`Remove-Item a b c`) come out right.
        slot = slots[pos] if pos < len(slots) else (slots[-1] if slots else None)
        pos += 1
        role = spec['files'].get(slot)
        if role:
            named.append((val, exp, quoted, role, slot in spec['entry']))
    return named


def ps_path_parts(tok, quoted):
    """Split an unquoted comma-joined array operand (`-Path a,b`) into paths.

    Left whole when quoted, so a filename that genuinely contains a comma keeps
    its name. Splitting an unquoted one is the safe direction: `-Path a,C:\\out`
    checked as a single token would resolve cwd-relative and allow.
    """
    if not quoted and ',' in tok:
        return [p for p in tok.split(',') if p]
    return [tok]


def ps_apply_location(words, cwd, cwd_unknown):
    """Follow a Set-Location/Push-Location so later relative operands resolve
    against the right directory. Anything the hook can't follow — a bare `cd`,
    `cd -`, a `$var` target, `Pop-Location` — drops tracking, which turns later
    relative operands into 'untracked' offenders rather than silent allows."""
    name = PS_ALIASES.get(words[0][1].lower(), words[0][1].lower())
    if name == 'pop-location':
        return cwd, True
    targets = [b for b in ps_bind_args(words[1:], PS_LOCATION_SPEC)
               if b[3] == 'read']
    if len(targets) != 1:
        return cwd, True
    tok, exp, _, _, _entry = targets[0]
    if exp or tok in ('-', '+'):
        return cwd, True
    p = ps_expand_tilde(tok)
    if p.startswith('~'):
        return cwd, True
    if not ps_is_absolute(p) and cwd_unknown:
        return cwd, True
    return ps_realpath(p, cwd), False


def ps_strip_head(words):
    """Drop an assignment prefix or the dot-source operator, so the command word
    is at index 0 — `$out = Get-Content …` heads on Get-Content."""
    if words and words[0][1].startswith('$'):
        if len(words) > 1 and words[1][1] == '=':
            words = words[2:]
        elif words[0][1].endswith('='):
            words = words[1:]
    if words and words[0][1] == '.':        # dot-source operator
        words = words[1:]
    return words


# PowerShell resolves a command name case-insensitively, and Windows spells an
# interpreter with an extension, so `Python3.exe` and `python3` are one command.
# Mapping a token back to the canonical spelling lets the PowerShell frontend
# reuse `interp_code_source`'s sets instead of keeping case-folded copies that
# would drift from them (Q73).
_PS_INTERP_CANON = {c.lower(): c for c in
                    (INTERP_CMDS | SHELL_C_CMDS | LOCAL_SHELL_WRAPPERS)}

# Extensions PATHEXT makes optional at the prompt. Dropping them can only widen
# what counts as an interpreter, and a wider reading costs a defer where a
# narrower one costs a silent `allow` -- the same direction the bash side takes
# on an ambiguous short-option cluster.
_PS_EXEC_SUFFIXES = ('.exe', '.cmd', '.bat', '.com')


def ps_command_name(tok):
    """Reduce a PowerShell command token to the name to match a command set on.

    Splits on both separators -- PowerShell accepts either, and `os.path` splits
    a backslash only when the host is Windows, which the test suite is not --
    then folds case and drops a PATHEXT suffix. A token matching no known
    command name comes back merely lowercased, so the caller's own set lookup
    decides -- this narrows nothing on its own.
    """
    base = tok.replace('\\', '/').rsplit('/', 1)[-1].lower()
    for suf in _PS_EXEC_SUFFIXES:
        if base.endswith(suf):
            base = base[:-len(suf)]
            break
    return _PS_INTERP_CANON.get(base, base)


def ps_pid_list(tok):
    """True when `tok` is a literal pid or a comma-joined list of them."""
    return all(p.isdigit() for p in tok.split(','))


def ps_classify_kill(words):
    """Classify a `Stop-Process` segment, or None when it isn't one.

    Returns `(mode, selectors)` with mode 'pid' (every selector is a literal
    process id — nothing to guard), 'name' (`-Name` was used, which no anchor can
    rescue), or 'other' (anchorable by the rest of the statement).

    An `-Id` value carrying a `$` is NOT the pid case: after `$p = Get-Process
    -Name node`, `Stop-Process -Id $p.Id` is host-wide and the hook can't see the
    difference. Only literal digits count.
    """
    if not words:
        return None
    name = PS_ALIASES.get(words[0][1].lower(), words[0][1].lower())
    if name not in PS_KILL_CMDS:
        return None
    kinds, selectors = set(), []

    def take(key, val, exp):
        if key == 'id' and not exp and ps_pid_list(val):
            kinds.add('pid')
            return
        kinds.add('name' if key == 'name' else 'other')
        selectors.append(val)

    i, n, verbatim = 1, len(words), False
    while i < n:
        _, val, exp, _ = words[i]
        if val == '--%':
            # Stop-parsing: the tail goes to the target verbatim, so the hook
            # reads it as selection it cannot vouch for rather than as flags.
            verbatim = True
            i += 1
            continue
        if not verbatim and len(val) > 1 and val[0] == '-' and not exp \
                and not val[1].isdigit() and val[1] != '.':
            pname, attached = val[1:], None
            if ':' in pname:              # `-Name:node` binds without a space
                pname, attached = pname.split(':', 1)
            key = ps_resolve_param(pname.lower(), PS_KILL_SPEC)
            if key in PS_KILL_SELECTORS:
                if attached is not None:
                    take(key, attached, exp)
                elif i + 1 < n:
                    take(key, words[i + 1][1], words[i + 1][2])
                    i += 1
            elif key in PS_KILL_SPEC['consume'] and attached is None:
                i += 1                    # an ordinary value-taking parameter
            i += 1
            continue
        take('id', val, exp)              # positional 0 is -Id, else -InputObject
        i += 1

    if 'name' in kinds:
        return 'name', selectors
    if 'other' in kinds or not kinds:     # no selector at all -> pipeline input
        return 'other', selectors
    return 'pid', selectors


def ps_kill_operand_anchored(tok, expandable, anchor):
    """True when statement token `tok` pins a `Stop-Process` to this workspace.

    Same anchor as the bash side — the project root's directory name as a whole
    path component — with PowerShell's resolution rules in front of it. The
    tokenizer's `expandable` flag stands in for `EXPANSION_RE`: `ps_subexpressions`
    has already reduced a `$(…)` to a bare `$`, and PowerShell decides at runtime
    where `$env:USERPROFILE\\repo\\bin` lands, so the `\\repo\\` in it proves
    nothing.
    """
    if anchor is None or expandable:
        return False
    p = ps_expand_tilde(tok)
    if p.startswith('~'):
        return False
    return anchor.search(p) is not None


def ps_statement_kills(segments, ctx):
    """Offenders for the unanchored `Stop-Process` calls in one statement, and
    whether the statement signalled a process at all.

    `segments` is the statement's pipeline segments, each a token list. The
    anchor is looked for across all of them because the anchored rewrite is a
    pipeline (see PS_STATEMENT_OPS). A `-Name` kill is exempt from that scan —
    no amount of surrounding text scopes a bare process name to this workspace.

    The signal counts a kill that earns no offender — one by literal pid, or
    one the anchor cleared — because suppressing the caller's blanket `allow`
    is exactly what those cases need (Q59). It is the killing command's name
    rather than a flag, because `escalate_suppression` decides on which
    construct suppressed, not merely that one did. (Q74)

    A `taskkill` segment is judged here too, but on its OWN tokens: it reads no
    pipeline, so an anchor upstream of it selects nothing it kills. It shares
    this function only so one place answers "did this statement signal" (Q58).
    """
    kills, signal, offenders = [], None, []
    for seg in segments:
        words = ps_strip_head([t for t in seg if t[0] == 'word'])
        tk = classify_taskkill([w[1] for w in words])
        if tk is not None:
            signal = signal or 'taskkill'
            offenders.extend(ps_taskkill_offenders(words, tk, ctx))
            continue
        kl = ps_classify_kill(words)
        if kl is None:
            continue
        signal = signal or 'Stop-Process'
        if kl[0] != 'pid':
            kills.append(kl)
    if not kills:
        return offenders, signal
    anchored = any(ps_kill_operand_anchored(t[1], t[2], ctx.kill_anchor)
                   for seg in segments for t in seg if t[0] == 'word')
    offenders += [('Stop-Process', 'kill',
                   {'cmd': 'Stop-Process', 'root': ctx.proj, 'shell': 'powershell',
                    'pattern': ' '.join(selectors) or None})
                  for mode, selectors in kills if mode == 'name' or not anchored]
    return offenders, signal


def ps_taskkill_offenders(words, tk, ctx):
    """Offenders for a `taskkill` segment already classified as `tk`.

    The bash frontend runs the same rule over the same operands; only the
    resolution differs, so the anchor check is PowerShell's and the verdict is
    identical for a given command.
    """
    mode, idx = tk
    if mode == 'pid' or any(
            ps_kill_operand_anchored(words[i][1], words[i][2], ctx.kill_anchor)
            for i in idx):
        return []
    return [(words[0][1], 'kill',
             {'cmd': 'taskkill', 'root': ctx.proj, 'shell': 'powershell',
              'pattern': ' '.join(words[i][1] for i in idx) or None})]


def ps_analyze_segment(tokens, ctx, cwd, cwd_unknown, alone=False):
    """Analyze one pipeline segment. Returns `(offenders, guarded, signal, cwd,
    cwd_unknown)` — the trailing pair carries location tracking to the next
    segment in the chain, and `signal` withholds `allow` for the whole string
    the way a kill does."""
    files, words, i, n = [], [], 0, len(tokens)
    while i < n:
        kind = tokens[i][0]
        if kind == 'redir':
            # A redirect target is a shell-level write, honored whatever the
            # command word is — same as the bash side (Q26).
            if i + 1 < n and tokens[i + 1][0] == 'word':
                _, val, exp, quoted = tokens[i + 1]
                files.append((val, exp, quoted, 'write', False))
                i += 2
                continue
            i += 1
            continue
        words.append(tokens[i])
        i += 1

    words = ps_strip_head(words)
    guarded = False
    if words:
        name = PS_ALIASES.get(words[0][1].lower(), words[0][1].lower())
        if name in PS_LOCATION_CMDS:
            cwd, cwd_unknown = ps_apply_location(words, cwd, cwd_unknown)
        else:
            spec = PS_SPEC.get(name)
            if spec is not None:
                # `New-Item` is the one row whose operand roles depend on
                # another parameter's value: `-Value`/`-Target` is a path for a
                # link and content for anything else (Q103). Both specs carry
                # the same `names`, so parameter resolution is unaffected by
                # which one is in hand when `-ItemType` is read.
                if name == 'new-item' \
                        and ps_new_item_makes_link(words[1:], spec):
                    spec = PS_NEW_ITEM_LINK_SPEC
                    if ps_new_item_is_symlink(words[1:], spec):
                        spec = PS_NEW_ITEM_SYMLINK_SPEC
                guarded = True
                bound = ps_bind_args(words[1:], spec)
                if spec is PS_NEW_ITEM_SYMLINK_SPEC and not (
                        alone and ps_symlink_target_is_read(
                            words[1:], spec, bound, ctx, cwd, cwd_unknown)):
                    bound = [b[:3] + ('write',) + b[4:] for b in bound]
                files.extend(bound)

    signal = None
    if words:
        # Same suppression the bash side applies, on the same question: `allow`
        # speaks for the WHOLE string, so a clean `Get-Content` must not vouch
        # for interpreter code sharing it. Named rather than flagged so
        # `escalate_suppression` can weigh this construct separately from a
        # kill's: under the default scope the interpreter signal keeps
        # deferring in every mode, exactly as it did before Q74.
        src = interp_code_source([w[1] for w in words], name=ps_command_name)
        if src is not None:
            kind, toks = src
            if kind == 'inline':
                signal = INTERPRETER_SIGNAL
            for tok in toks:
                # A script operand is a file the interpreter reads, so it is
                # checked like any other read, and repo-resident code still
                # vouches -- exempting it is what keeps this from costing far
                # more friction than it buys. Only a path that resolves INSIDE
                # the workspace vouches: an exempt prefix earns silence, not the
                # hook's word for everything else in the string.
                exp, quoted = next(((w[2], w[3]) for w in words if w[1] == tok),
                                   (False, False))
                files.append((tok, exp, quoted, 'read', False))
                if not ps_operand_inside(tok, exp, quoted, ctx, cwd,
                                         cwd_unknown):
                    signal = INTERPRETER_SIGNAL

    offenders = ps_file_offenders(files, ctx, cwd, cwd_unknown)
    return offenders, guarded, signal, cwd, cwd_unknown


def ps_operand_inside(tok, exp, quoted, ctx, cwd, cwd_unknown):
    """True when every path part of `tok` resolves inside the project root.

    Deliberately stricter than "raised no offender": a read under an exempt
    prefix raises none either, and an exemption is a reason to stay quiet about
    that path rather than a reason to vouch for the rest of the string.
    """
    if exp:
        return False
    parts = ps_path_parts(tok, quoted)
    if not parts:
        return False
    for part in parts:
        p = ps_expand_tilde(part)
        if p.startswith('~'):
            return False
        if not ps_is_absolute(p) and cwd_unknown:
            return False
        if path_is_outside(ps_realpath(p, cwd), ctx.proj):
            return False
    return True


def ps_file_offenders(files, ctx, cwd, cwd_unknown):
    """Resolve bound file operands to offenders, one entry per path part."""
    offenders = []
    for tok, exp, quoted, role, entry in files:
        if exp:
            offenders.append((tok, 'expand', None))
            continue
        for part in ps_path_parts(tok, quoted):
            p = ps_expand_tilde(part)
            if p.startswith('~'):
                offenders.append((part, 'expand', None))
                continue
            if not ps_is_absolute(p) and cwd_unknown:
                offenders.append((part, 'untracked', None))
                continue
            rp = ps_entry_realpath(p, cwd) if entry else ps_realpath(p, cwd)
            res = classify_outside(rp, ctx, is_read=(role == 'read'))
            if res is not None:
                disp = part if ps_is_absolute(part) \
                    else offender_display(part, rp)
                offenders.append((disp, res[0], res[1]))
    return offenders


def ps_analyze_command(cmd, ctx, base_cwd, depth=0, suppressed=None):
    """Analyze a PowerShell command string. Returns `(offenders, guarded)`,
    matching `analyze_command`'s contract so the two frontends share the
    emit logic below.

    `guarded` is cleared when anything in the string signals a process, for the
    reason the bash side clears it: `allow` speaks for the WHOLE string and
    short-circuits the user's own permission settings, so a clean `Get-Content`
    must never speak for a `Stop-Process` sharing the string with it — including
    the kills the decision layer had no cause to deny, by literal pid or
    anchored. Those defer instead, which is the posture an anchored kill on its
    own already gets. (Q59)

    ``suppressed`` is the same out-parameter :func:`analyze_command` takes, and
    carries the same reading: what cleared `guarded`, so the emit site can tell
    a withheld verdict from having nothing to say. (Q74)
    """
    offenders, guarded, signal, seen = _ps_analyze_command(
        cmd, ctx, base_cwd, depth)
    if suppressed is not None and signal and (
            guarded or seen and signal != INTERPRETER_SIGNAL):
        suppressed.append(signal)
    return offenders, guarded and not signal


def ps_subexpression_marks(expandable_text, toks):
    """Which subexpression bodies each token in `toks` holds, or None.

    The bodies come from scanning `expandable_text` and the tokens from a
    second scan over a differently stripped string (Q172), so an index into one
    is not an index into the other. This re-scans `expandable_text` with the
    mask numbered, strips its here-strings keeping the numbers, and tokenizes
    that. The numbers are trusted only when the result, with them taken out, is
    `toks` token for token; any disagreement returns None and every body is
    analysed where the string started, or with the cwd unknown once a
    `Set-Location` has moved it (Q266).
    """
    if SUBST_MARK in expandable_text:
        return None
    marked = ps_strip_here_strings(ps_subexpressions(expandable_text, True)[0],
                                   keep_marks=True)
    mtoks = None if marked is None else ps_tokenize(marked)
    if mtoks is None or len(mtoks) != len(toks):
        return None
    out = []
    for tok, mtok in zip(toks, mtoks):
        if (mtok[0], MARK_RE.sub('', mtok[1])) + mtok[2:] != tuple(tok):
            return None
        out.append([int(b) for b in MARK_RE.findall(mtok[1])])
    return out


def _ps_analyze_command(cmd, ctx, base_cwd, depth=0, base_cwd_unknown=False):
    """Analyze one PowerShell string; returns `(offenders, guarded, signal,
    seen)`, where `seen` is `guarded` with the bodies counted in, as
    `KillFacts.guarded` is."""
    if not cmd.strip():
        return [], False, None, False
    expandable_text = ps_strip_here_strings(cmd, literal_only=True)
    stripped = ps_strip_here_strings(cmd)
    if expandable_text is None or stripped is None:
        return [], False, None, False         # open here-string -> defer
    bodies = ps_subexpressions(expandable_text)[1]
    toks = ps_tokenize(ps_subexpressions(stripped)[0])
    if toks is None:
        return [], False, None, False         # open quote -> defer

    # A relative path inside a subexpression resolves where the subexpression
    # sits, which a `Set-Location` earlier in the string has already moved --
    # the bash side's Q169, on this frontend. A body the marks cannot place
    # keeps the cwd the string started in, unless the walk below moves it.
    marks = ps_subexpression_marks(expandable_text, toks)
    sub_cwd = [(base_cwd, base_cwd_unknown)] * len(bodies)
    moved = False

    offenders, guarded, signal = [], False, None
    cwd, cwd_unknown, seg, stmt = base_cwd, base_cwd_unknown, [], []
    # One segment and nothing nested: the only shape where no later write can
    # go through a link this string creates (Q208).
    alone = depth == 0 and not bodies \
        and not any(t[0] == 'op' for t in toks)
    for at, tok in enumerate(toks + [('op', ';', False, False)]):
        if tok[0] == 'op':
            if seg:
                # Read before this segment's own location change: a
                # subexpression is evaluated to build the arguments the
                # `Set-Location` then runs with.
                for b in (b for j in range(at - len(seg), at)
                          for b in (marks[j] if marks else ())):
                    if b < len(sub_cwd):
                        sub_cwd[b] = (cwd, cwd_unknown)
                off, g, sig, cwd, cwd_unknown = ps_analyze_segment(
                    seg, ctx, cwd, cwd_unknown, alone)
                moved = moved or (cwd, cwd_unknown) != (base_cwd,
                                                        base_cwd_unknown)
                offenders.extend(off)
                guarded = guarded or g
                signal = merge_nested_signal(signal, sig)
                stmt.append(seg)
            seg = []
            # A kill never sets `guarded` itself, and clears anyone else's: an
            # anchored one defers rather than emitting `allow`, leaving the
            # user's own permission settings to have their say on a destructive
            # command.
            if tok[1] in PS_STATEMENT_OPS:
                off, sig = ps_statement_kills(stmt, ctx)
                offenders.extend(off)
                signal = merge_nested_signal(signal, sig)
                stmt = []
        else:
            seg.append(tok)

    # Subexpression bodies contribute offenders only — a clean guarded cmdlet
    # inside one never flips a deferring outer command into an `allow`. Their
    # signal DOES fold up, because `ps_subexpressions` masks the body out of the
    # outer text entirely: in `Get-Content .\in.txt; $(Stop-Process -Id 1234)`
    # the two halves sit on opposite sides of this recursion, and neither is an
    # offender on its own.
    #
    # Marks that could not be placed leave every body at the cwd the string
    # started in, which is wrong once a `Set-Location` has moved it, so then no
    # body's cwd is known (Q266).
    if marks is None and moved:
        sub_cwd = [(base_cwd, True)] * len(bodies)
    seen = guarded
    if depth < MAX_SUBST_DEPTH:
        for body, (b_cwd, b_unknown) in zip(bodies, sub_cwd):
            sub_off, _, sub_sig, sub_seen = _ps_analyze_command(
                body, ctx, b_cwd, depth + 1, b_unknown)
            offenders.extend(sub_off)
            signal = merge_nested_signal(signal, sub_sig)
            seen = seen or sub_seen
    return offenders, guarded, signal, seen


def handle_powershell(data):
    """Guard the PowerShell shell tool.

    A missing command field is NOT treated as ordinary uncertainty. The field
    name comes from the installed binary rather than from documented schema
    (see docs/plan/q51-powershell-tool.md), so deferring on its absence would be
    indistinguishable from the wiring bug it would be hiding — a guard that
    reports itself active and enforces nothing, the exact failure
    run-python-hook.cmd exists to prevent. That case asks, and says why.
    """
    ti = data.get('tool_input')
    if not isinstance(ti, dict) or not isinstance(ti.get('command'), str):
        finish("ask", ATTRIBUTION + "could not read the PowerShell tool's "
                    "command (tool_input.command), so nothing about this "
                    "command's file access was checked. Approve only if you "
                    "have read the command yourself, and please report this — "
                    "the guard is meant to check every shell command.", [], data)
        return
    cmd = ti['command']
    if not cmd.strip():
        return
    # `cmd` is deliberately NOT passed: PowerShell has no `NAME=value cmd`
    # prefix form, so reading one off this string would grant an override on a
    # token that is a positional there. `prefixable` is None rather than the
    # file tools' False: a Bash re-issue of a cmdlet defers, so these denies
    # name the operator's route instead (Q315).
    ctx = build_context(data)._replace(prefixable=None)
    suppressed = []
    outside, guarded = ps_analyze_command(cmd, ctx, ctx.cwd,
                                          suppressed=suppressed)
    if not outside and not guarded:
        esc = escalate_suppression(suppressed[0] if suppressed else None,
                                   data.get("permission_mode"),
                                   ctx.override, ctx.prefixable)
        if esc is not None:
            finish(esc[0], esc[1], [], data)
        return
    if outside:
        bypass = data.get("permission_mode") == "bypassPermissions"
        decision, reason = decide(outside, ctx, bypass)
    elif data.get("permission_mode") in ALLOW_DEFERS_MODES:
        return
    else:
        decision, reason = "allow", "Guarded cmdlets target workspace only"
    finish(decision, reason, outside, data)


def _real_dir(path):
    """Realpath of ``path`` when it is a directory and not itself a symlink,
    else None. A linked root would let one ``ln -s`` move the exemption onto
    any directory, the laundering :func:`installed_skill_targets` refuses."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            return os.path.realpath(path)
    except OSError:
        pass
    return None


@functools.lru_cache(maxsize=None)
def installed_read_trees(tmp_root):
    """Read-only trees written by Claude Code rather than by anything in a
    session, beside :func:`claude_code_dirs` (Q311):

    * ``<tmp_root>/bundled-skills/``, where Claude Code unpacks the skills it
      ships. It carries no session id, so neither temp exemption reaches it.
    * ``~/Library/Application Support/Claude/side-session-notes/``, the desktop
      app's shared notes folder. The app adds it to the session as a working
      directory, but the hook input names no additional directories (checked
      against 2.1.308), so the guard cannot learn that from the payload.
      Writes are exempt inside its run folders (:func:`is_notes_run_path`).

    Resolved lazily, once per process, only for a read that would otherwise ask.
    """
    bundled = _real_dir(os.path.join(tmp_root, 'bundled-skills'))
    return tuple(rp for rp in (bundled, side_session_notes_root()) if rp)


@functools.lru_cache(maxsize=None)
def side_session_notes_root():
    """Realpath of the desktop app's shared notes folder, or None."""
    home = resolved_home()
    return home and _real_dir(os.path.join(
        home, 'Library', 'Application Support', 'Claude',
        'side-session-notes'))


def is_notes_run_path(rp):
    """True when resolved path ``rp`` is strictly inside an existing run folder,
    ``side-session-notes/<run>/...``.

    The root and a run folder itself are not, so deleting or replacing either
    still asks. Nor is a path holding a pattern or a brace: ``realpath`` cannot
    resolve one, and it can stand for a link leading out or, as in
    ``<run>/{,x}``, for the run folder.
    """
    root = side_session_notes_root()
    if not root or not rp.startswith(root + os.sep):
        return False
    run, _, rest = rp[len(root) + 1:].partition(os.sep)
    return bool(rest) and not any(c in rest for c in '*?[{}') \
        and _real_dir(os.path.join(root, run)) is not None


def is_notes_run_folder(rp):
    """True when resolved path ``rp`` is an existing run folder itself."""
    root = side_session_notes_root()
    return bool(root) and os.path.dirname(rp) == root \
        and _real_dir(rp) is not None


def main():
    data = json.load(sys.stdin)
    # PostToolUse exists only to record an approval, so with grants off there is
    # nothing for it to do -- and a PostToolUse hook must never emit a decision.
    if data.get('hook_event_name') == 'PostToolUse' \
            and not session_grants_enabled():
        return
    tool = data.get('tool_name') or ''
    # PowerShell is checked FIRST and never falls through. The default branch is
    # Bash handling, and routing a PowerShell command into the POSIX tokenizer
    # is the silent-allow the section above exists to avoid.
    if tool == 'PowerShell':
        handle_powershell(data)
    elif tool in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
        handle_edit(data)
    elif tool in ('Read', 'Grep', 'Glob'):
        handle_read_tool(data)
    else:
        # Absent tool_name (older CLIs) -> Bash handling, preserving the
        # original behavior.
        handle_bash(data)


if __name__ == "__main__":
    stricter_reading(main)
