#!/usr/bin/env bash
#
# Pipe-tests for hooks/branch-guard.py, driven through hooks/run-python-hook.cmd
# the way hooks/hooks.json drives it. Spins up a throwaway git repo under tmp/,
# exercises each tool/branch combination, and asserts the emitted
# permissionDecision. Requires Python 3, jq, and git on PATH; on Windows it
# runs under Git Bash, which is the shell Claude Code's Bash tool uses there.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
# Every fixture goes through the launcher, named exactly as hooks/hooks.json
# names it, so the suite covers the path Claude Code actually takes. Invoking
# the .py directly leaves the launcher untested — and because Claude Code
# treats a failed PreToolUse hook as non-blocking, a broken launcher does not
# surface as an error, it surfaces as a guard that quietly enforces nothing.
# The launcher probes for a working Python 3 itself, so the harness doesn't.
LAUNCHER="$REPO_ROOT/hooks/run-python-hook.cmd"
HOOK_SCRIPT="branch-guard.py"

# Mode is load-bearing on macOS/Linux: hooks.json execs the launcher directly,
# so a checkout that dropped the bit fails every invocation with exit 126.
# Assert the mode *git records*, not the filesystem bit — that is the thing a
# fresh clone inherits, and it is checkable from any platform. `test -x` is not:
# Windows checks out under core.filemode=false and does not mark a .cmd
# executable, so it reports a problem that does not exist where mode matters.
if git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  launcher_mode="$(git -C "$REPO_ROOT" ls-files -s -- hooks/run-python-hook.cmd \
    | cut -d' ' -f1)"
  if [[ "$launcher_mode" != 100755 ]]; then
    printf 'hooks/run-python-hook.cmd is mode %s in git, must be 100755\n' \
      "${launcher_mode:-unset}" >&2
    exit 1
  fi
fi

# Claude Code reads hooks.json's `timeout` in *seconds* (default 600 for a
# command hook), so a millisecond-shaped value is a ceiling hours away rather
# than the backstop it looks like. The hook shells out to git, so a wedged repo
# is a real hang; run_git's own 5s cap bounds each probe, and this is the outer
# limit behind it. Assert a plausible seconds value — the unit is invisible in
# the file itself, which is what let 10000 sit there reading as 10s.
hook_timeout="$(jq -r '.hooks.PreToolUse[0].hooks[0].timeout' \
  "$REPO_ROOT/hooks/hooks.json")"
if [[ ! "$hook_timeout" =~ ^[0-9]+$ ]] || (( hook_timeout < 1 || hook_timeout > 600 )); then
  printf 'hooks/hooks.json timeout is %s; must be seconds, 1..600\n' \
    "${hook_timeout:-unset}" >&2
  exit 1
fi

# Claude Code hands the hook native paths, so the fixtures must too. Under Git
# Bash a path is `/d/a/repo/…`, which a native Python reads through ntpath —
# where a leading slash is drive-relative, so the path lands on the hook
# process's drive and the repo lookup silently misses. `cygpath -w` is a no-op
# off Windows because the case never matches an MSYS-only prefix there.
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) NATIVE_PATHS=yes ;;
  *)                    NATIVE_PATHS=no  ;;
esac

