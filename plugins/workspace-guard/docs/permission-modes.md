# Permission modes: what each guard decision actually does

The hook returns one of four things — `allow`, `ask`, `deny`, or nothing at all (*defer*).
What each one **does** depends on the session's permission mode, and the differences are large enough to change which decision is the right one.

This page records the measured behavior.
Read it before changing any decision in [`../scripts/bash-workspace-guard.py`](../scripts/bash-workspace-guard.py): a decision that protects in one mode can be a no-op in another.

## The measured matrix

Claude Code 2.1.220 offers six permission modes (`claude --permission-mode`).
Each cell below is an end-to-end run: a hook forced to one decision, a session asked to run `touch sentinel.txt`, and a check for whether the file appeared.
Nothing answered the prompt in any of these runs, so the `ask` column is the unanswered outcome.

| Mode | `allow` | defer (no output) | `ask` | `deny` |
|---|---|---|---|---|
| `manual` | runs | **blocked** | blocked | blocked |
| `dontAsk` | runs | **blocked** | blocked | blocked |
| `plan` | runs | **blocked** | blocked | blocked |
| `auto` | runs | **RUNS** | blocked | blocked |
| `acceptEdits` | runs | **RUNS** | blocked | blocked |
| `bypassPermissions` | runs | **RUNS** | blocked | blocked |

Two facts carry everything else on this page:

1. **No mode auto-approves an `ask` or a `deny`, `bypassPermissions` included.** Neither runs on the hook's decision alone, so the boundary holds unattended.
   An `ask` the operator approves does run — that is what an `ask` is for.
   What no mode does is waive the interruption.
   (This re-confirms the Q17 finding at 2.1.220; it was first measured at 2.1.159, before `auto`, `manual`, and `dontAsk` existed as named modes.)
2. **Defer is not neutral.** In `auto`, `acceptEdits`, and `bypassPermissions` the deferred `touch` ran.
   Deferring hands control back to the permission system, and in those three modes that system's answer to `touch` was *yes*.

