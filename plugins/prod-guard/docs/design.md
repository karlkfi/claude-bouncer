# Design

The "why" behind prod-guard.
The [`README.md`](../README.md) covers *what* the plugin does; this doc covers *why this approach* and *why not the alternatives*.
Read this before proposing a structural change to the parser, the per-tool tables, or the decision semantics.

## Problem

Claude Code's built-in permission system matches commands as string patterns.
`Bash(kubectl:*)` allows **every** invocation of kubectl.
Users who pre-approve the infrastructure CLIs they use all day — the standard remedy for prompt fatigue — end up implicitly pre-approving `kubectl --context prod delete ns payments` along with the hundreds of legitimate dev-cluster commands.

Two distinct failures hide behind that one permission rule:

1. **Prod blast-radius** — a mutating verb whose resolved target is production.
   String-pattern permissions cannot see the target; even a human reviewing the prompt can miss that the *ambient* context points at prod when no `--context` flag appears in the command text.
2. **Ambient-context clobbering** — with parallel sessions now the normal way to run Claude Code, the shared current-context/active-config files (`~/.kube/config`, `~/.config/gcloud`, `~/.docker/config.json`) are races waiting to happen.
   Session A writes `kubectl delete pod x` trusting the kind context; session B runs `gcloud container clusters get-credentials prod-cluster` a moment earlier; session A's delete lands on prod.
   Neither session did anything individually wrong.

The right granularity is **per resolved target**, not per command name.
That's what this plugin adds.

## Approach

A `PreToolUse` hook on `Bash` that:

1. Tokenizes the command with `shlex` (a real POSIX lexer, not a regex) and splits it into simple commands on every shell operator, recursing into `sh -c` bodies and `eval` arguments.
   Crude splitting is biased so that quoting mistakes can only *add* segments to inspect, never hide one.
2. For each simple command from a covered tool, classifies the **verb** against a per-tool read-only table — any verb not known to be read-only is treated as mutating.
3. Resolves the **effective target**: the explicit flag (`--context`, `--project`, `--profile`, `--subscription`, …) or pinning env assignment if present; otherwise the tool's ambient config file, read locally; otherwise UNKNOWN.
4. Classifies the target against configurable prod/nonprod regex lists (prod checked first) and applies the matrix:
   - PROD + mutating → **deny** (override downgrades to ask)
   - UNKNOWN explicit target + mutating → **ask** (fail closed)
   - no explicit target (ambient) + mutating → **deny** with a self-healing fix-it naming the pin flag (deny-with-reason, not ask; override downgrades to ask)
   - target-repointing switch command (`use-context`, `kubectx`, `gcloud config set`, `az account set`, `docker context use`) → **deny** regardless of the new target (override downgrades to ask); shared-state writers with no pin alternative (logins, credential writes, `kubens`) → **ask** (deny if a named target is prod)
   - everything else → **defer** (no output)

## Why these specific design choices

### Why `deny` for prod when the sibling guards default to `ask`

workspace-guard and branch-guard default to `ask` because their false positives are routine and their worst case is usually recoverable (a file read, a commit that can be reverted). prod-guard's worst case is a production outage or data loss — irreversible and organization-visible.
The asymmetry justifies the harder default: a false-positive deny costs one `PROD_GUARD_OVERRIDE=` prefix and one confirmation; a false-negative allow can cost an incident.
The override keeps intentional prod work possible in exactly one deliberate, auditable step — the reason travels in the command line itself.

### Why the session-scoped override is target-scoped and minted by approval

