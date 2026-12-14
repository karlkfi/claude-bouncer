# Privacy Policy — foreground-guard

_Last updated: 2026-12-13_

foreground-guard is a Claude Code plugin that runs entirely on your local machine as a `PreToolUse` hook.
Its only job is to block (or, where configured, prompt before) certain Bash commands that waste the session's main-thread time.

## Data we collect

None.
The plugin has no analytics, no telemetry, and no network access.
It ships as Python scripts that use only the standard library.

## How your data is handled

- The hook receives the Bash tool call Claude Code is about to run (command, timeout, run-in-background flag) via standard input, plus a few optional `FOREGROUND_GUARD_*` configuration values via environment variables.
- It may read your local `.claude/foreground-guard.json` config files (user and project) to load patterns and the slow-command registry.
- It processes these **in memory** to decide ask / deny / defer, then writes the decision to standard output.
  It writes nothing to disk, never runs the guarded commands, and never contacts any remote service.

## The friction report

`scripts/friction-report.py` and the `/foreground-guard:friction-report` command are read-only analyzers over data Claude Code has **already** written to disk: your session transcripts under `~/.claude/projects/**/*.jsonl`, or the directory you name with `--transcripts`.
It reads nothing else — unlike some sibling guards' reports, it does not check your installed plugin version.
It runs only when you run it, writes nothing to disk, and makes no network connections.

Those transcripts contain your commands and working directories, and the report prints excerpts of the commands to your terminal.
If you paste that output somewhere, you are pasting your own command history, so check it first and use `--repo` to narrow the scope.

## Third parties

The plugin makes no network connections and shares no data with any third party.
