# Working in claude-bouncer

Five Claude Code guard plugins in one marketplace.
Each plugin under `plugins/<name>/` is self-contained and has its own `CLAUDE.md` covering its rules.
Read that one for plugin work.
This file covers what is true of the repo as a whole.
Releasing is one of those things: it moves the root manifest and the root README, so the runbook is `docs/development/release-process.md` and there is no per-plugin one.
The backlog is another — one store for all five, below.

## Never edit a vendored library copy

`lib/` holds the shared modules: `bouncer_parse.py`, the shell parser, `bouncer_grants.py`, the session-grant store, `bouncer_wrappers.py`, each command wrapper's option grammar, `bouncer_stdin.py`, which turns a script a shell reads from stdin into its `-c` form, `bouncer_session.py`, which decides what is in the running session's scratch, `bouncer_friction.py`, the transcript reader behind a friction report, and `bouncer_crash.py`, what a guard says when judging a command fails.
Every plugin carries a copy of each at `plugins/<name>/lib/`, written by `scripts/sync-lib.py`, which syncs every module named in its `MODULES` tuple.
Adding a module there is what makes it shared — a file dropped in `lib/` and not named is vendored nowhere.

Edit the root copy, then run `make sync`.
A vendored copy is overwritten without warning, so an edit made there is lost at the next sync, and until then the guards disagree about what a command means.
`make sync-check` is a CI gate and runs before the tests: a plugin suite passing against a stale copy is the failure it exists to catch.

The copies exist because Claude Code copies a plugin into `~/.claude/plugins/cache/<marketplace>/<plugin>/<version>/` at install time and a path climbing out of the plugin root does not resolve there.
Symlinks to a marketplace sibling are dereferenced for a git-hosted install but skipped for `--plugin-dir` and local-path installs, which is how this repo gets tested, so vendoring is the only form that behaves the same everywhere.

The Windows hook launcher, `run-python-hook.cmd`, is the one shared file `sync-lib.py` cannot write.
It has to sit beside the script it runs, and a `#` banner breaks its first line.
Edit all five copies together.
`make launcher-check` fails if they differ, if one loses its executable bit, or if one loses its LF pin.

## What belongs in the shared parser

A primitive belongs in `lib/` when the guards must agree on it.
Tokenizing a command is one.
Segmentation is not: foreground-guard needs to know which segment was backgrounded, exit-status-guard needs the operator that joined two commands, and prod-guard judges an unterminated heredoc that bash treats as data.
Forcing one answer onto another guard's question is how five copies of one lexer drifted apart in the first place.

Add to the shared surface only when a second guard needs the same behaviour.
Extend additively when a guard needs more: `strip_heredoc_bodies` grew an `unterminated` out-parameter that way, and the guards that do not pass one are unaffected.

`bouncer_grants.py` is the worked example of the split.
Three guards now keep session-scoped grants and they agree on the *mechanics* — a session-keyed file, a first-grant timestamp that never slides, an atomic replace, every error failing toward more prompts — and on nothing else.
What a grant *means* stays in each guard: prod-guard grants an exact target string, workspace-guard a decision shape, and the worktree grant a path prefix.
Migrating those semantics into `lib/` would produce an abstraction wrong for all three.

## When a guard fails while judging

Claude Code runs a command its hooks say nothing about, so an error in a guard is an approval unless the guard catches it.

- **prod-guard, workspace-guard and branch-guard deny** when judging a command they have a stake in raises an error.
  The reason gives the rewrite, and the override turns the deny into a prompt. prod-guard does this today, and Q547 is the other two.
- **exit-status-guard and foreground-guard stay silent.** What they miss costs time and not data.
- **Bad hook input, unreadable config and a guard that cannot start stay silent in all five.** No rewrite of the command fixes those.
  Damaged contents in a config file count as unreadable: skip what is wrong and read the rest.

## One backlog, five plugins

All work is tracked in [`docs/queue/`](docs/queue/README.md) — one file per item, priority in each item's `rank` key.
A plugin has no backlog of its own.