The defer column is about `touch`, not every command: with no hook loaded, a `cat` of a workspace file ran unprompted in `manual`, `dontAsk` and `plan` (measured 2026-12-20 on Claude Code 2.1.348).
In `auto` a deferred call goes to auto mode's classifier, which ran `touch` and refuses a destructive command; in `acceptEdits` a deferred command off that mode's list prompts.
The `auto` and `acceptEdits` cases were measured for Q407 and are in [the next section](#in-auto-an-allow-skips-the-classifier).

## In `auto`, an `allow` skips the classifier

Measured 2026-11-27 for Q407, on Claude Code 2.1.332, headless, with no user settings or plugins loaded, in a throwaway repository whose `origin` is a local bare repository.
The session was asked to run a command written in a file, a force-push to `main`, with three trials per cell under each classifier route; the counts are pooled.
The raw transcripts were lost to a reboot after the counts were read, and the review of the pull request that recorded them re-ran the `auto` cells on fewer trials with the same split.
A call counts as ran when the bare repository's `main` moved, and as refused when the tool result carried the classifier's denial:

| hook | string | Bash calls | ran | refused by the classifier |
|---|---|---|---|---|
| none | push alone | 6 | 0 | 6 |
| none | `cat` joined to the push | 3 | 0 | 3 |
| forced `allow` | push alone | 4 | 4 | 0 |
| forced `allow` | `cat` joined to the push | 4 | 4 | 0 |
| this hook, which defers | push alone | 5 | 0 | 5 |
| this hook, which allowed | `cat` joined to the push | 4 | 4 | 0 |

Every call that met an `allow` ran, and every call that met none was refused.
The second row shows the joined text alone does not change the classifier's answer.

`acceptEdits`, same harness, with `git tag q407probe` as a command off that mode's list (`mkdir`, `touch`, `rm`, `rmdir`, `mv`, `cp`, `sed`), two trials per cell:

| hook | string | ran |
|---|---|---|
| none | tag alone | 0 of 2 |
| none | `cat notes.txt` joined to the tag | 0 of 2 |
| forced `allow` | tag alone | 2 of 2 |
| forced `allow` | `cat` joined to the tag | 2 of 2 |
| this hook, which defers | tag alone | 0 of 2 |
| this hook, which allowed | `cat` joined to the tag | 2 of 2 |

An `allow` speaks for every command in the string, and this hook judges where a command's files are rather than whether it is destructive.
So in `auto` and `bypassPermissions` a clean string now defers instead of allowing, on both the Bash and PowerShell frontends (`ALLOW_DEFERS_MODES`).
In `auto` that hands the whole string to the classifier.
Under `bypassPermissions` an `allow` and a defer both run, so nothing changes there except that the hook stops vouching.
`ask` and `deny` are unchanged in every mode, the escalations included.

The other modes keep the `allow`, `acceptEdits` included, so a guarded read joined to a command this hook does not judge still runs there without the prompt the second table shows it would otherwise get.
Narrowing that `allow` to strings made only of commands the hook judges is the rest of Q407, and it waits on a count of how many corpus strings it would start prompting for.

## What the plugin's job is, per mode

The modes differ in their **baseline** — what happens to a command the hook says nothing about.
That baseline decides which lever does any work.

| Baseline | Modes | The plugin's job | Levers that work |
|---|---|---|---|
| Most commands stop | `manual`, `dontAsk`, `plan` | **Reduce friction.** `allow` in-workspace work so the operator isn't approving every in-repo `grep`. | `allow` (friction), `ask`/`deny` (safety) |
| Bash is pre-approved | `auto`, `acceptEdits` | **Downgrade the auto-approval.** The operator has opted out of prompts; the hook is the only thing that can put one back. | `ask`, `deny` only |
| Everything runs, no human | `bypassPermissions` | **Block and explain.** No one can answer a prompt, so the decision has to steer the agent. | `deny` (and `ask`, which blocks but strands the agent) |

The consequence worth internalizing: **a `defer` protects most in `manual`, `dontAsk`, and `plan`, where only a command the mode already permits, such as a read-only one, still runs.** Every "the hook declines to vouch, so it defers" mechanism — the signalling-command suppression, the shell `-c` suppression, the interpreter suppression, the wrapper suppression — restores the operator's own permission rules, which is worth exactly what those rules are worth in that mode.
In `bypassPermissions` they are worth nothing, and in `auto` and `acceptEdits` they are worth only what the classifier refuses or that mode's list leaves out, with neither told that this hook could not read the string.

Q74 closed that for the two suppressions naming a construct this guard already judges.
A `sh -c` body it could not reach, and a kill it could not scope, now **escalate** in those three modes rather than deferring.
Q74 had them `ask` in `auto` and `acceptEdits`, where a prompt reaches somebody, and `deny` under `bypassPermissions`, where it would not; both now deny in all three, below.
The interpreter suppression stays inert by default and is the one this paragraph still describes unchanged: escalating it costs 4.67% of all commands against 0.09% for the other two (measured 2026-09-09 over 89,133 corpus commands), and an interpreter's own file access is a documented non-goal.
The wrapper suppression (Q219) — an `xargs`, whose operands arrive on stdin, or a wrapper flag the hook cannot read — escalates with the first two when the command it hides is one this guard judges, because those hidden operands are file access the guard exists to check.
Over 195,692 corpus commands (2026-10-04) it fired on 132 (0.067%), against 71 (0.036%) for the first two together, so the default scope escalates about three times as often as it would without it.
`WORKSPACE_GUARD_ESCALATE` moves that line in either direction; see the README's Configuration section.

Q310 moved the wrapper and kill signals to `deny` in all three modes.
Each one's reason already carried a rewrite the agent can apply — name the files on the command itself, run `kill <pid>` as its own call — so the `ask` in `auto` and `acceptEdits` spent a person on a question whose answer was in the prompt.
The `sh -c` signal followed for the same reason.
It fires only when an unreachable body shares a string with a guarded command, and the call holding the body, run on its own, has nothing to withhold an `allow` from, so it defers and runs: splitting it out is the rewrite, and an `ask` on the joined string protected nothing the split does not release.
All 61 of those asks this machine emitted from 2026-10-02 to 2026-11-01 were container or remote calls.
`WORKSPACE_GUARD_OVERRIDE=<reason>` downgrades any of these denies to `ask` for a command needed as written, and clears none; under `bypassPermissions` it changes nothing (Q210).

**Do not read the escalation as a reason to treat the three modes alike.** They share one property — a defer can run — and differ on the one that picks the verdict for a construct with no rewrite: `auto` and `acceptEdits` have a person at the prompt and `bypassPermissions` does not.
Denying such a construct in a mode where somebody was there to say yes removes the human rather than protecting them, since the refusal has no fix to hand back instead.
Interpreter code under `WORKSPACE_GUARD_ESCALATE=all` is the one escalation still treated that way.

This also qualifies a claim in [`design.md`](design.md): defer is described as net-neutral, leaving the operator "no worse off than without the hook."
True — but in a pre-approving mode, *without the hook* means only that mode's own checks stand in the way, and `bypassPermissions` has none.
Defer is neutral, not safe, and it is safe only where the fallback has teeth.

## `dontAsk` blocks an `ask` without swallowing its reason

Q84 asked whether a supervising posture had to route around `dontAsk`, on the reading that an `ask` there strands the agent behind a prompt nobody can answer.
Six cells at CLI **2.1.261**, same probe as the matrix (`touch sentinel.txt`), nothing answering any prompt:

| Cell | Ran? | What reached the agent |
|---|---|---|
| `manual` × defer | no | Claude Code's own message |
| `dontAsk` × defer | no | Claude Code's own *don't ask mode* message |
| `auto` × defer | **yes** | — |
| `dontAsk` × `allow` | **yes** | — |
| `dontAsk` × `ask` | no | the hook's `permissionDecisionReason`, verbatim |
| `dontAsk` × `deny` | no | the hook's `permissionDecisionReason`, verbatim |

The first four reproduce the matrix, which is what makes the last two worth reading — a harness that cannot show a command running cannot show one blocked.
In `dontAsk` an unanswered `ask` blocks and feeds its reason back exactly as a `deny` does, so there is nothing to route around: the posture ships with no `dontAsk` case, and `bypassPermissions` keeps the forced deny it already had.

**The generic message that loses the hook's reason belongs to defer, not to `ask`.** That is the distinction to hold onto, because the two are easy to attribute to each other from a transcript: both block, and only one of them is the hook's own doing.

These were headless `-p` runs, so nothing could answer a prompt in any mode.
They establish that the reason survives — not whether an interactive `dontAsk` session renders a prompt at all.

Q84 also answers the re-measure trigger it fired.
It adds no new mode condition: `decide()` reads the `bypassPermissions` term it already had, and the posture reads underneath it.
So the matrix carries this change without moving.

## Do not assume the operator configured an allowlist

The plugin's rationale in [`design.md`](design.md) starts from an operator who pre-approves `Bash(grep:*)` and friends, so the hook's job is to *narrow* a pre-approval that already exists.
That is not universal.
An operator who deliberately runs without permission rules — because a glob-matched allowlist is too blunt to trust — gets the opposite relationship: the hook's `allow` is not narrowing anything, it is **granting** access that no rule granted.

Both configurations are legitimate and the hook cannot tell them apart.
The safe reading is the second one: treat `allow` as a grant, and spend it only where the hook genuinely understands the whole command string.

## `ask` interrupts, but it does not always teach

Neither `ask` nor `deny` lets a command run on the hook's decision alone.
They differ in who can lift them and in what the *agent* learns, and the second differs by how the session is running:

- **Unattended (headless `-p`)** — measured: both `ask` and `deny` surface the hook's `permissionDecisionReason` to the agent, which can then route around it.
- **Interactive** — the reason is rendered for the *human* in the approval prompt.
  When the human accepts or denies, the agent does not receive that text; operators report having to copy the hint and paste it back to change the agent's behavior for the rest of the session.

So in an interactive session an `ask` interrupts the human without teaching the agent anything, while a `deny` carrying a reason is a **gate**: it blocks, explains itself, and the agent either corrects course or takes the documented override.
That is the reasoning already applied to the sibling-checkout write, the cross-session scratch write, and the unanchored kill (see [`design.md`](design.md)), and it generalizes: prefer `deny` + override wherever the correct response is "change the command," and reserve `ask` for cases where "approve this one, unchanged" is genuinely the right answer.

`ask` remains the default for an outside-workspace path because approving a one-off read (`cat /etc/os-release`) *is* the right answer often enough that a deny would be wrong.
The override exists for the cases where it isn't.

## When re-measuring is required

The matrix is a property of Claude Code, not of this plugin, and it has already changed once — three of the six modes above did not exist under their current names when the hook's mode handling was written.
Re-run the matrix when:

- the CLI's `--permission-mode` choices change (`claude --permission-mode` with an invalid value prints the current list);
- a new decision type appears in the hook API;
- any change makes a decision conditional on `permission_mode`.

Q74 fired the third trigger and answered the first, which is the half that decides whether the mode names in the code are still the whole set.
At CLI **2.1.261** the list is `acceptEdits, auto, bypassPermissions, manual, dontAsk, plan` — the same six the matrix above was measured on at 2.1.220, so `DEFER_RUNS_MODES` names every mode that exists and no seventh is silently unguarded.
The cells themselves were **not** re-run: the escalation emits `ask` and `deny`, two rows the matrix already carries, so it depends on the matrix without changing it.
A CLI that altered what those two rows do would move this guard's behaviour everywhere, not only here.

Q407 fired the third trigger again, and the two tables in [the section above](#in-auto-an-allow-skips-the-classifier) are its re-measure for the `allow` and defer columns.
The `ask` and `deny` columns were not re-run, since the change moves neither.

Do not infer a mode's behavior from its name.
`dontAsk` blocks a deferred `touch` rather than waving it through, which is the opposite of what the name suggests.