The per-command override re-litigates a decision the human already made: a sanctioned batch (an incident, a planned node-pool rebuild) states the same justification N times for N commands of one approved task.
A 2026-07 friction re-measurement ([issue #26](https://github.com/karlkfi/claude-prod-guard/issues/26)) showed a single mixed prod/dev cluster driving 20 of 37 prompts, every one an intentional, correctly-justified `PROD_GUARD_OVERRIDE` — pure re-confirmation cost, not misclassification.
`PROD_GUARD_SESSION_OVERRIDE=<reason>` keeps the first-command speed bump and removes only the repeats.

Each boundary of the grant is chosen for a reason:

- **Minted only by an executed command.** A PreToolUse hook cannot see whether its `ask` was approved or rejected, so recording a grant there would also grant a *rejected* prompt.
  The PostToolUse hook fires only if the command actually ran — running is the proof of approval.
  In `bypassPermissions` mode the first use is already escalated to a hard deny, so no unattended session can mint a grant.
- **Exact target, not session-wide.** Approving the dogfood cluster must not silently clear a later `--context prod-us`.
  A multi-locator command (gcloud project + zone) records all its locators together, and suppression requires *all* of a finding's targets to be granted.
- **The prefix stays required.** The reason travels in the command line itself (the same auditability argument as the per-command override), and a prod mutation that *doesn't* declare itself part of the sanctioned batch still denies.
- **Only explicit targets are grantable.** An ambient-resolved prod target is clobber-prone shared state — the thing threat model 2 exists for — and a shared-state switch clobbers every parallel session; both re-prompt every time.
  Unknown targets keep asking too: the durable fix is classification, not a grant.
- **Suppression is silence, never `allow`**, so normal permission settings and sibling guards still apply; and every grant-store failure fails toward *more* prompts (unreadable store → no grants; unwritable store → nothing recorded), preserving the fail-closed direction on the security decision.
- **8-hour TTL, no sliding refresh.** A resumed session days later reuses its session id; without a bound, a stale approval would silently reactivate.

### Why fail-closed on unknown targets

A denylist that silently allows whatever it doesn't recognize protects only orgs whose production is literally named "prod".
Real environments have GCP project ids, cluster names, and subscription GUIDs that no built-in pattern can anticipate.
Prompting on unknown+mutating makes the gap visible exactly when it matters, and the fix (add a pattern) is one config line.
The reverse default — allow on unknown — would make the guard decorative.

### Why config outranks the built-in heuristics

The built-in `prod` list is a *word-boundary heuristic*: it fires on any target containing `prod`/`prd`/`live` as a segment.
That heuristic is well-calibrated for infrastructure locators (cluster contexts, project ids), where the name reliably tracks blast radius — but it also fires on names that merely mention prod tooling and gate nothing, the canonical case being a **code repository** named after prod tooling.
`karlkfi/claude-prod-guard` matched the built-in prod pattern via its `-prod-` segment, so every mutating `gh` command against the guard's own repo (`gh pr create`, `gh issue create`) was denied ([issue #17](https://github.com/karlkfi/claude-prod-guard/issues/17)).

The fix is a **precedence lattice**: config `prod` › config `nonprod` › built-in `prod` › built-in `nonprod`.
A human-vetted config `nonprod` entry outranks the built-in prod *heuristic*, so `"nonprod": ["karlkfi/claude-prod-guard"]` clears the false positive for that slug and every future one — no per-command `PROD_GUARD_OVERRIDE`.
This does not weaken the boundary: config remains additive to the *set* of patterns (it can add a regex, never delete a built-in), fail-closed ordering is preserved *within* each provenance tier (prod checked before nonprod), and a config `prod` entry still beats everything — so clearing a heuristic can never mask a target an operator has explicitly vetted as production.
Narrowing the boundary stays an explicit, reviewable act (a committed `.claude/prod-guard.json` line), never a silent code default.
The alternative — scoping the name heuristic away from `gh` repo slugs — is narrower and leaves the unclearable-built-in problem latent for every other tool, so the general precedence fix was chosen.

### Why an unpinned mutation is denied, not prompted

A mutating command that names no explicit target (`kubectl delete pod x` with no `--context`, `terraform apply` with no `TF_WORKSPACE`) runs against whatever the shared ambient state — kubeconfig `current-context`, the active gcloud config, the default AWS profile — happens to point at when it *executes*, which a parallel session can repoint between the moment the command is written and the moment it runs.
Prompting on this (the earlier behavior) put a human in the loop on a target that is ambiguous by construction, and taught nothing: the next unpinned command prompts again.
Denying with a fix-it that names the resolved target and the flag to add is strictly better on both axes this guard cares about.
Security: the command cannot run until the target is explicit, closing the write-vs-run race instead of asking a human to reason about it.
Friction: the deny is *machine-actionable* — the agent re-runs with `--context <ctx>` pinned (which then classifies and, if non-prod, defers silently) in one round trip, rather than stalling on a permission prompt.
This is why the unpinned case is the one deny that is not about prod at all; the `PROD_GUARD_OVERRIDE` downgrade still applies, so a genuinely un-pinnable command remains runnable in one deliberate, auditable step.
It also machine-generates the target line the downstream convention used to hand-write: the resolved context/project/namespace travels in the decision reason, so the human who does see a prompt (an unknown explicit target, or an overridden deny) always sees where the mutation lands, with no risk of an agent-authored echo that doesn't match the real flags.

A kubeconfig the command itself names counts as a pin (Q168): `--kubeconfig <path>`, or a `KUBECONFIG` it exports or sets as a prefix.
The argument above is against state a parallel session shares, and a file named by path in the command is shared with no session that does not also name it — for a private per-worktree kubeconfig, one worktree — so its `current-context` is as stable as a `--context` value.
It counts only where the guard is certain which file runs: every path absolute and fully expanded, and neither `~/.kube/config` nor the session's own `$KUBECONFIG`, which are the ambient state themselves.
Anything else falls back to the unpinned deny.
The cost accepted: the named file is still one a tool like `kind` rewrites, and the guard now defers on what it says.

The switch commands that *do the repointing* — `kubectl config use-context` (and its alias `kubectl config set current-context`), `kubectx`, `gcloud config set`/`unset` and `gcloud config configurations activate`, `az account set`, `docker context use` — are denied outright, for the same reasons the unpinned mutation is: the repoint clobbers the ambient target of *every* parallel session regardless of what it switches to (a switch to a harmless kind context still redirects another session's unpinned command), and the deny is machine-actionable — each of these tools has a per-command pin flag (`--context`, `--project`, `--subscription`) that makes the switch unnecessary, and the deny names it.
Asking (the earlier behavior) taught nothing and put a human in the loop on a question — "is repointing shared state OK?" — whose answer under the parallel-session threat model is always "pin instead".
`PROD_GUARD_OVERRIDE` downgrades to a confirm for the rare genuinely-intended switch (e.g. a human asking to set up their default environment).

The remaining carve-outs are deliberate.
Shared-state writers with **no per-command pin alternative** — credential logins (`gcloud auth`, `oc login`, `az login`, `terraform login`) and config-file editors (`aws configure`, non-repointing `kubectl config` edits) — stay an `ask` (a deny when a named target classifies prod): there is no flag to steer the agent to, so a deny would just be an override tax on operations that are sometimes the only way to proceed.
Default-namespace switches (`kubens`, `oc project`) also stay an `ask`: `-n` is the per-command pin, but the clobber blast radius is a namespace *within* a cluster the guard has already vetted per command — a question a human can reasonably answer, unlike a cluster-level repoint.
The switch-deny is also scoped to the *machine-global* active-target switches; selections whose blast radius is a directory or a single tool's own config (`terraform workspace select`, `pulumi stack select`, `argocd context`) still confirm rather than block.
An *explicit* target that classifies UNKNOWN stays an `ask` too: it is pinned (not clobber-prone), just unclassified — the fail-closed confirm, not the unpinned deny.
And a tool whose "ambient" is cwd/file-scoped rather than clobber-prone shared state — docker's local daemon, ansible's `ansible.cfg` inventory — keeps deferring on a non-prod ambient target, exactly as before; only its genuinely *unresolved* ambient path (which is where `deny_ambient` fires) joins the unpinned deny.

### Why kube-contexts also classify by their cluster's server URL

Classifying a kube-context purely by name misses the most dangerous case: a production cluster reached through an innocuous context name (`blue-2`, `cluster-7`).
The kubeconfig already records the mapping — context → cluster → `server:` URL — so the guard resolves it locally (the same regex-over-YAML trade as reading `current-context:`) and classifies the server URL alongside the name.
The verdict is the worst of the two on the prod > nonprod > unknown lattice, so this is purely additive: a prod server upgrades an unknown or nonprod-looking name to a deny, and an unresolvable server (flow-style YAML, a context defined in a kubeconfig outside `$KUBECONFIG`, a parse miss) simply falls back to name-only — it can never downgrade a name that already classifies prod.
Server resolution is deliberately scoped to the kubeconfig tools (`kubectl`/`oc`/`flux`/`helm` and the `kubectx` / `use-context` switches); other tools' targets (project ids, subscriptions, profiles) have no comparable cheap local URL to resolve.

### Why terraform also classifies the backend state location

The same weak-proxy problem applies to terraform: the selected workspace (`default`, `main`, a `TF_WORKSPACE` value) is a poor stand-in for what an `apply`/`destroy` actually rewrites — a single S3/GCS bucket or Terraform Cloud organization commonly holds many workspaces, prod among them.
`terraform init` records the resolved backend in `.terraform/terraform.tfstate`, so the guard reads that JSON and classifies the state-location fields (bucket + key, GCS prefix, TFC org/workspace/tags) alongside the workspace name.
This is deliberately one-directional — a prod backend only *escalates* the decision to a prod deny; a nonprod or unresolvable backend never silences the underlying decision (an explicit non-prod workspace still defers; an unpinned one still denies with the pin-required reason) — which keeps it purely additive like the kube-server case.
Credentials are never fed into a user-visible message: known backend types echo only the location, and the catch-all for unknown/future backend types classifies every config string but reports just the backend type.
A missing file, a `local` backend, or an un-`init`ed directory resolves nothing and leaves the workspace-only behavior unchanged.

The AWS `[default]` profile gets the same treatment on the ambient path.
A mutating `aws` command with no `--profile`/`AWS_PROFILE` runs against `[default]`, whose `~/.aws/config` entry records where it reaches — an `sso_start_url`, an assumed `role_arn`, an `sso_session` name (followed into its `[sso-session]` block).
The guard classifies those: a prod default profile denies with the prod reason, while a nonprod/unknown/unresolvable one is denied as an unpinned mutation (pin `--profile`), now naming what resolved so the reason still shows where it would land.
Only well-known location fields are echoed; any other key's value (a `credential_process` command) is classify-only, and `~/.aws/credentials` — which holds the secret keys — is never read.
Like the terraform backend this is one-directional: the resolution can only escalate the unpinned deny to a prod deny, never silence it.
An explicit `--profile NAME`/`AWS_PROFILE` gets the same resolution when its *name* classifies unknown: the guard reads the profile's `[profile NAME]` section (the AWS convention for non-default profiles) and denies if the resolved account is prod, so a prod profile behind an innocuous name (`admin`, `ops`) still blocks.
That resolution is scoped to the unknown-name case — a name the user spelled `dev` classifies nonprod and defers even if it references an org-wide prod-looking `sso_start_url`, since the explicit name is a stronger signal than a possibly-shared SSO portal URL.
`eksctl` reaches AWS through the same default-profile chain.

### Why pulumi and ansible each have their own target model

Coverage isn't one shape — each tool's "target" is whatever it actually acts against.
For **pulumi** that's the *stack* (`--stack`/`-s`, else the per-project selected stack); the explicit flag is classified, and the ambient selected stack is read from `~/.pulumi/workspaces/` (whose per-project file is keyed by the sha1 of the project path) so an unpinned mutation against a prod selection denies with the prod reason, while a nonprod/unresolved selection is denied as an unpinned mutation (pin `--stack`) — the selection is clobber-prone shared state, so it never defers.
`pulumi stack select <prod>` is still denied, so the moment a prod stack is chosen is caught.
For **ansible** the target is the *inventory* (`-i`, else `ANSIBLE_INVENTORY`/`ansible.cfg`); the inventory is authoritative, and the host pattern / `--limit` can only *escalate* to a deny — never force a prompt on an unknown word (`webservers`) when the inventory itself resolves nonprod.
Running a playbook is inherently mutating, so `ansible-playbook` has no read-only verb split; only the never-connecting flags (`--syntax-check`, `--list-*`) and ad-hoc read-only modules (`ping`/`setup`/`debug`) defer.
Both fit the existing `EVALUATORS` model with no parser change — a new tool is a new evaluator plus a read-only allowlist.

### Why the guard never emits `allow`

An `allow` from one hook can ride past both the user's permission settings and the *other* guard hooks (composition order between hooks is not a documented contract). prod-guard's job is to add a boundary, not to reduce prompts, so its only outputs are `deny`, `ask`, and silence.
This also means installing it can never weaken any other guard.

### Why every reason opens with the plugin's own name

Claude Code names the plugin in neither the permission prompt a human answers nor the error text handed back to the agent.
Debugging a decision therefore starts by working out *which* guard produced it — and with several installed, nothing but the reason's own wording answers that.
This is true of an `ask` and a `deny` alike, so every reason leads with `prod-guard: `, which the sibling guards parse as `^(?:Error:\s*)?([a-z0-9-]+-guard):\s` (the regex as foreground-guard 0.5.1 ships it; PR #32 has since alternated a short allowlist of sibling names that do not end in `-guard` into the same pattern, rather than widening the shape).

The two verdicts arrive at that requirement from opposite directions, which is why the rule covers both rather than only the louder one:

- A `deny` is recorded nowhere in the decision stream.
  The command never runs, so no attachment carries a verdict, and the error text handed back to the agent is the only trace that it happened — anywhere, in band or out.
- An `ask` *is* in the decision stream: it produces a `hook_success` attachment carrying `hookName` and the hook `command`, which names the guard script.
  But that record is read offline, from the transcript on disk.
  The prompt the human is actually answering names no plugin, so at the moment the decision is made an `ask` is exactly as unattributed as a `deny`.

The colon is part of the key, not punctuation: a guard that words its opener differently is not merely harder to read, it is uncountable in a cross-guard friction report and silently under-reports its own friction.
It matters most under `bypassPermissions`, where an unanswerable `ask` is re-emitted as a `deny` (see *Why the guard never emits `allow`*) — the mode with the most denies and the least context around them.
`ReasonAttributionTests` in `tests/test_prod_guard.py` holds the invariant over every path that can emit a decision, including a source scan that fails if a sixth reason helper is added without coverage.

### Why ambient state is read from local files, not from the tools

`kubectl config current-context` or `gcloud config list` would give the same answers, but shelling out to the tools is slow (100ms–1s per invocation, per Bash command, forever), can trigger plugin/auth machinery, and in some CLIs can touch the network.
The hook must run in single-digit milliseconds on every Bash call.
Reading `current-context:` out of a YAML file with a regex is not full YAML parsing — it's the same trade the tools' own shell-prompt integrations (kube-ps1 and friends) make, and a wrong read fails toward a prompt, not an allow.

### Why unknown verbs are treated as mutating

The verb tables are allowlists of *known read-only* verbs, not catalogs of destructive ones.
Cataloging destruction is unwinnable — every CLI release adds verbs, and missing one is exactly the false negative this guard exists to prevent.
Missing a read-only verb costs one spurious prompt and a one-line table fix.

### Why shell variables in resolved targets are expanded

The target of a mutating command is frequently pinned through a shell variable — `CTX=<ctx>; kubectl --context $CTX …`, or a chain that assembles it (`P=…; Z=…; CTX=gke_${P}_${Z}_…; kubectl --context $CTX …`).
Because `shlex` tokenizes without expanding, the value the guard originally classified was the literal string `$CTX`, which matches no pattern and prompts (UNKNOWN + mutating → `ask`).
That was the single largest source of prompt fatigue in practice — and worse, a *silent security hole*: a production context pinned through a variable slid from `deny` down to `ask`, because the guard never saw the prod name.
Expanding the variable fixes both directions at once — it silences the nonprod case and restores the prod `deny` — so it is strictly an improvement, not a security/convenience trade.

The expansion is safe because it can only ever make classification *more specific*, never silently allow.
It is bounded to the two directions that are unambiguous:

- **Only references that give a name's whole value are expanded:** `$NAME`, `${NAME}`, and `${NAME:-default}` with the operators like it. A default is no guess: bash uses it where the name is unset or empty and nowhere else, so the guard judges the value, and the default too wherever bash might reach it. It also judges the whole command with each operator left as text, and either reading may object. Reading the value alone was tried and lost denies: `sudo`, `exec -c`, a bare `local`, a copied name and an escaped `\${C:-x}` each hold a value the guard has wrong, and a list of such cases was never complete.
  A name the guard lost track of, after `read C` or `source`, is not one it never saw: the first keeps an unknown value beside its default and prompts, and the second reads as its default.
  The words of a call or a `for` are values it can state, but the text stays beside them, so a deny the text earned stands.
  The exception is a copy: `D=${1:-x}` was text that might be empty, and is a known value once `$1` is (Q510).
  `"$@"` is read as the words of the call, `"$1"` and on (Q535).
  One the guard cannot read is no reason to ask: `run "$TOOL" x` is as unknown as `$TOOL x`, which gets no verdict either.
  A word bash may drop, split or expand as a pattern makes the place of every later argument unknown, so `f *.yaml kind-b` prompts where `f` reads `${2:-kind-ci}`. The price is a false deny on `C=kind-ci; kubectl --context ${C:-<prod>} …`.
  Command substitution `$(…)`, arithmetic `$((…))`, and the other `${…}` operators (`${V%x}`, `${#V}`, `${!V}`, …) are left literal, so a target the guard can't evaluate with certainty falls back to the existing prompt/deny rather than a guessed value.
  The words in a `$(…)` are what a command reads and not what it prints, so a built-in non-production word there says nothing: the `dev` in `$(cat .ctx 2>/dev/null)` once cleared any target.
  A production word there still denies, since that errs the safe way, and a config pattern still sees the whole text, since a person wrote it.
  Under-expanding is always the safe direction: an unresolved target stays UNKNOWN (or, unpinned, denies).
- **An undefined variable is left literal, never blanked.** `$NOPE` stays `$NOPE` and classifies UNKNOWN → prompt, rather than expanding to empty and possibly changing the decision.
  This mirrors the fail-closed rule everywhere else: the guard never resolves ambiguity in favor of allowing a mutation.

The one subtlety is scope.
A bare `P=x` (or same-shell) assignment is a shell variable, not exported; a child process — the body of `bash -c '…'` — sees only *exported* variables.
The guard tracks the export attribute, since bash exports a name rather than a value (Q387): once `export P`, `declare -x P` or `set -a` has given `P` the attribute, every later `P=x` reaches a child too, until `export -n`, `declare +x` or `unset` takes it away; `set +a` only stops later assignments gaining it.
Under `set -a` a `declare +x P=x` exports anyway, since the assignment comes after the `+x`, while `export -n P=x` does not.
`declare`, `typeset`, `readonly` and `local` without `-x` export nothing on their own.
`eval` starts no child: its body expands against the same shell (Q151), and what the body assigns or exports persists for the segments after it (Q165).
The guard carries that back only when nothing in the command could have run the `eval` outside the invoking shell — no parenthesis, backtick, `<`, or lone `|` or `&` anywhere in it.
Otherwise the variable stays unresolved and the target asks.
So the guard tracks two scopes: same-shell expansion resolves the full set (bare + exported), while a nested `sh -c` body is expanded only against what the invoking segment exports.
Getting this wrong in the lenient direction would be a real false negative — a bare var leaking into a child body could turn a genuinely-unpinned mutation into a false defer — which is exactly the failure mode this guard exists to prevent, so the nested body deliberately under-expands.
Inline `A=x cmd` assignments *are* exported to that command's own children (bash semantics), so `CTX=x bash -c '… $CTX …'` still resolves, while `CTX=x; bash -c '… $CTX …'` does not.

An inline prefix does not reach its own command's words, though. bash expands those first and applies `A=x` after, so `CTX=kind-dev kubectl --context $CTX` hands kubectl the shell's `CTX` (empty when unset, which is the current context) and `CTX=x bash -c "… $CTX …"` builds its body the same way (Q321).
The guard judges such a command twice, under the prefix's value and under the shell's, and keeps every finding.
The shell's reading is the one bash runs, so it is what catches `CTX=<prod>; CTX=kind-dev kubectl --context $CTX`. The prefix's reading is kept because a production name written in the prefix is denied today, and judging only the bash reading would downgrade that to a prompt. Its cost is a deny for `CTX=kind-dev; CTX=<prod> kubectl --context $CTX`, which runs against `kind-dev`.

An `env` or `sudo` operand is the same case one step removed: `env CTX=x bash -c "… $CTX …"` builds its body before env runs, so a live `$CTX` there is the shell's and never the operand's.
A `$CTX` the shell leaves as text, as in `\$CTX` or a variable whose value is `$CTX`, does reach the child, which expands it to the operand.
The guard cannot always tell the two apart, so it judges the operand's value beside an unknown one: a production operand denies, and any other prompts (Q388).

### Why a quoted heredoc body is the one place segments are removed

Everywhere else the splitter errs toward *more* segments to inspect: a crude split costs a spurious prompt, a missed one costs an outage.
Quoted heredocs are the single exception, and only because the shell's own rule is unambiguous — a delimiter carrying any quoting (`<<'EOF'`, `<<"EOF"`, `<<\EOF`) makes the body literal text on the command's stdin, with no expansion and no execution of any kind.
(Where that command is a shell, the text is its script, and `shell_stdin_as_c` has made it a `-c` string before any body is removed.)
There is no shell behavior for the guard to miss, so scanning the body can only produce false positives.

Those false positives were not hypothetical: prose about infrastructure work quotes infrastructure commands.
Because the tokenizer rewrites newlines and backticks to `;`, every line of a heredoc body became its own simple command, so a Conventional-Commit message describing a `helm upgrade` procedure — or a `python3 - <<'PY'` script whose *string literals* mention `kubectl apply` — was denied.
The workaround was to write the message to a file first, turning every such commit into two steps.

The skip is deliberately narrow, because it is the one lever that could hide a real command:

- **Only a quoted delimiter strips anything.** Unquoted `<<EOF` does expand, including `$(…)`, so its body keeps its current treatment. This also means the shapes that merely *look* like heredocs — `<<<` here-strings, `$((1<<2))` shifts — can never trigger a strip, since none of them carries a quoted delimiter.
- **Only `<<` outside quotes opens one.** The line is scanned with quote tracking, so a `<<'EOF'` appearing inside a quoted string is text, not a redirection.
- **The closing delimiter must actually appear.** An unterminated heredoc means the parse is not understood, so nothing is stripped and the text stays under inspection — the fail-open-toward-more-segments default.
- **A body is never scanned for further openers**, matching the shell, so nested-looking text inside a body cannot chain a strip.

### Why defer, not allow, for everything else

Same reasoning as the siblings: commands it cannot parse, uncovered tools, and read-only verbs hand control back to the normal permission flow — the user is no worse off than without the hook.
Fail-open applies to *infrastructure* failures only: hook input that is not JSON, a config file that is missing or damaged, a hook that cannot start.
The *security* decision is where the guard fails closed.

### Why a failure while judging is a deny

Claude Code runs a command its hooks say nothing about, so an error in the guard used to be an approval.
One stray `( )` was enough to let a production delete through (Q541).

- **Deny, not ask.** The agent can fix this by splitting or simplifying the command, and a person at a prompt knows no more about the failure than the agent does.
  The override still gives that person the last word.
- **Only when the text names a covered tool.** The search needs no parsing, and it is what keeps a bug here from stopping `ls`.
  A tool name built at run time is missed, and stays silent as before.
  Of 341,237 past commands, one made the guard fail, and it named no covered tool.
- **The override counts only at the start of the text.** What failed may be the lexer, so it cannot say whether a later `PROD_GUARD_OVERRIDE=` is an assignment or a word in a commit message.
  A wrong match would give a prompt and never an allow.
- **A damaged config file is not a failure to judge.** No rewrite of the command would help, so what is wrong in the file is skipped and the rest is read.
- **Running out of time in the second reading still asks.** The first reading has no time limit of its own.
  One that outlasts the hook's 60 seconds ends with no verdict.

### Why `gh` and `ssh` get denylist-only treatment

gh's implied target — the cwd repo's `origin` remote — is pinned by the worktree, not shared clobber-prone state, so threat model 2 doesn't apply.
And `gh pr create`/`gh pr merge` are the bread and butter of every Claude Code session; prompting on each would train users to disable the guard.
So gh only participates in threat model 1: a mutating gh command whose resolved repo matches a prod pattern is denied.

### Why `gh` mutating verbs are tiered

A flat "every mutating gh verb denies on a prod repo" list conflates two very different actions: `gh repo delete` (unrecoverable) and `gh issue create` (files a note).
Prod-guard exists to prevent unrecoverable or deploy-adjacent damage, and collaboration metadata — `issue`/`pr` create/edit/comment/review/close/reopen/ready, label operations, `gist create` — has no path to an outage: it never touches code, CI, releases, or infrastructure, and it's reversible (close, edit, reopen).
The guard's usual bias, "over-matching prod costs a prompt, under-matching costs an outage," doesn't hold here — under-matching a `gh issue create` costs nothing, so the deny buys no safety, only friction (filing a bug report *about* a prod-named repo shouldn't require an override).
So the mutating verbs split into two tiers: a collaboration tier that defers even against a prod repo, and a strict tier (`pr merge`, `repo delete`/`edit`, `release`, `secret`/`variable` writes, `workflow`/`run`, `api` writes, and anything unrecognized) that keeps the prod deny.

The split is structured as an **allowlist**, exactly like the read-only verb tables: only the collaboration `(resource, verb)` pairs listed in `GH_COLLAB_VERBS` are downgraded; every other mutating verb — including any gh grows in the future — stays strict. gh's grammar puts the verb deterministically at the second operand (`gh <resource> <verb>`), so an unknown pair falls through to the strict tier, the secure default.
This is a deliberate loosening, so it ships behind a secure-by-default guarantee: it only ever removes a *deny that bought no safety*, never one guarding real blast radius.

The one place tiering could be wrong is the issue-ops shop that wires a `/deploy` comment to a workflow dispatch — there "issues are inert" is false.
But that wiring is opt-in, repo-specific, and permission-gated on GitHub's side, so the right shape is defer-by-default plus an opt-in strict knob (`"gh_strict": true` / `PROD_GUARD_GH_STRICT=1`), not deny-for-everyone.
Like every other config, the knob is strengthening-only — any source turns it on, none turns it off — so it can't be used to *loosen* the boundary.
(The adjacent worry, "the agent posts unwanted public content," is real but not this guard's job: the agent harness already gates publishing on explicit user approval, and duplicating that gate in an infra guard would double-charge the same prompt.)

`ssh` has the same shape: its destination host is spelled out on the command line (`ssh user@host`, or a `-J` jump host), not read from clobberable ambient state, so only threat model 1 applies.
Prompting on every `ssh dev-box` — the vast majority of which target unremarkable hosts that match no pattern — would be the same disable-the-guard noise, so an unknown host defers rather than asking.
Unlike the other tools ssh has no read-only/mutating verb split to lean on: the "verb" is an arbitrary remote command the hook can't see, and an interactive shell has no verb at all.
Since a prod shell *is* the blast radius, every ssh into a prod-classified host is treated as mutating and denied.
This is purely additive coverage — ssh was previously uncovered (always deferred), so denylist-only only ever adds a deny, never removes a prompt.

## Alternatives considered and rejected

- **A wrapper script per tool** (`bin/kubectl` shims on PATH).
  Protects shells too, but requires PATH discipline everywhere, breaks tool auto-update expectations, and doesn't see the assembled command line (a shim can't know it's the third segment of a `&&` chain).
  The hook sees exactly what will run.
- **OPA/Conftest-style policy engine.** Overkill: a dependency-heavy runtime for what is a string-classification problem, and it would still need this plugin's parsing to produce input.
  Stdlib-only Python keeps installation to "have python3".
- **Admission control on the cluster** (ValidatingWebhooks, constrained RBAC).
  The right *server-side* defense, and orgs should have it — but it protects one cluster, requires cluster-admin to deploy, and does nothing for gcloud/aws/az/terraform/docker.
  The hook is the client-side, cross-tool complement, installable by the person running Claude.
- **Blocking parallel sessions from sharing configs** (per-session `KUBECONFIG`).
  Solves threat model 2 elegantly where you control the launcher, but it's an environment-management discipline this plugin can't impose; the deny-with-pin-hint enforces the equivalent habit per command.
- **Denying a command word the guard cannot read, or judging the word after it.** Considered for all five guards in this repository, for commands such as `$(echo kubectl) delete ns x`, `"$(command -v bash)" run.sh` and `$X run.sh`. Neither is built, so a command whose name the guard cannot read gets no verdict and falls to the user's permission settings. The same holds in a `bash -c` body that opens with a word the child expands to nothing: `bash -c "$(echo '$X') kubectl --context=<prod> delete pod x"` defers, and so do the backtick and `${X+\$X}` spellings.
  - *What was read:* every Bash call in one machine's session transcripts from 2026-07-26 to 2026-12-20, 320,031 calls, including those a hook refused.
    Other machines and deleted transcripts are not in it.
  - *Denying* would have caught nothing there.
    No call hid a name behind a literal `echo` or `printf`.
    700 calls opened a command with a word the guards cannot read: 373 with one repository's `$(scripts/agent/local-throttle.sh prefix) go …`, 29 with another substitution, and 298 with a variable that has no literal assignment. The other substitutions were read by hand, and all but one of the real ones named the program itself (`"$(git rev-parse --show-toplevel)/bin/tool"`).
    The variables were not read one by one.
    A deny would be cheap because the shape is rare, which is not evidence that it helps.
  - *Judging the next word* was replayed over those 700 through all five guards at `a0cdfb4a`, as written and with the unreadable word removed.
    It added 5 denies, all from foreground-guard, and none from the other four, with this guard given an ambient prod context.
    Each said the call's timeout was too short, but 4 had finished inside theirs and workspace-guard had refused the fifth, so none would have prevented a timeout.
    It also moved 17 workspace-guard defers to an `allow`, 11 of them where the unread word was the program and the next word only its argument.
    Removing the word also cost 30 exit-status-guard denies: 29 had judged the throttle script inside the substitution, and one is a quoting fault filed separately.
    Another 1,196 calls open every such command with a variable given a literal value earlier (`K="kubectl …"; $K get pods`), which this guard follows. workspace-guard follows a one-word value only, and the other three follow neither. Replayed apart, next-word judging added 5 workspace-guard denies, all wrong: each unread word was a formatter, and its argument `.` was read as `source`. It cost 6 of this guard's denies and added 34 workspace-guard allows. One removal ran past 120 seconds in this guard and gave no verdict. Writing the value in place of the variable, possible for 1,084 of them because the rest hold an expansion of their own, added one exit-status-guard deny, on a `$PIPESTATUS` that was valid in its `bash -c` body.
    88 of the 700 ran in directories that no longer exist, so a verdict that reads the repository is weaker for those.
  - *What is already read past:* workspace-guard, branch-guard and exit-status-guard judge the word after an unquoted `$(…)`. 49 of exit-status-guard's denies in the replay depend on it, so a change to how those guards split at `$(` has to keep it.
    This guard reads past an unquoted `$X` that the command never gives a value, since bash drops the empty word: `$X kubectl --context=<prod> delete pod x` denies.
    It defers on `"$X"` there, and on `X=foo; $X kubectl …`.
  - *What would reopen this:* a real command whose hidden name a guard would have stopped.
