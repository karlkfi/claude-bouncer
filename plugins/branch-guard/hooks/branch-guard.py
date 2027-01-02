#!/usr/bin/env python3
"""branch-guard: a Claude Code PreToolUse hook.

Reduces git/branch-related approval prompts while keeping a human in the loop
for anything that touches a protected branch (main/master) or is destructive.
For Bash `git`/`gh` commands it emits a per-command decision:

  allow  — safe to auto-approve (read-only git/gh, staging, branch creation,
           fetch, a commit/push of a feature/worktree branch, …);
  ask    — confirm first (commit/edit/push to a protected branch, or a
           destructive command like `reset --hard`, `clean -f`);
  (none) — defer: emit nothing, so the normal permission flow applies.

`git branch` is classified by what the session OWNS rather than by how
destructive the verb looks (`classify_branch`). A target is in bounds when it is
recoverable — its tip is reachable from a remote-tracking ref or a local
integration branch (RECOVERY_REF_PATTERNS), so the worst case is a
`git reset --hard <sha>` — and private, meaning not in the protected set. A
force form has one more way to be in bounds: when every commit the ref move
would orphan is a merge that `git merge-tree` reproduces from its parents, the
branch holds nothing original to lose (`orphans_only_reproducible_merges`), and
likewise when every one has a patch-equivalent on a remote, which is what a
rebased and republished branch leaves (`orphans_republished`). This
only ever relaxes a would-be `ask` into an `allow`, and only on proof from a
local git query: a working tree the hook can't name (a `--git-dir`, a `cd` it
can't follow), an unreachable git, or a branch that won't resolve all keep
asking. The non-force spellings need no query, because git already enforces the
same check (`-d` refuses unmerged work; `-m`/`-c` refuse an existing
destination), so only `-D`/`-M`/`-C`/`-f` are probed.

A repository wholly inside this session's own scratchpad is in bounds whatever
its branch (`stays_in_own_scratch`): the most a local command can lose there is
unpushed work in a throwaway. A linked worktree of a repository elsewhere is
not one, and neither is a push that leaves the scratchpad.

A command is auto-approved only when EVERY segment in it is recognized-safe — a
git/gh invocation classified `allow`, a read-only pager piped after one
(`git log | head`), or a side-effect-free label/no-op (`echo "---"`) — so a
non-git command can't ride along into an approval (`git status && rm -rf foo`
defers rather than allows). A segment that writes a file via an output redirect
(`git log > f`, `echo x > f`) is downgraded out of `allow` for the same reason.
A command/process substitution (`` `…` ``, `$(…)`, `<(…)`) likewise downgrades a
would-be `allow` to defer — except a small registry of provably pure ones
(`$(git rev-parse --show-toplevel)`, `$(git branch --show-current)`, `$(pwd)`),
which are treated as substitution-free so idioms like
`gh pr view "$(git branch --show-current)"` stay auto-approvable.

Heredoc bodies are dropped before lexing (`strip_heredocs`) so their (data)
contents aren't parsed as command segments — a `git commit -F- <<'EOF' … EOF`
stays auto-approvable instead of deferring on the body's foreign-looking lines.
An unquoted-delimiter body that the shell would expand (a command substitution
in it runs) is kept in the stream so the substitution guard still defers.

Also guards file edits (Edit/Write/MultiEdit/NotebookEdit) against the branch of
the file's own repository — except for a gitignored path, which holds no branch
contents to protect (`path_is_ignored`) — and `git push` according to
BRANCH_GUARD_PUSH_POLICY.

A push the policy would auto-approve is checked once more, for whether the base
has moved into the same LINES this branch edits (`push_overlap`). It is in bounds
either way; it is also going to merge wrong, so the auto-approve is withdrawn and
the push is denied with the rebase written into the reason. Every probe there
fails silent, so a stale fetch or a shallow clone costs a missed catch rather
than a blocked push.
The protected set is `main`/`master` plus any glob patterns in
BRANCH_GUARD_PROTECTED_BRANCHES (see `protected_patterns`).

Reads the hook JSON on stdin, emits a PreToolUse decision on stdout. On any
parsing uncertainty (unbalanced quotes, empty input, unresolvable branch,
unknown subcommand) it defers silently so normal permissions apply — never
fail closed.

In a non-interactive permission mode (dontAsk / bypassPermissions) there is no
human to answer a prompt, so a would-be `ask` is emitted as `deny` instead — the
guard fails safe. (`bypassPermissions` ignores hook decisions entirely, but
emitting `deny` there is harmless and future-proof.) `auto` is not one of these:
its prompts do reach a human, so it asks — see NON_INTERACTIVE_MODES. A
classifier reason states only the CAUSE; `confirm()` adds the closing clause, so
the two paths read honestly — an `ask` offers a confirmation, a `deny` says
there is none to be had and points at the terminal instead.

Four verdicts deny in every mode rather than only in an unattended one, for the
same reason: the missing input is a fact the session can settle for itself, so
the answer belongs in the reason rather than in a prompt, and `refuse()` writes
it there from DENY_ROUTES. 'deny-unreachable' is a `git reset --hard` moving a
branch whose tip the guard has PROVED nothing else reaches AND whose orphaned
commits it could not prove reproducible, which a `gh pr view` settles in either
direction — a merged pull request says the content is already on main, and no
pull request says it is not; 'deny-rebase' is a push onto a base that has moved
into this branch's own lines, which a `git rebase` settles; 'deny-unpinned' is a
gh write naming a pull request, issue or release that exists in every repository
while naming no repository, which `--repo` settles; 'deny-force-remove' is a
`git worktree remove --force` of a checkout that is neither in this session's
own scratchpad, which allows, nor held by a person or a peer session, which
still asks — what `--force` would delete there is what `git status` lists, and
the plain spelling has git check it. Every other `ask` in the file still asks a
human, including the three `classify_reset` keeps.

'deny-unpinned' is the one of the four that denies a command the guard would
otherwise have DEFERRED, so it adds friction rather than redirecting an existing
verdict. That is deliberate and is the only form the catch can take: the wrong
target is a silent success against someone else's repository, which a prompt
cannot catch either, because the command reads correctly to a human — the
directory it resolves against is not in it.

That denial is final, which is a dead end for a command the session had a good
reason to run: with nothing to answer the prompt, work reroutes onto whatever
ungated path exists (hand-editing a file back to its HEAD content rather than
`git restore`) or is simply abandoned. So a narrow break-glass exists — the
command prefix `BRANCH_GUARD_OVERRIDE=<reason>` (`override_reason`), which
lifts an `ask` — or a 'deny-unreachable' or 'deny-force-remove', whose loss is
the same local one — whose damage cannot leave this machine: OVERRIDABLE_GIT. It reaches no `gh`
form and no protected branch — those asks are tagged `ask-shared` and are
unliftable by construction. It reaches one push and only through the verdict:
a 'deny-rebase' is minted after the policy has already approved that exact
push, so lifting it reinstates a decision that was made rather than granting a
new one, and every other push form stays outside OVERRIDABLE_GIT. The reason is
required, and is echoed into the emitted decision so the approval is on the
record.

Scope note: branch-guard reasons about git/branch *semantics*. The filesystem
boundary (commands touching paths outside the workspace) is workspace-guard's
job; the two don't overlap.
"""
import sys, os, json, re, shlex, subprocess, fnmatch

# The parsing primitives every claude-bouncer guard shares. This guard keeps its
# own SEPARATORS/REDIR: it folds the duplicating operators into REDIR and
# derives FD_PREFIX_REDIR from it, a shape the shared split does not carry. The
# copy under this plugin's `lib/` is vendored; see scripts/sync-lib.py.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
from bouncer_parse import (                                   # noqa: E402
    ASSIGN_PLAIN, ASSIGN_SUBSCRIPT, COMMENT_PRECEDERS, PUNCT_CHARS, QuotedStr, _ansi_c_end,
    _arith_end, _comment_free_end, _dq_expansion_end, _scan_backticks, _subscript_end,
    command_substitutions, is_assignment, is_operator, lex, note_discarded_writes,
    note_open_quote, process_substitutions, readable_lines, separate_keywords, split_assignment, split_operator_runs, stricter_reading, strip_comments,
    strip_heredoc_bodies, strip_sh_keywords,
)
from bouncer_grants import load_grants, record_grants         # noqa: E402
from bouncer_session import claude_tmp_root, is_own_scratch  # noqa: E402
from bouncer_stdin import shell_stdin_as_c  # noqa: E402
from bouncer_wrappers import WRAPPER_VALUE_OPTS as _VALUE_OPTS, wrapper_option  # noqa: E402

# Branch names protected no matter what the environment says. Configuration only
# ever ADDS to this set (see `protected_patterns`), so a typo — or an empty or
# nonsense BRANCH_GUARD_PROTECTED_BRANCHES — can't quietly drop protection from
# the two branches that most need it.
DEFAULT_PROTECTED_BRANCHES = ('main', 'master')

# Extra protected branches, as a comma-separated list of shell globs
# (`release/*,integration,v?.x`). Read at runtime like BRANCH_GUARD_PUSH_POLICY,
# so it can be set from settings.json rather than by editing this file — an edit
# here lives in the plugin cache and is reverted by the next plugin update.
# Globs rather than regexes: a glob is how people already write branch patterns,
# and `fnmatch` can't raise on a malformed one the way `re.compile` can. Note
# `*` spans `/`, so `release/*` covers `release/2.0/rc` too.
PROTECTED_BRANCHES_ENV = 'BRANCH_GUARD_PROTECTED_BRANCHES'

# Operator-run tokens that separate one simple command from the next.
SEPARATORS = {'|', '|&', '||', '&&', '&', ';', '\n', '(', ')'}
# Redirect operators; the following token is a target, not part of a command.
# Includes the fd-duplication forms (`>&`/`<&`, as in `2>&1`); shlex's
# punctuation grouping lexes `2>&1` as the three tokens `2`, `>&`, `1`.
REDIR = {'>', '>>', '<', '<<', '<<<', '>|', '&>', '&>>', '>&', '<&'}
# Redirect operators that can take a leading fd-number prefix (`2>`, `0<&3`).
# Excludes `&>`/`&>>`, where the `&` already means both stdout+stderr and bash
# forbids an fd prefix — so a digit before them is a real argument, not an fd.
FD_PREFIX_REDIR = REDIR - {'&>', '&>>'}
# Output redirects whose target is always a FILE (a write side-effect). A
# segment carrying one downgrades a would-be `allow` to defer; the dup form
# `>&` is handled separately (it writes only when its target is a filename, not
# an fd like `2>&1`), and input redirects (`<`, `<<`, `<<<`, `<&`) never write.
WRITE_REDIR_OPS = frozenset({'>', '>>', '>|', '&>', '&>>'})
# Redirect targets that create no real file: the bit bucket and the standard
# streams (writing here is equivalent to no redirect). A redirect to one of
# these is NOT treated as a file write, so ubiquitous noise-silencing forms
# (`git fetch 2>/dev/null`, `… >/dev/null 2>&1`) stay auto-approvable.
DISCARD_TARGETS = frozenset({'/dev/null', '/dev/stdout', '/dev/stderr'})
# git global options that consume a separate following value token (so the
# subcommand isn't mistaken for the value). `--opt=value` forms are a single
# token and need no entry here.
GIT_VALUE_OPTS = {
    '-C', '-c', '--git-dir', '--work-tree', '--namespace',
    '--super-prefix', '--config-env', '--exec-path',
}
# gh global options that consume a following value token.
GH_VALUE_OPTS = {'-R', '--repo'}
# Every long option a subcommand's parser accepts, `--no-` forms included, for
# the subcommands whose rules read one. git expands any unambiguous prefix of
# these (`git branch --forc` is `--force`), and uniqueness is per subcommand:
# `--forc` is ambiguous to `git switch`, which also has `--force-create`.
# `spell_out_long_opts` expands against this list before any rule reads a flag.
# Taken from `git <sub> --git-completion-helper-all` on git 2.55, where every
# prefix of every entry resolved, or was refused, as the expansion reads it
# (Q285). cherry-pick and revert are absent because they expand nothing:
# `--abort` runs and `--abo` prints usage. A git with options this one lacks
# can find a prefix ambiguous that the list resolves, and then runs nothing.
GIT_LONG_OPTS = {sub: frozenset('--' + o for o in names.split())
                 for sub, names in {
    'branch': (
        'abbrev all color column contains copy create-reflog delete '
        'edit-description force format ignore-case list merged move '
        'no-abbrev no-color no-column no-contains no-copy no-create-reflog '
        'no-delete no-edit-description no-force no-format no-ignore-case '
        'no-list no-merged no-move no-omit-empty no-points-at no-quiet '
        'no-recurse-submodules no-set-upstream no-set-upstream-to '
        'no-show-current no-sort no-track no-unset-upstream no-verbose '
        'omit-empty points-at quiet recurse-submodules remotes set-upstream '
        'set-upstream-to show-current sort track unset-upstream verbose '
        'with without '
    ),
    'checkout': (
        'auto-advance conflict detach force guess ignore-other-worktrees '
        'ignore-skip-worktree-bits inter-hunk-context merge no-auto-advance '
        'no-conflict no-detach no-force no-guess no-ignore-other-worktrees '
        'no-ignore-skip-worktree-bits no-merge no-orphan no-overlay '
        'no-overwrite-ignore no-patch no-pathspec-file-nul '
        'no-pathspec-from-file no-progress no-quiet no-recurse-submodules '
        'no-track orphan ours overlay overwrite-ignore patch '
        'pathspec-file-nul pathspec-from-file progress quiet '
        'recurse-submodules theirs track unified '
    ),
    'switch': (
        'conflict create detach discard-changes force force-create guess '
        'ignore-other-worktrees merge no-conflict no-create no-detach '
        'no-discard-changes no-force no-force-create no-guess '
        'no-ignore-other-worktrees no-merge no-orphan no-overwrite-ignore '
        'no-progress no-quiet no-recurse-submodules no-track orphan '
        'overwrite-ignore progress quiet recurse-submodules track '
    ),
    'restore': (
        'conflict ignore-skip-worktree-bits ignore-unmerged '
        'inter-hunk-context merge no-conflict no-ignore-skip-worktree-bits '
        'no-ignore-unmerged no-merge no-overlay no-patch '
        'no-pathspec-file-nul no-pathspec-from-file no-progress no-quiet '
        'no-recurse-submodules no-source no-staged no-worktree ours overlay '
        'patch pathspec-file-nul pathspec-from-file progress quiet '
        'recurse-submodules source staged theirs unified worktree '
    ),
    'tag': (
        'annotate cleanup color column contains create-reflog delete edit '
        'file force format ignore-case list local-user merged message '
        'no-annotate no-cleanup no-color no-column no-contains '
        'no-create-reflog no-edit no-file no-force no-format no-ignore-case '
        'no-local-user no-merged no-omit-empty no-points-at no-sign no-sort '
        'no-trailer omit-empty points-at sign sort trailer verify with '
        'without '
    ),
    'push': (
        'all atomic branches delete dry-run exec follow-tags force '
        'force-if-includes force-with-lease ipv4 ipv6 mirror no-all '
        'no-atomic no-branches no-delete no-dry-run no-exec no-follow-tags '
        'no-force no-force-if-includes no-force-with-lease no-mirror '
        'no-porcelain no-progress no-prune no-push-option no-quiet '
        'no-receive-pack no-recurse-submodules no-repo no-set-upstream '
        'no-signed no-tags no-thin no-verbose no-verify porcelain progress '
        'prune push-option quiet receive-pack recurse-submodules repo '
        'set-upstream signed tags thin verbose verify '
    ),
    'pull': (
        'all allow-unrelated-histories append autostash cleanup commit '
        'compact-summary deepen depth dry-run edit ff ff-only force '
        'gpg-sign ipv4 ipv6 jobs keep log negotiation-include '
        'negotiation-restrict negotiation-tip no-all '
        'no-allow-unrelated-histories no-append no-autostash no-cleanup '
        'no-commit no-compact-summary no-deepen no-depth no-dry-run no-edit '
        'no-ff no-force no-gpg-sign no-ipv4 no-ipv6 no-jobs no-keep no-log '
        'no-negotiation-include no-negotiation-restrict no-negotiation-tip '
        'no-progress no-prune no-quiet no-rebase no-recurse-submodules '
        'no-server-option no-set-upstream no-shallow-exclude '
        'no-shallow-since no-show-forced-updates no-signoff no-squash '
        'no-stat no-strategy no-strategy-option no-summary no-tags '
        'no-update-shallow no-upload-pack no-verbose no-verify '
        'no-verify-signatures progress prune quiet rebase '
        'recurse-submodules refmap server-option set-upstream '
        'shallow-exclude shallow-since show-forced-updates signoff squash '
        'stat strategy strategy-option summary tags unshallow '
        'update-shallow upload-pack verbose verify verify-signatures '
    ),
    'reset': (
        'auto-advance hard intent-to-add inter-hunk-context keep merge '
        'mixed no-auto-advance no-intent-to-add no-patch '
        'no-pathspec-file-nul no-pathspec-from-file no-quiet '
        'no-recurse-submodules no-refresh patch pathspec-file-nul '
        'pathspec-from-file quiet recurse-submodules refresh soft unified '
    ),
    'clean': (
        'dry-run exclude force interactive no-dry-run no-force '
        'no-interactive no-quiet quiet '
    ),
    'merge': (
        'abort allow-unrelated-histories autostash cleanup commit '
        'compact-summary continue edit ff ff-only file gpg-sign into-name '
        'log message no-abort no-allow-unrelated-histories no-autostash '
        'no-cleanup no-commit no-compact-summary no-continue no-edit no-ff '
        'no-gpg-sign no-into-name no-log no-message no-overwrite-ignore '
        'no-progress no-quiet no-quit no-rerere-autoupdate no-signoff '
        'no-squash no-stat no-strategy no-strategy-option no-summary '
        'no-verbose no-verify no-verify-signatures overwrite-ignore '
        'progress quiet quit rerere-autoupdate signoff squash stat strategy '
        'strategy-option summary verbose verify verify-signatures '
    ),
    'rebase': (
        'abort allow-empty-message apply autosquash autostash '
        'committer-date-is-author-date continue edit-todo empty exec ff '
        'force-rebase fork-point gpg-sign ignore-date ignore-whitespace '
        'interactive keep-base keep-empty merge no-allow-empty-message '
        'no-autosquash no-autostash no-committer-date-is-author-date '
        'no-exec no-ff no-force-rebase no-fork-point no-gpg-sign '
        'no-ignore-date no-ignore-whitespace no-keep-base no-keep-empty '
        'no-onto no-preserve-merges no-quiet no-reapply-cherry-picks '
        'no-rebase-merges no-rerere-autoupdate no-reschedule-failed-exec '
        'no-reset-author-date no-root no-signoff no-stat no-strategy '
        'no-strategy-option no-trailer no-update-refs no-verbose no-verify '
        'no-whitespace onto preserve-merges quiet quit reapply-cherry-picks '
        'rebase-merges rerere-autoupdate reschedule-failed-exec '
        'reset-author-date root show-current-patch signoff skip stat '
        'strategy strategy-option trailer update-refs verbose verify '
        'whitespace '
    ),
    'am': (
        '3way abort allow-empty binary committer-date-is-author-date '
        'continue directory empty exclude gpg-sign ignore-date '
        'ignore-space-change ignore-whitespace include interactive keep '
        'keep-cr keep-non-patch message-id no-3way no-binary '
        'no-committer-date-is-author-date no-directory no-exclude '
        'no-gpg-sign no-ignore-date no-ignore-space-change '
        'no-ignore-whitespace no-include no-interactive no-keep no-keep-cr '
        'no-keep-non-patch no-message-id no-patch-format no-quiet '
        'no-rebasing no-reject no-rerere-autoupdate no-resolvemsg '
        'no-scissors no-signoff no-utf8 no-verify no-whitespace '
        'patch-format quiet quit quoted-cr rebasing reject '
        'rerere-autoupdate resolved resolvemsg retry scissors '
        'show-current-patch signoff skip utf8 verify whitespace '
    ),
    'worktree add': (
        'checkout detach force guess-remote lock no-checkout no-detach '
        'no-force no-guess-remote no-lock no-orphan no-quiet no-reason '
        'no-relative-paths no-track orphan quiet reason relative-paths '
        'track '
    ),
    'worktree remove': (
        'force no-force '
    ),
}.items()}

# Programs that run the command behind them, keyed to their options that take
# a SEPARATE value (Q223). `peel_wrappers` drops them before the git/gh lookup,
# so `timeout 60 git push origin main` is judged as the push. The option sets
# are the shared table in `lib/bouncer_wrappers.py` (Q233); which programs this
# guard peels is its own choice.
WRAPPER_VALUE_OPTS = {name: _VALUE_OPTS[name] for name in (
    'env', 'sudo', 'timeout', 'nice', 'stdbuf', 'time', 'exec', 'command',
    'nohup', 'setsid')}
# Options that run the command somewhere other than the directory it was typed
# in. A literal directory is followed the way a `git -C` is (Q251); a chroot
# names a new root rather than a directory under this one, so it never is.
WRAPPER_CHDIR_OPTS = {'env': {'-C', '--chdir'},
                      'sudo': {'-D', '--chdir', '-R', '--chroot'}}
WRAPPER_CHROOT_OPTS = {'-R', '--chroot'}
# `env -S STRING` splits STRING into the command words (it is not a shell).
ENV_SPLIT_OPTS = {'-S', '--split-string'}

# git global flags that let an otherwise-safe command run arbitrary code via
# inline config (`git -c core.pager='!sh -c …' log`). Their presence blocks
# auto-allow (the command defers) but never suppresses an `ask`.
GIT_ESCAPE_HATCHES = {'-c', '--config-env'}

# git global options that point the command at a DIFFERENT repository than the
# one its cwd is in. `is_overridable` reads this: the break-glass is scoped to
# loss in the checkout the session owns. Aiming the probes is `git_cwd`'s
# question — a literal `-C` names a tree they can run in.
REPO_REDIRECT_OPTS = ('-C', '--git-dir', '--work-tree')