# nat PATH -> PATH in the platform's native form (identity off Windows, and for
# a relative path, which needs no conversion on either).
nat() {
  if [[ "$NATIVE_PATHS" == yes && "$1" == /* ]]; then
    cygpath -w "$1"
  else
    printf '%s' "$1"
  fi
}

# Each run gets its own throwaway repo under tmp/ so concurrent or back-to-back
# invocations never share (and clobber) a working dir. The EXIT trap removes
# only this run's dir — no blanket `rm -rf tmp` that would nuke a sibling run.
mkdir -p "$REPO_ROOT/tmp"
WORK="$(mktemp -d "$REPO_ROOT/tmp/test-repo.XXXXXX")"
# One fixture (5f) needs a directory that is inside NO repo, which nothing under
# tmp/ can be — this checkout is itself a repo. The platform temp dir is the
# only such place the suite can reach, so it lives outside tmp/ deliberately;
# the case that uses it asserts the not-a-repo precondition rather than assuming
# it.
OUTSIDE="$(mktemp -d "${TMPDIR:-/tmp}/branch-guard-outside.XXXXXX")"

# Keep tests hermetic regardless of the caller's shell.
unset BRANCH_GUARD_PUSH_POLICY

pass=0
fail=0

cleanup() {
  rm -rf "$WORK" ${OUTSIDE:+"$OUTSIDE"} ${SCRATCH_PROJ:+"$SCRATCH_PROJ"} \
    ${SHORT:+"$SHORT-own" "$SHORT-peer"}
}
trap cleanup EXIT INT TERM

setup_repo() {
  rm -rf "$WORK"
  mkdir -p "$WORK"
  git -C "$WORK" init -q -b main
  git -C "$WORK" config user.name "Test"
  git -C "$WORK" config user.email "test@example.com"
  printf 'hello\n' > "$WORK/file.txt"
  # A gitignored scratch dir, plus a file that matches an ignore rule yet is
  # tracked anyway (`add -f`) — the case that separates "ignored" from "has no
  # branch contents". See section 5d.
  printf 'tmp/\nforced.txt\n' > "$WORK/.gitignore"
  mkdir -p "$WORK/tmp"
  printf 'tracked anyway\n' > "$WORK/forced.txt"
  git -C "$WORK" add -A
  git -C "$WORK" add -f forced.txt
  git -C "$WORK" commit -q -m "init"
  git -C "$WORK" branch claude/x
}

# decision_for PAYLOAD CWD [NAME=value ...] -> echoes the permissionDecision, or
# "none". Trailing args go into the hook's environment. They are passed to `env`
# quoted (`"$@"`), so a value may contain a glob (`release/*`) without the shell
# expanding it against the working directory.
decision_for() {
  local payload="$1" cwd="$2" out
  shift 2
  out="$( cd "$cwd" && printf '%s' "$payload" | env "$@" "$LAUNCHER" "$HOOK_SCRIPT" )"
  if [[ -z "$out" ]]; then
    printf 'none'
  else
    printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecision'
  fi
}

# reason_for PAYLOAD CWD [NAME=value ...] -> echoes the permissionDecisionReason,
# or "".
reason_for() {
  local payload="$1" cwd="$2" out
  shift 2
  out="$( cd "$cwd" && printf '%s' "$payload" | env "$@" "$LAUNCHER" "$HOOK_SCRIPT" )"
  if [[ -n "$out" ]]; then
    printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecisionReason'
  fi
}

check() {
  local name="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    printf 'ok   - %s (%s)\n' "$name" "$actual"
    pass=$((pass + 1))
  else
    printf 'FAIL - %s: expected %s, got %s\n' "$name" "$expected" "$actual"
    fail=$((fail + 1))
  fi
}

# check_text NAME has|lacks NEEDLE TEXT -> assert a substring is present/absent.
check_text() {
  local name="$1" mode="$2" needle="$3" text="$4" found=no
  [[ "$text" == *"$needle"* ]] && found=yes
  if [[ ( "$mode" == has && "$found" == yes ) || ( "$mode" == lacks && "$found" == no ) ]]; then
    printf 'ok   - %s\n' "$name"
    pass=$((pass + 1))
  else
    printf 'FAIL - %s: expected reason to %s %q, got: %s\n' "$name" "$mode" "$needle" "$text"
    fail=$((fail + 1))
  fi
}

# check_prefix NAME PREFIX TEXT -> assert TEXT begins with PREFIX. Position is
# the whole assertion here, so check_text cannot stand in for it: the deny
# wording this replaced also contained "branch-guard", just not at the front,
# where the cross-guard friction report's anchored pattern needs it.
check_prefix() {
  local name="$1" prefix="$2" text="$3"
  if [[ "$text" == "$prefix"* ]]; then
    printf 'ok   - %s\n' "$name"
    pass=$((pass + 1))
  else
    printf 'FAIL - %s: expected reason to start with %q, got: %s\n' "$name" "$prefix" "$text"
    fail=$((fail + 1))
  fi
}

# edit_payload TOOL KEY PATH [CWD] [MODE] -> an edit-tool payload as JSON. PATH
# and CWD arrive in native form and jq json-encodes them, so a Windows path's
# backslashes survive the trip instead of reading as JSON escapes.
edit_payload() {
  jq -nc --arg tool "$1" --arg key "$2" --arg path "$(nat "$3")" \
         --arg cwd "$(nat "${4:-}")" --arg mode "${5:-}" '
    {tool_name: $tool, tool_input: {($key): $path}}
    + (if $cwd == "" then {} else {cwd: $cwd} end)
    + (if $mode == "" then {} else {permission_mode: $mode} end)'
}

# bash_payload COMMAND -> a Bash payload with COMMAND json-encoded (it may
# contain newlines, quotes, or a native path).
bash_payload() {
  jq -nc --arg cmd "$1" '{tool_name: "Bash", tool_input: {command: $cmd}}'
}

setup_repo

# 0. The launcher's own error path, which nothing else covers. A missing script
#    must fail loudly: the harness reads silence as a legitimate defer, so a
#    launcher that dies quietly looks exactly like a guard that chose not to
#    act — the same silent non-enforcement the launcher exists to prevent.
launcher_err="$(printf '' | "$LAUNCHER" definitely-not-a-real-script.py 2>&1)" \
  && launcher_rc=0 || launcher_rc=$?
check "launcher rejects a missing script -> exit 1" 1 "$launcher_rc"
check_text "launcher says why it failed" has "script not found" "$launcher_err"

#    The launcher-coverage claim, asserted directly. Every fixture reaches the
#    hook through `decision_for`/`reason_for`, and both invoke "$LAUNCHER" --
#    but that is a convention, and a convention is what a new fixture breaks.
#    A case count never checked this: a fixture running the interpreter itself
#    would increment the count, pass, and quietly leave the launcher covered by
#    one case instead of all of them. So check the property, not a proxy for it.
bypasses="$(grep -nE '(^|[^-A-Za-z_])(python3?)([^-A-Za-z_]|$).*branch-guard\.py' \
  "$SCRIPT_DIR/run.sh" || true)"
check "no fixture invokes the hook outside the launcher" "" "$bypasses"
check "both hook helpers go through the launcher" 2 \
  "$(grep -c '"\$LAUNCHER" "\$HOOK_SCRIPT"' "$SCRIPT_DIR/run.sh")"

#    Which half of the polyglot answered is itself a coverage claim, so pin it.
#    Git Bash hands a .cmd to the Windows command processor, so the batch branch
#    runs there (`%~dp0`, backslashes) and the POSIX tail runs everywhere else
#    (`pwd`, forward slashes) — which is the only reason CI covers both. If that
#    ever flips, the cmd.exe half loses its sole coverage without a single
#    fixture going red, so catch it here instead.
if [[ "$NATIVE_PATHS" == yes ]]; then
  check_text "launcher answers from its cmd.exe half" has '\hooks\' "$launcher_err"
else
  check_text "launcher answers from its POSIX half" has '/hooks/' "$launcher_err"
fi

# 1. git commit on a non-protected branch -> allow
git -C "$WORK" checkout -q claude/x
check "commit on claude/x -> allow" allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}' "$WORK")"

# 2. git commit on main -> ask
git -C "$WORK" checkout -q main
check "commit on main -> ask" ask \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}' "$WORK")"

# A commit behind a reserved word bash takes with no `;` in front (Q470),
# or behind `coproc`, which runs it (Q553).
while IFS= read -r row; do
  check "[no-separator] ${row%% => *} -> ${row##* => }" "${row##* => }" \
    "$(decision_for "$(bash_payload "${row%% => *}")" "$WORK")"
done <<'ROWS'
for i do git commit -m x; done => ask
! for i do git commit -m x; done => ask
f() { for i do git commit -m x; done; }; f a => ask
bash -c 'for i do git commit -m x; done' x a => ask
if [[ a ]] then git commit -m x; fi => ask
while [[ a && b ]] do git commit -m x; break; done => ask
if a; then [[ b ]] else git commit -m x; fi => ask
if a; then b; elif [[ c ]] then git commit -m x; fi => ask
for i do bash <<< 'git commit -m x'; done => ask
coproc git commit -m x => ask
coproc N { git commit -m x; } => ask
coproc N for i do git commit -m x; done => ask
bash -c 'coproc git commit -m x' => ask
echo coproc git commit -m x => none
coproc git log <(touch PWNED) => none
coproc true; git log <> f => none
echo for i do git commit -m x => none
echo ]] then git commit -m x => none
echo $(true) for i do git commit -m x => none
[ a ]] then git commit -m x => none
echo '[[ a ]] then git commit -m x' => none
ROWS

# 3. read-only git auto-approves; non-git defers.
check "git status -> allow" allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git status"}}' "$WORK")"
check "ls -> none" none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"ls -la"}}' "$WORK")"

# 3b. all-git chain containing a commit on a feature branch -> allow
git -C "$WORK" checkout -q claude/x
check "add && commit on claude/x -> allow" allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git add -A && git commit -m x"}}' "$WORK")"

# 3c. commit chained with a NON-git command on a feature branch -> defer
#     (the bug the python port fixes: the trailing command must not ride along
#     into an auto-approve).
check "commit && rm on claude/x -> none" none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m x && rm -rf foo"}}' "$WORK")"

# 3d. same mixed chain on main -> ask (commit targets a protected branch)
git -C "$WORK" checkout -q main
check "commit && rm on main -> ask" ask \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m x && rm -rf foo"}}' "$WORK")"

# 3d2. A `)` glued to the operator after it (`);`, `)&&`, `))`) lexes as one
#      token, which matched no separator, so the commit merged into the segment
#      before it and lost its ask (Q268). bash 5.3.15 runs the commit in each.
#      `echo a;` is the control that always split.
for pre in 'echo a; ' 'x=$(true); ' 'cat <(true); ' 'x=$(cat <(echo a)); ' \
           '(true); ' '(true)&& ' '(true)|| ' '(true)| ' '(true)& ' '((1)); '; do
  check "[glued] ${pre}commit on main -> ask" ask \
    "$(decision_for "$(bash_payload "${pre}git commit -m x")" "$WORK")"
done
#      The split reaches the allow side the same way: the glued spelling now
#      matches the spaced one. A run holding a redirect stays whole and defers.
check "[glued] (git status) && git log -> allow" allow \
  "$(decision_for "$(bash_payload '(git status) && git log')" "$WORK")"
check "[glued] (git status)&& git log -> allow" allow \
  "$(decision_for "$(bash_payload '(git status)&& git log')" "$WORK")"
check "[glued] git status <>f -> none" none \
  "$(decision_for "$(bash_payload 'git status <>f')" "$WORK")"

# 3d3. `|&` is a pipe that also carries stderr, and bash runs the command on
#      its right; it was missing from SEPARATORS, so that command was never
#      classified (Q278). bash 5.3.15 runs the commit spaced, glued, and after
#      a `)`. The allow side moves with it, to match `git status | cat`.
for c in 'echo a |& git commit -m x' 'echo a|&git commit -m x' \
         '(true)|& git commit -m x'; do
  check "[|&] $c on main -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$WORK")"
done
check "[|&] git status |& cat -> allow" allow \
  "$(decision_for "$(bash_payload 'git status |& cat')" "$WORK")"
check "[|&] git status|&git log -> allow" allow \
  "$(decision_for "$(bash_payload 'git status|&git log')" "$WORK")"
check "[|&] git log |& head -> allow" allow \
  "$(decision_for "$(bash_payload 'git log |& head')" "$WORK")"

# 3e. env-prefixed / global-flag commit still detected on main -> ask
#     The path is single-quoted because that is how a real command names a
#     native Windows path: the hook lexes with shlex, which eats an unquoted
#     backslash exactly as bash does. A no-op on a POSIX path.
check "env-prefixed commit on main -> ask" ask \
  "$(decision_for "$(bash_payload "GIT_AUTHOR_NAME=x git -C '$(nat "$WORK")' commit -m y")" "$WORK")"

# 3f. `git log` is read-only (the `commit` substring is not a commit invocation).
check "git log --grep=commit -> allow" allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log --grep=commit"}}' "$WORK")"

# 4. edit of a file whose repo is on main -> ask
git -C "$WORK" checkout -q main
check "edit on main -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path "$WORK/file.txt")" "$REPO_ROOT")"

# 5. edit of a file whose repo is on a non-protected branch -> no decision
git -C "$WORK" checkout -q claude/x
check "write on claude/x -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/file.txt")" "$REPO_ROOT")"

# 5b. NotebookEdit (path comes in as `notebook_path`) is guarded like the other
#     edit tools: ask on main, defer on a feature branch.
git -C "$WORK" checkout -q main
check "notebook edit on main -> ask" ask \
  "$(decision_for "$(edit_payload NotebookEdit notebook_path "$WORK/file.txt")" "$REPO_ROOT")"
git -C "$WORK" checkout -q claude/x
check "notebook edit on claude/x -> none" none \
  "$(decision_for "$(edit_payload NotebookEdit notebook_path "$WORK/file.txt")" "$REPO_ROOT")"

# 5c. Nested worktree: a RELATIVE file_path resolves against the payload `cwd`
#     (the session's worktree), not the hook process's own cwd. Here the process
#     runs from the main checkout (on `main`) while the payload cwd points at a
#     worktree on the feature branch — the edit must NOT falsely flag `main`.
git -C "$WORK" checkout -q main
WT="$WORK/.claude/worktrees/wt"
git -C "$WORK" worktree add -q "$WT" claude/x
check "edit rel path honors payload cwd (worktree on claude/x) -> none" none \
  "$(decision_for "$(edit_payload Edit file_path file.txt "$WT")" "$WORK")"
# And the converse still catches main when the payload cwd is the main checkout.
check "edit rel path honors payload cwd (main checkout) -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path file.txt "$WORK")" "$REPO_ROOT")"
git -C "$WORK" worktree remove -f "$WT"

# 5d. A gitignored path holds no branch contents, so editing one on a protected
#     branch is the same operation it would be on a feature branch — no prompt.
#     The tracked-but-ignored file is the security half of this: `git add -f`
#     puts it in the index, its edits DO land on the branch, and `check-ignore`
#     reports it as not-ignored precisely because it consults the index. That
#     is what makes one probe sufficient, so pin it — a `--no-index` here would
#     read the pattern alone and silently drop the guard on a tracked file.
git -C "$WORK" checkout -q main
check "edit gitignored path on main -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/tmp/scratch.json")" "$REPO_ROOT")"
check "edit tracked-but-ignored path on main -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path "$WORK/forced.txt")" "$REPO_ROOT")"
#     The ignored path is also reached via a relative file_path + payload cwd,
#     so the skip resolves the same path the branch check does.
check "edit gitignored rel path on main -> none" none \
  "$(decision_for "$(edit_payload Write file_path tmp/scratch.json "$WORK")" "$REPO_ROOT")"
#     And it is a skip, not a blanket exemption: a non-ignored sibling in the
#     same directory still asks.
check "edit non-ignored path on main -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path "$WORK/file.txt")" "$REPO_ROOT")"
#     The skip must not fire where no human could answer it either way — an
#     ignored path defers rather than denying under a non-interactive mode.
check "[dontAsk] edit gitignored path on main -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/tmp/scratch.json" "" dontAsk)" "$REPO_ROOT")"

# 5e. The probe must answer about the file the write LANDS on. A symlink inside
#     an ignored dir is itself ignored, but its target need not be — so probing
#     the link as given exempted an edit that really did change branch contents.
#     Git Bash's `ln -s` copies the file unless Windows permits a real link, so
#     assert against what the fixture actually is rather than the platform: with
#     a copy there is no target to follow and the ignored-dir exemption holds.
printf 'scratch\n' > "$WORK/tmp/scratch.json"
ln -s ../file.txt "$WORK/tmp/to-tracked.txt" 2>/dev/null || true
ln -s ./scratch.json "$WORK/tmp/to-ignored.json" 2>/dev/null || true
if [[ -L "$WORK/tmp/to-tracked.txt" ]]; then
  check "edit symlink in ignored dir -> tracked file on main -> ask" ask \
    "$(decision_for "$(edit_payload Edit file_path "$WORK/tmp/to-tracked.txt")" "$REPO_ROOT")"
else
  check "edit copy in ignored dir (no symlink support) on main -> none" none \
    "$(decision_for "$(edit_payload Edit file_path "$WORK/tmp/to-tracked.txt")" "$REPO_ROOT")"
fi
#     A link to a genuinely ignored file stays exempt, so the feature survives —
#     and a copy of one is ignored too, which is why this expectation doesn't
#     move with symlink support.
check "edit symlink in ignored dir -> ignored file on main -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/tmp/to-ignored.json")" "$REPO_ROOT")"

# 5f. An edit names where the file WILL be, and that directory need not exist —
#     agents create files in new directories constantly. `git -C` fails on a
#     missing directory before it ever looks for a repo, so the branch read as
#     unresolvable and the write went unguarded on `main`, silently. The two
#     axes cross here: the branch (protected vs feature) and whether the
#     not-yet-existing path is ignored, since neither alone pins the outcome.
check "edit new file in a new dir on main -> ask" ask \
  "$(decision_for "$(edit_payload Write file_path "$WORK/newdir/f.py")" "$REPO_ROOT")"
check "edit new file in deeply nested new dirs on main -> ask" ask \
  "$(decision_for "$(edit_payload Write file_path "$WORK/a/b/c/f.py")" "$REPO_ROOT")"
#     The #58 gitignored skip still applies once the branch resolves: a new dir
#     under an ignored one holds no branch contents either.
check "edit new file in a new dir under a gitignored dir on main -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/tmp/newdir/f.py")" "$REPO_ROOT")"
#     Walking up only ever reaches an ancestor of the file, so a path in no repo
#     still resolves to no branch — the fail-safe half. Assert the precondition
#     rather than trusting it: if the system temp dir were itself inside a repo,
#     the case below would pass for the wrong reason.
outside_is_repo=no
git -C "$OUTSIDE" rev-parse --is-inside-work-tree >/dev/null 2>&1 && outside_is_repo=yes
check "system temp dir sits in no repo (precondition)" no "$outside_is_repo"
check "edit new file in a new dir outside any repo -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$OUTSIDE/newdir/f.py")" "$REPO_ROOT")"

git -C "$WORK" checkout -q claude/x
#     And the feature-branch control: the walk resolves a branch there too, it
#     just isn't one worth prompting about.
check "edit new file in a new dir on claude/x -> none" none \
  "$(decision_for "$(edit_payload Write file_path "$WORK/newdir/f.py")" "$REPO_ROOT")"

# 6. unknown tool / missing file_path -> no decision
check "unknown tool -> none" none \
  "$(decision_for '{"tool_name":"Read","tool_input":{"file_path":"/etc/hosts"}}' "$REPO_ROOT")"
check "edit missing file_path -> none" none \
  "$(decision_for '{"tool_name":"Edit","tool_input":{}}' "$REPO_ROOT")"
check "notebook edit missing notebook_path -> none" none \
  "$(decision_for '{"tool_name":"NotebookEdit","tool_input":{}}' "$REPO_ROOT")"

# ---------------------------------------------------------------------------
# Push guard. Run from the worktree on the feature branch unless noted.
git -C "$WORK" checkout -q claude/x

# JSON payload helpers.
push()      { printf '{"tool_name":"Bash","tool_input":{"command":"%s"}}' "$1"; }
push_mode() { printf '{"tool_name":"Bash","tool_input":{"command":"%s"},"permission_mode":"%s"}' "$1" "$2"; }

PROT='BRANCH_GUARD_PUSH_POLICY=protected'
OFF='BRANCH_GUARD_PUSH_POLICY=off'

# 7. strict is the default: auto-approve a push of the worktree's own branch
#    (including force pushes); ask for anything else.
check "[default=strict] bare push -> allow" allow \
  "$(decision_for "$(push 'git push')" "$WORK")"
check "[default=strict] push origin HEAD -> allow" allow \
  "$(decision_for "$(push 'git push origin HEAD')" "$WORK")"
check "[default=strict] push origin claude/x -> allow" allow \
  "$(decision_for "$(push 'git push origin claude/x')" "$WORK")"
check "[default=strict] force-push worktree branch -> allow" allow \
  "$(decision_for "$(push 'git push --force origin claude/x')" "$WORK")"
check "[default=strict] force-push (-f) bare -> allow" allow \
  "$(decision_for "$(push 'git push -f')" "$WORK")"
check "[default=strict] commit && push (worktree) -> allow" allow \
  "$(decision_for "$(push 'git commit -m x && git push')" "$WORK")"
check "[default=strict] push origin main -> ask" ask \
  "$(decision_for "$(push 'git push origin main')" "$WORK")"
check "[default=strict] push origin feature-y -> ask" ask \
  "$(decision_for "$(push 'git push origin feature-y')" "$WORK")"
check "[default=strict] push origin HEAD:other -> ask" ask \
  "$(decision_for "$(push 'git push origin HEAD:other')" "$WORK")"
check "[default=strict] force-push to main -> ask" ask \
  "$(decision_for "$(push 'git push -f origin main')" "$WORK")"
check "[default=strict] push --all -> ask" ask \
  "$(decision_for "$(push 'git push --all origin')" "$WORK")"
check "[default=strict] push && rm (worktree) -> none" none \
  "$(decision_for "$(push 'git push && rm -rf foo')" "$WORK")"

# 7a. Publishing a tag is not a push of the worktree branch, however it's
#     spelled. A bare name already asked; a fully-qualified ref used to sail
#     past every branch check into the auto-approve, because a non-`refs/heads/`
#     ref read as "no branch involved".
check "[default=strict] push origin v1.3.0 (bare tag name) -> ask" ask \
  "$(decision_for "$(push 'git push origin v1.3.0')" "$WORK")"
check "[default=strict] push origin refs/tags/v1.3.0 -> ask" ask \
  "$(decision_for "$(push 'git push origin refs/tags/v1.3.0')" "$WORK")"
check "[default=strict] push --tags -> ask" ask \
  "$(decision_for "$(push 'git push --tags')" "$WORK")"
check "[default=strict] push --tags origin -> ask" ask \
  "$(decision_for "$(push 'git push --tags origin')" "$WORK")"
check "[default=strict] delete a tag ref -> ask" ask \
  "$(decision_for "$(push 'git push origin --delete refs/tags/v1.3.0')" "$WORK")"
check_text "[default=strict] tag-ref reason names it a non-branch ref" has \
  "a tag or other non-branch ref" \
  "$(reason_for "$(push 'git push origin refs/tags/v1.3.0')" "$WORK")"
# A fully-qualified BRANCH ref is still the worktree branch -> unchanged.
check "[default=strict] push origin refs/heads/claude/x -> allow" allow \
  "$(decision_for "$(push 'git push origin refs/heads/claude/x')" "$WORK")"
# --follow-tags pushes only tags reachable from the branch already being pushed,
# and push.followTags does the same from config where the hook can't see it, so
# it stays auto-approved. Pinned so the gap is a decision, not a drift.
check "[default=strict] push --follow-tags -> allow" allow \
  "$(decision_for "$(push 'git push --follow-tags')" "$WORK")"

# 7b. A rebase-and-force-push flow rewrites one branch from another, so the
#     destination is never the worktree branch and every spelling of it asked.
#     `--force-with-lease=<dst>` makes git abort unless the remote is still at
#     the commit the command named, so the push cannot clobber work the session
#     hasn't seen — the same "git already enforces it" argument the non-force
#     `git branch` spellings rest on. The lease must NAME the destination, so a
#     cross-name push states its target twice.
check "[default=strict] leased rewrite of another branch -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=other:abc123 origin claude/x:other')" "$WORK")"
check "[default=strict] leased rewrite, lease without a sha -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=other origin claude/x:other')" "$WORK")"
check "[default=strict] leased rewrite from HEAD -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=other origin HEAD:other')" "$WORK")"
check "[default=strict] leased rewrite, fully-qualified dst -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=refs/heads/other origin HEAD:refs/heads/other')" "$WORK")"
# The cells that must stay closed, crossed against each question a lease does
# NOT answer. Recoverability and sharedness are independent, and git enforces
# only the first: `is_protected` runs before the strict block, so no lease can
# reach past it onto a protected destination.
check "[default=strict] cross-name push without a lease -> ask" ask \
  "$(decision_for "$(push 'git push origin claude/x:other')" "$WORK")"
check "[default=strict] bare --force-with-lease names no dst -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease origin claude/x:other')" "$WORK")"
check "[default=strict] lease names a different branch -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=elsewhere origin claude/x:other')" "$WORK")"
check "[default=strict] leased rewrite of main -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=main origin claude/x:main')" "$WORK")"
# The source may be the worktree branch or the destination's own name — the
# second spells the target three times, which states intent at least as clearly
# as the `HEAD:other` above. A third branch as the source is neither, so the
# command says nothing about having seen what it sends, and it keeps asking.
check "[default=strict] leased rewrite from the destination itself -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=other origin other:other')" "$WORK")"
check "[default=strict] leased rewrite, one-sided refspec -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=other:abc123 origin other')" "$WORK")"
check "[default=strict] leased rewrite from the dst, qualified -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=refs/heads/other origin other:refs/heads/other')" "$WORK")"
check "[default=strict] leased push of a foreign source -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=other origin feature-y:other')" "$WORK")"
# A protected branch is only protected as a destination, so `main` as the source
# reaches the source ask rather than the `ask-shared` above it.
check "[default=strict] leased push sourced from main -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=other origin main:other')" "$WORK")"
# A lease bounds what the remote is when the ref goes, not whether removing it
# is in bounds — so both deletion spellings keep asking.
check "[default=strict] leased --delete -> ask" ask \
  "$(decision_for "$(push 'git push --delete --force-with-lease=other origin other')" "$WORK")"
check "[default=strict] leased delete via empty source -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=other origin :other')" "$WORK")"
# git lets a later --no-force-with-lease cancel every earlier lease, so the
# guard has to as well or the flag would allow a push git then refuses to fence.
check "[default=strict] --no-force-with-lease cancels the lease -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=other --no-force-with-lease origin HEAD:other')" "$WORK")"
# A lease naming a non-branch ref names no destination branch (section 7a).
check "[default=strict] lease on a tag ref -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=refs/tags/v1 origin HEAD:refs/tags/v1')" "$WORK")"
# The relaxation earns the most where the ask it replaces cannot be answered at
# all — so pin both halves under a mode that denies.
check "[dontAsk] leased rewrite of another branch -> allow" allow \
  "$(decision_for "$(push_mode 'git push --force-with-lease=other origin HEAD:other' 'dontAsk')" "$WORK")"
check "[dontAsk] leased rewrite from the destination itself -> allow" allow \
  "$(decision_for "$(push_mode 'git push --force-with-lease=other origin other:other' 'dontAsk')" "$WORK")"
check "[dontAsk] cross-name push without a lease -> deny" deny \
  "$(decision_for "$(push_mode 'git push origin HEAD:other' 'dontAsk')" "$WORK")"
# `protected` never auto-approves, so the lease must not leak a push into it.
check "[protected] leased rewrite of another branch -> none" none \
  "$(decision_for "$(push 'git push --force-with-lease=other origin HEAD:other')" "$WORK" "$PROT")"
check "[protected] leased rewrite from the destination itself -> none" none \
  "$(decision_for "$(push 'git push --force-with-lease=other origin other:other')" "$WORK" "$PROT")"

# 7c. A queue-id claim in its create-only form cannot overwrite a claim: the
#     remote refuses it when the ref exists. Every spelling that can overwrite
#     keeps the ask, and each was driven against a real remote on git 2.55 —
#     `+`, `--force`, `-f` and `-uf` each overwrote an existing claim through
#     the same lease, and git applies the FIRST lease naming a ref.
Q42='refs/queue-ids/Q42'
check "[queue-id] create-only claim -> allow" allow \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] create-only claim from HEAD -> allow" allow \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin HEAD:$Q42")" "$WORK")"
check "[queue-id] claim beside the worktree branch -> allow" allow \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin HEAD abc123:$Q42")" "$WORK")"
check "[queue-id] no lease -> ask" ask \
  "$(decision_for "$(push "git push origin abc123:$Q42")" "$WORK")"
check "[queue-id] lease expecting a commit -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42:def456 origin abc123:$Q42")" "$WORK")"
check "[queue-id] lease with no expectation -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42 origin abc123:$Q42")" "$WORK")"
check "[queue-id] bare lease -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease origin abc123:$Q42")" "$WORK")"
check "[queue-id] + refspec -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin +abc123:$Q42")" "$WORK")"
check "[queue-id] --force -> ask" ask \
  "$(decision_for "$(push "git push --force --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] -f -> ask" ask \
  "$(decision_for "$(push "git push -f --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] bundled -uf -> ask" ask \
  "$(decision_for "$(push "git push -uf --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] lease names another claim -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=refs/queue-ids/Q43: origin abc123:$Q42")" "$WORK")"
check "[queue-id] a commit lease first, create-only second -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42:def456 --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] lease cleared by --no-force-with-lease -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: --no-force-with-lease origin abc123:$Q42")" "$WORK")"
check "[queue-id] short lease spelling -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=queue-ids/Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] deletion -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin :$Q42")" "$WORK")"
check "[queue-id] abbreviated lease ahead of the create-only one -> ask" ask \
  "$(decision_for "$(push "git push --force-w=$Q42:abc123 --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
#     git writes `--force-with=` out as `--force-with-lease=`, and so does the
#     hook since Q285, so this is the create-only claim spelled short.
check "[queue-id] abbreviated create-only lease alone -> allow" allow \
  "$(decision_for "$(push "git push --force-with=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] --force-if-includes beside it -> ask" ask \
  "$(decision_for "$(push "git push --force-if-includes --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] exact readable option beside it -> allow" allow \
  "$(decision_for "$(push "git push --quiet --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK")"
check "[queue-id] --delete -> ask" ask \
  "$(decision_for "$(push "git push --delete --force-with-lease=$Q42: origin $Q42")" "$WORK")"
check "[queue-id] not a Q-ID -> ask" ask \
  "$(decision_for "$(push "git push --force-with-lease=refs/queue-ids/next: origin abc123:refs/queue-ids/next")" "$WORK")"
check "[dontAsk] create-only claim -> allow" allow \
  "$(decision_for "$(push_mode "git push --force-with-lease=$Q42: origin abc123:$Q42" 'dontAsk')" "$WORK")"
check "[dontAsk] claim without a lease -> deny" deny \
  "$(decision_for "$(push_mode "git push origin abc123:$Q42" 'dontAsk')" "$WORK")"
check "[protected] create-only claim -> none" none \
  "$(decision_for "$(push "git push --force-with-lease=$Q42: origin abc123:$Q42")" "$WORK" "$PROT")"

# 7d. A branch this session created pushes like the worktree branch (Q309).
#     Each case runs the way Claude Code runs it: the PreToolUse hook, the
#     command itself, then the PostToolUse hook, against a private grant store.
OWN_HOME="$(mktemp -d "$REPO_ROOT/tmp/own-home.XXXXXX")"
own_payload() {   # COMMAND EVENT [SESSION] [TOOL_USE_ID]
  jq -nc --arg cmd "$1" --arg cwd "$(nat "${OWN_CWD:-$WORK}")" --arg ev "$2" \
         --arg sid "${3:-sess-own}" --arg tu "${4:-}" \
    '{tool_name: "Bash", tool_input: {command: $cmd}, cwd: $cwd, session_id: $sid}
     + (if $ev == "" then {} else {hook_event_name: $ev} end)
     + (if $tu == "" then {} else {tool_use_id: $tu} end)'
}
OWN_N=0
own_create() {    # COMMAND [SESSION]  (one tool_use_id per command, as Claude Code sends)
  OWN_N=$((OWN_N + 1))
  decision_for "$(own_payload "$1" '' "${2:-}" "toolu-own-$OWN_N")" "${OWN_CWD:-$WORK}" HOME="$OWN_HOME" >/dev/null
  ( cd "${OWN_CWD:-$WORK}" && eval "$1" ) >/dev/null 2>&1 || true   # a create may fail by design
  decision_for "$(own_payload "$1" PostToolUse "${2:-}" "toolu-own-$OWN_N")" "${OWN_CWD:-$WORK}" HOME="$OWN_HOME" >/dev/null
}
own_push() {      # COMMAND [SESSION]
  decision_for "$(own_payload "$1" '' "${2:-}")" "${OWN_CWD:-$WORK}" HOME="$OWN_HOME"
}
git -C "$WORK" checkout -q claude/x
own_create 'git branch feat/q309-a'
check "[owned] push -u of a branch this session created -> allow" allow \
  "$(own_push 'git push -u origin feat/q309-a')"
check "[owned] HEAD onto it -> allow" allow \
  "$(own_push 'git push origin HEAD:feat/q309-a')"
check "[owned] another session pushing it -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-a' sess-other)"
check "[owned] deleting it -> ask" ask \
  "$(own_push 'git push origin --delete feat/q309-a')"
git -C "$WORK" branch feat/q309-b
check "[owned] a branch made outside the session -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-b')"
check "[owned] a third branch as the source -> ask" ask \
  "$(own_push 'git push origin feat/q309-b:feat/q309-a')"
own_create 'git branch feat/q309-b'
check "[owned] a create that found the name taken -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-b')"
git -C "$WORK" update-ref refs/remotes/origin/feat/q309-c HEAD
own_create 'git branch feat/q309-c'
check "[owned] a name a remote already carries -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-c')"
decision_for "$(own_payload 'git branch feat/q309-d' '' '' toolu-own-d)" "$WORK" HOME="$OWN_HOME" >/dev/null
git -C "$WORK" branch feat/q309-d
check "[owned] a PreToolUse with no PostToolUse grants nothing -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-d')"
own_create 'cd . && git branch feat/q309-e'
check "[owned] a create behind a cd -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-e')"
own_create 'git switch -q -c feat/q309-f && git switch -q claude/x'
check "[owned] switch -c -> allow" allow \
  "$(own_push 'git push -u origin feat/q309-f')"
own_create 'git checkout -q -b feat/q309-g && git checkout -q claude/x'
check "[owned] checkout -b -> allow" allow \
  "$(own_push 'git push -u origin feat/q309-g')"
own_create $'# don\'t\ngit branch \\\n  feat/q381-c'
check "[owned] a create under a comment, on two lines -> allow" allow \
  "$(own_push 'git push -u origin feat/q381-c')"
own_create 'git worktree add -q -b feat/q309-h ../q309-wt'
check "[owned] worktree add -b -> allow" allow \
  "$(own_push 'git push -u origin feat/q309-h')"
git -C "$WORK" worktree remove --force ../q309-wt
# A Pre whose command never ran, a peer then taking the name, and a failing
# create of it in a later command: the later Post must not redeem the first
# command's mark (review of #283).
decision_for "$(own_payload 'git branch feat/q309-race' '' '' toolu-own-race)" "$WORK" HOME="$OWN_HOME" >/dev/null
git -C "$WORK" branch feat/q309-race
own_create 'git branch feat/q309-race'
check "[owned] a mark from a command that never ran is not redeemed later -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-race')"
decision_for "$(own_payload 'git branch feat/q309-i' '')" "$WORK" HOME="$OWN_HOME" >/dev/null
git -C "$WORK" branch feat/q309-i
decision_for "$(own_payload 'git branch feat/q309-i' PostToolUse)" "$WORK" HOME="$OWN_HOME" >/dev/null
check "[owned] a payload with no tool_use_id grants nothing -> ask" ask \
  "$(own_push 'git push -u origin feat/q309-i')"
check "[owned] an abbreviated long option (--mirr) -> ask" ask \
  "$(own_push 'git push --mirr origin feat/q309-a')"
check "[owned] an exact readable option beside it -> allow" allow \
  "$(own_push 'git push --quiet --set-upstream origin feat/q309-a')"
check "[owned] a fresh store grants nothing -> ask" ask \
  "$(decision_for "$(own_payload 'git push -u origin feat/q309-a' '')" "$WORK" \
     HOME="$(mktemp -d "$REPO_ROOT/tmp/own-empty.XXXXXX")")"

# 8. protected policy: ask only on a protected target; never auto-approve.
check "[protected] push origin main -> ask" ask \
  "$(decision_for "$(push 'git push origin main')" "$WORK" "$PROT")"
check "[protected] push origin HEAD:main -> ask" ask \
  "$(decision_for "$(push 'git push origin HEAD:main')" "$WORK" "$PROT")"
check "[protected] delete main (:main) -> ask" ask \
  "$(decision_for "$(push 'git push origin :main')" "$WORK" "$PROT")"
check "[protected] worktree-branch push -> none" none \
  "$(decision_for "$(push 'git push origin HEAD')" "$WORK" "$PROT")"
check "[protected] push other feature branch -> none" none \
  "$(decision_for "$(push 'git push origin feature-y')" "$WORK" "$PROT")"
# protected only guards main/master, so a tag push defers there as before —
# the strict-only tag rule must not leak into it.
check "[protected] push origin refs/tags/v1.3.0 -> none" none \
  "$(decision_for "$(push 'git push origin refs/tags/v1.3.0')" "$WORK" "$PROT")"
check "[protected] push --tags -> none" none \
  "$(decision_for "$(push 'git push --tags')" "$WORK" "$PROT")"

# 9. off policy: pushes are not guarded.
check "[off] push origin main -> none" none \
  "$(decision_for "$(push 'git push origin main')" "$WORK" "$OFF")"

# 10. non-interactive modes: a would-be ask becomes deny (fail safe), while
#     allow and defer are unaffected. `auto` is NOT one of them — its prompts
#     reach a human, so it asks — and every fixture below pairs the two so the
#     mode is pinned as the cause rather than the command.
check "[dontAsk] push origin main -> deny" deny \
  "$(decision_for "$(push_mode 'git push origin main' 'dontAsk')" "$WORK")"
check "[bypassPermissions] push origin main -> deny" deny \
  "$(decision_for "$(push_mode 'git push origin main' 'bypassPermissions')" "$WORK")"
check "[auto] push origin main -> ask (human present)" ask \
  "$(decision_for "$(push_mode 'git push origin main' 'auto')" "$WORK")"
check "[dontAsk] worktree-branch push -> allow (unchanged)" allow \
  "$(decision_for "$(push_mode 'git push' 'dontAsk')" "$WORK")"
check "[acceptEdits] push origin main -> ask (human present)" ask \
  "$(decision_for "$(push_mode 'git push origin main' 'acceptEdits')" "$WORK")"

# 10a. Publishing a release from a session is the case that motivated treating
#      `auto` as interactive (#33): the tag is created locally, and under the
#      old set neither of the two steps that publish it could be approved, so a
#      release always finished in the user's terminal. Both ask now, and both
#      still deny where nobody can answer.
check "[auto] tag push -> ask" ask \
  "$(decision_for "$(push_mode 'git push origin v1.3.0' 'auto')" "$WORK")"
check "[dontAsk] tag push -> deny" deny \
  "$(decision_for "$(push_mode 'git push origin v1.3.0' 'dontAsk')" "$WORK")"
check "[auto] push --tags -> ask" ask \
  "$(decision_for "$(push_mode 'git push origin HEAD:main --tags' 'auto')" "$WORK")"
# Creating the tag was never gated; pinned so the fix isn't credited to it.
check "[auto] git tag -a -> allow (never gated)" allow \
  "$(decision_for "$(push_mode 'git tag -a v1.3.0 -m v1.3.0' 'auto')" "$WORK")"

# 11. non-interactive mode also converts a commit-on-protected ask to deny.
git -C "$WORK" checkout -q main
check "[dontAsk] commit on main -> deny" deny \
  "$(decision_for "$(push_mode 'git commit -m x' 'dontAsk')" "$WORK")"
check "[auto] commit on main -> ask" ask \
  "$(decision_for "$(push_mode 'git commit -m x' 'auto')" "$WORK")"
git -C "$WORK" checkout -q claude/x

# 11a. Reason wording: an `ask` offers a confirmation; a `deny` must not, or the
#      agent retries a command that cannot succeed in this session (issue #33).
#      A release-tag push is the case that surfaced it.
tag_ask="$(reason_for "$(push_mode 'git push origin v1.3.0' 'default')" "$WORK")"
check_text "[default] tag push reason states the cause" has \
  "Push targets 'v1.3.0', not the worktree branch 'claude/x'" "$tag_ask"
check_text "[default] tag push reason invites confirmation" has \
  "— confirm before proceeding." "$tag_ask"

tag_deny="$(reason_for "$(push_mode 'git push origin v1.3.0' 'dontAsk')" "$WORK")"
check_text "[dontAsk] tag push deny keeps the cause" has \
  "Push targets 'v1.3.0', not the worktree branch 'claude/x'" "$tag_deny"
check_text "[dontAsk] tag push deny is not confirm-shaped" lacks \
  "confirm before proceeding" "$tag_deny"
check_text "[dontAsk] tag push deny names the mode" has "permission mode 'dontAsk'" "$tag_deny"
check_text "[dontAsk] tag push deny says retrying won't help" has \
  "Retrying won't help" "$tag_deny"
# The mode is named from the payload, not hardcoded — so the denial a session
# actually reads points at the mode that session is in.
check_text "[bypassPermissions] tag push deny names its own mode" has \
  "permission mode 'bypassPermissions'" \
  "$(reason_for "$(push_mode 'git push origin v1.3.0' 'bypassPermissions')" "$WORK")"

# 11b. Every ask and every deny opens `branch-guard: `, ahead of the cause.
#      Claude Code attributes neither to the plugin behind it, so this opener is
#      the only part of the text naming the guard. A deny leaves no record in
#      the decision stream, so the error text handed back to the agent is its
#      only trace, and foreground-guard 0.5.1 keys its cross-guard friction
#      report on that opener (`^(?:Error:\s*)?([a-z0-9-]+-guard):\s`,
#      scripts/friction-report.py). Naming the guard mid-string, as this once
#      did, does not match an anchored pattern, so every deny here went
#      uncounted under `--plugin all`. An ask does leave a record, but the human
#      reads the permission prompt rather than the record, and the prompt is
#      this text alone — which is why #101's "asks are already attributed" did
#      not hold. The prefix is applied in `emit()`, so these cover the wire
#      format rather than one call site.
check_prefix "[dontAsk] tag push deny opens with the guard's name" \
  "branch-guard: Push targets 'v1.3.0'" "$tag_deny"
check_prefix "[bypassPermissions] deny opens with the guard's name too" \
  "branch-guard: " \
  "$(reason_for "$(push_mode 'git push origin v1.3.0' 'bypassPermissions')" "$WORK")"

# 11c. A deny refuses the whole call, so a write bundled into it never happens,
#      and the reason says so (Q204). The plain tag-push deny above is the
#      control: no write, no note.
check_text "[dontAsk] deny names the write it discards" has \
  'did not happen either: `> notes.md`' \
  "$(reason_for "$(push_mode 'echo v > notes.md; git push origin v1.3.0' 'dontAsk')" "$WORK")"
check_text "[dontAsk] deny with no write carries no note" lacks \
  "did not happen either" "$tag_deny"
check_prefix "[default] tag push ask opens with the guard's name" \
  "branch-guard: Push targets 'v1.3.0'" "$tag_ask"

# The same wording split applies to every ask site, not just pushes.
git -C "$WORK" checkout -q main
check_text "[dontAsk] commit-on-main deny is not confirm-shaped" lacks "confirm before proceeding" \
  "$(reason_for "$(push_mode 'git commit -m x' 'dontAsk')" "$WORK")"
check_text "[dontAsk] edit-on-main deny is not confirm-shaped" lacks "confirm before proceeding" \
  "$(reason_for "$(edit_payload Edit file_path "$WORK/file.txt" "" dontAsk)" "$WORK")"
check_text "[auto] edit-on-main ask invites confirmation" has "— confirm before proceeding." \
  "$(reason_for "$(edit_payload Edit file_path "$WORK/file.txt" "" auto)" "$WORK")"
check_text "[default] edit-on-main ask invites confirmation" has "— confirm before proceeding." \
  "$(reason_for "$(edit_payload Edit file_path "$WORK/file.txt" "" default)" "$WORK")"
# The prefix reaches the commit and edit paths, not just the push one — the
# three are separate `confirm()` call sites and only the wire format is shared.
check_prefix "[dontAsk] commit-on-main deny opens with the guard's name" \
  "branch-guard: " "$(reason_for "$(push_mode 'git commit -m x' 'dontAsk')" "$WORK")"
check_prefix "[auto] commit-on-main ask opens with the guard's name" \
  "branch-guard: " "$(reason_for "$(push_mode 'git commit -m x' 'auto')" "$WORK")"
check_prefix "[dontAsk] edit-on-main deny opens with the guard's name" \
  "branch-guard: " \
  "$(reason_for "$(edit_payload Edit file_path "$WORK/file.txt" "" dontAsk)" "$WORK")"
check_prefix "[auto] edit-on-main ask opens with the guard's name" \
  "branch-guard: " \
  "$(reason_for "$(edit_payload Edit file_path "$WORK/file.txt" "" auto)" "$WORK")"
git -C "$WORK" checkout -q claude/x

# The control that makes the two above mean something: `allow` is the one
# verdict left unprefixed, because it surfaces as neither prose channel — it
# suppresses the prompt and is handed back to nobody, so its only reader already
# holds the record that attributes it. Without this the suite would pass just as
# happily with the prefix on every decision, which is a different contract.
check_text "[auto] safe-op allow carries no guard prefix" lacks "branch-guard: " \
  "$(reason_for "$(push_mode 'git status' 'auto')" "$WORK")"
check_text "[dontAsk] break-glass allow carries no guard prefix" lacks "branch-guard: " \
  "$(reason_for "$(push_mode 'BRANCH_GUARD_OVERRIDE=x git restore file.txt' 'dontAsk')" "$WORK")"

# 11c. detached HEAD resolves to no branch, so the hook defers (even though the
#      detached commit is really main's) — `rev-parse --abbrev-ref` would print
#      "HEAD" and mis-treat it as an ordinary feature branch.
git -C "$WORK" checkout -q --detach
check "[detached HEAD] commit -> none (defer)" none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}' "$WORK")"
git -C "$WORK" checkout -q claude/x

# ---------------------------------------------------------------------------
# 12. Read-only git allowlist — auto-allow on any branch.
bash_cmd() { printf '{"tool_name":"Bash","tool_input":{"command":"%s"}}' "$1"; }

bash_mode() {
  jq -nc --arg cmd "$1" --arg mode "$2" \
    '{tool_name: "Bash", tool_input: {command: $cmd}, permission_mode: $mode}'
}

for c in "git diff" "git log --oneline -5" "git show HEAD" "git branch" \
         "git rev-parse HEAD" "git fetch origin" "git remote -v" \
         "git stash list" "git config --get user.name" "git status && git log"; do
  check "readonly: $c -> allow" allow "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done

# 13. Feature-safe mutations: allow on any branch (staging/branch-create) or on
#     a feature branch (commit-bearing); destructive variants ask.
check "git add -A -> allow" allow \
  "$(decision_for "$(bash_cmd 'git add -A')" "$WORK")"
check "git switch -c new -> allow" allow \
  "$(decision_for "$(bash_cmd 'git switch -c newbranch')" "$WORK")"
check "git checkout -b new -> allow" allow \
  "$(decision_for "$(bash_cmd 'git checkout -b newbranch')" "$WORK")"
# A force on the create discards edits to tracked files, as `switch -f` does
# (Q329). `--forc` and `--f` are git's own prefixes of `--force`. In `-bf` and
# `-Bf` the `f` is the branch name, and after `--` it is a path, so neither
# forces anything; a bare `checkout -f` names no create and keeps its defer.
for c in "git checkout -f -b newbranch" "git checkout -fb newbranch" \
         "git checkout -b newbranch -f" "git checkout --force -b newbranch" \
         "git checkout --forc -b newbranch" "git checkout --f -b newbranch" \
         "git checkout -f -B newbranch" "git checkout -fB newbranch" \
         "git switch -f -c newbranch"; do
  check "forced create: $c -> ask" ask "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
for c in "git checkout -bf newbranch" "git checkout -Bf newbranch" \
         "git checkout -b newbranch -- -f"; do
  check "unforced create: $c -> allow" allow "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
check "git checkout -f (no create) -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git checkout -f')" "$WORK")"
check "git worktree add -> allow" allow \
  "$(decision_for "$(bash_cmd 'git worktree add ../wt feature')" "$WORK")"

# Worktree grants (Q144). `git worktree add` is safe, so this ask is not about
# danger -- it is the only moment that carries ownership of the new checkout,
# and approving it is what lets workspace-guard stop prompting inside it. Off
# unless BRANCH_GUARD_WORKTREE_GRANTS=1, so every case below is paired with the
# unset control that makes the config the cause rather than the command.
check "[grants] git worktree add -> ask" ask \
  "$(decision_for "$(bash_cmd 'git worktree add ../wt feature')" "$WORK" \
     BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[unset] git worktree add -> allow" allow \
  "$(decision_for "$(bash_cmd 'git worktree add ../wt feature')" "$WORK")"
check "[grants=0] git worktree add -> allow" allow \
  "$(decision_for "$(bash_cmd 'git worktree add ../wt feature')" "$WORK" \
     BRANCH_GUARD_WORKTREE_GRANTS=0)"
# Only `add` moves. The other worktree forms keep the verdicts they had, or the
# flag would read as "worktree commands prompt now".
check "[grants] git worktree list -> allow" allow \
  "$(decision_for "$(bash_cmd 'git worktree list')" "$WORK" \
     BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[grants] git worktree remove -> allow" allow \
  "$(decision_for "$(bash_cmd 'git worktree remove ../wt')" "$WORK" \
     BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[grants] git worktree prune -> ask" ask \
  "$(decision_for "$(bash_cmd 'git worktree prune')" "$WORK" \
     BRANCH_GUARD_WORKTREE_GRANTS=1)"
# No human, no grant, so no ask: confirm() would turn this into a deny, and
# denying a safe command to capture an approval nobody can give blocks the work
# and records nothing. Paired with the `auto` control, which does ask -- without
# it the case would pass with the mode check removed entirely.
check "[grants,dontAsk] git worktree add -> allow" allow \
  "$(decision_for "$(bash_mode 'git worktree add ../wt feature' dontAsk)" \
     "$WORK" BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[grants,bypassPermissions] git worktree add -> allow" allow \
  "$(decision_for "$(bash_mode 'git worktree add ../wt feature' bypassPermissions)" \
     "$WORK" BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[grants,auto] git worktree add -> ask" ask \
  "$(decision_for "$(bash_mode 'git worktree add ../wt feature' auto)" \
     "$WORK" BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "git restore --staged -> allow" allow \
  "$(decision_for "$(bash_cmd 'git restore --staged file.txt')" "$WORK")"
check "git checkout <ambiguous> -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git checkout file.txt')" "$WORK")"

# 14. Destructive git commands ask (and deny when unattended).
#     `git reset --hard` does two things and only one is a ref operation: it
#     moves the branch pointer, and it discards uncommitted changes to tracked
#     files. Uncommitted work is in no ref, so a dirty worktree always asks; a
#     clean one reduces the command to the pointer move, where the same
#     shared/recoverable pair applies. Crossed both ways, per the rule above.
printf 'dirty\n' >> "$WORK/file.txt"
check "git reset --hard, dirty worktree -> ask" ask \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
check "[dontAsk] git reset --hard, dirty worktree -> deny" deny \
  "$(decision_for "$(push_mode 'git reset --hard' 'dontAsk')" "$WORK")"
git -C "$WORK" checkout -q -- file.txt
check "git reset --hard, clean worktree on a recoverable branch -> allow" allow \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
#     `reset` never deletes untracked or ignored files, so an untracked file
#     must not read as dirty -- that is what `--porcelain -uno` buys, and
#     without it this prompts for something the command cannot destroy.
printf 'scratch\n' > "$WORK/untracked-scratch.txt"
check "git reset --hard, only an untracked file present -> allow" allow \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
rm -f "$WORK/untracked-scratch.txt"
#     Shared first, as everywhere else.
git -C "$WORK" checkout -q main
check "git reset --hard on protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
git -C "$WORK" checkout -q claude/x
#     A tip the probe PROVES nothing else reaches denies instead of asking,
#     in every permission mode: the cause is a fact the model can settle with a
#     `gh pr view`, which is the case that belongs in a reason rather than in a
#     prompt. Crossed against the interactive mode, where the guard would
#     otherwise have a human to ask.
git -C "$WORK" checkout -q -b reset-orphan
git -C "$WORK" commit -q --allow-empty -m "unreachable from anything"
check "git reset --hard on an irrecoverable tip -> deny" deny \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
check "[auto] git reset --hard on an irrecoverable tip -> deny" deny \
  "$(decision_for "$(push_mode 'git reset --hard HEAD~1' 'auto')" "$WORK")"
orphan_reason="$(reason_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
#     hook-verdict's order: the runnable check first, the break-glass last. The
#     deny is a dead end without both.
check_text "irrecoverable-tip deny names the check that settles it" has \
  'gh pr view' "$orphan_reason"
check_text "irrecoverable-tip deny names the break-glass" has \
  'BRANCH_GUARD_OVERRIDE=<reason>' "$orphan_reason"
#     The break-glass still lifts it. `reset` is in OVERRIDABLE_GIT and the
#     loss is the same local one, so promoting the verdict to a deny must not
#     narrow what the override covers. The existing crossing at 26e is the
#     `ask-shared` cell, where the lift is supposed to FAIL, so it does not
#     cover this.
check "override on reset --hard on an irrecoverable tip -> allow" allow \
  "$(decision_for "$(bash_payload "BRANCH_GUARD_OVERRIDE='discarding a spent branch' git reset --hard HEAD~1")" "$WORK")"
#     ...and the all-segments rule holds over the promoted verdict exactly as
#     it does over the ask, so nothing rides the override in beside it.
check "override on an irrecoverable-tip reset plus a non-git segment -> deny" deny \
  "$(decision_for "$(bash_payload "BRANCH_GUARD_OVERRIDE='discarding a spent branch' git reset --hard HEAD~1 && rm -rf junk")" "$WORK")"
#     A deny outranks a prompt when a command carries both: reporting the ask
#     would let a human approve the very command the deny exists to stop.
check "an irrecoverable-tip reset chained after a plain ask -> deny" deny \
  "$(decision_for "$(bash_cmd 'git restore file.txt && git reset --hard HEAD~1')" "$WORK")"
git -C "$WORK" checkout -q claude/x
#     A probe that CANNOT answer keeps the ask, which is the split the deny
#     above rests on — the guard denies on a fact it established, never on one
#     it failed to read. An unborn branch is the reachable instance: HEAD is a
#     symbolic ref git resolves, so the branch name is known, while
#     `for-each-ref --contains` rejects it as a malformed object name (exit
#     129), which `tip_is_recoverable` reports as None rather than False.
#     It lives under the outer repo's gitignored tmp/ so it can perturb no
#     later fixture, and inside $WORK so the run's own EXIT trap disposes of it.
mkdir -p "$WORK/tmp/unborn"
git -C "$WORK/tmp/unborn" init -q -b claude/unborn
check "git reset --hard on an unborn branch -> ask" ask \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK/tmp/unborn")"
unborn_reason="$(reason_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK/tmp/unborn")"
check_text "the unprovable case does not claim the tip is unreachable" lacks \
  "isn't reachable" "$unborn_reason"
check_text "the unprovable case says the guard could not check" has \
  "couldn't check" "$unborn_reason"
rm -rf "$WORK/tmp/unborn"
#     The probes read the session repo, so a foreign one keeps the ask.
check "git -C other-repo reset --hard -> ask" ask \
  "$(decision_for "$(bash_cmd 'git -C /somewhere/else reset --hard')" "$WORK")"
check "git reset --soft -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git reset --soft HEAD~1')" "$WORK")"
check "git clean -fd -> ask" ask \
  "$(decision_for "$(bash_cmd 'git clean -fd')" "$WORK")"
check "git branch -D -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D old')" "$WORK")"
# A non-force rename can't lose commits -- git refuses to clobber an existing
# destination itself -- so it is auto-approved rather than prompted.
check "git branch -m rename -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -m old new')" "$WORK")"
# `-f` neither deletes nor renames: it creates, or force-moves an existing
# pointer. Creating a name nothing holds loses nothing, so it allows.
check "git branch -f creating a free name -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -f backup old')" "$WORK")"
branch_D_reason="$(reason_for "$(bash_cmd 'git branch -D old')" "$WORK")"
check_text "git branch -D reason names the delete" has \
  'force-deletes' "$branch_D_reason"
check_text "git branch -D reason does not claim a rename" lacks \
  'Deleting/renaming' "$branch_D_reason"
# `-D` is `--delete --force` spelled long; the delete reason must win.
check_text "git branch -d --force reason names the delete" has \
  'force-deletes' \
  "$(reason_for "$(bash_cmd 'git branch -d --force old')" "$WORK")"
check "git restore (worktree) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git restore file.txt')" "$WORK")"
#     git refuses to remove a worktree holding modified OR untracked files
#     (exit 128, "use --force to delete it"), so the non-force form cannot
#     destroy uncommitted work -- the same "git enforces it" reasoning as
#     `branch -d`. Crossed against the force spelling, which can.
check "git worktree remove -> allow (git refuses a dirty one)" allow \
  "$(decision_for "$(bash_cmd 'git worktree remove ../wt')" "$WORK")"
#     What --force would lose is what `git status` lists there, so the forced
#     form denies with the plain sequence in the reason (below, with the two
#     cells that keep a human).
check "git worktree remove --force -> deny" deny \
  "$(decision_for "$(bash_cmd 'git worktree remove --force ../wt')" "$WORK")"
check "git worktree remove -f -> deny" deny \
  "$(decision_for "$(bash_cmd 'git worktree remove -f ../wt')" "$WORK")"

#     A worktree inside this session's own scratchpad is the exception (Q308):
#     what --force would lose there is the session's own. The root is the one
#     the hook infers -- `/tmp/claude-<uid>` on POSIX, `<temp>/claude` on
#     Windows, where TMP is pointed at a harness dir so the root is known.
#     Every allow is paired with the cell that differs in one fact.
if [[ "$NATIVE_PATHS" == yes ]]; then
  SCRATCH_TEMP="$(mktemp -d "$REPO_ROOT/tmp/scratch-temp.XXXXXX")"
  SCRATCH_ROOT="$SCRATCH_TEMP/claude"
else
  SCRATCH_TEMP="${TMPDIR:-/tmp}"
  SCRATCH_ROOT="/tmp/claude-$(id -u)"
fi
TEMP_ENV=(TMPDIR="$(nat "$SCRATCH_TEMP")" TEMP="$(nat "$SCRATCH_TEMP")"
          TMP="$(nat "$SCRATCH_TEMP")")
SESS="bg-q308-$$-own"
SCRATCH_PROJ="$SCRATCH_ROOT/branch-guard-test-$$"
OWN="$SCRATCH_PROJ/$SESS/scratchpad"
PEER="$SCRATCH_PROJ/bg-q308-$$-peer/scratchpad"
mkdir -p "$OWN" "$PEER"
ln -s "$WORK/tmp" "$OWN/escape" 2>/dev/null || true
# sess_payload COMMAND [SESSION] -> a Bash payload carrying a session_id.
sess_payload() {
  jq -nc --arg cmd "$1" --arg sid "${2-$SESS}" \
    '{tool_name: "Bash", tool_input: {command: $cmd}}
     + (if $sid == "" then {} else {session_id: $sid} end)'
}
check "[scratchpad] worktree remove --force in own scratchpad -> allow" allow \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$OWN/pr1")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] worktree remove -f in own scratchpad -> allow" allow \
  "$(decision_for "$(sess_payload "git worktree remove -f '$(nat "$OWN/pr1")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
# git matches a relative operand by suffix against every worktree, so `pr1`
# here could remove a peer's `.../pr1`: it asks even where it resolves inside.
check "[scratchpad] relative operand, though it resolves inside -> deny" deny \
  "$(decision_for "$(sess_payload "git -C '$(nat "$OWN")' worktree remove --force pr1")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] another session's scratchpad -> ask" ask \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$PEER/pr1")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] no session_id in the payload -> ask" ask \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$OWN/pr1")'" '')" \
     "$WORK" "${TEMP_ENV[@]}")"
# Git Bash's `ln -s` copies unless Windows permits a real link (5e), and a
# copy is a real directory inside the scratchpad, so only a link is asserted.
if [[ -L "$OWN/escape" ]]; then
  check "[scratchpad] a symlink out of the scratchpad -> deny" deny \
    "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$OWN/escape")'")" \
       "$WORK" "${TEMP_ENV[@]}")"
fi
check "[scratchpad] a path the hook cannot expand -> deny" deny \
  "$(decision_for "$(sess_payload 'git worktree remove --force "$SCRATCH/pr1"')" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] own session id outside the temp root -> deny" deny \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$WORK/$SESS/pr1")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
#     The same operand written through a variable a leading literal assignment
#     fixes is the same command, and is judged as one: the value is substituted
#     before any arm reads it. Each allow is paired with the cell where the
#     value would not hold, or holds somewhere else.
check "[scratchpad] W=<own>; remove --force \"\$W\" && echo -> allow" allow \
  "$(decision_for "$(sess_payload "W='$(nat "$OWN/pr1")'; git worktree remove --force \"\$W\" && echo removed")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] S=<own>; remove --force \"\$S/pr1\" -> allow" allow \
  "$(decision_for "$(sess_payload "S='$(nat "$OWN")'; git worktree remove --force \"\$S/pr1\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] W=<peer>; remove --force \"\$W\" -> ask" ask \
  "$(decision_for "$(sess_payload "W='$(nat "$PEER/pr1")'; git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] W=<a real checkout>; remove --force \"\$W\" -> deny" deny \
  "$(decision_for "$(sess_payload "W='$(nat "$WORK/wt")'; git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] W=<own>; remove --force '\$W' (a literal) -> deny" deny \
  "$(decision_for "$(sess_payload "W='$(nat "$OWN/pr1")'; git worktree remove --force '\$W'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] W=<own>; remove --force \\\$W (escaped) -> deny" deny \
  "$(decision_for "$(sess_payload "W='$(nat "$OWN/pr1")'; git worktree remove --force \\\$W")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] git status && W=<own>; remove (may not run) -> deny" deny \
  "$(decision_for "$(sess_payload "git status && W='$(nat "$OWN/pr1")'; git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[scratchpad] W=<own> & remove (assigned apart) -> deny" deny \
  "$(decision_for "$(sess_payload "W='$(nat "$OWN/pr1")' & git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
# A name already exported hands git the new value too, and the hook cannot
# tell what that does; a variable bash acts on is not a plain word either.
check "[scratchpad] W=<own> with W exported -> deny" deny \
  "$(decision_for "$(sess_payload "W='$(nat "$OWN/pr1")'; git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}" W=x)"
check "[scratchpad] PWD=<own>; remove --force \"\$PWD\" -> deny" deny \
  "$(decision_for "$(sess_payload "PWD='$(nat "$OWN/pr1")'; git worktree remove --force \"\$PWD\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
#     Past the scratchpad the verdict picks who answers (hook-verdict): a
#     session's own working tree under `.claude/worktrees/`, and a peer
#     session's scratch above, are someone's to give up and keep the prompt;
#     anything else denies with the sequence that needs no --force. Crossed
#     over the spellings that reach each cell, and over the permission mode.
KEPT="$WORK/.claude/worktrees/kept-one"
# sess_mode COMMAND MODE -> sess_payload's payload in a permission mode.
sess_mode() { sess_payload "$1" | jq -c --arg m "$2" '. + {permission_mode: $m}'; }
check "[kept] remove --force <repo>/.claude/worktrees/<name> -> ask" ask \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$KEPT")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] the same checkout by a relative path -> ask" ask \
  "$(decision_for "$(sess_payload 'git worktree remove --force .claude/worktrees/kept-one')" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] the same checkout through a bound variable -> ask" ask \
  "$(decision_for "$(sess_payload "W='$(nat "$KEPT")'; git worktree remove --force \"\$W\"")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] under dontAsk nobody can answer -> deny" deny \
  "$(decision_for "$(sess_mode "git worktree remove --force '$(nat "$KEPT")'" dontAsk)" \
     "$WORK" "${TEMP_ENV[@]}")"
check_text "[kept] and that denial is the mode's, not the sequence" lacks \
  'drop `--force`' \
  "$(reason_for "$(sess_mode "git worktree remove --force '$(nat "$KEPT")'" dontAsk)" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] a checkout nested inside one is not one -> deny" deny \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$KEPT/tmp/rev1")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] a directory merely named worktrees is not one -> deny" deny \
  "$(decision_for "$(sess_payload "git worktree remove --force '$(nat "$WORK/worktrees/kept-one")'")" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[kept] a peer's scratch by a relative path -> ask" ask \
  "$(decision_for "$(sess_payload "git -C '$(nat "$PEER")' worktree remove --force pr1")" \
     "$WORK" "${TEMP_ENV[@]}")"
for m in acceptEdits auto dontAsk; do
  check "[force-remove] elsewhere denies under $m" deny \
    "$(decision_for "$(sess_mode 'git worktree remove --force tmp/rev1' "$m")" \
       "$WORK" "${TEMP_ENV[@]}")"
done
FORCE_REASON="$(reason_for "$(sess_payload 'git worktree remove --force tmp/rev1')" \
  "$WORK" "${TEMP_ENV[@]}")"
check_prefix "[force-remove] the denial opens with the guard's name" \
  'branch-guard: `git worktree remove --force`' "$FORCE_REASON"
check_text "[force-remove] the reason names the plain sequence" has \
  'git worktree remove <worktree>' "$FORCE_REASON"
check_text "[force-remove] and the scratchpad that needs none" has \
  "session's own scratchpad" "$FORCE_REASON"
check_text "[force-remove] it never invites a confirmation" lacks \
  'confirm before proceeding' "$FORCE_REASON"
check_text "[force-remove] the sequence comes before the break-glass" has \
  'git worktree remove <worktree>' "${FORCE_REASON%%BRANCH_GUARD_OVERRIDE*}"
check_text "[force-remove] an unexpandable operand says so" has \
  'cannot expand' \
  "$(reason_for "$(sess_payload 'git worktree remove --force "$SCRATCH/pr1"')" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[force-remove] the break-glass lifts it, as it did the ask" allow \
  "$(decision_for "$(sess_payload 'BRANCH_GUARD_OVERRIDE=probe-checkout git worktree remove --force tmp/rev1')" \
     "$WORK" "${TEMP_ENV[@]}")"
check "[force-remove] riding beside rm it still denies" deny \
  "$(decision_for "$(sess_payload 'git worktree remove --force tmp/rev1 && rm -rf x')" \
     "$WORK" "${TEMP_ENV[@]}")"
# The value reaches every arm, not only this one, which is what lets the
# assignment ride along: a protected name through a variable is still one.
check "B=main; git branch -f \"\$B\" HEAD -> ask" ask \
  "$(decision_for "$(sess_payload 'B=main; git branch -f "$B" HEAD')" "$WORK")"
#     A repository wholly inside the session's own scratchpad keeps nothing
#     anyone else holds, so its local operations run. Crossed over where the
#     repository lives and what it shares: a linked worktree there moves the
#     refs of the repository it came from, so it keeps every ask but the ones
#     whose loss is files alone.
REAL="$WORK/real-repo"
quick_repo() {
  git init -q -b main "$1"
  git -C "$1" config user.name Test
  git -C "$1" config user.email test@example.com
  git -C "$1" commit -q --allow-empty -m one
  git -C "$1" commit -q --allow-empty -m two
}
quick_repo "$REAL"
quick_repo "$OWN/solo"
quick_repo "$PEER/solo"
git -C "$REAL" checkout -q --detach
git -C "$REAL" worktree add -q "$OWN/linked" main
for r in "$OWN/solo" "$PEER/solo"; do
  git -C "$r" checkout -q -b side
  git -C "$r" commit -q --allow-empty -m side
  git -C "$r" checkout -q main
done
git init -q --bare "$OWN/origin.git"
git init -q --bare "$REAL/origin.git"
SOLO="$(nat "$OWN/solo")" LINKED="$(nat "$OWN/linked")"
# in_scratch COMMAND [CWD] [SESSION] -> the decision under the scratch env.
in_scratch() {
  decision_for "$(sess_payload "$1" "${3-$SESS}" | jq -c --arg c "$(nat "${2:-$WORK}")" '. + {cwd: $c}')" \
    "$WORK" "${TEMP_ENV[@]}"
}
for c in 'commit -m x' 'merge side' 'rebase side' 'pull' 'reset --hard HEAD~1' \
         'branch -D side' 'branch -f main side' 'tag -d v1' 'switch -C main side' \
         'stash drop'; do
  check "[scratch repo] own: git $c -> allow" allow "$(in_scratch "git -C '$SOLO' $c")"
  check "[scratch repo] no session id: git $c -> ask" ask \
    "$(in_scratch "git -C '$SOLO' $c" "$WORK" '')"
  check "[scratch repo] a peer's: git $c -> ask" ask \
    "$(in_scratch "git -C '$(nat "$PEER/solo")' $c")"
done
for c in 'commit -m x' 'merge x' 'reset --hard HEAD~1' 'branch -f main HEAD~1' \
         'tag -d v1' 'switch -C main HEAD~1' 'stash drop'; do
  check "[scratch repo] a linked worktree of a real repo: git $c -> ask" ask \
    "$(in_scratch "git -C '$LINKED' $c")"
done
for c in 'clean -fdx' 'restore file.txt'; do
  check "[scratch repo] own: git $c -> allow" allow "$(in_scratch "git -C '$SOLO' $c")"
  check "[scratch repo] linked, files alone: git $c -> allow" allow \
    "$(in_scratch "git -C '$LINKED' $c")"
  check "[scratch repo] a peer's: git $c -> ask" ask \
    "$(in_scratch "git -C '$(nat "$PEER/solo")' $c")"
  check "[scratch repo] a real checkout: git $c -> ask" ask \
    "$(in_scratch "git -C '$(nat "$REAL")' $c")"
done
check "[scratch repo] dontAsk no longer denies there" allow \
  "$(decision_for "$(sess_mode "git -C '$SOLO' commit -m x" dontAsk)" "$WORK" "${TEMP_ENV[@]}")"
check "[scratch repo] a git config write still asks" ask \
  "$(in_scratch "git -C '$SOLO' config --global user.name x")"
# `-c` can move the working tree or run a program, so only names that do
# neither pass, and those still approve nothing.
check "[scratch repo] -c user.name -> defer" none \
  "$(in_scratch "git -C '$SOLO' -c user.name=t commit -m x")"
check "[scratch repo] -c core.worktree -> ask" ask \
  "$(in_scratch "git -C '$SOLO' -c core.worktree=/q clean -fdx")"
check "[scratch repo] --config-env=… -> ask" ask \
  "$(in_scratch "git -C '$SOLO' --config-env=core.worktree=X clean -fdx")"
check "[scratch repo] GIT_CONFIG_COUNT -> ask" ask \
  "$(in_scratch "GIT_CONFIG_COUNT=1 git -C '$SOLO' clean -fdx")"
check "[scratch repo] GIT_DIR elsewhere -> ask" ask \
  "$(in_scratch "GIT_DIR='$(nat "$REAL/.git")' git -C '$SOLO' commit -m x")"
check "[scratch repo] rebuilt as a worktree first -> ask" ask \
  "$(in_scratch "git -C '$(nat "$REAL")' worktree add -f '$SOLO' main; git -C '$SOLO' commit -m x")"
check "[scratch repo] beside a commit on a real main -> ask" ask \
  "$(in_scratch "git -C '$SOLO' commit -m x && git -C '$LINKED' commit -m x")"
# The working tree and the refs are separate questions, and either can sit
# outside while the other is in.
git init -q -b main --separate-git-dir "$OWN/apart.git" "$WORK/apart" 2>/dev/null
check "[scratch repo] refs inside, files outside: clean -> ask" ask \
  "$(in_scratch "git -C '$(nat "$WORK/apart")' clean -fdx")"
git -C "$OWN/solo" worktree add -q -b out "$WORK/out"
check "[scratch repo] a scratch repo's worktree outside: clean -> ask" ask \
  "$(in_scratch "git -C '$(nat "$WORK/out")' clean -fdx")"
quick_repo "$OWN/aimed"
git -C "$OWN/aimed" config core.worktree "$(nat "$WORK/apart")"
for c in 'reset --hard HEAD~1' 'clean -fdx'; do
  check "[scratch repo] core.worktree outside: git $c -> ask" ask \
    "$(in_scratch "git -C '$(nat "$OWN/aimed")' $c")"
done
quick_repo "$OWN/borrowed"
rm -rf "$OWN/borrowed/.git/refs"
if ln -s "$REAL/.git/refs" "$OWN/borrowed/.git/refs" 2>/dev/null && [[ -L "$OWN/borrowed/.git/refs" ]]; then
  check "[scratch repo] refs linked to a real repo -> ask" ask \
    "$(in_scratch "git -C '$(nat "$OWN/borrowed")' commit -m x")"
fi
#     Pushes turn on the destination alone.
git -C "$OWN/solo" remote add origin "$(nat "$OWN/origin.git")"
git -C "$OWN/solo" remote add hub https://github.com/o/n.git
git -C "$OWN/solo" remote add real "$(nat "$REAL/origin.git")"
git -C "$OWN/solo" remote add viawt "$LINKED"
git -C "$OWN/solo" remote add both "$(nat "$OWN/origin.git")"
git -C "$OWN/solo" remote set-url --add --push both "$(nat "$OWN/origin.git")"
git -C "$OWN/solo" remote set-url --add --push both https://github.com/o/n.git
for c in 'push' 'push origin main' 'push --force origin main' 'push origin side' \
         'push --mirror origin' 'push origin --delete side' \
         "push '$(nat "$OWN/origin.git")' main"; do
  check "[scratch push] to a scratch remote: git $c -> allow" allow \
    "$(in_scratch "git -C '$SOLO' $c")"
done
for c in 'push hub main' 'push real main' 'push viawt main' 'push both main' \
         'push nosuch main' 'push https://github.com/o/n.git main' \
         'push --repo=hub origin main' 'push --receive-pack=x origin main' \
         'push --recurse-submodules=on-demand origin main'; do
  check "[scratch push] elsewhere or unread: git $c -> ask" ask \
    "$(in_scratch "git -C '$SOLO' $c")"
done
check "[scratch push] a relative remote from the top -> allow" allow \
  "$(in_scratch 'git push ../origin.git main' "$OWN/solo")"
check "[scratch push] the remote re-aimed first -> ask" ask \
  "$(in_scratch "git -C '$SOLO' remote set-url origin https://github.com/o/n.git; git -C '$SOLO' push origin main")"
check "[scratch push] policy protected approves none -> defer" none \
  "$(decision_for "$(sess_payload "git -C '$SOLO' push origin main")" "$WORK" "${TEMP_ENV[@]}" BRANCH_GUARD_PUSH_POLICY=protected)"
git -C "$OWN/solo" config branch.main.remote hub
check "[scratch push] a bare push to a network default -> ask" ask \
  "$(in_scratch "git -C '$SOLO' push")"
git -C "$OWN/solo" config branch.main.remote origin
git -C "$OWN/solo" config "url.https://github.com/.pushInsteadOf" "$(nat "$OWN/origin.git")"
check "[scratch push] a path rewritten to the network -> ask" ask \
  "$(in_scratch "git -C '$SOLO' push '$(nat "$OWN/origin.git")' main")"
check "[scratch push] a remote rewritten to the network -> ask" ask \
  "$(in_scratch "git -C '$SOLO' push origin main")"
#     Edits, over the same cells and a link that leaves.
scratch_edit() {
  edit_payload Edit file_path "$1" "$WORK" | jq -c --arg s "$SESS" '. + {session_id: $s}'
}
printf 'x\n' > "$REAL/f.txt"
git -C "$REAL" checkout -q --detach && git -C "$OWN/linked" checkout -q main
quick_repo "$WORK/on-main"
ln -s "$WORK/on-main/f.txt" "$OWN/solo/leaves" 2>/dev/null || true
printf 'x\n' > "$WORK/on-main/f.txt"
check "[scratch edit] own repo on main -> defer" none \
  "$(decision_for "$(scratch_edit "$OWN/solo/new/f.txt")" "$WORK" "${TEMP_ENV[@]}")"
check "[scratch edit] a linked worktree on main -> ask" ask \
  "$(decision_for "$(scratch_edit "$OWN/linked/f.txt")" "$WORK" "${TEMP_ENV[@]}")"
check "[scratch edit] a peer's repo on main -> ask" ask \
  "$(decision_for "$(scratch_edit "$PEER/solo/f.txt")" "$WORK" "${TEMP_ENV[@]}")"
if [[ -L "$OWN/solo/leaves" ]]; then
  check "[scratch edit] a link into a real main -> ask" ask \
    "$(decision_for "$(scratch_edit "$OWN/solo/leaves")" "$WORK" "${TEMP_ENV[@]}")"
fi
#     The short layout names no session; the transcript does.
SHORT="$SCRATCH_ROOT/s/bgtest$$"
mkdir -p "$SHORT-own/scratchpad" "$SHORT-peer/scratchpad"
quick_repo "$SHORT-own/scratchpad/solo"
quick_repo "$SHORT-peer/scratchpad/solo"
jq -nc --arg p "$(nat "$SHORT-own/scratchpad")" \
  '{type: "attachment", attachment: {type: "environment", snapshot: {scratchpadDirectory: $p}}}' \
  > "$WORK/transcript.jsonl"
short_payload() {
  sess_payload "$1" | jq -c --arg t "${2-$(nat "$WORK/transcript.jsonl")}" '. + {transcript_path: $t}'
}
for c in "worktree remove --force '%s/pr1'" "-C '%s/solo' commit -m x"; do
  # shellcheck disable=SC2059
  own_c="git $(printf -- "$c" "$(nat "$SHORT-own/scratchpad" | sed 's/\\/\\\\/g')")"
  # shellcheck disable=SC2059
  peer_c="git $(printf -- "$c" "$(nat "$SHORT-peer/scratchpad" | sed 's/\\/\\\\/g')")"
  check "[short scratch] own: $c -> allow" allow \
    "$(decision_for "$(short_payload "$own_c")" "$WORK" "${TEMP_ENV[@]}")"
  check "[short scratch] no transcript: $c -> ask" ask \
    "$(decision_for "$(short_payload "$own_c" '')" "$WORK" "${TEMP_ENV[@]}")"
  check "[short scratch] a peer's: $c -> ask" ask \
    "$(decision_for "$(short_payload "$peer_c")" "$WORK" "${TEMP_ENV[@]}")"
done
rm -rf "$SHORT-own" "$SHORT-peer" "$REAL" "$WORK/apart" "$WORK/out" "$WORK/on-main" "$WORK/transcript.jsonl"
rm -rf "$SCRATCH_PROJ"
check "git worktree prune -> ask" ask \
  "$(decision_for "$(bash_cmd 'git worktree prune')" "$WORK")"
check "git worktree move -> ask" ask \
  "$(decision_for "$(bash_cmd 'git worktree move ../wt ../wt2')" "$WORK")"
check "git config --global -> ask" ask \
  "$(decision_for "$(bash_cmd 'git config --global user.name x')" "$WORK")"
check "git stash drop -> ask" ask \
  "$(decision_for "$(bash_cmd 'git stash drop')" "$WORK")"
#     Stashing adds no commit and rewrites no history, so the branch a session
#     sits on is the wrong question for it -- and it is recoverable by
#     construction, which is the whole point. Only the forms that discard a
#     stash are gated. Nothing crossed stash against a protected branch before,
#     which is how the wrong axis went unnoticed.
check "git stash -> allow" allow \
  "$(decision_for "$(bash_cmd 'git stash')" "$WORK")"
check "git stash pop -> allow" allow \
  "$(decision_for "$(bash_cmd 'git stash pop')" "$WORK")"
check "git stash branch (unlisted form) -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git stash branch recovered')" "$WORK")"
git -C "$WORK" checkout -q main
check "git stash on main -> allow (touches no branch history)" allow \
  "$(decision_for "$(bash_cmd 'git stash')" "$WORK")"
check "git stash pop on main -> allow" allow \
  "$(decision_for "$(bash_cmd 'git stash pop')" "$WORK")"
check "git stash drop on main -> ask (still discards a stash)" ask \
  "$(decision_for "$(bash_cmd 'git stash drop')" "$WORK")"
git -C "$WORK" checkout -q claude/x
check "readonly + destructive chain -> ask" ask \
  "$(decision_for "$(bash_cmd 'git status && git clean -fd')" "$WORK")"
check "[dontAsk] git clean -fd -> deny" deny \
  "$(decision_for "$(push_mode 'git clean -fd' 'dontAsk')" "$WORK")"

# 15. Branch-sensitive mutations: feature -> allow, protected -> ask.
check "git rebase on feature -> allow" allow \
  "$(decision_for "$(bash_cmd 'git rebase origin/main')" "$WORK")"
check "git merge on feature -> allow" allow \
  "$(decision_for "$(bash_cmd 'git merge feature-y')" "$WORK")"
check "git rebase --abort -> allow" allow \
  "$(decision_for "$(bash_cmd 'git rebase --abort')" "$WORK")"
check "git pull --ff-only -> allow" allow \
  "$(decision_for "$(bash_cmd 'git pull --ff-only')" "$WORK")"
#     `pull` is `fetch` + `merge`-or-`rebase`, all three of which allow on a
#     feature branch, so gating the composite there was stricter than any of
#     its parts. Crossed against the protected branch below.
check "git pull (non-ff) on a feature branch -> allow" allow \
  "$(decision_for "$(bash_cmd 'git pull')" "$WORK")"
check "git pull --rebase on a feature branch -> allow" allow \
  "$(decision_for "$(bash_cmd 'git pull --rebase')" "$WORK")"
git -C "$WORK" checkout -q main
check "git rebase on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git rebase origin/main')" "$WORK")"
check "git merge on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git merge feature-y')" "$WORK")"
check "git pull (non-ff) on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git pull')" "$WORK")"
check "git pull --rebase on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git pull --rebase')" "$WORK")"
check_text "git pull on main names the branch" has \
  "protected branch 'main'" "$(reason_for "$(bash_cmd 'git pull')" "$WORK")"
#     A fast-forward adds no local work to the branch, so it stays allowed even
#     on a protected one -- it only advances main to what the remote already has.
check "git pull --ff-only on main -> allow" allow \
  "$(decision_for "$(bash_cmd 'git pull --ff-only')" "$WORK")"
git -C "$WORK" checkout -q claude/x

# 15a. git expands any unambiguous prefix of a subcommand's long option, so
#      every rule reads the abbreviation as the option it names (Q285). Each
#      case has its full spelling beside it, and each ambiguous prefix keeps
#      today's reading, since git refuses it and runs nothing. Measured on git
#      2.55: `branch --forc` moved main, `switch --discard` dropped an edit,
#      `switch --forc` and `push --forc` were refused as ambiguous.
for w in --force --forc; do
  check "git branch $w main claude/x -> ask" ask \
    "$(decision_for "$(bash_cmd "git branch $w main claude/x")" "$WORK")"
done
for w in --delete --del --d; do
  check "git branch $w main -> ask" ask \
    "$(decision_for "$(bash_cmd "git branch $w main")" "$WORK")"
done
for w in --move --mo; do
  check "git branch $w main renamed -> ask" ask \
    "$(decision_for "$(bash_cmd "git branch $w main renamed")" "$WORK")"
done
for w in --copy --cop; do
  check "git branch $w claude/x main -> ask" ask \
    "$(decision_for "$(bash_cmd "git branch $w claude/x main")" "$WORK")"
done
for w in --discard-changes --discard --force; do
  check "git switch $w feature-y -> ask" ask \
    "$(decision_for "$(bash_cmd "git switch $w feature-y")" "$WORK")"
done
check "git switch --force-c main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch --force-c main')" "$WORK")"
#      `--forc` is both `--force` and `--force-create` to switch.
check "git switch --forc feature-y (ambiguous) -> allow" allow \
  "$(decision_for "$(bash_cmd 'git switch --forc feature-y')" "$WORK")"
for w in --worktree --work --wo; do
  check "git restore --staged $w file.txt -> ask" ask \
    "$(decision_for "$(bash_cmd "git restore --staged $w file.txt")" "$WORK")"
done
check "git restore --stag file.txt -> allow" allow \
  "$(decision_for "$(bash_cmd 'git restore --stag file.txt')" "$WORK")"
#      `--s` is both `--source` and `--staged`.
check "git restore --s file.txt (ambiguous) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git restore --s file.txt')" "$WORK")"
for w in --delete --del; do
  check "git tag $w v1 -> ask" ask \
    "$(decision_for "$(bash_cmd "git tag $w v1")" "$WORK")"
done
for w in --force --fo; do
  check "git clean $w -d -> ask" ask \
    "$(decision_for "$(bash_cmd "git clean $w -d")" "$WORK")"
  check "git worktree remove $w ../wt -> deny" deny \
    "$(decision_for "$(bash_cmd "git worktree remove $w ../wt")" "$WORK")"
done
printf 'dirty\n' >> "$WORK/file.txt"
for w in --hard --ha --merge --me --keep --k; do
  check "git reset $w, dirty worktree -> ask" ask \
    "$(decision_for "$(bash_cmd "git reset $w HEAD~1")" "$WORK")"
done
git -C "$WORK" checkout -q -- file.txt
for w in --mirror --mir --all --al; do
  check "[default=strict] push $w origin -> ask" ask \
    "$(decision_for "$(push "git push $w origin")" "$WORK")"
done
check "[default=strict] push --ta origin -> ask" ask \
  "$(decision_for "$(push 'git push --ta origin')" "$WORK")"
check "[default=strict] leased cross-name rewrite, abbreviated -> allow" allow \
  "$(decision_for "$(push 'git push --force-w=other origin HEAD:other')" "$WORK")"
git -C "$WORK" checkout -q main
check "git pull --ff-o on main -> allow" allow \
  "$(decision_for "$(bash_cmd 'git pull --ff-o')" "$WORK")"
#      `--ff` is an option of its own, so it must not read as `--ff-only`.
check "git pull --ff on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git pull --ff')" "$WORK")"
for w in --abort --abo; do
  check "git rebase $w on main -> allow" allow \
    "$(decision_for "$(bash_cmd "git rebase $w")" "$WORK")"
  check "git merge $w on main -> allow" allow \
    "$(decision_for "$(bash_cmd "git merge $w")" "$WORK")"
done
#      `--qu` is both `--quiet` and `--quit` to rebase.
check "git rebase --qu on main (ambiguous) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git rebase --qu')" "$WORK")"
#      cherry-pick expands nothing: `--abort` runs and `--abo` prints usage.
check "git cherry-pick --abort on main -> allow" allow \
  "$(decision_for "$(bash_cmd 'git cherry-pick --abort')" "$WORK")"
check "git cherry-pick --abo on main (not an option) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git cherry-pick --abo')" "$WORK")"
git -C "$WORK" checkout -q claude/x

# 16. Inline-config escape hatch blocks auto-allow but not a protective ask.
check "git -c pager log -> none (defer, not allow)" none \
  "$(decision_for "$(bash_cmd 'git -c core.pager=cat log')" "$WORK")"
#     The same config set from the environment, which git reads the way it
#     reads `-c` (Q305).
for e in 'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=cat' \
         "GIT_CONFIG_PARAMETERS='core.pager=cat'"; do
  check "$e git log -> none (defer, not allow)" none \
    "$(decision_for "$(bash_payload "$e git log")" "$WORK")"
done
#     Any variable outside the data git and gh only read withdraws the allow
#     the same way (Q332): it may name a program git runs, and those have no
#     end, so the safe set is the one named and `FOO=1` defers with the rest.
for e in "GIT_EXTERNAL_DIFF='echo x'" "GIT_SSH_COMMAND='echo x'" 'GIT_SSH=x' \
         'GIT_ASKPASS=x' "GIT_PAGER='echo x'" "PAGER='echo x'" \
         "GIT_SEQUENCE_EDITOR='sed -i x'" 'GIT_EDITOR+=true' 'GIT_EXEC_PATH=/x' \
         'PATH=/x' 'HOME=/x' 'XDG_CONFIG_HOME=/x' 'LD_PRELOAD=/x.so' \
         'DYLD_INSERT_LIBRARIES=/x.dylib' 'FOO=1' 'env GIT_EXTERNAL_DIFF=x' \
         'sudo GIT_SSH_COMMAND=x'; do
  check "$e git log -> none (defer, not allow)" none \
    "$(decision_for "$(bash_payload "$e git log")" "$WORK")"
done
check "GH_PAGER='echo x' gh pr view 1 -> none" none \
  "$(decision_for "$(bash_payload "GH_PAGER='echo x' gh pr view 1")" "$WORK")"
#     The data git reads, a guard's own override, and an editor or pager set
#     to a no-op keep the allow; the last is the idiom sessions actually set.
for c in 'TZ=UTC git log' 'LC_ALL=C git log' 'LANG=C git log' \
         'GIT_AUTHOR_DATE=2026-01-01 git commit -m x' 'GIT_PAGER=cat git log' \
         'EXIT_STATUS_GUARD_OVERRIDE=why git log' \
         'GIT_EDITOR=true git commit --amend' \
         'GIT_SEQUENCE_EDITOR=: git rebase -i HEAD~1' 'GH_PAGER=cat gh pr view 1' \
         'GH_HOST=github.com gh pr view 1'; do
  check "$c -> allow" allow "$(decision_for "$(bash_payload "$c")" "$WORK")"
done
git -C "$WORK" checkout -q main
check "git -c k=v commit on main -> ask (still gated)" ask \
  "$(decision_for "$(bash_cmd 'git -c user.name=x commit -m y')" "$WORK")"
check "GIT_EXTERNAL_DIFF=x git commit on main -> ask (still gated)" ask \
  "$(decision_for "$(bash_cmd 'GIT_EXTERNAL_DIFF=x git commit -m y')" "$WORK")"
git -C "$WORK" checkout -q claude/x

# 17. Read-only gh allowlist; gh mutations defer to the normal flow.
check "gh pr list -> allow" allow \
  "$(decision_for "$(bash_cmd 'gh pr list')" "$WORK")"
check "gh pr view 1 -> allow" allow \
  "$(decision_for "$(bash_cmd 'gh pr view 1')" "$WORK")"
check "gh repo view -> allow" allow \
  "$(decision_for "$(bash_cmd 'gh repo view')" "$WORK")"
check "gh status && git status -> allow" allow \
  "$(decision_for "$(bash_cmd 'gh pr list && git status')" "$WORK")"
check "gh pr create -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'gh pr create --fill')" "$WORK")"
# 17b. Read-only gh reads added to the allowlist (run watch / search / list-view).
for c in "gh run watch 123" "gh run watch 123 --exit-status" \
         "gh search prs --state open" "gh search code foo" \
         "gh repo list karlkfi" "gh secret list" "gh variable list" \
         "gh ruleset list" "gh ruleset view 1" "gh cache list" \
         "gh label list" "gh gist list" "gh gist view abc"; do
  check "readonly gh: $c -> allow" allow "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
# gh mutations that are NOT in the allowlist still defer (outward-facing writes).
# The pr forms carry `--repo` because they are in GH_PIN_REQUIRED and would
# otherwise deny on that account; what this block asserts is the tier BEHIND the
# pin check, so the pin has to be satisfied for the assertion to mean anything.
# The unpinned spellings are asserted in their own section below.
for c in "gh run rerun 123" "gh run cancel 123" "gh workflow run ci.yml" \
         "gh pr merge 5 --repo o/n" "gh pr comment 5 --repo o/n --body hi" \
         "gh secret set X" \
         "gh release download v1"; do
  check "gh mutation: $c -> none (defer)" none "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
#      `--delete-branch` on a MERGE defers with it. The merge lands the work on
#      the base branch before the delete runs, so the delete adds no risk beyond
#      the merge -- and escalating it to `ask` while `gh pr merge` defers
#      overrode the user's own settings for the safer of the two spellings.
#      Crossed against `gh pr close`, where the work was never merged, below.
for c in "gh pr merge 5 --repo o/n --delete-branch" "gh pr merge 5 --repo o/n -d" \
         "gh pr merge 5 --repo o/n --squash --delete-branch"; do
  check "gh pr merge + delete: $c -> none (defer)" none \
    "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done

# 17c. `gh api` is classified by HTTP method: a default/explicit GET reads (allow);
#      a write method or a request body (--field/--raw-field/--input) defers.
for c in "gh api repos/o/r" "gh api repos/o/r --jq .name" \
         "gh api -H Accept:x repos/o/r" "gh api repos/o/r --paginate" \
         "gh api -X GET repos/o/r/issues" "gh api --method GET user"; do
  check "gh api GET: $c -> allow" allow "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
for c in "gh api -X POST repos/o/r/issues" "gh api --method=PATCH repos/o/r" \
         "gh api repos/o/r -f title=x" \
         "gh api repos/o/r -F n=1" "gh api repos/o/r --field title=x" \
         "gh api --input body.json repos/o/r" "gh api graphql -f query=x"; do
  check "gh api write: $c -> none (defer)" none "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
# A non-repo, non-ref, non-label DELETE via the API still defers (e.g. unfollow,
# or a sub-resource path that isn't an exact `repos/{o}/{r}`).
for c in "gh api -X DELETE user/following/x" \
         "gh api -X DELETE repos/o/r/issues/comments/1"; do
  check "gh api other delete: $c -> none (defer)" none "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
# 17d. Destructive gh deletes/disables are escalated to ask (mirrors the git
#      destructive tier: `git branch -D` / `git push --delete`). Branch: the api
#      refs endpoint (all method spellings) and `--delete-branch`/`-d` on pr
#      merge/close. Resource: native `gh <sub> delete` subcommands
#      (repo/label/release/secret/variable/gist/cache, the `release delete-asset`
#      form, plus the `remove` alias for secret/variable and `gh workflow
#      disable`), a label/repo delete via
#      the api, and a repo delete via the api refs/labels/repos endpoints.
check_text "gh pr close --delete-branch reason says the work was never merged" has \
  "work was never merged" \
  "$(reason_for "$(bash_cmd 'gh pr close 5 --repo o/n --delete-branch')" "$WORK")"
for c in "gh api -X DELETE repos/o/r/git/refs/heads/feature-x" \
         "gh api -XDELETE repos/o/r/git/refs/heads/main" \
         "gh api --method DELETE repos/o/r/git/refs/tags/v1" \
         "gh pr close 5 --repo o/n --delete-branch" "gh pr close 5 --repo o/n -d" \
         "gh repo delete owner/repo" "gh repo delete owner/repo --yes" \
         "gh label delete bug" "gh label delete bug --yes" \
         "gh release delete v1 --repo o/n" "gh release delete v1 --repo o/n --yes" \
         "gh release delete-asset v1 file.zip --repo o/n" \
         "gh secret delete TOKEN" "gh secret remove TOKEN" \
         "gh variable delete VAR" "gh variable remove VAR" \
         "gh gist delete abc123" "gh cache delete 42" "gh cache delete --all" \
         "gh workflow disable ci.yml" \
         "gh api -XDELETE repos/o/r/labels/bug" \
         "gh api -X DELETE repos/o/r/labels/wont%20fix" \
         "gh api -X DELETE repos/o/r" "gh api -XDELETE /repos/o/r"; do
  check "gh destructive delete: $c -> ask" ask "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done

# 17e. A gh write naming a pull request, issue or release by an identifier that
#      exists in every repository DENIES without `--repo`/`-R` (GH_PIN_REQUIRED
#      / 'deny-unpinned'). gh resolves the repository from the process's working
#      directory, which drifts between calls and which the hook cannot see, so
#      the wrong target is a silent success against another repository.
for c in "gh pr edit 158 --body-file b.md" "gh pr merge 5" "gh pr comment 5 --body hi" \
         "gh pr review 5 --approve" "gh pr close 5" "gh pr reopen 5" "gh pr ready 5" \
         "gh issue edit 42 --title x" "gh issue close 42" "gh issue comment 42 --body hi" \
         "gh issue delete 42" "gh issue transfer 42 o/n" \
         "gh release edit v1 --notes x" "gh release upload v1 a.zip"; do
  check "gh unpinned: $c -> deny" deny "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
#      All four spellings gh accepts satisfy it, and each has to be listed: the
#      glued short form is the one a parser written for the long form drops.
for c in "gh pr edit 158 --repo o/n" "gh pr edit 158 --repo=o/n" \
         "gh pr edit 158 -R o/n" "gh pr edit 158 -Ro/n"; do
  check "gh pinned: $c -> none (defer)" none "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
#      An empty value is not a pin -- gh falls back to the directory exactly as
#      if the flag were absent, so accepting it would be a spelling that turns
#      the guard off. This is the control that makes the four above mean
#      "named a repository" rather than "contained the characters --repo".
check "gh unpinned: --repo= with no value -> deny" deny \
  "$(decision_for "$(bash_cmd 'gh pr edit 158 --repo=')" "$WORK")"
check "gh unpinned: bare --repo at end of args -> deny" deny \
  "$(decision_for "$(bash_cmd 'gh pr edit 158 --repo')" "$WORK")"
#      Controls on the other side: the pin check must not reach a read, a write
#      whose identifier does NOT collide across repositories (a run id is
#      effectively repo-unique; a create needs a branch the other repo lacks, so
#      both fail loudly in the wrong repo), or a destructive form whose own
#      subject is a repo-qualified name.
for c in "gh pr view 158" "gh pr list" "gh pr checks 158" "gh issue view 42"; do
  check "gh pin check skips reads: $c -> allow" allow \
    "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
for c in "gh pr create --title x --body y" "gh run rerun 1234567890" \
         "gh run cancel 1234567890" "gh workflow run ci.yml"; do
  check "gh pin check skips non-colliding: $c -> none (defer)" none \
    "$(decision_for "$(bash_cmd "$c")" "$WORK")"
done
#      Crossed against the destructive tier, which is the cell the ordering
#      decides: unpinned denies ON THE PIN even though the form is also
#      destructive, because "do you mean to delete this" cannot be answered
#      while which repository it lands in is unknown -- a human approving that
#      prompt would be approving the wrong thing. Pinned, the same command
#      reaches the destructive `ask` it had before.
check "gh unpinned+destructive: release delete -> deny" deny \
  "$(decision_for "$(bash_cmd 'gh release delete v1')" "$WORK")"
check "gh pinned+destructive: release delete --repo -> ask" ask \
  "$(decision_for "$(bash_cmd 'gh release delete v1 --repo o/n')" "$WORK")"
check_text "gh unpinned+destructive reason names the pin, not the deletion" has \
  "no \`--repo\` says which one is meant" \
  "$(reason_for "$(bash_cmd 'gh release delete v1')" "$WORK")"
#      It denies in every permission mode, interactive included -- that is what
#      separates a DENY_ROUTES verdict from an `ask` that `confirm()` upgrades.
#      The `auto` control is the half a suite is likely to skip: without it the
#      fixtures pass with this as an ordinary ask.
for m in auto dontAsk bypassPermissions; do
  check "[$m] gh unpinned pr edit -> deny" deny \
    "$(decision_for "$(push_mode 'gh pr edit 158 --body x' "$m")" "$WORK")"
done
#      The break-glass does NOT lift it, and the denial stays silent about the
#      prefix -- `--repo` is the fix and is always available, so advertising an
#      override would route around the one thing being asked for. (`$OVR` is
#      defined with the override section further down; spelled out here.)
gh_ovr="BRANCH_GUARD_OVERRIDE='meant this repo' gh pr edit 158 --body x"
check "override does not lift gh unpinned -> deny" deny \
  "$(decision_for "$(bash_payload "$gh_ovr")" "$WORK")"
check_text "gh unpinned deny stays silent about the prefix" lacks \
  "BRANCH_GUARD_OVERRIDE" \
  "$(reason_for "$(bash_payload "$gh_ovr")" "$WORK")"
check_text "gh unpinned deny routes to --repo" has \
  "re-run it with \`--repo" \
  "$(reason_for "$(bash_cmd 'gh pr edit 158 --body x')" "$WORK")"
check_prefix "gh unpinned deny carries the guard prefix" "branch-guard: " \
  "$(reason_for "$(bash_cmd 'gh pr edit 158 --body x')" "$WORK")"
#      The all-segments rule holds over it: a deny outranks a plain ask chained
#      ahead of it, so the pin cannot be smuggled past by pairing.
check "gh unpinned chained after a git ask -> deny" deny \
  "$(decision_for "$(bash_cmd 'git log ; gh pr edit 158 --body x')" "$WORK")"

# 18. Shell-substitution bypass guard: a would-be `allow` defers when a raw
#     token hides a command the classifier never sees (command/process
#     substitution, unrecognized operator runs). Single-quote the command so
#     the test shell doesn't expand the substitutions itself.
check "backtick cmd-subst -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status `touch PWNED`')" "$WORK")"
check "|& into a non-git segment -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status |& touch PWNED')" "$WORK")"
check "process-subst <( ) -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status <(touch PWNED)')" "$WORK")"
check "process-subst >( ) -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status >(touch PWNED)')" "$WORK")"
check 'cmd-subst in quoted arg -> none (defer)' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m \"$(touch PWNED)\""}}' "$WORK")"
# Subtler: substitution in a redirect TARGET. command_segments drops the
# redirect operator and its target, so the check must run over the RAW tokens.
check "cmd-subst in redirect target -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git diff > `evil`')" "$WORK")"
# Already-correct defers stay deferring (these split into a non-git segment).
check "\$(...) splits into a segment -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status $(touch x)')" "$WORK")"
check "; separator -> none (defer)" none \
  "$(decision_for "$(bash_cmd 'git status; touch x')" "$WORK")"

# ---------------------------------------------------------------------------
# 18b. Pure-substitution registry: a quoted `$(…)` / backtick substitution whose
#      inner command is a recognized pure/read-only one (PURE_SUBSTITUTIONS)
#      does NOT drop an otherwise-auto-approvable git/gh chain to defer, while
#      any other substitution keeps deferring. Payloads are built by hand (the
#      commands carry double quotes, which bash_cmd doesn't escape) and are
#      single-quoted so the test shell never expands the substitutions.
git -C "$WORK" checkout -q claude/x
# Pure substitution inside a quoted arg -> the chain still auto-approves.
check 'gh pr view "$(git branch --show-current)" -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"gh pr view \"$(git branch --show-current)\""}}' "$WORK")"
check 'git -C "$(git rev-parse --show-toplevel)" status -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git -C \"$(git rev-parse --show-toplevel)\" status"}}' "$WORK")"
check 'git log "$(pwd)" -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log \"$(pwd)\""}}' "$WORK")"
# Backtick spelling and trailing literal text after the substitution both allow.
check 'git log "`pwd`" (backtick) -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log \"`pwd`\""}}' "$WORK")"
check 'git -C "$(git rev-parse --show-toplevel)/sub" status -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git -C \"$(git rev-parse --show-toplevel)/sub\" status"}}' "$WORK")"
# A non-registry substitution still defers (only the tiny registry is exempt).
check 'git log "$(git status)" -> none (not in registry)' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log \"$(git status)\""}}' "$WORK")"
# An appended command, an inner redirect, or a pure+impure pair keep deferring —
# the structural match rejects anything but the exact pure command.
check 'git commit -m "$(git branch --show-current; touch PWNED)" -> none' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m \"$(git branch --show-current; touch PWNED)\""}}' "$WORK")"
check 'git log "$(git rev-parse --show-toplevel > f)" -> none (inner redirect)' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log \"$(git rev-parse --show-toplevel > f)\""}}' "$WORK")"
check 'git commit -m "$(pwd)$(touch PWNED)" -> none (pure + impure)' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m \"$(pwd)$(touch PWNED)\""}}' "$WORK")"
# A pure substitution never overrides a protective ask: commit on main still asks.
git -C "$WORK" checkout -q main
check 'git commit -m "$(pwd)" on main -> ask' ask \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git commit -m \"$(pwd)\""}}' "$WORK")"
git -C "$WORK" checkout -q claude/x
# A `cd` to the tree's own root is followed (Q347) and lands where `cd .` does;
# a non-git segment still can't ride along beside a pure substitution.
check 'cd "$(git rev-parse --show-toplevel)" && git status -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"cd \"$(git rev-parse --show-toplevel)\" && git status"}}' "$WORK")"
check 'ls "$(pwd)" && git status -> none' none \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"ls \"$(pwd)\" && git status"}}' "$WORK")"

# ---------------------------------------------------------------------------
# 19. Pipe to a pure read-only filter: a recognized-safe git/gh segment piped
#     into a pager/formatter (head/tail/wc/…) stays `allow` instead of
#     deferring. A filter with a file positional, a write option, a non-filter
#     program, or no git/gh segment at all does NOT ride along.
check "git log | head -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log | head')" "$WORK")"
check "gh pr checks | head -20 -> allow" allow \
  "$(decision_for "$(bash_cmd 'gh pr checks 123 | head -20')" "$WORK")"
check "git diff --stat | tail -n 5 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git diff --stat | tail -n 5')" "$WORK")"
check "git log | wc -l -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log | wc -l')" "$WORK")"
check "git commit | head on feature -> allow" allow \
  "$(decision_for "$(bash_cmd 'git commit -m x | head')" "$WORK")"
# Protective ask still wins over a trailing read filter.
git -C "$WORK" checkout -q main
check "git commit | head on main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x | head')" "$WORK")"
git -C "$WORK" checkout -q claude/x
# A read filter alone (no git/gh segment) keeps deferring.
check "head -5 (no git) -> none" none \
  "$(decision_for "$(bash_cmd 'head -5')" "$WORK")"
check "cat somefile (no git) -> none" none \
  "$(decision_for "$(bash_cmd 'cat somefile')" "$WORK")"
# A filter with a file positional reads a file (workspace-guard's domain) -> defer.
check "git log | cat file.txt -> none" none \
  "$(decision_for "$(bash_cmd 'git log | cat file.txt')" "$WORK")"
check "git log | sort big.txt -> none" none \
  "$(decision_for "$(bash_cmd 'git log | sort big.txt')" "$WORK")"
# A filter that can WRITE never rides along.
check "git log | sort -o out -> none" none \
  "$(decision_for "$(bash_cmd 'git log | sort -o out')" "$WORK")"
check "git log | sort -oout (attached) -> none" none \
  "$(decision_for "$(bash_cmd 'git log | sort -oout')" "$WORK")"
check "git log | sed -i s/a/b/ file -> none" none \
  "$(decision_for "$(bash_cmd 'git log | sed -i s/a/b/ file')" "$WORK")"
check "git status | tee out -> none" none \
  "$(decision_for "$(bash_cmd 'git status | tee out')" "$WORK")"
# A trailing non-filter command after a filter still can't ride along.
check "git log | head; rm -rf x -> none" none \
  "$(decision_for "$(bash_cmd 'git log | head ; rm -rf x')" "$WORK")"

# ---------------------------------------------------------------------------
# 20. fd redirects (`2>&1`, `2>/dev/null`, `1>out`). shlex lexes `2>&1` as the
#     three tokens `2`, `>&`, `1`; the segmenter must recognize `>&`/`<&` as
#     redirect operators AND drop the single-digit fd prefix, so the redirect
#     isn't read as command positionals (the bug: `2` looked like a refspec).
check "git push origin HEAD 2>&1 | tail -5 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git push -u origin HEAD 2>&1 | tail -5')" "$WORK")"
check "git status 2>&1 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status 2>&1')" "$WORK")"
check "git log 2>/dev/null -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log 2>/dev/null')" "$WORK")"
# A real-file target (not /dev/null or an fd dup) is a write side-effect: the
# single-digit fd prefix is still dropped, but the would-be allow is downgraded
# to defer by the redirect-write awareness (see section 21).
check "git log 1>out 2>err -> none (writes real files)" none \
  "$(decision_for "$(bash_cmd 'git log 1>out 2>err')" "$WORK")"
# `>&2` with no fd prefix means redirect stdout to stderr — no positional dropped.
check "git push origin HEAD >&2 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git push origin HEAD >&2')" "$WORK")"
# A multi-digit numeric branch name is NOT an fd prefix; it stays a refspec, so
# pushing it (not the worktree branch) still asks under the strict policy.
check "git push origin 123 >log (branch, not fd) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git push origin 123 >log')" "$WORK")"
# `&>`/`&>>` can't take an fd prefix in bash, so a single digit before them is a
# real argument (refspec), not an fd — pushing branch `2` still asks.
check "git push origin 2 &>log (branch, not fd) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git push origin 2 &>log')" "$WORK")"
# But a single-digit fd before an fd-accepting operator IS dropped (&>1 here is
# the &> redirect to a file named 1; the redirect to /dev/null is the common form).
check "git log &>/dev/null -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log &>/dev/null')" "$WORK")"
# A redirect doesn't weaken a protective ask.
check "git push origin main 2>&1 -> ask" ask \
  "$(decision_for "$(bash_cmd 'git push origin main 2>&1')" "$WORK")"
check "git clean -fd 2>&1 -> ask" ask \
  "$(decision_for "$(bash_cmd 'git clean -fd 2>&1')" "$WORK")"

# ---------------------------------------------------------------------------
# 21. Redirect-write awareness (hardening). An output redirect to a real FILE is
#     a write side-effect the classifier can't see (`git log --format=… > f`
#     writes possibly-attacker-influenced content), so a would-be `allow` is
#     downgraded to defer. Redirects to /dev/null or a standard stream, and fd
#     duplications (`2>&1`), create no file and keep allowing.
check "git log > realfile -> none (write downgrade)" none \
  "$(decision_for "$(bash_cmd 'git log > out.txt')" "$WORK")"
check "git diff >> realfile -> none (write downgrade)" none \
  "$(decision_for "$(bash_cmd 'git diff >> out.txt')" "$WORK")"
check "git log --format > realfile -> none (the write primitive)" none \
  "$(decision_for "$(bash_cmd 'git log --format=%s -1 > pwned')" "$WORK")"
check "git status 2>realfile -> none (stderr to file)" none \
  "$(decision_for "$(bash_cmd 'git status 2>err.txt')" "$WORK")"
# Discard / standard-stream targets create no file -> still allow.
check "git log >/dev/null -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log >/dev/null')" "$WORK")"
check "git log >/dev/stdout -> allow" allow \
  "$(decision_for "$(bash_cmd 'git log >/dev/stdout')" "$WORK")"
# A file-writing redirect must NOT weaken a protective ask.
check "git clean -fd > out -> ask (write doesn't weaken ask)" ask \
  "$(decision_for "$(bash_cmd 'git clean -fd > out.txt')" "$WORK")"
# A bare redirect with no command writes a file -> it blocks the chain.
check "> out ; git status -> none (bare write blocks)" none \
  "$(decision_for "$(bash_cmd '> out.txt ; git status')" "$WORK")"

# ---------------------------------------------------------------------------
# 22. Benign label/no-op segments (echo/printf/true/false/:). With no
#     file-writing redirect and no shell substitution these are side-effect-free
#     (stdout / exit status only), so one may ride along after a recognized-safe
#     git/gh segment — keeping an all-git chain with a label line auto-approved.
check 'git log ; echo label ; git status -> allow' allow \
  "$(decision_for '{"tool_name":"Bash","tool_input":{"command":"git log --oneline -1 ; echo \"---\" ; git status"}}' "$WORK")"
check "git status && echo done -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status && echo done')" "$WORK")"
check "git status ; printf -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status ; printf hello')" "$WORK")"
check "git status ; true -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status ; true')" "$WORK")"
check "git status ; : -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status ; :')" "$WORK")"
check "git fetch || echo failed -> allow" allow \
  "$(decision_for "$(bash_cmd 'git fetch || echo failed')" "$WORK")"
# A benign-only command (no git/gh segment) still defers.
check "echo hi (no git) -> none" none \
  "$(decision_for "$(bash_cmd 'echo hi')" "$WORK")"
check "echo hi ; true (no git) -> none" none \
  "$(decision_for "$(bash_cmd 'echo hi ; true')" "$WORK")"
# An echo that writes a file is NOT benign (redirect) -> defer.
check "git status ; echo evil > f -> none (echo write)" none \
  "$(decision_for "$(bash_cmd 'git status ; echo evil > pwned')" "$WORK")"
# echo to /dev/null is harmless and rides along.
check "git status ; echo x >/dev/null -> allow" allow \
  "$(decision_for "$(bash_cmd 'git status ; echo x >/dev/null')" "$WORK")"
# Substitution inside a benign segment still downgrades the whole command.
check 'git status ; echo $(rm) -> none (subst)' none \
  "$(decision_for "$(bash_cmd 'git status ; echo $(rm -rf x)')" "$WORK")"
# A real non-git command still can't ride along behind a benign one.
check "git status && echo done && rm -rf foo -> none" none \
  "$(decision_for "$(bash_cmd 'git status && echo done && rm -rf foo')" "$WORK")"
# A benign segment must NOT weaken a protective ask.
check "git clean -fd ; echo done -> ask" ask \
  "$(decision_for "$(bash_cmd 'git clean -fd ; echo done')" "$WORK")"

# ---------------------------------------------------------------------------
# 23. Heredoc bodies are treated as opaque data, not command segments. A body
#     (a quoted delimiter is always inert; an unquoted one with no substitution)
#     is dropped before lexing, so an all-git chain wrapping a heredoc stays
#     auto-approved instead of deferring on the body's foreign-looking lines.
#     The operator line and anything after the terminator still classify.
git -C "$WORK" checkout -q claude/x
# A quoted-delimiter body whose lines look like foreign segments (&&/;/rm) is
# inert data -> the commit auto-approves.
check "commit + quoted heredoc (foreign-looking body) -> allow" allow \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<'"'"'EOF'"'"'\nfeat: x\n\n- a && b ; rm -rf /\nEOF')")" "$WORK")"
# An unquoted delimiter with a plain body (no expansion vectors) also strips.
check "commit + unquoted heredoc (plain body) -> allow" allow \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<EOF\nfeat: x\nEOF')")" "$WORK")"
# A <<- heredoc with a tab-indented terminator strips too.
check "commit + <<- heredoc (indented terminator) -> allow" allow \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<-'"'"'EOF'"'"'\n\tbody\n\tEOF')")" "$WORK")"
# A command after the terminator still classifies: a push to main asks.
check "heredoc body then push origin main -> ask" ask \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<'"'"'EOF'"'"'\nmsg\nEOF\ngit push origin main')")" "$WORK")"
# A real trailing command after the terminator can't ride along -> defer.
check "heredoc body then rm -> none" none \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<'"'"'EOF'"'"'\nmsg\nEOF\nrm -rf foo')")" "$WORK")"
# SECURITY: an UNQUOTED body with a command substitution the shell would run is
# NOT stripped (left in the stream) -> the substitution guard defers.
check "unquoted heredoc body with substitution -> none (defer)" none \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<EOF\n$(touch PWNED)\nEOF')")" "$WORK")"
# A QUOTED delimiter suppresses expansion, so the same body is inert -> allow.
check "quoted heredoc body with substitution (inert) -> allow" allow \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<'"'"'EOF'"'"'\n$(touch PWNED)\nEOF')")" "$WORK")"
# A heredoc feeding a NON-git command (body full of git-looking text) has no
# git/gh segment once stripped -> defer (no false-positive prompt).
check "cat heredoc with git-looking body -> none (defer)" none \
  "$(decision_for "$(bash_payload "$(printf 'cat <<'"'"'EOF'"'"'\ngit push origin main\nEOF')")" "$WORK")"
# An unterminated heredoc is left unchanged (fail safe): the body lexes and the
# chain defers rather than silently allowing.
check "unterminated heredoc -> none (defer)" none \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<EOF\nbody with no terminator line')")" "$WORK")"
# A commit wrapping a heredoc on main still asks (protected branch).
git -C "$WORK" checkout -q main
check "commit + heredoc on main -> ask" ask \
  "$(decision_for "$(bash_payload "$(printf 'git commit -F- <<'"'"'EOF'"'"'\nmsg\nEOF')")" "$WORK")"
git -C "$WORK" checkout -q claude/x

# 24. `git branch` scoped to what the session owns, not to the verb. A target is
#     in bounds when it is recoverable (tip reachable from a remote-tracking ref
#     or main) and private (not protected). The probes can only ever relax a
#     would-be `ask` into an `allow`, so every case they can't answer for --
#     a branch that doesn't exist, a foreign repo -- keeps asking.
#
#     Fixture branches: `merged` sits at main's tip (recoverable via
#     refs/heads/main); `orphan` carries a commit reachable from nothing else.
git -C "$WORK" branch merged
git -C "$WORK" checkout -q -b orphan
git -C "$WORK" commit -q --allow-empty -m "unreachable work"
git -C "$WORK" checkout -q claude/x

#     `pushed` carries a commit main can't reach, recoverable only because a
#     remote-tracking ref holds it — the case the whole model turns on, and the
#     one a repo with no remote would otherwise never exercise.
git -C "$WORK" checkout -q -b pushed
git -C "$WORK" commit -q --allow-empty -m "work that survives on the remote"
git -C "$WORK" update-ref refs/remotes/origin/pushed \
  "$(git -C "$WORK" rev-parse pushed)"
git -C "$WORK" checkout -q claude/x

#     Non-force spellings need no probe: git enforces the same check itself.
check "git branch -d (git refuses unmerged) -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -d merged')" "$WORK")"
check "git branch -d on an unmerged branch -> allow (git refuses it)" allow \
  "$(decision_for "$(bash_cmd 'git branch -d orphan')" "$WORK")"

#     Shared and recoverable are INDEPENDENT questions, and git only enforces
#     the second one. `-d` can't orphan commits, but it still drops the local
#     ref, so a protected target asks either way. This crossing -- a non-force
#     spelling against a protected branch -- is the gap that let `git branch -d
#     main` auto-approve: every protected assertion used a force spelling, and
#     every non-force case named an unprotected branch.
check "git branch -d protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -d main')" "$WORK")"
check "git branch --delete protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch --delete main')" "$WORK")"
#     Same for a branch protected only by configuration -- otherwise the
#     BRANCH_GUARD_PROTECTED_BRANCHES set is bypassable by lowercasing a flag.
#     The unset control is what makes the pair mean anything: without it the
#     `ask` below could come from anywhere, and a `-d` that asked unconditionally
#     would pass too.
check "[unset] git branch -d release/1.2 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -d release/1.2')" "$WORK")"
check "[configured] git branch -d release/1.2 -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -d release/1.2')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=release/*')"
#     The same crossing on every remaining verb. `-d`/`-D`/`-m`/`-f` had it;
#     `-M`, `-c`, and `-C` did not, so three of the seven forms that can name a
#     protected target were asserted nowhere. One shared check covers them all
#     now, and these pin that it does -- a per-verb check is what let the
#     orderings drift apart in the first place.
check "git branch -m onto protected (non-force) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -m merged main')" "$WORK")"
check "git branch -M onto protected (force move) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -M merged main')" "$WORK")"
check "git branch -c onto protected (copy) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -c merged main')" "$WORK")"
check "git branch -C onto protected (force copy) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -C merged main')" "$WORK")"
check "git branch -m rename -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -m orphan renamed')" "$WORK")"
check "git branch -c copy -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -c orphan copy')" "$WORK")"

#     Force delete: recoverable target allows, orphaning target asks.
check "git branch -D recoverable -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -D merged')" "$WORK")"
check "git branch -D irrecoverable -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D orphan')" "$WORK")"
check "git branch -D of several, one irrecoverable -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D merged orphan')" "$WORK")"
check "git branch -D protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D main')" "$WORK")"
#     Unreachable from main, but the remote still has it.
check "git branch -D recoverable via remote-tracking ref -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -D pushed')" "$WORK")"
#     `-r` deletes the local cache of a remote ref; a fetch restores it.
check "git branch -rD remote-tracking ref -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -rD origin/pushed')" "$WORK")"
#     `-d --force` is `-D` spelled long, so force must be read from the whole
#     flag set -- reading only the letter `d` would auto-approve a real delete.
check "git branch -d --force irrecoverable -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -d --force orphan')" "$WORK")"
check "git branch --delete --force recoverable -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch --delete --force merged')" "$WORK")"

#     A surviving tip is not the only way a delete can be in bounds. A scratch
#     branch that merged an integration ref to see what would happen
#     (`switch -c tmp; merge origin/main`) has an unreachable tip precisely
#     BECAUSE it merged -- the merge commit is new -- while what it orphans is
#     that one commit and nothing else. Re-running the merge is what separates
#     "only a merge" from "nothing original": a hand-resolved conflict lives in
#     the merge's tree and nowhere else, so a merge that does not reproduce
#     keeps asking.
#
#     `side1`/`side2` are recoverable via remote-tracking refs, so every merge
#     below orphans only itself and the fixtures differ in the one property
#     under test.
git -C "$WORK" checkout -q -b side1 main
printf 'one\n' > "$WORK/side1.txt"
git -C "$WORK" add side1.txt
git -C "$WORK" commit -q -m "side one"
git -C "$WORK" update-ref refs/remotes/origin/side1 \
  "$(git -C "$WORK" rev-parse side1)"
git -C "$WORK" checkout -q -b side2 main
printf 'two\n' > "$WORK/side2.txt"
git -C "$WORK" add side2.txt
git -C "$WORK" commit -q -m "side two"
git -C "$WORK" update-ref refs/remotes/origin/side2 \
  "$(git -C "$WORK" rev-parse side2)"

#     `testmerge` is the reported case: a clean two-parent merge of recoverable
#     refs. `testmerge-plus` adds a commit of its own on top, so the delete
#     orphans something no merge can account for.
git -C "$WORK" checkout -q -b testmerge pushed
git -C "$WORK" merge -q --no-edit side1
git -C "$WORK" checkout -q -b testmerge-plus testmerge
git -C "$WORK" commit -q --allow-empty -m "work only this branch has"

#     `resolved` merges a genuine conflict and settles it by hand, so its tree
#     is authored work that exists in no parent. `octo` has three parents, which
#     `git merge-tree` cannot re-run at all.
git -C "$WORK" checkout -q -b clash-a main
printf 'a\n' > "$WORK/shared.txt"
git -C "$WORK" add shared.txt
git -C "$WORK" commit -q -m "clash a"
git -C "$WORK" update-ref refs/remotes/origin/clash-a \
  "$(git -C "$WORK" rev-parse clash-a)"
git -C "$WORK" checkout -q -b clash-b main
printf 'b\n' > "$WORK/shared.txt"
git -C "$WORK" add shared.txt
git -C "$WORK" commit -q -m "clash b"
git -C "$WORK" update-ref refs/remotes/origin/clash-b \
  "$(git -C "$WORK" rev-parse clash-b)"
git -C "$WORK" checkout -q -b resolved clash-a
git -C "$WORK" merge --no-edit clash-b >/dev/null 2>&1 || true
printf 'resolved by hand\n' > "$WORK/shared.txt"
git -C "$WORK" add shared.txt
git -C "$WORK" commit -q --no-edit
git -C "$WORK" checkout -q -b octo pushed
git -C "$WORK" merge -q --no-edit side1 side2
git -C "$WORK" checkout -q claude/x

check "git branch -D a scratch test-merge -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -D testmerge')" "$WORK")"
check "git branch -D a test-merge carrying its own commit -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D testmerge-plus')" "$WORK")"
check "git branch -D a hand-resolved merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D resolved')" "$WORK")"
check "git branch -D an octopus merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D octo')" "$WORK")"
#     Reproducible and shared are independent, and only the second is the
#     plugin's to judge -- so the proof must not reach past the protected check.
#     The allow above is this pair's unset control.
check "[configured] git branch -D a scratch test-merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D testmerge')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=testmerge')"
#     The unattended mode is what the widening exists for: the reported session
#     had no way to answer. Its other half is the `-D orphan` deny below.
check "[dontAsk] git branch -D a scratch test-merge -> allow" allow \
  "$(decision_for "$(push_mode 'git branch -D testmerge' 'dontAsk')" "$WORK")"

#     The reset side of the same tier, on the same fixtures so the pair reads
#     side by side. What the merge probe establishes is about a ref MOVE, so the
#     verb it covered was an accident of its one caller: `testmerge` in this
#     exact state answered `allow` to `git branch -D` and `deny` to
#     `git reset --hard`. Crossed the same two ways as the delete, since a
#     relaxation that reached past the protected check or stopped short of the
#     unanswerable mode would be a different contract.
git -C "$WORK" checkout -q testmerge
check "git reset --hard on a scratch test-merge -> allow" allow \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
check "[dontAsk] git reset --hard on a scratch test-merge -> allow" allow \
  "$(decision_for "$(push_mode 'git reset --hard HEAD~1' 'dontAsk')" "$WORK")"
check "[configured] git reset --hard on a scratch test-merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=testmerge')"
#     Each negative orphans something the probe cannot account for, so each
#     keeps its deny. Without them the relaxation would read as "an unreachable
#     tip is fine after all", which is the opposite of what it proves.
git -C "$WORK" checkout -q testmerge-plus
check "git reset --hard on a test-merge carrying its own commit -> deny" deny \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
git -C "$WORK" checkout -q resolved
check "git reset --hard on a hand-resolved merge -> deny" deny \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
git -C "$WORK" checkout -q octo
check "git reset --hard on an octopus merge -> deny" deny \
  "$(decision_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
#     What survives both questions really did lose content, and a scratch branch
#     that never opened a pull request is half of that set -- `gh pr view`
#     returns nothing there, which is the other answer rather than a failed
#     check. A reason naming only the squash case routes half the denies it
#     prints, so assert both halves and the command that reads the loss.
merge_deny_reason="$(reason_for "$(bash_cmd 'git reset --hard HEAD~1')" "$WORK")"
check_text "the surviving deny keeps the squash check" has \
  'gh pr view' "$merge_deny_reason"
check_text "the surviving deny says what no pull request means" has \
  'No pull request is the other answer' "$merge_deny_reason"
check_text "the surviving deny names how to read what the move drops" has \
  'git log --oneline <branch> --not --remotes' "$merge_deny_reason"
git -C "$WORK" checkout -q claude/x

#     Force move/copy: creating a new ref loses nothing; moving an existing one
#     depends on whether its CURRENT tip survives elsewhere.
check "git branch -f creating a backup ref -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -f backup claude/x')" "$WORK")"
check "git branch -f onto a recoverable branch -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -f merged main')" "$WORK")"
check "git branch -f onto an irrecoverable branch -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f orphan main')" "$WORK")"
check "git branch -f protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f main claude/x')" "$WORK")"
check "git branch -M onto a new name -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -M merged brand-new')" "$WORK")"
check "git branch -M onto an irrecoverable branch -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -M merged orphan')" "$WORK")"
check "git branch -m from protected -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -m main renamed')" "$WORK")"
check "git branch -C onto an irrecoverable branch -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -C merged orphan')" "$WORK")"

#     The overwrite side of the same tier. `overwrite_verdict` serves `-f`,
#     `-M` and `-C` from one body, so the arm is crossed once -- positives,
#     negatives, the protected check, the unattended mode -- and each spelling
#     is then shown reaching it. `-M`/`-C` probe their DESTINATION, so the
#     test-merge has to be the name being written onto; renaming one onto a
#     free name never reaches the probe, which is why the `-M brand-new` case
#     above proves nothing about this arm.
check "git branch -f onto a scratch test-merge -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -f testmerge main')" "$WORK")"
check "git branch -M onto a scratch test-merge -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -M merged testmerge')" "$WORK")"
check "git branch -C onto a scratch test-merge -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -C merged testmerge')" "$WORK")"
#     Each negative orphans something the probe cannot account for, so each
#     keeps its ask. Without them the relaxation would read as "an unreachable
#     tip is fine after all", which is the opposite of what it proves. The
#     non-merge orphan is the `-f`/`-M`/`-C` onto `orphan` trio above.
check "git branch -f onto a test-merge carrying its own commit -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f testmerge-plus main')" "$WORK")"
check "git branch -f onto a hand-resolved merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f resolved main')" "$WORK")"
check "git branch -f onto an octopus merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f octo main')" "$WORK")"
#     Reproducible and shared are independent, and only the second is the
#     plugin's to judge -- so the proof must not reach past the protected
#     check. The allow above is this pair's unset control.
check "[configured] git branch -f onto a scratch test-merge -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -f testmerge main')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=testmerge')"
#     The unattended mode is what the widening is worth most in: an `ask` there
#     converts to a deny, so the reported case was a wall rather than a prompt.
check "[dontAsk] git branch -f onto a scratch test-merge -> allow" allow \
  "$(decision_for "$(push_mode 'git branch -f testmerge main' 'dontAsk')" "$WORK")"
#     What survives the second question keeps the tip-reachability wording --
#     the same fragment the `-D` arm prints, since the two answer one question
#     and a reader following them must not meet two accounts of it.
check_text "the surviving overwrite ask names the unreachable tip" has \
  "tip isn't reachable from any remote-tracking branch or main" \
  "$(reason_for "$(bash_cmd 'git branch -f resolved main')" "$WORK")"

#     The force-create spellings are the same overwrite (Q252): `switch -C`,
#     `switch --force-create`, `checkout -B` and `worktree add -B` reset a
#     branch that already exists, and all four used to allow whatever they
#     named, `main` included. Crossed over protected x recoverable x orphaning
#     x not-yet-existing for each spelling, since a spelling the parser misses
#     would pass every other row.
for fc in 'git switch -C' 'git switch --force-create' 'git checkout -B' \
          'git worktree add ../wt-fc -B'; do
  check "$fc protected -> ask" ask \
    "$(decision_for "$(bash_cmd "$fc main claude/x")" "$WORK")"
  check "$fc onto a recoverable branch -> allow" allow \
    "$(decision_for "$(bash_cmd "$fc merged main")" "$WORK")"
  check "$fc onto an irrecoverable branch -> ask" ask \
    "$(decision_for "$(bash_cmd "$fc orphan main")" "$WORK")"
  check "$fc creating a free name -> allow" allow \
    "$(decision_for "$(bash_cmd "$fc brand-new main")" "$WORK")"
  check "[dontAsk] $fc protected -> deny" deny \
    "$(decision_for "$(push_mode "$fc main origin/main" 'dontAsk')" "$WORK")"
done
#     The value can be glued or bundled the way git's option parser takes it,
#     and a lowercase create is untouched -- git refuses an existing name there.
check "git switch --force-create=main -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch --force-create=main claude/x')" "$WORK")"
check "git switch --force-c main (git expands the prefix) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch --force-c main claude/x')" "$WORK")"
check "git switch -Cmain (glued) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch -Cmain claude/x')" "$WORK")"
check "git checkout -qB main (bundled) -> ask" ask \
  "$(decision_for "$(bash_cmd 'git checkout -qB main claude/x')" "$WORK")"
check "git worktree add -B ahead of the path -> ask" ask \
  "$(decision_for "$(bash_cmd 'git worktree add -B main ../wt-fc claude/x')" "$WORK")"
check "git switch -c onto an existing name -> allow" allow \
  "$(decision_for "$(bash_cmd 'git switch -c orphan main')" "$WORK")"
check "git checkout -b onto an existing name -> allow" allow \
  "$(decision_for "$(bash_cmd 'git checkout -b orphan main')" "$WORK")"
#     `-f` read from a bundle keeps its own ask on a private, free name.
check "git switch -fC on a free name -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch -fC brand-new main')" "$WORK")"
check "git switch -C with no name -> ask" ask \
  "$(decision_for "$(bash_cmd 'git switch -C')" "$WORK")"
check_text "the switch -C ask names the move" has \
  "\`git switch -C\` moves existing branch 'orphan'" \
  "$(reason_for "$(bash_cmd 'git switch -C orphan main')" "$WORK")"

#     Unprovable cases keep today's `ask`: a branch that doesn't exist can't be
#     shown recoverable, and a `-C` global points the command at another repo
#     than the one the probes read.
check "git branch -D nonexistent -> ask" ask \
  "$(decision_for "$(bash_cmd 'git branch -D no-such-branch')" "$WORK")"
check "git -C other-repo branch -D -> ask" ask \
  "$(decision_for "$(bash_cmd 'git -C /somewhere/else branch -D merged')" "$WORK")"

#     Listing is untouched, and the unattended fail-safe still applies.
check "git branch --list -> allow" allow \
  "$(decision_for "$(bash_cmd 'git branch -a -v')" "$WORK")"
check "[dontAsk] git branch -D irrecoverable -> deny" deny \
  "$(decision_for "$(push_mode 'git branch -D orphan' 'dontAsk')" "$WORK")"

#     Wording: the reason has to say what is actually happening. `git branch -f`
#     creating a ref was reported as "Deleting/renaming a git branch", which is
#     the opposite of the truth and invites approving for the wrong reason.
branch_reason="$(reason_for "$(bash_cmd 'git branch -f orphan main')" "$WORK")"
check_text "branch -f reason names the move, not a delete" has \
  "moves existing branch 'orphan'" "$branch_reason"
check_text "branch -f reason drops the old delete/rename wording" lacks \
  "Deleting/renaming" "$branch_reason"
check_text "branch -f ask still invites a confirmation" has \
  "confirm before proceeding" "$branch_reason"
del_reason="$(reason_for "$(bash_cmd 'git branch -D orphan')" "$WORK")"
check_text "branch -D reason says why it isn't recoverable" has \
  "isn't reachable from any remote-tracking branch or main" "$del_reason"

# 25. The protected set is configurable at runtime via
#     BRANCH_GUARD_PROTECTED_BRANCHES (comma-separated globs), the same way the
#     push policy is. It EXTENDS main/master rather than replacing them, so no
#     value — however garbled — can unprotect the defaults.
git -C "$WORK" branch release/1.2
git -C "$WORK" branch release/2.0/rc
git -C "$WORK" branch integration
BR='BRANCH_GUARD_PROTECTED_BRANCHES=release/*,integration'

# Unset, a release branch is an ordinary feature branch: this is the behavior
# that used to need an edit to the hook file to change.
git -C "$WORK" checkout -q release/1.2
check "[unset] commit on release/1.2 -> allow" allow \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK")"
check "[configured] commit on release/1.2 -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
check_text "[configured] reason names the configured branch" has \
  "Targets protected branch 'release/1.2'" \
  "$(reason_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
# fnmatch's `*` spans `/`, so one `release/*` entry covers nested release refs.
git -C "$WORK" checkout -q release/2.0/rc
check "[configured] commit on release/2.0/rc -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
# A glob-free entry protects exactly that branch, and matching is
# case-sensitive (fnmatchcase), like git's own branch names.
git -C "$WORK" checkout -q integration
check "[configured] commit on integration -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
check "[configured] pattern 'Integration' doesn't match 'integration' -> allow" allow \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=Integration')"
# Extend-only: the defaults survive a config that never mentions them, and a
# branch matching no pattern is unaffected.
git -C "$WORK" checkout -q main
check "[configured] commit on main still -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
git -C "$WORK" checkout -q claude/x
check "[configured] commit on claude/x -> allow" allow \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" "$BR")"
# Garbled input (empty and whitespace-only entries) fails safe to the defaults
# rather than protecting nothing.
git -C "$WORK" checkout -q main
check "[garbled] commit on main still -> ask" ask \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=  , ,')"
git -C "$WORK" checkout -q claude/x
check "[garbled] commit on claude/x -> allow" allow \
  "$(decision_for "$(bash_cmd 'git commit -m x')" "$WORK" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=  , ,')"
# The edit path and the push guard's protected-target check read the same set.
git -C "$WORK" checkout -q release/1.2
check "[configured] edit of a file on release/1.2 -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path "$WORK/file.txt")" "$WORK" "$BR")"
git -C "$WORK" checkout -q claude/x
check "[protected] push origin release/1.2 -> none (unset)" none \
  "$(decision_for "$(push 'git push origin release/1.2')" "$WORK" "$PROT")"
check "[protected+configured] push origin release/1.2 -> ask" ask \
  "$(decision_for "$(push 'git push origin release/1.2')" "$WORK" "$PROT" "$BR")"
# And a configured ask still becomes a deny where no human can answer.
check "[protected+configured][dontAsk] push origin integration -> deny" deny \
  "$(decision_for "$(push_mode 'git push origin integration' 'dontAsk')" "$WORK" "$PROT" "$BR")"

# `git branch`'s ownership tier (section 24) calls a target in bounds only when
# it is recoverable AND private, and reads "private" from `is_protected` — so
# configuring a branch withdraws that auto-approve too. release/1.2 sits at
# main's tip, so it stays recoverable throughout and only privacy moves.
check "[unset] branch -D release/1.2 -> allow (recoverable and private)" allow \
  "$(decision_for "$(bash_cmd 'git branch -D release/1.2')" "$WORK")"
check "[configured] branch -D release/1.2 -> ask (no longer private)" ask \
  "$(decision_for "$(bash_cmd 'git branch -D release/1.2')" "$WORK" "$BR")"

# The lease-scoped cross-name push (section 7b) reads "shared" from the same
# set, so configuring the destination withdraws that auto-approve too — a lease
# proves the remote hasn't moved, never that the branch is the session's alone.
check "[unset] leased rewrite of release/1.2 -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=release/1.2 origin HEAD:release/1.2')" "$WORK")"
check "[configured] leased rewrite of release/1.2 -> ask" ask \
  "$(decision_for "$(push 'git push --force-with-lease=release/1.2 origin HEAD:release/1.2')" "$WORK" "$BR")"

# 26. The `BRANCH_GUARD_OVERRIDE=<reason>` break-glass. An unanswerable `ask`
#     in a non-interactive mode is a dead end, so the work reroutes onto
#     whatever is ungated (hand-editing a file back to its HEAD content instead
#     of `git restore`) or is abandoned. The prefix lifts an ask whose damage
#     cannot leave this machine — and nothing else. Two independent locks keep
#     it there: the subcommand must be in OVERRIDABLE_GIT, and the verdict must
#     not be `ask-shared`. Both are crossed below, because covering each on its
#     own would say nothing about the cell where an overridable subcommand
#     meets a protected branch.
#
#     bash_mode COMMAND MODE -> a Bash payload carrying a permission_mode, with
#     COMMAND json-encoded — the reason strings here contain spaces and quotes.
OVR="BRANCH_GUARD_OVERRIDE='reverting a superseded local change'"

#     26a. The case from the issue: `git restore` discarding worktree changes.
check "restore --worktree, no override -> ask" ask \
  "$(decision_for "$(bash_payload 'git restore file.txt')" "$WORK")"
check "restore --worktree, overridden -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git restore file.txt")" "$WORK")"
#     The pair the relaxation exists for: where no human can answer, the bare
#     form is a deny with no route forward and the prefixed one goes through.
#     `auto` is no longer such a mode — it prompts — so this pins `dontAsk`,
#     with the `auto` ask beside it as the control.
check "[dontAsk] restore --worktree, no override -> deny" deny \
  "$(decision_for "$(bash_mode 'git restore file.txt' dontAsk)" "$WORK")"
check "[dontAsk] restore --worktree, overridden -> allow" allow \
  "$(decision_for "$(bash_mode "$OVR git restore file.txt" dontAsk)" "$WORK")"
check "[auto] restore --worktree, no override -> ask" ask \
  "$(decision_for "$(bash_mode 'git restore file.txt' auto)" "$WORK")"

#     The approval stays on the record: the cause and the stated reason both
#     survive into the emitted decision, so an allow is never anonymous.
ovr_reason="$(reason_for "$(bash_payload "$OVR git restore file.txt")" "$WORK")"
check_text "override allow keeps the original cause" has \
  'discards working-tree changes' "$ovr_reason"
check_text "override allow names the variable" has \
  'BRANCH_GUARD_OVERRIDE is set' "$ovr_reason"
check_text "override allow echoes the reason given" has \
  'reverting a superseded local change' "$ovr_reason"

#     A liftable deny names the prefix, so the agent learns the route from the
#     denial rather than rerouting onto an ungated hand-edit. The interactive
#     ask does not: a human answering the prompt is the shorter path, and
#     advertising a bypass beside it is the wrong nudge.
check_text "[dontAsk] liftable deny names the prefix" has \
  'BRANCH_GUARD_OVERRIDE=<reason>' \
  "$(reason_for "$(bash_mode 'git restore file.txt' dontAsk)" "$WORK")"
check_text "[auto] liftable ask does not name the prefix" lacks \
  'BRANCH_GUARD_OVERRIDE' \
  "$(reason_for "$(bash_mode 'git restore file.txt' auto)" "$WORK")"
check_text "interactive ask does not name the prefix" lacks \
  'BRANCH_GUARD_OVERRIDE' \
  "$(reason_for "$(bash_payload 'git restore file.txt')" "$WORK")"

#     `NAME+=v` assigns in command position exactly as `NAME=v` does -- bash
#     5.3.15 runs the command for both -- so the append spelling arms too, and a
#     `+` anywhere else in the name is a command word that arms nothing (Q174).
APPEND_OVR="BRANCH_GUARD_OVERRIDE+='reverting a superseded local change'"
check "append-spelled override -> allow" allow \
  "$(decision_for "$(bash_payload "$APPEND_OVR git restore file.txt")" "$WORK")"
#     A `+` anywhere but directly before the `=` is part of no operator, so the
#     word is a command name -- bash reports `command not found` and never runs
#     the git. Put it in its own segment so the guarded command really does run,
#     which is what makes this a negative control rather than a no-op.
check "a plus inside the name does not arm the override -> ask" ask \
  "$(decision_for "$(bash_payload "BRANCH_GUARD+_OVERRIDE=x; git restore file.txt")" "$WORK")"
#     A subscripted prefix is peeled -- bash 5.3.15 runs the command behind
#     `FOO[0]=x`, array or not -- but rejects `NAME[0]` as not a valid
#     identifier and leaves NAME unset, so it arms nothing (Q214). The third row
#     is the control that the subscript does not end the assignment run.
check "subscripted prefix reaches the git -> ask" ask \
  "$(decision_for "$(bash_payload 'FOO[0]=x git restore file.txt')" "$WORK")"
check "subscripted override does not arm -> ask" ask \
  "$(decision_for "$(bash_payload 'BRANCH_GUARD_OVERRIDE[0]=r git restore file.txt')" "$WORK")"
check "override after a subscripted prefix still arms -> allow" allow \
  "$(decision_for "$(bash_payload 'FOO[0]=x BRANCH_GUARD_OVERRIDE=r git restore file.txt')" "$WORK")"

#     26b. The reason is mandatory. A bare `BRANCH_GUARD_OVERRIDE=` would be the
#     switch-it-off spelling, which is the thing this is not.
check "empty override reason -> ask" ask \
  "$(decision_for "$(bash_payload 'BRANCH_GUARD_OVERRIDE= git restore file.txt')" "$WORK")"
check "whitespace-only override reason -> ask" ask \
  "$(decision_for "$(bash_payload "BRANCH_GUARD_OVERRIDE='   ' git restore file.txt")" "$WORK")"

#     26b'. A quoted prefix is no assignment at all. Bash strips a word's
#     quotes AFTER deciding what the word is, so `'NAME=v'` is a program it
#     looks for and fails to find, leaving the variable alone (Q170). The
#     `echo` in front carries the quoted word out of the restore's own segment,
#     so the restore keeps its command head and really does run after the `;` --
#     which is what makes the old `allow` an allow for a destructive command on
#     a variable bash never set. 26a's `$OVR` is the other direction: it quotes
#     the REASON, after the `=`, which is ordinary and still arms.
BGQ='echo x; git restore file.txt'
check "single-quoted override prefix -> ask" ask \
  "$(decision_for "$(bash_payload "'BRANCH_GUARD_OVERRIDE=why' $BGQ")" "$WORK")"
check "double-quoted override prefix -> ask" ask \
  "$(decision_for "$(bash_payload "\"BRANCH_GUARD_OVERRIDE=why\" $BGQ")" "$WORK")"
check "quoted = in the override prefix -> ask" ask \
  "$(decision_for "$(bash_payload "BRANCH_GUARD_OVERRIDE\"=\"why $BGQ")" "$WORK")"
check "unquoted override prefix in the same shape -> allow" allow \
  "$(decision_for "$(bash_payload "BRANCH_GUARD_OVERRIDE=why $BGQ")" "$WORK")"
#     Inline, the quoted word takes the command head and `git` becomes its
#     argument, so bash runs no git at all and neither does the guard.
check "quoted prefix inline leaves no git invocation -> none" none \
  "$(decision_for "$(bash_payload "'BRANCH_GUARD_OVERRIDE=why' git restore file.txt")" "$WORK")"

#     26c. Only a real command-prefix assignment counts. The name appearing as
#     an argument — in a pathspec, a commit message, an echoed line — is a
#     positional, and disarms nothing.
check "override name as a positional -> ask" ask \
  "$(decision_for "$(bash_payload 'git clean -fd BRANCH_GUARD_OVERRIDE=why')" "$WORK")"
check "override name echoed in another segment -> ask" ask \
  "$(decision_for "$(bash_payload 'echo BRANCH_GUARD_OVERRIDE=why && git clean -fd')" "$WORK")"

#     26d. Lock one: the subcommand must be in OVERRIDABLE_GIT. Everything that
#     leaves this machine is outside it, whatever reason is given. The one
#     exception is keyed to a verdict rather than to a subcommand, so it does
#     not reach these: an overlap deny is lifted at 27n, and every push the
#     policy gated on its own account still asks here.
check "override on a push to another branch -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git push origin other")" "$WORK")"
check "override on a tag publish -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git push --tags")" "$WORK")"
check "override on gh repo delete -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR gh repo delete owner/repo")" "$WORK")"
check "override on gh pr close --delete-branch -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR gh pr close 1 --repo o/n --delete-branch")" "$WORK")"
check "override on gh api DELETE of a ref -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR gh api -X DELETE repos/o/r/git/refs/heads/x")" "$WORK")"
#     A push's deny must not advertise a prefix that would be refused again.
check_text "[dontAsk] unliftable deny stays silent about the prefix" lacks \
  'BRANCH_GUARD_OVERRIDE' \
  "$(reason_for "$(bash_mode 'git push origin other' dontAsk)" "$WORK")"

#     26e. Lock two: an `ask-shared` verdict — the cause is a protected branch —
#     is unliftable even for a subcommand that is otherwise in bounds. This is
#     the crossed cell: `reset --hard` and `branch -D` are both overridable
#     subcommands, and both stay gated once the ref is shared.
git -C "$WORK" checkout -q main
check "override on reset --hard on main -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git reset --hard HEAD~1")" "$WORK")"
check "[dontAsk] override on reset --hard on main -> deny" deny \
  "$(decision_for "$(bash_mode "$OVR git reset --hard HEAD~1" dontAsk)" "$WORK")"
git -C "$WORK" checkout -q claude/x
check "override on branch -D main -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git branch -D main")" "$WORK")"
#     The configured set reaches the override boundary too, with the unset
#     control beside it: release/1.2 is recoverable, so only privacy moves —
#     unset it allows outright, configured it asks and the override can't help.
check "[unset] override on branch -D release/1.2 -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git branch -D release/1.2")" "$WORK")"
check "[configured] override on branch -D release/1.2 -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git branch -D release/1.2")" "$WORK" "$BR")"

#     26f. The three exclusions in `is_overridable`, each of which would let the
#     override reach past the subcommand it was granted for.
check "override with an output redirect to a file -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git clean -fd > out.txt")" "$WORK")"
check "override with a -c escape hatch -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git -c core.pager=x clean -fd")" "$WORK")"
check "override aimed at another repo -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git -C /somewhere/else clean -fd")" "$WORK")"
#     The last two in their environment spelling, as a prefix and as an `env`
#     or `sudo` operand (Q305), and any variable outside the safe set (Q332),
#     `GIT_DIR+` among them, which `env` exports under that literal name. A
#     safe variable leaves the lift alone, and so does a subscript prefix,
#     which bash refuses.
for e in 'GIT_DIR=/elsewhere/.git' 'GIT_WORK_TREE=/elsewhere' \
         'GIT_INDEX_FILE=/elsewhere/index' 'env GIT_DIR=/elsewhere/.git' \
         'sudo GIT_DIR=/elsewhere/.git' 'GIT_CONFIG_COUNT=1' \
         "GIT_CONFIG_PARAMETERS='core.pager=x'" 'FOO=1' \
         "env 'GIT_DIR+=/elsewhere'" "GIT_SSH_COMMAND='echo x'"; do
  check "override with $e -> ask" ask \
    "$(decision_for "$(bash_payload "$e $OVR git clean -fd")" "$WORK")"
done
for e in 'TZ=UTC' 'GIT_DIR[0]=/elsewhere'; do
  check "override with $e -> allow" allow \
    "$(decision_for "$(bash_payload "$e $OVR git clean -fd")" "$WORK")"
done

#     26g. The all-segments rule holds identically for an overridden allow: a
#     command is lifted only when every other segment is recognized-safe, so
#     nothing rides the override in.
check "override with a trailing non-git segment -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git clean -fd && rm -rf junk")" "$WORK")"
check "override with a command substitution -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git clean -fd \"\$(cat /etc/passwd)\"")" "$WORK")"
check "override with one liftable and one unliftable ask -> ask" ask \
  "$(decision_for "$(bash_payload "$OVR git clean -fd && git push origin other")" "$WORK")"
#     A safe git segment ahead of the liftable one still allows, as it would
#     without the override.
check "override after a read-only git segment -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git status && git clean -fd")" "$WORK")"
check "override piped to a read-only filter -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git clean -fd | head -5")" "$WORK")"

#     26h. The rest of the local-loss tier, so the set is exercised rather than
#     asserted. Each of these loses only state this machine holds.
check "override on clean -fd -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git clean -fd")" "$WORK")"
check "override on stash drop -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git stash drop")" "$WORK")"
check "override on an irrecoverable branch -D -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git branch -D reset-orphan")" "$WORK")"
check "override on tag -d -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git tag -d v1")" "$WORK")"
check "override on worktree remove --force -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git worktree remove --force ../wt")" "$WORK")"
check "override on config --global -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git config --global user.name x")" "$WORK")"
check "override on switch --discard-changes -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git switch --discard-changes main")" "$WORK")"
check "override on reflog expire -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git reflog expire --all")" "$WORK")"
check "override on filter-branch -> allow" allow \
  "$(decision_for "$(bash_payload "$OVR git filter-branch --tree-filter x")" "$WORK")"

#     26i. The override adds no path where none existed: a defer stays a defer
#     (normal permissions still apply), and the edit path is gated only by the
#     protected branch, which the override never reaches.
check "override on a deferring subcommand -> none" none \
  "$(decision_for "$(bash_payload "$OVR git reset --soft HEAD~1")" "$WORK")"
git -C "$WORK" checkout -q main
check "override does not reach the edit path on main -> ask" ask \
  "$(decision_for "$(edit_payload Edit file_path "$WORK/file.txt")" "$WORK")"
git -C "$WORK" checkout -q claude/x

#     26j. A leading `cd` used to make the whole command unliftable: a `cd`
#     segment classified `nongit`, which is outside the set `liftable` accepts,
#     so the override was never read. The command denied with the same reason it
#     would have carried unprefixed, minus the closing invitation — the only
#     tell, and nobody diffs a refusal they have just read. Sessions here lead
#     with `cd` by habit, because the neighbouring guard asks them to give it a
#     literal target.
check "cd . ahead of an overridden ask -> allow" allow \
  "$(decision_for "$(bash_payload "cd . && $OVR git restore file.txt")" "$WORK")"
check "cd to the worktree root ahead of an overridden ask -> allow" allow \
  "$(decision_for "$(bash_payload "cd '$(nat "$WORK")' && $OVR git restore file.txt")" "$WORK")"
check "cd to a subdirectory of the worktree -> allow" allow \
  "$(decision_for "$(bash_payload "cd '$(nat "$WORK/tmp")' && $OVR git restore file.txt")" "$WORK")"
#     The symptom itself, at the verdict where it was found: the denial names
#     the route again. Without this the fix could pass on the allow alone while
#     the message a session actually reads stayed silent.
check_text "[dontAsk] liftable deny behind a cd names the prefix" has \
  'BRANCH_GUARD_OVERRIDE=<reason>' \
  "$(reason_for "$(bash_mode 'cd . && git restore file.txt' dontAsk)" "$WORK")"
#     `pwd` is what widens the finding past `cd` — any leading segment outside
#     BENIGN_COMMANDS did this, and `cd` only made it frequent.
check "pwd ahead of an overridden ask -> allow" allow \
  "$(decision_for "$(bash_payload "pwd && $OVR git restore file.txt")" "$WORK")"

#     The exclusion the relaxation keeps, and the cell that makes it mean
#     something. $WT is a path INSIDE $WORK and a DIFFERENT worktree of it, so a
#     containment test would allow it and a worktree-identity test does not.
#     Until the probe is aimed at the tree the command lands in, there is no
#     correct verdict there to lift.
check "cd into a sibling worktree ahead of an override -> ask" ask \
  "$(decision_for "$(bash_payload "cd '$(nat "$WT")' && $OVR git restore file.txt")" "$WORK")"
#     A target the hook cannot place stays unliftable for the same reason: it
#     cannot know which tree the command runs in.
check "cd to a \$VAR target ahead of an override -> ask" ask \
  "$(decision_for "$(bash_payload "cd \$HOME && $OVR git restore file.txt")" "$WORK")"
check "bare cd ahead of an override -> ask" ask \
  "$(decision_for "$(bash_payload "cd && $OVR git restore file.txt")" "$WORK")"
check "cd - ahead of an override -> ask" ask \
  "$(decision_for "$(bash_payload "cd - && $OVR git restore file.txt")" "$WORK")"

#     Both locks still hold through a `cd`, which is the thing a relaxation of
#     the liftable set could quietly undo. Without these the fix would read as
#     "a cd now lifts anything".
check "cd ahead of an override on a push -> ask" ask \
  "$(decision_for "$(bash_payload "cd . && $OVR git push origin other")" "$WORK")"
check "cd ahead of an override on gh repo delete -> ask" ask \
  "$(decision_for "$(bash_payload "cd . && $OVR gh repo delete owner/repo")" "$WORK")"
check "cd ahead of an override with a non-git segment -> ask" ask \
  "$(decision_for "$(bash_payload "cd . && rm -rf junk && $OVR git restore file.txt")" "$WORK")"

#     A `cd` is now recognized-safe, so it reaches the ordinary all-segments
#     auto-approve too, not only the break-glass — state that as a fixture
#     rather than leaving it as a side effect nobody asserted. The sibling
#     worktree is the control: it stays `nongit`, so the command still defers.
check "cd . ahead of a read-only git segment -> allow" allow \
  "$(decision_for "$(bash_payload 'cd . && git status')" "$WORK")"
check "cd into a sibling worktree ahead of a read-only segment -> none" none \
  "$(decision_for "$(bash_payload "cd '$(nat "$WT")' && git status")" "$WORK")"

# 27. Push overlap. A `strict` auto-approve says the push is in bounds; it says
#     nothing about the branch still being built on what it thinks it is. When
#     the base has moved into the same LINES this branch edits, the auto-approve
#     is withdrawn and the push is denied, with the rebase in the reason.
#
#     Every case here needs a repo whose `origin/main` has moved independently of
#     the branch, which `make_overlap_repo` builds by writing the ref straight
#     into refs/remotes — nothing touches a network. The negative direction
#     carries the weight: an overlap reported where there is none sends a session
#     off to rebase a branch that did not need it, so the "no overlap" cells are
#     the ones worth crossing.
OVL="$(mktemp -d "$REPO_ROOT/tmp/overlap-repo.XXXXXX")"
cleanup() {
  rm -rf "$WORK" ${OUTSIDE:+"$OUTSIDE"} ${OVL:+"$OVL"}
}

# numbered PATH LINE MARKER -> 40 numbered lines, with LINE replaced by MARKER
# (LINE 0 replaces nothing). Written whole rather than patched in place: BSD and
# GNU `sed -i` take different arguments, and this suite runs on both.
numbered() {
  local out="$1" target="$2" marker="$3" i
  : > "$out"
  for i in $(seq 1 40); do
    if [[ "$i" == "$target" ]]; then
      printf '%s\n' "$marker" >> "$out"
    else
      printf 'line %d\n' "$i" >> "$out"
    fi
  done
}

# make_overlap_repo BRANCH BASE_FILE BASE_LINE BRANCH_FILE BRANCH_LINE
#   BRANCH forks from main, then the base moves on top of that fork point and is
#   published as refs/remotes/origin/main. BASE_LINE 0 leaves the base exactly
#   where the branch left it, which is the control that makes an overlap
#   assertion mean something.
make_overlap_repo() {
  local branch="$1" bfile="$2" bline="$3" wfile="$4" wline="$5"
  rm -rf "$OVL"
  mkdir -p "$OVL"
  git -C "$OVL" init -q -b main
  git -C "$OVL" config user.name "Test"
  git -C "$OVL" config user.email "test@example.com"
  numbered "$OVL/file.txt" 0 ''
  numbered "$OVL/other.txt" 0 ''
  numbered "$OVL/driver.txt" 0 ''
  git -C "$OVL" add -A
  git -C "$OVL" commit -q -m "init"
  if [[ "$bline" != 0 ]]; then
    git -C "$OVL" switch -q -c base-work
    numbered "$OVL/$bfile" "$bline" "base edit"
    git -C "$OVL" commit -q -am "base moves"
  fi
  git -C "$OVL" update-ref refs/remotes/origin/main HEAD
  git -C "$OVL" switch -q main
  git -C "$OVL" switch -q -c "$branch"
  numbered "$OVL/$wfile" "$wline" "branch edit"
  git -C "$OVL" commit -q -am "branch work"
}

# make_overlap_worktrees
#   The same repo with two worktrees of it, and the primary checkout parked on
#   `main` so neither branch is held there: $OVL_WT_DIRTY holds claude/x, whose
#   edit meets the base's own movement, and $OVL_WT_CLEAN holds claude/y, whose
#   edit is in a file the base never touched. One repository is the point --
#   both worktrees report the same `--git-common-dir` and differ only in
#   `--show-toplevel`, so two separate repos would not express the defect.
make_overlap_worktrees() {
  make_overlap_repo claude/x file.txt 10 file.txt 10
  git -C "$OVL" switch -q main
  git -C "$OVL" switch -q -c claude/y
  numbered "$OVL/other.txt" 10 "branch edit"
  git -C "$OVL" commit -q -am "clean branch work"
  git -C "$OVL" switch -q main
  OVL_WT_DIRTY="$OVL/wt-overlapping"
  OVL_WT_CLEAN="$OVL/wt-clean"
  git -C "$OVL" worktree add -q "$OVL_WT_DIRTY" claude/x
  git -C "$OVL" worktree add -q "$OVL_WT_CLEAN" claude/y
}

ENABLED_OFF='BRANCH_GUARD_PUSH_OVERLAP_ENABLED=false'
OVL_OVR="BRANCH_GUARD_OVERRIDE='the overlap is mine to merge'"

# 27a. The core pair. Same file, same line, base moved -> deny; the identical
#      branch against a base that never moved -> allow. Without the second half
#      the first proves only that something refused.
make_overlap_repo claude/x file.txt 10 file.txt 10
check "[overlap] base moved into the same line -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
check "[overlap] same, push origin HEAD -> deny" deny \
  "$(decision_for "$(push 'git push origin HEAD')" "$OVL")"
#      A queue-id claim sends no branch, so HEAD's overlap is not its business;
#      sent beside the branch, the branch's overlap still denies.
check "[overlap] a queue-id claim from the overlapping branch -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=refs/queue-ids/Q42: origin HEAD:refs/queue-ids/Q42')" "$OVL")"
check "[overlap] the claim beside the branch itself -> deny" deny \
  "$(decision_for "$(push 'git push --force-with-lease=refs/queue-ids/Q42: origin HEAD HEAD:refs/queue-ids/Q42')" "$OVL")"
#      A side branch is measured itself, not HEAD (Q316). feat/side edits the
#      line the base moved and feat/clean edits another file, while HEAD
#      overlaps throughout -- so feat/clean allowing is what shows HEAD is no
#      longer the branch being read.
ovl_side() {      # BRANCH FILE: a branch off the fork point editing line 10
  git -C "$OVL" switch -q "$1"
  numbered "$OVL/$2" 10 "side edit"
  git -C "$OVL" commit -q -am "side work"
  git -C "$OVL" switch -q claude/x
}
OWN_CWD="$OVL"
own_create 'git branch feat/side main'
own_create 'git branch feat/clean main'
unset OWN_CWD
ovl_side feat/side file.txt
ovl_side feat/clean other.txt
ovl_own() { decision_for "$(OWN_CWD="$OVL" own_payload "$1" '')" "$OVL" HOME="$OWN_HOME"; }
check "[overlap] an owned side branch the base moved under -> deny" deny \
  "$(ovl_own 'git push origin feat/side')"
check "[overlap] same, as side:side -> deny" deny \
  "$(ovl_own 'git push origin feat/side:feat/side')"
check "[overlap] an owned side branch the base missed -> allow" allow \
  "$(ovl_own 'git push origin feat/clean')"
check "[overlap] that branch beside HEAD -> deny" deny \
  "$(ovl_own 'git push origin HEAD feat/clean')"
#      `git rebase <base> <branch>` switches to <branch>, so the fix switches
#      back; where another worktree holds the branch git refuses that switch
#      (exit 128 on git 2.55), so the rebase is aimed at that worktree instead.
check_text "[overlap] the side branch's deny rebases it and switches back" has \
  "git rebase origin/main feat/side && git switch claude/x\`" \
  "$(reason_for "$(OWN_CWD="$OVL" own_payload 'git push origin feat/side' '')" "$OVL" HOME="$OWN_HOME")"
git -C "$OVL" worktree add -q "$OVL/wt-side" feat/side
side_held="$(reason_for "$(OWN_CWD="$OVL" own_payload 'git push origin feat/side' '')" "$OVL" HOME="$OWN_HOME")"
check_text "[overlap] a side branch held elsewhere is rebased there" has \
  "wt-side rebase origin/main\`" "$side_held"
check_text "[overlap] ... with git -C, not by switching to it" lacks \
  "git rebase origin/main feat/side" "$side_held"
git -C "$OVL" worktree remove --force "$OVL/wt-side"
check "[overlap] a leased side:side the base moved under -> deny" deny \
  "$(decision_for "$(push 'git push --force-with-lease=feat/side origin feat/side:feat/side')" "$OVL")"
check "[overlap] a leased side:side the base missed -> allow" allow \
  "$(decision_for "$(push 'git push --force-with-lease=feat/clean origin feat/clean:feat/clean')" "$OVL")"
ovl_reason="$(reason_for "$(push 'git push')" "$OVL")"
check_text "[overlap] reason names the file" has "file.txt" "$ovl_reason"
check_text "[overlap] reason names the base ref" has "origin/main" "$ovl_reason"
check_text "[overlap] reason offers the rebase" has "git rebase origin/main" \
  "$ovl_reason"
#      hook-verdict's order: the runnable check first, the break-glass last. The
#      truncation IS the order assertion — cutting the reason at the prefix and
#      still finding the rebase fails the moment the two swap — and the `has`
#      beside it is what stops that passing on a reason carrying no prefix at
#      all, where `%%` would leave the whole string behind.
check_text "[overlap] the deny names the break-glass" has \
  "BRANCH_GUARD_OVERRIDE=<reason>" "$ovl_reason"
check_text "[overlap] the rebase comes before the break-glass" has \
  "git rebase origin/main" "${ovl_reason%%BRANCH_GUARD_OVERRIDE*}"
check_text "[overlap] the deny does not invite a confirmation" lacks \
  "confirm before proceeding" "$ovl_reason"

make_overlap_repo claude/x file.txt 0 file.txt 10
check "[overlap] base has not moved -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"

# 27b. Ranges, not paths. Context is 3 lines either side, so hunks 4 apart meet
#      and hunks 7 apart do not — sharing a file is not sharing an edit.
make_overlap_repo claude/x file.txt 10 file.txt 14
check "[overlap] edits 4 lines apart -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo claude/x file.txt 10 file.txt 17
check "[overlap] edits 7 lines apart -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo claude/x file.txt 10 other.txt 10
check "[overlap] different files, same line number -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"

# 27c. Flags that land nothing on the base have no overlap to have. Both
#      spellings, long and bundled-short, against the repo that otherwise asks.
make_overlap_repo claude/x file.txt 10 file.txt 10
check "[overlap] --dry-run -> allow" allow \
  "$(decision_for "$(push 'git push --dry-run')" "$OVL")"
check "[overlap] -n -> allow" allow \
  "$(decision_for "$(push 'git push -n')" "$OVL")"
check "[overlap] --delete of the worktree branch -> allow" allow \
  "$(decision_for "$(push 'git push --delete origin claude/x')" "$OVL")"

# 27d. The check only ever withdraws an auto-approve. Under `protected` and
#      `off` the push was never auto-approved, so it stays exactly as silent as
#      before — the overlap must not introduce a prompt where there was none.
check "[overlap] protected policy is untouched -> none" none \
  "$(decision_for "$(push 'git push')" "$OVL" $PROT)"
check "[overlap] off policy is untouched -> none" none \
  "$(decision_for "$(push 'git push')" "$OVL" $OFF)"

# 27e. A protected target is answered first, so the overlap never reaches it and
#      the prompt still says why it really asked.
git -C "$OVL" switch -q main
check "[overlap] push to main still asks as shared" ask \
  "$(decision_for "$(push 'git push origin main')" "$OVL")"
check_text "[overlap] protected reason wins over the overlap" has \
  "protected branch 'main'" "$(reason_for "$(push 'git push origin main')" "$OVL")"
git -C "$OVL" switch -q claude/x

# 27f. An overlap is a property of the push, not of what is chained to it, so it
#      survives a segment that would otherwise drop the command to a defer —
#      `git push && rm -rf foo` denies here rather than deferring. Pinned because
#      it is the one place the overlap adds a verdict rather than withdrawing an
#      approval, and because a defer would lose the catch outright in a session
#      that has allowlisted `git push`. The control below is the same chain in a
#      repo with no overlap, which still defers.
check "[overlap] push && rm -> deny" deny \
  "$(decision_for "$(push 'git push && rm -rf foo')" "$OVL")"
check_text "[overlap] the chained deny still names the overlap" has "file.txt" \
  "$(reason_for "$(push 'git push && rm -rf foo')" "$OVL")"
check "[overlap] push && rm without an overlap -> none" none \
  "$(decision_for "$(push 'git push && rm -rf foo')" "$WORK")"

# 27g. The mode is a control rather than the cause: this verdict denies wherever
#      it fires, so `dontAsk` and `auto` land on the same deny the default mode
#      does at 27a. The reason has to say so — a denial blamed on the permission
#      mode is `confirm()`'s wording, and it would send a session off to retry
#      the push somewhere it can be approved, which is the one outcome the check
#      exists to stop.
check "[overlap] dontAsk -> deny" deny \
  "$(decision_for "$(push_mode 'git push' dontAsk)" "$OVL")"
check "[overlap] auto denies too" deny \
  "$(decision_for "$(push_mode 'git push' auto)" "$OVL")"
check_text "[overlap] deny does not offer a confirmation" lacks \
  "confirm before proceeding" "$(reason_for "$(push_mode 'git push' dontAsk)" "$OVL")"
check_text "[overlap] the deny is not blamed on the mode" lacks \
  "no way to prompt" "$(reason_for "$(push_mode 'git push' dontAsk)" "$OVL")"

# 27h. Opting out, with the unset control beside it that pins the env var as the
#      cause. Only a false spelling disables: a value nobody meant as false must
#      leave the check running, or a typo silently stops the guard.
check "[overlap] ENABLED=false -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" $ENABLED_OFF)"
check "[overlap] ENABLED=0 -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" BRANCH_GUARD_PUSH_OVERLAP_ENABLED=0)"
check "[overlap] ENABLED=true -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL" BRANCH_GUARD_PUSH_OVERLAP_ENABLED=true)"
check "[overlap] ENABLED=garbage still denies" deny \
  "$(decision_for "$(push 'git push')" "$OVL" BRANCH_GUARD_PUSH_OVERLAP_ENABLED=maybe)"
check "[overlap] unset control -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"

# 27h-2. A diff whose bytes are not UTF-8 is still read (Q478). The second push
#      is the cost of not reading it: a failure on the first lost its ask.
LATIN1=$'caf\xe9'
make_overlap_repo claude/x file.txt 10 file.txt 10
numbered "$OVL/file.txt" 10 "$LATIN1"
git -C "$OVL" commit -q --amend -am "branch work"
check "[overlap] a Latin-1 line in the diff -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
check "[overlap] and a push to main behind it -> ask" ask \
  "$(decision_for "$(push 'git push; git push origin main')" "$OVL")"

# 27i. A release branch is cut from the base and left diverged on purpose, so
#      telling it to rebase would publish everything merged since the tag — a
#      wrong answer, not a noisy one. Defaults, then the configured extension,
#      each with the control that makes it mean something.
make_overlap_repo release/1.2 file.txt 10 file.txt 10
check "[overlap] release/1.2 is skipped -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo hotfix-9 file.txt 10 file.txt 10
check "[overlap] hotfix-9 is skipped -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo v2.1 file.txt 10 file.txt 10
check "[overlap] v2.1 is skipped -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo ship/9 file.txt 10 file.txt 10
check "[overlap] ship/9 is not a default release name -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
check "[overlap] configured release glob skips it -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_RELEASE_BRANCHES=ship/*')"
# Extend-only: naming one extra pattern must not drop the built-in ones.
make_overlap_repo release/1.2 file.txt 10 file.txt 10
check "[overlap] a configured glob EXTENDS the defaults -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_RELEASE_BRANCHES=ship/*')"

# 27i-2. A fix for a release branch forks from that branch, so against the
#        default base the release's own commits read as this branch's edits,
#        and a rebase onto the default base is the wrong repair. The release
#        here took a change the base also made, which is what a cherry-pick
#        leaves. Deleting the remote release ref is the control: the same
#        branch is then measured against origin/main and denied.
make_overlap_repo claude/x file.txt 10 file.txt 10
git -C "$OVL" switch -q -c release-1.2 main
numbered "$OVL/file.txt" 10 "release edit"
git -C "$OVL" commit -q -am "release takes the base's change"
git -C "$OVL" update-ref refs/remotes/origin/release-1.2 HEAD
git -C "$OVL" switch -q -c claude/fix-1.2
numbered "$OVL/other.txt" 10 "fix"
git -C "$OVL" commit -q -am "fix for the release"
check "[overlap] cut from a remote release branch that has not moved -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL")"
git -C "$OVL" switch -q claude/x
check "[overlap] a branch cut from the base beside that release -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
check_text "[overlap] and it is still measured against the base" has \
  "'origin/main' has moved" "$(reason_for "$(push 'git push')" "$OVL")"
git -C "$OVL" switch -q release-1.2
numbered "$OVL/other.txt" 10 "release moves"
git -C "$OVL" commit -q -am "release moves into the fix's line"
git -C "$OVL" update-ref refs/remotes/origin/release-1.2 HEAD
git -C "$OVL" switch -q claude/fix-1.2
check "[overlap] the release branch moved into the same line -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
ovl_reason="$(reason_for "$(push 'git push')" "$OVL")"
check_text "[overlap] the deny names the release branch" has \
  "'origin/release-1.2' has moved" "$ovl_reason"
check_text "[overlap] and rebases onto it" has \
  'git fetch && git rebase origin/release-1.2`' "$ovl_reason"
check_text "[overlap] listing the fix's file alone" lacks "file.txt" "$ovl_reason"
git -C "$OVL" update-ref -d refs/remotes/origin/release-1.2
check_text "[overlap] with no remote release ref the base is the default" has \
  "'origin/main' has moved" "$(reason_for "$(push 'git push')" "$OVL")"

# 27j. base_ref. An unresolvable one fails silent rather than blocking, and a
#      configured one is measured instead of origin/main — the pair pins that
#      the env var is what moved the answer.
make_overlap_repo claude/x file.txt 10 file.txt 10
check "[overlap] unresolvable base_ref -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" BRANCH_GUARD_BASE_REF=origin/nope)"
git -C "$OVL" update-ref refs/remotes/upstream/trunk refs/remotes/origin/main
check "[overlap] configured base_ref is measured -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL" BRANCH_GUARD_BASE_REF=upstream/trunk)"
check_text "[overlap] reason names the configured base" has "upstream/trunk" \
  "$(reason_for "$(push 'git push')" "$OVL" BRANCH_GUARD_BASE_REF=upstream/trunk)"

# 27k. overlap_ignore, crossed against whether the merge actually conflicts. A
#      path a merge driver owns is contended by construction, so counting its
#      ranges would fire on every push — but the discount is CONDITIONAL, and a
#      path git refuses to merge still counts. Both cells, each with its unset
#      control.
make_overlap_repo claude/x driver.txt 10 driver.txt 12
check "[overlap] ignored path, ranges meet, merge clean -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_OVERLAP_IGNORE=driver.txt')"
check "[overlap] same repo without the ignore -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
make_overlap_repo claude/x driver.txt 10 driver.txt 10
check "[overlap] ignored path whose merge conflicts -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_OVERLAP_IGNORE=driver.txt')"
make_overlap_repo claude/x driver.txt 10 driver.txt 12
check "[overlap] ignore glob rather than exact name -> allow" allow \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_OVERLAP_IGNORE=driver.*')"
check "[overlap] an ignore glob matching nothing changes nothing -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL" 'BRANCH_GUARD_OVERLAP_IGNORE=nope.*')"

# 27l. A redirect the hook cannot resolve to a working directory stands the
#      probe down rather than measuring a tree the command is not acting on.
#      `--git-dir` names a repository without naming a tree to probe from, and a
#      `-C` the shell has to compute names one only the shell knows. Neither
#      names the branch either, so the push asks (Q331) instead of denying on
#      the overlap. 27o is the other half: a redirect that DOES resolve gets
#      probed, in the tree it names.
make_overlap_repo claude/x file.txt 10 file.txt 10
check "[overlap] an unresolvable --git-dir skips the probe -> ask" ask \
  "$(decision_for "$(bash_payload "git --git-dir='$(nat "$OVL")/.git' push")" "$OVL")"
check "[overlap] a non-literal -C skips the probe -> ask" ask \
  "$(decision_for "$(bash_payload 'git -C "$SOMEWHERE" push')" "$OVL")"

# 27m. A removed line that itself begins with `--` comes out of a unified diff as
#      `--- …`, which is content rather than a file header. Reading one as a
#      header files every LATER hunk in that file under a path that does not
#      exist, so a real overlap goes unseen and the push sails through. The
#      misfiling only shows with a second hunk after the fake header, which is
#      why this deletes a `-- ` line near the top AND edits line 30: with the
#      header run respected both hunks land under q.sql and the line-30 edit
#      meets the base's; without it, only the deletion does and the answer flips
#      to allow.
sql_lines() {   # sql_lines PATH keep|drop LINE30
  local out="$1" comment="$2" marker="$3" i
  : > "$out"
  for i in $(seq 1 40); do
    if [[ "$i" == 10 ]]; then
      [[ "$comment" == keep ]] && printf -- '-- DROP TABLE users\n' >> "$out"
    elif [[ "$i" == 30 ]]; then
      printf '%s\n' "$marker" >> "$out"
    else
      printf 'line %d\n' "$i" >> "$out"
    fi
  done
  return 0
}

rm -rf "$OVL"
mkdir -p "$OVL"
git -C "$OVL" init -q -b main
git -C "$OVL" config user.name "Test"
git -C "$OVL" config user.email "test@example.com"
sql_lines "$OVL/q.sql" keep 'line 30'
git -C "$OVL" add -A
git -C "$OVL" commit -q -m "init"
git -C "$OVL" switch -q -c base-work
sql_lines "$OVL/q.sql" keep 'base edit'
git -C "$OVL" commit -q -am "base moves"
git -C "$OVL" update-ref refs/remotes/origin/main HEAD
git -C "$OVL" switch -q main
git -C "$OVL" switch -q -c claude/x
sql_lines "$OVL/q.sql" drop 'branch edit'
git -C "$OVL" commit -q -am "branch work"
check "[overlap] a removed '-- ' line is content, not a file header -> deny" deny \
  "$(decision_for "$(push 'git push')" "$OVL")"
check_text "[overlap] the hunk is filed under the real path" has "q.sql" \
  "$(reason_for "$(push 'git push')" "$OVL")"

# 27n. The break-glass, which this verdict gained along with the denial. `push`
#      is outside OVERRIDABLE_GIT and has to stay there — a push loses state
#      this machine does not hold — so the lift is keyed to the 'deny-rebase'
#      verdict instead. What makes that safe is where the verdict comes from: it
#      is minted only after the policy has already approved this exact push, so
#      the override reinstates a decision that was made rather than granting a
#      new one.
make_overlap_repo claude/x file.txt 10 file.txt 10
check "[overlap] the break-glass lifts the overlap deny -> allow" allow \
  "$(decision_for "$(push "$OVL_OVR git push")" "$OVL")"
#      ...and the all-segments rule holds over the promoted verdict exactly as
#      it does over an ask, so nothing rides the override in beside it.
check "[overlap] override plus a non-git segment -> deny" deny \
  "$(decision_for "$(push "$OVL_OVR git push && rm -rf junk")" "$OVL")"

#      A deny outranks a prompt when one command carries both. That matters more
#      here than it does for a local reset: the push carries state off this
#      machine, so a human answering the chained ask is the exact outcome the
#      denial exists to prevent.
check "[overlap] an overlap push chained after a plain ask -> deny" deny \
  "$(decision_for "$(push 'git restore file.txt && git push')" "$OVL")"
check_text "[overlap] the chained deny reports the overlap, not the restore" has \
  "git rebase origin/main" \
  "$(reason_for "$(push 'git restore file.txt && git push')" "$OVL")"

#      The lift belongs to the verdict, not to the subcommand. In the same repo,
#      with the same overlap present, a push the policy gated on its own account
#      is untouched by the prefix — which is what stops this widening into
#      "the break-glass reaches pushes now". 26d and 26e cross the same two
#      locks away from the overlap.
check "[overlap] the break-glass does not lift a cross-name push -> ask" ask \
  "$(decision_for "$(push "$OVL_OVR git push origin other")" "$OVL")"
check "[overlap] the break-glass does not lift a tag publish -> ask" ask \
  "$(decision_for "$(push "$OVL_OVR git push --tags")" "$OVL")"
git -C "$OVL" switch -q main
check "[overlap] the break-glass does not lift a protected push -> ask" ask \
  "$(decision_for "$(push "$OVL_OVR git push origin main")" "$OVL")"
git -C "$OVL" switch -q claude/x

# 27o. Which TREE the probe measures. A session's own cwd is that tree only
#      while nothing moved it: a literal `cd` moves it for every segment after
#      it, a literal `git -C` for one invocation. Reading the payload cwd once
#      answered about the tree the command had already left.
#
#      Two worktrees of ONE repository is the shape this needs, and the shape
#      `make_overlap_repo` cannot build. They share a `--git-common-dir` and
#      differ only in `--show-toplevel`, so a fixture built from two separate
#      repositories would pass with the defect still in place.
make_overlap_worktrees

#      Aimed by a `cd`, in both directions -- and both are needed, because a
#      fix that merely switched the probe OFF on seeing any `cd` would satisfy
#      the second half alone. Nothing in the clean worktree's own branch
#      overlaps, so this deny can only come from the `cd` having been followed.
check "[overlap] cd into the overlapping worktree -> deny" deny \
  "$(decision_for "$(bash_payload "cd '$(nat "$OVL_WT_DIRTY")' && git push")" \
     "$OVL_WT_CLEAN")"
#      The converse is the false deny the row was filed for: the session sits in
#      the overlapping worktree and pushes a branch that does not overlap. The
#      `cd` segment is still `nongit` -- Q146 admitted a `cd` as benign only
#      within ONE worktree, and this one crosses -- so the auto-approve is
#      withheld and the command defers rather than allowing.
check "[overlap] cd out of the overlapping worktree -> none" none \
  "$(decision_for "$(bash_payload "cd '$(nat "$OVL_WT_CLEAN")' && git push")" \
     "$OVL_WT_DIRTY")"
#      A `cd` that goes nowhere still measures the tree it is in. That is what
#      separates "followed the cd" from "gave up on seeing one".
check "[overlap] cd . in the overlapping worktree -> deny" deny \
  "$(decision_for "$(bash_payload 'cd . && git push')" "$OVL_WT_DIRTY")"
#      A target only the shell can compute stands the probe down instead of
#      guessing at it, and the push asks because its branch is unread too
#      (Q347), where the case above reads the other tree and finds it clean.
check "[overlap] cd \$VAR stands the probe down -> ask" ask \
  "$(decision_for "$(bash_payload 'cd "$ELSEWHERE" && git push')" \
     "$OVL_WT_DIRTY")"
check "[overlap] cd - stands the probe down -> ask" ask \
  "$(decision_for "$(bash_payload 'cd - && git push')" "$OVL_WT_DIRTY")"
#      A `cd` inside a substitution (Q383). A `$( )` body runs in a subshell, so
#      its `cd` moves nothing and the push is still measured where it sits; a
#      funsub runs in the caller's shell, so the push may have left, and the
#      probe stands down. A body is placed where it sits, so a push inside one
#      is measured in the tree a literal `cd` ahead of it moved to.
OVL_CLEAN_Q="'$(nat "$OVL_WT_CLEAN")'"
OVL_DIRTY_Q="'$(nat "$OVL_WT_DIRTY")'"
check "[overlap] a \$( ) body's cd moves nothing -> deny" deny \
  "$(decision_for "$(bash_payload "echo \"\$(cd $OVL_CLEAN_Q)\" && git push")" \
     "$OVL_WT_DIRTY")"
check "[overlap] a quoted funsub's cd stands the probe down -> none" none \
  "$(decision_for "$(bash_payload "echo \"\${ cd $OVL_CLEAN_Q; }\" && git push")" \
     "$OVL_WT_DIRTY")"
check "[overlap] a bare funsub's cd stands the probe down -> none" none \
  "$(decision_for "$(bash_payload "echo \${ cd $OVL_CLEAN_Q; } && git push")" \
     "$OVL_WT_DIRTY")"
check "[overlap] a push in a body after a \$( ) cd -> deny" deny \
  "$(decision_for "$(bash_payload "echo \"\$(cd $OVL_CLEAN_Q)\"; echo \"\$(git push)\"")" \
     "$OVL_WT_DIRTY")"
check "[overlap] a push in a body after a funsub cd -> none" none \
  "$(decision_for "$(bash_payload "echo \"\${ cd $OVL_CLEAN_Q; }\"; echo \"\$(git push)\"")" \
     "$OVL_WT_DIRTY")"
check "[overlap] a push in a body after a cd into the overlapping worktree -> deny" deny \
  "$(decision_for "$(bash_payload "cd $OVL_DIRTY_Q && echo \"\$(git push)\"")" \
     "$OVL_WT_CLEAN")"
check "[overlap] a push in a body after a cd out of it -> none" none \
  "$(decision_for "$(bash_payload "cd $OVL_CLEAN_Q && echo \"\$(git push)\"")" \
     "$OVL_WT_DIRTY")"
#      A `cd` behind `&&` (Q303) is followed along the `&&` run after it, and
#      past it the push may come from either tree, so it asks rather than
#      being measured in the clean one.
check "[overlap] true && cd into the overlapping worktree && git push -> deny" deny \
  "$(decision_for "$(bash_payload "true && cd $OVL_DIRTY_Q && git push")" \
     "$OVL_WT_CLEAN")"
check "[overlap] false && cd out of it; git push -> ask" ask \
  "$(decision_for "$(bash_payload "false && cd $OVL_CLEAN_Q; git push")" \
     "$OVL_WT_DIRTY")"

#      Aimed by `git -C`. This direction is the false ALLOW, which is the worse
#      of the two: a wrong deny is visible to the session and a wrong allow is
#      not. It did not even defer, because a `git -C` segment is a git segment.
check "[overlap] git -C the overlapping worktree -> deny" deny \
  "$(decision_for "$(bash_payload "git -C '$(nat "$OVL_WT_DIRTY")' push")" \
     "$OVL_WT_CLEAN")"
#      The control that stops that reading as "any -C denies": the same spelling
#      aimed at the clean worktree allows, and the reason names the branch it
#      measured rather than the session's.
check "[overlap] git -C the clean worktree -> allow" allow \
  "$(decision_for "$(bash_payload "git -C '$(nat "$OVL_WT_CLEAN")' push")" \
     "$OVL_WT_DIRTY")"
check_text "[overlap] the allow names the branch it measured" has "claude/y" \
  "$(reason_for "$(bash_payload "git -C '$(nat "$OVL_WT_CLEAN")' push")" \
     "$OVL_WT_DIRTY")"

#      The break-glass does not reach the new deny. `is_overridable` refuses a
#      repo redirect whichever tree it names, because the override is scoped to
#      loss in the checkout the session owns -- a different question from where
#      the probe ran, and one aiming the probe does not answer.
check "[overlap] the break-glass does not lift a -C overlap deny -> deny" deny \
  "$(decision_for "$(bash_payload "$OVL_OVR git -C '$(nat "$OVL_WT_DIRTY")' push")" \
     "$OVL_WT_CLEAN")"

# 28. A `reset --hard` off a branch whose rebase is already published. The
#     replay gives every commit a new object name, so the tip is unreachable and
#     the first two reset questions both say deny; the patch-id probe is the
#     third. One repo per way the base can move, because which of them a
#     patch-id can see is the whole contract: three allow and the fourth, a base
#     moved inside the diff's own context, keeps its deny.

# make_republish_repo BASE_FILE BASE_LINE
#   claude/dup carries two commits (file.txt line 10, other.txt line 30). The
#   base then moves at BASE_FILE:BASE_LINE (0 leaves it put), and both commits
#   are replayed onto it under a later committer date and published as
#   origin/claude/republished. claude/dup is left checked out.
make_republish_repo() {
  local bfile="$1" bline="$2" init
  rm -rf "$OVL"
  mkdir -p "$OVL"
  git -C "$OVL" init -q -b main
  git -C "$OVL" config user.name "Test"
  git -C "$OVL" config user.email "test@example.com"
  numbered "$OVL/file.txt" 0 ''
  numbered "$OVL/other.txt" 0 ''
  git -C "$OVL" add -A
  git -C "$OVL" commit -q -m "init"
  init="$(git -C "$OVL" rev-parse HEAD)"
  git -C "$OVL" switch -q -c claude/dup
  numbered "$OVL/file.txt" 10 "dup ten"
  git -C "$OVL" commit -q -am "ten"
  numbered "$OVL/other.txt" 30 "dup thirty"
  git -C "$OVL" commit -q -am "thirty"
  git -C "$OVL" switch -q -c base-work "$init"
  if [[ "$bline" != 0 ]]; then
    numbered "$OVL/$bfile" "$bline" "base edit"
    git -C "$OVL" add -A
    git -C "$OVL" commit -q -m "base moves"
  fi
  git -C "$OVL" update-ref refs/remotes/origin/main HEAD
  git -C "$OVL" switch -q -c claude/republished
  GIT_COMMITTER_DATE='2050-01-01T00:00:00Z' \
    git -C "$OVL" cherry-pick "$init..claude/dup" >/dev/null
  git -C "$OVL" update-ref refs/remotes/origin/claude/republished HEAD
  git -C "$OVL" switch -q claude/dup
}

# add_noise EPOCH -> 205 commits on origin/noise, the first at EPOCH. One more
# than the probe's 200-commit window can hold, written by fast-import because a
# commit per process is minutes on Windows.
add_noise() {
  local epoch="$1" i
  {
    for i in $(seq 1 205); do
      printf 'commit refs/remotes/origin/noise\n'
      printf 'committer Test <test@example.com> %d +0000\n' "$((epoch + i))"
      printf 'data 5\nnoise\n'
      [[ "$i" == 1 ]] && printf 'from %s\n' "$(git -C "$OVL" rev-parse main)"
      printf 'M 644 inline noise.txt\ndata %d\n%d\n' "$(( ${#i} + 1 ))" "$i"
    done
  } | git -C "$OVL" fast-import --quiet
}

orphan_count() { git -C "$OVL" rev-list --count claude/dup --not --remotes; }
RESET_MAIN='git reset --hard origin/main'

#     The base did not move: a plain republish, where even the trees agree.
make_republish_repo file.txt 0
check "[republish] precondition: two commits only claude/dup reaches" 2 \
  "$(orphan_count)"
check "[republish] base unmoved -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
check "[dontAsk] [republish] base unmoved -> allow" allow \
  "$(decision_for "$(push_mode "$RESET_MAIN" 'dontAsk')" "$OVL")"
#     Shared is answered first, so the proof never reaches a protected branch.
check "[configured] [republish] base unmoved -> ask" ask \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=claude/dup')"

#     Whitespace is content. Re-indenting the published tip locally changes no
#     word a `--stable` patch-id sees, so it matched and the reset dropped the
#     fix; the allow above is this case's control.
make_republish_repo file.txt 0
numbered "$OVL/other.txt" 30 "  dup thirty"
git -C "$OVL" commit -q --amend -am "thirty"
check "[republish] precondition: the re-indented tip is unreachable" 2 \
  "$(orphan_count)"
check "[republish] a whitespace-only local amend -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     So is a byte that is not UTF-8 (Q478): the same one in both matches, and
#     a local change from one to another is a change only this branch holds.
make_republish_repo file.txt 0
for branch in claude/republished claude/dup; do
  git -C "$OVL" switch -q "$branch"
  numbered "$OVL/other.txt" 30 "$LATIN1"
  git -C "$OVL" commit -q --amend -am "thirty"
done
git -C "$OVL" update-ref refs/remotes/origin/claude/republished claude/republished
git -C "$OVL" commit -q --amend -m "thirty" --date='2050-01-01T00:00:00Z'
check "[republish] precondition: the Latin-1 tip is unreachable" 2 \
  "$(orphan_count)"
check "[republish] the same Latin-1 line published -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
numbered "$OVL/other.txt" 30 $'caf\xe8'
git -C "$OVL" commit -q --amend -am "thirty"
check "[republish] a local change of one Latin-1 byte -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
numbered "$OVL/other.txt" 30 "$LATIN1"$'\r'
git -C "$OVL" -c core.autocrlf=false commit -q --amend -am "thirty"
check "[republish] a local change of a line ending -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     A patch-id never sees the message, so a local reword matched its published
#     original and the reset dropped the new one (Q227). A rebase carries each
#     message over, so the match must carry the orphan's message too. The
#     second reword borrows the OTHER commit's message, which a check against
#     every published message would accept: the pairing is per commit.
make_republish_repo file.txt 0
git -C "$OVL" commit -q --amend -m "thirty, reworded"
check "[republish] precondition: the reworded tip is unreachable" 2 \
  "$(orphan_count)"
check "[republish] a message-only local amend -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
make_republish_repo file.txt 0
git -C "$OVL" commit -q --amend -m "ten"
check "[republish] a reword to the other commit's message -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     The base moved in the same file but outside the diff's context (line 10's
#     context is 7-13), then in a file the branch never touches. The trees
#     differ in both; the diffs do not.
make_republish_repo file.txt 20
check "[republish] precondition: base moved, two orphans" 2 "$(orphan_count)"
check "[republish] base moved outside the context -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
make_republish_repo third.txt 5
check "[republish] base moved in another file -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     Inside the context: the replayed diff's context lines changed, so no
#     patch-id can match and the deny stands. This is the floor, not a gap.
make_republish_repo file.txt 12
check "[republish] precondition: inside-context replay applied" 2 \
  "$(git -C "$OVL" rev-list --count origin/main..origin/claude/republished)"
check "[republish] base moved inside the context -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
check_text "[republish] the surviving deny names the per-commit check" has \
  'git cherry <remote-branch> <branch>' \
  "$(reason_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     Partial and extra: every orphan needs an equivalent. Half a republish
#     leaves one commit only here, and an empty commit has no patch-id at all.
make_republish_repo third.txt 5
git -C "$OVL" update-ref refs/remotes/origin/claude/republished \
  origin/claude/republished~1
check "[republish] only one of two commits published -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
make_republish_repo third.txt 5
git -C "$OVL" commit -q --allow-empty -m "only here"
check "[republish] plus an empty commit of its own -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     The orphan side keeps the merge probe's bound of four: a complete
#     republish of five still denies, and four is the control at the edge.
add_republished() {
  local n
  for n in $(seq 1 "$1"); do
    printf '%s\n' "$n" > "$OVL/extra-$n.txt"
    git -C "$OVL" add "extra-$n.txt"
    git -C "$OVL" commit -q -m "extra $n"
  done
  git -C "$OVL" switch -q claude/republished
  GIT_COMMITTER_DATE='2050-01-01T00:00:00Z' \
    git -C "$OVL" cherry-pick "claude/dup~$1..claude/dup" >/dev/null
  git -C "$OVL" update-ref refs/remotes/origin/claude/republished HEAD
  git -C "$OVL" switch -q claude/dup
}
make_republish_repo third.txt 5
add_republished 2
check "[republish] precondition: four orphans" 4 "$(orphan_count)"
check "[republish] four commits, all published -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
make_republish_repo third.txt 5
add_republished 3
check "[republish] precondition: five orphans" 5 "$(orphan_count)"
check "[republish] five commits, all published -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     The comparison window: 205 commits on another remote, older than the
#     republish, leave it at the front -> allow; the same 205 dated after it
#     push it past the 200 the probe reads -> deny. The pair pins the window to
#     date order rather than to how many commits the remotes carry.
make_republish_repo third.txt 5
add_noise 946684800
check "[republish] precondition: more remote commits than the window" 205 \
  "$(git -C "$OVL" rev-list --count origin/noise --not claude/dup origin/main)"
check "[republish] recent republish behind 205 older commits -> allow" allow \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"
make_republish_repo third.txt 5
add_noise 4102444800
check "[republish] republish behind 205 newer commits -> deny" deny \
  "$(decision_for "$(bash_cmd "$RESET_MAIN")" "$OVL")"

#     The delete and the overwrites take the same third question (Q216): what
#     they orphan is what the reset's proof is already taken over, so the same
#     republish covers them. Each repo steps off claude/dup first, since git
#     refuses to delete the branch it is on. All three overwrite spellings on
#     the positive, `-f` alone for the rest, since `overwrite_verdict` serves
#     them from one body. The negatives ask rather than deny: neither caller
#     has a deny arm.
DEL_DUP='git branch -D claude/dup'
OVW_DUP='git branch -f claude/dup origin/main'
make_republish_repo third.txt 5
git -C "$OVL" switch -q base-work
check "[republish] branch -D, base moved in another file -> allow" allow \
  "$(decision_for "$(bash_cmd "$DEL_DUP")" "$OVL")"
check "[dontAsk] [republish] branch -D -> allow" allow \
  "$(decision_for "$(push_mode "$DEL_DUP" 'dontAsk')" "$OVL")"
check "[configured] [republish] branch -D -> ask" ask \
  "$(decision_for "$(bash_cmd "$DEL_DUP")" "$OVL" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=claude/dup')"
for c in "$OVW_DUP" 'git branch -M base-work claude/dup' \
         'git branch -C base-work claude/dup' \
         'git switch -C claude/dup origin/main' \
         'git checkout -B claude/dup origin/main' \
         'git worktree add -B claude/dup ../wt-dup origin/main'; do
  check "[republish] $c -> allow" allow \
    "$(decision_for "$(bash_cmd "$c")" "$OVL")"
done
check "[dontAsk] [republish] branch -f -> allow" allow \
  "$(decision_for "$(push_mode "$OVW_DUP" 'dontAsk')" "$OVL")"
check "[configured] [republish] branch -f -> ask" ask \
  "$(decision_for "$(bash_cmd "$OVW_DUP")" "$OVL" \
     'BRANCH_GUARD_PROTECTED_BRANCHES=claude/dup')"
make_republish_repo file.txt 12
git -C "$OVL" switch -q base-work
check "[republish] branch -D, base moved inside the context -> ask" ask \
  "$(decision_for "$(bash_cmd "$DEL_DUP")" "$OVL")"
check "[republish] branch -f, base moved inside the context -> ask" ask \
  "$(decision_for "$(bash_cmd "$OVW_DUP")" "$OVL")"
make_republish_repo third.txt 5
git -C "$OVL" update-ref refs/remotes/origin/claude/republished \
  origin/claude/republished~1
git -C "$OVL" switch -q base-work
check "[republish] branch -D, only one of two published -> ask" ask \
  "$(decision_for "$(bash_cmd "$DEL_DUP")" "$OVL")"
check "[republish] branch -f, only one of two published -> ask" ask \
  "$(decision_for "$(bash_cmd "$OVW_DUP")" "$OVL")"
make_republish_repo third.txt 5
git -C "$OVL" commit -q --amend -m "thirty, reworded"
git -C "$OVL" switch -q base-work
check "[republish] branch -D, a message-only local amend -> ask" ask \
  "$(decision_for "$(bash_cmd "$DEL_DUP")" "$OVL")"
check "[republish] branch -f, a message-only local amend -> ask" ask \
  "$(decision_for "$(bash_cmd "$OVW_DUP")" "$OVL")"

# --- Worktree grant recording (Q144) -----------------------------------------
# The PreToolUse ask above and workspace-guard's exemption are two halves of one
# contract, and each is green on its own with the other disconnected. This is
# the join: the PostToolUse hook must WRITE the created checkout's resolved path
# into the shared namespace, because that file is the only thing that passes
# between the guards. Every invocation still goes through decision_for, so the
# launcher stays the single entry point -- and `none` is exactly the assertion
# for "a PostToolUse hook emits no decision".
#
# Expected paths go through nat(): the hook records a RESOLVED NATIVE path, so
# under Git Bash on Windows it writes D:\a\... where the harness's own
# `pwd -P` yields /d/a/.... Comparing the two forms fails on Windows alone.
post_payload() {
  jq -nc --arg cmd "$1" --arg cwd "$2" \
    '{tool_name: "Bash", hook_event_name: "PostToolUse",
      session_id: "sess-a", cwd: $cwd, tool_input: {command: $cmd}}'
}
grant_target() {
  jq -r '.grants[0].target' \
    "$1/.claude/bouncer/session-grants/sess-a.json" 2>/dev/null
}
grant_dir_state() {
  [[ -e "$1/.claude/bouncer" ]] && printf 'present' || printf 'absent'
}

GRANT_HOME="$(mktemp -d "$REPO_ROOT/tmp/grant-home.XXXXXX")"
check "[grants] PostToolUse emits no decision" none \
  "$(decision_for "$(post_payload 'git worktree add ../wt-grant feature' "$(nat "$WORK")")" \
     "$WORK" HOME="$GRANT_HOME" BRANCH_GUARD_WORKTREE_GRANTS=1)"
check "[grants] PostToolUse records the created checkout, resolved" \
  "$(nat "$(cd "$WORK" && cd .. && pwd -P)/wt-grant")" \
  "$(grant_target "$GRANT_HOME")"

# The unset control: with the flag off nothing is written at all, so the store's
# absence is the assertion. Without it the case above would pass against a hook
# that recorded unconditionally.
GRANT_HOME_OFF="$(mktemp -d "$REPO_ROOT/tmp/grant-off.XXXXXX")"
decision_for "$(post_payload 'git worktree add ../wt-off feature' "$(nat "$WORK")")" \
  "$WORK" HOME="$GRANT_HOME_OFF" >/dev/null
check "[unset] PostToolUse records nothing" absent \
  "$(grant_dir_state "$GRANT_HOME_OFF")"

# A command that creates no worktree mints no grant, or the recorder is keying
# on the session rather than on what actually ran.
GRANT_HOME_NOOP="$(mktemp -d "$REPO_ROOT/tmp/grant-noop.XXXXXX")"
decision_for "$(post_payload 'git status' "$(nat "$WORK")")" \
  "$WORK" HOME="$GRANT_HOME_NOOP" BRANCH_GUARD_WORKTREE_GRANTS=1 >/dev/null
check "[grants] a non-worktree command records nothing" absent \
  "$(grant_dir_state "$GRANT_HOME_NOOP")"

# `add -b <branch> <path>` puts a branch name where the path would otherwise be.
# Recording `topic` would grant a directory that does not exist and leave the
# real checkout guarded, which is the silent half of getting this wrong.
GRANT_HOME_B="$(mktemp -d "$REPO_ROOT/tmp/grant-b.XXXXXX")"
decision_for "$(post_payload 'git worktree add -b topic ../wt-b' "$(nat "$WORK")")" \
  "$WORK" HOME="$GRANT_HOME_B" BRANCH_GUARD_WORKTREE_GRANTS=1 >/dev/null
GRANT_HOME_C="$(mktemp -d "$REPO_ROOT/tmp/grant-c.XXXXXX")"
decision_for "$(post_payload $'# don\'t\ngit worktree add ../wt-c feature' "$(nat "$WORK")")" \
  "$WORK" HOME="$GRANT_HOME_C" BRANCH_GUARD_WORKTREE_GRANTS=1 >/dev/null
check "[grants] an add under a comment is recorded" \
  "$(nat "$(cd "$WORK" && cd .. && pwd -P)/wt-c")" "$(grant_target "$GRANT_HOME_C")"
check "[grants] add -b records the path, not the branch name" \
  "$(nat "$(cd "$WORK" && cd .. && pwd -P)/wt-b")" \
  "$(grant_target "$GRANT_HOME_B")"

# 29. Command wrappers (Q223). bash runs `timeout 60 git push origin main` as a
#     push, so the guard has to judge it as one rather than as `timeout`. A
#     wrapper is peeled for the protective verdicts only: what it adds --
#     another user, a cleared environment, another directory -- is nothing the
#     classifier read, so a wrapped `allow` still defers. The break-glass
#     lifts through any wrapper that leaves the directory alone, since the loss
#     is the one the classifier measured. Its own repo, so no earlier section's
#     state leaks in.
WRAP="$(mktemp -d "$REPO_ROOT/tmp/wrap.XXXXXX")"
git -C "$WRAP" init -q -b main
git -C "$WRAP" config user.name "Test"
git -C "$WRAP" config user.email "test@example.com"
printf 'hello\n' > "$WRAP/file.txt"
git -C "$WRAP" add file.txt
git -C "$WRAP" commit -q -m init
git -C "$WRAP" checkout -q -b claude/x

#     29a. Every wrapper, and each option shape whose arity decides where the
#     command starts: a value missed leaves it standing as the program, a value
#     invented swallows `git`. The bare push is the control.
check "[wrap] control: push --force origin main -> ask" ask \
  "$(decision_for "$(bash_payload 'git push --force origin main')" "$WRAP")"
for w in 'env' 'env -i' 'env -' 'env FOO=1' 'env -u FOO' 'env -uFOO' \
         'env -iu FOO' 'env --unset FOO' 'env --uns FOO' 'env FOO[0]=x' \
         'env -a x' 'env --argv0 x' 'env -ia x' \
         "env 'a b=c'" 'env =x' 'command' 'command -p' 'nohup' 'nice' \
         'nice -n 5' 'nice -10' 'timeout 60' 'timeout -s KILL 60' \
         'timeout --kill-after=2 60' 'timeout --kill 2 60' 'timeout -- 60' \
         'stdbuf -o0' 'stdbuf -o 0' 'setsid -w' 'time' 'time -p' 'exec' \
         'exec -a x' 'sudo' 'sudo -u root' 'sudo -uroot' 'sudo -nu root' \
         'sudo -r role -t type' 'sudo --us root' 'sudo FOO=1' \
         'sudo -u x env A=1 timeout 5 nohup' 'sudo A=1 -u root' \
         'sudo A=1 -u root B=2 -n' 'sudo -i' 'sudo -iu root' 'sudo --login' \
         'sudo --login-c cls'; do
  check "[wrap] $w git push --force origin main -> ask" ask \
    "$(decision_for "$(bash_payload "$w git push --force origin main")" "$WRAP")"
done
#     A wrapper named by absolute path. The command goes to jq on stdin: as an
#     argument starting with `/`, Git Bash rewrites it to a Windows path before
#     jq sees it, so the hook would be judging `C:/Program Files/…`.
check "[wrap] /usr/bin/env git push --force origin main -> ask" ask \
  "$(decision_for "$(printf '%s' '/usr/bin/env git push --force origin main' \
     | jq -Rsc '{tool_name: "Bash", tool_input: {command: .}}')" "$WRAP")"
#     `env -S` carries the command inside its value, in each spelling.
for s in "-S 'git push --force origin main'" "-S'git push --force origin main'" \
         "--split-string='git push --force origin main'"; do
  check "[wrap] env $s -> ask" ask \
    "$(decision_for "$(bash_payload "env $s")" "$WRAP")"
done
#     The other protective paths reach through a wrapper too, unattended included.
git -C "$WRAP" checkout -q main
check "[wrap] nohup git commit on main -> ask" ask \
  "$(decision_for "$(bash_payload 'nohup git commit -m x')" "$WRAP")"
check "[wrap][dontAsk] timeout 5 git commit on main -> deny" deny \
  "$(decision_for "$(bash_mode 'timeout 5 git commit -m x' dontAsk)" "$WRAP")"
git -C "$WRAP" checkout -q claude/x
check "[wrap] sudo gh repo delete -> ask" ask \
  "$(decision_for "$(bash_payload 'sudo gh repo delete o/r --yes')" "$WRAP")"

#     29b. Where nothing runs, there is nothing to judge: `command -v` looks a
#     name up, and env/sudo stop taking options at the first assignment, so
#     `env A=1 -i git …` runs a program called `-i` (GNU and BSD env alike).
check "[wrap] command -v git push origin main -> none" none \
  "$(decision_for "$(bash_payload 'command -v git push origin main')" "$WRAP")"
check "[wrap] env A=1 -i git push origin main -> none" none \
  "$(decision_for "$(bash_payload 'env A=1 -i git push origin main')" "$WRAP")"
#     sudo is the exception: it goes back to its options after each operand
#     (29a's `sudo A=1 -u root`), and after `--` it assigns nothing, so
#     `sudo -- A=1 git …` runs a program called `A=1` (Q275).
check "[wrap] sudo -- A=1 git push origin main -> none" none \
  "$(decision_for "$(bash_payload 'sudo -- A=1 git push origin main')" "$WRAP")"

#     29c. A wrapped allow defers, each beside the unwrapped control that allows.
for c in 'git status' 'git push' 'gh pr view 1'; do
  check "[wrap] control: $c -> allow" allow \
    "$(decision_for "$(bash_payload "$c")" "$WRAP")"
  check "[wrap] timeout 5 $c -> none" none \
    "$(decision_for "$(bash_payload "timeout 5 $c")" "$WRAP")"
done

#     29d. The break-glass lifts through a wrapper, armed from a prefix in
#     front of it or from an operand `env` or `sudo` assigns, since either one
#     sets the variable. The unwrapped lift is the control, and the unarmed
#     wrapped deny names the prefix where the unwrapped one does.
printf 'dirty\n' >> "$WRAP/file.txt"
check "[wrap][dontAsk] control: override on reset --hard, dirty -> allow" allow \
  "$(decision_for "$(bash_mode "$OVR git reset --hard" dontAsk)" "$WRAP")"
for w in 'timeout 5' 'env' 'env -i' 'env TZ=UTC' 'nice' 'nohup' 'command' \
         'stdbuf -o0' 'setsid' 'time' 'exec' 'sudo' 'sudo -u root' \
         'timeout 5 sudo -n'; do
  check "[wrap][dontAsk] override on $w reset --hard, dirty -> allow" allow \
    "$(decision_for "$(bash_mode "$OVR $w git reset --hard" dontAsk)" "$WRAP")"
done
for w in 'env BRANCH_GUARD_OVERRIDE=why' 'env -i BRANCH_GUARD_OVERRIDE=why' \
         "env 'BRANCH_GUARD_OVERRIDE=why'" 'env TZ=UTC BRANCH_GUARD_OVERRIDE=why' \
         'timeout 5 env BRANCH_GUARD_OVERRIDE=why' \
         'sudo BRANCH_GUARD_OVERRIDE=why' 'sudo -u root BRANCH_GUARD_OVERRIDE=why' \
         'sudo BRANCH_GUARD_OVERRIDE=why -u root' \
         'sudo TZ=UTC -n BRANCH_GUARD_OVERRIDE=why'; do
  check "[wrap][dontAsk] $w git reset --hard, dirty -> allow" allow \
    "$(decision_for "$(bash_mode "$w git reset --hard" dontAsk)" "$WRAP")"
done
#     What does not arm. env exports `NAME[0]` and `NAME+` under those literal
#     names, so neither sets the variable; an empty reason is the switch-off
#     spelling; and the name as an argument to anything else is a positional.
for c in 'env BRANCH_GUARD_OVERRIDE[0]=why git reset --hard' \
         'env BRANCH_GUARD_OVERRIDE+=why git reset --hard' \
         'env BRANCH_GUARD_OVERRIDE= git reset --hard' \
         "sudo BRANCH_GUARD_OVERRIDE='  ' git reset --hard" \
         'echo env BRANCH_GUARD_OVERRIDE=why; timeout 5 git reset --hard' \
         'timeout 5 git reset --hard BRANCH_GUARD_OVERRIDE=why'; do
  check "[wrap][dontAsk] $c, dirty -> deny" deny \
    "$(decision_for "$(bash_mode "$c" dontAsk)" "$WRAP")"
done
#     After `--` sudo assigns nothing, so this runs a program called the
#     assignment and no git at all.
check "[wrap][dontAsk] sudo -- BRANCH_GUARD_OVERRIDE=why git reset --hard -> none" none \
  "$(decision_for "$(bash_mode 'sudo -- BRANCH_GUARD_OVERRIDE=why git reset --hard' dontAsk)" "$WRAP")"
#     A wrapper that changes directory keeps the ask whatever arms it, as
#     `git -C` does: the loss lands in a checkout the session may not own.
for c in "$OVR git -C . reset --hard" "$OVR env -C . git reset --hard" \
         "$OVR sudo -D . git reset --hard" "$OVR sudo -i git reset --hard" \
         'env -C . BRANCH_GUARD_OVERRIDE=why git reset --hard'; do
  check "[wrap][dontAsk] $c, dirty -> deny" deny \
    "$(decision_for "$(bash_mode "$c" dontAsk)" "$WRAP")"
done
check_text "[wrap][dontAsk] wrapped deny names the prefix" has \
  'BRANCH_GUARD_OVERRIDE=<reason>' \
  "$(reason_for "$(bash_mode 'timeout 5 git reset --hard' dontAsk)" "$WRAP")"
check_text "[wrap][dontAsk] a directory-changing wrapper's deny does not" lacks \
  'BRANCH_GUARD_OVERRIDE' \
  "$(reason_for "$(bash_mode 'env -C . git reset --hard' dontAsk)" "$WRAP")"
git -C "$WRAP" checkout -q -- file.txt

#     29e. A wrapper that changes to a literal directory is followed the way
#     `git -C` is (Q251), so the branch judged is the one checked out there. From
#     the feature branch, a commit into a sibling checkout on `main` asks in
#     every spelling; from `main`, one into the feature checkout lands on a
#     branch where a wrapped allow defers. `git -C` is the control on each side.
WRAP_MAIN="$WRAP.main"
git -C "$WRAP" worktree add -q "$WRAP_MAIN" main
SIB="../$(basename "$WRAP_MAIN")"
check "[wrap] control: git -C <main sibling> commit -> ask" ask \
  "$(decision_for "$(bash_payload "git -C $SIB commit -m x")" "$WRAP")"
for w in "env -C $SIB" "env -C$SIB" "env --chdir=$SIB" "env --chdir $SIB" \
         "env --ch $SIB" "env -C '$(nat "$WRAP_MAIN")'" "sudo -D $SIB" \
         "sudo --chdir=$SIB" "env -u X sudo -D $SIB"; do
  check "[wrap] $w git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$w git commit -m x")" "$WRAP")"
done
check "[wrap] env -C .. git -C <main sibling> commit -> ask" ask \
  "$(decision_for "$(bash_payload "env -C .. git -C $(basename "$WRAP_MAIN") commit -m x")" "$WRAP")"
#     A directory only the shell can compute, and a chroot, name no tree here,
#     so the commit asks from either branch (Q331) rather than reading the
#     session's own. `$(echo ..)` splits before git is reached, so no git
#     segment is judged at all and the feature-branch side has no decision.
for w in 'env -C "$X"' 'env -C $(echo ..)' 'env -C ~/x' "sudo -R $SIB"; do
  check "[wrap] $w git commit from main -> ask" ask \
    "$(decision_for "$(bash_payload "$w git commit -m x")" "$WRAP_MAIN")"
done
for w in 'env -C "$X"' 'env -C ~/x' "sudo -R $SIB"; do
  check "[wrap] $w git commit from the feature branch -> ask" ask \
    "$(decision_for "$(bash_payload "$w git commit -m x")" "$WRAP")"
done
check "[wrap] env -C \$(echo ..) git commit from the feature branch -> none" none \
  "$(decision_for "$(bash_payload 'env -C $(echo ..) git commit -m x')" "$WRAP")"
WRAP_FEAT="../$(basename "$WRAP")"
check "[wrap] control: from main, env git commit -> ask" ask \
  "$(decision_for "$(bash_payload 'env git commit -m x')" "$WRAP_MAIN")"
check "[wrap] control: from main, git -C <feature> commit -> allow" allow \
  "$(decision_for "$(bash_payload "git -C $WRAP_FEAT commit -m x")" "$WRAP_MAIN")"
check "[wrap] from main, env -C <feature> git commit -> none" none \
  "$(decision_for "$(bash_payload "env -C $WRAP_FEAT git commit -m x")" "$WRAP_MAIN")"

#     29f. A repository named by option or variable is one the hook can't place
#     (Q331), so the branch-sensitive verbs ask rather than read the session's
#     own branch -- from the feature branch as from main, and whether the
#     repository named is the sibling on main or this same feature checkout.
#     `git -C` is the control: literal, it is followed and judged where it lands.
GD_MAIN="$(nat "$(git -C "$WRAP_MAIN" rev-parse --absolute-git-dir)")"
GD_FEAT="$(nat "$(git -C "$WRAP" rev-parse --absolute-git-dir)")"
for from in "$WRAP" "$WRAP_MAIN"; do
  for gd in "$GD_MAIN" "$GD_FEAT"; do
    for r in "git --git-dir='$gd' --work-tree=. commit -m x" \
             "git --git-dir '$gd' commit -m x" "GIT_DIR='$gd' git commit -m x" \
             "GIT_COMMON_DIR='$gd' git commit -m x" \
             "env GIT_DIR='$gd' git commit -m x" "git --git-dir='$gd' merge x" \
             "GIT_DIR='$gd' git rebase x" "git --git-dir='$gd' pull" \
             "git --git-dir='$gd' push" "GIT_DIR='$gd' git push origin HEAD"; do
      check "[repo] $(basename "$from"): $r -> ask" ask \
        "$(decision_for "$(bash_payload "$r")" "$from")"
    done
  done
  check "[repo] $(basename "$from"): git -C \"\$X\" commit -> ask" ask \
    "$(decision_for "$(bash_payload 'git -C "$X" commit -m x')" "$from")"
done
check_text "[repo] the ask says the repository can't be named" has "can't name" \
  "$(reason_for "$(bash_payload "GIT_DIR='$GD_MAIN' git commit -m x")" "$WRAP")"
check "[repo] --git-dir push under the protected policy -> ask" ask \
  "$(decision_for "$(bash_payload "git --git-dir='$GD_MAIN' push")" "$WRAP" \
     BRANCH_GUARD_PUSH_POLICY=protected)"
check "[repo] --git-dir push under the off policy -> none" none \
  "$(decision_for "$(bash_payload "git --git-dir='$GD_MAIN' push")" "$WRAP" \
     BRANCH_GUARD_PUSH_POLICY=off)"
#     A work tree, index or object store moved on its own leaves HEAD where git
#     finds it from the directory, so the commit is judged on the session's
#     branch in both directions, and nothing read-only starts asking.
for r in "git --work-tree=$SIB commit -m x" "GIT_WORK_TREE=$SIB git commit -m x" \
         "GIT_INDEX_FILE=../idx git commit -m x"; do
  check "[repo] feature: $r -> allow" allow \
    "$(decision_for "$(bash_payload "$r")" "$WRAP")"
done
check "[repo] main: git --work-tree=<feature> commit -> ask" ask \
  "$(decision_for "$(bash_payload "git --work-tree=$WRAP_FEAT commit -m x")" "$WRAP_MAIN")"
for r in "git --git-dir='$GD_MAIN' log -1" "GIT_DIR='$GD_MAIN' git status" \
         'git -C "$X" diff' "git --git-dir='$GD_MAIN' switch -c q331-new"; do
  check "[repo] feature: $r -> allow" allow \
    "$(decision_for "$(bash_payload "$r")" "$WRAP")"
done

#     29g. A `cd` to a double-quoted `$(git rev-parse --show-toplevel)` or
#     `$(pwd)` is followed (Q347), so the commit is judged on the branch where
#     it lands. From the feature branch, one into the sibling on `main` asks
#     instead of reading the session's branch; from `main`, one into the
#     feature checkout no longer asks on `main`'s account. Quoted so bash reads
#     it as text, or spelled another way, the target is not followed, and
#     29i's ask is what is left.
mkdir -p "$WRAP/sub"
for c in 'cd "$(git rev-parse --show-toplevel)"' 'cd "$( git  rev-parse --show-toplevel )"' \
         'cd "$(pwd)"' 'cd -P "$(pwd)"/..' ; do
  check "[cd-subst] feature: $c && git commit -> allow" allow \
    "$(decision_for "$(bash_payload "$c && git commit -m x")" "$WRAP/sub")"
done
for c in "cd \"\$(git rev-parse --show-toplevel)/$SIB\"" "cd \"\$(pwd)\"/$SIB"; do
  check "[cd-subst] feature: $c && git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$c && git commit -m x")" "$WRAP")"
  check "[cd-subst] feature: $c; git push -> ask" ask \
    "$(decision_for "$(bash_payload "$c; git push origin HEAD")" "$WRAP")"
done
check "[cd-subst] feature: a commit in a substitution after the cd -> ask" ask \
  "$(decision_for "$(bash_payload "cd \"\$(pwd)/$SIB\"; echo \"\$(git commit -m x)\"")" "$WRAP")"
for c in 'cd "$X"' "cd '\$(pwd)'/$SIB" "cd \"\\\$(pwd)/$SIB\"" "cd \"\$(pwd -P)/$SIB\"" \
         "cd \"\$(pwd)\$X/$SIB\""; do
  check "[cd-subst] feature: $c && git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$c && git commit -m x")" "$WRAP")"
done
check "[cd-subst] main: cd \"\$(git rev-parse --show-toplevel)\" && git commit -> ask" ask \
  "$(decision_for "$(bash_payload 'cd "$(git rev-parse --show-toplevel)" && git commit -m x')" "$WRAP_MAIN")"
check "[cd-subst] main: cd <toplevel>/<feature> && git commit -> none" none \
  "$(decision_for "$(bash_payload "cd \"\$(git rev-parse --show-toplevel)/$WRAP_FEAT\" && git commit -m x")" "$WRAP_MAIN")"
check "[cd-subst] main: an escaped \$( ) elsewhere does not hide the cd -> none" none \
  "$(decision_for "$(bash_payload "cd \"\$(pwd)/$WRAP_FEAT\" && git commit -m '\\\$(COSIGN)'")" "$WRAP_MAIN")"
rmdir "$WRAP/sub"

#     29h. A `cd` to a variable a leading literal assignment set is followed
#     too (Q347), the binder substituting the value into the `cd` target as it
#     does into git words. A `$S` single-quoted into a literal is not one.
WRAP_UP="$(nat "$(dirname "$WRAP")")"
WRAP_MAIN_N="$(nat "$WRAP_MAIN")"
check "[cd-bound] feature: S=<parent>; cd \"\$S/<main>\" && git commit -> ask" ask \
  "$(decision_for "$(bash_payload "S='$WRAP_UP'; cd \"\$S/$(basename "$WRAP_MAIN")\" && git commit -m x")" "$WRAP")"
check "[cd-bound] feature: S=<main>; cd \"\$S\"; git push -> ask" ask \
  "$(decision_for "$(bash_payload "S='$WRAP_MAIN_N'; cd \"\$S\"; git push origin HEAD")" "$WRAP")"
check "[cd-bound] feature: S=<itself>; cd \"\$S\" && git commit -> allow" allow \
  "$(decision_for "$(bash_payload "S='$(nat "$WRAP")'; cd \"\$S\" && git commit -m x")" "$WRAP")"
check "[cd-bound] main: S=<feature>; cd \"\$S\" && git commit -> none" none \
  "$(decision_for "$(bash_payload "S='$(nat "$WRAP")'; cd \"\$S\" && git commit -m x")" "$WRAP_MAIN")"
check "[cd-bound] feature: S=<main>; cd '\$S' (a literal) && git commit -> ask" ask \
  "$(decision_for "$(bash_payload "S='$WRAP_MAIN_N'; cd '\$S' && git commit -m x")" "$WRAP")"
#      Crossing a leading `cd` also lets an assignment after it bind, which is
#      the commoner shape in the replay: a `cd` to the worktree's own path, then
#      a scratch directory, then a commit message read from it.
check "[cd-bound] feature: cd <itself>; S=<dir>; git commit -F \"\$S/m\" -> allow" allow \
  "$(decision_for "$(bash_payload "cd '$(nat "$WRAP")'; S='$WRAP_UP'; git commit -F \"\$S/m\"")" "$WRAP")"
check "[cd-bound] feature: cd <main>; S=<dir>; git commit -F \"\$S/m\" -> ask" ask \
  "$(decision_for "$(bash_payload "cd '$WRAP_MAIN_N'; S='$WRAP_UP'; git commit -F \"\$S/m\"")" "$WRAP")"

#      The walk crosses a command that sets no shell variable, which is the
#      commonest way the target is out of reach: a scratch directory cleared and
#      remade before the `cd`. From `main`, a literal target leaves no decision,
#      so an ask is the walk having stopped; from the feature branch the
#      sibling on `main` asks either way, and the allow is what tells them apart.
CROSS_F="S='$(nat "$WRAP")'"
for x in 'rm -rf "$S/none" && mkdir -p "$S"' 'set -euo pipefail' "printf '%s\\n' S" \
         'ls "${S%/}" "${S:-x}" >/dev/null' 'H=$PWD/x' 'H="$(date)"' 'true && H=x' 'H=x | cat' \
         "awk 'NR>1' /dev/null" '/bin/echo S=x' "bash -c 'S=x'" 'printf -- --- S' \
         'echo "${PIPESTATUS[0]} ${T:0:7}"' 'echo "\$T"' '(cd / && ls)' '(T=x)' \
         "printf '\$T%s' x" "(true); $CROSS_F"; do
  check "[cd-cross] feature: S=<itself>; $x; cd \"\$S\" -> followed" none \
    "$(decision_for "$(bash_payload "$CROSS_F; $x; cd \"\$S\" && git commit -m x")" "$WRAP_MAIN")"
done
check "[cd-cross] feature: echo; S=<itself>; cd \"\$S\" && git commit -> allow" allow \
  "$(decision_for "$(bash_payload "echo hi; $CROSS_F; cd \"\$S\" && git commit -m x")" "$WRAP")"
check "[cd-cross] feature: mkdir; S=<main>; cd \"\$S\" && git commit -> ask" ask \
  "$(decision_for "$(bash_payload "mkdir -p x; S='$WRAP_MAIN_N'; cd \"\$S\" && git commit -m x")" "$WRAP")"
check "[cd-cross] main: S=<feature>; (cd \"\$S\" && git commit) -> none" none \
  "$(decision_for "$(bash_payload "$CROSS_F; (cd \"\$S\" && git commit -m x)")" "$WRAP_MAIN")"
#      A function body runs with the value `$S` has when it is called.
for f in 'f() { cd "$S" && git commit -m x; }' 'f() ( cd "$S" && git commit -m x )' \
         'function f { cd "$S" && git commit -m x; }' 'ls() ( cd "$S" && git commit -m x )'; do
  check "[cd-cross] feature: S=<itself>; $f; S=<main>; <call> -> ask" ask \
    "$(decision_for "$(bash_payload "$CROSS_F; $f; S='$WRAP_MAIN_N'; f; ls")" "$WRAP")"
done
#      What may set the variable stops it, whichever command holds it: bash runs
#      an expansion in the shell itself, so `mkdir "$((S=5))"` assigns. The
#      last two leave `$S` alone and only cost the ask, and `mkcd` stands for a
#      function the profile defines; the rest change it in bash 5.3.
for x in 'mkdir -p "$((S=5))"' 'rm -f "$[S=6]"' 'ls ${A[S=7]}' 'ls "${T:0:S=1}"' 'ls ${T:-$((S=4))}' \
         'echo ${ S=x; }' 'echo x {S}>/dev/null' 'printf -v S x' "printf '%n' S" "printf '%-5n' S" \
         'printf "$F" S' 'unset S' 'read -r S </dev/null' 'export S=x' 'eval S=x' '. ./env.sh' 'S+=x' \
         'f() { S=x; }; f' '{ S=x; }' 'for S in x; do :; done' 'S="$(date)"' 'true && S=x' 'S=x || true' \
         'IFS=/' 'mkcd x' 'let S=5' 'git log -n "$((S=1))"' "printf -- '%n' S" '((S=5))' 'S=(x)' \
         'rm() { S=x; }; rm' '(S=x)' 'echo "\$S"' \
         '((T=S=5))' 'echo x {S[0]}>/dev/null' 'echo ${?:S=1}' 'echo ${#:S=1}' 'echo ${-:S=0}' 'echo ${T@P}' \
         'printf {-v,S,x}' 'printf {-v,"S",x}' $'printf \\\n-v S x' "printf \$X'-v' S x" 'printf [-]v S x' \
         $'echo $\\\n{A[S=5]}'; do
  check "[cd-cross] feature: S=<itself>; $x; cd \"\$S\" -> ask" ask \
    "$(decision_for "$(bash_payload "$CROSS_F; $x; cd \"\$S\" && git commit -m x")" "$WRAP")"
done
for x in 'printf "{%s}\n" x' "printf '\$S'" 'echo "${T:-x}${T%/*}${#T}${T[0]}${T:0:7}${T@Q}${?}${#}"'; do
  check "[cd-cross] feature: S=<itself>; $x; cd \"\$S\" -> allow" allow \
    "$(decision_for "$(bash_payload "$CROSS_F; $x; cd \"\$S\" && git commit -m x")" "$WRAP")"
done
#      A quote or an escape inside a reference makes it another one or none, and
#      the lexer joins what it split: `$"S"` is the word `S`, and `$S"x"` is `$S`
#      with an `x` after it.
for t in '$"S"' '$\S' '"$"S' '$""S' '$"{S}"' '\$S' '"\$S"' '$T"S"' '$T\S'; do
  check "[cd-cross] main: S=<feature>; cd $t -> ask" ask \
    "$(decision_for "$(bash_payload "$CROSS_F; TS=\$S; ls; cd $t; git commit -m x")" "$WRAP_MAIN")"
done
for t in '"$S"' '${S}""' '"$S"/.' '"$S/"."/"'; do
  check "[cd-cross] main: S=<feature>; cd $t -> none" none \
    "$(decision_for "$(bash_payload "$CROSS_F; TS=\$S; ls; cd $t; git commit -m x")" "$WRAP_MAIN")"
done

#     29i. A `cd` the hook can't follow leaves the branch unread, as a repository
#     it can't name does (Q347), so the branch-sensitive verbs ask from any
#     branch. The session's own was the answer before, which let a commit there
#     through from a feature branch wherever `$X` pointed.
for c in 'cd "$X"' 'cd -' 'cd' 'cd "$(dirname "$X")"' 'cd ~nobody/x' '{ cd "$X"; }' 'cd "$X" || exit' \
         'if true; then cd "$X"; fi' 'cd "$X"; cd sub'; do
  for g in 'git commit -m x' 'git merge y' 'git push' 'git branch -m y' 'echo "$(git commit -m x)"' "sh -c 'git commit -m x'"; do
    check "[unfollowed] feature: $c; $g -> ask" ask \
      "$(decision_for "$(bash_payload "$c; $g")" "$WRAP")"
  done
done
check "[unfollowed] feature: sh -c 'cd \"\$X\" && git commit' -> ask" ask \
  "$(decision_for "$(bash_payload "sh -c 'cd \"\$X\" && git commit -m x'")" "$WRAP")"
#      `-m <new>` renames the branch checked out, so it is one of them; `-m <old>
#      <new>` names its own, and a detached HEAD has none to rename.
for c in 'cd - && git branch --move y' 'git -C "$X" branch -m y'; do
  check "[unfollowed] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$WRAP_MAIN")"
done
for c in 'cd "$X" && git branch -m z y' 'cd new && git branch -m y' 'cd "$X" && git branch -c y'; do
  check "[unfollowed] feature: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$WRAP")"
done
check_text "[unfollowed] the ask says the repository can't be named" has "can't name" \
  "$(reason_for "$(bash_payload 'cd "$X" && git commit -m x')" "$WRAP")"
check "[unfollowed][dontAsk] cd \"\$X\" && git commit -> deny" deny \
  "$(decision_for "$(bash_mode 'cd "$X" && git commit -m x' dontAsk)" "$WRAP")"
#      A read, a verb that adds nothing to the branch, and a `cd` bash undoes
#      ask nothing, and a target named after one is judged where it lands.
for c in 'cd "$X" && git status' 'cd "$X" && git add .' 'cd "$X" && git fetch' '(cd "$X"); git commit -m x' \
         'cd "$X" | cat; git commit -m x' "cd \"\$X\"; git -C '$(nat "$WRAP")' commit -m x" \
         "cd \"\$X\"; cd '$(nat "$WRAP")'; git commit -m x"; do
  check "[unfollowed] feature: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$WRAP")"
done
#      A push that names a protected branch needs no branch read, so it asks
#      from a directory the hook can't name, or one the command makes, while a
#      push of anything else into the second is still undecided (Q455).
for c in 'cd "$X" && git push origin main' 'git clone -q u new && cd new && git push origin main' \
         'S=/nonexist/new; git clone -q u $S; cd $S && git push -q origin HEAD:main' \
         'git -C ./new push origin +HEAD:refs/heads/master' 'cd new && git push origin x main'; do
  check "[unfollowed] feature: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$WRAP")"
done
check_text "[unfollowed] the push ask names the branch" has "protected branch 'main'" \
  "$(reason_for "$(bash_payload 'cd "$X" && git push origin main')" "$WRAP")"
check "[unfollowed] feature: cd new && git push origin x -> none" none \
  "$(decision_for "$(bash_payload 'cd new && git push origin x')" "$WRAP")"
check "[unfollowed] off policy: cd new && git push origin main -> none" none \
  "$(decision_for "$(bash_payload 'cd new && git push origin main')" "$WRAP" BRANCH_GUARD_PUSH_POLICY=off)"
#      An unquoted `~` is the home directory, so it is followed. Quoted or
#      escaped it is a name, and a command that sets HOME moves it.
for c in 'cd ~' 'cd ~/.' 'cd ~ && cd .'; do
  check "[tilde] HOME=<main>, feature: $c; git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$c; git commit -m x")" "$WRAP" HOME="$WRAP_MAIN_N")"
  check "[tilde] HOME=<itself>, feature: $c; git commit -> allow" allow \
    "$(decision_for "$(bash_payload "$c; git commit -m x")" "$WRAP" HOME="$(nat "$WRAP")")"
done
for c in 'cd ~/"."' "cd ~/'.'" 'T=.; cd ~/$T'; do
  check "[tilde] HOME=<itself>, main: $c; git commit -> none" none \
    "$(decision_for "$(bash_payload "$c; git commit -m x")" "$WRAP_MAIN" HOME="$(nat "$WRAP")")"
done
for c in 'cd "~"' "cd '~/.'" 'cd \~' 'cd ~"/."' 'cd ~\/.' 'cd ~""/.' 'T=/.; cd ~$T' 'T=.; cd "~/$T"' \
         'HOME=/x; cd ~' 'unset HOME; cd ~'; do
  check "[tilde] HOME=<itself>, feature: $c; git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$c; git commit -m x")" "$WRAP" HOME="$(nat "$WRAP")")"
done

#     The ref probes run in the followed tree, and stand down to the unprobed ask
#     where the hook can't name one. A tip nothing else reaches denies when probed.
git -C "$WRAP" checkout -q -b wrap-orphan
git -C "$WRAP" commit -q --allow-empty -m "unreachable from anything"
check "[wrap] control: reset --hard on an irrecoverable tip -> deny" deny \
  "$(decision_for "$(bash_payload 'git reset --hard HEAD~1')" "$WRAP")"
check "[wrap] timeout 5 reset --hard on an irrecoverable tip -> deny" deny \
  "$(decision_for "$(bash_payload 'timeout 5 git reset --hard HEAD~1')" "$WRAP")"
for w in 'env -C .' 'env --chdir=.' 'sudo -D .'; do
  check "[wrap] $w reset --hard on an irrecoverable tip -> deny" deny \
    "$(decision_for "$(bash_payload "$w git reset --hard HEAD~1")" "$WRAP")"
done
for w in 'env -C "$X"' 'sudo -R .' 'sudo -i' 'sudo -iu root' 'sudo --login'; do
  check "[wrap] $w reset --hard on an irrecoverable tip -> ask" ask \
    "$(decision_for "$(bash_payload "$w git reset --hard HEAD~1")" "$WRAP")"
done
#     A repository variable stands the probe down the way `--git-dir` does,
#     since the hook's own git does not inherit it (Q305).
for e in 'GIT_DIR=.git' 'env GIT_WORK_TREE=.' 'sudo GIT_DIR=.git'; do
  check "[env] $e reset --hard on an irrecoverable tip -> ask" ask \
    "$(decision_for "$(bash_payload "$e git reset --hard HEAD~1")" "$WRAP")"
done
#     The break-glass lifts the wrapped deny in an interactive mode too, as it
#     lifts the bare one, and the deny names it. A leading `cd .` stays in the
#     worktree, so it keeps the lift (the 1.11.0 rule).
check_text "[wrap] wrapped irrecoverable-tip deny names the prefix" has \
  'BRANCH_GUARD_OVERRIDE=<reason>' \
  "$(reason_for "$(bash_payload 'timeout 5 git reset --hard HEAD~1')" "$WRAP")"
for c in 'BRANCH_GUARD_OVERRIDE=why git reset --hard HEAD~1' \
         'BRANCH_GUARD_OVERRIDE=why timeout 60 git reset --hard HEAD~1' \
         'env BRANCH_GUARD_OVERRIDE=why git reset --hard HEAD~1' \
         'sudo BRANCH_GUARD_OVERRIDE=why git reset --hard HEAD~1' \
         'cd . && BRANCH_GUARD_OVERRIDE=why git reset --hard HEAD~1' \
         'cd . && BRANCH_GUARD_OVERRIDE=why timeout 60 git reset --hard HEAD~1' \
         'cd . && env BRANCH_GUARD_OVERRIDE=why git reset --hard HEAD~1'; do
  check "[wrap] $c on an irrecoverable tip -> allow" allow \
    "$(decision_for "$(bash_payload "$c")" "$WRAP")"
done

#     29f. A wrapped `worktree add` records no grant: `sudo` makes a checkout
#     the session may not own, and `env -C` puts it somewhere else.
WRAP_HOME="$(mktemp -d "$REPO_ROOT/tmp/wrap-home.XXXXXX")"
decision_for "$(post_payload 'git worktree add ../wt-plain' "$(nat "$WRAP")")" \
  "$WRAP" HOME="$WRAP_HOME" BRANCH_GUARD_WORKTREE_GRANTS=1 >/dev/null
check "[wrap][grants] control: a plain worktree add records" present \
  "$(grant_dir_state "$WRAP_HOME")"
rm -rf "$WRAP_HOME/.claude"
decision_for "$(post_payload 'env -C .. git worktree add wt-wrapped' "$(nat "$WRAP")")" \
  "$WRAP" HOME="$WRAP_HOME" BRANCH_GUARD_WORKTREE_GRANTS=1 >/dev/null
check "[wrap][grants] a wrapped worktree add records nothing" absent \
  "$(grant_dir_state "$WRAP_HOME")"
rm -rf "$WRAP" "$WRAP_MAIN" "$WRAP_HOME"

# 30. Reserved words and compound commands (Q302). A `{`, `if`, `then`, `!` or
#     `do` in command position was read as the program, so the git command
#     behind it went unjudged and the whole command deferred. `( … )` always
#     split, so it is the control. Its own repo: a `main` checkout and a linked
#     worktree on a feature branch, so a `cd` between the two changes the branch.
GRP="$(mktemp -d "$REPO_ROOT/tmp/grp.XXXXXX")"
git -C "$GRP" init -q -b main
git -C "$GRP" config user.name "Test"
git -C "$GRP" config user.email "test@example.com"
git -C "$GRP" commit -q --allow-empty -m init
git -C "$GRP" worktree add -q "$GRP.feat" -b claude/x
GRP_MAIN="../$(basename "$GRP")"
GRP_FEAT="../$(basename "$GRP.feat")"

for c in 'git commit -m x' 'git push --force origin main'; do
  for w in '%s' '( %s )' '{ %s; }' '{ %s; } 2>&1' 'true && { %s; }' \
           'if true; then %s; fi' 'if %s; then echo ok; fi' '! %s' \
           'while true; do %s; break; done' 'for i in 1; do %s; done' \
           'f() { %s; }; f' 'function f { %s; }; f' 'function f() { %s; }; f'; do
    # shellcheck disable=SC2059
    cmd="$(printf "$w" "$c")"
    check "[group] $cmd on main -> ask" ask \
      "$(decision_for "$(bash_payload "$cmd")" "$GRP")"
  done
done
#     The allow side moves with it: a group of safe reads is a safe read.
check "[group] { git status; } -> allow" allow \
  "$(decision_for "$(bash_payload '{ git status; }')" "$GRP")"
check "[group] { git commit; } on a feature branch -> allow" allow \
  "$(decision_for "$(bash_payload '{ git commit -m x; }')" "$GRP.feat")"
#     A quoted reserved word is a program name, not the keyword.
check "[group] '{' git commit on main -> none" none \
  "$(decision_for "$(bash_payload "'{' git commit -m x")" "$GRP")"

#     30a. Where the `cd` lands. bash runs `{ }`, `if` and loop bodies in the
#     current shell, so a `cd` inside one moves what follows, and runs `( )` in
#     a subshell, so leaving one puts the cwd back. Each pair crosses the
#     direction: the commit that lands on the feature branch is a `cd`
#     elsewhere, so it defers; the one that lands on `main` asks.
check "[group] from main, { cd <feat>; git commit; } -> none" none \
  "$(decision_for "$(bash_payload "{ cd $GRP_FEAT; git commit -m x; }")" "$GRP")"
check "[group] from feat, { cd <main>; }; git commit -> ask" ask \
  "$(decision_for "$(bash_payload "{ cd $GRP_MAIN; }; git commit -m x")" "$GRP.feat")"
check "[group] from feat, ( cd <main> ); git commit -> none" none \
  "$(decision_for "$(bash_payload "( cd $GRP_MAIN ); git commit -m x")" "$GRP.feat")"
check "[group] from main, ( cd <feat> ); git commit -> ask" ask \
  "$(decision_for "$(bash_payload "( cd $GRP_FEAT ); git commit -m x")" "$GRP")"
check "[group] from feat, if true; then cd <main>; git commit; fi -> ask" ask \
  "$(decision_for "$(bash_payload "if true; then cd $GRP_MAIN; git commit -m x; fi")" "$GRP.feat")"
#     A pipeline stage and a backgrounded list run in a fork, so a `cd` there,
#     bare or inside a group, is undone when it ends, as in `( )`. Each of
#     these commits on the branch the command started on.
for w in '{ cd %s; } | true; ' '{ cd %s; } |& true; ' '{ cd %s; } & ' \
         'true | { cd %s; }; ' '{ cd %s; } && true & ' 'cd %s | true; ' \
         'cd %s & '; do
  # shellcheck disable=SC2059
  cmd="$(printf "${w}git commit -m x" "$GRP_FEAT")"
  check "[group] from main, $cmd -> ask" ask \
    "$(decision_for "$(bash_payload "$cmd")" "$GRP")"
  # shellcheck disable=SC2059
  cmd="$(printf "${w}git commit -m x" "$GRP_MAIN")"
  check "[group] from feat, $cmd -> none" none \
    "$(decision_for "$(bash_payload "$cmd")" "$GRP.feat")"
done
#     The control: the same group run in the shell keeps its `cd`.
check "[group] from main, { cd <feat>; } && git commit -> none" none \
  "$(decision_for "$(bash_payload "{ cd $GRP_FEAT; } && git commit -m x")" "$GRP")"

#     A body that may not run leaves the cwd unknown after it, so the commit
#     asks, as after a `cd \$VAR`. Each of these lands on `main` whenever the
#     body did not run.
for w in 'if false; then cd %s; fi' 'for i in; do cd %s; done' \
         'f() { cd %s; }' 'function f { cd %s; }' \
         'if false; then cd %s; else git status; fi' \
         'case a in b) cd %s;; esac'; do
  # shellcheck disable=SC2059
  pre="$(printf "$w" "$GRP_FEAT")"
  check "[group] from main, $pre; git commit -> ask" ask \
    "$(decision_for "$(bash_payload "$pre; git commit -m x")" "$GRP")"
done
#     The `else` arm starts where the `if` did, not where the `then` arm left.
check "[group] from main, if …; then cd <feat>; else git commit; fi -> ask" ask \
  "$(decision_for "$(bash_payload "if false; then cd $GRP_FEAT; else git commit -m x; fi")" "$GRP")"
check "[group] from main, case arm cd, next arm git commit -> ask" ask \
  "$(decision_for "$(bash_payload "case a in b) cd $GRP_FEAT;; *) git commit -m x;; esac")" "$GRP")"

#     30b. A `cd` behind `&&` or `||` (Q303). bash may skip it, so past the run
#     of `&&` after it the commit may land in either tree. The session's own
#     checkout is no answer there, so HEAD goes unread and the commit asks.
#     From `main` each of these commits on `main`.
for w in 'false && cd %s; ' 'true || cd %s; ' 'true || cd %s && ' \
         'false && cd %s || ' 'false && { cd %s; }; ' '{ false && cd %s; }; ' \
         'false && cd %s\n'; do
  # shellcheck disable=SC2059
  cmd="$(printf "${w}git commit -m x" "$GRP_FEAT")"
  check "[and-or] from main, $cmd -> ask" ask \
    "$(decision_for "$(bash_payload "$cmd")" "$GRP")"
done
#     Along the run of `&&` the commit runs only if the `cd` did, so it is
#     judged where the `cd` lands, including across a line continued after
#     `&&`; a `cd` that starts its list always runs.
for w in 'true && cd %s && ' 'true && cd %s &&\n' 'cd %s || exit; '; do
  # shellcheck disable=SC2059
  cmd="$(printf "${w}git commit -m x" "$GRP_FEAT")"
  check "[and-or] from main, $cmd -> none" none \
    "$(decision_for "$(bash_payload "$cmd")" "$GRP")"
done
#     From the feature worktree the same reading must not fall back to the
#     session's branch, or a commit bash runs on `main` would lose its ask.
for c in "true && cd $GRP_MAIN; git commit -m x" \
         "true && { cd $GRP_MAIN; }; git commit -m x" \
         "true && cd $GRP_MAIN; echo \"\$(git commit -m x)\"" \
         "true && cd $GRP_MAIN; sh -c 'git commit -m x'"; do
  check "[and-or] from feat, $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$GRP.feat")"
done
#     A `cd` that stays in the worktree it left lands on the same branch either
#     way, so the commit is judged as if the `cd` ran, and allows.
mkdir -p "$GRP.feat/sub"
for c in 'true && cd sub && git status; git commit -m x' \
         'false && cd .; git commit -m x' 'true || cd sub; git commit -m x'; do
  check "[and-or] from feat, $c -> allow" allow \
    "$(decision_for "$(bash_payload "$c")" "$GRP.feat")"
done
check "[and-or] from feat/sub, true && cd ..; git commit -> allow" allow \
  "$(decision_for "$(bash_payload 'true && cd ..; git commit -m x')" "$GRP.feat/sub")"
check "[and-or][dontAsk] from feat, true && cd sub; git commit -> allow" allow \
  "$(decision_for "$(bash_mode 'true && cd sub; git commit -m x' dontAsk)" "$GRP.feat")"
#     A `cd` the hook could not follow anyway asks the same way.
check "[and-or] from feat, true && cd \"\$X\"; git commit -> ask" ask \
  "$(decision_for "$(bash_payload 'true && cd "$X"; git commit -m x')" "$GRP.feat")"

#     30c. A `cd` that may fail (Q436). bash prints an error and stays where it
#     was, so from `main` each of these commits on `main`. The hook judges the
#     command both ways, and asks if either would. bash 5 fails a second
#     operand; `/bin/bash` on macOS is 3.2, which takes the first.
for c in 'cd ./nonexist; git commit -m x' 'cd ./file.txt; git commit -m x' \
         'cd /nonexist; git commit -m x' "cd $GRP_FEAT/nonexist; git commit -m x" \
         "cd nonexist/../$GRP_FEAT; git commit -m x" \
         'cd "$(git rev-parse --show-toplevel)/nonexist"; git commit -m x' \
         '{ cd ./nonexist; }; git commit -m x' \
         'cd ./nonexist || git commit -m x' '! cd ./nonexist && git commit -m x' \
         'cd ./nonexist && { true; }; git commit -m x' \
         'x=${ cd ./nonexist; }; git commit -m x' \
         'cd ./nonexist; echo "$(git commit -m x)"' \
         'echo "$(cd ./nonexist; git commit -m x)"' \
         "sh -c 'cd ./nonexist; git commit -m x'" \
         "cd $GRP_FEAT extra; git commit -m x" \
         "cd -- $GRP_FEAT extra; git commit -m x" \
         "cd $GRP_FEAT -P; git commit -m x" \
         "cd -x $GRP_FEAT; git commit -m x" "cd -@ $GRP_FEAT; git commit -m x" \
         'mkdir n; cd n; git commit -m x'; do
  check "[failed cd] from main, $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$GRP")"
done
#     What runs only if the `cd` landed is judged only where it lands, so a
#     tree the command makes for itself is not judged on the branch it left.
#     The options every bash has, `--` and a trailing comment raise no doubt.
for c in 'git worktree add -q sub/w -b foo; cd sub/w && git commit -m x' \
         'git worktree add -q sub/w -b foo; cd sub/w && { true; git commit -m x; }' \
         'cd ./nonexist && echo "$(git commit -m x)"' \
         "cd -P $GRP_FEAT; git commit -m x" "cd -- $GRP_FEAT; git commit -m x" \
         "cd $GRP_FEAT # the feature tree
git commit -m x"; do
  check "[failed cd] from main, $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$GRP")"
done
#     From the feature worktree a failed `cd` leaves the commit on the feature
#     branch, which the hook allows.
for c in 'cd ./nonexist; git commit -m x' 'cd /nonexist; git commit -m x' \
         'mkdir n; cd n; git commit -m x'; do
  check "[failed cd] from feat, $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$GRP.feat")"
done
check "[failed cd] from feat, cd . extra; git commit -> allow" allow \
  "$(decision_for "$(bash_payload 'cd . extra; git commit -m x')" "$GRP.feat")"
#     The reading where the `cd` lands stays as well: each of these may commit
#     on `main`, and none may lose its ask to a guess that the `cd` failed.
for c in "cd $GRP_MAIN extra; git commit -m x" "cd $GRP_MAIN \$NOPE; git commit -m x" \
         "cd \"\$(pwd)/$GRP_MAIN\" \$NOPE; git commit -m x" \
         "cd \"\$(git rev-parse --show-toplevel)/$GRP_MAIN\" \$NOPE; git commit -m x" \
         "x=\${ cd $GRP_MAIN \$NOPE; }; git commit -m x" \
         "mkdir n; cd n; cd ../$GRP_MAIN && git commit -m x" \
         "mkdir $GRP_MAIN/n; true && x=\${ cd $GRP_MAIN/n; }; git commit -m x" \
         'git worktree add -q -f sub/w main && cd sub/w; git commit -m x' \
         'git worktree add -q -f sub/w main; cd sub/w || cd .; git commit -m x' \
         "git worktree add -q -f sub/w main; cd sub/w || { cd $GRP_FEAT; }; git commit -m x" \
         'git worktree add -q -f sub/w main; cd sub/w; true && cd .; git commit -m x' \
         "cd $GRP_MAIN; cd ./nonexist; git commit -m x"; do
  check "[failed cd] from feat, $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$GRP.feat")"
done
#     The second reading is taken only where the first stops nothing, so it
#     cannot withdraw a break-glass the first one honours.
check "[failed cd] from feat, cd . extra; the break-glass still lifts -> allow" allow \
  "$(decision_for "$(bash_payload 'cd . extra; BRANCH_GUARD_OVERRIDE=undo git restore file.txt')" "$GRP.feat")"
rm -rf "$GRP" "$GRP.feat"

# 31. A shell's `-c` body (Q297). `sh -c 'git commit -m x'` was never lexed, so
#     it got no decision on `main` where the bare commit asks. The body is now
#     judged from the directory the shell starts in, with its asks and denies
#     standing and its allows deferring, since the shell can change what the
#     classifier never reads. A `main` checkout and a feature worktree, so the
#     directory the body starts in, and any `cd` inside it, picks the branch.
SHC="$(mktemp -d "$REPO_ROOT/tmp/shc.XXXXXX")"
git -C "$SHC" init -q -b main
git -C "$SHC" config user.name "Test"
git -C "$SHC" config user.email "test@example.com"
printf 'hello\n' > "$SHC/file.txt"
git -C "$SHC" add file.txt
git -C "$SHC" commit -q -m init
git -C "$SHC" worktree add -q "$SHC.feat" -b claude/x
SHC_MAIN="../$(basename "$SHC")"
SHC_FEAT="../$(basename "$SHC.feat")"

check "[sh -c] control: git commit on main -> ask" ask \
  "$(decision_for "$(bash_payload 'git commit -m x')" "$SHC")"
for c in "sh -c 'git commit -m x'" "bash -c 'git commit -m x'" \
         "dash -c 'git commit -m x'" "/bin/sh -c 'git commit -m x'" \
         "bash -lc 'git commit -m x'" "bash -e -c 'git commit -m x'" \
         "bash -c -e 'git commit -m x'" "bash -o pipefail -c 'git commit -m x'" \
         "bash --norc -c 'git commit -m x'" "bash --rcfile x -c 'git commit -m x'" \
         "sh -c 'git commit -m x' argv0 a b" "sh -c -- 'git commit -m x'" \
         "sh -c \"sh -c 'git commit -m x'\"" "timeout 5 sh -c 'git commit -m x'" \
         "sh -c 'echo hi; git commit -m x'" "true && sh -c 'git commit -m x'" \
         "( sh -c 'git commit -m x' )" "sh -c 'git push --force origin main'"; do
  check "[sh -c] on main: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SHC")"
done
check "[sh -c][dontAsk] on main: sh -c 'git commit -m x' -> deny" deny \
  "$(decision_for "$(bash_mode "sh -c 'git commit -m x'" dontAsk)" "$SHC")"
check_text "[sh -c] the body's reason reaches the prompt" has "protected branch 'main'" \
  "$(reason_for "$(bash_payload "sh -c 'git commit -m x'")" "$SHC")"

#     The body's allow is not the command's: a commit on the feature branch,
#     and a read-only body, defer where the bare forms allow.
check "[sh -c] control: git commit on the feature branch -> allow" allow \
  "$(decision_for "$(bash_payload 'git commit -m x')" "$SHC.feat")"
for c in "sh -c 'git commit -m x'" "bash -c 'git status'" \
         "git status && sh -c 'git status'" "git status; sh -c ''"; do
  check "[sh -c] on the feature branch: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SHC.feat")"
done

#     The directory the body starts in: a wrapper's literal chdir is followed,
#     a `cd` inside the body moves later body segments, and a `cd` there does
#     not move the parent.
check "[sh -c] feature: env -C <main> sh -c commit -> ask" ask \
  "$(decision_for "$(bash_payload "env -C $SHC_MAIN sh -c 'git commit -m x'")" "$SHC.feat")"
check "[sh -c] main: env -C <feature> sh -c commit -> none" none \
  "$(decision_for "$(bash_payload "env -C $SHC_FEAT sh -c 'git commit -m x'")" "$SHC")"
check "[sh -c] feature: cd <main> && sh -c commit -> ask" ask \
  "$(decision_for "$(bash_payload "cd $SHC_MAIN && sh -c 'git commit -m x'")" "$SHC.feat")"
check "[sh -c] feature: sh -c 'cd <main> && commit' -> ask" ask \
  "$(decision_for "$(bash_payload "sh -c 'cd $SHC_MAIN && git commit -m x'")" "$SHC.feat")"
check "[sh -c] main: sh -c 'cd <feature> && commit' -> none" none \
  "$(decision_for "$(bash_payload "sh -c 'cd $SHC_FEAT && git commit -m x'")" "$SHC")"
check "[sh -c] main: sh -c 'cd <feature>'; git commit -> ask" ask \
  "$(decision_for "$(bash_payload "sh -c 'cd $SHC_FEAT'; git commit -m x")" "$SHC")"
#     A repository named only by the shell, or exported to it, is no branch the
#     hook can read, so the commit asks from the feature branch (Q331).
for c in "env -C \"\$X\" sh -c 'git commit -m x'" \
         "GIT_DIR=$SHC_MAIN/.git sh -c 'git commit -m x'" \
         "env GIT_DIR=$SHC_MAIN/.git sh -c 'git commit -m x'"; do
  check "[sh -c] feature: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SHC.feat")"
done

#     A body is read only where the shell runs one: an unlexable body, `-c` with
#     no string, a script operand and stdin all defer, and so does a body
#     nested past MAX_BODY_DEPTH. Four levels is the deepest still read.
for c in "sh -c" "sh -c 'git commit -m \"x'" "bash script.sh 'git commit -m x'" \
         "sh -s 'git commit -m x'"; do
  check "[sh -c] on main: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SHC")"
done
nest() { local b='git commit -m x' n; for ((n = 0; n < $1; n++)); do
  b="sh -c $(printf '%q' "$b")"; done; printf '%s' "$b"; }
check "[sh -c] on main: 4 nested bodies -> ask" ask \
  "$(decision_for "$(bash_payload "$(nest 4)")" "$SHC")"
check "[sh -c] on main: 5 nested bodies -> none" none \
  "$(decision_for "$(bash_payload "$(nest 5)")" "$SHC")"

#     The break-glass does not reach into a body: what it lifts is measured on
#     the command it prefixes, and a shell between the two is the gap. A dirty
#     worktree makes the reset a plain, liftable ask.
printf 'dirty\n' > "$SHC.feat/file.txt"
check "[sh -c][dontAsk] control: git reset --hard dirty on feature -> deny" deny \
  "$(decision_for "$(bash_mode 'git reset --hard' dontAsk)" "$SHC.feat")"
check "[sh -c][dontAsk] control: OVERRIDE git reset --hard dirty on feature -> allow" allow \
  "$(decision_for "$(bash_mode 'BRANCH_GUARD_OVERRIDE=r git reset --hard' dontAsk)" "$SHC.feat")"
check "[sh -c][dontAsk] OVERRIDE sh -c 'git reset --hard' dirty on feature -> deny" deny \
  "$(decision_for "$(bash_mode "BRANCH_GUARD_OVERRIDE=r sh -c 'git reset --hard'" dontAsk)" "$SHC.feat")"
rm -rf "$SHC" "$SHC.feat"

# 32. A command substitution's body (Q383, Q380). bash runs every one, and only
#     a bare `$( )` was judged, because the lexer split at its `(`: a quoted
#     one, a backtick and a funsub all deferred on `main`. Each body is now
#     judged like a `-c` body, keeping only its asks and denies, from the
#     directory in force where it sits.
SUB="$(mktemp -d "$REPO_ROOT/tmp/sub.XXXXXX")"
git -C "$SUB" init -q -b main
git -C "$SUB" config user.name "Test"
git -C "$SUB" config user.email "test@example.com"
printf 'hello\n' > "$SUB/file.txt"
git -C "$SUB" add file.txt
git -C "$SUB" commit -q -m init
git -C "$SUB" worktree add -q "$SUB.feat" -b claude/x
SUB_MAIN="../$(basename "$SUB")"
SUB_FEAT="../$(basename "$SUB.feat")"

for c in 'echo "$(git commit -m x)"' 'echo `git commit -m x`' \
         'echo "`git commit -m x`"' 'echo ${ git commit -m x; }' \
         'echo "${ git commit -m x; }"' 'echo "${| git commit -m x; }"' \
         'x="$(git commit -m x)"' 'echo "$(echo "`git commit -m x`")"' \
         "sh -c 'echo \"\$(git commit -m x)\"'" 'bash -c "echo \`git commit -m x\`"' \
         'echo "$(git push --force origin main)"'; do
  check "[subst] on main: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[subst] on the feature branch: a forced push to main in a body -> ask" ask \
  "$(decision_for "$(bash_payload 'echo "${ git push --force origin main; }"')" "$SUB.feat")"
check "[subst][dontAsk] on main: echo \"\$(git commit -m x)\" -> deny" deny \
  "$(decision_for "$(bash_mode 'echo "$(git commit -m x)"' dontAsk)" "$SUB")"
check_text "[subst] the body's reason reaches the prompt" has "protected branch 'main'" \
  "$(reason_for "$(bash_payload 'echo "$(git commit -m x)"')" "$SUB")"

#     A body grants nothing: its allow defers, and a funsub hides a command
#     from the auto-approve the way a `$( )` does.
check "[subst] control: git status on the feature branch -> allow" allow \
  "$(decision_for "$(bash_payload 'git status')" "$SUB.feat")"
for c in 'echo "$(git commit -m x)"' 'git status "$(git commit -m x)"' \
         'git status ${ touch PWNED; }' 'git status "${ touch PWNED; }"'; do
  check "[subst] on the feature branch: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done

#     The directory a body starts in is the one where it sits: a literal `cd`
#     ahead of it moves it, a `cd` inside it moves its own later segments, and
#     a `$( )` body's `cd` stays in its subshell.
check "[subst] feature: cd <main> && echo \"\$(commit)\" -> ask" ask \
  "$(decision_for "$(bash_payload "cd $SUB_MAIN && echo \"\$(git commit -m x)\"")" "$SUB.feat")"
check "[subst] main: cd <feature> && echo \"\$(commit)\" -> none" none \
  "$(decision_for "$(bash_payload "cd $SUB_FEAT && echo \"\$(git commit -m x)\"")" "$SUB")"
check "[subst] feature: echo \"\$(cd <main> && commit)\" -> ask" ask \
  "$(decision_for "$(bash_payload "echo \"\$(cd $SUB_MAIN && git commit -m x)\"")" "$SUB.feat")"
check "[subst] main: echo \"\$(cd <feature>)\"; echo \"\$(commit)\" -> ask" ask \
  "$(decision_for "$(bash_payload "echo \"\$(cd $SUB_FEAT)\"; echo \"\$(git commit -m x)\"")" "$SUB")"

#     A process substitution's body runs as surely (Q420), in a subshell, so
#     it is judged the same way. Quoted, bash leaves it literal text.
for c in 'cat <(git commit -m x)' 'diff <(git push --force origin main) x' \
         'tee >(git commit -m x) < f' 'echo x<(git commit -m x)' \
         'cat <(echo "$(git commit -m x)")'; do
  check "[procsub] on main: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'cat "<(git commit -m x)"' "cat '<(git commit -m x)'" 'cat <(git log -1)'; do
  check "[procsub] on main: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[procsub] on the feature branch: cat <(git commit -m x) -> none" none \
  "$(decision_for "$(bash_payload 'cat <(git commit -m x)')" "$SUB.feat")"
check "[procsub] feature: cat <(cd <main> && commit) -> ask" ask \
  "$(decision_for "$(bash_payload "cat <(cd $SUB_MAIN && git commit -m x)")" "$SUB.feat")"
check "[procsub] main: cat <(cd <feature>); echo \"\$(commit)\" -> ask" ask \
  "$(decision_for "$(bash_payload "cat <(cd $SUB_FEAT); echo \"\$(git commit -m x)\"")" "$SUB")"

#     The break-glass does not reach into a body, as it does not into `-c`.
printf 'dirty\n' > "$SUB.feat/file.txt"
check "[subst][dontAsk] OVERRIDE echo \"\$(git reset --hard)\" dirty on feature -> deny" deny \
  "$(decision_for "$(bash_mode 'BRANCH_GUARD_OVERRIDE=r echo "$(git reset --hard)"' dontAsk)" "$SUB.feat")"

#     A funsub runs in the current shell as its word expands (Q427), so a
#     literal `cd` in one moves its own segment and everything after it, the
#     way the same `cd` inside `{ }` does. Forked, in a pipeline stage or a
#     `$( )`, it moves nothing; one the body's own walk cannot follow, or whose
#     walk ends in either of two trees (Q435), leaves the branch unread.
check "[funsub] control: feature: { cd <main>; }; git commit -> ask" ask \
  "$(decision_for "$(bash_payload "{ cd $SUB_MAIN; }; git commit -m x")" "$SUB.feat")"
for c in "echo \${ cd $SUB_MAIN; }; git commit -m x" "echo \"\${ cd $SUB_MAIN; }\"; git commit -m x" \
         "echo \${| cd $SUB_MAIN; REPLY=1; }; git commit -m x" "x=\${ cd $SUB_MAIN; pwd; }; git commit -m x" \
         "git commit -m \"\${ cd $SUB_MAIN; }\"" "true && echo \${ cd $SUB_MAIN; }; git commit -m x" \
         "echo \${ cd $SUB_MAIN; }; echo \"\$(git commit -m x)\"" \
         "echo \"\${ cd $SUB_MAIN; } \$(git commit -m x)\"" 'echo ${ cd "$X"; }; git commit -m x' \
         "echo \${ true && cd $SUB_MAIN; }; git commit -m x" \
         "echo \${ true || cd $SUB_MAIN; }; git commit -m x"; do
  check "[funsub] feature: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done
for c in "echo \${ cd $SUB_MAIN; } | cat; git commit -m x" \
         "echo \"\$(git commit -m x) \${ cd $SUB_MAIN; }\"" \
         "echo \"\$(echo \${ cd $SUB_MAIN; })\"; git commit -m x" \
         "echo \`echo \${ cd $SUB_MAIN; }\`; git commit -m x" \
         "git commit -m \"a \\\${ cd $SUB_MAIN; }\"" "git commit -m 'a \${ cd $SUB_MAIN; }'" \
         'echo ${ cd .; }; git commit -m x'; do
  check "[funsub] feature: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done
check "[funsub] main: echo \${ cd <feature>; }; git commit -> none" none \
  "$(decision_for "$(bash_payload "echo \${ cd $SUB_FEAT; }; git commit -m x")" "$SUB")"
check "[funsub] main: echo \${ cd \"\$X\"; }; git commit -> ask" ask \
  "$(decision_for "$(bash_payload 'echo ${ cd "$X"; }; git commit -m x')" "$SUB")"
# A funsub inside a process substitution runs in that subshell.
for c in "cat <(echo \${ cd $SUB_FEAT; }); git commit -m x" "cat <(echo \"\${ cd $SUB_FEAT; }\"); git commit -m x" \
         "tee >(echo \${ cd $SUB_FEAT; }) < /dev/null; git commit -m x"; do
  check "[funsub] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[funsub] main: cat <(true) \${ cd <feature>; }; git commit -> none" none \
  "$(decision_for "$(bash_payload "cat <(true) \${ cd $SUB_FEAT; }; git commit -m x")" "$SUB")"

# 33. A backslash ending the command (Q349). bash 5.3.15 reads it as itself and
#     runs each of these; the lexer raised on it and the command deferred.
for c in 'git commit -m x \' 'git commit -m x\' 'git commit -m x # \' \
         'echo \\`git commit -m x\\`' 'echo `git commit -m x\\`' \
         'echo "`git commit -m x\\`"' 'bash -c "echo \\`git commit -m x\\`"' \
         'bash -c "echo \\\\\`git commit -m x\\\\\`"' \
         'bash -c "echo \\\\\\`git commit -m x\\\\\\`"'; do
  check "[trailing \\] on main: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     In a quote that never closes, bash rejects it too.
check "[trailing \\] on main: an unclosed quote ending in \\ -> none" none \
  "$(decision_for "$(bash_payload 'echo "git commit -m x \')" "$SUB")"

# 34. A script fed to a shell on stdin (Q378). bash runs each as it would a
#     `-c` body, and each deferred. The body is judged as a `-c` body is.
for c in "bash <<< 'git commit -m x'" 'sh <<< "git commit -m x"' \
         $'bash <<\'EOF\'\ngit commit -m x\nEOF\n' \
         $'bash <<EOF\necho a\ngit commit -m x\nEOF\n' \
         $'bash <<\'EOF\'\n# note\ngit commit -m x\nEOF\n' \
         $'bash <<E\necho "$(bash -c "git commit -m x")"\nE\n' \
         $'git commit -m x; bash <<E\necho $((1\nE\n' \
         $'x="$(bash <<E\ncat <<F\nhi\nF\nE\n)"; git commit -m x' \
         "echo 'git commit -m x' | bash" "printf '%s\n' 'git commit -m x' | sh -s" \
         "A=1 env B=2 bash -s -- a <<< 'git commit -m x'" \
         "x=\$(bash <<< 'git commit -m x')" "bash -c \"bash <<< 'git commit -m x'\"" \
         "bash <<< 'cd $SUB_MAIN && git commit -m x'"; do
  check "[sh stdin] on main: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[sh stdin] feature: cd <main> && bash <<< commit -> ask" ask \
  "$(decision_for "$(bash_payload "cd $SUB_MAIN && bash <<< 'git commit -m x'")" "$SUB.feat")"
check "[sh stdin] feature: bash <<< commit -> none" none \
  "$(decision_for "$(bash_payload "bash <<< 'git commit -m x'")" "$SUB.feat")"
#     Not run by a shell, or a pipe whose text the guard cannot see.
for c in "bash -n <<< 'git commit -m x'" "bash f.sh <<< 'git commit -m x'" \
         "bash -c true <<< 'git commit -m x'" "echo 'bash <<< git commit -m x'" \
         'cat f | bash'; do
  check "[sh stdin] on main: $c -> none" none \
    "$(decision_for "$(bash_payload "$c")" "$SUB")"
done

# 35. A comment is no part of the command (Q381). An apostrophe in one opened a
#     quote, so the lines up to the next apostrophe were hidden, or the lexer
#     raised and the command deferred. A `<<E` in one hid the lines after it.
for c in $'echo a # don\'t\nCD # don\'t\ngit commit -m x' $'# don\'t\nCD\ngit commit -m x' \
         $'# say "hi\nCD && git commit -m x\n# bye"' $'CD # `x\ngit commit -m x' \
         $'# see <<E\nCD; git commit -m x\nE' $'echo a # <<\'E\'\nCD; git commit -m x\nE' \
         $'echo `true` # `x` <<E\nCD; git commit -m x\nE' $'echo `true\n` # ` <<E\nCD; git commit -m x\nE' $'echo `true # <<E x`\nCD; git commit -m x\nE' $'cat <<\'E\'\nx\nE\n# <<F\nCD; git commit -m x\nF' \
         $'# don\'t\nCD\ncat <<\'E\'\nit\'s\nE\ngit commit -m x' \
         $'# don\'t\ncat <<E\n$(date)\nE\nCD; git commit -m x' \
         $'echo "$(true # don\'t\nCD; git commit -m x)"' $'bash -c "# don\'t\nCD\ngit commit -m x"' \
         $'for i in 1 # don\'t\ndo CD; git commit -m x; done # don\'t' \
         $'echo ${ # don\'t\nCD; }; git commit -m x' $'echo $\'a\\\'#\' # don\'t\nCD; cat <<\'E\'\nit\'s\nE\ngit commit -m x' \
         $'echo $((1<<2))\n# don\'t\nCD; git commit -m x'; do
  c="${c//CD/cd $SUB_MAIN}"
  check "[comment] feature: $c -> ask" ask \
    "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done
#     A backslash-newline joins the lines around it, before `git` or inside it.
for c in $'echo x; \\\ngit commit -m x' $'true && \\\ngit commit -m x' $'git \\\n  commit -m x' \
         $'gi\\\nt commit -m x' $'bash -c \'echo x; \\\ngit commit -m x\'' \
         $'bash -c "echo x; \\\ngit commit -m x"' $'echo a\\\n# b; git commit -m x'; do
  check "[continued] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[continued] feature: cd \\<newline> <main> && git commit -> ask" ask \
  "$(decision_for "$(bash_payload $'cd \\\n'"$SUB_MAIN && git commit -m x")" "$SUB.feat")"
#     What only looks like a comment stays, and so does a heredoc body the hook
#     keeps to judge the `$( )` in it, whose `#` lines bash expands as well.
for c in 'echo a#b; git commit -m x' 'echo $(true)#b; git commit -m x' 'echo \# b; git commit -m x' \
         'echo "a # b"; git commit -m x' "echo 'a # b'; git commit -m x" 'echo ${x:- #}; git commit -m x' \
         'echo \ #b; git commit -m x' '[[ a =~ (#x) ]]; git commit -m x' \
         $'cat <<E\n# $(git commit -m x)\nE' $'cat <<E # don\'t\n$(git commit -m x)\nE' \
         $'cat <<\'E\' # note\nx\nE\ngit commit -m x' "cd $SUB_FEAT \\#x; git commit -m x"; do
  check "[comment] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     The heredoc reader takes `strip_comments`' word for what is a comment.
#     Where it guessed, each `#` here hid the `<<E` after it, and the body's
#     apostrophe then paired with the last line's.
for c in 'echo `echo a #`' 'echo `true # it'"'"'s`' 'echo `echo a #`#b' '[[ a =~ (#x) ]] && cat' 'A[a #b]=x cat' 'echo @(a #b)' \
         $'echo `cat <<F\nit\'s\nF\n`; cat' $'echo ${x:-a\n#}' \
         $'echo $(true\n)#b' $'cat <(true\n)#b' $'echo $(case a in a) true\nesac\n)#b' \
         $'echo $(cat <<F\nit\'s\nF\n)#b' $'[[ a =~ b ||\n a =~ (#x) ]] && cat' $'A[a\n #b]=x cat' \
         $'echo ] $(true\n)#b' $'A[)\n#]=x cat' 'echo `echo "hi`' $'echo `true\n`#b' $'echo ]; A[\n#b]=x cat' \
         'echo `((`' 'echo `((` $((1))' 'echo ${x:-((}' 'A[((]=x cat' $'echo `echo $\'` \'x\'' \
         $'echo ${\\\n true; # it\'s\n}\ncat' $'echo `echo ${x`\n# it\'s\ncat'; do
  c+=$' <<E\ndon\'t\nE\ngit commit -m x\necho it\\\'s'
  check "[comment] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'echo ${x:-((}; cat' 'A[((]=x cat'; do
  c+=$' <<E # ))\ndon\'t\nE\ngit commit -m x\necho it\\\'s'
  check "[comment] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     Of an unquoted heredoc body only the substitutions run, so its quotes hide
#     nothing after it, with or without one in a comment to pair with.
for c in $'cat <<E\nit\'s $(date)\nE\ngit commit -m x' $'# don\'t\ncat <<E\nit\'s $(date)\nE\ngit commit -m x' \
         $'cat <<E\n$(date)\nE\n# don\'t\ngit commit -m x' $'cat <<E\nit\'s $(git commit -m x)\nE' \
         $'cat <<E\nit\'s `git commit -m x`\nE' $'cat <<-E <<\'F\'\n\tsay " $(date)\n\tE\nit\'s\nF\ngit commit -m x' \
         $'echo ${x:- #}; cat <<E # don\'t\nit\'s\nE\ngit commit -m x' \
         $'echo ${x:-$(cat <<E\nit\'s\nE\n)}\ngit commit -m x' $'echo ${ cat <<E\nit\'s\nE\n}\ngit commit -m x' \
         $'echo "$(cat <<\'E\'\nsay "\nE\n)"\ncat <<E\nit\'s\nE\ngit commit -m x' \
         $'echo \\ #b \'c\nd\'\ncat <<E\nit\'s\nE\ngit commit -m x' \
         $'echo $\'it\\\'s\'\ncat <<E\nit\'s\nE\ngit commit -m x' \
         $'echo $(true)#b \'c\nd\'\ncat <<E\nit\'s\nE\ngit commit -m x' \
         $'# don\'t\necho $[1<<2]\n# it\'s\ngit commit -m x' \
         $'cat <<E\n$((1+1)) it\'s\nE\ngit commit -m x' $'cat <<E\n# $(git commit -m x)'; do
  check "[heredoc] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in $'git log\ncat <<E\nit\'s $(date)\nE' $'git log\ncat <<E\n$((1+1))\nE' \
         $'git log\ncat <<E\ngit push origin main $(date)\nE' $'git log\ncat <<E\n\\$(git push origin main)\nE'; do
  check "[heredoc] feature: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done
#     And bash runs nothing in one.
for c in $'# $(git commit -m x)\nls' 'echo a # `git commit -m x`' 'ls # ; git push origin main' \
         "S=$SUB_FEAT # ((note"$'\ncd "$S"; git commit -m x' "cd $SUB_FEAT # the other"$'\ngit commit -m x' \
         $'echo a \\\n# b; git commit -m x' $'echo ${ # don\'t\ncd '"$SUB_FEAT"$'; }; git commit -m x' \
         $'git status # x \\\nrm -rf y'; do
  check "[comment] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'git status # $(x)' $'git status # don\'t\ngit log' $'git log \\\n  --oneline' \
         $'git push origin <<- main\nx\nmain'; do
  check "[comment] feature: $c -> allow" allow "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
done

# 36. A quoted or escaped operator is a word (Q485). `>`, `<<` and `<<<` took
#     the separator after them as a target, which hid the next command, and a
#     quoted `;` or `(` split or scoped what bash read as one argument.
for q in '">"' "'>'" '\>' '"<<"' '"<<<"' '"&>"'; do
  for sep in '; ' ' && ' $'\n'; do
    c="git log --grep $q${sep}git push --force origin main"
    check "[quoted op] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
  done
done
for c in 'echo ">" x; git commit -m x' 'bash <<< "<<<"; git commit -m x' 'bash -c ">"; git commit -m x' \
         'echo a > ">"; git commit -m x' $'echo ">\n"; git commit -m x' 'echo ";"; git commit -m x' \
         'find . -exec ls {} \; ; git commit -m x' 'echo $(echo ">"; git commit -m x)' 'cat <(echo ">"; git commit -m x)'; do
  check "[quoted op] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[quoted op] main: a cd between two quoted parens moves what follows -> none" none \
  "$(decision_for "$(bash_payload "echo \"(\"; cd $SUB_FEAT; echo \")\"; git commit -m x")" "$SUB")"
check "[quoted op] feature: a cd between two quoted parens moves what follows -> ask" ask \
  "$(decision_for "$(bash_payload "echo \"(\"; cd $SUB_MAIN; echo \")\"; git commit -m x")" "$SUB.feat")"
for c in 'echo ";" git commit -m x' $'echo "\n" git commit -m x' $'echo ";\n" git commit -m x'; do
  check "[quoted op] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'git log --grep ">"; git status' 'git log --grep "&&" git push origin main' \
         'git log --grep "<>"' $'git status; echo "\n\n"; git log'; do
  check "[quoted op] main: $c -> allow" allow "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'git log --grep ">" > f' 'git log ">"; touch x' 'git log <> f'; do
  check "[quoted op] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done

# 37. A funsub in an unquoted heredoc body runs (Q487), as a `$( )` there does.
for b in '${ CMD; }' '${| CMD; }' $'${\nCMD\n}' $'${\tCMD; }' '${y:-${ CMD; }}' "it's \${ CMD; }"; do
  c=$'cat <<E\n'"${b/CMD/git commit -m x}"$'\nE'
  check "[heredoc funsub] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
  c=$'git status <<E\n'"${b/CMD/touch x}"$'\nE'
  check "[heredoc funsub] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     bash joins a line ending in a backslash to the next before it expands.
for b in $'$\\\n(touch x)' $'$\\\n{ touch x; }' $'${\\\n touch x; }'; do
  c=$'git status <<E\n'"$b"$'\nE'
  check "[heredoc funsub] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
  c="${c/touch x/git commit -m x}"
  check "[heredoc funsub] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
c=$'cat <<E\n\\\\\n$(git commit -m x)\nE'
check "[heredoc funsub] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
for c in $'git status <<\'E\'\n${ touch x; }\nE' $'git status <<E\n${HOME} ${x:-a b}\nE'; do
  check "[heredoc funsub] main: $c -> allow" allow "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     Its `cd` moves the shell under a builtin and not under a program, so the
#     branch after it is unknown.
for prog in cat :; do
  c="$prog"$' <<E\n${ cd '"$SUB_MAIN"$'; }\nE\ngit commit -m x'
  check "[heredoc funsub] feature: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB.feat")"
  c="$prog"$' <<E\n${ cd '"$SUB_FEAT"$'; }\nE\ngit commit -m x'
  check "[heredoc funsub] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done

# 37b. A `$'…'` word that names no character Python can hold (Q477) failed the
#      hook, and the commit beside it got no decision.
check "[unencodable] main: git commit in escapes -> ask" ask \
  "$(decision_for "$(bash_payload "git \$'\\x{63}ommit' -m x")" "$SUB")"
for word in "$'/q477/a\\x41'" "$'/q477/a\\uD800'" "$'/q477/\\cß'" "$'/q477/a\\400'"; do
  check "[unencodable] main: git -C $word status; commit -> ask" ask \
    "$(decision_for "$(bash_payload "git -C $word status; git commit -m x")" "$SUB")"
done

# 38. A `<<` in a `${…}` is text (Q486), and one in a substitution there opens
#     a heredoc. Read as one, it hid every line up to its delimiter.
for c in 'git status ${x:-<<E}' 'echo ${x:-<<E}' 'echo ${x:1<<2}' 'echo ${x:-${y:-<<E}}' 'echo ${x:-$(true)<<E}' \
         $'cat <<F ${x:-<<E}\nit\'s\nF' $'cat <<F ${x:-\n}\nit\'s\nF' $'echo ${x:-$(cat <<E\nit\'s\nE\n)}' \
         $'echo ${x:-`cat <<E\nit\'s\nE\n`}' $'cat ${x:-<(cat <<E\nit\'s\nE\n)}' \
         $'cat ${x:-<(cat <<E\n )} "\nE\n)a}' \
         $'echo ${x:-$(echo ${y:-$(cat <<E\nit\'s\nE\n)})}' $'echo ${x:-$(echo ${y:-<<E}; cat <<F\nit\'s\nF\n)}'; do
  for tail in '' $'\nE}' $'\n2}'; do
    check "[brace <<] main: $c$tail -> ask" ask \
      "$(decision_for "$(bash_payload "$c"$'\ngit commit -m x'"$tail")" "$SUB")"
  done
done
for c in $'cat <<F ${x:-<<E}\ngit commit -m x\nF' $'cat ${x:-<(cat <<E\ngit commit -m x\nE\n)}'; do
  check "[brace <<] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     So is a `#`: read as text in a list there, a comment's quote hid the rest.
for c in $'echo ${x:-<(cat <<E # it\'s\nsay "\nE\n)}' $'echo ${x:-$(cat <<E # say "\nit\'s\nE\n)}' \
         $'cat <<\'F\' ${x:-$(true # it\'s\n)}\nit\'s\nF' $'cat <<F ${x:-<(true # say "\n)}\nsay "\nF'; do
  check "[brace #] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c"$'\ngit commit -m x')" "$SUB")"
done
for c in $'echo ${x:-<(cat <<E # it\'s\ngit commit -m x\nE\n)}' $'echo ${x:-$(true # git commit -m x\n)}' \
         $'cat <<\'F\' ${x:-$(true # it\'s\n)}\ngit commit -m x\nF' 'echo ${x:- # git commit -m x}'; do
  check "[brace #] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
#     Each `#` is read from the start of its own list. Read from the start of
#     the line this takes over a minute, not a second. The command goes to jq
#     on stdin: Windows refuses an argument this long.
printf -v c '${x:-<(cat <<E # b\na\nE\n)} %.0s' {1..2800}
SECONDS=0
check "[brace #] main: 70 KB of commented heredocs -> ask" ask \
  "$(decision_for "$(printf '%s' "echo $c"$'\ngit commit -m x' \
     | jq -Rsc '{tool_name: "Bash", tool_input: {command: .}}')" "$SUB")"
check "[brace #] and in time" yes "$( (( SECONDS < 25 )) && echo yes || echo "no, ${SECONDS}s")"

# 39. bash runs the lines before a quote that never closes (Q520), and an allow
#     would speak for the lines not read.
for c in $'git commit -m x\necho "' $'ls\ngit commit -m x\necho \'a\nb' \
         $'bash -c \'git commit -m x\necho "\'' $'echo `git commit -m x\necho "`' \
         $'git log "$(echo "it\'s")"\ngit commit -m x\necho \'a' \
         $'git log "$(echo "it\'s")"\ngit commit -m x\ngit log "$(echo "it\'s")"' \
         $'git commit -m x\necho "$(cat <<E\nsay "hi\nE\n"' \
         $'git commit -m x\necho "${x:-$(cat <<E\n"\nE\n)"' \
         $'git commit -m x\necho "${x:-it\'s}"\necho "$(cat <<\'E\'\nsay "hi\nE\n)"' \
         $'bash -c \'git commit -m x\necho "$(cat <<E\nsay "hi\nE\n"\''; do
  check "[open quote] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
for c in 'git commit -m x; echo "' $'{ git commit -m x\necho "' $'echo "\ngit commit -m x' \
         $'git status\necho "' $'git status\necho "$(cat <<E\nsay "hi\nE\n"' $'BRANCH_GUARD_OVERRIDE=why git restore f\necho "'; do
  check "[open quote] main: $c -> none" none "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
check "[open quote] main: git status and a second line -> allow" allow \
  "$(decision_for "$(bash_payload $'git status\necho "a"')" "$SUB")"
check_text "[open quote] the reason names it" has "quote that never closes" \
  "$(reason_for "$(bash_payload $'git commit -m x\necho "')" "$SUB")"
# bash runs the commit in each.
for c in $'git commit -m x; (( n = $(wc -l <<F\nit\'s\nF\n) ))' \
         $'(( n = $(wc -l <<F\nit\'s\nF\n) )); git commit -m x' \
         $'(( n = $(wc -l <<F\nit\'s\nF\n) ))\ngit commit -m x' \
         $'git commit -m x; n=$(( $(wc -l <<F\nit\'s\nF\n) ))' \
         $'git commit -m x; for ((i=$(wc -l <<F\nit\'s\nF\n);i<1;i++)); do :; done' \
         $'git commit -m x; (( n = $(ls # it\'s\n) ))'; do
  check "[open quote] main: $c -> ask" ask "$(decision_for "$(bash_payload "$c")" "$SUB")"
done
rm -rf "$SUB" "$SUB.feat"

# The friction report's own suite, run here so every caller of this harness
# covers it. It imports the hook rather than judging a command, so it needs an
# interpreter of its own; the probe is the launcher's, and for its reason.
TEST_PY=''
for candidate in python3 python; do
  if "$candidate" -c 'import sys; sys.exit(sys.version_info[0] != 3)' \
      >/dev/null 2>&1; then
    TEST_PY="$candidate"
    break
  fi
done
report_rc=0
"$TEST_PY" "$SCRIPT_DIR/test_friction_report.py" || report_rc=$?
check "friction report suite" 0 "$report_rc"

printf '\n%d passed, %d failed\n' "$pass" "$fail"

# A FLOOR, not an exact count. The suite used to assert its own size against a
# number written in CLAUDE.md, which had two problems. It raced: the size is a
# global property but every branch validated it against its own base, so two
# fixture-adding PRs that each bumped correctly left main wrong by the second
# one's delta -- which is exactly how main went red at 316-documented-as-310.
# And it never checked the property it was advertised as defending: a fixture
# invoking the interpreter directly would increment the count and pass.
#
# The floor keeps the one thing the count genuinely caught -- a suite that
# silently collapses, because setup failed or a section exited early -- while
# conflicting with nobody. Raise it when the suite grows a lot; nothing breaks
# if it lags.
CASE_FLOOR=430
counts_ok=1
if [[ $((pass + fail)) -lt "$CASE_FLOOR" ]]; then
  printf 'suite ran %d cases, under the floor of %d — did setup fail, or a section exit early?\n' \
    "$((pass + fail))" "$CASE_FLOOR" >&2
  counts_ok=0
fi

[[ "$fail" -eq 0 && "$counts_ok" -eq 1 ]]
