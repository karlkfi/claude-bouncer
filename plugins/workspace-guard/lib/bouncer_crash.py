# ---------------------------------------------------------------------
# VENDORED COPY -- do not edit. Source: lib/bouncer_crash.py
# Regenerate with: python3 scripts/sync-lib.py
# ---------------------------------------------------------------------
"""What a guard says when it fails while judging a command.

A guard that stops part-way has no verdict, and Claude Code runs a command a
hook says nothing about. The guards that protect something a command can
damage deny instead. Which commands those are, and which permission modes have
nobody to answer a prompt, each guard decides for itself.
"""
import os
import re


def leading_override(text, *names):
    """Whether `text` opens by giving one of `names` a value.

    Read without the lexer, which may be what failed. Only the start counts,
    so a name in a comment, a commit message or an argument does not."""
    return re.match(r'\s*(?:%s)=(?!["\']{2}|[\s;&|()<>])\S'
                    % '|'.join(map(re.escape, names)), text) is not None


def unread_reason(guard, stake, error, override=None, asked=False):
    """The reason for a command `guard` failed to judge.

    `stake` ends the sentence `could not read this command` and says why that
    matters. `override` is the variable that turns the deny into a prompt, or
    None where nobody could answer one. `asked` words it for that prompt."""
    at = error.__traceback__
    while at is not None and at.tb_next is not None:
        at = at.tb_next
    where = type(error).__name__
    if at is not None:
        where += ' at %s:%d' % (
            os.path.basename(at.tb_frame.f_code.co_filename), at.tb_lineno)
    reason = '%s: could not read this command, %s (%s).' % (guard, stake, where)
    if asked:
        return reason + ' Its override is set, so approving runs it unjudged.'
    reason += (' Run its parts as separate commands, or write it more simply.')
    if override:
        reason += (' If it has to run as written, start it with `%s=<reason>;`'
                   ' for a confirmation prompt.' % override)
    return reason
