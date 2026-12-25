# ---------------------------------------------------------------------
# VENDORED COPY -- do not edit. Source: lib/bouncer_session.py
# Regenerate with: python3 scripts/sync-lib.py
# ---------------------------------------------------------------------
"""Which paths belong to the running session, shared by the guards.

Claude Code gives each session a scratch tree under a per-user temp root, and
two guards must agree on where it is: workspace-guard exempts it from the
outside-workspace check, and branch-guard drops the prompts whose only loss
would be the session's own throwaway checkout. Both answers rest on the same
facts, so they live here.
"""
import functools
import json
import os
import tempfile


def claude_tmp_root():
    """Realpath of Claude Code's per-user temp root.

    Claude Code stores each session's background-task output under
    ``<root>/<encoded-project>/<session-uuid>/tasks/<id>.output``. This layout
    is an undocumented internal convention — there is no hook field that names
    it — so we infer the root. If Claude Code ever relocates the dir, paths
    simply stop matching the allow below and revert to ``ask`` (fail-safe), so
    inferring it never weakens the boundary.

    On POSIX the root is ``/tmp/claude-<uid>`` (mode 0700, per-UID). Windows
    has no ``os.getuid()`` and no per-UID suffix: the root is ``claude`` inside
    the per-user temp dir (``%LOCALAPPDATA%\\Temp\\claude``, verified against a
    live install). ``hasattr`` is the discriminator rather than ``os.name``
    because the missing call is the actual condition. The Windows root is
    partly environment-derived (``tempfile.gettempdir()`` honours ``TMP`` /
    ``TEMP``), which does not widen the boundary: a tampered value makes paths
    fail to match and fall back to ``ask``, and the allow below additionally
    requires the *running* session's own uuid as a path segment.
    """
    if hasattr(os, 'getuid'):
        return os.path.realpath('/tmp/claude-%d' % os.getuid())
    return os.path.realpath(os.path.join(tempfile.gettempdir(), 'claude'))


def is_session_tmp_path(rp, session_id, tmp_root):
    """True when resolved path ``rp`` is THIS session's own Claude-managed
    scratch — i.e. inside ``tmp_root`` AND carrying ``session_id`` as a path
    segment (the ``<session-uuid>`` directory).

    Reading back the agent's own background-task output is not the boundary
    workspace-guard guards, so such paths are allowed silently. The scope is
    deliberately per-session, NOT the whole ``/tmp/claude-<uid>`` root: another
    session's or project's task output can contain secrets, and allowing a
    different session to read it would be a cross-context leak. Matched against
    the resolved realpath (not the raw token), so a symlink planted in the temp
    dir that escapes the root resolves outside ``tmp_root`` and is still
    flagged. An empty ``session_id`` (hook field absent) disables the allow. (Q21)
    """
    if not session_id:
        return False
    if rp != tmp_root and not rp.startswith(tmp_root + os.sep):
        return False
    return session_id in rp.split(os.sep)


# Claude Code's short scratch layout, which the desktop app turns on with
# CLAUDE_CODE_HOST_SHORT_SCRATCHPAD (first seen on 2.1.335): every session's
# scratchpad is ``<tmp_root>/s/<12 digits>/scratchpad``, and nothing in the path
# says which session owns it. The transcript does, in the `environment`
# attachment Claude Code writes at the start of each run.
SHORT_SCRATCH_PARENT = 's'
_SCRATCHPAD_KEY = b'"scratchpadDirectory"'


@functools.lru_cache(maxsize=None)
def transcript_scratchpads(transcript_path):
    """Realpaths of every scratchpad the transcript records, oldest first.

    A resumed session gets a fresh scratchpad and a fresh record, so there can
    be several and all of them are this session's. Only a line that parses as
    an `environment` attachment counts: the same key inside a tool result is
    escaped JSON in a string, so it never reaches ``snapshot`` here. A missing
    or unreadable transcript yields nothing, which keeps every short-layout
    path cross-session -- the failure is a deny, never a wider allow.
    """
    if not transcript_path:
        return ()
    try:
        with open(transcript_path, 'rb') as fh:
            data = fh.read()
    except OSError:
        return ()
    out = []
    i = data.find(_SCRATCHPAD_KEY)
    while i != -1:
        start = data.rfind(b'\n', 0, i) + 1
        end = data.find(b'\n', i)
        end = len(data) if end == -1 else end
        try:
            rec = json.loads(data[start:end])
            att = rec.get('attachment') or {}
            path = (att.get('snapshot') or {}).get('scratchpadDirectory') \
                if rec.get('type') == 'attachment' \
                and att.get('type') == 'environment' else None
        except (ValueError, AttributeError):
            path = None
        if isinstance(path, str) and os.path.isabs(path):
            rp = os.path.realpath(path)
            if rp not in out:
                out.append(rp)
        i = data.find(_SCRATCHPAD_KEY, end)
    return tuple(out)


def is_own_short_scratch(rp, tmp_root, transcript_path):
    """True when resolved path ``rp`` sits in the ``<tmp_root>/s/<n>/`` folder
    of a scratchpad this session's transcript records."""
    short = os.path.join(tmp_root, SHORT_SCRATCH_PARENT)
    if not rp.startswith(short + os.sep):
        return False
    for pad in transcript_scratchpads(transcript_path):
        own = os.path.dirname(pad)
        if os.path.dirname(own) == short \
                and (rp == own or rp.startswith(own + os.sep)):
            return True
    return False


def is_own_scratch(rp, session_id, transcript_path):
    """True when resolved path ``rp`` is in this session's scratch tree under
    either layout."""
    root = claude_tmp_root()
    return is_session_tmp_path(rp, session_id, root) \
        or is_own_short_scratch(rp, root, transcript_path)
