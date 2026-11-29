#!/usr/bin/env python3
"""Fail a release body that holds a `$` outside a code span.

  plugins/*/docs/releases/v*.md  -> published verbatim as GitHub release bodies

GitHub renders the text between two dollar signs in a release body as a math
formula. Changelog bullets copy PR titles, and titles here are full of shell
syntax -- `${`, `$(`, `$((` -- so a pair of them garbles the line and can eat
a URL. Whether two dollar signs pair depends on GitHub's paragraph splitting,
which nothing offline reproduces, so every `$` has to sit in a code span or a
fenced block, or be escaped as `\\$`.

Prints one line per offending line and exits 1 on any.

  python3 scripts/release-body-check.py
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATTERN = os.path.join('plugins', '*', 'docs', 'releases', 'v*.md')

# A body that cannot be republished, as (path, why). Checked in both
# directions: an entry whose file no longer holds a bare `$` is an error, so
# an exemption cannot outlive the line it was written for.
EXCLUSIONS = [
    ('plugins/workspace-guard/docs/releases/v1.0.0.md',
     'published in the archived karlkfi/claude-workspace-guard; renders no math'),
    ('plugins/workspace-guard/docs/releases/v1.4.0.md',
     'published in the archived karlkfi/claude-workspace-guard; renders no math'),
    ('plugins/workspace-guard/docs/releases/v1.6.0.md',
     'published in the archived karlkfi/claude-workspace-guard; renders no math'),
]

FENCE_RE = re.compile(r'^\s*(```|~~~)')
CODE_SPAN_RE = re.compile(r'(`+)(.+?)\1')
BARE_DOLLAR_RE = re.compile(r'(?<!\\)\$')


def bare_dollar_lines(text):
    """(line number, line) for each line holding a `$` outside code."""
    hits = []
    fence = False
    for n, line in enumerate(text.split('\n'), 1):
        if FENCE_RE.match(line):
            fence = not fence
            continue
        if fence:
            continue
        if BARE_DOLLAR_RE.search(CODE_SPAN_RE.sub('', line)):
            hits.append((n, line))
    return hits


def main(root=ROOT):
    excluded = dict(EXCLUSIONS)
    errors = 0
    checked = 0
    for path in sorted(glob.glob(os.path.join(root, PATTERN))):
        rel = os.path.relpath(path, root).replace(os.sep, '/')
        with open(path, encoding='utf-8') as f:
            hits = bare_dollar_lines(f.read())
        checked += 1
        if rel in excluded:
            if not hits:
                print('FAIL %s: excluded (%s) but holds no bare $; drop the exclusion'
                      % (rel, excluded[rel]))
                errors += 1
            excluded.pop(rel)
            continue
        for n, line in hits:
            print('FAIL %s:%d: $ outside a code span renders as math on GitHub: %s'
                  % (rel, n, line.strip()))
            errors += 1
    for rel in excluded:
        print('FAIL %s: excluded but not found' % rel)
        errors += 1
    if errors:
        print('\nWrap the shell fragment in backticks, or escape the $ as \\$.')
        return 1
    print('ok   %d release bodies hold no bare $ (%d excluded)'
          % (checked - len(EXCLUSIONS), len(EXCLUSIONS)))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ROOT))