# The same two reaches spelled as environment variables, set as a command
# prefix or as an `env`/`sudo` operand (Q305): git reads `GIT_DIR` for
# `--git-dir` and runs config from `GIT_CONFIG_COUNT`/`_KEY_n`/`_VALUE_n` or
# `GIT_CONFIG_PARAMETERS` the way it does from `-c` (an alias defined through
# each ran on git 2.55). A config variable is any `GIT_CONFIG*` name.
GIT_REPO_ENV = frozenset({'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR',
                          'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                          'GIT_ALTERNATE_OBJECT_DIRECTORIES'})

# The ones that move where git reads HEAD. The rest re-aim the work tree,
# index or objects, and the branch a commit lands on stays the one found
# from the directory.
GIT_HEAD_ENV = frozenset({'GIT_DIR', 'GIT_COMMON_DIR'})

# Variables a prefix may set beside an allow: data git and gh read and never
# run (Q332). Every other name can run a program (`GIT_EXTERNAL_DIFF`,
# `GIT_SSH_COMMAND`, `PATH`, `LD_PRELOAD`) or point at config that does
# (`HOME`, `GIT_CONFIG*`), and that list has no end, so the safe one is named.
SAFE_ENV = GIT_REPO_ENV | frozenset({
    'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_AUTHOR_DATE',
    'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL', 'GIT_COMMITTER_DATE',
    'GIT_TERMINAL_PROMPT', 'GIT_OPTIONAL_LOCKS', 'TZ', 'LANG', 'NO_COLOR',
    'GH_HOST', 'GH_REPO', 'GH_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_TOKEN',
})
# An editor or pager names a program, and the idiom that sets one beside an
# allow (`GIT_EDITOR=true git rebase --continue`) names one that does nothing.
NOOP_PROGRAM_ENV = frozenset({'GIT_EDITOR', 'GIT_SEQUENCE_EDITOR', 'EDITOR',
                              'VISUAL', 'GIT_PAGER', 'PAGER', 'GH_PAGER'})
NOOP_PROGRAMS = frozenset({'true', ':', 'cat'})

# Refs whose reachability makes a branch tip RECOVERABLE: any remote-tracking
# branch, or a local integration branch. If one of these contains the tip, the
# commits survive the branch being deleted or force-moved and the worst case is
# a `git reset --hard <sha>` — so the operation is in bounds for the session
# that owns the ref. A pattern matching nothing is silently ignored by
# for-each-ref, so listing `master` in a `main`-only repo is harmless.
RECOVERY_REF_PATTERNS = ('refs/remotes', 'refs/heads/main', 'refs/heads/master')

# The same set spelled for `git rev-list`, which takes revisions rather than
# ref-namespace patterns: `--remotes` is its name for all of refs/remotes, and
# `--ignore-missing` (passed alongside) covers a repo with no local main or no
# master, where a bare ref name would abort the walk with exit 128.
RECOVERY_REV_ARGS = ('--remotes', 'refs/heads/main', 'refs/heads/master')

# How many orphaned commits `orphans_only_reproducible_merges` will examine.
# Each costs two more git processes on top of the rev-list, against the hook
# timeout in hooks/hooks.json. The case the check exists for — a
# scratch branch carrying one test-merge — sits at the bottom of that range, so
# a low cap costs nothing real and a longer orphan list keeps asking.
MAX_EXAMINED_ORPHANS = 4

# How many commits on the recovery refs `orphans_republished` hashes, newest
# first. The orphan side is already bounded above; this bounds the other one,
# which is every commit on a remote that the branch lacks — 20,739 of them on a
# kubernetes clone, where an uncapped pass took 26s and `run_git` would kill it.
# A republish is recent, so `rev-list`'s date order puts it at the front; an
# old one past the cap keeps the deny.
MAX_COMPARED_COMMITS = 200

# Read-only git subcommands — auto-allowed on any branch.
READONLY_GIT = frozenset({
    'status', 'diff', 'log', 'show', 'blame', 'describe', 'shortlog',
    'whatchanged', 'ls-files', 'ls-tree', 'cat-file', 'rev-parse', 'rev-list',
    'merge-base', 'name-rev', 'show-branch', 'for-each-ref', 'cherry',
    'diff-tree', 'diff-index', 'count-objects', 'var', 'version', 'help',
    'grep', 'fetch', 'ls-remote',
})

# Read-only gh (subcommand, sub-subcommand) pairs — auto-allowed. Every entry is
# a pure read (view/list/status/diff/checks/search/watch); a mutation
# (`gh pr create/edit/merge/comment`, `gh run rerun/cancel`, `gh workflow run`)
# is deliberately absent so it defers — most are outward-facing publishes that
# should keep a human in the loop. `gh run watch` only polls a run to completion;
# `gh search …` only queries. `gh api` is handled separately (`classify_gh_api`)
# because its safety depends on the HTTP method, not the subcommand name.
READONLY_GH = frozenset({
    ('pr', 'view'), ('pr', 'list'), ('pr', 'status'), ('pr', 'diff'), ('pr', 'checks'),
    ('issue', 'view'), ('issue', 'list'), ('issue', 'status'),
    ('repo', 'view'), ('repo', 'list'),
    ('run', 'view'), ('run', 'list'), ('run', 'watch'),
    ('release', 'view'), ('release', 'list'),
    ('workflow', 'view'), ('workflow', 'list'),
    ('search', 'prs'), ('search', 'issues'), ('search', 'repos'),
    ('search', 'code'), ('search', 'commits'),
    ('cache', 'list'), ('label', 'list'),
    ('secret', 'list'), ('variable', 'list'),
    ('ruleset', 'list'), ('ruleset', 'view'),
    ('gist', 'list'), ('gist', 'view'),
    ('auth', 'status'),
    ('status', ''),
})

# `gh <sub> <subsub>` pairs that REMOVE or disable a resource — destructive, so
# ask (mirrors the git destructive tier; `confirm()` upgrades this to deny in
# non-interactive modes). Each maps to the action phrase used in the prompt
# (`gh repo delete` drops an entire repository; `gh workflow disable` stops a
# workflow from running). `secret`/`variable` accept `remove` as an alias for
# `delete`, so both spellings are listed. `gh ruleset` has no delete subcommand,
# so it's deliberately absent. Branch deletion (`gh pr merge|close
# --delete-branch`, `gh api -X DELETE …/git/refs/…`) and repo deletion via the
# api (`gh api -X DELETE repos/{o}/{r}`) are handled separately because they're
# flag-/path-driven, not a subcommand name.
DESTRUCTIVE_GH = {
    ('repo', 'delete'): 'deletes a repository',
    ('label', 'delete'): 'deletes a label',
    ('release', 'delete'): 'deletes a release',
    ('release', 'delete-asset'): 'deletes a release asset',
    ('secret', 'delete'): 'deletes a secret',
    ('secret', 'remove'): 'deletes a secret',
    ('variable', 'delete'): 'deletes a variable',
    ('variable', 'remove'): 'deletes a variable',
    ('gist', 'delete'): 'deletes a gist',
    ('cache', 'delete'): 'deletes a cache',
    ('workflow', 'disable'): 'disables a workflow',
}

# `gh <sub> <subsub>` pairs that mutate a resource named by a BARE number or
# tag — `gh pr edit 158`, `gh issue close 42`, `gh release delete v1.2.0`. Each
# maps to the noun used in the denial.
#
# These deny without `--repo`/`-R`, and the reason is the identifier rather than
# the verb. gh resolves the repository from the process's working directory; a
# shell's directory drifts between calls and a hook cannot see where it drifted
# to. So `158` names a different pull request in every checkout on the machine,
# every one of those is a valid target, and the wrong one is indistinguishable
# from the right one in the command, in the prompt, and in the result — the
# failure is a silent success against someone else's repository, which is the
# one shape no human reviewing the prompt can catch either. Naming the repo is
# what makes the target checkable, and it is always available, which is why this
# denial is never a dead end and takes no break-glass.
#
# Deliberately NOT here: `gh pr create`, `gh run rerun`, `gh workflow run`. A
# run id is long and effectively repo-unique, and a create needs a branch the
# other repository does not have, so both fail loudly in the wrong repo instead
# of succeeding against the wrong resource. The predicate is collision, not
# mutation — adding an entry means arguing that its identifier collides.
GH_PIN_REQUIRED = {
    ('pr', 'edit'): 'a pull request',
    ('pr', 'close'): 'a pull request',
    ('pr', 'reopen'): 'a pull request',
    ('pr', 'merge'): 'a pull request',
    ('pr', 'comment'): 'a pull request',
    ('pr', 'review'): 'a pull request',
    ('pr', 'ready'): 'a pull request',
    ('pr', 'lock'): 'a pull request',
    ('pr', 'unlock'): 'a pull request',
    ('issue', 'edit'): 'an issue',
    ('issue', 'close'): 'an issue',
    ('issue', 'reopen'): 'an issue',
    ('issue', 'comment'): 'an issue',
    ('issue', 'delete'): 'an issue',
    ('issue', 'lock'): 'an issue',
    ('issue', 'unlock'): 'an issue',
    ('issue', 'pin'): 'an issue',
    ('issue', 'unpin'): 'an issue',
    ('issue', 'transfer'): 'an issue',
    ('release', 'edit'): 'a release',
    ('release', 'delete'): 'a release',
    ('release', 'delete-asset'): 'a release',
    ('release', 'upload'): 'a release',
}

# `gh api` options that consume a SEPARATE following value token, so the value
# isn't re-read as another option. (`--opt=value` and attached short forms like
# `-XPOST` are a single token and need no entry.)
GH_API_VALUE_OPTS = {
    '-X', '--method', '-H', '--header', '-q', '--jq', '-t', '--template',
    '-F', '--field', '-f', '--raw-field', '--input', '--cache', '--hostname',
    '-p', '--preview',
}
# `gh api` options that supply a request BODY. gh defaults to a POST when any of
# these is present, so the call is a WRITE — its presence forces a defer
# regardless of method. (`--input -` reads the body from stdin.)
GH_API_BODY_OPTS = ('--field', '--raw-field', '--input', '-F', '-f')

# Pure read-only "filter" programs — pagers/formatters that read stdin (or a
# file) and write only to stdout. A segment running one of these is safe to ride
# along AFTER a recognized-safe git/gh segment in a pipe (`git log | head -20`)
# without dropping the whole command from `allow` to `defer`. Curated to a set
# with no file-writing or code-running behavior when invoked with no positional
# argument. Deliberately EXCLUDES sed/awk (write via `-i` / `>` or run code),
# tr (no write but easy to confuse), and tee/dd (write by definition).
SAFE_READ_FILTERS = frozenset({
    'head', 'tail', 'cat', 'wc', 'nl', 'sort', 'uniq', 'cut', 'column',
    'less', 'more',
})

# Per-program filter options that consume a SEPARATE following value token, so
# the value (`tail -n 5`) isn't mistaken for a disqualifying file positional.
# Missing an option here only makes a form defer (safe), never allow — so these
# cover common usage rather than every flag. `--opt=value` is one token and
# needs no entry. sort's `-o`/`--output` is intentionally absent: it WRITES a
# file and is rejected by FILTER_WRITE_OPT_RE instead.
FILTER_VALUE_OPTS = {
    'head':   {'-n', '-c'},
    'tail':   {'-n', '-c'},
    'cut':    {'-f', '-d', '-c', '-b'},
    'sort':   {'-k', '-t', '-S', '-T'},
    'uniq':   {'-f', '-s', '-w'},
    'nl':     {'-w', '-s', '-b', '-v'},
    'column': {'-s', '-c'},
}

# Filter options that make the program WRITE to a file — their presence
# disqualifies the segment (it defers). Currently only sort's output option,
# including its attached forms (`-o file`, `-ofile`, `--output file`,
# `--output=file`). The separate-token form is already caught by the
# no-positional rule; this regex additionally catches the attached forms that
# would otherwise look like a single harmless flag. Tightened so it doesn't
# swallow cut's read-only `--output-delimiter`.
FILTER_WRITE_OPT_RE = re.compile(r'^(-o|--output(=|$))')

# Side-effect-free no-op / label commands. With no file-writing redirect (see
# `command_segments`' writes flag) and no shell substitution (see
# `has_shell_substitution`), these write only to stdout or just set an exit
# status — touching neither the filesystem nor the process table. One may ride
# along AFTER a recognized-safe git/gh segment, so a label line in an otherwise
# all-git chain (`git log … ; echo "---" ; git log …`) stays auto-approved
# instead of dropping the whole command to defer. Deliberately tiny: anything
# that can write a file or run code on its own stays out, and the
# redirect/substitution gating is what keeps even these safe (`echo x > f` and
# `echo $(…)` both still defer).
BENIGN_COMMANDS = frozenset({'echo', 'printf', 'true', 'false', ':', 'pwd'})

# Characters that make a path token something only a shell can resolve — a
# parameter or command expansion, or a glob. Quoting is deliberately not
# consulted: `'$HOME'` is a literal path to bash and reads as non-literal here,
# which costs a stood-down probe rather than a wrongly-aimed one. The last is
# SUBST_MARK, standing in for a substitution.
NON_LITERAL_PATH_CHARS = frozenset('$`*?[]{}\x1e')

# The variables bash reads or sets itself (the Bourne and Bash variables of
# the bash 5.2 manual). Assigning one changes what the shell does or leaves
# `$NAME` holding something other than what was written, so a literal
# assignment to one is never followed (`bind_literal_vars`).
BASH_VARIABLES = frozenset({
    '_', 'CDPATH', 'HOME', 'IFS', 'MAIL', 'MAILPATH', 'OPTARG', 'OPTIND',
    'PATH', 'PS0', 'PS1', 'PS2', 'PS3', 'PS4', 'CHILD_MAX', 'COLUMNS',
    'COPROC', 'DIRSTACK', 'EMACS', 'ENV', 'EPOCHREALTIME', 'EPOCHSECONDS',
    'EUID', 'EXECIGNORE', 'FCEDIT', 'FIGNORE', 'FUNCNAME', 'FUNCNEST',
    'GLOBIGNORE', 'GLOBSORT', 'GROUPS', 'HOSTFILE', 'HOSTNAME', 'HOSTTYPE',
    'IGNOREEOF', 'INPUTRC', 'INSIDE_EMACS', 'LANG', 'LINENO', 'LINES',
    'MACHTYPE', 'MAILCHECK', 'MAPFILE', 'OLDPWD', 'OPTERR', 'OSTYPE',
    'PIPESTATUS', 'POSIXLY_CORRECT', 'PPID', 'PROMPT_COMMAND',
    'PROMPT_DIRTRIM', 'PWD', 'RANDOM', 'REPLY', 'SECONDS', 'SHELL',
    'SHELLOPTS', 'SHLVL', 'SRANDOM', 'TIMEFORMAT', 'TMOUT', 'TMPDIR', 'UID',
    'auto_resume', 'histchars',
})
# The same for whole families, plus the prefixes git, gh, ssh and the dynamic
# loader read from the environment, should the name already be exported.
UNBINDABLE_PREFIXES = ('BASH', 'COMP', 'HIST', 'LC_', 'READLINE_', 'GIT_',
                       'GH_', 'GITHUB_', 'SSH_', 'XDG_', 'LD_', 'DYLD_')
# The separators a followed assignment may sit among. Any other mark opens or
# closes a compound command, whose scoping the binding walk does not model.
BINDING_MARKS = frozenset({';', '\n', '&&', '||', '|', '|&', '&'})
# Commands the binding walk crosses because none sets a shell variable:
# programs, which run in a process of their own, and builtins that set none.
# Named one by one, since a word left off may be a builtin that does or a
# function from the user's profile.
VARIABLE_KEEPERS = frozenset({
    'awk', 'basename', 'bash', 'cat', 'chmod', 'cp', 'curl', 'cut', 'date',
    'diff', 'dirname', 'find', 'grep', 'head', 'jq', 'ln', 'ls', 'make',
    'mkdir', 'mv', 'python3', 'rm', 'rmdir', 'rsync', 'sed', 'sh', 'sort',
    'tail', 'tar', 'tee', 'touch', 'tr', 'uniq', 'wc', 'xargs',
    ':', 'echo', 'false', 'printf', 'pwd', 'set', 'sleep', 'true',
})
# A `printf` format that stores into the variable an argument names.
PRINTF_N_RE = re.compile(r"%[-+ #0-9.*'hlLjzt]*n")
# An expansion that can set a variable, which bash does in the shell itself
# whatever program the word is for: arithmetic, `{N}>file`, and every `${…}`
# but the forms listed here as setting none. Those are a plain `${N}`,
# `${#N}` or `${N[0]}`, a default, an alternative, a trim, a replacement, a
# case change, a substring at plain numbers, and each `@` operator but `@P`.
ASSIGNING_RE = re.compile(
    r'\(\(|\$\[|\{[A-Za-z_]\w*(?:\[[^\n]*?\])?\}[<>]'
    r'|\$\{(?!#?(?:\w+|[@*#?$!-])(?:\[[\d@*]+\])?'
    r'(?:\}|:?[-+?]|[#%/^,]|:\d+(?::\d+)?\}|@[AEKLQUaku]\}))')
# The name after an escaped `$`, and an escaped `$(` opening one of
# CD_SUBSTITUTIONS. The lexer drops the backslash, so either reads afterwards
# as the expansion it is not.
ESCAPED_NAME_RE = re.compile(r'\\\$[\\\'"{]*(\w+)')
ESCAPED_SUBST_RE = re.compile(r'\\\$[\\\'"]*\([\\\'"\s]*(?:pwd|git)\b')
# `$NAME` or `${NAME}`. `$$` is matched so that `$$W` reads as the PID then
# `W`, as bash reads it, rather than as `$` before `$W`.
VAR_REF_RE = re.compile(r'\$(?:\$|([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})')

# Command substitutions treated as PURE for chain classification. A `$(…)` /
# backtick substitution (even inside a quoted argument) normally downgrades a
# would-be `allow` to defer, because it runs a command the classifier never
# inspects. The entries here are the narrow exceptions: each inner command is
# read-only, side-effect-free, deterministic, and reveals nothing the git/gh
# segments in the same chain couldn't already read — so a substitution matching
# one of them does NOT force the chain to defer. Any OTHER substitution keeps
# today's conservative behavior. Matched STRUCTURALLY (the inner command must
# tokenize to exactly this tuple, with no separators/redirects — see
# `is_pure_substitution`), never as a loose substring, so no extra argument or
# chained command can ride inside a match. Kept deliberately tiny: this only
# ever removes friction from an already-auto-approvable git/gh chain — the
# per-segment classifier still runs, so it never turns an `ask`/destructive
# verdict into an `allow`. Adding an entry needs the same scrutiny as a new
# READONLY_GIT member: it must be provably side-effect-free.
PURE_SUBSTITUTIONS = frozenset({
    ('git', 'rev-parse', '--show-toplevel'),   # repo root path
    ('git', 'branch', '--show-current'),        # current branch name
    ('pwd',),                                   # working directory path
})
# The two of them that print a directory the hook can compute for itself, so
# a `cd` to one is followed (`cd_substitution`).
CD_SUBSTITUTIONS = frozenset({('git', 'rev-parse', '--show-toplevel'), ('pwd',)})

# A bash 5.3 funsub, `${ list; }` or `${| list; }`, as a token shows it: a
# bare `${` where it stood unquoted, the whole construct where it was quoted.
# It runs its list in the current shell, so it is a command substitution that
# can also move the cwd of everything after it (Q383).
FUNSUB_RE = re.compile(r'\$\{(?:[ \t\n|]|$)')
# The word `mask_funsubs` puts in a funsub's place, numbering its body.
FUNSUB_MARK_RE = re.compile('\\$\\{\x1e(\\d+)\x1e\\}')

# `git push` options that consume a separate following value token.
PUSH_VALUE_OPTS = {'--repo', '-o', '--push-option', '--receive-pack', '--exec'}
# The ones that name another destination or a program to run at it.
PUSH_REDIRECT_OPTS = PUSH_VALUE_OPTS - {'-o', '--push-option'}
# `git push` flags that push more than the current branch.
PUSH_MANY_FLAGS = {'--all', '--mirror', '--branches'}
# `git push --force-with-lease=<dst>[:<expect>]` names the destination ref it is
# willing to overwrite, and git refuses the push unless the remote is still at
# the expected commit. That is the same shape of argument the non-force
# `git branch` spellings rest on: git enforces the check, so branch-guard needn't
# duplicate it. `--no-force-with-lease` cancels every lease given earlier on the
# command line, so it clears the set rather than being ignored.
FORCE_WITH_LEASE = '--force-with-lease'
NO_FORCE_WITH_LEASE = '--no-force-with-lease'

# `git push` flags that publish tags alongside (or instead of) a branch. `--tags`
# pushes every local tag, including release tags unrelated to the worktree
# branch, so under `strict` it asks like any other non-branch push.
# `--follow-tags` is deliberately absent: it pushes only annotated tags reachable
# from the branch already being pushed, and `push.followTags` can enable the same
# behavior from config where the hook can't see it — see README "Limitations".
PUSH_TAG_FLAGS = {'--tags'}

# Long options the push walk reads exactly. An abbreviation git accepts
# (`--force-w=` is `--force-with-lease=`) reaches the walk written out by
# `spell_out_long_opts`, so what is left unread is a spelling outside
# `GIT_LONG_OPTS`, and an owned-branch push or a queue-id claim carrying one
# asks: measured on git 2.55, an abbreviated lease ahead of the create-only one
# overwrote an existing claim while the walk read abbreviations as unknown.
PUSH_READ_LONG_OPTS = frozenset({
    FORCE_WITH_LEASE, NO_FORCE_WITH_LEASE, '--force', '--delete',
    '--set-upstream', '--quiet', '--verbose', '--dry-run', '--no-verify',
    '--verify', '--atomic', '--porcelain', '--progress',
}) | PUSH_VALUE_OPTS | PUSH_MANY_FLAGS | PUSH_TAG_FLAGS

# Push-guard policy (env var BRANCH_GUARD_PUSH_POLICY):
#   strict (default) — auto-approve a push of the worktree's own current branch
#                      (including force pushes), and a rewrite of one other
#                      unprotected branch from it under an explicit
#                      `--force-with-lease=<dst>`; ask before any other push
#                      (other branches, foreign refspecs like HEAD:main,
#                      wildcards, --all/--mirror, tags via --tags or an explicit
#                      refs/tags/… refspec, or a protected target).
#   protected        — ask before a push whose target is main/master; otherwise
#                      defer. Never auto-approves a push.
#   off              — don't guard pushes at all.
PUSH_POLICIES = ('off', 'protected', 'strict')

# --- Push overlap ----------------------------------------------------------
# A push is auto-approved under `strict` when it targets the worktree's own
# branch. That says the push is in bounds; it says nothing about whether the
# branch is still built on what it thinks it is. When the base has moved into
# the same LINES this branch edits, the merge is going to come out wrong — a
# merge queue validates the candidate, kicks the entry back, and a whole check
# cycle is spent finding what `git rebase` finds locally in seconds. So the
# overlap withdraws the auto-approve and asks.
#
# Ported from pipe-guard, where the check shipped first (its PR #15) on the
# argument that it reused a shell parse pipe-guard already had. branch-guard
# parses push to destination-ref depth, which is deeper, so the check sits here
# and pipe-guard's `gh pr create` half stays there.
#
# Everything below shells out and everything below fails SILENT: a probe that
# can't answer returns None or [] and the push keeps whatever verdict it
# already had. A missed catch is the acceptable failure; a push blocked because
# git was slow is not.

# Set to a FALSE_VALUES spelling to disable the check. Anything else — including
# unset, empty, and a value nobody meant as false — leaves it on, so the default
# direction is more friction rather than less. That polarity is deliberate: the
# check only ever withdraws an auto-approve, never adds a prompt where
# branch-guard was previously silent, so a misread value costs a prompt somebody
# can answer rather than a guard that quietly stopped running.
PUSH_OVERLAP_ENABLED_ENV = 'BRANCH_GUARD_PUSH_OVERLAP_ENABLED'
FALSE_VALUES = frozenset({'false', '0', 'no', 'off'})

# The integration ref this branch is compared against. Unset derives it from
# `origin/HEAD` (so a `master`-default repo needs no config), falling back to
# BASE_REF_FALLBACK when the clone never set that symref.
BASE_REF_ENV = 'BRANCH_GUARD_BASE_REF'
BASE_REF_FALLBACK = 'origin/main'

# Comma-separated globs for paths whose overlap is expected — a file a custom
# merge driver owns, which nearly every branch edits, would otherwise fire on
# every push. Discounting one is CONDITIONAL: the path still counts when
# `git merge-tree` says the merge genuinely conflicts there.
OVERLAP_IGNORE_ENV = 'BRANCH_GUARD_OVERLAP_IGNORE'

# Comma-separated globs naming release branches, which are cut from the base and
# left diverged on purpose — telling one to rebase would publish everything
# merged since the tag, which is a wrong answer rather than a noisy one. Nothing
# in the commit graph separates a release branch from a stale topic branch (both
# sit behind the base and ahead of the fork point), so the name is the only
# signal there is. EXTENDS the defaults like PROTECTED_BRANCHES_ENV, keeping one
# idiom for every glob list here; an over-broad pattern only ever skips the
# check, which costs a missed catch and never a prompt.
RELEASE_BRANCHES_ENV = 'BRANCH_GUARD_RELEASE_BRANCHES'
DEFAULT_RELEASE_BRANCHES = (
    'release/*', 'release-*', 'rel/*', 'rel-*',
    'stable/*', 'stable-*', 'maint/*', 'maint-*',
    'maintenance/*', 'maintenance-*', 'hotfix/*', 'hotfix-*',
    '[0-9]*.[0-9]*', 'v[0-9]*.[0-9]*',
)

# `git push` flags that land nothing on the base, so there is no overlap to
# have. Long spellings and the bundled short letters (`-n`, `-d`) both, since
# force is read from the whole flag set everywhere else here too.
# Remote release branches tried as a nearer base, newest first. Each costs a
# `merge-base`, and a repository can keep one per minor version for years.
MAX_RELEASE_BASES = 8

PUSH_OVERLAP_SKIP_FLAGS = frozenset({'--dry-run', '--delete'})
PUSH_OVERLAP_SKIP_LETTERS = frozenset({'n', 'd'})

# Lines of context a diff hunk carries either side. Stated once here: the diffs
# are fetched with `-U0` so a hunk covers only the lines that moved, and
# `hunk_range` widens each by this much. Edits within six lines of each other
# therefore meet, and edits seven apart do not.
CONTEXT_LINES = 3

# The pre-image half of a unified-diff hunk header (`@@ -12,3 +12,4 @@`).
HUNK_RE = re.compile(r'^@@ -([0-9]+)(?:,([0-9]+))? \+')

# Permission modes with no human present to answer a prompt; a would-be `ask`
# is converted to `deny` so the guard fails safe. Defined as a set so unknown /
# version-specific mode names simply don't match.
#
# `auto` is deliberately absent. The name reads as unattended, and it isn't: an
# `ask` in `auto` reaches a real prompt that a human answers, which is why
# workspace-guard (measured on 1.10.0) treats `bypassPermissions` alone as
# human-free. Converting it here removed the human instead of protecting them —
# a release could create an annotated tag and then never publish it, so tagging
# fell back to the user's terminal every time (#33), and the same dead end sent
# a session hand-editing a file back to its HEAD content rather than running the
# `git restore` it had been denied (#78). A mode where nobody can answer still
# denies; `auto` asks.
NON_INTERACTIVE_MODES = frozenset({'dontAsk', 'bypassPermissions'})

# Opens every ask and every deny, ahead of the cause. Claude Code attributes
# neither to the plugin that wrote it, so this opener is the only part of the
# text naming the guard — and with sibling guards installed alongside it, an
# unattributed "Targets protected branch 'main'" tells the reader nothing about
# who to answer, configure, or file against.
#
# The two paths need it for different reasons. A deny leaves no record in the
# decision stream — Claude Code persists a hook's stdout only for a call it goes
# on to run — so the error text handed back to the agent is the only trace it
# left. An ask does leave a record, but the human is reading the permission
# prompt rather than the record, and the prompt is the reason text alone. That
# distinction is what #101's wording missed: `hookName` and the hook `command`
# do attribute an ask, to whoever holds the decision stream, and the person the
# ask is actually addressed to is not holding it.
#
# foreground-guard 0.5.1 reads the deny half as a cross-guard contract, keyed on
# `^(?:Error:\s*)?([a-z0-9-]+-guard):\s` (its scripts/friction-report.py), so
# the colon and the trailing space are both load-bearing and a guard wording
# this differently under-counts its own denies under `--plugin all`. That regex
# runs only over tool-result error text, so prefixing asks adds nothing to that
# count: the same report reads an ask from the recorded decision and attributes
# it by hook `command`, never by this opener.
#
# `allow` is deliberately excluded. It surfaces as neither prose channel — it
# suppresses the prompt and is handed back to nobody — so it is read only by
# something already holding the record that attributes it.
#
# Applied in `emit()` rather than at the call sites, so the attribution is a
# property of the wire format and a later ask or deny cannot be added without it.
GUARD_PREFIX = 'branch-guard: '

# The verdicts GUARD_PREFIX opens: the two that reach a reader as prose.
PREFIXED_DECISIONS = frozenset({'ask', 'deny'})

# Break-glass command prefix: `BRANCH_GUARD_OVERRIDE=<reason> git clean -fd`.
# Read from the COMMAND STRING, not the hook process environment, because that
# is the only form a session can set per command — a PreToolUse hook inherits
# Claude Code's environment rather than the one the Bash tool is about to build,
# so an env-var override can only be switched on for a whole session, by hand,
# from settings.json. (Same fact pipe-guard 1.0.0 rests its own break-glass on.)
# An empty value doesn't count: the prefix exists to make the caller say why.
OVERRIDE_VAR = 'BRANCH_GUARD_OVERRIDE'

# git subcommands whose `ask` the break-glass may lift. Every entry can lose
# only state this machine holds — uncommitted work, an untracked file, a stash,
# a local ref or tag, a worktree, git config, local history. Nothing here
# publishes anything, removes a resource anyone else can see, or moves a shared
# branch: `push` and every `gh` form are absent on purpose, and an `ask-shared`
# verdict (the cause is a protected branch) stays unliftable whatever the
# subcommand, so both locks have to fail before the override reaches a shared
# ref. Adding an entry needs the same scrutiny as a READONLY_GIT one, pointed
# the other way: it must be provably unable to reach past this machine.
#
# One push is liftable all the same, and deliberately not through this set:
# `is_overridable` keys the 'deny-rebase' verdict to `push` on its own, because
# that verdict is minted only after the policy has already approved the push.
# Adding `push` here would lift every other push ask with it, which is the
# whole reason the exception is keyed to a verdict rather than a subcommand.
OVERRIDABLE_GIT = frozenset({
    'restore', 'switch', 'branch', 'tag', 'worktree', 'stash', 'reset',
    'clean', 'config', 'reflog', 'filter-branch', 'gc',
})

# The verdicts that deny in every permission mode, mapped to what the caller
# should run instead. Keyed by verdict because the two causes are settled by
# different commands, and worded in the order `hook-verdict` asks for: the
# runnable check first, the break-glass last — `refuse()` appends that, and only
# where it would be honored. The keys are the verdict set as well as the text,
# so `main()` reads membership here rather than repeating the two names at each
# of the three sites that need them.
DENY_ROUTES = {
    'deny-unreachable': (
        "run `gh pr view <n> --json state,mergeCommit` first: a squash merge "
        "leaves the tip unreachable by construction, so a branch spent that "
        "way already has its content on main under another object name and "
        "needs no reset at all. No pull request is the other answer, not a "
        "failed check — the commits are only here, so read what the move "
        "drops with `git log --oneline <branch> --not --remotes` before "
        "deciding. A rebase already pushed under another name is checked for "
        "and still denies where the base moved inside its own diff; "
        "`git cherry <remote-branch> <branch>` marks each commit with no "
        "equivalent there with a `+`."),
    'deny-rebase': (
        "run that rebase and push the result. Retrying the push as given "
        "meets the same overlap, because the cause is the base this branch is "
        "built on rather than the permission mode."),
    'deny-unpinned': (
        "re-run it with `--repo <owner>/<name>` naming the repository you "
        "mean. `gh repo view --json nameWithOwner -q .nameWithOwner` reads the "
        "one the current directory resolves to, which is worth checking rather "
        "than assuming: the shell's directory persists across calls and drifts, "
        "so the repository gh picks is not always the one the work is in."),
    'deny-force-remove': (
        "write the worktree's absolute path out in full: one inside this "
        "session's own scratchpad is then removed with `--force` and no "
        "prompt. Anywhere else drop `--force` — `git -C <worktree> status "
        "--short` lists what it would have deleted, so delete those files by "
        "name and run `git worktree remove <worktree>`, which git itself "
        "refuses while anything uncommitted is left."),
}


def split_separator_runs(tokens):
    """Split operator-run tokens made only of command separators, and peel
    newlines out of any other run.

    shlex glues adjacent punctuation into one token, so a boundary after a
    subshell or substitution surfaces as `);`, `)&&` or `))`, and a newline
    boundary as `;\\n` or `|\\n`. None of those match SEPARATORS, so the next
    command merged into the previous segment and was never classified: the
    `git commit` in `x=$(true); git commit` lost its ask (Q268). A run with a
    redirect or an unknown operator in it (`<>`, `;>`) stays whole, so
    `has_shell_substitution` still flags it. A quoted run is a word and is
    left intact.
    """
    out = []
    for t in tokens:
        if getattr(t, 'quoted_from', None) is not None:
            out.append(t)
            continue
        parts = split_operator_runs([t])
        if len(parts) > 1 and all(p in SEPARATORS for p in parts):
            out += parts
        elif t and '\n' in t and all(c in PUNCT_CHARS for c in t):
            out += [p for p in re.split(r'(\n)', t) if p]
        else:
            out.append(t)
    return out


def _has_body_substitution(body):
    """True if a heredoc body contains a construct the shell would execute when
    the delimiter is UNQUOTED: command substitution (`$(…)`, `` `…` ``, a
    funsub) or process substitution (`<(…)`/`>(…)`). Mirrors
    `has_shell_substitution`'s intent at the raw-string level (before
    tokenization). Deliberately coarse —
    `$((` arithmetic is matched by `$(` too, which only makes us bail toward the
    safe (unstripped -> defer) path, never toward allowing."""
    return any(s in body for s in ('$(', '`', '<(', '>(')) \
        or bool(FUNSUB_RE.search(body))


def _read_heredoc_delim(cmd, i):
    """Read a heredoc delimiter word starting at cmd[i]. Returns
    (delim, quoted, new_i): the delimiter after quote removal, whether any part
    was quoted or escaped (bash suppresses all body expansion for a quoted
    delimiter, making the body inert data), and the index just past the word.
    The word ends at unquoted whitespace or a shell metacharacter. Returns
    (None, False, i) when no delimiter word is present (`<<` at end of line)."""
    n = len(cmd)
    chars, quoted, started, q = [], False, False, None
    while i < n:
        c = cmd[i]
        if q is not None:
            if c == q:
                q = None; i += 1; continue
            if q == '"' and c == '\\' and i + 1 < n:
                chars.append(cmd[i + 1]); i += 2; continue
            chars.append(c); i += 1; continue
        if c == '\\' and i + 1 < n:
            chars.append(cmd[i + 1]); quoted = started = True; i += 2; continue
        if c in ('"', "'"):
            q = c; quoted = started = True; i += 1; continue
        if c in ' \t\n' or c in ';&|<>()':
            break
        chars.append(c); started = True; i += 1
    if not started:
        return None, False, i
    return ''.join(chars), quoted, i


def _consume_heredoc_bodies(cmd, i, pending):
    """Advance past the body lines of each queued heredoc (in order), returning
    the index just after the last terminator line and what the shell runs from
    the bodies, or None when a heredoc runs to EOF with no terminator. A body
    ends at the first line that, after stripping leading tabs for a `<<-`
    heredoc, equals the delimiter exactly (bash's rule).

    What an UNQUOTED-delimiter body runs is its substitutions, whatever quotes
    or `#` surround them, so they come back as the operand of a `:` and the
    text around them is dropped: an apostrophe there would open a quote over
    the commands after the body. A body `_has_body_substitution` doubts always
    leaves one, so the command still never reaches `allow`. A `cd` in a funsub
    moves the shell when a builtin takes the heredoc and not when a program
    does, so one goes behind a `||`, which leaves the cwd after it unknown."""
    n = len(cmd)
    live, moves = '', False
    for delim, strip_tabs, quoted in pending:
        start = i
        while True:
            if i >= n:
                return None
            end = cmd.find('\n', i)
            line, nxt = (cmd[i:], n) if end == -1 else (cmd[i:end], end + 1)
            if (line.lstrip('\t') if strip_tabs else line) == delim:
                break
            i = nxt
        # bash joins a line ending in a backslash to the next before it expands.
        body = '' if quoted else re.sub(r'(\\[^\n])|\\\n', r'\1', cmd[start:i])
        if _has_body_substitution(body):
            spans, funsubs = [], []
            command_substitutions(body, quotes=False, spans=spans, funsubs=funsubs)
            moves = moves or any(funsubs)
            live += ''.join(body[a:b] for a, b in spans) or '$(:)'
        i = nxt
    return i, live and f'{": || " if moves else ""}: "{live}"\n'


def command_text(cmd):
    """`cmd` as it is lexed and scanned for substitutions: heredoc bodies,
    comments and backslash-newlines removed. The scanners track quotes as
    `lex` does, so an apostrophe in a comment misleads each of them, and all
    have to read the same text. A heredoc that never ends is left whole, since
    a `#` line in one is no comment and bash runs a `$(…)` it holds."""
    text, kept = strip_heredocs(cmd)
    return strip_comments(text) + kept


def readable_text(cmd):
    """`command_text` of the lines of `cmd` bash runs, and whether that leaves
    anything out. `readable_lines` ends a heredoc in a substitution that never
    closes where `strip_heredocs` keeps it, so text it calls readable can hold
    an open quote here. That text is read its way instead."""
    lines = readable_lines(cmd)
    script = shell_stdin_as_c(lines)
    text = command_text(script)
    try:
        tokenize(mask_funsubs(text)[0])
    except ValueError:
        return strip_comments(strip_heredoc_bodies(script)), True
    return text, lines != cmd


def starts_comment(before, rest):
    """True when the `#` opening `rest` begins a comment after `before`.
    `strip_comments` answers, since a heredoc reader that decided for itself
    would lose the `<<` or the quote behind a `#` the two read differently."""
    mark = '\x1e'
    return strip_comments(f'{before}#{mark}{rest[1:]}').count(mark) == before.count(mark)


def opens_heredoc(spans, i):
    """True where a `<<` at `i` is an operator. In a `${…}` it is text, and in
    a substitution there an operator again (Q486). `spans` holds each as
    `(start, end, is_operator)`, a nested one after what holds it."""
    return next((live for a, b, live in reversed(spans) if a <= i < b), True)


def strip_heredocs(cmd):
    """Remove heredoc bodies from a shell command so their contents aren't lexed
    as command segments. A multi-line heredoc body would otherwise split into
    foreign segments (or contain an apostrophe that unbalances `shlex`), dropping
    an all-git chain from `allow` to a prompt (or a parse failure). Detects real
    `<<WORD` / `<<-WORD` operators (quote- and escape-aware, so a `<<` inside a
    string, a comment or arithmetic, or a `<<<` here-string, is not one) and drops
    each operator together with its body up to the terminator line; the rest of
    the command line — the git/gh invocation and anything after the terminator —
    is left to classify normally. Dropping the whole `<<WORD` operator (rather than re-emitting it)
    sidesteps `shlex`'s tokenization of `<<-` and quoted delimiters; the input
    redirection is irrelevant to git/gh classification.

    Security: a heredoc body is executed by the shell only when its delimiter is
    UNQUOTED — bash then expands the body, so a command substitution in it runs.
    A QUOTED delimiter (`<<'EOF'`, `<<"EOF"`, `<<\\EOF`) suppresses all expansion,
    so the body is inert data and is always safe to drop. An unquoted body is
    dropped for the substitutions in it (`_consume_heredoc_bodies`). On any
    parse uncertainty (unterminated heredoc, missing delimiter) it and its
    operator stay, so the normal pipeline sees them and defers (fail safe).

    Returns the text, and separately the unterminated body and all after it."""
    if '<<' not in cmd:
        return cmd, ''
    n = len(cmd)
    out = []
    i = 0
    quote = None
    line = 0              # where in `out` the text that decides a `#` starts
    opened = {'(': 0, '[': 0}     # brackets still open, which carry it back
    tick = -1             # the backtick closing the span this is in
    quiet = 0             # inside a `${…}`, where `#` is text, before this
    square = 0            # inside a `[…]` before this
    spans = []            # `opens_heredoc`'s
    lists = {}            # where in `out` each substitution in a `${…}` starts
    pending = []          # queued (delim, strip_tabs, quoted) awaiting bodies
    operators = []        # where in `out` each queued operator is
    arith_ends = {}       # `_dq_expansion_end`'s memo
    while i < n:
        c = cmd[i]
        if i == tick:                               # no quote outlasts its span
            quote = None
        if quote is not None:                       # inside '…' or "…"
            end = _dq_expansion_end(cmd, i, arith_ends) if quote == '"' else -1
            if end > i:                             # quotes in it are its own
                out.append(cmd[i:end]); i = end; continue
            out.append(c)
            if quote == '"' and c == '\\' and i + 1 < n:
                out.append(cmd[i + 1]); i += 2; continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c == '\\':                               # escaped next char
            out.append(cmd[i:i + 2]); i += 2; continue
        if c in ('"', "'"):
            quote = c; out.append(c); i += 1; continue
        if c == '`' and i > tick:
            tick = _scan_backticks(cmd, i + 1)[1] - 1
        if i in lists:
            lists[i] = len(out)
        inner = None if c != '#' else lists.get(
            next((a for a, b, _ in reversed(spans) if a <= i < b), None))
        if c == '#' and (i >= quiet or inner is not None) \
                and (len(out) == line or out[-1][-1:] in COMMENT_PRECEDERS):
            end = cmd.find('\n', i)
            end = min(n if end == -1 else end, tick if tick > i else n)
            if starts_comment(''.join(out[inner or line:]), cmd[i:end]):
                out.append(cmd[i:end]); i = end     # no quote or `<<` in it
                continue
        if cmd.startswith('${', i) and not FUNSUB_RE.match(cmd, i):
            end = _comment_free_end(cmd, i, False)
            if end < n and re.search('<<|#', cmd[i:end]) and opens_heredoc(spans, i):
                found = []
                command_substitutions(cmd[i:end], spans=found)
                process_substitutions(cmd[i:end], spans=found)
                spans += [(i, end, False), *((i + a, i + b, True) for a, b in found)]
                lists.update((i + a, None) for a, b in found)
            quiet, end = quiet if end >= n else max(quiet, end), i
        elif cmd.startswith(("$'", '((', '$['), i):  # no `<<` in these is one
            end = max(_ansi_c_end(cmd, i), _comment_free_end(cmd, i, False),
                      _arith_end(cmd, i) if c == '(' else i)
            if any(i < span < end for span in (tick, quiet, square)):
                end = i                             # never closes where it opened
        else:
            end = i
        if end > i:
            out.append(cmd[i:end]); i = end
            continue
        if cmd.startswith('<<<', i):                # here-string: no body
            out.append('<<<'); i += 3; continue
        if cmd.startswith('<<', i) and opens_heredoc(spans, i):    # drop it
            start, j = i, i + 2
            if j < n and cmd[j] == '-':
                strip_tabs = True; j += 1
            else:
                strip_tabs = False
            while j < n and cmd[j] in ' \t':
                j += 1
            delim, quoted, j = _read_heredoc_delim(cmd, j)
            if delim is None:
                return ''.join(out) + cmd[start:], ''   # no delimiter -> as-is
            pending.append((delim, strip_tabs, quoted))
            operators.append(len(out))
            out.append(cmd[start:j]); i = j
            continue
        out.append(c); i += 1
        if c in '()[]':
            k = '(' if c in '()' else '['
            opened[k] = max(0, opened[k] + (1 if c == k else -1))
            if c == '[':
                square = max(square, _subscript_end(cmd, i - 1))
        if c == '\n' and i > tick and not any(opened.values()) \
                and 'case' not in ''.join(out[line:]):
            line = len(out)                         # a `case` arm's `)` miscounts
        if c == '\n' and pending:                   # bodies follow the newline
            r = _consume_heredoc_bodies(cmd, i, pending)
            if r is None:                           # unterminated body
                return ''.join(out), cmd[i:]
            i, live = r
            for k in operators:
                out[k] = ''
            if live:
                out.append(live)
            pending, operators = [], []
    return ''.join(out), ''              # an operator with no body stays in it


def tokenize(cmd):
    """Lex a shell command into a flat token list (POSIX mode, punctuation
    grouping) with every separator run split into its operators. Quotes are
    respected and shell operators (`|`, `&&`, `>`, `;`, …) become their own
    tokens. Raises ValueError on unbalanced quotes."""
    return separate_keywords(split_separator_runs(lex(cmd)))


def extract_command_substitutions(token):
    """Return the list of inner command strings for every command substitution
    (`$(…)` or `` `…` ``) in a token, or None if the token carries a
    substitution construct that can't be cleanly extracted (an unbalanced `$(`
    or backtick). Scans the whole token, so multiple and trailing-text forms
    (`$(pwd)/sub`, `` `a` `b` ``) are all found; a nested `$(…)` is returned as
    part of its enclosing inner string for the caller to reject. Fails safe:
    an unbalanced construct returns None so the caller blocks."""
    subs = []
    i, n = 0, len(token)
    while i < n:
        c = token[i]
        if c == '`':
            j = token.find('`', i + 1)
            if j == -1:
                return None                    # unbalanced backtick
            subs.append(token[i + 1:j])
            i = j + 1
            continue
        if c == '$' and i + 1 < n and token[i + 1] == '(':
            depth, j = 1, i + 2
            while j < n and depth:
                if token[j] == '(':
                    depth += 1
                elif token[j] == ')':
                    depth -= 1
                j += 1
            if depth:
                return None                    # unbalanced $(
            subs.append(token[i + 2:j - 1])
            i = j
            continue
        i += 1
    return subs


def is_pure_substitution(inner):
    """True if the inner command of a `$(…)`/backtick substitution is a
    recognized pure, read-only, side-effect-free one (PURE_SUBSTITUTIONS). The
    inner must tokenize to EXACTLY a registry tuple with no separator/redirect
    token — so an appended command (`git branch --show-current; evil`), a
    redirect (`… > f`), or a nested substitution all fail the match and keep the
    chain deferring. Unbalanced quotes (shlex raises) fail safe to False."""
    try:
        toks = tokenize(inner)
    except ValueError:
        return False
    if any(t in SEPARATORS or t in REDIR for t in toks):
        return False
    return tuple(toks) in PURE_SUBSTITUTIONS


def has_shell_substitution(tokens):
    """True if any raw token hides a command the classifier never inspects:
    command substitution (`` `…` ``, `$(…)` or a funsub, including inside a
    quoted arg), process substitution (`<(…)`/`>(…)`), or an unrecognized operator run
    (`<>`) that would otherwise merge a trailing command into a git segment's
    args. A run of separators alone (`);`, `;;`) never reaches here whole:
    `split_separator_runs` has already split it. Must run over the RAW token
    stream (before redirect targets are stripped) so a substitution in a
    redirect target (`git diff > `evil``) is caught too. Like
    GIT_ESCAPE_HATCHES, this only downgrades a would-be `allow` to defer — it
    never suppresses an `ask`.

    A command substitution is the one exception that does NOT block: when every
    substitution in a token is a recognized pure/read-only one
    (PURE_SUBSTITUTIONS), the token is treated as substitution-free, so a common
    idiom (`gh pr view "$(git branch --show-current)"`,
    `git -C "$(git rev-parse --show-toplevel)" status`) stays auto-approvable.
    Any non-registry or unparseable substitution still blocks."""
    for t in tokens:
        if t.startswith('<(') or t.startswith('>(') or FUNSUB_RE.search(t):
            return True                        # process substitution or funsub — always blocks
        if '`' in t or '$(' in t:
            subs = extract_command_substitutions(t)
            if subs is None or any(not is_pure_substitution(s) for s in subs):
                return True
            continue                           # every substitution is pure — safe
        if t and all(c in PUNCT_CHARS for c in t) and t not in SEPARATORS and t not in REDIR \
                and getattr(t, 'quoted_from', None) is None:
            return True
    return False


def redirect_writes_file(op, target):
    """True if a redirect operator+target writes to a FILE, so a would-be
    `allow` should be downgraded to defer. Output-to-file operators
    (`>`, `>>`, `>|`, `&>`, `&>>`) always write. The dup operator `>&` writes
    only when its target is a filename rather than an fd number or `-`
    (`>&2`/`2>&1` duplicate a descriptor and create no file). Input redirects
    (`<`, `<<`, `<<<`, `<&`) never write. A redirect to `/dev/null` or a
    standard stream (DISCARD_TARGETS) creates no real file and never counts."""
    if target in DISCARD_TARGETS:
        return False
    if op in WRITE_REDIR_OPS:
        return True
    if op == '>&':
        return target is not None and target != '-' and not target.isdigit()
    return False


def command_segments(tokens, tail=None):
    """Split a flat token list (from `tokenize`) into simple-command segments.

    Returns a list of `(tokens, writes_file)` pairs, one per command separated
    by top-level operators (`&&`, `||`, `;`, `|`, `&`, newlines, subshell
    parens), with redirect targets stripped out. `writes_file` is True when the
    segment carries an output redirect to a FILE (`> f`, `2> f`, `&> f`,
    `>& f`) — used to downgrade a would-be `allow` to defer; fd-duplications
    (`2>&1`, `>&2`) and input redirects (`< f`) leave it False. A bare redirect
    with no command (`> f`) is kept as an empty writing segment so it still
    blocks auto-approval rather than vanishing.

    Leading reserved words are stripped, so `{ git push …; }`, `if …; then git
    commit`, `! git …` and a loop body are judged by the command bash runs
    rather than deferring on a keyword (Q302). Each pair carries a third item,
    `marks`: the separators and reserved words consumed since the previous
    segment, in source order, which `compound_layout` reads to scope a `cd`; a
    `tail` list, where given, takes the marks after the last segment. `function
    NAME` drops the name too. A bare `time` stays, for `peel_wrappers`; one
    with its own `-p` or `--` goes with them in the shared strip (Q241).
    """
    segments, cur, writes, marks, i = [], [], False, [], 0

    def close():
        body = strip_sh_keywords(cur)
        marks.extend(cur[:len(cur) - len(body)])
        if marks and marks[-1] == 'function' and body:
            rest = strip_sh_keywords(body[1:])
            marks.extend(body[1:len(body) - len(rest)])
            body = rest
        if marks and marks[-1] == 'time':
            body = [marks.pop()] + body
        if body or writes:
            segments.append((body, writes, marks[:]))
            del marks[:]

    while i < len(tokens):
        t = tokens[i]
        if is_operator(t, SEPARATORS):
            close()
            marks.append(t)
            cur, writes = [], False
            i += 1
            continue
        if is_operator(t, REDIR):
            # A bash fd prefix (`2>&1`, `1>out`, `0<in`) lexes as a separate
            # leading digit token immediately before the redirect operator; drop
            # it so it isn't read as a command positional (`git push origin HEAD
            # 2>&1` must not see `2` as a refspec). Restricted to a SINGLE digit
            # so a numeric branch name (`git push origin 123 >log`) isn't
            # mistaken for an fd, and only for operators that accept an fd prefix
            # (not `&>`/`&>>`, where a leading digit is a real argument).
            if t in FD_PREFIX_REDIR and cur and len(cur[-1]) == 1 and cur[-1].isdigit():
                cur.pop()
            target = tokens[i + 1] if i + 1 < len(tokens) else None
            if redirect_writes_file(t, target):
                writes = True
            i += 2 if i + 1 < len(tokens) else 1   # drop operator + its target
            continue
        cur.append(t)
        i += 1
    close()
    if tail is not None:
        tail.extend(marks)
    return segments


# --- Worktree grants (Q144) --------------------------------------------------
# `git worktree add` is the only moment that carries OWNERSHIP of a second
# checkout: workspace-guard cannot tell a checkout this session made from a peer
# session's, and an approval at first *use* would not either. So the approval is
# taken here and recorded for the session, and workspace-guard is what honours
# it. The namespace is shared because two guards must agree on it -- this one
# writes and never reads, that one reads and never writes.
#
# Off unless BRANCH_GUARD_WORKTREE_GRANTS=1. On its own this only ADDS a prompt;
# the payoff needs WORKSPACE_GUARD_SESSION_GRANTS=1 on the other side, so
# enabling one without the other is friction with no return.

WORKTREE_NAMESPACE = 'bouncer'
WORKTREE_ADD_VALUE_OPTS = frozenset({'-b', '-B', '--reason', '--lock-reason'})


def worktree_grants_enabled():
    return os.environ.get('BRANCH_GUARD_WORKTREE_GRANTS') == '1'


def worktree_add_path(inv, cwd):
    """The directory `git worktree add` would create, absolute, or None.

    Flags are skipped the same way `parse_invocation` skips globals, with the
    value-taking ones consuming their argument -- `add -b topic ../wt` names
    `../wt`, not `topic`.
    """
    args = (inv.get('args') or [])[1:]          # drop the 'add' word itself
    i = 0
    while i < len(args):
        t = args[i]
        if t == '--':
            i += 1
            break
        if not t.startswith('-'):
            break
        i += 2 if t in WORKTREE_ADD_VALUE_OPTS else 1
    if i >= len(args):
        return None
    path = args[i]
    if not os.path.isabs(path):
        path = os.path.join(cwd, path)
    return os.path.realpath(path)


def record_worktree_grant(data):
    """The command RAN, so the operator approved the ask. Record the checkouts
    it created. Emits nothing: a PostToolUse hook has no decision to make."""
    if not worktree_grants_enabled():
        return
    if (data.get('tool_name') or '') != 'Bash':
        return
    cmd = (data.get('tool_input') or {}).get('command') or ''
    if not cmd.strip():
        return
    try:
        tokens = tokenize(command_text(cmd))
    except ValueError:
        return
    cwd = data.get('cwd') or os.getcwd()
    paths = set()
    for seg, _writes, _marks in command_segments(tokens):
        inv = parse_invocation(seg)
        if not inv or inv.get('prog') != 'git' or inv.get('sub') != 'worktree':
            continue
        if inv['wrapped']:
            continue          # `sudo`, `env -C`: not provably this session's tree
        args = inv.get('args') or []
        if not args or args[0] != 'add':
            continue
        path = worktree_add_path(inv, cwd)
        if path:
            paths.add(path)
    record_grants(WORKTREE_NAMESPACE, data.get('session_id'), paths,
                  'approved `git worktree add`')


# --- Branches this session created (Q309) ----------------------------------
# A push of a branch other than the worktree's asks, because the guard cannot
# tell a branch the session started from a peer's. Creation is the one moment
# that shows ownership, and only when the name was free: so the PreToolUse
# side notes each name a command is about to create that has no local branch
# and no remote-tracking ref, and the PostToolUse side grants the ones that
# now exist. A push to a granted branch then allows the way the worktree
# branch's does. Keyed by the repository's common dir, since worktrees share
# branches and two repositories do not.

BRANCH_NAMESPACE = 'branch-guard'
PENDING_TTL = 600             # bounds the store; the tool_use_id is what scopes a mark


def created_branch_name(inv):
    """The branch a creating form names — `checkout -b`, `switch -c` or
    `--create`, `worktree add -b`, or a flag-less `git branch <new> [<start>]`
    — or None. The -B/-C forms reset a name that may exist, so they show no
    ownership; a protected name is never granted."""
    sub, args = inv['sub'], inv['args'] or []
    if sub == 'checkout':
        name = force_create_name(args, 'b', {'b', 'B'})
    elif sub == 'switch':
        name = force_create_name(args, 'c', {'c', 'C'}, '--create')
    elif sub == 'worktree' and args[:1] == ['add']:
        name = force_create_name(args[1:], 'b', {'b', 'B'})
    elif sub == 'branch' and 1 <= len(args) <= 2 \
            and not any(a.startswith('-') for a in args):
        name = args[0]
    else:
        return None
    if not name or set(name) & NON_LITERAL_PATH_CHARS or is_protected(name):
        return None
    return name


def branch_creations(data):
    """(cwd, name) for each branch a Bash command creates. Empty when the
    command changes directory anywhere: this walk does not follow a `cd`, and
    a grant keyed to the wrong repository is a grant on a peer's branch."""
    cmd = (data.get('tool_input') or {}).get('command') or ''
    try:
        tokens = tokenize(command_text(cmd))
    except ValueError:
        return []
    cwd = data.get('cwd') or os.getcwd()
    out = []
    for seg, _writes, _marks in command_segments(tokens):
        if cd_destination(seg, cwd)[0] or seg[:1] in (['pushd'], ['popd']):
            return []
        inv = parse_invocation(seg)
        if not inv or inv.get('prog') != 'git' or inv['wrapped']:
            continue
        name = created_branch_name(inv)
        if name is None:
            continue
        here = invocation_cwd(cwd, inv)
        if here is None:
            return []
        out.append((here, name))
    return out


def git_common_dir(cwd):
    r = run_git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    return os.path.realpath(r.stdout.strip())


def remote_tracks(cwd, name):
    """True/False if some remote-tracking ref carries <name>; None if unknown."""
    r = run_git(cwd, 'for-each-ref', '--format=%(refname)',
                'refs/remotes/*/' + name)
    if r is None or r.returncode != 0:
        return None
    return bool(r.stdout.strip())


def note_branch_creations(data):
    """PreToolUse: mark each name this command is about to create while it is
    still free. Nothing is granted here — the command has not run. The mark
    carries the tool_use_id, so only this command's PostToolUse can redeem
    it: a Pre whose command never ran leaves nothing a later one can use."""
    tuid = data.get('tool_use_id')
    if not tuid:
        return
    pending = set()
    for here, name in branch_creations(data):
        common = git_common_dir(here)
        if common and branch_exists(here, name) is False \
                and remote_tracks(here, name) is False:
            pending.add(f'pending:{tuid}:{common}:{name}')
    record_grants(BRANCH_NAMESPACE, data.get('session_id'), pending,
                  'free before the creating command ran', ttl=PENDING_TTL)


def record_branch_grants(data):
    """PostToolUse: grant each name that was free before the command and
    exists after it."""
    sid, tuid = data.get('session_id'), data.get('tool_use_id')
    if not tuid:
        return
    pending = load_grants(BRANCH_NAMESPACE, sid, ttl=PENDING_TTL)
    made = set()
    for here, name in branch_creations(data):
        common = git_common_dir(here)
        if common and f'pending:{tuid}:{common}:{name}' in pending \
                and branch_exists(here, name) is True:
            made.add(f'created:{common}:{name}')
    record_grants(BRANCH_NAMESPACE, sid, made, 'created by this session')


def owned_branches(cwd, session_id):
    """Names this session created in the repository at <cwd>. Reads the store
    first, so a session that created nothing costs no git call."""
    granted = [t for t in load_grants(BRANCH_NAMESPACE, session_id)
               if t.startswith('created:')]
    common = git_common_dir(cwd) if granted else None
    if common is None:
        return frozenset()
    prefix = f'created:{common}:'
    return frozenset(t[len(prefix):] for t in granted if t.startswith(prefix))


def sudo_login(tok):
    """True if a sudo option word sets `-i`, which runs the command from the
    target user's home directory rather than from this one."""
    if tok.startswith('--'):
        return tok == '--login'
    for char in tok[1:]:
        if char == 'i':
            return True
        if '-' + char in WRAPPER_VALUE_OPTS['sudo']:
            return False                            # the rest is its value
    return False


def peel_wrappers(argv, assigned=None):
    """(argv, chdir): `argv` with its leading command wrappers removed, and the
    directories they moved the command to first, in order — None for a hop
    that names no directory under this one (a chroot, a login shell, a missing
    value). argv is None when a wrapper runs nothing (`command -v git`). The
    operands `env` and `sudo` assign from are appended to ``assigned`` when one
    is passed."""
    chdir = []
    while argv:
        head = argv[0].rsplit('/', 1)[-1]
        if head not in WRAPPER_VALUE_OPTS:
            break
        value_opts = WRAPPER_VALUE_OPTS[head]
        argv = argv[1:]
        ended = False
        while True:
            # A bare `-` is env's `-i`; to every other wrapper it is an operand.
            while argv and argv[0].startswith('-') and (argv[0] != '-' or head == 'env'):
                if argv[0] == '--':
                    argv, ended = argv[1:], True
                    break
                if head == 'command' and set(argv[0][1:]) & {'v', 'V'}:
                    return None, chdir              # a lookup: runs nothing
                if head == 'sudo' and sudo_login(argv[0]):
                    chdir.append(None)
                used, opt, value = wrapper_option(argv, value_opts)
                if opt in WRAPPER_CHDIR_OPTS.get(head, ()):
                    chdir.append(None if opt in WRAPPER_CHROOT_OPTS else value)
                if head == 'env' and opt in ENV_SPLIT_OPTS and value is not None:
                    try:
                        argv = shlex.split(value) + argv[used:]
                    except ValueError:
                        return None, chdir
                    continue
                argv = argv[used:]
            if head not in ('env', 'sudo') or (head == 'sudo' and ended):
                break
            # env takes any operand holding `=` as an assignment, wider than
            # the shell's rule (Q218); sudo passes its own the same way, but
            # assigns nothing after `--`, where `A=1` is the program it runs.
            took = False
            while argv and '=' in argv[0]:
                if assigned is not None:
                    assigned.append(argv[0])
                argv, took = argv[1:], True
            # sudo goes back to its options after an operand, so the two
            # interleave: `sudo A=1 -u root git …` (Q275). env does not.
            if head == 'env' or not took or not argv[:1] \
                    or not argv[0].startswith('-'):
                break
        if head == 'timeout' and argv:
            argv = argv[1:]                         # the DURATION operand
    return argv, chdir


def spell_out_long_opts(sub, args):
    """`args` with each abbreviated long option written in full, as git's
    option parser reads it: an exact spelling stands, a unique prefix among
    the subcommand's `GIT_LONG_OPTS` becomes that option (`--forc=x` is
    `--force=x`), and anything else is left as typed, since git refuses it
    and runs nothing. `--n` and `--no` never expand, as git calls both
    unknown. `git worktree <cmd>` reads the list for its own subcommand."""
    if sub == 'worktree':
        sub = 'worktree ' + next((a for a in args if not a.startswith('-')), '')
    names = GIT_LONG_OPTS.get(sub)
    if not names:
        return args
    out = []
    for i, a in enumerate(args):
        if a == '--':
            return out + args[i:]
        name, eq, value = a.partition('=')
        if a.startswith('--') and name not in names and name not in ('--n', '--no'):
            matches = [o for o in names if o.startswith(name)]
            if len(matches) == 1:
                a = matches[0] + eq + value
        out.append(a)
    return out


def parse_invocation(tokens):
    """If a segment is a `git` or `gh` invocation, return
    {'prog', 'sub', 'args', 'globals', 'wrapped', 'chdir', 'env'}; otherwise
    None. Strips leading env assignments, command wrappers (`peel_wrappers`)
    and program global options so `FOO=bar git -C path -c k=v commit -m x` ->
    {'prog': 'git', 'sub': 'commit', 'args': ['-m','x'],
     'globals': ['-C','path','-c','k=v'], 'wrapped': False, 'chdir': [],
     'env': {'FOO': 'bar'}}. `env` maps every variable the command sets for
    git, from the prefix and from an `env` or `sudo` operand, to its value —
    None for `NAME+=v`, whose result depends on what was already set."""
    i, env = 0, {}
    while i < len(tokens) and is_assignment(tokens[i]):
        name, form, value = split_assignment(tokens[i])
        if form != ASSIGN_SUBSCRIPT:
            env[name] = value if form == ASSIGN_PLAIN else None
        i += 1
    operands = []
    peeled, chdir = peel_wrappers(tokens[i:], operands)
    for t in operands:
        name, _, value = split_assignment(t, append_is_operator=False)
        env[name] = value
    if not peeled:
        return None
    wrapped = tokens[i].rsplit('/', 1)[-1] in WRAPPER_VALUE_OPTS
    tokens, i = peeled, 0
    prog = tokens[i].rsplit('/', 1)[-1]
    if prog not in ('git', 'gh'):
        return None
    start = i = i + 1
    value_opts = GIT_VALUE_OPTS if prog == 'git' else GH_VALUE_OPTS
    while i < len(tokens):
        t = tokens[i]
        if t == '--':
            i += 1
            break
        if not t.startswith('-'):
            break
        i += 2 if t in value_opts else 1
    sub = tokens[i] if i < len(tokens) else None
    args = tokens[i + 1:] if i < len(tokens) else []
    if prog == 'git':
        args = spell_out_long_opts(sub, args)
    return {'prog': prog, 'sub': sub, 'args': args, 'globals': tokens[start:i],
            'wrapped': wrapped, 'chdir': chdir, 'env': env}


def is_safe_read_filter(tokens):
    """True if a non-git segment is a pure read-only filter (a pager/formatter
    like `head`/`tail`/`wc`) safe to ride along after a recognized-safe git/gh
    segment in a pipe (`git log | head -20`). Requires the program (after
    stripping a leading path and any env prefix, like `parse_invocation`) to be
    in SAFE_READ_FILTERS and the segment to have NO non-flag positional argument
    — so it consumes stdin, not a file. `head`, `head -20`, `wc -l`, `tail -n 5`
    qualify; `cat file`, `sort big.txt` (read a file — workspace-guard's domain)
    and `sort -ofile` (writes a file) do not. Value-consuming options
    (`tail -n 5`) are accounted for so their value isn't read as a positional;
    a write option (`sort -o`) disqualifies. Fails safe: any token it can't
    prove is stdin-only makes the segment defer rather than allow."""
    i = 0
    while i < len(tokens) and is_assignment(tokens[i]):
        i += 1
    if i >= len(tokens):
        return False
    prog = tokens[i].rsplit('/', 1)[-1]
    if prog not in SAFE_READ_FILTERS:
        return False
    value_opts = FILTER_VALUE_OPTS.get(prog, frozenset())
    args = tokens[i + 1:]
    j = 0
    while j < len(args):
        t = args[j]
        if t == '--':
            # Everything after `--` is a positional (a file path); only a bare
            # trailing `--` is acceptable.
            return j == len(args) - 1
        if t == '-':
            j += 1                       # bare `-` means stdin, not a file
            continue
        if t.startswith('-'):
            if FILTER_WRITE_OPT_RE.match(t):
                return False             # writes a file (e.g. sort -o) -> defer
            j += 2 if t in value_opts else 1
            continue
        return False                     # a non-flag positional (file path)
    return True


def is_benign_segment(tokens):
    r"""True if a non-git segment is a side-effect-free no-op/label command
    (program in BENIGN_COMMANDS after stripping a leading path and any env
    prefix, like `parse_invocation`). The caller must independently ensure the
    segment has no file-writing redirect (`command_segments`' writes flag) and
    the command has no shell substitution (`has_shell_substitution`); with those
    closed these write only to stdout or set an exit status, so one can ride
    along after a recognized-safe git/gh segment. `echo "label"`,
    `printf '%s\n' x`, `true`, `:` qualify; the gating elsewhere still defers
    `echo x > f` (redirect) and `echo $(…)` (substitution). No option/positional
    inspection is needed: with redirect and substitution closed, no argument to
    these programs writes a file or runs code."""
    i = 0
    while i < len(tokens) and is_assignment(tokens[i]):
        i += 1
    if i >= len(tokens):
        return False
    prog = tokens[i].rsplit('/', 1)[-1]
    return prog in BENIGN_COMMANDS


def is_literal_path(token):
    """True if a path token resolves without running a shell — no expansion, no
    substitution, no glob, no `~`."""
    return bool(token) and not token.startswith('~') \
        and not (set(token) & NON_LITERAL_PATH_CHARS)


def resolve_path(cwd, path):
    """`path` as an absolute realpath, or None when it is relative and the
    directory it would resolve against is itself unknown. `realpath` is what
    makes two spellings of one worktree compare equal."""
    if os.path.isabs(path):
        return os.path.realpath(path)
    if cwd is None:
        return None
    return os.path.realpath(os.path.join(cwd, path))


def is_cd_substitution(inner):
    try:
        return tuple(tokenize(inner)) in CD_SUBSTITUTIONS
    except ValueError:
        return False


def cd_target(token, cwd):
    """A `cd` operand as `cd_substitution` computes it, with a leading `~` or
    `~/` replaced by the home directory. bash expands that only where neither
    character is quoted. One in a command that names HOME any other way than
    by reading it is left unread."""
    quoted_from = getattr(token, 'quoted_from', None)
    if token.split('/', 1)[0] == '~' \
            and (quoted_from is None or quoted_from > 1) \
            and not re.search(r'(?<![$\w{])HOME\b', _bash_command):
        return (os.environ.get('HOME') or '~') + token[1:]
    return cd_substitution(token, cwd)


def cd_substitution(token, cwd):
    """`token` with a leading double-quoted `$(pwd)` or
    `$(git rev-parse --show-toplevel)` replaced by the directory it prints
    from `cwd`, as workspace-guard's `cd` tracker computes it; the token
    itself when it opens with neither, and None when that directory is
    unknown. Unquoted, the lexer splits a `$(` apart, and single-quoted or
    escaped it is literal text, which posix shlex leaves indistinguishable
    from the substitution, so an escaped one anywhere in the command keeps it
    unread."""
    if not token.startswith('$(') or getattr(token, 'quotes', None) != {'"'} \
            or ESCAPED_SUBST_RE.search(_bash_command):
        return token
    end = token.find(')')
    if end < 0 or not is_cd_substitution(token[2:end]):
        return token
    if 'rev-parse' in token[2:end]:
        here = worktree_root(cwd) if cwd else None
    else:
        here = cwd
    return None if here is None else here + token[end + 1:]


def held_by_another(rp, session_id, transcript):
    """True when resolved path `rp` is a checkout this session cannot be the
    one to give up: a direct child of a `.claude/worktrees` directory, which is
    a session's own working tree and is kept after the session ends, or a path
    in Claude Code's temp root outside this session's own tree."""
    parent = os.path.dirname(rp)
    if os.path.basename(parent) == 'worktrees' \
            and os.path.basename(os.path.dirname(parent)) == '.claude':
        return True
    root = claude_tmp_root()
    return (rp == root or rp.startswith(root + os.sep)) \
        and not is_own_scratch(rp, session_id, transcript)


def cd_destination(tokens, cwd):
    """Where a `cd` segment leaves the shell, as (is_cd, directory):

      (True, path)  — a `cd` with a single literal operand, or one
                      `cd_target` computes
      (True, None)  — a `cd` the hook can't follow: no operand (`$HOME`),
                      `cd -` (`$OLDPWD`), or a `$VAR`/`$(…)`/glob/`~user` target
      (False, None) — not a `cd` at all

    The two True cases are what separate re-aiming a probe from standing it
    down; guessing at the third would answer about the tree the command has
    already left."""
    i = 0
    while i < len(tokens) and is_assignment(tokens[i]):
        i += 1
    if i >= len(tokens) or tokens[i].rsplit('/', 1)[-1] != 'cd':
        return (False, None)
    # An option is skipped over (`cd -P dir`, `cd -- dir`); the first operand
    # decides. `cd -` and a bare `cd` have no operand at all, so they fall out
    # of the loop to the untrackable answer below.
    for t in tokens[i + 1:]:
        if t.startswith('-'):
            continue
        t = cd_target(t, cwd)
        if t is None or not is_literal_path(t):
            return (True, None)
        return (True, resolve_path(cwd, t))
    return (True, None)


# Set for the second pass over a command, which `failed_cd_verdicts` makes when
# the first met a `cd` that `cd_may_fail` doubts.
_cd_fails = False
_cd_doubted = False


def cd_may_fail(tokens, cwd):
    """True for a `cd` segment that may leave the shell where it was (Q436):
    its target is no directory now, though an earlier segment may be about to
    make it; or it has a second operand or an option some bash rejects. bash 5
    fails `cd a b`, and bash 3.2 takes the first operand.

    A target only the shell can compute is not doubted here."""
    i = 0
    while i < len(tokens) and is_assignment(tokens[i]):
        i += 1
    operands, options = [], True
    for t in tokens[i + 1:]:
        if options and t.startswith('-') and t != '-':
            options = t != '--'
            if options and not set(t[1:]) <= set('LP'):
                return True
        else:
            options = False
            operands.append(t)
    if len(operands) != 1 or operands[0] == '-':
        return len(operands) > 1
    t = cd_target(operands[0], cwd)
    if t is None or not is_literal_path(t) or not (cwd or os.path.isabs(t)):
        return False
    # bash fails `missing/../sibling` on its first part. `resolve_path` folds
    # that into a directory that is there, and so does `isdir` on Windows.
    ahead = [t[:m.start()] for m in re.finditer(r'/\.\.(?=/|$)', t)]
    return not all(os.path.isdir(os.path.join(cwd or '/', d))
                   for d in ahead + [t])


GROUP_CLOSERS = {'(': ')', '{': '}', 'if': 'fi', 'while': 'done',
                 'until': 'done', 'for': 'done', 'select': 'done',
                 'case': 'esac'}


def loop_head(seg):
    """True for a `for`/`select` segment, which opens a body that `done`
    closes; neither word is in the shared keyword set, so it stays in `seg`."""
    return bool(seg) and seg[0] in ('for', 'select') \
        and getattr(seg[0], 'quoted_from', None) is None


def compound_layout(segments, tail):
    """The command in source order, each segment's index between the marks
    `command_segments` recorded, with every opener's closer and the positions
    that run apart from the shell (Q302).

    Bash forks a pipeline stage and a backgrounded list, so a `cd` in one, or
    in a group that is one, moves nothing after it, the same as inside `( … )`.
    An `&&`/`||` list ending in `&` is backgrounded whole."""
    flat = []
    for i, (_, _, marks) in enumerate(segments):
        flat += marks + [i]
    flat += tail
    match, stack = {}, []
    for p, m in enumerate(flat):
        if isinstance(m, int):
            if loop_head(segments[m][0]):
                stack.append((p, 'for'))
        elif m in GROUP_CLOSERS:
            stack.append((p, m))
        elif stack and GROUP_CLOSERS[stack[-1][1]] == m:
            match[stack.pop()[0]] = p

    def runs_apart(first, last):
        j = first - 1
        while j >= 0 and flat[j] == '\n':
            j -= 1
        if j >= 0 and flat[j] in ('|', '|&'):
            return True
        j = last + 1
        if j < len(flat) and flat[j] in ('|', '|&'):
            return True
        while j < len(flat):
            if j in match:
                j = match[j] + 1
            elif flat[j] == '&':
                return True
            elif isinstance(flat[j], int) \
                    or flat[j] in ('&&', '||', '|', '|&', '!'):
                j += 1
            else:
                return False
        return False

    return flat, {p for p, m in enumerate(flat)
                  if (runs_apart(p, match[p]) if p in match
                      else isinstance(m, int) and runs_apart(p, p))}


def group_cwd(frames, flat, apart, pos, cwd):
    """The cwd after the mark at `flat[pos]` opens or closes a compound
    command (Q302).

    `frames` is the stack of open groups, `[opener, cwd at entry, conditional,
    forked]`, carried across a command's marks. Bash runs `{ }`, `if` and loop
    bodies in the current shell, so a `cd` in one moves every later segment,
    and runs `( )` and anything `compound_layout` found apart in a fork, so
    leaving one restores the cwd it was entered with. A body that may run
    zero times — a conditional, a loop, a function body, which runs only where
    it is called — leaves the cwd unknown if it moved: None, which stands the
    probes down as a `cd $VAR` does."""
    m = flat[pos]
    if isinstance(m, int) or m in GROUP_CLOSERS:
        fn = m == '{' and (flat[pos - 1:pos] == ['function']
                           or flat[pos - 2:pos] == ['(', ')'])
        frames.append(['for' if isinstance(m, int) else m, cwd,
                       fn or m not in ('(', '{'), pos in apart])
    elif frames and GROUP_CLOSERS[frames[-1][0]] == m:
        opener, entry, conditional, forked = frames.pop()
        if opener == '(' or forked:
            cwd = entry
        elif conditional and cwd != entry:
            cwd = None
    elif m in ('else', 'elif') and frames and frames[-1][0] == 'if' \
            and cwd != frames[-1][1]:
        cwd = None
    return cwd


def holds_funsub(seg):
    """True where a word holds a funsub the shell itself runs: one
    `mask_funsubs` numbered. Any other sits in a subshell or is quoted text,
    unless the command holds the sentinel, when none is numbered."""
    return any(FUNSUB_MARK_RE.search(t) or unmasked_funsub(t) for t in seg)


def unmasked_funsub(tok):
    return '\x1e' in _bash_command and FUNSUB_RE.search(tok)


def mask_funsubs(text):
    """`text` with each outermost funsub replaced by a `${…}` word numbering
    its body, and the bodies. The lexer splits an unquoted funsub apart, so
    this is what lets the cwd walk read one whole (Q427). A funsub inside a
    process substitution runs in that subshell and is left as it is, as is a
    text already holding the sentinel."""
    if '\x1e' in text:
        return text, []
    spans, flags, pspans = [], [], []
    found = command_substitutions(text, spans=spans, funsubs=flags)
    process_substitutions(text, spans=pspans)
    out, bodies, last = [], [], 0
    for body, (start, end), funsub in zip(found, spans, flags):
        if funsub and not any(s <= start < e for s, e in pspans):
            out += [text[last:start], '${\x1e%d\x1e}' % len(bodies)]
            bodies.append(body)
            last = end
    return ''.join(out) + text[last:], bodies


def list_exit(text, cwd, depth):
    """The cwd a funsub's list leaves the shell in, walked as the command
    around it is, or None where that walk ends unknown."""
    if cwd is None or depth >= MAX_BODY_DEPTH:
        return None
    masked, bodies = mask_funsubs(command_text(text))
    try:
        tokens = tokenize(masked + '\n:')
    except ValueError:
        return None
    tail = []
    segments = command_segments(tokens, tail)
    invs = [parse_invocation(s) for s, _, _ in segments]
    here = None
    for _, here in segment_cwds(segments, tail, invs, cwd,
                                funsub_exit=funsub_exits(bodies, depth + 1)):
        pass
    return here


def funsub_exits(bodies, depth):
    """For `segment_cwds`: the cwd a segment's numbered funsubs leave the
    shell in, each walked from where the last one left it."""
    def exit_cwd(seg, cwd):
        for t in seg:
            if unmasked_funsub(t):
                return None
            for k in FUNSUB_MARK_RE.findall(t):
                cwd = list_exit(bodies[int(k)], cwd, depth)
        return cwd
    return exit_cwd


def joined_by(flat, pos):
    """The `&&` or `||` joining the element that opens at `flat[pos]` to the
    one before it in its and-or list, or None where it starts the list."""
    j = pos - 1
    while j >= 0 and flat[j] in ('\n', '!'):
        j -= 1
    return flat[j] if j >= 0 and flat[j] in ('&&', '||') else None


def ends_and_run(flat, pos):
    """True when the mark at `flat[pos]` ends a run of `&&`: an `||`, or the
    end of the list. A newline after an operator continues the list, and an
    opener starts the next element rather than ending this one."""
    m = flat[pos]
    if m in GROUP_CLOSERS or m in ('&&', '|', '|&', '!'):
        return False
    if m == '\n':
        j = pos - 1
        while j >= 0 and flat[j] == '\n':
            j -= 1
        return not (j >= 0 and flat[j] in ('&&', '||', '|', '|&'))
    return True


def segment_cwds(segments, tail, invs, seg_cwd, runs_funsub=holds_funsub,
                 funsub_exit=lambda seg, cwd: None):
    """Each segment's index with the cwd it runs in, in source order, or None
    where the hook can't name it.

    A literal `cd` moves the cwd for everything after it, scoped the way bash
    scopes it (Q302). A funsub runs in the current shell, as its word is
    expanded, so a `cd` in one moves its own segment and its caller too:
    from a segment `runs_funsub` names, the cwd is where `funsub_exit` says
    its funsubs left it, scoped as a `cd` there would be, and unknown where
    that is None, as after a `cd $VAR` (Q383, Q427). A `cd`, or a `{ }` that
    moved the cwd, behind `&&` or `||` may not run (Q303). Behind `&&` it
    holds along the run of `&&` after it, since nothing there runs unless it
    did; past that run, or behind `||`, it is unknown, since bash may be in
    either tree. A `cd` that stays in the worktree it left is followed as
    before: both trees are one.

    Every `cd` is taken to land, except in the pass `failed_cd_verdicts`
    makes. There one that may fail moves nothing, and the segments that run
    only if it landed, the `&&` run after it, are not yielded."""
    global _cd_doubted
    frames, sure, joins, roots = [], [False], [], {}
    unreached = [False]
    flat, apart = compound_layout(segments, tail)

    def behind(op, prior, dest):
        if dest is None or op is None or prior is not None \
                and same_worktree(prior, dest, roots):
            return dest
        if op == '&&':
            sure[-1] = True
        elif op == '||':
            return None
        return dest

    def step(pos, cwd):
        # One `sure` flag per open group, and a group behind `&&`/`||` that
        # moved the cwd is judged the way a `cd` there is.
        depth, top = len(frames), frames[-1] if frames else None
        cwd = group_cwd(frames, flat, apart, pos, cwd)
        if len(frames) > depth:
            sure.append(False)
            unreached.append(False)
            joins.append(joined_by(flat, pos))
        elif len(frames) < depth:
            sure.pop()
            unreached.pop()
            op = joins.pop()
            if cwd != top[1] and top[0] != '(' and not top[3]:
                cwd = behind(op, top[1], cwd)
        return cwd

    for pos, at in enumerate(flat):
        if not isinstance(at, int):
            if ends_and_run(flat, pos):
                unreached[-1] = False
                if sure[-1]:
                    seg_cwd, sure[-1] = None, False
            seg_cwd = step(pos, seg_cwd)
            continue
        seg = segments[at][0]
        if loop_head(seg):
            seg_cwd = step(pos, seg_cwd)
        if any(unreached):
            continue
        moved = runs_funsub(seg)
        own = funsub_exit(seg, seg_cwd) if moved else seg_cwd
        yield at, own
        if pos in apart:
            continue
        # A `case` arm ends at a `;;` no mark records, so the next arm would
        # inherit a `cd` bash never ran there.
        if moved:
            seg_cwd = (None if own is None or any(f[0] == 'case' for f in frames)
                       else behind(joined_by(flat, pos), seg_cwd, own))
        if invs[at] is None:
            is_cd, dest = cd_destination(seg, seg_cwd)
            if is_cd and cd_may_fail(seg, seg_cwd):
                _cd_doubted = True
                if _cd_fails:
                    unreached[-1] = flat[pos - 1:pos] != ['!']
                    continue
            if is_cd:
                seg_cwd = (None if any(f[0] == 'case' for f in frames)
                           else behind(joined_by(flat, pos), seg_cwd, dest))


def expand_bound(tok, values):
    """`tok` with each `$NAME`/`${NAME}` that `values` holds replaced by its
    value. A word with any single-quoted part is left alone: inside one `$` is
    a literal, and posix shlex has already stripped the quotes that said so.
    So is a reference that a quote or an escape splits, since bash reads none
    in `$"S"` and `$S` alone in `$S"x"`, and so is `~$NAME`, which would come
    out as a `~/` bash never expands."""
    if not values or '$' not in tok or "'" in getattr(tok, 'quotes', ()) \
            or tok.startswith('~') and tok[1:2] != '/':
        return tok
    cuts = {p for a, b, _ in getattr(tok, 'quoted_runs', ()) for p in (a, b)}

    def value(m):
        whole = not any(m.start() < p < m.end() for p in cuts)
        return (values if whole else {}).get(m.group(1) or m.group(2), m.group(0))

    out = VAR_REF_RE.sub(value, tok)
    if out == tok:
        return tok
    word = QuotedStr(out)
    for attr in ('quotes', 'quoted_from', 'quoted_chars', 'glued'):
        setattr(word, attr, getattr(tok, attr, getattr(QuotedStr, attr)))
    return word


def bind_assignments(seg, values, sure, escaped=frozenset()):
    """Fold a segment made only of `NAME=word` assignments into `values`.

    True when each was a literal path word and bound. None when one was not, or
    when the segment may not have run (`sure` false) or its name is `escaped`:
    the name is unknown from here on, so it is dropped. False for any other segment, and for a name the
    walk cannot cross at all. A name in the hook's own environment is one,
    because it is probably exported, and its new value would reach git as well;
    the Bash tool's shell inherits Claude Code's environment, though its
    profile may export more, which UNBINDABLE_PREFIXES covers for the names git
    reads."""
    if not seg or not all(is_assignment(t) for t in seg):
        return False
    bound = True
    for t in seg:
        name, form, raw = split_assignment(t)
        if form != ASSIGN_PLAIN or name in BASH_VARIABLES or name in os.environ \
                or name.startswith(UNBINDABLE_PREFIXES):
            return False
        value = raw if "'" in getattr(t, 'quotes', ()) else expand_bound(raw, values)
        if sure and name not in escaped and is_literal_path(value) \
                and not any(c.isspace() for c in value):
            values[name] = str(value)
        else:
            values.pop(name, None)
            bound = None
    return bound


def keeps_variables(seg):
    """True for a segment that runs one of VARIABLE_KEEPERS. `printf -v NAME`
    and a `%n` set a variable, and so may a format the shell computes or a
    brace or glob expands to several words."""
    prog = seg[0].rsplit('/', 1)[-1] if seg else ''
    if prog != 'printf':
        return prog in VARIABLE_KEEPERS
    dashed = seg[1:2] == ['--']
    fmt = (seg[2:3] if dashed else seg[1:2]) or ['']
    runs = getattr(fmt[0], 'quoted_runs', ())
    for i, c in enumerate(fmt[0]):
        how = next((q for a, b, q in runs if a <= i < b), None)
        if c in '$`' and how not in ("'", '\\') or c in '{*?[' and how is None:
            return False
    return not (PRINTF_N_RE.search(fmt[0])
                or not dashed and fmt[0].startswith('-'))


def bind_literal_vars(cmd, segments, tail):
    """`segments` with each variable a leading literal assignment sets
    substituted into the git/gh segments after it, and the indices of those
    assignments, which `judge_segments` reads as `benign`.

    Only the opening run of assignments, git/gh invocations, plain `cd`s and
    VARIABLE_KEEPERS is walked: a program cannot change the shell's variables,
    a `cd` changes only PWD, OLDPWD and DIRSTACK, which never bind, and
    anything else might.
    A bound value is substituted into a `cd` target too, so `cd_destination`
    can follow `cd "$S/repo"`. An assignment binds only where it certainly
    ran and lasted: at the start of its and-or list, not followed by `||`,
    not in a pipeline stage, a background job or a `( )`. Elsewhere, or with a
    value only the shell can compute, it unbinds its name.

    The value goes into every later git/gh word, not only the operand that
    needed it, because the `benign` would otherwise let an arm read `$B` as an
    opaque name: `B=main; git branch -f "$B"` must be judged on `main`. A name
    that follows a `\\$` anywhere never binds, since the lexer cannot say which
    `$` it escaped inside double quotes, and an expansion that can assign stops
    the walk, since the shell runs it whichever command holds it."""
    if ASSIGNING_RE.search(cmd):
        return segments, frozenset()
    flat, apart = compound_layout(segments, tail)
    out, values, bound, depth = list(segments), {}, set(), 0
    escaped = frozenset(ESCAPED_NAME_RE.findall(cmd))
    for pos, at in enumerate(flat):
        if not isinstance(at, int):
            # `f()` opens a function, whose body runs with later values.
            if at == '(' and flat[pos + 1:pos + 2] != [')']:
                depth += 1
            elif at == ')' and depth:
                depth -= 1
            elif at not in BINDING_MARKS:
                break
            continue
        seg, writes, marks = segments[at]
        if parse_invocation(seg) is not None or seg[:1] == ['cd']:
            out[at] = ([expand_bound(t, values) for t in seg], writes, marks)
            continue
        if keeps_variables(seg):
            continue
        nxt = pos + 1
        while nxt < len(flat) and flat[nxt] == '\n':
            nxt += 1
        sure = not (writes or depth or pos in apart or flat[nxt:nxt + 1] == ['||']
                    or joined_by(flat, pos) is not None)
        took = bind_assignments(seg, values, sure, escaped)
        if took is False:
            break
        if took:
            bound.add(at)
    return out, frozenset(bound)


def ref_to_branch(ref, current):
    """Map one side of a push refspec to (branch_name_or_None, is_wildcard,
    non_branch_ref_or_None). `HEAD` -> current branch; `refs/heads/x` -> `x`; an
    empty side (a deletion's source) -> all None; a `*` glob sets the wildcard
    flag. A bare name is assumed to be a branch (best-effort: it could be a tag,
    but that only ever errs toward asking, never toward allowing).

    A fully-qualified ref that ISN'T a branch (`refs/tags/v1`, `refs/notes/…`)
    comes back as the third element rather than as a plain None. It names a real
    ref the push would publish, so the caller has to object to it — read as
    "no branch here" it would sail past every branch check into the strict
    auto-approve, which is how `git push origin refs/tags/v1.3.0` used to be
    allowed while the equivalent `git push origin v1.3.0` asked."""
    if ref == '':
        return (None, False, None)
    if '*' in ref:
        return (None, True, None)
    if ref == 'HEAD':
        return (current, False, None)
    if ref.startswith('refs/heads/'):
        return (ref[len('refs/heads/'):], False, None)
    if ref.startswith('refs/'):
        return (None, False, ref)
    return (ref, False, None)


def parse_refspec(spec, current, delete):
    """Resolve a refspec to (src_branch, dst_branch, is_wildcard,
    non_branch_ref). With `--delete`, the token is a destination ref to remove
    (src is None)."""
    if delete:
        dst_b, glob, other = ref_to_branch(spec, current)
        return (None, dst_b, glob, other)
    if spec.startswith('+'):
        spec = spec[1:]
    src_raw, dst_raw = spec.split(':', 1) if ':' in spec else (spec, spec)
    src_b, src_glob, src_other = ref_to_branch(src_raw, current)
    dst_b, dst_glob, dst_other = ref_to_branch(dst_raw, current)
    return (src_b, dst_b, src_glob or dst_glob, dst_other or src_other)


def lease_target(token, current):
    """The destination branch named by a `--force-with-lease=<ref>[:<expect>]`
    token, or None for anything else — including the bare `--force-with-lease`,
    which names no ref and so can't mark one destination as deliberate. The ref
    is mapped through `ref_to_branch`, so the short and fully-qualified
    spellings agree; a wildcard or a non-branch ref names no branch."""
    prefix = FORCE_WITH_LEASE + '='
    if not token.startswith(prefix):
        return None
    branch, glob, other = ref_to_branch(token[len(prefix):].split(':', 1)[0], current)
    return None if glob or other is not None else branch


def push_decision(args, current, policy, owned=frozenset(), sent=None):
    """Given the tokens after `push`, the worktree's current branch, and the
    policy, return (decision, reason) where decision is 'allow', 'ask',
    'ask-shared' (a protected target), or None (defer). strict auto-approves a
    push of the worktree branch (incl. force), and a rewrite of one other
    unprotected branch, from either the worktree branch or that branch itself,
    when an explicit `--force-with-lease=<dst>` names the destination; protected
    only asks on a protected target. Leans toward
    asking (strict) / deferring (protected) on parsing uncertainty, never toward
    allowing. No push verdict is liftable by the break-glass — a push leaves
    this machine, which puts every form of it outside OVERRIDABLE_GIT.

    `owned` names branches this session created (`owned_branches`); a push to
    one allows like a push of the worktree branch. A queue-id claim allows in
    its create-only form alone (`queue_claim`). On an allow, `sent` gets each
    local branch the push sends, for the overlap check to measure; a claim
    sends no branch and adds nothing."""
    positionals, many, tags, delete, i = [], False, False, False, 0
    leased, leases, forced, unread = set(), [], False, False
    while i < len(args):
        t = args[i]
        if t == '--':
            positionals += args[i + 1:]
            break
        if t.startswith('-'):
            if t.startswith('--') and t.partition('=')[0] not in PUSH_READ_LONG_OPTS:
                unread = True
            if t in PUSH_MANY_FLAGS:
                many = True
            if t in PUSH_TAG_FLAGS:
                tags = True
            if t in ('--delete', '-d'):
                delete = True
            if t == NO_FORCE_WITH_LEASE:
                leased.clear()
                leases.clear()
            if t.startswith(FORCE_WITH_LEASE + '='):
                ref, colon, expect = t[len(FORCE_WITH_LEASE) + 1:].partition(':')
                leases.append((ref, expect if colon else None))
            # `+`, `--force` and `-f` (bundled too) override a lease: measured
            # on git 2.55, each overwrote a claim the lease alone refused.
            if t == '--force' or (not t.startswith('--') and 'f' in t[1:]):
                forced = True
            target = lease_target(t, current)
            if target is not None:
                leased.add(target)
            i += 2 if t in PUSH_VALUE_OPTS else 1
            continue
        positionals.append(t)
        i += 1

    if many:
        return ('ask', "Push targets multiple branches (--all/--mirror)")
    if tags and policy == 'strict':
        return ('ask', "Push publishes every local tag (--tags), not just the "
                       f"worktree branch '{current}'")

    # positionals[0] is the repository; the rest are refspecs. With no refspec,
    # git pushes the current branch to its same-named upstream. Force flags
    # (-f / --force / --force-with-lease) don't change which branch is targeted,
    # so a force push of the worktree branch is treated like any other.
    refspecs = positionals[1:] if positionals else []
    pairs = ([parse_refspec(s, current, delete) for s in refspecs]
             if refspecs else [(current, current, False, None)])
    claims = [not delete and not forced and not unread and queue_claim(s, leases)
              for s in refspecs] or [False]
    sources = []

    for (src_b, dst_b, glob, other), claim in zip(pairs, claims):
        if claim:
            continue
        sources.append(current if src_b is None else src_b)
        if glob:
            return ('ask', "Push uses a wildcard refspec (multiple branches)")
        if dst_b and is_protected(dst_b):
            return ('ask-shared', f"Push targets protected branch '{dst_b}'")
        if policy == 'strict':
            if other is not None:
                return ('ask', f"Push targets '{other}', a tag or other non-branch ref "
                               f"rather than the worktree branch '{current}'")
            # A rewrite of the destination under an explicit lease is the one
            # cross-name push that carries its own proof. `--force-with-lease`
            # makes git abort unless the remote is still at the commit the
            # command named, so it can't clobber work the session hasn't seen —
            # the same "git already enforces it" argument the non-force
            # `git branch` spellings rest on. What a lease does NOT establish is
            # that the destination is unshared; that stays branch-guard's own
            # question, answered by the `is_protected(dst_b)` check above, which
            # runs first and no lease can reach past. Requiring the lease to
            # NAME the destination makes the cross-name push state its target
            # twice, so a mistyped refspec still asks. A deletion is excluded:
            # the lease bounds what the remote is when the ref goes, not whether
            # removing it is in bounds.
            # The source may also be the destination itself: `sib:sib` under a
            # lease on `sib` names the target three times, so reading only the
            # worktree branch as proof asked for the more explicit spelling and
            # approved the less explicit one. A third branch as the source still
            # asks — nothing there says the session has seen what it sends.
            leased_rewrite = (not delete and dst_b in leased
                              and src_b in (current, dst_b))
            # A branch this session created is the session's the way the
            # worktree branch is, so the same third-branch rule applies.
            owned_push = (not delete and not unread and dst_b in owned
                          and src_b in (current, dst_b))
            if dst_b is not None and dst_b != current \
                    and not (leased_rewrite or owned_push):
                return ('ask', f"Push targets '{dst_b}', not the worktree branch '{current}'")
            if src_b is not None and src_b != current \
                    and not (leased_rewrite or owned_push):
                return ('ask', f"Push sends local branch '{src_b}', not the worktree branch '{current}'")

    if policy == 'strict':
        if sent is not None:
            sent.extend(dict.fromkeys(sources))
        return ('allow', f"Push of worktree branch '{current}' — auto-approved.")
    return (None, None)


QUEUE_ID_RE = re.compile(r'refs/queue-ids/Q[0-9]+')


def queue_claim(spec, leases):
    """True for `<src>:refs/queue-ids/QN` when the first lease naming that
    ref expects it absent (`--force-with-lease=refs/queue-ids/QN:`). The
    remote then refuses the push if the claim exists, so it cannot overwrite
    one. git applies the first lease for a ref (measured on 2.55), so a later
    one naming a commit does not reopen it; the caller rules out `--force`."""
    src, colon, dst = spec.partition(':')
    if not colon or not src or src.startswith('+') or not QUEUE_ID_RE.fullmatch(dst):
        return False
    return next((e for r, e in leases if r == dst), None) == ''


def push_policy():
    """Read BRANCH_GUARD_PUSH_POLICY; default and fall back to 'strict'."""
    v = (os.environ.get('BRANCH_GUARD_PUSH_POLICY') or 'strict').strip().lower()
    return v if v in PUSH_POLICIES else 'strict'


def hunk_range(start, count):
    """A hunk's pre-image span, widened by the context git carries either side.

    `-a,0` is an insertion after line <a> covering no pre-image line of its own.
    It still collides with an edit beside it, so it spans that one line."""
    last = start + count - 1 if count else start
    return (max(1, start - CONTEXT_LINES), last + CONTEXT_LINES)


def parse_hunks(diff):
    """{path: [(start, end)]} from a unified diff, in PRE-IMAGE line numbers.

    The pre-image side is what makes two diffs comparable: taken from a shared
    ancestor, both sides' `-` ranges are numbered in that ancestor. Post-image
    numbers are each side's own and mean nothing to the other.

    A `--- ` line names a file only inside a header run, because a removed line
    carries a `-` of its own — an SQL comment `-- DROP` comes out of the diff as
    `--- DROP` and is content, not a header. `@@` needs no such guard: a removed
    hunk header is prefixed too, and a context line starts with a space."""
    ranges, path, in_header = {}, '', False
    for line in diff.splitlines():
        if line.startswith('diff --git '):
            path, in_header = '', True
            continue
        if in_header and line.startswith('--- '):
            path = '' if line == '--- /dev/null' else line[6:]
            continue
        if not path:
            continue
        m = HUNK_RE.match(line)
        if m:
            in_header = False
            ranges.setdefault(path, []).append(
                hunk_range(int(m.group(1)),
                           1 if m.group(2) is None else int(m.group(2))))
    return ranges


def changed_ranges(cwd, old, new):
    """What changed between two revisions, as {path: [(start, end)]}, or None.

    `-U0` so a hunk covers only the lines that moved; the context is added back
    by `hunk_range`, which is where its width is stated once. The prefixes are
    pinned rather than inherited because `diff.mnemonicPrefix` renames them and
    the path would then be read out of the wrong column."""
    r = run_git(cwd, 'diff', '-U0', '--no-color', '--no-ext-diff',
                '--src-prefix=a/', '--dst-prefix=b/', old, new)
    if r is None or r.returncode != 0:
        return None
    return parse_hunks(r.stdout)


def ranges_meet(mine, theirs):
    """True if any of this branch's line spans touches any of the base's."""
    return any(a[0] <= b[1] and b[0] <= a[1] for a in mine for b in theirs)


def merge_conflicts(cwd, base, ref='HEAD'):
    """Paths git reports conflicting when <base> merges into <ref>, or None when
    git won't say — no `--write-tree` before git 2.38, a missing ref, a shallow
    clone. The one caller discounts an ignored path either way; the two answers
    are kept apart so a reader can tell "merges clean" from "couldn't ask"."""
    r = run_git(cwd, 'merge-tree', '--write-tree', '--name-only', base, ref)
    if r is None or r.returncode not in (0, 1):
        return None
    if r.returncode == 0:
        return frozenset()
    paths = []
    for line in r.stdout.splitlines()[1:]:   # line 1 is the merged tree
        if not line:
            break                            # then the conflict messages
        paths.append(line)
    return frozenset(paths)


def glob_list(env_var, defaults=()):
    """The non-empty comma-separated globs in <env_var>, appended to <defaults>.
    Extend-only, matching `protected_patterns`, so every glob list here reads
    the same way and a garbled value simply matches nothing."""
    extra = os.environ.get(env_var) or ''
    return list(defaults) + [p for p in (e.strip() for e in extra.split(',')) if p]


def is_release_branch(branch):
    """True if <branch> is named like a release branch (see
    DEFAULT_RELEASE_BRANCHES). `fnmatchcase` for the same reason `is_protected`
    uses it: the same config must select the same set on every platform."""
    return any(fnmatch.fnmatchcase(branch, p)
               for p in glob_list(RELEASE_BRANCHES_ENV, DEFAULT_RELEASE_BRANCHES))


def overlap_ignored(path):
    """True if <path> matches a BRANCH_GUARD_OVERLAP_IGNORE glob. Empty by
    default, so nothing is discounted unless a project says so."""
    return any(fnmatch.fnmatchcase(path, p) for p in glob_list(OVERLAP_IGNORE_ENV))


def base_ref(cwd):
    """The integration ref a branch is measured against.

    BRANCH_GUARD_BASE_REF wins. Otherwise the clone's own `origin/HEAD` symref
    answers it, so a `master`-default repo needs no configuration; a clone that
    never set that symref falls back to BASE_REF_FALLBACK. A ref that doesn't
    resolve isn't an error here — the caller's `rev-parse` fails and the whole
    check skips."""
    configured = (os.environ.get(BASE_REF_ENV) or '').strip()
    if configured:
        return configured
    r = run_git(cwd, 'symbolic-ref', '--short', '-q', 'refs/remotes/origin/HEAD')
    if r is not None and r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return BASE_REF_FALLBACK


def push_overlap(cwd, branch, ref='HEAD'):
    """(base_ref, paths) where the base's own movement lands in the edited
    lines of <branch>, read at <ref>. An empty path list means no overlap OR no
    opinion — every probe that can't answer returns one, so the caller can only
    ever be told to ask, never told the push is fine.

    Both sides are diffed from the fork point, so both sets of ranges are
    numbered in that shared ancestor and can be compared at all. Paths in both
    sets are then tested range-by-range: sharing a file is not sharing an edit,
    and reporting an overlap where there is none sends a session off to rebase a
    branch that did not need it."""
    if (os.environ.get(PUSH_OVERLAP_ENABLED_ENV) or '').strip().lower() in FALSE_VALUES:
        return ('', [])
    if is_release_branch(branch):
        return ('', [])
    base = base_ref(cwd)
    fork_sha, hits = overlap_paths(cwd, ref, base)
    # Looked for only once the default base reports an overlap, so a push that
    # was going through pays for no extra probe and this can only move or
    # withdraw a denial. The cost is a missed catch: a release branch that moved
    # into this branch's lines while the default base did not.
    nearer = hits and release_base(cwd, branch, ref, base, fork_sha)
    if nearer:
        base, hits = nearer, overlap_paths(cwd, ref, nearer)[1]
    return (base, hits)


def release_base(cwd, branch, ref, base, fork_sha):
    """The release branch on <base>'s remote that <ref> was cut from, or None.

    A fix for a release branch forks from that branch, so it carries every
    commit the release has taken since it left the base, and measured against
    the base those read as this branch's own edits. A remote release branch
    whose fork point with <ref> descends from <fork_sha> shares more history
    with <ref> than the base does; the deepest such fork wins. A release branch
    with no commit of its own forks where the base does and is not found."""
    remote = base.split('/')[0]
    r = run_git(cwd, 'for-each-ref', '--sort=-committerdate',
                '--format=%(refname:lstrip=3)', f'refs/remotes/{remote}/')
    if r is None or r.returncode != 0:
        return None
    names = [n for n in r.stdout.split()
             if n != branch and f'{remote}/{n}' != base and is_release_branch(n)]
    best = None
    for name in names[:MAX_RELEASE_BASES]:
        cand = f'{remote}/{name}'
        fork = run_git(cwd, 'merge-base', ref, cand)
        if fork is None or fork.returncode != 0:
            continue
        sha = fork.stdout.strip()
        if sha == fork_sha:
            continue
        nearer = run_git(cwd, 'merge-base', '--is-ancestor', fork_sha, sha)
        if nearer is not None and nearer.returncode == 0:
            best, fork_sha = cand, sha
    return best


def overlap_paths(cwd, ref, base):
    """(fork point, paths) for <ref> against <base>; see `push_overlap`. The
    fork point is '' where a probe could not answer."""
    fork = run_git(cwd, 'merge-base', ref, base)
    tip = run_git(cwd, 'rev-parse', '--verify', '--quiet', base + '^{commit}')
    if fork is None or fork.returncode != 0 or tip is None or tip.returncode != 0:
        return ('', [])
    fork_sha, tip_sha = fork.stdout.strip(), tip.stdout.strip()
    # A base sitting on the fork point has an empty diff, so it shares no path
    # and the loop below would find nothing anyway — this is a short-circuit
    # that saves two `git diff` processes on the most common push, NOT a
    # correctness guard. Removing it changes no verdict (measured: the mutant
    # survives the suite), so don't add a fixture pretending otherwise.
    if not fork_sha or fork_sha == tip_sha:
        return (fork_sha, [])
    mine = changed_ranges(cwd, fork_sha, ref)
    theirs = changed_ranges(cwd, fork_sha, base)
    if mine is None or theirs is None:
        return (fork_sha, [])
    shared = sorted(set(mine) & set(theirs))
    ignored = [p for p in shared if overlap_ignored(p)]
    # An ignored path is contended by construction — a merge driver owns it and
    # nearly every branch edits it — so counting its ranges would fire always.
    # A driver still refuses some of them (a row deleted one side and edited the
    # other), so the discount is conditional on asking. git declining to answer
    # discounts the path, same as a clean merge: an old git or a shallow clone
    # must not turn into a wall of prompted pushes.
    conflicts = merge_conflicts(cwd, base, ref) if ignored else frozenset()
    hits = []
    for path in shared:
        if path in ignored:
            if conflicts and path in conflicts:
                hits.append(path)
        elif ranges_meet(mine[path], theirs[path]):
            hits.append(path)
    return (fork_sha, hits)


def worktree_holding(cwd, branch):
    """The path of the worktree that has <branch> checked out, or None."""
    r = run_git(cwd, 'worktree', 'list', '--porcelain')
    if r is None or r.returncode != 0:
        return None
    path = None
    for line in r.stdout.splitlines():
        if line.startswith('worktree '):
            path = line[len('worktree '):]
        elif line == 'branch refs/heads/' + branch:
            return path
    return None


def side_rebase(cwd, base, side, current):
    """The rebase for a pushed branch that is not the worktree's. `git rebase
    <base> <side>` switches to <side> first, so it is followed by a switch
    back; where another worktree holds <side> git refuses that switch, so the
    rebase runs there instead."""
    holder = worktree_holding(cwd, side)
    if holder:
        return f"git fetch && git -C {shlex.quote(holder)} rebase {base}"
    return (f"git fetch && git rebase {base} {shlex.quote(side)} "
            f"&& git switch {shlex.quote(current)}")


def push_overlap_reason(base, paths, rebase=None):
    """The CAUSE clause for an overlap deny; `refuse()` adds the closing one."""
    return (f"'{base}' has moved since this branch left it, and its new commits "
            f"edit the same lines this branch does in {', '.join(paths)} — the "
            f"merge is going to come out wrong, and a merge queue would spend a "
            f"whole check cycle finding that. "
            f"`{rebase or f'git fetch && git rebase {base}'}` finds it now")


def skips_base(flags, short):
    """True if a push lands nothing on the base (`--dry-run`, `--delete`), so
    there is no overlap to have."""
    return bool(flags & PUSH_OVERLAP_SKIP_FLAGS or short & PUSH_OVERLAP_SKIP_LETTERS)


UNNAMED_REPO = ("This command acts on a repository this guard can't name "
                "(`--git-dir`, `GIT_DIR`, or a directory only the shell can "
                "compute), so it can't check which branch it lands on")


def _feature(branch, reason=None, probe=True):
    """Verdict for a mutation that's routine on a feature branch but should be
    confirmed on a protected one: allow on non-protected, ask on protected,
    defer when the branch can't be resolved — unless `probe` is false, where
    the hook could not name the repository at all and the branch may be any."""
    if branch is None:
        return ('defer', None) if probe else ('ask', UNNAMED_REPO)
    if is_protected(branch):
        return ('ask-shared', reason or f"Targets protected branch '{branch}'")
    return ('allow', None)


def short_flag_letters(args, value_letters=''):
    """Letters from combined short-flag tokens (`-fd` -> {'f','d'}), so a
    bundled flag is recognized the same as if it were written separately.
    Given `value_letters`, a bundle stops at the first of them, as git reads
    it: the rest of the token, or the next argument when the token ends
    there, is that option's value (`checkout -bf n` creates `f`)."""
    letters, value_next = set(), False
    for a in args:
        if value_next:
            value_next = False
            continue
        if a == '--' and value_letters:
            break
        if len(a) > 1 and a[0] == '-' and a[1] != '-':
            for j, c in enumerate(a[1:], 1):
                letters.add(c)
                if c in value_letters:
                    value_next = j == len(a) - 1
                    break
    return letters


def overwrite_verdict(cwd, name, what, probe):
    """Verdict for a `git branch` form that would overwrite branch <name>'s
    current tip. Creating a ref that doesn't exist yet loses nothing; moving one
    whose tip survives on a remote-tracking ref or main costs a
    `git reset --hard <sha>`; and a tip surviving nowhere is still in bounds
    when everything the move would orphan is a merge git re-runs, or is
    already on a remote under another object name. Everything
    else — including every case the probes can't answer — keeps the `ask`."""
    if not probe:
        return ('ask', f"{what} can move an existing branch pointer, and this "
                       f"guard can't tell which working tree the command runs "
                       f"in, so it can't check what '{name}' currently "
                       f"points at")
    exists = branch_exists(cwd, name)
    if exists is False:
        return ('allow', None)        # creates a new ref — nothing to overwrite
    if exists is None:
        return ('ask', f"{what} can move an existing branch pointer, and "
                       f"this guard couldn't resolve '{name}'")
    rec = tip_is_recoverable(cwd, name)
    if rec is True:
        return ('allow', None)
    if rec is False:
        # The second chance `-D` and `git reset --hard` already take, on the
        # same question: what the ref move orphans, rather than whether the tip
        # survives it. Taken over what losing the whole ref would orphan — the
        # start-point belongs to the command and never reaches here, so this
        # over-approximates an overwrite the way it does a reset.
        if (orphans_only_reproducible_merges(cwd, name)
                or orphans_republished(cwd, name)):
            return ('allow', None)
        return ('ask', f"{what} moves existing branch '{name}', whose current "
                       f"tip isn't reachable from any remote-tracking branch "
                       f"or main")
    return ('ask', f"{what} moves existing branch '{name}', and this guard "
                   f"couldn't check whether its current tip survives elsewhere")


def protected_targets(delete, move, copy, force, pos, current):
    """Every ref a `git branch` form would remove, rename, or overwrite, each
    paired with the phrase describing what happens to it. Returned as one list
    so a SINGLE protected check can cover every form.

    Shared and recoverable are independent questions, and git only enforces the
    second — it has no notion of which branches you treat as shared. While each
    verb branch made the protected check for itself, three of them made it
    before their allow-return and one made it after, which is how
    `git branch -d main` came to auto-approve. Answering it here, once, ahead
    of the dispatch is what makes that ordering unrepresentable rather than
    merely correct today.

    A plain create (`git branch new start`) overwrites nothing, so it has no
    targets."""
    if delete:
        return [(b, f"Deleting protected branch '{b}'") for b in pos]
    if move or copy:
        # `-m <new>` renames the current branch; `-m <old> <new>` names both.
        # A copy leaves its source alone, so only a rename can strand one.
        dst = pos[-1] if pos else None
        src = pos[0] if len(pos) > 1 else (None if copy else current)
        targets = []
        if move and src is not None:
            targets.append((src, f"Renaming protected branch '{src}'"))
        if dst is not None:
            verb = 'Copying' if copy else 'Renaming'
            targets.append((dst, f"{verb} a branch onto protected branch '{dst}'"))
        return targets
    if force and pos:
        # `git branch -f <name> [<start>]`: creates <name>, or force-moves it.
        return [(pos[0], f"`git branch -f` moves protected branch '{pos[0]}'")]
    return []


def force_create_name(args, letter, value_letters, long_opt=None):
    """The branch a force-create option names, '' when the option is present
    with no value, or None when it is absent. Reads the option the way git's
    parser does: `-C name`, `-Cname`, a bundle ending in it (`-qC name`), and
    `--force-create[=]name`, which `spell_out_long_opts` has already written
    out from any prefix git accepts. A bundle stops at the first letter that
    takes a value, since the rest of the token is that letter's value."""
    for i, a in enumerate(args):
        if a == '--':
            return None
        nxt = args[i + 1] if i + 1 < len(args) else ''
        if a.startswith('--'):
            opt, eq, val = a.partition('=')
            if opt == long_opt:
                return val if eq else nxt
            continue
        if len(a) > 1 and a[0] == '-':
            for j, c in enumerate(a[1:], 1):
                if c in value_letters:
                    if c == letter:
                        return a[j + 1:] or nxt
                    break
    return None


def force_create_verdict(name, what, cwd, probe):
    """Verdict for `switch -C`, `checkout -B` and `worktree add -B`, which reset
    <name> when it exists — the overwrite `git branch -f` makes, so it takes
    the same two checks: shared first, then what the move would orphan."""
    if not name:
        return ('ask', f"{what} names no branch")
    if is_protected(name):
        return ('ask-shared', f"{what} resets protected branch '{name}'")
    return overwrite_verdict(cwd, name, what, probe)


def classify_branch(flags, short, pos, current, cwd, probe):
    """Verdict for `git branch`, scoped to what the session owns rather than to
    the verb. A target is in bounds when it is *recoverable* — its tip survives
    on a remote-tracking ref or main, so the worst case is a
    `git reset --hard <sha>` — and *private*, meaning not in the protected set.
    A protected branch is shared, so it always asks.

    Recoverability is a property of the tip, and a force-delete cares about
    something slightly wider: what the branch would orphan. The two differ for
    two shapes — a scratch branch that merged an integration ref, and a branch
    rebased and republished under another name — which
    `orphans_only_reproducible_merges` and `orphans_republished` answer for
    every force form: `-D` below, and `-f`/`-M`/`-C` through
    `overwrite_verdict`.

    This can only ever relax a would-be `ask` into an `allow`, and only on
    proof: every form the probes can't answer for keeps asking, so an
    unreachable git, a foreign repo, or a branch that doesn't exist all land on
    today's behavior rather than a new approval.

    The non-force spellings need no probe at all, because git already enforces
    the check the guard would duplicate: `-d` refuses to delete unmerged work,
    and `-m`/`-c` refuse to clobber an existing destination. Only the force
    spellings can lose commits. `-D`, `-M`, and `-C` are the force forms of
    `--delete`, `--move`, and `--copy`, and `-d --force` is `-D` spelled long —
    so force is read from the whole flag set, never from one letter.

    *Shared* and *recoverable* are independent questions, and git only ever
    enforces the second. The shared one is therefore answered once for all
    forms, up front, via `protected_targets` — not inside each verb branch,
    where an early allow-return could sit above it and answer "not shared" by
    omission. That is what made `git branch -d main` auto-approve, and hoisting
    the check is what stops the next verb from repeating it."""
    force = 'f' in short or '--force' in flags or bool(short & {'D', 'M', 'C'})
    delete = bool(short & {'d', 'D'}) or '--delete' in flags
    move = bool(short & {'m', 'M'}) or '--move' in flags
    copy = bool(short & {'c', 'C'}) or '--copy' in flags

    # Shared, once, for every form — before any verb branch can return `allow`.
    # `-d` can't orphan commits, but it still drops the local ref, so a
    # protected target asks whether or not git would permit the delete.
    for name, reason in protected_targets(delete, move, copy, force, pos, current):
        if is_protected(name):
            return ('ask-shared', reason)
    # `-m <new>` renames whichever branch is checked out.
    if move and len(pos) == 1 and current is None and not probe:
        return ('ask', UNNAMED_REPO)

    # Recoverable, per form. Everything below may assume no target is shared.
    if delete:
        if not force:
            return ('allow', None)    # git itself refuses to drop unmerged work
        if not pos:
            return ('ask', "`git branch --delete --force` names no branch")
        if not probe:
            return ('ask', "`git branch -D` force-deletes a branch, and this "
                           "guard can't tell which working tree the command "
                           "runs in, so it can't check whether the commits "
                           "survive elsewhere")
        # `-r` deletes a remote-tracking ref (`git branch -rD origin/x`). Such a
        # target sits under refs/remotes, so it satisfies the reachability check
        # by containing itself — which is the right answer for the right reason:
        # the ref is a local cache of the remote and `git fetch` restores it.
        for b in pos:
            rec = tip_is_recoverable(cwd, b)
            if rec is True:
                continue
            if rec is False:
                # An unreachable tip is not the same as lost work. A scratch
                # branch that merged an integration ref to see what would happen
                # holds exactly one commit nothing else names — that merge — and
                # re-running it proves the commit stores nothing original. A
                # branch rebased and republished under another name is the
                # other shape: unreachable, while every change sits on a remote.
                if (orphans_only_reproducible_merges(cwd, b)
                        or orphans_republished(cwd, b)):
                    continue
                return ('ask', f"`git branch -D` force-deletes '{b}', whose "
                               f"tip isn't reachable from any remote-tracking "
                               f"branch or main")
            return ('ask', f"`git branch -D` force-deletes '{b}', and "
                           f"this guard couldn't check whether its commits "
                           f"survive elsewhere")
        return ('allow', None)

    if move or copy:
        dst = pos[-1] if pos else None
        if dst is None:
            return ('ask', "`git branch --move`/`--copy` names no branch")
        if not force:
            return ('allow', None)    # git itself refuses an existing dest
        return overwrite_verdict(cwd, dst, '`git branch -M`' if move
                                 else '`git branch -C`', probe)

    if force:
        if not pos:
            return ('ask', "`git branch --force` names no branch")
        return overwrite_verdict(cwd, pos[0], '`git branch -f`', probe)

    return ('allow', None)            # list or create


def classify_reset(branch, cwd, probe):
    """Verdict for `git reset --hard` (and the `--merge`/`--keep` forms).

    The command does two things, and only one of them is a ref operation: it
    moves the current branch pointer, and it discards uncommitted changes to
    tracked files. Uncommitted work is reachable from no ref, so nothing can
    prove it recoverable — which is why a dirty worktree always asks, and why
    the ownership model can't simply be applied to this verb the way it is to
    `git branch`.

    With a clean worktree there is nothing to discard, so the command reduces
    to the pointer move and the same two questions apply: an unprotected branch
    whose tip survives on a remote-tracking ref or main costs a
    `git reset --hard <sha>` to put back. Shared is answered first, as
    everywhere else. Every probe that can't answer keeps the `ask`.

    An unreachable tip asks the second question too, and only a branch that
    fails every question denies. `orphans_only_reproducible_merges` establishes what a ref
    move off this branch would orphan, which is the reset's question as much as
    the delete's — it was scoped to `-D` by its one caller rather than by what
    it proves, and the same branch in the same state answering `allow` to
    `git branch -D` and `deny` to `git reset --hard` was the whole defect. The
    proof is taken over what deleting the ref would orphan, because the reset's
    target revision belongs to the command rather than to the branch and this
    classifier never sees it. That errs the safe way: what a reset orphans is a
    subset of what a delete would, so a proof over the larger set covers the
    smaller one whatever the target turns out to be.

    `orphans_republished` asks a third on the same set: whether every orphan
    already has a patch-equivalent on a remote, which is what a rebased and
    republished branch leaves behind. It runs only where the first two have
    failed, so its bounded patch-id pass lands on the deny arm alone.

    It costs nothing on the auto-approved path — a recoverable tip returns above
    it — and lands only where the verdict was already a deny. Measured on a
    four-commit repo (git 2.55, macOS): 18ms on the merge case it converts, 6ms
    on a non-merge orphan, against the 13ms the reset probes above already pay.

    What survives all three is a branch that really did lose content. The
    missing input is not intent or a blast radius the guard can't see — it is a
    fact about the world the model can establish for itself, and the commonest
    way to reach it is a squash merge, which leaves a spent branch's tip
    unreachable by construction while its content sits on main under another
    object name. So the answer belongs in the reason rather than in a prompt.
    `False` and `None` are split for that: `None` means the probe couldn't
    answer, which is the same class as the `not probe` case above and keeps its
    `ask`. `classify_branch` already separates the two this way."""
    if branch is None:
        return ('ask', "`git reset --hard` discards changes")
    if is_protected(branch):
        return ('ask-shared', f"`git reset --hard` on protected branch '{branch}'")
    if not probe:
        return ('ask', "`git reset --hard` discards changes, and this guard "
                       "can't tell which working tree the command runs in, "
                       "so it can't check that one")
    if worktree_is_clean(cwd) is not True:
        return ('ask', "`git reset --hard` discards uncommitted changes to "
                       "tracked files")
    rec = tip_is_recoverable(cwd, branch)
    if rec is False:
        # The same second chance `classify_branch`'s `-D` path takes, on the
        # same question: a scratch ref whose only unshared commit is a clean
        # test-merge orphans nothing a plain `git merge` would not produce
        # again, whichever verb moves the ref off it.
        if orphans_only_reproducible_merges(cwd, branch):
            return ('allow', None)
        # The third question: a rebase whose result is already published.
        if orphans_republished(cwd, branch):
            return ('allow', None)
        return ('deny-unreachable',
                f"`git reset --hard` moves branch '{branch}', whose tip isn't "
                f"reachable from any remote-tracking branch or main")
    if rec is not True:
        return ('ask', f"`git reset --hard` moves branch '{branch}', and this "
                       f"guard couldn't check whether its tip survives "
                       f"elsewhere")
    return ('allow', None)


def classify_git(sub, args, branch, policy, cwd, probe, mode='',
                 session_id='', transcript=''):
    """Verdict ('allow' | 'ask' | 'ask-shared' | 'deny-rebase' |
    'deny-unreachable' | 'deny-force-remove' | 'defer', reason) for a
    `git <sub>` command."""
    flags = {a for a in args if a.startswith('-')}
    short = short_flag_letters(args)
    pos = [a for a in args if not a.startswith('-')]
    first = pos[0] if pos else ''

    if sub in READONLY_GIT:
        return ('allow', None)
    if sub == 'commit':
        return _feature(branch, probe=probe)
    if sub == 'push':
        if policy == 'off':
            return ('defer', None)
        if branch is None:
            # A refspec that names a protected branch needs no branch read, and
            # the clone it runs in may be one this command is about to make.
            verdict = push_decision(args, None, 'protected')
            if verdict[0] == 'ask-shared':
                return verdict
            return ('defer', None) if probe else ('ask', UNNAMED_REPO)
        sent = []
        decision, reason = push_decision(
            args, branch, policy,
            owned_branches(cwd, session_id) if probe else frozenset(),
            sent)
        # An auto-approve says the push is in bounds; it says nothing about the
        # branch still being built on what it thinks it is. Checked ONLY on a
        # would-be `allow`, so `protected` and `off` never run it and no verdict
        # already asking is disturbed.
        #
        # Note this is not confined to commands that would have been approved:
        # a protective verdict from any segment wins over the all-segments rule,
        # so `git push && rm -rf x` is denied here where it used to defer. That
        # is the right way round — the overlap is a property of the push, not of
        # what is chained to it, and a defer would lose the catch entirely in a
        # session that has allowlisted `git push`.
        #
        # `probe` is required for the same reason the `git branch` probes need
        # it: these read whichever tree the caller resolved for this segment,
        # so a target it could not resolve has to stand them down rather than
        # measure the tree the push is not coming from.
        if decision == 'allow' and probe and not skips_base(flags, short):
            for b in sent:
                side = None if b == branch else b
                base, paths = push_overlap(
                    cwd, b, 'refs/heads/' + side if side else 'HEAD')
                if paths:
                    rebase = side and side_rebase(cwd, base, side, branch)
                    return ('deny-rebase',
                            push_overlap_reason(base, paths, rebase))
        return (decision or 'defer', reason)

    # Harmless mutations — don't put work onto or rewrite a branch's history.
    if sub == 'add':
        return ('allow', None)
    if sub == 'restore':
        # `--staged`/`-S` unstages (safe); restoring the worktree discards changes.
        staged = '--staged' in flags or 'S' in short
        worktree = '--worktree' in flags or 'W' in short
        if staged and not worktree:
            return ('allow', None)
        return ('ask', "`git restore` discards working-tree changes")
    if sub == 'switch':
        if 'f' in short or flags & {'--force', '--discard-changes'}:
            return ('ask', "`git switch` would discard changes")
        name = force_create_name(args, 'C', {'c', 'C'}, '--force-create')
        if name is not None:
            return force_create_verdict(name, '`git switch -C`', cwd, probe)
        return ('allow', None)            # create (-c) or plain switch; git refuses if unsafe
    if sub == 'checkout':
        # Only the create forms are ruled on here, so a force that rides one
        # asks as `switch -f` does; a bare `checkout -f` keeps its defer below.
        letters = short_flag_letters(args, 'bB')
        if letters & {'b', 'B'} and ('f' in letters or '--force' in flags):
            return ('ask', "`git checkout -f` would discard changes")
        name = force_create_name(args, 'B', {'b', 'B'})
        if name is not None:
            return force_create_verdict(name, '`git checkout -B`', cwd, probe)
        if 'b' in short:
            return ('allow', None)        # unambiguous branch create
        return ('defer', None)            # ambiguous (branch vs path discard) -> normal flow
    if sub == 'branch':
        return classify_branch(flags, short, pos, branch, cwd, probe)
    if sub == 'tag':
        if 'd' in short or '--delete' in flags:
            return ('ask', "Deleting a git tag")
        return ('allow', None)            # list or create
    if sub == 'worktree':
        if first == 'add':
            name = force_create_name(args, 'B', {'b', 'B'})
            if name is not None:
                verdict = force_create_verdict(name, '`git worktree add -B`',
                                               cwd, probe)
                if verdict[0] != 'allow':
                    return verdict
        if first == 'add' and worktree_grants_enabled() \
                and mode not in NON_INTERACTIVE_MODES:
            # Creating a checkout is safe, so this is not a safety ask: it is
            # the only moment that carries OWNERSHIP. workspace-guard cannot
            # tell a checkout this session made from a peer session's, and an
            # approval at first *use* would not either — the operator letting a
            # session read a path says nothing about who made it. Approving
            # here records the path, and the tree is then this session's to use.
            # Off by default, because without the grant this is pure added
            # friction. Skipped where no human can answer: confirm() would turn
            # this into a deny, and denying a SAFE command to capture an
            # approval nobody is there to give blocks the work and records
            # nothing. No human, no grant, today's allow. (Q144)
            return ('ask', "`git worktree add` creates a second checkout — "
                           "approving records it for this session, so reading "
                           "and writing inside it will not prompt again")
        if first in ('add', 'list', 'lock', 'unlock'):
            return ('allow', None)
        if first == 'remove':
            # git enforces this one itself, the same way it does for
            # `branch -d`: it refuses to remove a worktree containing modified
            # OR untracked files (measured on git 2.55 — exit 128, "use --force
            # to delete it"). That is stricter than `reset --hard`, which leaves
            # untracked files alone, so the non-force form cannot destroy
            # uncommitted work and needs no probe. Only `--force` can.
            if 'f' in short or '--force' in flags:
                # Inside this session's own scratchpad the work it would lose is
                # the session's: nobody else writes there (workspace-guard
                # denies a write into another session's), and what a reviewer
                # leaves behind in its `<scratchpad>/prN` is build output.
                # Absolute only: git matches a relative operand against every
                # worktree's path by suffix before trying it as a path, so
                # `pr9` from a directory holding no `pr9` removes whichever
                # worktree ends in `/pr9`, a peer's included. An absolute one
                # names no worktree but itself (git 2.55, rc=128). (Q308)
                target = pos[1] if len(pos) == 2 else None
                if target and is_literal_path(target) and os.path.isabs(target):
                    rp = resolve_path(cwd, target)
                    if rp and is_own_scratch(rp, session_id, transcript):
                        return ('allow', None)
                # Past that allow the verdict picks who answers. A checkout a
                # person or a peer session holds is theirs to give up, so it
                # still asks. For any other the loss is a fact the session can
                # read off `git status`, and the plain spelling makes git check
                # it, so the reason carries that sequence instead of a prompt
                # that waits on a session nobody is watching. An operand the
                # hook cannot place lands there too: whoever answered the prompt
                # could not expand it either.
                if target and is_literal_path(target):
                    rp = resolve_path(cwd, target)
                    if rp and held_by_another(rp, session_id, transcript):
                        return ('ask', "`git worktree remove --force` deletes "
                                       "a worktree holding modified or "
                                       "untracked files")
                    return ('deny-force-remove',
                            "`git worktree remove --force` deletes a worktree "
                            "holding modified or untracked files, and nothing "
                            "it needs `--force` for is beyond this session to "
                            "check")
                return ('deny-force-remove',
                        "`git worktree remove --force` deletes a worktree "
                        "holding modified or untracked files, and names it "
                        "in a form this guard cannot expand")
            return ('allow', None)
        if first in ('prune', 'move'):
            return ('ask', "Pruning or moving a git worktree")
        return ('defer', None)
    if sub == 'stash':
        if first in ('drop', 'clear'):
            return ('ask', "Dropping stashed changes")
        # Stashing adds no commit and rewrites no history — it moves worktree
        # changes into `refs/stash` — so the protected branch a session happens
        # to be on is the wrong question to ask about it. On the other axis it's
        # recoverable by construction: keeping the changes retrievable is the
        # entire point, which is why only `drop`/`clear` (the forms that discard
        # a stash) are gated. Listed explicitly rather than allowed by default,
        # so a future subcommand defers instead of inheriting an allow.
        if first in ('', 'push', 'save', 'list', 'show', 'apply', 'pop'):
            return ('allow', None)
        return ('defer', None)
    if sub in ('merge', 'cherry-pick', 'revert', 'am'):
        if flags & {'--abort', '--continue', '--skip', '--quit'}:
            return ('allow', None)        # control ops are safe
        return _feature(branch, f"`git {sub}` onto a protected branch", probe)
    if sub == 'rebase':
        if flags & {'--abort', '--continue', '--skip', '--quit', '--edit-todo'}:
            return ('allow', None)
        return _feature(branch, "`git rebase` on a protected branch", probe)
    if sub == 'pull':
        if '--ff-only' in flags:
            return ('allow', None)        # advances the branch; adds no local work
        # `pull` is `fetch` plus `merge`-or-`rebase`, and all three of those are
        # allowed on a non-protected branch — so gating the composite there made
        # it stricter than every one of its parts, for a branch nobody else
        # depends on. On a protected branch it lands a merge (or rewrites
        # history) and asks, like `merge`/`rebase` do.
        return _feature(branch, f"`git pull` may merge or rebase onto protected "
                                f"branch '{branch}'", probe)
    if sub == 'reset':
        if flags & {'--hard', '--merge', '--keep'}:
            return classify_reset(branch, cwd, probe)
        return ('defer', None)            # soft/mixed -> normal flow
    if sub == 'clean':
        # clean is a no-op without --force; -f is what makes it delete.
        if 'f' in short or '--force' in flags:
            return ('ask', "`git clean` deletes untracked files")
        return ('defer', None)
    if sub == 'config':
        if flags & {'--global', '--system', '--add', '--unset', '--unset-all',
                    '--replace-all', '--remove-section', '--rename-section', '-e', '--edit'}:
            return ('ask', "Writing git config")
        if flags & {'--get', '--get-all', '--get-regexp', '--get-urlmatch', '--list', '-l'}:
            return ('allow', None)
        return ('defer', None)            # ambiguous `git config key [value]`
    if sub == 'remote':
        if first in ('', 'show', 'get-url'):
            return ('allow', None)
        return ('defer', None)
    if sub == 'reflog':
        if first in ('', 'show'):
            return ('allow', None)
        if first in ('expire', 'delete'):
            return ('ask', "Rewriting the reflog")
        return ('defer', None)
    if sub in ('filter-branch', 'gc'):
        return ('ask', f"`git {sub}` can rewrite or prune history")

    return ('defer', None)                # unknown subcommand -> normal flow


def classify_gh_api(args):
    """Verdict for a `gh api` command. `gh api` defaults to a GET (read), so the
    proven-read form auto-allows; anything that could mutate defers. A call
    mutates when it carries a request BODY (a `--field`/`--raw-field`/`--input`
    flag — gh then defaults to POST) or an explicit non-GET/HEAD `--method`/`-X`.
    Fails safe: any method token we can't read as GET/HEAD, or any body flag,
    defers rather than allowing. Read-only modifiers (`--jq`, `--header`,
    `--paginate`, `--cache`, …) don't disqualify."""
    method = 'GET'
    positionals = []
    i = 0
    while i < len(args):
        t = args[i]
        # A request body makes gh default to POST -> a write (all spellings,
        # attached or separate: `-f`, `-fkey=v`, `--field`, `--field=k=v`, …).
        if any(t == o or t.startswith(o + '=') or
               (len(o) == 2 and t.startswith(o)) for o in GH_API_BODY_OPTS):
            return ('defer', None)
        # Explicit HTTP method, all spellings: `-X POST`, `-XPOST`,
        # `--method POST`, `--method=POST`.
        if t in ('-X', '--method'):
            method = args[i + 1] if i + 1 < len(args) else ''
            i += 2
            continue
        if t.startswith('-X') and len(t) > 2:
            method = t[2:]
            i += 1
            continue
        if t.startswith('--method='):
            method = t[len('--method='):]
            i += 1
            continue
        if t in GH_API_VALUE_OPTS:        # skip the value of other value-opts
            i += 2
            continue
        if not t.startswith('-'):
            positionals.append(t)        # the endpoint path is the first one
        i += 1
    if method.upper() == 'GET' or method.upper() == 'HEAD':
        return ('allow', None)
    # A DELETE against a recognizable destructive endpoint is escalated from
    # defer to ask (mirrors the git destructive tier). The canonical branch
    # endpoint is `DELETE /repos/{o}/{r}/git/refs/heads/{branch}`; a label is
    # `DELETE /repos/{o}/{r}/labels/{name}`; a whole repository is
    # `DELETE /repos/{o}/{r}` — exactly three path segments. Repo deletion is
    # matched by parsing the endpoint path (not a substring: a bare `repos/`
    # would also hit issue/label/sub-resource paths that aren't a repo delete),
    # so only the exact three-segment `repos/{o}/{r}` escalates. Other deletes
    # (`DELETE /user/following/x`, …) still defer.
    if method.upper() == 'DELETE':
        if any('git/refs/' in a for a in args):
            return ('ask', "`gh api` deletes a git ref (branch/tag)")
        if any('labels/' in a for a in args):
            return ('ask', "`gh api` deletes a label")
        endpoint = positionals[0] if positionals else ''
        segs = [s for s in endpoint.split('/') if s]
        if len(segs) == 3 and segs[0] == 'repos':
            return ('ask', "`gh api` deletes a repository")
    return ('defer', None)


def names_repo(args):
    """True if a gh command names its repository with `--repo`/`-R`.

    All four spellings gh accepts: the separate-token pair (`--repo o/n`), the
    attached long form (`--repo=o/n`), the separate short pair (`-R o/n`), and
    the glued short form (`-Ro/n`), which Cobra takes for any shorthand. Only
    the flag's presence is read, never its value — whether it names the right
    repository is the author's claim to make, and the point is that the command
    now carries one to check. An empty value (`--repo=`) does not count, since
    gh falls back to the directory exactly as if the flag were absent.

    `parse_invocation` leaves these in `args` rather than `globals` because gh
    takes `--repo` per command, not before the subcommand."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ('--repo', '-R'):
            return i + 1 < len(args) and bool(args[i + 1])
        if a.startswith('--repo='):
            return bool(a[len('--repo='):])
        if a.startswith('-R') and len(a) > 2 and not a.startswith('--'):
            return True
        i += 1
    return False


def classify_gh(sub, args):
    """Verdict for a `gh <sub>` command: deny a write whose target is a bare
    colliding identifier and which names no repository (GH_PIN_REQUIRED), allow
    read-only ones, ask on destructive deletes/disables
    (repo/label/release/secret/variable/gist/cache, workflow disable, branch),
    defer the rest."""
    if sub == 'api':
        return classify_gh_api(args)
    pos = [a for a in args if not a.startswith('-')]
    subsub = pos[0] if pos else ''
    # Ahead of every other arm, including the destructive `ask`: a `gh release
    # delete v1.2.0` with no `--repo` raises both questions at once, and the
    # unpinned one has to be settled first because the answer to "do you mean to
    # delete this" is worthless while which repository it lands in is unknown.
    # A human approving that prompt would be approving the wrong thing.
    noun = GH_PIN_REQUIRED.get((sub, subsub))
    if noun is not None and not names_repo(args):
        return ('deny-unpinned',
                "`gh {} {}` names {} that exists in every repository, and no "
                "`--repo` says which one is meant — gh reads that from the "
                "working directory".format(sub, subsub, noun))
    # `gh pr close --delete-branch` (`-d`) deletes a branch whose work was never
    # merged, so the commits are left reachable from nothing — destructive, ask.
    #
    # `gh pr merge --delete-branch` is NOT the same operation and used to be
    # treated as if it were. The merge lands the work on the base branch before
    # the delete runs, so the delete adds no risk beyond the merge it
    # accompanies — and `gh pr merge` on its own defers. Escalating the pair to
    # `ask` therefore overrode the user's own permission settings for the safer
    # of the two spellings: whoever allowlisted `gh pr merge` got the bare form
    # auto-approved and the standard cleanup form prompted. It defers now, so
    # both spellings answer to the same settings.
    if sub == 'pr' and subsub == 'close' and (
            '--delete-branch' in args or 'd' in short_flag_letters(args)):
        return ('ask', "`gh pr close --delete-branch` deletes a branch whose "
                       "work was never merged")
    # `gh repo delete`, `gh release delete`, `gh workflow disable`, … remove or
    # disable a resource — destructive.
    action = DESTRUCTIVE_GH.get((sub, subsub))
    if action is not None:
        return ('ask', "`gh {} {}` {}".format(sub, subsub, action))
    if (sub, subsub) in READONLY_GH or (sub, '') in READONLY_GH:
        return ('allow', None)
    return ('defer', None)


def targets_other_repo(globals_):
    """True if a git invocation's global options point it at a repository other
    than the one its cwd is in (`-C path`, `--git-dir=…`, `--work-tree=…`, in
    attached or separate-token form). `is_overridable` is what reads this now:
    the break-glass covers loss in the checkout the session owns, and a redirect
    puts the loss somewhere else whether or not the hook can name where.

    Aiming the ref probes is a different question, answered by `git_cwd` —
    a literal `-C` names a directory the probes can run in, so it no longer
    costs the answer."""
    return any(g == o or g.startswith(o + '=')
               for g in globals_ for o in REPO_REDIRECT_OPTS)


def env_redirects(inv):
    """True when the command sets a variable that aims git at another
    repository, index or object store, as `--git-dir` does."""
    return bool(inv['env'].keys() & GIT_REPO_ENV)


def env_runs(inv):
    """True when the command sets a variable outside SAFE_ENV, which may run a
    program the classifier never saw, as `-c` can. A guard's own
    `*_OVERRIDE` is read by hooks alone, and an editor or pager set to a no-op
    runs nothing."""
    for name, value in inv['env'].items():
        if name in SAFE_ENV or name.startswith('LC_') \
                or name.endswith('_OVERRIDE'):
            continue
        if name in NOOP_PROGRAM_ENV and value in NOOP_PROGRAMS:
            continue
        return True
    return False


def git_cwd(cwd, globals_, head_only=False):
    """The directory a git invocation runs in: `cwd` walked through every `-C`
    in its global options, or None when the hook can't follow it.

    `-C` is git's own `chdir` and is cumulative, so each hop resolves against
    the last. `--git-dir`/`--work-tree` name a repository without naming a
    working directory to probe from, and a non-literal `-C` names one only the
    shell can compute — both give up, and the caller stands the probes down
    rather than measuring the tree the command is not acting on.

    `head_only` asks the narrower question of where git reads HEAD, which a
    `--work-tree` alone does not move."""
    i = 0
    while i < len(globals_):
        g = globals_[i]
        if g == '-C':
            nxt = globals_[i + 1] if i + 1 < len(globals_) else None
            if nxt is None or not is_literal_path(nxt):
                return None
            cwd = resolve_path(cwd, nxt)
            i += 2
            continue
        if head_only and (g == '--work-tree' or g.startswith('--work-tree=')):
            pass
        elif targets_other_repo([g]):
            return None
        i += 2 if g in GIT_VALUE_OPTS else 1
    return cwd


def invocation_cwd(cwd, inv, head_only=False):
    """The directory an invocation runs in: `cwd` walked through each
    wrapper's chdir (`env -C`, `sudo -D`), then through git's own `-C` — the
    order the shell and git apply them in — or None when the hook can't follow
    one. A non-literal directory and a chroot give up outright, as `git_cwd`
    does on a `-C` only the shell can compute, and so does a repository
    variable, as `git_cwd` does on a `--git-dir`. `head_only` is `git_cwd`'s,
    and keeps only the variables in GIT_HEAD_ENV as redirects."""
    if inv['env'].keys() & (GIT_HEAD_ENV if head_only else GIT_REPO_ENV):
        return None
    for hop in inv['chdir']:
        if hop is None or not is_literal_path(hop):
            return None
        cwd = resolve_path(cwd, hop)
    return git_cwd(cwd, inv['globals'], head_only)


def override_reason(segments):
    """The reason from a `BRANCH_GUARD_OVERRIDE=<reason>` command prefix, or
    None when it is absent or empty.

    Only the LEADING assignment run of a segment counts, which is what stops
    the name disarming anything when it merely appears in a command: a real
    prefix sits in command position, while the name inside a commit message,
    a grep pattern, or an `echo` argument is a positional and matches nothing
    here. An operand `env` or `sudo` assigns from counts too, since the wrapper
    sets it, and its name is read verbatim: either one exports `NAME[0]=r` or
    `NAME+=r` under that literal name."""
    for seg, _, _ in segments:
        i = 0
        while i < len(seg) and is_assignment(seg[i]):
            # `NAME+=reason` is an assignment in command position too (Q174).
            # `NAME[0]=reason` sets no NAME, so it does not arm (Q214).
            name, form, value = split_assignment(seg[i])
            if name == OVERRIDE_VAR and form != ASSIGN_SUBSCRIPT \
                    and value.strip():
                return value.strip()
            i += 1
        operands = []
        peel_wrappers(seg[i:], operands)
        for tok in operands:
            name, _, value = tok.partition('=')
            if name == OVERRIDE_VAR and value.strip():
                return value.strip()
    return None


def is_overridable(inv, verdict, writes):
    """True if a segment's verdict is one the break-glass may lift: a plain
    `ask`, a 'deny-unreachable' or a 'deny-force-remove' from a git subcommand
    in OVERRIDABLE_GIT, or a
    'deny-rebase' from a `push` — never an `ask-shared`, whose cause is a
    protected branch. Either way the invocation has to be aimed at this
    repository, with nothing attached that reaches further than the subcommand
    itself.

    'deny-unreachable' rides with the plain `ask` because the loss it names is
    the same loss: local history on this machine, from `reset`, which is in
    OVERRIDABLE_GIT already. Denying rather than asking changes who answers the
    question, not how far the damage reaches, so it must not change what the
    break-glass covers.

    'deny-rebase' is the one verdict lifted from outside OVERRIDABLE_GIT, and
    the key is the verdict rather than the subcommand. `push` must stay out of
    that set: a push loses state this machine does not hold, so a cross-name
    push, a tag publish and a protected destination all have to stay
    unliftable, and one entry would lift them all. What separates this verdict
    is where it comes from — it is minted only after `push_decision` returned
    `allow`, so the policy had already sanctioned this exact push and the
    overlap check withdrew that approval over a merge that will come out wrong.
    Lifting it reinstates a decision that was made, on the one cause a caller
    can genuinely know better than the guard: an overlap they have read and
    accepted.

    The four exclusions below are what keep the override inside the scope it
    claims. An output redirect to a file writes content the classifier never
    saw; a wrapper that changes directory (`env -C`, `sudo -D`, `sudo -i`) and
    a `git -C`/`--git-dir` pointing elsewhere put the loss in a checkout this
    session may not own — the one thing "damage stops at this machine" has to
    rule out; and a `git -c`/`--config-env` escape hatch can run arbitrary code
    (`-c core.pager='!sh …'`). Both of the last two count in their environment
    spelling as well, `GIT_DIR=…` and any variable `env_runs` reads as able to
    run a program, `GIT_CONFIG_COUNT=…` among them. Any other wrapper runs the same git on the same
    checkout, so the loss it lifts is the one the classifier measured."""
    if inv is None or writes or inv['chdir'] or inv['prog'] != 'git':
        return False
    if set(inv['globals']) & GIT_ESCAPE_HATCHES or targets_other_repo(inv['globals']) \
            or env_redirects(inv) or env_runs(inv):
        return False
    if verdict == 'deny-rebase':
        return inv['sub'] == 'push'
    return (verdict in ('ask', 'deny-unreachable', 'deny-force-remove')
            and inv['sub'] in OVERRIDABLE_GIT)


def classify_segment(inv, branch, policy, cwd, probe, mode='', session_id='',
                     transcript=''):
    """Verdict ('nongit' | 'allow' | 'ask' | 'ask-shared' | 'deny-rebase' |
    'deny-unreachable' | 'deny-unpinned' | 'deny-force-remove' | 'defer',
    reason) for one segment.
    'nongit' marks a segment that isn't a git/gh invocation (so the whole
    command can't be auto-approved); 'ask-shared' is an `ask` whose cause is a
    protected branch, kept distinct so the break-glass can't lift it. The
    DENY_ROUTES tags deny in every permission mode, because the cause is a fact
    the session can check for itself — 'deny-unreachable' for a reset onto a tip
    nothing else reaches, 'deny-rebase' for a push onto a base that has moved
    into this branch's own lines, 'deny-unpinned' for a gh write naming a target
    that exists in every repository without naming the repository,
    'deny-force-remove' for a forced worktree removal whose loss `git status`
    lists. The break-glass lifts all but 'deny-unpinned', so those travel with
    the plain `ask` everywhere else; 'deny-unpinned' needs none — `--repo` is
    always available and is the thing being asked for, where the others name
    work the session must go and do.

    `cwd` and `probe` are the caller's answer to *which tree does this segment
    act on* — see `git_cwd` and `cd_destination`. `probe` false means the hook
    could not name that tree, so every gated form keeps its unprobed `ask`."""
    if inv is None:
        return ('nongit', None)
    if inv['prog'] == 'gh':
        verdict, reason = classify_gh(inv['sub'] or '', inv['args'])
    elif inv['sub'] is None:
        return ('defer', None)            # bare `git`
    else:
        verdict, reason = classify_git(inv['sub'], inv['args'], branch, policy,
                                       cwd, probe, mode, session_id,
                                       transcript)
        if (verdict in ('ask', 'ask-shared') or verdict in DENY_ROUTES) \
                and probe \
                and stays_in_own_scratch(inv, branch, cwd, session_id, transcript):
            # `protected` never approves a push, so there it stands aside.
            approves = inv['sub'] != 'push' or policy == 'strict'
            verdict, reason = 'allow' if approves else 'defer', None
    # An inline-config escape hatch blocks auto-allow, but must not weaken a
    # protective `ask` (e.g. `git -c k=v commit` on main still asks). A wrapper
    # does the same: it is peeled to find the protective verdicts (Q223), and
    # what it adds -- another user, a cleared or extra environment -- is
    # nothing the classifier read, so it approves nothing.
    if verdict == 'allow' and (inv['wrapped'] or env_runs(inv)
                               or set(inv['globals']) & GIT_ESCAPE_HATCHES):
        return ('defer', None)
    return (verdict, reason)


def run_git(cwd, *args, input=None):
    """Run `git -C <cwd> <args>` and return the CompletedProcess, or None when
    git can't be run at all (missing binary, timeout). The 5s cap keeps a wedged
    repo or stuck git from blocking the hook until the hook timeout in
    hooks/hooks.json fires, degrading every tool call — a None answer makes
    every caller fail safe.

    A diff holds whatever bytes its files do, and `patch_ids` has to hand git
    back the one it printed. `surrogateescape` keeps each byte that is not
    UTF-8, and decoding here keeps each `\\r`, which `text=True` would not."""
    try:
        r = subprocess.run(['git', '-C', cwd] + list(args), timeout=5,
                           input=input and input.encode('utf-8', 'surrogateescape'),
                           capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    r.stdout = r.stdout.decode('utf-8', 'surrogateescape')
    return r


def current_branch(cwd):
    """Current branch via `git -C <cwd> symbolic-ref --short -q HEAD`, or None
    if the directory isn't a repo / git is unavailable / HEAD won't resolve /
    git hangs. Unlike `rev-parse --abbrev-ref HEAD` (which prints the literal
    "HEAD" and exits 0 on a detached HEAD), `symbolic-ref -q` exits non-zero
    when HEAD is detached, so a detached HEAD resolves to None and the hook
    defers (fail safe) like any other unresolvable branch."""
    r = run_git(cwd, 'symbolic-ref', '--short', '-q', 'HEAD')
    if r is None or r.returncode != 0:
        return None
    return r.stdout.strip() or None


def branch_in(cwd, cache):
    """`current_branch` for one directory, memoized across a command's segments.
    A `cd` or a `-C` puts segments in different trees, so the branch is resolved
    per tree — and a command that moved nowhere still costs exactly the one
    probe it always did."""
    if cwd not in cache:
        cache[cwd] = current_branch(cwd)
    return cache[cwd]


def worktree_root(cwd):
    """The absolute root of the worktree holding `cwd`, or None when that can't
    be answered. `--show-toplevel` is the WORKTREE identity, which is the one
    this guard's probes depend on: two worktrees of one repository share a
    `--git-common-dir` and differ here, so the repository-level read would call
    a sibling worktree the same tree and hand the break-glass to exactly the
    case a probe aimed at the wrong tree. It is also absolute from a primary
    checkout and from a linked worktree alike, unlike `--git-common-dir`, which
    answers a bare `.git` from a primary checkout."""
    r = run_git(cwd, 'rev-parse', '--show-toplevel')
    if r is None or r.returncode != 0:
        return None
    root = r.stdout.strip()
    return os.path.realpath(root) if root else None


def same_worktree(here, there, cache):
    """True when both directories sit in one worktree, memoized per directory
    like `branch_in` and for the same reason. A `there` of None is False — that
    is a `cd` target the hook could not place — and so is a root of None, so a
    directory git cannot answer for fails toward the deny."""
    if there is None:
        return False
    for d in (here, there):
        if d not in cache:
            cache[d] = worktree_root(d)
    return cache[here] is not None and cache[here] == cache[there]


# Subcommands whose whole effect is on the repository's own refs, index and
# files, so one inside the session's scratchpad can lose nothing else.
SCRATCH_REPO_SUBS = frozenset({
    'commit', 'merge', 'cherry-pick', 'revert', 'am', 'rebase', 'pull', 'reset',
    'clean', 'restore', 'switch', 'checkout', 'branch', 'tag', 'stash', 'reflog',
})
# The ones that touch working-tree files and move no ref, so they are bounded by
# the worktree even where its refs belong to a repository elsewhere.
SCRATCH_WORKTREE_SUBS = frozenset({'clean', 'restore'})
# `-c` names that change neither where git acts nor what it runs. Lowercase.
SCRATCH_SAFE_CONFIG = frozenset({
    'user.name', 'user.email', 'commit.gpgsign', 'tag.gpgsign',
    'init.defaultbranch',
})
# Words in a command that could swap the repository or remote these checks read
# for another one before the git command runs.
REPLACES_REPO_RE = re.compile(r'\bworktree\s+(add|move)\b')
REPLACES_REMOTE_RE = re.compile(
    r'(?<![\w/-])(remote|config|clone|worktree)(?![\w/-])|(?<!\w)\.git/')


def stays_in_own_scratch(inv, branch, cwd, session_id, transcript):
    """True when a gated git command can only lose what this session keeps in
    its own scratchpad: a local operation on a repository wholly inside it, a
    file discard in a worktree inside it, or a push whose every destination is
    such a repository. False whenever a probe can't answer."""
    globals_ = inv['globals']
    if env_runs(inv) or any(g.startswith('--config-env') for g in globals_):
        return False
    for opt, value in zip(globals_, globals_[1:]):
        if opt == '-c' and value.partition('=')[0].lower() not in SCRATCH_SAFE_CONFIG:
            return False
    sub = inv['sub']
    if sub == 'push':
        return not REPLACES_REMOTE_RE.search(_bash_command) \
            and all(is_own_scratch_repo(d, session_id, transcript)
                    for d in push_destinations(inv['args'], branch, cwd) or [None])
    if sub not in SCRATCH_REPO_SUBS or REPLACES_REPO_RE.search(_bash_command):
        return False
    if sub in SCRATCH_WORKTREE_SUBS:
        root = worktree_root(cwd)
        return root is not None and is_own_scratch(root, session_id, transcript)
    return is_own_scratch_repo(cwd, session_id, transcript)


def is_own_scratch_repo(cwd, session_id, transcript):
    """True when the repository at `cwd` keeps both its refs and its working
    tree in this session's scratchpad. A linked worktree of a repository
    elsewhere does not: a commit or reset there moves that repository's refs."""
    # The path test costs no process, and it is the one that fails for every
    # checkout outside the scratchpad.
    if not cwd or not is_own_scratch(os.path.realpath(cwd), session_id, transcript):
        return False
    common = git_common_dir(cwd)
    if common is None:
        return False
    parts = [common, os.path.realpath(os.path.join(common, 'refs'))]
    bare = run_git(cwd, 'rev-parse', '--is-bare-repository')
    if bare is None or bare.stdout.strip() != 'true':
        parts.append(worktree_root(cwd))
    return all(p is not None and is_own_scratch(p, session_id, transcript)
               for p in parts)


def push_destinations(args, branch, cwd):
    """The local directories a push writes to, or None when any destination is
    a network address or can't be read."""
    positionals, i = [], 0
    while i < len(args):
        t = args[i]
        if t == '--':
            positionals += args[i + 1:]
            break
        if t.startswith('-'):
            if t.startswith('--') and (
                    t.partition('=')[0] not in PUSH_READ_LONG_OPTS
                    or t.partition('=')[0] in PUSH_REDIRECT_OPTS):
                return None
            i += 2 if t in PUSH_VALUE_OPTS else 1
            continue
        positionals.append(t)
        i += 1
    name = positionals[0] if positionals else default_push_remote(cwd, branch)
    r = run_git(cwd, 'remote', 'get-url', '--push', '--all', '--', name)
    if r is None:
        return None
    if r.returncode == 0:
        urls = r.stdout.splitlines()
    elif positionals and is_literal_path(name) and '/' in name.replace(os.sep, '/'):
        rules = run_git(cwd, 'config', '--get-regexp', r'^url\..*\.(push)?insteadof$')
        if rules is None or any(name.startswith(line.partition(' ')[2])
                                for line in rules.stdout.splitlines()):
            return None
        urls = [name]
    else:
        return None
    dirs = []
    for url in urls:
        path = url[len('file://'):] if url.startswith('file://') else url
        # A relative one is read from the top of the worktree, so it is only
        # placed when the command runs there.
        if not os.path.isabs(path):
            if not path.startswith('.') or worktree_root(cwd) != os.path.realpath(cwd):
                return None
            path = os.path.join(cwd, path)
        dirs.append(path)
    return dirs or None


def default_push_remote(cwd, branch):
    """The remote `git push` picks when the command names none."""
    for key in (f'branch.{branch}.pushRemote', 'remote.pushDefault',
                f'branch.{branch}.remote'):
        r = run_git(cwd, 'config', '--get', key)
        if r is not None and r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return 'origin'


def branch_exists(cwd, name):
    """True/False if local branch <name> does/doesn't exist; None when the query
    can't answer (git unavailable, not a repo, malformed ref name). Callers must
    treat None as "unknown" and keep asking — never as "safe to overwrite"."""
    r = run_git(cwd, 'show-ref', '--verify', '--quiet', 'refs/heads/' + name)
    if r is None:
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    return None                       # 128: malformed ref name, or not a repo


def worktree_is_clean(cwd):
    """True if no TRACKED file is modified or staged; False if some are; None
    when the query can't answer.

    `-uno` omits untracked files on purpose. `git reset` never deletes them
    (measured on git 2.55: an untracked file and an ignored one both survive
    `reset --hard`), so they are not at risk, and counting a stray scratch file
    as dirty would prompt for something the command cannot destroy."""
    r = run_git(cwd, 'status', '--porcelain', '-uno')
    if r is None or r.returncode != 0:
        return None
    return not r.stdout.strip()


def tip_is_recoverable(cwd, name):
    """True if branch <name>'s tip is reachable from one of
    RECOVERY_REF_PATTERNS, so deleting or force-moving the branch orphans
    nothing. False when provably not reachable; None when the query can't answer
    — a branch that doesn't exist makes `--contains` fail (exit 129), which is
    "unknown", not "recoverable"."""
    r = run_git(cwd, 'for-each-ref', '--contains', name,
                '--format=%(refname)', *RECOVERY_REF_PATTERNS)
    if r is None or r.returncode != 0:
        return None
    return bool(r.stdout.strip())


def orphans_only_reproducible_merges(cwd, name):
    """True when moving branch <name> off its tip would orphan nothing that
    isn't already derivable from the refs outliving it.

    Scoped to what losing the whole ref would orphan, which is exact for
    `git branch -D` and an over-approximation for every form whose destination
    revision this can't see — `git reset --hard`, and the `-f`/`-M`/`-C`
    overwrites. Conservative either way: each of those orphans a subset of what
    a delete would, so a proof over the larger set covers them.

    `tip_is_recoverable` asks whether the tip itself survives, which a scratch
    branch carrying a test-merge (`switch -c tmp; merge origin/main`) can never
    satisfy: the merge commit is new, so the tip is unreachable precisely
    BECAUSE the branch merged the thing it was checking against. What such a
    branch actually orphans is that merge and nothing else — both parents stay
    on refs that outlive it.

    A merge stores a tree, though, and a hand-resolved conflict lives only
    there, so "it is only a merge" does not establish that nothing is lost.
    Re-running the merge does: `git merge-tree --write-tree` recomputes the tree
    from the two parents, and a commit whose recorded tree matches carries
    nothing a plain `git merge` would not produce again.

    True only on that proof. False on every other answer, including every one
    the probe cannot give — an orphaned non-merge or octopus commit, a merge
    that conflicts or was edited by hand, a git too old for `--write-tree`
    (which rejects the flag), a timeout, a read-only object store, or an orphan
    list longer than MAX_EXAMINED_ORPHANS — so uncertainty keeps the caller's
    `ask`. (`--write-tree` leaves the recomputed tree in the object store as an
    unreferenced object, which gc prunes; nothing else in the repo changes.)
    """
    r = run_git(cwd, 'rev-list', '--parents', '--ignore-missing', name,
                '--not', *RECOVERY_REV_ARGS)
    if r is None or r.returncode != 0:
        return False
    orphans = [ln.split() for ln in r.stdout.splitlines() if ln.strip()]
    # Nothing orphaned contradicts the unreachable tip the caller just measured,
    # and `--ignore-missing` swallows a name that won't resolve into the same
    # empty answer — so read it as unproven rather than as proof.
    if not orphans or len(orphans) > MAX_EXAMINED_ORPHANS:
        return False
    for parts in orphans:
        if len(parts) != 3:           # the commit plus exactly two parents
            return False
        sha, first, second = parts
        merged = run_git(cwd, 'merge-tree', '--write-tree', first, second)
        if merged is None or merged.returncode != 0:
            return False
        recorded = run_git(cwd, 'rev-parse', sha + '^{tree}')
        if recorded is None or recorded.returncode != 0:
            return False
        if merged.stdout.strip() != recorded.stdout.strip():
            return False
    return True


def orphans_republished(cwd, name):
    """True when every commit moving branch <name> would orphan already has a
    patch-equivalent on the refs outliving it — the branch was rebased and the
    result published, so the commits are unreachable while their changes are
    not.

    Reachability and content come apart exactly there: a replay gives every
    commit a new object name, and where the base moved underneath, a new tree
    too, so neither `tip_is_recoverable` nor a tree comparison can see it. A
    patch-id hashes the diff alone, so it matches across a base that moved in
    another file or elsewhere in the same one. A base that moved inside the
    diff's context changes the diff text itself, and nothing matches there.

    A patch-id never sees the message, so each orphan's match must also carry
    the orphan's own message: a rebase keeps it, and a local reword matched its
    published original and lost the new one.

    Compared against all of RECOVERY_REV_ARGS rather than a base ref: main is
    precisely where a republished branch is not. Scoped like
    `orphans_only_reproducible_merges` to what losing the whole ref orphans.

    True only on that proof. False on every other answer — an orphan with no
    patch-id (a merge, an empty commit), one whose equivalent is absent or
    sits past MAX_COMPARED_COMMITS, more orphans than MAX_EXAMINED_ORPHANS, a
    timeout — so uncertainty keeps the caller's deny or ask."""
    r = run_git(cwd, 'rev-list', '--ignore-missing', name,
                '--not', *RECOVERY_REV_ARGS)
    if r is None or r.returncode != 0:
        return False
    orphans = r.stdout.split()
    if not orphans or len(orphans) > MAX_EXAMINED_ORPHANS:
        return False
    mine = patch_ids(cwd, '--no-walk', *orphans)
    theirs = patch_ids(cwd, f'--max-count={MAX_COMPARED_COMMITS}',
                       '--ignore-missing', *RECOVERY_REV_ARGS, '--not', name)
    if mine is None or theirs is None or set(mine) != set(orphans):
        return False
    matches = {}
    for c, p in theirs.items():
        matches.setdefault(p, []).append(c)
    if not set(mine.values()) <= set(matches):
        return False
    msgs = commit_messages(cwd, *orphans,
                           *(c for p in mine.values() for c in matches[p]))
    if msgs is None:
        return False
    return all(o in msgs and any(msgs.get(c) == msgs[o] for c in matches[p])
               for o, p in mine.items())


def commit_messages(cwd, *commits):
    """{commit: raw message} for <commits>, or None when git fails. Records
    are NUL-terminated (`-z`); one that does not parse is left out, so its
    commit compares equal to nothing."""
    r = run_git(cwd, 'log', '--no-walk', '-z', '--format=%H%n%B', *commits,
                '--')
    if r is None or r.returncode != 0:
        return None
    recs = (rec.partition('\n') for rec in r.stdout.split('\0'))
    return {c: m for c, sep, m in recs if sep}


def patch_ids(cwd, *revs):
    """{commit: patch-id} for what `git log <revs>` lists, or None when either
    process fails. A commit with no diff gets no entry. `--verbatim` keeps
    whitespace in the hash: `--stable` strips it, so a local re-indent of a
    published commit matched its original and the reset discarded it. A git
    without the flag exits 129 on it, which reads as None. The format is
    pinned because `git patch-id` finds each commit by a `commit <sha>` line,
    which a configured `format.pretty` would otherwise replace."""
    log = run_git(cwd, 'log', '-p', '--format=commit %H', '--no-color',
                  '--no-ext-diff', '--no-textconv', *revs, '--')
    if log is None or log.returncode != 0:
        return None
    ids = run_git(cwd, 'patch-id', '--verbatim', input=log.stdout)
    if ids is None or ids.returncode != 0:
        return None
    return {c: p for p, c in (ln.split() for ln in ids.stdout.splitlines())}


def nearest_existing_dir(path):
    """The closest ancestor of <path> that exists on disk, or <path> itself.

    An edit names where the file WILL be, which need not exist yet — agents
    create files in new directories constantly. `git -C` on a missing directory
    fails before it ever looks for a repo, so the branch probe read "no repo"
    from what is really "no directory" and the edit deferred with no prompt.
    The branch is knowable from any existing ancestor, because a repo covers its
    whole subtree — including the directory about to be created in it.

    Climbing stops at the filesystem root, which is not a repo, so a path under
    no repo still resolves to no branch and defers exactly as before. When an
    ancestor IS a repo the walk finds it, and that is the right answer for the
    right reason: the new file lands inside that repo's worktree.
    """
    while path and not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def path_is_ignored(repo_dir, path):
    """True if the file <path> writes to is gitignored, so an edit to it can't
    change what the branch contains. False on every other answer — including
    every answer the probe can't give (git unavailable, not a repo, a path
    outside the worktree, pathspec magic git refuses) — so uncertainty keeps the
    protected-branch ask.

    Probes the REALPATH, not the path as given: a symlink inside an ignored
    directory is itself ignored, but the write lands on its target, so probing
    the link would exempt an edit to a tracked file. Resolving also fails in the
    safe direction — a link out of the worktree reports not-ignored and keeps
    the ask — and it normalizes `..` on the way.

    `git check-ignore` consults the INDEX by default: a tracked file that also
    matches an ignore rule (someone `git add -f`'d it) reports NOT ignored, so
    it keeps prompting — measured on git 2.55, and the reason `--no-index` must
    never be added here. That flag reports the file as ignored purely on the
    pattern, which would drop the guard on a file whose edits do land on the
    branch.
    """
    r = run_git(repo_dir, 'check-ignore', '-q', '--', os.path.realpath(path))
    return r is not None and r.returncode == 0


def protected_patterns():
    """The protected-branch glob patterns: the built-in defaults plus each
    non-empty comma-separated entry of BRANCH_GUARD_PROTECTED_BRANCHES.

    Extend-only by design. There is no way to configure the defaults away, so
    bad input can only ever protect MORE than intended, never less — an unset,
    empty, or all-whitespace value leaves exactly today's `main`/`master` set,
    and a garbled pattern just fails to match anything. That makes the
    fail-safe structural rather than something the parser has to get right."""
    return glob_list(PROTECTED_BRANCHES_ENV, DEFAULT_PROTECTED_BRANCHES)


def is_protected(branch):
    """True if `branch` matches a protected pattern. Case-sensitive
    (`fnmatchcase`), matching git's own branch-name semantics and keeping the
    result identical on every platform — plain `fnmatch` folds case on Windows
    only, so the same config would protect a different set there."""
    return any(fnmatch.fnmatchcase(branch, p) for p in protected_patterns())


# The Bash command this run judges, so a deny can name the writes it discards.
# Empty for the file tools, whose deny refuses one edit and nothing else.
_bash_command = ''


def emit(decision, reason):
    if decision in PREFIXED_DECISIONS:
        reason = GUARD_PREFIX + reason
    if decision == 'deny':
        reason = note_discarded_writes(reason, _bash_command)
    reason = note_open_quote(reason, _bash_command)
    out = {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }
    print(json.dumps({"hookSpecificOutput": out}))


def confirm(reason, mode, liftable=False):
    """Emit `ask`, or `deny` when running in a non-interactive permission mode
    where no human is present to answer the prompt (fail safe).

    `reason` carries only the cause ("Push targets 'v1.3.0', not the worktree
    branch 'x'"); the closing clause is added here so each path says what is
    actually on offer. The `ask` path invites a confirmation. The `deny` path
    says plainly that there is none — a denial worded "confirm before
    proceeding" reads as a prompt waiting to be answered, so an agent retries a
    command that cannot succeed in this session until it gives up. Name the
    mode, and give the routes that do work. The guard names itself only once, in
    `emit()`, which opens both paths with `GUARD_PREFIX` — so nothing here
    repeats it on either.

    `liftable` says the break-glass would be honored for this exact command, so
    the denial names it. The caller passes it only after checking the whole
    command, not just the offending segment — a hint on something that would be
    denied a second time is the same dead end the wording exists to avoid. The
    interactive `ask` never mentions the prefix: a human answering the prompt is
    the shorter route, and advertising a bypass beside it is the wrong nudge.

    Nothing here reaches the model. `reason` is the prompt's text and stops at
    the human — measured on Claude Code 2.1.220, an `ask` delivers it nowhere
    else — so a cause naming work for the model to do cannot be carried on an
    `ask` at all. That asymmetry is the argument behind `refuse()`: a cause the
    session can settle for itself denies instead, and a `deny` routes `reason`
    to the model on its own. The `additionalContext` field this used to pass for
    the push-overlap ask went when that ask became one of them."""
    if mode in NON_INTERACTIVE_MODES:
        routes = (f"Retrying as-is won't help — re-run it prefixed with "
                  f"`{OVERRIDE_VAR}=<reason>` if the loss is deliberate, or do "
                  f"it outside this session (e.g. in a terminal)."
                  if liftable else
                  "Retrying won't help — either do it outside this session "
                  "(e.g. run the command in a terminal), or re-run in an "
                  "interactive permission mode.")
        emit('deny', f"{reason} — denied because permission mode '{mode}' has "
                     f"no way to prompt for confirmation. {routes}")
        return
    emit('ask', f"{reason} — confirm before proceeding.")


def refuse(reason, routes, liftable=False):
    """Emit `deny` for a verdict that denies in every permission mode.

    `confirm()` denies only where the mode has no way to prompt, so its routes
    are about the session — do it in a terminal, or switch modes. These causes
    are facts the session can establish for itself, so they deny with a human
    sitting right there, and `routes` — the verdict's DENY_ROUTES entry — is the
    command that settles the fact instead. Asking would spend the one reviewer
    that doesn't scale on something the model can run.

    `liftable` names the break-glass, and only where it would actually be
    honored — the same rule `confirm()` follows, for the same reason: a hint on
    something that would be refused a second time is the dead end the wording
    exists to avoid. Unlike `confirm()`, this path names it on every mode: the
    prefix is the only route past a denial that no prompt can answer.

    No `additionalContext`. A denial delivers `reason` to the model already,
    which is the whole argument for denying here."""
    if liftable:
        routes += (f" Re-run it prefixed with `{OVERRIDE_VAR}=<reason>` if you "
                   f"mean to proceed anyway.")
    emit('deny', f"{reason} — {routes}")


# Shells whose `-c` string `body_verdicts` judges as a command of its own
# (Q297), and the long options before it that take a separate value. A body
# nested deeper than MAX_BODY_DEPTH is left unread, which defers.
SHELL_NAMES = {'sh', 'bash', 'dash', 'zsh', 'ksh', 'mksh', 'ash'}
SHELL_LONG_VALUE_OPTS = {'--rcfile', '--init-file'}
MAX_BODY_DEPTH = 4


def shell_c_body(seg):
    """(body, env, chdir) when a segment runs a shell on a `-c` string, else
    None. `body` is the string, or None when `-c` has nothing after it; `env`
    and `chdir` are what the prefix and the wrappers in front of the shell
    hand it, as `parse_invocation` reads them for git. The shell takes every
    option before its first operand, so `bash -c -e 'x'` runs `x`, and the
    operands after the body are its `$0` and arguments."""
    i, env = 0, {}
    while i < len(seg) and is_assignment(seg[i]):
        name, form, value = split_assignment(seg[i])
        if form != ASSIGN_SUBSCRIPT:
            env[name] = value if form == ASSIGN_PLAIN else None
        i += 1
    operands = []
    argv, chdir = peel_wrappers(seg[i:], operands)
    if not argv or argv[0].rsplit('/', 1)[-1] not in SHELL_NAMES:
        return None
    for t in operands:
        name, _, value = split_assignment(t, append_is_operator=False)
        env[name] = value
    j, c_mode = 1, False
    while j < len(argv):
        t = argv[j]
        if t in ('-', '--'):
            j += 1
            break
        if t.startswith('--'):
            j += 2 if t in SHELL_LONG_VALUE_OPTS else 1
            continue
        if len(t) < 2 or t[0] not in '-+':
            break
        j += 1
        for ch in t[1:]:
            if ch == 'c':
                c_mode = True
            elif ch in 'oO':
                j += 1                              # `-o pipefail`, `-O extglob`
    if not c_mode:
        return None
    return (argv[j] if j < len(argv) else None, env, chdir)


def body_verdicts(shell, seg_cwd, cwd, ctx, depth):
    """The protective verdicts in a shell's `-c` body (Q297), judged from the
    directory the shell starts in. The segment running the shell stands as
    `nongit` beside them, so a body's `allow` approves nothing: the shell can
    change the environment the classifier never reads. A body that will not
    lex, or one nested past MAX_BODY_DEPTH, adds nothing and defers."""
    body, env, chdir = shell
    verdicts = [('nongit', None, False)]
    if body is None or depth >= MAX_BODY_DEPTH:
        return verdicts
    for hop in chdir:
        if hop is None or not is_literal_path(hop):
            seg_cwd = None
            break
        seg_cwd = resolve_path(seg_cwd, hop)
    return verdicts + judged_body(body, env, seg_cwd, cwd, ctx, depth + 1)


def judged_body(body, env, seg_cwd, cwd, ctx, depth):
    """The `ask`/`ask-shared`/DENY_ROUTES verdicts in a body bash runs as a
    command of its own, judged from `seg_cwd`, none of them liftable, so a
    body never grants an allow."""
    text, _ = readable_text(body)
    masked, funsubs = mask_funsubs(text)
    try:
        tokens = tokenize(masked)
    except ValueError:
        return []
    tail = []
    segments = command_segments(tokens, tail)
    invs = [parse_invocation(s) for s, _, _ in segments]
    for inv in invs:
        if inv:
            inv['env'] = {**env, **inv['env']}
    inner = judge_segments(segments, tail, invs, seg_cwd, cwd, ctx, depth,
                           funsubs=funsubs)
    inner += substitution_verdicts(text, seg_cwd, cwd, ctx, depth)
    return protective(inner)


def protective(verdicts):
    """The asks and denies in `verdicts`, none of them liftable."""
    return [(v, r, False) for v, r, _ in verdicts
            if v in ('ask', 'ask-shared') or v in DENY_ROUTES]


# A substitution's stand-in while `substitution_cwds` places it. A command
# rarely holds the sentinel; one that does is left unplaced.
SUBST_MARK = '\x1e'
MARK_RE = re.compile(SUBST_MARK + r'(\d+)' + SUBST_MARK)
UNPLACED = object()


def substitution_verdicts(text, seg_cwd, cwd, ctx, depth):
    """The protective verdicts in every command substitution in `text`
    (Q383): `$(…)`, backticks and funsubs, quoted or not, and every unquoted
    process substitution, whose body bash runs as surely (Q420). A `$(…)`
    inside a `<(…)` belongs to that body and is judged when it is. A prefix
    assignment is not set until after the expansion, so a body starts with
    no `env`."""
    spans, funsubs, pspans = [], [], []
    found = zip(command_substitutions(text, spans=spans, funsubs=funsubs), spans, funsubs)
    procs = [(body, span, False)
             for body, span in zip(process_substitutions(text, spans=pspans), pspans)]
    found = sorted(procs + [f for f in found
                            if not any(s <= f[1][0] < e for _, (s, e), _ in procs)],
                   key=lambda f: f[1][0])
    if not found or depth >= MAX_BODY_DEPTH:
        return []
    bodies, spans, funsubs = zip(*found)
    verdicts = []
    for body, start in zip(bodies, substitution_cwds(text, spans, funsubs, seg_cwd)):
        if start is not UNPLACED:
            verdicts += judged_body(body, {}, start, cwd, ctx, depth + 1)
    return verdicts


def substitution_cwds(text, spans, funsubs, seg_cwd):
    """The cwd each substitution in `text` starts in, which is the one in
    force where it sits. Each is replaced by a numbered word so the token
    stream carries its position to `segment_cwds`. A `cd` inside a `$(…)` or
    backtick body runs in a subshell and moves nothing outside it, while a
    funsub's moves its caller. One the walk never reaches — a redirect
    target, or a string already holding the sentinel — is placed where the
    text starts (Q437). In the pass where a `cd` fails it is UNPLACED, and the
    first pass is its only verdict."""
    places = [UNPLACED if _cd_fails else seg_cwd] * len(spans)
    if SUBST_MARK in text:
        return places
    out, last = [], 0
    for k, (start, end) in enumerate(spans):
        # Left written out, so a `cd` to one is followed here as it is in the
        # command; its own body reads no branch, so it needs no place.
        if text.startswith('$(', start) and is_cd_substitution(text[start + 2:end - 1]):
            continue
        out += [text[last:start], f'{SUBST_MARK}{k}{SUBST_MARK}']
        last = end
    try:
        tokens = tokenize(''.join(out) + text[last:])
    except ValueError:
        return places
    tail = []
    segments = command_segments(tokens, tail)
    invs = [parse_invocation(s) for s, _, _ in segments]

    def held(seg):
        return [int(k) for t in seg for k in MARK_RE.findall(t)]

    # A segment's substitutions expand left to right, so each starts where
    # the funsubs before it in the segment left the shell (Q427).
    starts = {}

    def exit_cwd(seg, cwd):
        for k in held(seg):
            starts[k] = cwd
            if funsubs[k]:
                start, end = spans[k]
                cwd = list_exit(command_substitutions(text[start:end])[0], cwd, 0)
        return cwd

    for at, here in segment_cwds(
            segments, tail, invs, seg_cwd,
            lambda seg: any(funsubs[k] for k in held(seg)), exit_cwd):
        for k in held(segments[at][0]):
            places[k] = starts.get(k, here)
    return places


def failed_cd_verdicts(judge):
    """The protective verdicts `judge` gives with each `cd` that may fail
    failing, or none when the walk so far met no such `cd` (Q436).

    `main()` reads them only where the first pass gives no ask or deny, so a
    command is stopped if either outcome of the `cd` would stop it, and no
    verdict the first pass gives is lost to a guess about which one bash
    took."""
    global _cd_fails
    if not _cd_doubted:
        return []
    _cd_fails = True
    try:
        return protective(judge())
    finally:
        _cd_fails = False


def judge_segments(segments, tail, invs, seg_cwd, cwd, ctx, depth=0,
                   bound=frozenset(), funsubs=()):
    """[(verdict, reason, overridable)] for each segment, in source order.

    The working directory is a per-segment fact, not a per-command one: a
    literal `cd` moves it for everything after it, and a literal `git -C`
    moves it for one invocation. Reading it once answered about the tree the
    command had already left — a deny for an overlap belonging to the
    session's branch rather than the pushed one, and an allow for a `git -C`
    push that really did overlap. Where the target is one the hook can't
    resolve, `probe` goes false, the probes stand down, and a branch-sensitive
    verb asks. `cwd` is the tree the command is judged against.
    `bound` holds the assignments `bind_literal_vars` already substituted,
    and `funsubs` the bodies `mask_funsubs` numbered in `segments`."""
    verdicts = []
    for at, seg_cwd in segment_cwds(
            segments, tail, invs, seg_cwd,
            funsub_exit=funsub_exits(funsubs, depth)):
        (seg, writes, _), inv = segments[at], invs[at]
        if at in bound:
            verdicts.append(('benign', None, False))
            continue
        shell = shell_c_body(seg) if inv is None else None
        if shell:
            verdicts += body_verdicts(shell, seg_cwd, cwd, ctx, depth)
        elif inv is None:
            is_cd, dest = cd_destination(seg, seg_cwd)
            # A non-git segment rides along only if it's a pure read-only
            # filter (`git log | head`), a side-effect-free label/no-op
            # (`echo "---"`), or a `cd` that lands in the worktree the
            # command is already judged against. A segment that writes a
            # file, or anything else, is `nongit` so the command can't be
            # auto-approved.
            # `main()` already required at least one git/gh segment, so a
            # filter-/benign-only command (`head -5`, `echo hi`) defers
            # rather than allows.
            # The `cd` arm is the one that costs a probe, and it is what
            # made the break-glass unreachable behind the `cd` most sessions
            # lead with: `nongit` is outside the set `liftable` accepts, so
            # `cd . && OVERRIDE=… git reset --hard` re-emitted the
            # unprefixed denial minus its closing invitation. A `cd`
            # elsewhere stays `nongit` — the override must not lift a
            # verdict measured in a tree the command left.
            if writes:
                verdicts.append(('nongit', None, False))
            elif is_cd:
                verdicts.append(
                    ('benign' if same_worktree(cwd, dest, ctx['roots'])
                     else 'nongit', None, False))
            elif is_safe_read_filter(seg):
                verdicts.append(('filter', None, False))
            elif is_benign_segment(seg):
                verdicts.append(('benign', None, False))
            else:
                verdicts.append(('nongit', None, False))
        else:
            inv_cwd = invocation_cwd(seg_cwd, inv)
            # The session's own branch is no answer for a repository the hook
            # can't name, whether the invocation re-aims it or a `cd` ahead of
            # it did (Q347): None, which the branch-sensitive verbs ask on.
            head_cwd = inv_cwd or invocation_cwd(seg_cwd, inv, True)
            seg_branch = branch_in(head_cwd, ctx['branches']) if head_cwd else None
            ctx['seen'].add(seg_branch)
            verdict, reason = classify_segment(
                inv, seg_branch, ctx['policy'], inv_cwd or cwd,
                inv_cwd is not None, ctx['mode'], ctx['session_id'],
                ctx['transcript'])
            # An output redirect to a file is a write side-effect the
            # classifier can't see (`git log --format=… > f` writes
            # possibly-attacker-influenced content). Downgrade a would-be
            # allow to defer, but never weaken a protective `ask`.
            if writes and verdict == 'allow':
                verdict = 'defer'
            verdicts.append((verdict, reason,
                             is_overridable(inv, verdict, writes)))
    return verdicts


def main():
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return                                     # unparseable input -> defer
    if not isinstance(data, dict):
        return

    # PostToolUse only records; it never decides, and never emits.
    if data.get('hook_event_name') == 'PostToolUse':
        record_worktree_grant(data)
        record_branch_grants(data)
        return

    tool = data.get('tool_name') or ''
    tool_input = data.get('tool_input') or {}
    mode = data.get('permission_mode') or ''

    if tool == 'Bash':
        global _bash_command, _cd_doubted
        _cd_doubted = False
        cmd = _bash_command = tool_input.get('command') or ''
        if not cmd.strip():
            return
        # Drop heredoc bodies before lexing so their (data) contents aren't
        # parsed as command segments — a large heredoc would otherwise split
        # into foreign segments and defer an all-git chain (see strip_heredocs).
        cmd, partial = readable_text(cmd)    # an `allow` speaks for every line
        # The segments read each funsub as one word, so the cwd walk can
        # follow it. `hides_commands` is what `has_shell_substitution` would
        # say of the text with the funsubs written out.
        masked, funsubs = mask_funsubs(cmd)
        try:
            tokens = tokenize(masked)
        except ValueError:
            return                                 # unbalanced quotes -> defer
        hides_commands = bool(funsubs) or has_shell_substitution(tokens)
        tail = []
        segments, bound = bind_literal_vars(cmd, command_segments(tokens, tail), tail)
        invs = [parse_invocation(seg) for seg, _, _ in segments]
        cwd = data.get('cwd') or os.getcwd()
        seen = set()
        ctx = {'policy': push_policy(), 'mode': mode,
               'session_id': data.get('session_id') or '',
               'transcript': data.get('transcript_path') or '',
               'branches': {}, 'roots': {}, 'seen': seen}

        def judge_inner():
            return substitution_verdicts(cmd, cwd, cwd, ctx, 0)

        def judge_outer():
            return judge_segments(segments, tail, invs, cwd, cwd, ctx,
                                  bound=bound, funsubs=funsubs)

        inner = judge_inner()
        if_failed = failed_cd_verdicts(judge_inner)
        if not any(invs) and not inner and not if_failed \
                and not any(shell_c_body(seg) for seg, _, _ in segments):
            return                                 # no git/gh command -> defer
        note_branch_creations(data)
        verdicts = judge_outer() + inner
        if not protective(verdicts):
            verdicts += failed_cd_verdicts(judge_outer) + if_failed

        # A protective ask wins over everything (and becomes deny when no human
        # is present). A shared one — the cause is a protected branch — is
        # answered first, so no break-glass below can reach it. Otherwise the
        # command is auto-approved only when EVERY segment is recognized-safe —
        # a git/gh `allow`, a safe read filter, or a side-effect-free benign
        # label — so a non-git, writing, or unknown segment can't ride along.
        for verdict, reason, _ in verdicts:
            if verdict == 'ask-shared':
                confirm(reason, mode)
                return
        asks = [(reason, ovr, verdict)
                for verdict, reason, ovr in verdicts
                if verdict == 'ask' or verdict in DENY_ROUTES]
        if asks:
            # The break-glass lifts a local-loss ask, but only for a command
            # that is otherwise entirely recognized-safe: every other segment
            # allow/filter/benign, every ask liftable, and no hidden command
            # substitution. Anything less and a second command would ride the
            # override in, which is the gap the all-segments rule closes for
            # `allow` and has to close here identically.
            # Both DENY_ROUTES verdicts pass this exactly as the plain `ask`
            # does: `is_overridable` takes each of them — 'deny-unreachable'
            # through OVERRIDABLE_GIT, 'deny-rebase' keyed to `push` on its own
            # — so promoting a verdict to a denial leaves the break-glass
            # covering what it covered before.
            liftable = (all(ovr for _, ovr, _ in asks)
                        and all(v in ('allow', 'filter', 'benign', 'ask')
                                or v in DENY_ROUTES
                                for v, _, _ in verdicts)
                        and not hides_commands)
            override = override_reason(segments) if liftable else None
            if override:
                if partial:
                    return
                emit('allow', f"{asks[0][0]} — {OVERRIDE_VAR} is set "
                              f"({override}), so branch-guard allowed it.")
                return
            # A denial outranks a prompt when both are present: reporting the
            # ask instead would let a human approve the command the deny exists
            # to stop. Segment order picks between two of the same rank, as it
            # always has.
            reason, _, verdict = next(
                (a for a in asks if a[2] in DENY_ROUTES), asks[0])
            if verdict in DENY_ROUTES:
                refuse(reason, DENY_ROUTES[verdict], liftable)
                return
            confirm(reason, mode, liftable)
            return
        if all(verdict in ('allow', 'filter', 'benign') for verdict, _, _ in verdicts):
            # A hidden command substitution / process substitution / unrecognized
            # operator would run code the classifier never saw, so it can't ride
            # along into an auto-approve — defer (the protective `ask` above is
            # left untouched).
            if hides_commands or partial:
                return
            # Name the branch only where every git/gh segment agreed on one:
            # after a `cd` or a `-C` the segments can sit in different trees,
            # and naming the session's would be the same misreading the cwd
            # tracking above exists to remove.
            branch = seen.pop() if len(seen) == 1 else None
            emit('allow', (f"Safe git/gh operation on branch '{branch}' — auto-approved."
                           if branch else "Safe read-only git/gh operation — auto-approved."))
        return                                     # mixed / unknown -> defer

    if tool in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
        # NotebookEdit names the path `notebook_path`; the others use `file_path`.
        file_path = tool_input.get('notebook_path') or tool_input.get('file_path') or ''
        if not file_path:
            return
        # Resolve a relative file_path against the payload cwd (the session's
        # worktree), not the hook process's own cwd — Claude Code may launch the
        # hook from the parent/main checkout, so dirname() of a relative path
        # would land in the wrong repo and resolve the wrong branch.
        cwd = data.get('cwd') or os.getcwd()
        abs_path = file_path if os.path.isabs(file_path) else os.path.join(cwd, file_path)
        # The file's directory need not exist yet (a write into a new dir), and
        # `git -C` fails on a missing one before looking for a repo — so ask the
        # nearest existing ancestor, which is in the same repo (or in none).
        repo_dir = nearest_existing_dir(os.path.dirname(abs_path) or cwd)
        branch = current_branch(repo_dir)
        if branch is None:
            return
        if is_protected(branch):
            # A gitignored path holds no branch contents, so the decision would
            # be the same on `main` as on a feature branch and the prompt
            # carries no signal. Probed only here, where the answer can change
            # the outcome — a feature-branch edit still costs no subprocess.
            if path_is_ignored(repo_dir, abs_path):
                return
            # Read where the write lands: a link in the scratchpad can point
            # at a file in a real checkout.
            landing = nearest_existing_dir(os.path.dirname(os.path.realpath(abs_path)))
            if is_own_scratch_repo(landing, data.get('session_id') or '',
                                   data.get('transcript_path') or ''):
                return
            confirm(f"Targets protected branch '{branch}'", mode)
        return

    # Any other tool -> defer.


if __name__ == '__main__':
    stricter_reading(main)