Two rules the store cannot enforce on its own:

- **Every item carries a label for the plugin whose tree the work lands in** — a guard's name, or `repo` for work on the repository.
  `make backlog ARGS='--label prod-guard'` is how the owner of one plugin finds their work in a store of five.
  An item whose fix lands in `lib/` also carries `lib`, beside the plugin label rather than instead of it, because that change reaches all five guards and the row is the only place that is visible before the diff exists.
- **Never hand-pick an ID or hand-type a `rank`.** Both are computed; see [`docs/development/maintaining-backlog.md`](docs/development/maintaining-backlog.md), which also records why the workspace-guard IDs kept their numbers and the others did not.

Invoke the `session-backlog` skill for any change to the store.

## Isolate a shell before it runs generated snippets

This covers any script that runs generated, mutated or minimized shell text in a real shell, including a throwaway in a session's scratchpad.
A minimizer deletes characters, so `# say "` becomes a running `say`, and the same deletion can leave a destructive command or a redirect to a real path.
Dropping a word from the vocabulary is not a fix, because deletions build other commands from what is left.

Give the shell a `PATH` naming only a directory of the few harmless commands the snippets need, and call everything else by absolute path.
`PATH` does not stop absolute paths, redirects or builtins, so also run it in an OS sandbox that denies network, writes outside a temp directory, and signals to other processes.
On macOS:

```bash
root=$(cd "$(mktemp -d)" && pwd -P)   # sandbox-exec matches resolved paths only
mkdir "$root/bin" "$root/work"
ln -s /bin/cat "$root/bin/"           # the allowed commands
profile='(version 1) (allow default)
(deny network*)
(deny signal) (allow signal (target same-sandbox))
(deny file-write*)
(allow file-write* (subpath (param "WORK")) (literal "/dev/null"))'
run() {
  (cd "$root/work" && ulimit -t 5 && /usr/bin/env -i PATH="$root/bin" HOME=/var/empty TMPDIR="$root/work" \
    /opt/homebrew/bin/timeout 5 /usr/bin/sandbox-exec -D WORK="$root/work" -p "$profile" \
    /opt/homebrew/bin/bash -c "$1")
}

# Stop unless the isolation holds.
run 'echo ok > in && cat in' || exit 1           # allowed: the harness works
run 'uname' && exit 1                            # not on the list: not found
run "echo x > '$root/outside'" && exit 1         # outside work/: denied
[ "$(run 'ulimit -Ht')" = 5 ] || exit 1          # the CPU limit reaches the snippet
```

`timeout` stops watching when the snippet's main shell exits, so a loop left in the background would run on.
The `ulimit` ends one that is busy after five seconds of CPU time, but not one that mostly sleeps.

The sandbox still lets a snippet read files and run a program by absolute path, so keep absolute paths to real programs out of the vocabulary.

## Checks

```
make check    # drift, launchers, version, path filters, action pins, install refs,
              # release-body math, gate parity, Markdown line breaks, backlog
              # lint, parser tests, all five suites
```

Run it before proposing a change is done.
A change under `lib/` reaches all five guards, so say which ones you re-ran.

**The pull request body is gated separately, and `make check` cannot see it.** `.github/workflows/release-note.yml` fails a body with no answered `## Release note` block -- for every author but Dependabot, which writes its own body and has no option to template one.
No local target reaches a surface that is not in the tree, so a green `make check` and a red pull request are consistent here -- and `gh pr create --body-file` bypasses the template that would have supplied the block, which is how an agent writes a body of any length.
Check it before you open:

```
python3 scripts/release-note.py < body.md
```

It exits 1 on `!! NO SECTION` and `!! UNANSWERED`, and echoes the note on 0.

CI does not run every job on every pull request.
`.github/workflows/tests.yml` classifies the diff in a `changes` job and each plugin's jobs skip when nothing under `plugins/<name>/` -- or under `lib/` -- changed.
**A skipped job is a path-skip, not a pass**, and the checks list cannot tell you which, so read the filters before reading a green run as coverage.
`make path-filter-check` is the recurrence guard: it fails when a plugin has no filter, when a filter omits its own directory or the shared anchor, or when a job is gated on the wrong plugin.
Everything runs unfiltered on push to `main`, which is what makes "tag a green one" in the release process mean what it says.

`make action-pin-check` is the second recurrence guard: every `uses:` under `.github/workflows/` must name a 40-character commit SHA with the version in a trailing comment.
A tag is a pointer its owner can move, so an unpinned action runs whatever it points at on the day.
Pinning alone only freezes that, which is why `.github/dependabot.yml` is the second half -- weekly, grouped into one pull request, and it rewrites the trailing comment alongside the SHA.
Neither half is worth much without the other: a pin nobody bumps is a dependency nobody looks at again.

`make install-ref-check` is the third: every install instruction in the root README and in `plugins/*/README.md` must name the marketplace in `.claude-plugin/marketplace.json`.
The five retired repositories are still served, so a stale badge, Desktop step or "latest release" link resolves and renders correctly while sending the reader to a marketplace that will never publish again -- a link checker passes on every one of them, which is why this compares against a file in the tree instead.
An `uninstall` or a `marketplace remove` is exempt: it names what the reader is getting rid of rather than where they are going.
The references the repository keeps on purpose are a table in the script, reconciled in both directions -- an exemption that matches nothing fails, and the pass line says how many are held back.
It does not read `plugins/*/docs/releases/`, which record what shipped at that version.

`make gate-parity-check` is the fourth: every prerequisite of `check:` must be run by a CI step that can fail the run, either as `make <target>` or as its own recipe.
A step or job carrying `if:` or `continue-on-error:` does not count, and neither does a job that needs one.
Adding a gate means adding it to both lists, and this fails until you do.
`plugin-tests` and `backlog-lint` are reached differently, one job per plugin and the root suite reading the recipe's flags, and the script checks each of those on its own terms.

`make md-reflow-check` is the fifth, and the one gate that needs Go.
Tracked Markdown is one sentence per source line, so a changed sentence is a one-line diff.
Never place the breaks by hand: run `make md-reflow`, which applies [mdreflow](https://github.com/jbeda/mdreflow) at the version pinned in `tools/go.mod`, then `make backlog-lint`, because a reflow can move a line that a backlog row cites.
Release bodies, `plugins/*/docs/releases/v*.md`, are excluded: GitHub renders every newline in a release body as a line break, so those stay one line per paragraph.
A line that keeps two sentences is usually mdreflow's doing and not a miss.
It does not break after punctuation inside `**bold.**` or a link, before a sentence opening in lowercase, or between two code spans that each hold a `$`, which it reads as one math span; hand-breaking one is undone by the next run.

Python 3.9 is the floor. exit-status-guard supports it and CI runs the shared parser against it, so 3.10+ syntax in `lib/` breaks that job and nothing else, which makes it easy to miss locally.

## Releases

One plugin at a time.
Each guard keeps its own version line, the tag names it (`workspace-guard/v1.10.1`, never a bare `vX.Y.Z`), and the version string lives in three places, gated by `make version-check`: the plugin's `plugin.json`, its entry in the root `marketplace.json`, and the version column of the root `README.md`.
A `lib/` change reaches five guards and releases none of them.

`/release` drives a cut end to end, over `scripts/release.py` (`status`, `bump`, `tag`).
The steps, the version levels, and the notes harvest are in `docs/development/release-process.md`.

## Links to the retired repositories

The plugins came from five separate repos, and 279 links still point at them: issue and pull-request permalinks, tag-pinned `blob` and `compare` paths, and Actions runs.
Those resolve where they are and must stay.
Only live instructions moved: `/plugin marketplace add`, `/plugin install`, and the "report it at" URL a guard prints in a denial.

Dated notes under `plugins/*/docs/releases/` keep the old instructions.
They record what shipped at that version.
