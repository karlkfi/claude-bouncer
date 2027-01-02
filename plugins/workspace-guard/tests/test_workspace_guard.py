#!/usr/bin/env python3
"""Tests for scripts/bash-workspace-guard.py.

Run with: python3 scripts/run-tests.py
     or:  python3 tests/test_workspace_guard.py

Three layers:
  * Unit tests import `files_in_command` and exercise per-command parsing.
  * End-to-end tests invoke the script as a subprocess and inspect the
    PreToolUse decision JSON it emits.
  * Wiring tests assert the plugin config (hooks.json, plugin.json,
    marketplace.json) is valid and points the hook at the real script.
"""
import contextlib
import io
import json
import ntpath
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from importlib import util
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "bash-workspace-guard.py"
# The marketplace manifest lives at the monorepo root, one per repo
# rather than one per plugin; the entry's `source` points back here.
MARKETPLACE = REPO.parent.parent / ".claude-plugin" / "marketplace.json"


def sh(path):
    """Quote a native path for interpolation into a command-line fixture.

    Windows paths carry backslashes, which the hook's POSIX tokenizer reads as
    escapes — exactly as bash does, so an unquoted native path arrives mangled
    (`C:\\ws\\in.txt` -> `C:wsin.txt`) and lands wherever the mangled name
    resolves. Single-quoting is how a real command names such a path. A no-op
    for the plain POSIX paths this returns elsewhere.
    """
    return shlex.quote(path)


def native(path):
    """POSIX-shaped literal -> this platform's separator, for helper unit tests
    that pass paths straight to a helper instead of through ``realpath``."""
    return path.replace("/", os.sep)


def home_rel(path, home):
    """``path`` relative to ``home``, slash-separated, for interpolating after a
    `~/` in a command fixture. Windows' native `\\` would read as a shell escape;
    bash and the hook's ``os.path.join`` both take `/` on either platform."""
    return os.path.relpath(path, home).replace(os.sep, "/")


def resolved_from(base, *parts):
    """Resolve a path the way the hook will, from ``base``.

    A leading-slash path is drive-relative on Windows, so it only equals what
    the hook computes when resolved against the same cwd the command's own
    arguments resolve against -- and since Q52, only after being read through
    Git Bash's mount table first, which is what the shell will do with it.
    Mirrors ``resolve_from`` in the script. A no-op on POSIX both ways."""
    parts = [guard.msys_to_native(p) for p in parts]
    return os.path.realpath(os.path.join(base, *parts))

# Filename has a dash, so import by path.
_spec = util.spec_from_file_location("workspace_guard", SCRIPT)
guard = util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

# `git_toplevel` gives up while any of these is set, so a caller's shell that
# sets one would fail every test expecting a toplevel. Tests that want one set
# it themselves.
_GIT_DISCOVERY_ENV = mock.patch.dict(os.environ)


def setUpModule():
    _GIT_DISCOVERY_ENV.start()
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES"):
        os.environ.pop(var, None)


def tearDownModule():
    _GIT_DISCOVERY_ENV.stop()


class SpecShapeTests(unittest.TestCase):
    """Guard against silent removal of guarded commands."""

    def test_spec_covers_documented_commands(self):
        self.assertEqual(
            set(guard.SPEC.keys()),
            {"grep", "rg", "sed", "awk", "jq", "cat", "head", "tail",
             # Q9: cat-shape commands with file-naming flags.
             "sort", "wc", "diff", "file", "hexdump",
             # Q10: yq (kislyuk + mikefarah variants).
             "yq",
             # Q11 PR1: write/mutation commands (cp, mv, tee).
             "cp", "mv", "tee",
             # Q11 PR2: rm.
             "rm",
             # Q37: readers whose second positional is an output file.
             "uniq", "xxd",
             # Q75: readers that take flag values (`cut -d ,`, `base64 -w 0`)
             # and so can't share cat's row.
             "cut", "base64"},
        )

    def test_documented_aliases_present(self):
        self.assertEqual(
            guard.ALIASES,
            {"egrep": "grep", "fgrep": "grep",
             "gawk": "awk", "mawk": "awk",
             # Q341: GNU sed's Homebrew name; the sed row reads GNU's argv.
             "gsed": "sed",
             # Q9: pure cat-shape readers aliased to `cat`.
             "less": "cat", "more": "cat",
             # Q37: uniq/xxd left the alias list — their second positional
             # is an output file, so they have their own SPEC rows.
             "tac": "cat", "rev": "cat", "nl": "cat",
             "od": "cat",
             "strings": "cat", "cmp": "cat",
             "zcat": "cat", "gzcat": "cat",
             "bzcat": "cat", "xzcat": "cat",
             # Q77: the one alias that isn't a reader. `unlink` removes the
             # name it is given, exactly `rm`'s shape.
             "unlink": "rm"},
        )


class FilesInCommandTests(unittest.TestCase):
    """Per-SPEC-row file extraction."""

    # --- cat / head / tail ---------------------------------------------------

    def test_cat_positional_file(self):
        self.assertEqual(guard.files_in_command(["cat", "foo.txt"]), ["foo.txt"])

    def test_cat_multiple_positionals(self):
        self.assertEqual(
            guard.files_in_command(["cat", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_cat_dash_kept_as_positional(self):
        # main() filters '-' before the workspace check; files_in_command
        # itself returns it as a positional.
        self.assertEqual(guard.files_in_command(["cat", "-"]), ["-"])

    def test_head_consume_short_flag(self):
        self.assertEqual(
            guard.files_in_command(["head", "-n", "20", "foo.txt"]),
            ["foo.txt"],
        )

    def test_head_inline_eq_flag(self):
        self.assertEqual(
            guard.files_in_command(["head", "--lines=20", "foo.txt"]),
            ["foo.txt"],
        )

    def test_tail_unknown_flag_assumed_zero_arg(self):
        # `tail -f foo.txt` -> -f isn't in `consume`, so file is foo.txt.
        self.assertEqual(
            guard.files_in_command(["tail", "-f", "foo.txt"]),
            ["foo.txt"],
        )

    # --- grep ----------------------------------------------------------------

    def test_grep_pattern_positional(self):
        self.assertEqual(
            guard.files_in_command(["grep", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    def test_grep_prog_suppressed_by_dash_e(self):
        # -e PAT means the first positional is a file, not a pattern.
        self.assertEqual(
            guard.files_in_command(["grep", "-e", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    def test_grep_prog_suppressed_by_long_regexp(self):
        self.assertEqual(
            guard.files_in_command(["grep", "--regexp", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    def test_grep_file_flag_short(self):
        self.assertEqual(
            guard.files_in_command(["grep", "-f", "patterns.txt", "foo.txt"]),
            ["patterns.txt", "foo.txt"],
        )

    def test_grep_file_flag_long_inline(self):
        self.assertEqual(
            guard.files_in_command(
                ["grep", "--file=patterns.txt", "foo.txt"]
            ),
            ["patterns.txt", "foo.txt"],
        )

    def test_grep_consume_two_value_flag_chain(self):
        # -A 3 consumes the 3, then PAT is prog, foo.txt is the file.
        self.assertEqual(
            guard.files_in_command(["grep", "-A", "3", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    # --- sed -----------------------------------------------------------------

    def test_sed_default_program_positional(self):
        self.assertEqual(
            guard.files_in_command(["sed", "s/a/b/", "foo.txt"]),
            ["foo.txt"],
        )

    def test_sed_prog_suppressed_by_dash_e(self):
        self.assertEqual(
            guard.files_in_command(["sed", "-e", "s/a/b/", "foo.txt"]),
            ["foo.txt"],
        )

    def test_sed_file_flag(self):
        self.assertEqual(
            guard.files_in_command(["sed", "-f", "script.sed", "foo.txt"]),
            ["script.sed", "foo.txt"],
        )

    def test_sed_bsd_empty_suffix_drops_an_expanded_script(self):
        # `sed -i '' "s/x/$a/" f`: BSD's `''` is the backup suffix, so the
        # `$a` token is the script, not a path the hook failed to expand.
        for flag in ("-i", "-ni"):
            argv = ["sed", flag, "", "s/^rank: .*/rank: $a/", "f"]
            self.assertEqual(guard.files_in_command(argv), ["f"], argv)

    def test_sed_bsd_empty_suffix_still_judges_a_literal(self):
        # GNU reads the same argv as an empty script and two files, so a
        # literal stays judged: harmless for a BSD script, a catch for GNU.
        self.assertEqual(
            guard.files_in_command(["sed", "-i", "", "/tmp/q8-fake-target"]),
            ["/tmp/q8-fake-target"],
        )
        self.assertEqual(
            guard.files_in_command(["sed", "-i", "", "s/a/b/", "f"]),
            ["s/a/b/", "f"],
        )

    def test_sed_bsd_empty_suffix_keeps_an_expansion_not_shaped_as_s(self):
        # GNU `sed -i '' "$f"` edits $f; only an `s`/`y` command is dropped.
        for operand in ("$f", "$d/s/a/b", "${n}d"):
            argv = ["sed", "-i", "", operand]
            self.assertEqual(guard.files_in_command(argv), [operand], argv)

    def test_sed_empty_token_elsewhere_is_not_a_suffix(self):
        # Only straight after `-i`: `-e ''` and an empty script keep today's
        # reading, as does `--in-place`, which is GNU-only.
        for argv in (["sed", "", "$a"],
                     ["sed", "-ei", "", "$a"],
                     ["sed", "--in-place", "", "$a"]):
            self.assertIn("$a", guard.files_in_command(argv), argv)

    # --- awk -----------------------------------------------------------------

    def test_awk_program_positional(self):
        self.assertEqual(
            guard.files_in_command(["awk", "{print}", "foo.txt"]),
            ["foo.txt"],
        )

    def test_awk_skip_assignment_operands(self):
        # `FS=,` is a var assignment, not a file.
        self.assertEqual(
            guard.files_in_command(["awk", "{print}", "FS=,", "foo.txt"]),
            ["foo.txt"],
        )

    def test_awk_file_flag(self):
        self.assertEqual(
            guard.files_in_command(["awk", "-f", "script.awk", "foo.txt"]),
            ["script.awk", "foo.txt"],
        )

    def test_awk_dash_v_consumes_value(self):
        self.assertEqual(
            guard.files_in_command(["awk", "-v", "x=1", "{print}", "foo.txt"]),
            ["foo.txt"],
        )

    # --- jq ------------------------------------------------------------------

    def test_jq_program_positional(self):
        self.assertEqual(
            guard.files_in_command(["jq", ".foo", "foo.json"]),
            ["foo.json"],
        )

    def test_jq_arg_consumes_two_non_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["jq", "--arg", "name", "value", ".", "main.json"]
            ),
            ["main.json"],
        )

    def test_jq_slurpfile_file_at_index_1(self):
        # --slurpfile VAR FILE -> VAR is not a file, FILE is.
        self.assertEqual(
            guard.files_in_command(
                ["jq", "--slurpfile", "data", "aux.json", ".", "main.json"]
            ),
            ["aux.json", "main.json"],
        )

    def test_jq_rawfile_file_at_index_1(self):
        self.assertEqual(
            guard.files_in_command(
                ["jq", "--rawfile", "data", "aux.txt", ".", "main.json"]
            ),
            ["aux.txt", "main.json"],
        )

    def test_jq_from_file_suppresses_prog(self):
        # -f script.jq -> no prog positional; first positional is a file.
        self.assertEqual(
            guard.files_in_command(
                ["jq", "-f", "script.jq", "main.json"]
            ),
            ["script.jq", "main.json"],
        )

    # --- yq (Q10: kislyuk + mikefarah variants) -----------------------------

    def test_yq_program_positional(self):
        self.assertEqual(
            guard.files_in_command(["yq", ".foo", "input.yaml"]),
            ["input.yaml"],
        )

    def test_yq_from_file_short_is_file_and_suppresses_prog(self):
        # `-f` is kislyuk's jq-pass-through `--from-file`; suppresses prog
        # so the next positional is a file rather than the program.
        self.assertEqual(
            guard.files_in_command(["yq", "-f", "script.jq", "input.json"]),
            ["script.jq", "input.json"],
        )

    def test_yq_from_file_long_is_file_and_suppresses_prog(self):
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--from-file", "expr.yq", "input.yaml"]
            ),
            ["expr.yq", "input.yaml"],
        )

    def test_yq_arg_consumes_two_non_file(self):
        # `--arg NAME VAL` (kislyuk pass-through) must not leak NAME/VAL.
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--arg", "name", "value", ".x", "main.json"]
            ),
            ["main.json"],
        )

    def test_yq_argjson_consumes_two_non_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--argjson", "n", "1", ".x", "main.json"]
            ),
            ["main.json"],
        )

    def test_yq_slurpfile_file_at_index_1(self):
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--slurpfile", "d", "aux.json", ".", "main.json"]
            ),
            ["aux.json", "main.json"],
        )

    def test_yq_rawfile_file_at_index_1(self):
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--rawfile", "d", "aux.txt", ".", "main.json"]
            ),
            ["aux.txt", "main.json"],
        )

    def test_yq_split_exp_file_is_file(self):
        # mikefarah-only flag — file containing the split expression.
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--split-exp-file", "tmpl.txt", ".[]", "input.yaml"]
            ),
            ["tmpl.txt", "input.yaml"],
        )

    def test_yq_expression_long_flag_suppresses_prog(self):
        # mikefarah `--expression .foo input.yaml` — `--expression` is not
        # in consume (falls through as zero-arg) but IS in prog_suppressed_by,
        # so `.foo` is treated as a file (cwd-relative, harmless) and the
        # actual file is still tracked.
        self.assertEqual(
            guard.files_in_command(
                ["yq", "--expression", ".foo", "input.yaml"]
            ),
            [".foo", "input.yaml"],
        )

    def test_yq_mikefarah_output_format_does_not_consume(self):
        # `-o json` is not declared as consume — keeps `json` as the prog
        # positional so the following file is correctly identified. Declaring
        # `-o:1` would let `yq -o json /etc/passwd` slip through.
        self.assertEqual(
            guard.files_in_command(["yq", "-o", "json", "input.yaml"]),
            ["input.yaml"],
        )

    def test_yq_mikefarah_indent_does_not_consume(self):
        self.assertEqual(
            guard.files_in_command(["yq", "-I", "2", "input.yaml"]),
            ["input.yaml"],
        )

    def test_yq_kislyuk_yaml_output_boolean(self):
        # `-y` (kislyuk yaml-output) is boolean — falls through as zero-arg.
        self.assertEqual(
            guard.files_in_command(["yq", "-y", ".foo", "input.json"]),
            ["input.json"],
        )

    # --- sort / wc / diff / file / hexdump (Q9) -----------------------------

    def test_sort_positional_files(self):
        self.assertEqual(
            guard.files_in_command(["sort", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_sort_output_short_flag_is_file(self):
        # `-o FILE` writes to FILE — must be tracked, not consumed.
        self.assertEqual(
            guard.files_in_command(["sort", "-o", "out.txt", "in.txt"]),
            ["out.txt", "in.txt"],
        )

    def test_sort_output_long_flag_is_file(self):
        self.assertEqual(
            guard.files_in_command(["sort", "--output", "out.txt", "in.txt"]),
            ["out.txt", "in.txt"],
        )

    def test_sort_output_inline_eq_is_file(self):
        self.assertEqual(
            guard.files_in_command(["sort", "--output=out.txt", "in.txt"]),
            ["out.txt", "in.txt"],
        )

    def test_sort_files0_from_is_file(self):
        self.assertEqual(
            guard.files_in_command(["sort", "--files0-from=list.txt"]),
            ["list.txt"],
        )

    def test_sort_field_separator_consumes_value(self):
        # `-t :` and `-k 1` must not leak as positional files.
        self.assertEqual(
            guard.files_in_command(
                ["sort", "-t", ":", "-k", "1", "in.txt"]
            ),
            ["in.txt"],
        )

    def test_wc_positional_file(self):
        self.assertEqual(guard.files_in_command(["wc", "in.txt"]), ["in.txt"])

    def test_wc_files0_from_is_file(self):
        self.assertEqual(
            guard.files_in_command(["wc", "--files0-from=list.txt"]),
            ["list.txt"],
        )

    def test_wc_boolean_flag_not_consumed(self):
        # `-l` takes no value — file is in.txt, not ""
        self.assertEqual(
            guard.files_in_command(["wc", "-l", "in.txt"]),
            ["in.txt"],
        )

    def test_diff_two_positional_files(self):
        self.assertEqual(
            guard.files_in_command(["diff", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_diff_unified_consumes_value(self):
        self.assertEqual(
            guard.files_in_command(["diff", "-U", "3", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_diff_from_file_is_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["diff", "--from-file=base.txt", "new.txt"]
            ),
            ["base.txt", "new.txt"],
        )

    def test_diff_to_file_is_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["diff", "--to-file", "target.txt", "src.txt"]
            ),
            ["target.txt", "src.txt"],
        )

    def test_file_positional(self):
        self.assertEqual(
            guard.files_in_command(["file", "foo.bin"]),
            ["foo.bin"],
        )

    def test_file_dash_f_reads_file_list(self):
        # `file -f LIST` reads filenames to test from LIST — LIST is a file.
        self.assertEqual(
            guard.files_in_command(["file", "-f", "list.txt"]),
            ["list.txt"],
        )

    def test_hexdump_positional(self):
        self.assertEqual(
            guard.files_in_command(["hexdump", "data.bin"]),
            ["data.bin"],
        )

    def test_hexdump_dash_f_reads_format_file(self):
        # `hexdump -f FILE` reads format spec from FILE.
        self.assertEqual(
            guard.files_in_command(
                ["hexdump", "-f", "fmt.txt", "data.bin"]
            ),
            ["fmt.txt", "data.bin"],
        )

    def test_hexdump_dash_e_consumes_value(self):
        # `-e FORMAT_STRING` consumes the inline format.
        self.assertEqual(
            guard.files_in_command(
                ["hexdump", "-e", '"%x"', "data.bin"]
            ),
            ["data.bin"],
        )

    # --- cp / mv / tee (Q11 PR1) --------------------------------------------

    def test_cp_two_positionals(self):
        # `cp SRC DEST` — both positionals are files (sources and dest both
        # participate in the workspace check).
        self.assertEqual(
            guard.files_in_command(["cp", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_cp_multiple_sources_and_dest(self):
        self.assertEqual(
            guard.files_in_command(["cp", "a.txt", "b.txt", "destdir"]),
            ["a.txt", "b.txt", "destdir"],
        )

    def test_cp_recursive_zero_arg_flag(self):
        # `-r` is zero-arg and falls through; positionals are unchanged.
        self.assertEqual(
            guard.files_in_command(["cp", "-r", "src", "dst"]),
            ["src", "dst"],
        )

    def test_cp_combined_short_flags_zero_arg(self):
        # `-rf` parses as one unknown flag with no value — both positionals
        # remain. (Combined short flags don't need to be decomposed because
        # none of them take separated values in cp's flag set.)
        self.assertEqual(
            guard.files_in_command(["cp", "-rf", "src", "dst"]),
            ["src", "dst"],
        )

    def test_cp_target_directory_short_flag_is_file(self):
        # `cp -t DIR SRC...` — DIR is the destination directory; declare it
        # as file_flag so it participates in the workspace check.
        self.assertEqual(
            guard.files_in_command(["cp", "-t", "/tmp", "a.txt", "b.txt"]),
            ["/tmp", "a.txt", "b.txt"],
        )

    def test_cp_target_directory_long_inline_is_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["cp", "--target-directory=/tmp", "a.txt"]
            ),
            ["/tmp", "a.txt"],
        )

    def test_cp_target_directory_long_separated_is_file(self):
        self.assertEqual(
            guard.files_in_command(
                ["cp", "--target-directory", "/tmp", "a.txt"]
            ),
            ["/tmp", "a.txt"],
        )

    def test_cp_end_of_options_double_dash(self):
        # `cp -- -src -dst` — after `--`, dash-prefixed tokens are positional.
        self.assertEqual(
            guard.files_in_command(["cp", "--", "-src", "-dst"]),
            ["-src", "-dst"],
        )

    def test_mv_two_positionals(self):
        self.assertEqual(
            guard.files_in_command(["mv", "a.txt", "b.txt"]),
            ["a.txt", "b.txt"],
        )

    def test_mv_target_directory_short_flag_is_file(self):
        self.assertEqual(
            guard.files_in_command(["mv", "-t", "/tmp", "a.txt"]),
            ["/tmp", "a.txt"],
        )

    def test_mv_force_flag_zero_arg(self):
        self.assertEqual(
            guard.files_in_command(["mv", "-f", "src", "dst"]),
            ["src", "dst"],
        )

    def test_tee_positional_output_file(self):
        # `tee FILE` — FILE is the output target.
        self.assertEqual(
            guard.files_in_command(["tee", "log.txt"]),
            ["log.txt"],
        )

    def test_tee_multiple_output_files(self):
        self.assertEqual(
            guard.files_in_command(["tee", "a.log", "b.log"]),
            ["a.log", "b.log"],
        )

    def test_tee_append_flag_zero_arg(self):
        self.assertEqual(
            guard.files_in_command(["tee", "-a", "log.txt"]),
            ["log.txt"],
        )

    def test_tee_long_append_flag_zero_arg(self):
        self.assertEqual(
            guard.files_in_command(["tee", "--append", "log.txt"]),
            ["log.txt"],
        )

    # --- rm (Q11 PR2) -------------------------------------------------------

    def test_rm_single_positional(self):
        self.assertEqual(guard.files_in_command(["rm", "foo.txt"]), ["foo.txt"])

    def test_rm_multiple_positionals(self):
        self.assertEqual(
            guard.files_in_command(["rm", "a", "b", "c"]),
            ["a", "b", "c"],
        )

    def test_rm_recursive_flag_zero_arg(self):
        # `-r` is zero-arg; positionals follow unchanged.
        self.assertEqual(
            guard.files_in_command(["rm", "-r", "./build"]),
            ["./build"],
        )

    def test_rm_combined_short_flags_zero_arg(self):
        # `-rf` parses as one unknown flag — none of rm's short flags take
        # values, so combined-short doesn't need decomposition.
        self.assertEqual(
            guard.files_in_command(["rm", "-rf", "./build"]),
            ["./build"],
        )

    def test_rm_long_recursive_flag_zero_arg(self):
        self.assertEqual(
            guard.files_in_command(["rm", "--recursive", "./build"]),
            ["./build"],
        )

    def test_rm_force_and_interactive_combined(self):
        self.assertEqual(
            guard.files_in_command(["rm", "-fI", "./build"]),
            ["./build"],
        )

    def test_rm_end_of_options_double_dash(self):
        # `rm -- -filename` removes a file literally named `-filename`.
        self.assertEqual(
            guard.files_in_command(["rm", "--", "-filename"]),
            ["-filename"],
        )

    def test_rm_preserve_root_inline_value_discarded(self):
        # `--preserve-root=all` — unknown long flag with inline value; value
        # is dropped (not promoted to positional), so only the file remains.
        self.assertEqual(
            guard.files_in_command(["rm", "--preserve-root=all", "-r", "./build"]),
            ["./build"],
        )

    def test_rm_no_preserve_root_zero_arg(self):
        self.assertEqual(
            guard.files_in_command(["rm", "--no-preserve-root", "-rf", "./x"]),
            ["./x"],
        )

    # --- Q9 aliases (cat-shape readers) -------------------------------------

    def test_q9_aliases_resolve_to_cat(self):
        # Each alias should parse identically to bare `cat foo.txt`.
        for cmd in ("less", "more", "tac", "rev", "nl",
                    "od", "strings", "cmp",
                    "zcat", "gzcat", "bzcat", "xzcat"):
            self.assertEqual(
                guard.files_in_command([cmd, "foo.txt"]),
                ["foo.txt"],
                f"alias {cmd!r} did not resolve to cat-shape",
            )

    # --- Q37: uniq / xxd (own SPEC rows; second positional is an output) ----

    def test_uniq_positionals(self):
        self.assertEqual(
            guard.files_in_command(["uniq", "in.txt", "out.txt"]),
            ["in.txt", "out.txt"],
        )

    def test_uniq_consume_flags_do_not_shift_positionals(self):
        # `-f 1` is a field count, not a file — with cat's spec it leaked in
        # as a positional and shifted the output-operand index.
        self.assertEqual(
            guard.files_in_command(["uniq", "-f", "1", "-s", "2", "in.txt"]),
            ["in.txt"],
        )
        self.assertEqual(
            guard.files_in_command(
                ["uniq", "--skip-fields=1", "in.txt", "out.txt"]),
            ["in.txt", "out.txt"],
        )

    def test_xxd_consume_flags_do_not_shift_positionals(self):
        self.assertEqual(
            guard.files_in_command(["xxd", "-l", "16", "-c", "8", "in.bin"]),
            ["in.bin"],
        )
        self.assertEqual(
            guard.files_in_command(["xxd", "-r", "-s", "0x100", "in.hex", "out.bin"]),
            ["in.hex", "out.bin"],
        )

    def test_output_positionals_table_rows_are_index_safe(self):
        # The per-operand write classification indexes files_in_command()'s
        # return by positional order — only sound while these rows have no
        # file_flags and prog 0.
        for cmd in guard.OUTPUT_POSITIONALS:
            spec = guard.SPEC[cmd]
            self.assertEqual(spec["file_flags"], {}, cmd)
            self.assertEqual(spec["prog"], 0, cmd)
            self.assertNotIn(cmd, guard.ALIASES, cmd)

    def test_alias_unknown_flag_treats_value_as_positional(self):
        # Documented false-positive: `tac -s SEP foo.txt` — cat doesn't know
        # `-s`, so SEP becomes a positional file. In practice SEP resolves
        # lexically inside cwd (harmless allow); only flagged when it looks
        # like an absolute outside path.
        self.assertEqual(
            guard.files_in_command(["tac", "-s", ",", "foo.txt"]),
            [",", "foo.txt"],
        )

    # --- generic parser behavior --------------------------------------------

    def test_end_of_options_double_dash(self):
        # After `--`, even tokens starting with `-` are positional.
        self.assertEqual(
            guard.files_in_command(["cat", "--", "-foo"]),
            ["-foo"],
        )

    def test_unknown_command_returns_none(self):
        self.assertIsNone(guard.files_in_command(["ls", "/etc"]))

    def test_aliases_resolve(self):
        self.assertEqual(
            guard.files_in_command(["egrep", "PAT", "foo.txt"]),
            ["foo.txt"],
        )
        self.assertEqual(
            guard.files_in_command(["fgrep", "PAT", "foo.txt"]),
            ["foo.txt"],
        )
        self.assertEqual(
            guard.files_in_command(["gawk", "{print}", "foo.txt"]),
            ["foo.txt"],
        )
        self.assertEqual(
            guard.files_in_command(["mawk", "{print}", "foo.txt"]),
            ["foo.txt"],
        )

    # --- rg (dedicated SPEC, not aliased to grep — see Q3) ------------------

    def test_rg_pattern_positional(self):
        self.assertEqual(
            guard.files_in_command(["rg", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    def test_rg_glob_consumes_value(self):
        # The Q3 motivating case: -g '*.py' must not leak as a positional.
        self.assertEqual(
            guard.files_in_command(["rg", "-g", "*.py", "PAT", "path"]),
            ["path"],
        )

    def test_rg_long_glob_inline_eq(self):
        self.assertEqual(
            guard.files_in_command(["rg", "--glob=*.py", "PAT", "path"]),
            ["path"],
        )

    def test_rg_type_consumes_value(self):
        self.assertEqual(
            guard.files_in_command(["rg", "-t", "py", "PAT", "path"]),
            ["path"],
        )

    def test_rg_prog_suppressed_by_dash_e(self):
        self.assertEqual(
            guard.files_in_command(["rg", "-e", "PAT", "foo.txt"]),
            ["foo.txt"],
        )

    def test_rg_file_flag_short(self):
        self.assertEqual(
            guard.files_in_command(["rg", "-f", "patterns.txt", "foo.txt"]),
            ["patterns.txt", "foo.txt"],
        )

    def test_rg_ignore_file_is_file_flag(self):
        self.assertEqual(
            guard.files_in_command(
                ["rg", "--ignore-file", "ignore.txt", "PAT", "foo.txt"]
            ),
            ["ignore.txt", "foo.txt"],
        )

    def test_rg_max_depth_consumes_value(self):
        self.assertEqual(
            guard.files_in_command(["rg", "--max-depth", "3", "PAT", "path"]),
            ["path"],
        )

    def test_basename_strips_path_prefix(self):
        self.assertEqual(
            guard.files_in_command(["/usr/bin/cat", "foo.txt"]),
            ["foo.txt"],
        )

    def test_split_eq_helper(self):
        self.assertEqual(guard.split_eq("--file=x"), ("--file", "x"))
        self.assertEqual(guard.split_eq("--file"), ("--file", None))
        self.assertEqual(guard.split_eq("-f"), ("-f", None))
        # Short opts with `=` are not parsed as inline.
        self.assertEqual(guard.split_eq("-fx"), ("-fx", None))

    # --- short options with the value attached or in a cluster (Q446) --------

    def _files(self, *cases):
        for cmd, want in cases:
            with self.subTest(cmd=cmd):
                self.assertEqual(guard.files_in_command(cmd.split()),
                                 want.split())

    def test_short_file_flag_value_attached(self):
        self._files(
            ("cp -t/x a", "/x a"),
            ("cp -rt/x a", "/x a"),
            ("mv -vt/x a", "/x a"),
            ("grep -f/x a", "/x a"),
            ("rg -nf/x a", "/x a"),
            ("sed -nf/x a", "/x a"),
            ("awk -F, -f/x a", "/x a"),
            ("sort -uo/x a", "/x a"),
            ("file -bf/x", "/x"),
            ("hexdump -vf/x a", "/x a"),
            ("base64 -Di/x -o/y", "/x /y"),
        )

    def test_short_file_flag_ending_a_cluster_takes_the_next_word(self):
        self._files(
            ("cp -rt /x a", "/x a"),
            ("grep -nf /x a", "/x a"),
            ("sed -nf /x a", "/x a"),
            ("jq -rf /x a", "/x a"),
            ("yq -rf /x a", "/x a"),
            ("sort -uo /x a", "/x a"),
        )

    def test_attached_pattern_leaves_every_operand_a_file(self):
        self._files(
            ("grep -ex /x", "/x"),
            ("grep -nex /x", "/x"),
            ("grep -ne x /x", "/x"),
            ("rg -nex /x", "/x"),
            ("sed -nes/a/b/ /x", "/x"),
        )

    def test_clustered_value_is_not_an_operand(self):
        self._files(
            ("grep -nC 1 pat a", "a"),
            ("tail -fn 5 a", "a"),
            ("sort -ut / a", "a"),
            ("diff -rx pat a b", "a b"),
            ("cut -sd / -f1 a", "a"),
            ("uniq -cf 1 in out", "in out"),
        )

    def test_attached_value_is_not_read_as_more_flags(self):
        # Each value holds a letter that is a value-taking flag in its row, so
        # reading on would swallow an operand or name a file nobody wrote.
        self._files(
            ("cp -S.t a /x", "a /x"),
            ("cp -bS.t a /x", "a /x"),
            ("sed -i.f p /x", "/x"),
            ("sed -i.e p /x", "/x"),
            ("sort -kot a", "a"),
            ("cut -dc -f1 a", "a"),
            ("cut -f1 -Of /x", "/x"),
            ("sort -yk /x", "/x"),
            ("awk -safe prog /x", "/x"),
            ("hexdump -Lalways /x", "/x"),
            ("jq -Lf prog /x", "/x"),
            ("yq -Lf prog /x", "/x"),
            *(("gawk -%sF prog /x" % ch, "/x") for ch in "dDeEilLopW"),
        )

    def test_option_values_that_are_files_are_judged(self):
        self._files(
            ("file -m /x a", "/x a"),
            ("file -bm /x a", "/x a"),
            ("file -m/x a", "/x a"),
            ("file --magic-file=/x a", "/x a"),
            ("file -M/x a", "/x a"),
            ("diff -X /x a b", "/x a b"),
            ("diff -rX /x a b", "/x a b"),
            ("diff --exclude-from=/x a b", "/x a b"),
            ("sort -T /x a", "/x a"),
            ("sort -uT /x a", "/x a"),
            ("sort --temporary-directory=/x a", "/x a"),
            ("sort --random-source=/x a", "/x a"),
        )

    def test_awk_word_with_an_unknown_first_letter_takes_no_value(self):
        # macOS awk ignores the whole word, so what follows is the program.
        self._files(
            ("awk -nF prog /x", "/x"),
            ("awk -sv prog /x", "/x"),
            ("awk -F, prog /x", "/x"),
            ("awk -vx=1 prog /x", "/x"),
        )
        for cmd, want in (("awk -nF p a", ["a", "p"]),
                          ("awk -F , p a", ["p"]),
                          ("awk -F, p a", ["p"]),
                          ("awk -f p a", []),
                          ("awk -fp a", [])):
            with self.subTest(cmd=cmd):
                self.assertEqual(guard.awk_program_words(cmd.split()), want)

    def test_grep_pattern_operands_reads_short_words(self):
        for cmd, want in (("grep -nf wt/pats", [guard.UNREADABLE_PATTERN]),
                          ("grep -nfwt/pats", [guard.UNREADABLE_PATTERN]),
                          ("grep -nf pats wt", [guard.UNREADABLE_PATTERN]),
                          ("grep -ewt a", ["wt"]),
                          ("grep -ie wt a", ["wt"]),
                          ("grep -A1 wt", ["wt"]),
                          ("grep -nA 1 wt", ["wt"]),
                          ("grep -ve wt", [guard.UNREADABLE_PATTERN]),
                          ("grep -i wt", ["wt"])):
            with self.subTest(cmd=cmd):
                self.assertEqual(guard.grep_pattern_operands(cmd.split()),
                                 want)

    def test_old_count_form_takes_no_value(self):
        # `tail -3c f` prints f's last 3 bytes.
        self._files(("tail -3c /x", "/x"), ("head -20c /x", "/x"),
                    ("tail -5 /x", "/x"))

    def test_expansion_in_a_short_word_ends_the_read(self):
        # `$n` is a count there, not a `-n` that would take the file.
        self._files(("tail -$n /x", "/x"), ("tail -${n}c /x", "/x"),
                    ("head -{n,c} /x", "/x"))

    def test_xxd_does_not_cluster(self):
        self._files(("xxd -ps /x", "/x"), ("xxd -c16 in out", "in out"))

    def test_clustered_sed_l_is_read_both_ways(self):
        self._files(("sed -nl p /x", "/x"), ("sed -nl 5 p /x", "/x p"),
                    ("gsed -nl 5 p /x", "/x"), ("sed -lf/x a", "/x a"))

    def test_copy_into_reads_letters_not_the_value(self):
        # The `T` of a path or a suffix is not `-T`.
        self.assertEqual(guard.copy_into_operands(["cp", "-t/T", "a"]),
                         (0, ["a"]))
        self.assertEqual(guard.copy_into_operands(["cp", "-S.T", "a", "d"]),
                         (1, ["a"]))
        self.assertIsNone(guard.copy_into_operands(["cp", "-rT", "a", "d"]))

    def test_ln_target_directory_attached(self):
        for cmd in ("ln -t/x a", "ln -st/x a", "ln -st /x a"):
            with self.subTest(cmd=cmd):
                self.assertEqual(guard.ln_operands(cmd.split()),
                                 (["a"], "/x", False))
        self.assertEqual(guard.ln_operands("ln -sbS .t a b".split()),
                         (["a"], "b", True))


class StripEnvPrefixTests(unittest.TestCase):
    """POSIX command-prefix assignments are dropped before SPEC lookup (Q6)."""

    def test_single_assignment_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["LC_ALL=C", "cat", "/etc/passwd"]),
            ["cat", "/etc/passwd"],
        )

    def test_multiple_assignments_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["FOO=1", "BAR=2", "cat", "x"]),
            ["cat", "x"],
        )

    def test_empty_value_assignment_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["FOO=", "cat", "x"]),
            ["cat", "x"],
        )

    def test_underscore_leading_name_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["_X=1", "cat", "x"]),
            ["cat", "x"],
        )

    def test_assignment_only_returns_empty(self):
        # `FOO=bar` alone is a pure shell assignment with no command.
        self.assertEqual(guard.strip_env_prefix(["FOO=bar"]), [])

    def test_stops_at_first_non_assignment(self):
        # `FOO=1 cat BAR=2 baz` — BAR=2 is an operand to cat, not stripped.
        self.assertEqual(
            guard.strip_env_prefix(["FOO=1", "cat", "BAR=2", "baz"]),
            ["cat", "BAR=2", "baz"],
        )

    def test_invalid_name_not_stripped(self):
        # `1FOO=bar` is not a valid POSIX variable name; leave it alone.
        self.assertEqual(
            guard.strip_env_prefix(["1FOO=bar", "cat"]),
            ["1FOO=bar", "cat"],
        )

    def test_flag_not_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["--foo=bar", "cat"]),
            ["--foo=bar", "cat"],
        )

    def test_no_equals_not_stripped(self):
        self.assertEqual(
            guard.strip_env_prefix(["cat", "x"]),
            ["cat", "x"],
        )


class StripShKeywordsTests(unittest.TestCase):
    """Leading shell reserved words are dropped before SPEC lookup (Q28)."""

    def test_single_keyword_stripped(self):
        self.assertEqual(
            guard.strip_sh_keywords(["until", "grep", "PAT", "x"]),
            ["grep", "PAT", "x"],
        )

    def test_if_keyword_stripped(self):
        self.assertEqual(
            guard.strip_sh_keywords(["if", "cat", "x"]),
            ["cat", "x"],
        )

    def test_loop_body_do_keyword_stripped(self):
        self.assertEqual(
            guard.strip_sh_keywords(["do", "tail", "x"]),
            ["tail", "x"],
        )

    def test_multiple_keywords_stripped(self):
        # `if ! grep …` — negation after the conditional keyword.
        self.assertEqual(
            guard.strip_sh_keywords(["if", "!", "grep", "PAT", "x"]),
            ["grep", "PAT", "x"],
        )

    def test_time_keyword_stripped(self):
        self.assertEqual(
            guard.strip_sh_keywords(["time", "cat", "x"]),
            ["cat", "x"],
        )

    def test_stops_at_first_non_keyword(self):
        # A guarded command's own args are never keywords, so stripping stops.
        self.assertEqual(
            guard.strip_sh_keywords(["until", "grep", "in", "x"]),
            ["grep", "in", "x"],
        )

    def test_keyword_only_returns_empty(self):
        # `done`/`fi`/`}` alone carry no command.
        self.assertEqual(guard.strip_sh_keywords(["done"]), [])

    def test_no_keyword_unchanged(self):
        self.assertEqual(
            guard.strip_sh_keywords(["cat", "x"]),
            ["cat", "x"],
        )


class CommandOverrideTests(unittest.TestCase):
    """`WORKSPACE_GUARD_OVERRIDE=<reason>` read off the command string (Q156).

    The env route was the only one the hook ever read, so every one of these
    passes trivially against a reader that ignores the string: they assert a
    reason comes back, which only a command-string read can produce.
    """

    def test_leading_prefix_returns_the_reason(self):
        self.assertEqual(
            guard.command_override(
                'WORKSPACE_GUARD_OVERRIDE="deliberate sync" cp a b'),
            "deliberate sync")

    def test_prefix_on_a_later_segment(self):
        # Each segment gets its own assignment run, as in the other guards.
        self.assertEqual(
            guard.command_override(
                'cd x && WORKSPACE_GUARD_OVERRIDE=porting cp a b'),
            "porting")

    def test_after_another_assignment_in_the_same_run(self):
        self.assertEqual(
            guard.command_override('LC_ALL=C WORKSPACE_GUARD_OVERRIDE=r cp a b'),
            "r")

    def test_an_append_spelled_prefix_arms(self):
        # bash assigns for `NAME+=v` exactly as for `NAME=v` in command
        # position, so the guard has to read it as the caller wrote it (Q174).
        self.assertEqual(
            guard.command_override('WORKSPACE_GUARD_OVERRIDE+=porting cp a b'),
            "porting")

    def test_an_empty_append_value_does_not_arm(self):
        self.assertIsNone(guard.command_override('WORKSPACE_GUARD_OVERRIDE+= cp a b'))

    def test_a_subscripted_prefix_does_not_arm(self):
        # bash 5.3.15 rejects `NAME[0]` as not a valid identifier and leaves
        # NAME unset, so arming would accept a spelling the shell never wrote
        # (Q214).
        for cmd in ('WORKSPACE_GUARD_OVERRIDE[0]=r cp a b',
                    'WORKSPACE_GUARD_OVERRIDE[0]+=r cp a b'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(guard.command_override(cmd))

    def test_a_subscripted_prefix_does_not_end_the_run(self):
        # The control: bash still exports what follows it in the same run.
        self.assertEqual("r", guard.command_override(
            'FOO[0]=x WORKSPACE_GUARD_OVERRIDE=r cp a b'))

    def test_a_plus_inside_the_name_does_not_arm(self):
        # `WORKSPACE_GUARD+_OVERRIDE=r` is `command not found` to bash.
        self.assertIsNone(
            guard.command_override('WORKSPACE_GUARD+_OVERRIDE=r cp a b'))

    def test_after_a_shell_keyword(self):
        self.assertEqual(
            guard.command_override('if WORKSPACE_GUARD_OVERRIDE=r cp a b; then'),
            "r")

    def test_empty_value_is_not_an_override(self):
        # The point of the prefix is that the caller says why; a bare
        # assignment would be the switch-it-off form.
        self.assertIsNone(guard.command_override('WORKSPACE_GUARD_OVERRIDE= cp a b'))
        self.assertIsNone(
            guard.command_override('WORKSPACE_GUARD_OVERRIDE="   " cp a b'))

    def test_positional_is_not_an_override(self):
        # Past the leading assignment run, so it is an argument. This is the
        # asymmetry that keeps the name inert everywhere it is merely mentioned.
        self.assertIsNone(
            guard.command_override('cp a b WORKSPACE_GUARD_OVERRIDE=r'))
        self.assertIsNone(
            guard.command_override('git commit -m "WORKSPACE_GUARD_OVERRIDE=r"'))
        self.assertIsNone(
            guard.command_override('echo WORKSPACE_GUARD_OVERRIDE=r | sh'))
        self.assertIsNone(
            guard.command_override('grep -r WORKSPACE_GUARD_OVERRIDE=r .'))

    def test_a_quoted_prefix_does_not_arm(self):
        # `'NAME=v' cmd` is not an assignment: bash strips the quotes after it
        # has decided what the word is, looks for a program called `NAME=v`,
        # and fails. Arming off it disarms the guard on a word bash would not
        # have run (Q170).
        self.assertIsNone(guard.command_override(
            "'WORKSPACE_GUARD_OVERRIDE=r' cp a b"))
        self.assertIsNone(guard.command_override(
            '"WORKSPACE_GUARD_OVERRIDE=r" cp a b'))
        self.assertIsNone(guard.command_override(
            'WORKSPACE_GUARD"_OVERRIDE=r" cp a b'))

    def test_a_quoted_keyword_does_not_arm(self):
        # The same defect one axis over. `'if' NAME=v cmd` runs a program
        # called `if` with three arguments -- bash never reaches the
        # assignment, so nothing is set and the guard must not be disarmed.
        # Quoting ANY part of a reserved word disarms it, and an escape
        # counts: `\\if` carries no quote character and is still not the
        # keyword.
        for cmd in ("'if' WORKSPACE_GUARD_OVERRIDE=r cp a b",
                    '"if" WORKSPACE_GUARD_OVERRIDE=r cp a b',
                    'i"f" WORKSPACE_GUARD_OVERRIDE=r cp a b',
                    r'\if WORKSPACE_GUARD_OVERRIDE=r cp a b',
                    "'time' WORKSPACE_GUARD_OVERRIDE=r cp a b"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(guard.command_override(cmd))

    def test_a_plain_keyword_still_arms(self):
        # The control for the pair above: written plainly these ARE reserved
        # words, so bash reaches the assignment and the override stands.
        self.assertEqual("r", guard.command_override(
            'time WORKSPACE_GUARD_OVERRIDE=r cp a b'))
        self.assertEqual("r", guard.command_override(
            'until WORKSPACE_GUARD_OVERRIDE=r cp a b; do :; done'))

    def test_a_quoted_value_still_arms(self):
        # Quoting AFTER the `=` is ordinary, and it is how every reason with a
        # space in it is written — so Q170 must not cost the documented form.
        self.assertEqual(
            guard.command_override('WORKSPACE_GUARD_OVERRIDE="two words" cp a b'),
            "two words")
        self.assertEqual(
            guard.command_override("WORKSPACE_GUARD_OVERRIDE='two words' cp a b"),
            "two words")

    def test_inside_a_heredoc_body_is_not_an_override(self):
        # Body text is stripped before the tokenizer, so data never reads as
        # command position.
        self.assertIsNone(guard.command_override(
            "cat <<EOF\nWORKSPACE_GUARD_OVERRIDE=r cp a b\nEOF"))

    def test_absent_and_unparseable(self):
        self.assertIsNone(guard.command_override("cp a b"))
        self.assertIsNone(guard.command_override(""))
        self.assertIsNone(guard.command_override(None))
        self.assertIsNone(                       # unbalanced quotes -> no read
            guard.command_override("WORKSPACE_GUARD_OVERRIDE=r cp 'a b"))


class AllowedDeviceTests(unittest.TestCase):
    """Allowlist of well-known device / FD paths."""

    def test_dev_null_allowed(self):
        self.assertTrue(guard.is_allowed_device("/dev/null"))

    def test_standard_streams_allowed(self):
        for p in ("/dev/stdin", "/dev/stdout", "/dev/stderr"):
            self.assertTrue(guard.is_allowed_device(p), p)

    def test_random_sources_allowed(self):
        for p in ("/dev/random", "/dev/urandom", "/dev/zero", "/dev/tty"):
            self.assertTrue(guard.is_allowed_device(p), p)

    def test_dev_fd_numeric_allowed(self):
        self.assertTrue(guard.is_allowed_device("/dev/fd/0"))
        self.assertTrue(guard.is_allowed_device("/dev/fd/63"))

    def test_dev_fd_non_numeric_rejected(self):
        # `/dev/fd/abc` is not a real FD reference — don't allowlist it.
        self.assertFalse(guard.is_allowed_device("/dev/fd/abc"))
        self.assertFalse(guard.is_allowed_device("/dev/fd/"))

    def test_other_dev_paths_rejected(self):
        # Only the explicit allowlist bypasses — `/dev/sda1` etc. still go
        # through the workspace check.
        self.assertFalse(guard.is_allowed_device("/dev/sda1"))
        self.assertFalse(guard.is_allowed_device("/dev/null.bak"))
        self.assertFalse(guard.is_allowed_device("dev/null"))  # relative


class SessionTmpPathTests(unittest.TestCase):
    """Per-session allow for Claude Code's own task-output scratch (Q21)."""

    def setUp(self):
        self.root = guard.claude_tmp_root()
        self.sess = "11111111-2222-3333-4444-555555555555"
        # A realistic per-session task-output path under the temp root.
        self.path = os.path.join(
            self.root, "-Users-me-proj", self.sess, "tasks", "abc.output")

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX-only layout")
    def test_claude_tmp_root_is_realpath_of_uid_dir(self):
        self.assertEqual(
            self.root, os.path.realpath("/tmp/claude-%d" % os.getuid()))

    @unittest.skipIf(hasattr(os, "getuid"), "Windows-only layout")
    def test_claude_tmp_root_is_realpath_of_temp_claude_dir(self):
        # No per-UID suffix on Windows: the per-user temp dir already scopes it.
        self.assertEqual(
            self.root,
            os.path.realpath(os.path.join(tempfile.gettempdir(), "claude")))

    def test_current_session_path_allowed(self):
        self.assertTrue(
            guard.is_session_tmp_path(self.path, self.sess, self.root))

    def test_temp_root_itself_allowed_for_session(self):
        # The root with the session segment somewhere below it is the only
        # match; the bare root has no session segment, so it is not allowed.
        self.assertFalse(
            guard.is_session_tmp_path(self.root, self.sess, self.root))

    def test_other_session_path_not_allowed(self):
        other = "99999999-8888-7777-6666-555555555555"
        self.assertFalse(
            guard.is_session_tmp_path(self.path, other, self.root))

    def test_empty_session_id_disables_allow(self):
        self.assertFalse(guard.is_session_tmp_path(self.path, "", self.root))

    def test_path_outside_temp_root_not_allowed(self):
        # Even though the session id appears as a segment, the path is not under
        # the temp root, so it is not allowed.
        outside = "/var/data/%s/x.output" % self.sess
        self.assertFalse(
            guard.is_session_tmp_path(outside, self.sess, self.root))

    def test_sibling_root_prefix_not_matched(self):
        # `/tmp/claude-501-evil/...` must not match `/tmp/claude-501` via a
        # naive prefix check — the os.sep boundary guards against it.
        sibling = self.root + "-evil/" + self.sess + "/x"
        self.assertFalse(
            guard.is_session_tmp_path(sibling, self.sess, self.root))


class SessionProjectDirTests(unittest.TestCase):
    """claude_session_project_dir() scan for same-project sibling scratch (#61).

    Uses a throwaway temp dir as the scan root (the function takes it as a
    parameter), so nothing touches the real Claude temp root."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.sess = "11111111-2222-3333-4444-555555555555"
        self.slug = "-Users-me-proj"
        self.proj = os.path.join(self.root, self.slug)
        os.makedirs(os.path.join(self.proj, self.sess))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_finds_project_dir_holding_session(self):
        self.assertEqual(
            guard.claude_session_project_dir(self.sess, self.root),
            os.path.realpath(self.proj))

    def test_empty_session_id_returns_none(self):
        self.assertIsNone(guard.claude_session_project_dir("", self.root))

    def test_unknown_session_returns_none(self):
        self.assertIsNone(
            guard.claude_session_project_dir("no-such-session", self.root))

    def test_missing_root_returns_none(self):
        self.assertIsNone(
            guard.claude_session_project_dir(self.sess, self.root + "-absent"))

    def test_ignores_sibling_project_without_this_session(self):
        # A second project dir that does NOT hold this session must not match;
        # the one that holds it wins.
        other = os.path.join(self.root, "-Users-me-other")
        os.makedirs(os.path.join(other, "99999999-0000-0000-0000-000000000000"))
        self.assertEqual(
            guard.claude_session_project_dir(self.sess, self.root),
            os.path.realpath(self.proj))


class WriteModeFlagsUnitTests(unittest.TestCase):
    """Unit tests for has_write_mode_flag() (Q36): flags that flip a
    read-classified command into write mode, disabling the read-prefix
    exemption for the whole invocation."""

    def test_sed_inplace_variants(self):
        for argv in (["sed", "-i", "s/a/b/", "f"],
                     ["sed", "-i.bak", "s/a/b/", "f"],
                     ["sed", "-ni", "s/a/b/p", "f"],
                     ["sed", "--in-place", "s/a/b/", "f"],
                     ["sed", "--in-place=.bak", "s/a/b/", "f"]):
            self.assertTrue(guard.has_write_mode_flag("sed", argv), argv)

    def test_sed_read_only_forms(self):
        for argv in (["sed", "-n", "1p", "f"],
                     ["sed", "-e", "s/a/b/", "f"],
                     # After end-of-options, `-i` is a filename.
                     ["sed", "s/a/b/", "--", "-i"]):
            self.assertFalse(guard.has_write_mode_flag("sed", argv), argv)

    def test_awk_include(self):
        self.assertTrue(guard.has_write_mode_flag(
            "awk", ["awk", "-i", "inplace", "{print}", "f"]))
        self.assertTrue(guard.has_write_mode_flag(
            "awk", ["awk", "--include", "inplace", "{print}", "f"]))
        self.assertFalse(guard.has_write_mode_flag(
            "awk", ["awk", "{print}", "f"]))
        self.assertFalse(guard.has_write_mode_flag(
            "awk", ["awk", "-F:", "{print}", "f"]))

    def test_yq_and_sort(self):
        self.assertTrue(guard.has_write_mode_flag(
            "yq", ["yq", "-i", ".a = 1", "f"]))
        self.assertTrue(guard.has_write_mode_flag(
            "sort", ["sort", "-o", "out", "in"]))
        self.assertTrue(guard.has_write_mode_flag(
            "sort", ["sort", "--output=out", "in"]))
        self.assertFalse(guard.has_write_mode_flag(
            "sort", ["sort", "-r", "in"]))

    def test_unlisted_command_never_matches(self):
        self.assertFalse(guard.has_write_mode_flag("cat", ["cat", "-i"]))
        self.assertFalse(guard.has_write_mode_flag("grep", ["grep", "-i", "x", "f"]))


class AllowedReadPrefixesUnitTests(unittest.TestCase):
    """Unit tests for claude_projects_dir() and allowed_read_prefixes()."""

    def test_claude_projects_dir_under_home(self):
        cpd = guard.claude_projects_dir()
        if cpd is None:
            self.skipTest("home directory not resolvable")
        home = os.path.realpath(os.path.expanduser("~"))
        self.assertTrue(cpd.startswith(home.rstrip(os.sep) + os.sep) or cpd == home,
                        f"expected {cpd!r} under home {home!r}")
        self.assertTrue(cpd.endswith("projects") or "projects" in cpd)

    def test_allowed_read_prefixes_includes_projects_dir(self):
        cpd = guard.claude_projects_dir()
        if cpd is None:
            self.skipTest("home directory not resolvable")
        prefixes = guard.allowed_read_prefixes(os.getcwd())
        self.assertIn(cpd, prefixes)

    def test_allowed_read_prefixes_extras_via_env(self):
        fake = "/fake/read-allow-test"
        old = os.environ.get("WORKSPACE_GUARD_READ_ALLOW_PREFIXES")
        try:
            os.environ["WORKSPACE_GUARD_READ_ALLOW_PREFIXES"] = fake
            prefixes = guard.allowed_read_prefixes(os.getcwd())
        finally:
            if old is None:
                os.environ.pop("WORKSPACE_GUARD_READ_ALLOW_PREFIXES", None)
            else:
                os.environ["WORKSPACE_GUARD_READ_ALLOW_PREFIXES"] = old
        # realpath of /fake/read-allow-test on most systems = itself
        self.assertTrue(any(p.endswith("read-allow-test") for p in prefixes))

    def test_installed_skill_targets_resolves_only_symlinked_skills(self):
        # Issue 167: a skill developed in a repo and symlinked in resolves out
        # of the exempt dir. A real entry needs nothing — the dir itself covers
        # it — and a link to something that isn't a skill is a laundering slot.
        with tempfile.TemporaryDirectory() as td:
            home = os.path.realpath(td)
            skills = os.path.join(home, ".claude", "skills")
            repo = os.path.join(home, "workspace", "skills", "mine")
            os.makedirs(skills)
            os.makedirs(repo)
            open(os.path.join(repo, "SKILL.md"), "w").close()
            os.mkdir(os.path.join(skills, "bundled"))
            os.symlink(repo, os.path.join(skills, "mine"))
            os.symlink(home, os.path.join(skills, "everything"))
            self.assertEqual(guard.installed_skill_targets(home), [repo])

    def test_installed_skill_targets_without_a_skills_dir(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(guard.installed_skill_targets(td), [])

    def test_claude_projects_dir_without_home_env(self):
        # Q40: the hook runs from cmd.exe on Windows, where HOME is unset. The
        # prefix must survive that — expanduser reads USERPROFILE there, and the
        # pwd database on POSIX.
        old_home = os.environ.get("HOME")
        try:
            os.environ.pop("HOME", None)
            cpd = guard.claude_projects_dir()
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
        self.assertIsNotNone(cpd)

    def test_claude_projects_dir_unresolvable_home(self):
        # expanduser hands back a bare `~` when no home resolves at all.
        with mock.patch.object(os.path, "expanduser", return_value="~"):
            self.assertIsNone(guard.claude_projects_dir())


class TildeExpansionUnitTests(unittest.TestCase):
    """Unit tests for resolved_home() and expand_tilde() (Q19, Q43)."""

    @contextlib.contextmanager
    def _without_home_env(self):
        old = os.environ.pop("HOME", None)
        try:
            yield
        finally:
            if old is not None:
                os.environ["HOME"] = old

    def test_expand_tilde_without_home_env(self):
        # Q43: on Windows the hook runs under cmd.exe with HOME unset. Reading
        # the variable left `~/x` unexpanded, so a `~` path into the workspace
        # asked and a native tool's `~` path deferred entirely.
        with self._without_home_env():
            self.assertEqual(guard.resolved_home(), os.path.expanduser("~"))
            expanded = guard.expand_tilde("~/q43-fake-target")
            self.assertTrue(os.path.isabs(expanded), expanded)
            self.assertFalse(expanded.startswith("~"), expanded)
            self.assertTrue(expanded.endswith("q43-fake-target"), expanded)
            self.assertTrue(os.path.isabs(guard.expand_tilde("~")))

    def test_native_path_with_tilde_resolves_without_home_env(self):
        # Same regression on the native-tool side: an unexpanded `~` is treated
        # as unresolvable and defers to builtin permissions, so the path went
        # unchecked. It must resolve instead.
        with self._without_home_env():
            p = guard.resolve_native_path("~/q43-fake-target", os.getcwd())
        self.assertIsNotNone(p)
        self.assertTrue(os.path.isabs(p), p)

    def test_expand_tilde_leaves_out_of_scope_prefixes(self):
        # `~user` needs a pwd lookup and `~+`/`~-` need dir-stack state; both
        # stay unexpanded so the caller keeps the runtime-expanded ask.
        for tok in ("~someuser/x", "~+/x", "~-", "~+", "foo~bak"):
            self.assertEqual(guard.expand_tilde(tok), tok)

    def test_expand_tilde_unresolvable_home(self):
        # expanduser hands back a bare `~` when no home resolves at all.
        with mock.patch.object(os.path, "expanduser", return_value="~"):
            self.assertIsNone(guard.resolved_home())
            self.assertEqual(guard.expand_tilde("~/x"), "~/x")
            self.assertEqual(guard.expand_tilde("~"), "~")


class MsysPathFormTests(unittest.TestCase):
    """Q52: a leading-slash path is read through Git Bash's mount table.

    The expectations are the table measured on a windows-latest runner (Git
    2.55, MSYSTEM=MINGW64) via `cygpath -w`, not a reading of the MSYS source.
    `msys_to_native` is a pure string rewrite, so these run on every platform
    with the Windows discriminator patched on; the integration is covered by
    MsysPathFormWindowsTests, which only means anything on Windows.
    """

    FAKE_ROOT = r"C:\Program Files\Git"

    @contextlib.contextmanager
    def _on_windows(self, root=FAKE_ROOT, tmp=r"C:\Users\me\AppData\Local\Temp"):
        with mock.patch.object(guard, "DRIVE_PATHS", True), \
                mock.patch.object(guard, "msys_root", return_value=root), \
                mock.patch.object(guard, "msys_tmp", return_value=tmp):
            yield

    def _expect(self, cases, **kw):
        with self._on_windows(**kw):
            for raw, want in cases.items():
                self.assertEqual(guard.msys_to_native(raw), want, raw)

    def test_drive_forms(self):
        # `C: on /c` — the cygdrive prefix is `/`, and it applies to any single
        # letter, including drives that don't exist (`/x/y` -> `X:\y`).
        self._expect({
            "/c": "C:/",
            "/c/": "C:/",
            "/c/Users/foo": "C:/Users/foo",
            "/C/Users/foo": "C:/Users/foo",
            "/d/a/proj": "D:/a/proj",
            "/x/y": "X:/y",
        })

    def test_tmp_is_the_usertemp_mount(self):
        # `<%TMP%> on /tmp type usertemp` — NOT <root>/tmp. This is the mount
        # that made the host-temp `deny` fire on the right path.
        self._expect({
            "/tmp": r"C:\Users\me\AppData\Local\Temp",
            "/tmp/x": r"C:\Users\me\AppData\Local\Temp/x",
        })

    def test_bin_is_its_own_mount(self):
        # `C:/Program Files/Git/usr/bin on /bin` — one level deeper than the
        # `/` rule would put it.
        self._expect({
            "/bin": r"C:\Program Files\Git/usr/bin",
            "/bin/bash": r"C:\Program Files\Git/usr/bin/bash",
        })

    def test_everything_else_hangs_off_the_root(self):
        self._expect({
            "/etc/passwd": r"C:\Program Files\Git/etc/passwd",
            "/usr/bin/env": r"C:\Program Files\Git/usr/bin/env",
            "/var/tmp/x": r"C:\Program Files\Git/var/tmp/x",
            "/home/me": r"C:\Program Files\Git/home/me",
            # No WSL or cygdrive mount: these are ordinary directories.
            "/mnt/c/foo": r"C:\Program Files\Git/mnt/c/foo",
        })

    def test_untouched_forms(self):
        # Only a leading slash is ambiguous; a native path, a relative path and
        # a `~` that expand_tilde already resolved all pass straight through.
        self._expect({
            r"C:\ws\in.txt": r"C:\ws\in.txt",
            "notes.txt": "notes.txt",
            "../sib/x": "../sib/x",
            "": "",
        })

    def test_no_git_bash_leaves_non_drive_paths_alone(self):
        # Without a locatable root the guard keeps its pre-Q52 drive-relative
        # reading rather than inventing one: an over-prompt, never an allow.
        # Drive and /tmp forms need no root and still resolve.
        self._expect({
            "/etc/passwd": "/etc/passwd",
            "/bin/bash": "/bin/bash",
            "/c/Users/foo": "C:/Users/foo",
            "/tmp/x": r"C:\Users\me\AppData\Local\Temp/x",
        }, root=None)

    def test_posix_is_untouched(self):
        # The discriminator is drive resolution, so on POSIX — where these are
        # real paths — nothing is rewritten.
        with mock.patch.object(guard, "DRIVE_PATHS", False):
            for raw in ("/c/Users/foo", "/tmp/x", "/etc/passwd", "/bin/bash"):
                self.assertEqual(guard.msys_to_native(raw), raw)


class MsysRootDiscoveryTests(unittest.TestCase):
    """Q52: locating Git Bash's `/` from the hook's own (cmd.exe) environment.

    `where.exe bash` on a stock windows-latest runner returns Git's bash first
    and `C:\\Windows\\System32\\bash.exe` — the WSL launcher — second. Without
    Git for Windows only the latter is on PATH, so the marker check is what
    keeps `/etc/passwd` from being reported under `C:\\Windows`.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(setattr, guard, "_msys_root_cached", ())
        self.root = os.path.join(self._tmp.name, "Git")
        os.makedirs(os.path.join(self.root, "usr", "bin"))
        os.makedirs(os.path.join(self.root, "bin"))
        os.makedirs(os.path.join(self.root, "cmd"))
        for p in (("usr", "bin", "bash.exe"), ("bin", "bash.exe"),
                  ("cmd", "git.exe")):
            open(os.path.join(self.root, *p), "w").close()

    def _root_from(self, bash=None, git=None, env=None):
        guard._msys_root_cached = ()
        with mock.patch.object(guard.shutil, "which",
                               side_effect=lambda n: {"bash": bash, "git": git}.get(n)), \
                mock.patch.dict(os.environ,
                                {"CLAUDE_CODE_GIT_BASH_PATH": env} if env else {},
                                clear=False):
            if not env:
                os.environ.pop("CLAUDE_CODE_GIT_BASH_PATH", None)
            return guard.msys_root()

    def test_found_from_each_candidate_depth(self):
        # bin/bash.exe, usr/bin/bash.exe and cmd/git.exe sit at different
        # depths; the ancestor walk lands on the same root from all three.
        self.assertEqual(
            self._root_from(bash=os.path.join(self.root, "bin", "bash.exe")),
            self.root)
        self.assertEqual(
            self._root_from(bash=os.path.join(self.root, "usr", "bin", "bash.exe")),
            self.root)
        self.assertEqual(
            self._root_from(git=os.path.join(self.root, "cmd", "git.exe")),
            self.root)

    def test_explicit_git_bash_path_wins(self):
        self.assertEqual(
            self._root_from(env=os.path.join(self.root, "bin", "bash.exe")),
            self.root)

    def test_marker_rejects_a_non_msys_bash(self):
        # The WSL launcher's shape: no usr/bin/bash.exe anywhere above it.
        wsl = os.path.join(self._tmp.name, "Windows", "System32")
        os.makedirs(wsl)
        open(os.path.join(wsl, "bash.exe"), "w").close()
        self.assertIsNone(self._root_from(bash=os.path.join(wsl, "bash.exe")))

    def test_no_bash_at_all(self):
        self.assertIsNone(self._root_from())

    def test_result_is_cached(self):
        first = self._root_from(bash=os.path.join(self.root, "bin", "bash.exe"))
        self.assertEqual(first, self.root)
        # A second call must not re-scan PATH: which() raising proves it didn't.
        with mock.patch.object(guard.shutil, "which",
                               side_effect=AssertionError("re-scanned PATH")):
            self.assertEqual(guard.msys_root(), self.root)


def run_hook(cmd, cwd, project_dir=None, permission_mode=None, session_id=None,
             env_extra=None, tool_name=None, transcript_path=None):
    """Invoke the hook as a subprocess. Returns parsed JSON or None on defer.

    `env_extra` overrides/adds environment variables for the subprocess — used
    to exercise `$TMPDIR` resolution and the `WORKSPACE_GUARD_TMP_*` config
    knobs. A value of None deletes the key from the inherited environment so a
    test can clear an inherited `$TMPDIR`.

    `tool_name` is omitted from the payload unless given, which is the shape
    every existing caller sends and routes to Bash handling. Pass it to reach
    another frontend, or to assert two frontends agree."""
    env = os.environ.copy()
    env["CLAUDE_PROJECT_DIR"] = project_dir or cwd
    for k, v in (env_extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    data = {"tool_input": {"command": cmd}, "cwd": cwd}
    if tool_name is not None:
        data["tool_name"] = tool_name
    if permission_mode is not None:
        data["permission_mode"] = permission_mode
    if session_id is not None:
        data["session_id"] = session_id
    if transcript_path is not None:
        data["transcript_path"] = transcript_path
    payload = json.dumps(data)
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"hook exited {result.returncode}; stderr={result.stderr!r}"
        )
    out = result.stdout.strip()
    return json.loads(out) if out else None


class HookEndToEndTests(unittest.TestCase):
    """Decisions emitted by the script for full command lines."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, *, cwd=None, project_dir=None,
                  permission_mode=None, session_id=None):
        out = run_hook(cmd, cwd or self.workspace, project_dir=project_dir,
                       permission_mode=permission_mode, session_id=session_id)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def _defer(self, cmd, *, cwd=None, project_dir=None):
        out = run_hook(cmd, cwd or self.workspace, project_dir=project_dir)
        self.assertIsNone(out, f"expected defer for {cmd!r}; got {out!r}")

    # --- workspace files allow ----------------------------------------------

    def test_cat_workspace_file_allow(self):
        self._decision("cat in.txt", "allow")

    def test_grep_workspace_file_allow(self):
        self._decision("grep PAT in.txt", "allow")

    def test_sed_workspace_file_allow(self):
        self._decision("sed 's/a/b/' in.txt", "allow")

    # --- Q328: files a sed script names --------------------------------------

    def test_sed_script_file_commands_ask(self):
        for cmd, path in (
                ("sed '/x/w /q328-fake/leak' in.txt", "/q328-fake/leak"),
                ("sed -e '/x/w /q328-fake/leak' in.txt", "/q328-fake/leak"),
                ("sed -i '' 's/x/y/w /q328-fake/leak' in.txt", "/q328-fake/leak"),
                ("sed -i '' -e '/x/r /q328-fake/secret' in.txt", "/q328-fake/secret"),
                ("sed -n '/x/W /q328-fake/leak' in.txt", "/q328-fake/leak"),
                ("sed '1R /q328-fake/secret' in.txt", "/q328-fake/secret"),
                ("sed -ne 's/a/b/' -e '1{s/x/y/gpw /q328-fake/leak\n}' in.txt",
                 "/q328-fake/leak"),
                ("sed --expr='$r /q328-fake/secret' in.txt", "/q328-fake/secret"),
                # BSD sed lets a bracket expression hide the delimiter.
                ("sed -n 's/[/]/X/w /q328-fake/leak' in.txt", "/q328-fake/leak"),
                # BSD's `-i` takes the next word as its suffix, so this is the script.
                ("sed -i -e '/x/w /q328-fake/leak' in.txt", "/q328-fake/leak")):
            with self.subTest(cmd=cmd):
                out = self._decision(cmd, "ask")
                self.assertIn(path, out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_sed_script_without_a_file_command_allows(self):
        for cmd in ("sed 's/a/b/' in.txt", "sed -n '/w/p' in.txt",
                    "sed -n '$p' in.txt", "sed ':a;N;$!ba;s/\\n/ /g' in.txt",
                    "sed 'y/rw/wr/' in.txt", "sed -i 's/a/b/' in.txt",
                    "sed -i .bak 's/a/b/' in.txt", "sed '1a\\\nw /q328-fake/no' in.txt",
                    "sed -n 's/x/y/w out.txt' in.txt"):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "allow")

    def test_sed_execute_command_withholds_the_allow(self):
        for cmd in ("sed '1e date' in.txt", "sed 's/x/date/e' in.txt"):
            with self.subTest(cmd=cmd):
                self._defer(cmd)

    # --- Q335: a sed script completed by an expansion ------------------------

    def test_sed_script_reads_the_literal_a_variable_splices_in(self):
        # macOS and GNU sed both created the `w` file for these two shapes. The
        # values hold a space, so they are no path literal, but inside double
        # quotes bash splices exactly this text into the script.
        for cmd, path in (
                ("b='x/w /etc/q335-fake;s/q'; sed \"s/a/$b/\" in.txt",
                 "/etc/q335-fake;s/q/"),
                ("prog='w /etc/q335-fake'; sed \"$prog\" in.txt", "/etc/q335-fake"),
                ("for b in x/w/etc/q335-fake y; do sed \"s/a/$b/\" in.txt; done",
                 "/etc/q335-fake/")):
            with self.subTest(cmd=cmd):
                out = self._decision(cmd, "ask")
                self.assertIn(path, out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_sed_script_expansion_that_is_not_a_plain_name_denies(self):
        # Each puts literal command text into the script without a `NAME=` the
        # hook reads; review measured the first six writing a file on bash 5.3
        # and macOS sed.
        for cmd, word in (
                ("sed \"${u:-w /etc/q335-fake}\" in.txt", "${u:-w /etc/q335-fake}"),
                ("echo 'w /etc/q335-fake'; sed \"$_\" in.txt", "$_"),
                ("set -- 'w /etc/q335-fake'; sed \"$1\" in.txt", "$1"),
                ("f() { sed \"$1\" in.txt; }; f 'w /etc/q335-fake'", "$1"),
                ("[[ 'w /etc/q335-fake' =~ .* ]]; sed \"$BASH_REMATCH\" in.txt",
                 "$BASH_REMATCH"),
                ("p='w /etc/q335-fake'; n=p; sed \"${!n}\" in.txt", "${!n}"),
                ("sed \"$(cat in.txt)\" in.txt", "$(cat in.txt)"),
                ("sed \"s/a/`cat in.txt`/\" in.txt", "s/a/`cat in.txt`/")):
            with self.subTest(cmd=cmd):
                out = self._decision(cmd, "deny")
                self.assertIn("sed script built from a value the hook cannot "
                              "read: " + word,
                              out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_sed_script_name_bound_but_not_substituted_denies(self):
        # Review found each of these missing the literal maps by a different
        # route, and bash 5.3 with macOS sed wrote the file for all but the
        # GNU-only `--expression=`.
        for cmd, word in (
                ("p='w /etc/q335-fake'; sed -e\"$p\" in.txt", "$p"),
                ("p='w /etc/q335-fake'; sed --expression=\"$p\" in.txt", "$p"),
                ("for p in w/etc/q335-fake; do sed -e\"$p\" in.txt; done", "$p"),
                ("{ p='w /etc/q335-fake'; sed \"$p\" in.txt; }", "$p"),
                ("(p='w /etc/q335-fake'; sed \"$p\" in.txt)", "$p"),
                ("a=('w /etc/q335-fake'); sed \"$a\" in.txt", "$a"),
                ("p='w /etc/q335-fake'; sed \"$p\"x in.txt", "$px"),
                ("p='w /etc/q335-fake'; q=$p; sed \"$q\" in.txt", "$q"),
                ("declare p='w /etc/q335-fake'; sed \"$p\" in.txt", "$p"),
                ("printf -v p 'w /etc/q335-fake'; sed \"$p\" in.txt", "$p"),
                ("p='w /etc/q335-fake'; sed \"$p\"\"x\" in.txt", "$px"),
                ("p='w /etc/q335-fake'; sed \"$p\"$'x' in.txt", "$px"),
                ("p='w /etc/q335-fake'; sed \"$p\"$''x in.txt", "$px"),
                ("for f in *.txt; do sed \"$f\"x in.txt; done", "$fx"),
                # A substitution that starts the value is not the whole of it,
                # and `$((…))` arithmetic is never a command's output.
                ("p=$(true)'w /etc/q335-fake'; sed \"$p\" in.txt", "$p"),
                ("p=\"$(true)w /etc/q335-fake\"; sed \"$p\" in.txt", "$p"),
                ("p=`true`'w /etc/q335-fake'; sed \"$p\" in.txt", "$p"),
                ("p=$((1))'w /etc/q335-fake'; sed \"$p\" in.txt", "$p"),
                ("p=$(true); printf -v p 'w /etc/q335-fake'; sed \"$p\" in.txt",
                 "$p")):
            with self.subTest(cmd=cmd):
                out = self._decision(cmd, "deny")
                self.assertIn("sed script built from a value the hook cannot "
                              "read: " + word,
                              out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_sed_script_expansion_it_can_read_allows(self):
        # The commonest seds there are: a name the string never sets, a literal
        # it sets, and a script wholly in single quotes, which expands nothing.
        for cmd in ("sed \"s/$old/$new/g\" in.txt", "sed -n '$p' in.txt",
                    "x=1; sed -n '$p' in.txt", "p=$(cat in.txt); sed -n '$p' in.txt",
                    "old=a; new=b; sed \"s/$old/$new/g\" in.txt",
                    "b='x/w out.txt'; sed \"s/a/$b/\" in.txt",
                    "sed \"s|$HOME|~|\" in.txt", "sed \"1,$((n+1))d\" in.txt",
                    "sed -n $((n+1))p in.txt", "sed \"s/a/$$/\" in.txt",
                    "for b in x y; do sed \"s/a/$b/\" in.txt; done",
                    # A value from `$(…)` or `read` is not read (README,
                    # Limitations), so the commonest of them stays allowed.
                    "a=$(cat in.txt) && sed -i '' \"s/^rank: .*/rank: $a/\" in.txt",
                    "while read v; do sed \"s/x/$v/\" in.txt; done < in.txt",
                    "p=\"$(cat in.txt)\"; sed \"s/a/$p/\" in.txt",
                    "p=`cat in.txt`; sed \"s/a/$p/\" in.txt",
                    "p='w x'; sed -n '$p' in.txt",
                    # A longer name that merely starts with a bound one.
                    "for f in *.txt; do sed -i '' \"s/$from/$to/\" \"$f\"; done",
                    "for f in in.txt; do sed -i '' \"s/x/$foo/\" \"$f\"; done",
                    "v=1.2.3; sed -i '' \"s/$v/$ver/\" in.txt"):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "allow")

    # --- Q334: files an awk program opens ------------------------------------

    def test_awk_program_literal_targets_ask(self):
        # Each program wrote or read its file on macOS awk, gawk 5.2.1 or mawk
        # 1.3.4 with a relative name; here the name is moved outside the root.
        F = "/q334-fake/x"
        for cmd, paths in (
                ("awk '{print > \"%s\"}' in.txt" % F, [F]),
                ("awk '{print $1 >> \"%s\"}' in.txt" % F, [F]),
                ("awk 'BEGIN{printf(\"%%s\\n\", 1) > \"%s\"}'" % F, [F]),
                ("awk 'BEGIN{getline l < \"%s\"}' in.txt" % F, [F]),
                ("awk 'BEGIN{while ((getline l < \"%s\") > 0) n++}'" % F, [F]),
                ("awk 'BEGIN{getline $2 < \"%s\"}'" % F, [F]),
                ("gawk '@include \"%s\"' in.txt" % F, [F]),
                # Every awk measured concatenates a print target.
                ("awk '{print > \"/q334-fake/a\" \"b\"}' in.txt", ["/q334-fake/ab"]),
                ("awk '{print > (\"/q334-fake/a\" \"b\")}' in.txt", ["/q334-fake/ab"]),
                # macOS awk reads `< \"i\" \"n\"` as `in`, gawk and mawk as `i`.
                ("awk 'BEGIN{getline l < \"/q334-fake/i\" \"n\"}'",
                 ["/q334-fake/i", "/q334-fake/in"]),
                ("awk 'BEGIN{print 1 > \"\\057q334-fake\\057x\"}'", [F]),
                ("awk 'BEGIN{print 1 > \"\\x2fq334-fake\\x2fx\"}'", [F]),
                ("awk 'BEGIN{print 1 > \"/q334-fake/x\\0tail\"}'", [F]),
                # macOS awk and gawk drop an unknown escape's backslash; mawk keeps it.
                ("awk 'BEGIN{print 1 > \"/q334-fake/q\\qz\"}'",
                 ["/q334-fake/qqz", "/q334-fake/q\\qz"])):
            with self.subTest(cmd=cmd):
                reason = self._decision(cmd, "ask")[
                    "hookSpecificOutput"]["permissionDecisionReason"]
                for path in paths:
                    self.assertIn(path, reason)

    def test_awk_lexer_finds_a_redirect_past_a_regex(self):
        # Reviewer C's shapes: a lexer that took the first `/` as a division,
        # or ended the print at the newline, hid the redirect from the hook, and
        # the awk named wrote the file. A `\"` or `#` in the regex is what a
        # misreading turns into a string or a comment. The target is spelled
        # with octal escapes, since a `/` would end a misread regex early.
        L = "\\057q334-fake\\057L"
        for cmd, wrote_on in (
                ('BEGIN { if (1) /"/ ; print "x" > "%s" ; y = /"/ }', "macOS, gawk"),
                ('BEGIN { if (1) /#/ ; print "x" > "%s"\n}', "macOS, gawk"),
                ('BEGIN { while (0) /"/ ; print "x" > "%s" ; y = /"/ }', "macOS, gawk"),
                ('BEGIN { for (;0;) /"/ ; print "x" > "%s" ; y = /"/ }', "macOS, gawk"),
                ('BEGIN { if (1)\n/"/ ; print "x" > "%s" ; y = /"/ }', "macOS, gawk"),
                ('BEGIN { if (0) z = 1; else /"/ ; print "x" > "%s" ; y = /"/ }', "all"),
                ('BEGIN { do /"/ ; while (0); print "x" > "%s"; y = /"/ }', "all"),
                ('BEGIN { exit /"/ } END { print "x" > "%s" ; y = /"/ }', "all"),
                ('function f() { return /"/ } BEGIN { print "x" > "%s"; z = /"/ }', "all"),
                ('BEGIN { y = x++ / 2; print "x" > "%s"; z = 1 / 2 }', "macOS, gawk"),
                ('BEGIN { y = x-- / 2; print "x" > "%s"; z = 1 / 2 }', "macOS, gawk"),
                ('BEGIN { y = getline / 2; print "x" > "%s"; z = 1 / 2 }', "all"),
                ('BEGIN { print "x",\n"y" > "%s" }', "all"),
                ('BEGIN { print "x" &&\n1 > "%s" }', "all"),
                ('BEGIN { print 0 ||\n1 > "%s" }', "all"),
                ('BEGIN { print 1 ?\n"a" : "b" > "%s" }', "gawk"),
                ('BEGIN { print "x" \\\n> "%s" }', "all"),
                ('BEGIN { if ("a/b" ~ /[/]/) print "x" > "%s" }', "gawk, mawk"),
                # A string or regex whose text is `,` or `do` continues nothing.
                ('BEGIN { x = ","\n/"/ ; print "x" > "%s" ; y = /"/ }', "all"),
                ('BEGIN { x = "do"\n/"/ ; print "x" > "%s" ; y = /"/ }', "all"),
                ('BEGIN { y = $0 ~ /,/\n/"/ ; print "x" > "%s" ; z = /"/ }', "all")):
            cmd = "awk %s in.txt" % shlex.quote(cmd % L)
            with self.subTest(cmd=cmd, wrote_on=wrote_on):
                self.assertIn("Outside-workspace path(s): /q334-fake/L",
                              self._decision(cmd, "ask")[
                                  "hookSpecificOutput"]["permissionDecisionReason"])

    def test_awk_target_it_cannot_name_asks(self):
        # A data-named target has no literal rewrite, so a person decides.
        for cmd, shown in (
                ("awk '{print > $1 \".txt\"}' in.txt", '$1 ".txt"'),
                ("awk -v out=x '{print > out}' in.txt", "out"),
                ("awk 'BEGIN{getline l < f}' in.txt", "f"),
                ("awk 'BEGIN{getline l < \"/q334-fake/\" f}' in.txt", '"/q334-fake/" f'),
                ("awk 'BEGIN{print 1 > \"\\x2fab\"}' in.txt", '"\\x2fab"'),
                ("awk 'BEGIN{print 1 > \"/q334-fake/x' in.txt", "BEGIN{print"),
                # mawk reads a second `>` as a comparison and writes a file named 0.
                ("awk 'BEGIN{print > \"a\" > \"b\"}' in.txt", '"a" > "b"'),
                # ARGV and ARGC name the files awk reads next.
                ("awk 'BEGIN{ARGV[1] = \"/q334-fake/x\"; ARGC = 2} {print}'", "ARGV[1]"),
                ("awk 'BEGIN{ARGC++} {print}' in.txt", "ARGC"),
                ("awk 'BEGIN{split(\"a b\", ARGV)} {print}' in.txt", "ARGV"),
                # The array handed over whole is filled where the hook cannot see.
                ("awk 'function f(a) { a[1] = \"/q334-fake/x\" } BEGIN { f(ARGV) }"
                 " {print; exit}' in.txt", "ARGV"),
                ("gawk 'BEGIN{match(\"x\", /(.*)/, ARGV)} {print}' in.txt", "ARGV"),
                ("gawk 'BEGIN{t[1] = \"x\"; asort(t, ARGV)} {print}' in.txt", "ARGV"),
                ("gawk 'BEGIN{SYMTAB[\"ARGV\"][1] = \"x\"} {print}' in.txt", "SYMTAB"),
                # A program completed by a value the hook does not read (D2).
                ("p='{print > \"/q334-fake/x\"}'; awk \"$p\" in.txt", "$p"),
                ("pat='/ {print > \"../x\"} /'; awk \"/$pat/\" in.txt", "/$pat/"),
                ("awk \"${p:-1}\" in.txt", "${p:-1}"),
                ("awk \"$_\" in.txt", "$_"),
                # The cost of reading no value in: a loop's literals ask too.
                ("for t in a b; do awk \"/^func $t/\" in.txt; done", "/^func $t/")):
            with self.subTest(cmd=cmd):
                reason = self._decision(cmd, "ask")[
                    "hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("awk program opens a file the hook cannot name: ", reason)
                self.assertIn(shown, reason)

    def test_awk_program_that_runs_a_command_withholds_the_allow(self):
        for cmd in ("awk 'BEGIN{system(\"true\")}' in.txt",
                    "awk 'BEGIN{system (\"true\")}' in.txt",
                    "awk 'BEGIN{system \\\n(\"true\")}' in.txt",
                    "awk '{print | \"sort\"}' in.txt",
                    "awk 'BEGIN{\"date\" | getline d}' in.txt",
                    "gawk 'BEGIN{print |& \"cat\"}' in.txt",
                    "gawk '@load \"rwarray\"' in.txt",
                    "gawk 'BEGIN{f = \"system\"; @f(\"true\")}' in.txt"):
            with self.subTest(cmd=cmd):
                self._defer(cmd)

    def test_awk_program_that_opens_nothing_outside_allows(self):
        for cmd in ("awk '{print $1}' in.txt", "awk -F: '$3 > 100 {print}' in.txt",
                    "awk '{if ($1 > 2) print $1}' in.txt", "awk 'NR>1' in.txt",
                    "awk '{print ($1 > 2)}' in.txt",
                    "awk '{printf \"%s > %s\\n\", $1, $2}' in.txt",
                    "awk '/a>b/' in.txt", "awk '{sum += $2} END {print sum / NR}' in.txt",
                    "awk '{print > \"out.txt\"}' in.txt",
                    "awk '{print $1 >> \"log.txt\"}' in.txt",
                    "awk '{print > \"/dev/stderr\"}' in.txt",
                    "awk '{print > \"a\" \"b\"}' in.txt",
                    "awk '{a[$1]++} END {for (k in a) print k > \"counts.txt\"}' in.txt",
                    "awk 'BEGIN {while ((getline l < \"in.txt\") > 0) n++; print n}'",
                    "awk 'BEGIN{for (i = 1; i < ARGC; i++) print ARGV[i]}' in.txt",
                    "awk 'BEGIN{for (k in ARGV) n++} {print}' in.txt",
                    "awk 'BEGIN{delete ARGV[1]} {print}' in.txt",
                    "awk 'FNR==NR{a[$1]; next} $1 in a' in.txt in.txt",
                    "awk 'BEGIN{x = /\"/ ; print \"x\" > \"o\" ; y = /\"/}' in.txt",
                    # A `$1` in double quotes is the escaped field `\\$1`, which
                    # the token cannot tell from bash's (Q391).
                    "awk \"{print \\$3}\" in.txt", "awk \"/$pat/\" in.txt",
                    "awk \"{print \\\"$HOME\\\"}\" in.txt",
                    "ps aux | awk '{print $2}'"):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "allow")

    # --- Q232: the token after `sed -i ''` -----------------------------------
    # BSD sed reads it as the script and GNU sed as a file. Where Q328's parser
    # reads it as a script naming no file and running nothing, an outside
    # verdict on it becomes a deny with the `-e` rewrite; every other script
    # keeps the outside ask. The ask shapes below each got past a regex.

    def _sed_script_deny(self, cmd, token):
        out = self._decision(cmd, "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(f"sed script read as a path: {token}.", reason)
        self.assertIn("sed -i '' -e SCRIPT FILE", reason)
        return reason

    def _sed_keeps_its_ask(self, cmd, token, expected="ask"):
        # Since Q328 the reason can also name the script's own `w`/`r` file,
        # so the token is one entry of the list rather than all of it. Windows
        # shows each entry as `token -> resolved`.
        out = self._decision(cmd, expected)
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        listed = reason.split("Outside-workspace path(s): ", 1)[1].split(". Fix:")[0]
        self.assertIn(token, [e.split(" -> ", 1)[0] for e in listed.split(", ")])

    def test_sed_address_script_after_empty_suffix_denies_with_the_e_rewrite(self):
        # The row's measurement: macOS reads `/^#/d` as the script, the hook
        # as an absolute path, and the prompt asked about a "path".
        for cmd, token in (("sed -i '' '/^#/d' in.txt", "/^#/d"),
                           ("sed -ni '' '/^#/p' in.txt", "/^#/p")):
            with self.subTest(cmd=cmd):
                reason = self._sed_script_deny(cmd, token)
                self.assertNotIn("Outside-workspace", reason)

    def test_sed_bsd_e_form_allows(self):
        self._decision("sed -i '' -e '/^#/d' in.txt", "allow")

    def test_sed_relative_token_after_empty_suffix_is_unchanged(self):
        # Resolves inside the root, so nothing blocks and the verdict is allow.
        self._decision("sed -i '' 's/a/b/' in.txt", "allow")

    def test_sed_script_that_names_a_file_keeps_its_ask(self):
        # Before Q328 the hook read no filename inside an `-e` script, so a rule
        # steering these to the `-e` form would have allowed the write.
        for script in ("/x/w /q232-fake/leak", "/x/r /q232-fake/secret",
                       "/x/W /q232-fake/leak", "/x/R /q232-fake/secret"):
            with self.subTest(script=script):
                self._sed_keeps_its_ask(f"sed -i '' '{script}' in.txt", script)

    def test_sed_s_command_writing_a_file_keeps_its_ask(self):
        # Stripping `/…/` pairs left to right mis-pairs an `s` command's
        # delimiters: `/x/s/a/b/w ../l` became `sbl`, losing the `w` flag.
        # The `w ../l` itself is judged since Q328, and from the test workspace
        # it lands in host temp, which denies.
        for script in ("/x/s/a/b/w ../l", "/x/{s/a/b/w ../m\n}", "/x/s/a/b/;w ../l",
                       "/x/{s/a/b/;w ../l\n}", "/x/s/a/b/gw ../l"):
            with self.subTest(script=script):
                self._sed_keeps_its_ask(f"sed -i '' '{script}' in.txt", script,
                                        "deny")

    def test_sed_script_that_runs_a_command_keeps_its_ask(self):
        self._sed_keeps_its_ask("sed -i '' '/x/e date' in.txt", "/x/e date")

    def test_sed_gnu_reading_of_an_outside_path_denies(self):
        # `/q232-fake/` is an address and `target` a `t` command to sed. GNU
        # runs an empty script over the file and changes nothing, so the deny
        # strands no edit; it used to ask.
        self._sed_script_deny("sed -i '' /q232-fake/target", "/q232-fake/target")

    def test_sed_only_the_slot_after_the_suffix_changes(self):
        # A genuinely outside file later in the argv keeps its own bucket.
        reason = self._sed_script_deny(
            "sed -i '' '/^#/d' in.txt /q232-fake/target", "/^#/d")
        listed = reason.split("Outside-workspace path(s): ", 1)[1].split(". Fix:")[0]
        self.assertEqual([e.split(" -> ", 1)[0] for e in listed.split(", ")],
                         ["/q232-fake/target"])

    def test_sed_unexpandable_token_after_suffix_keeps_its_reason(self):
        out = self._decision('sed -i \'\' "$f" in.txt', "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Runtime-expanded", reason)
        self.assertNotIn("sed script read as a path", reason)

    def test_jq_program_only_workspace_allow(self):
        self._decision("jq '.a/.b' in.txt", "allow")

    def test_pipe_chain_workspace_allow(self):
        self._decision("cat in.txt | grep PAT", "allow")

    # --- the hook's own parse failures deny, boundary questions ask ----------
    # A token the hook can't expand is not a security decision: the operator at
    # a prompt sees the same unexpanded string and can't resolve it either. It
    # denies with the literal rewrite so the agent fixes it in its own loop. A
    # path that genuinely resolves outside the root keeps its `ask` — including
    # when the same command carries both.

    def test_unresolvable_arg_denies_with_the_rewrite(self):
        out = self._decision("cat $TMPDIR/out.log", "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.startswith("workspace-guard: "), reason)
        self.assertIn("$TMPDIR/out.log", reason)
        self.assertIn("write the literal path", reason)
        # `VAR=./path; cmd $VAR` resolves here, but auto and acceptEdits send
        # a leading assignment chained with `;` to a permission prompt.
        self.assertNotIn("VAR=", reason)

    def test_sed_script_from_expansion_does_not_suggest_an_assignment(self):
        out = self._decision("sed \"$(cat in.txt)\" in.txt", "deny")
        self.assertNotIn("VAR=",
                         out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_untracked_relative_denies_with_the_rewrite(self):
        out = self._decision("cd $HOME && cat notes.md", "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.startswith("workspace-guard: "), reason)
        self.assertIn("give cd a literal target", reason)

    def test_a_deny_names_the_write_it_discards(self):
        # Q204: the deny refuses the whole call, so the bundled write never
        # happens. The same deny with no write is the control.
        out = self._decision("echo v > notes.md; cat $TMPDIR/out.log", "deny")
        self.assertIn("did not happen either: `> notes.md`",
                      out["hookSpecificOutput"]["permissionDecisionReason"])
        out = self._decision("cat $TMPDIR/out.log", "deny")
        self.assertNotIn("did not happen either",
                         out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_an_ask_carries_no_discarded_write_note(self):
        # An ask reaches the human, and an approved call runs the write.
        out = self._decision("echo v > notes.md; cat /q84-fake-outside/x", "ask")
        self.assertNotIn("did not happen either",
                         out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_resolved_outside_path_still_asks(self):
        # The half that must not move: a person is the only one who can answer
        # whether this file is legitimately outside the root.
        self._decision("cat /q84-fake-outside/x", "ask")

    def test_unresolvable_mixed_with_outside_denies(self):
        # A command carrying BOTH an unreadable token and a genuinely outside
        # path denies on the unreadable one. The boundary question the outside
        # path raises is still owed a human — it arrives one step later, as an
        # `ask` on a command whose every token is literal, which is the only
        # version a person at the prompt can actually judge.
        #
        # This asked while the unparsed deny keyed on `cats <= UNPARSED_CATS`,
        # which also made the rule non-monotonic: `cat $f` denied while
        # `cat $f <outside>` asked, so adding an offender softened the verdict.
        out = self._decision("cat $f /q84-fake-outside/x", "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("$f", reason)
        # The outside path is still named, so the rewrite and the boundary
        # question both reach the agent in one pass.
        self.assertIn("/q84-fake-outside/x", reason)

    def test_offender_sets_are_monotonic(self):
        # Adding an offender must never soften the verdict.
        self._decision("cat $f", "deny")
        self._decision("cat $f /q84-fake-outside/x", "deny")
        self._decision("cat /q84-fake-outside/x", "ask")

    # --- outside-workspace ask ----------------------------------------------

    def test_cat_outside_ask(self):
        out = self._decision("cat /etc/hosts", "ask")
        self.assertIn(
            "/etc/hosts",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_grep_outside_ask(self):
        self._decision("grep secret /etc/passwd", "ask")

    def test_jq_outside_ask(self):
        self._decision("jq .x /etc/hosts", "ask")

    def test_sed_pattern_file_outside_ask(self):
        # -f /etc/evil.sed -> pattern file itself is outside.
        self._decision("sed -f /etc/evil.sed in.txt", "ask")

    def test_grep_prog_suppressed_e_outside_ask(self):
        self._decision("grep -e PAT /etc/hosts", "ask")

    def test_grep_inline_eq_pattern_file_outside_ask(self):
        self._decision("grep --file=/etc/patterns in.txt", "ask")

    def test_jq_slurpfile_outside_ask(self):
        self._decision("jq --slurpfile d /etc/hosts . in.txt", "ask")

    # --- permission_mode: ask vs deny for outside paths (Q17) ----------------
    # Verified end-to-end (CLI 2.1.159): a hook `ask` blocks in both headless
    # and `bypassPermissions`, so the boundary holds regardless. In
    # `bypassPermissions` (full-auto, no human) we emit `deny` instead so the
    # model gets recoverable feedback rather than stalling on an unanswerable
    # approval prompt. Every other mode — including absent (interactive) and
    # plain headless `default`, which the hook cannot tell apart — keeps `ask`.

    def test_outside_bypass_permissions_deny(self):
        out = self._decision(
            "cat /etc/q17-fake-target", "deny",
            permission_mode="bypassPermissions",
        )
        self.assertIn(
            "/etc/q17-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_outside_default_mode_ask(self):
        self._decision("cat /etc/q17-fake-target", "ask", permission_mode="default")

    def test_outside_no_permission_mode_ask(self):
        # Field absent (interactive sessions don't always send it) -> ask.
        self._decision("cat /etc/q17-fake-target", "ask")

    def test_outside_accept_edits_ask(self):
        # Only bypassPermissions flips to deny; acceptEdits still has a human.
        self._decision("cat /etc/q17-fake-target", "ask", permission_mode="acceptEdits")

    def test_outside_plan_mode_ask(self):
        self._decision("cat /etc/q17-fake-target", "ask", permission_mode="plan")

    def test_workspace_bypass_permissions_defers(self):
        # deny only applies to outside paths, and a clean string defers rather
        # than vouching under bypassPermissions (Q407).
        out = run_hook("cat in.txt", self.workspace,
                       permission_mode="bypassPermissions")
        self.assertIsNone(out)

    def test_realpath_traversal_outside_ask(self):
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        # cwd inside workspace + `..` chain escapes via realpath.
        self._decision("cat ../../../etc/hosts", "ask", cwd=nested)

    # --- redirect capture ---------------------------------------------------

    def test_redirect_target_outside_ask(self):
        out = self._decision("cat in.txt > /etc/out.txt", "ask")
        self.assertIn(
            "/etc/out.txt",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_redirect_target_inside_allow(self):
        self._decision("cat in.txt > out.txt", "allow")

    def test_redirect_append_outside_ask(self):
        self._decision("cat in.txt >> /etc/out.txt", "ask")

    # --- fd-prefixed redirects & fd duplication (Q20) -----------------------
    # `2>file`, `2>&1`, `>&-` tokenize with the fd digit as a bare token glued
    # to nothing (shlex drops adjacency). The digit, the `>&` dup operator, and
    # the dup target (a bare fd number) must not leak as positional file args.

    def test_stderr_redirect_to_dev_null_allow(self):
        self._decision("grep PAT in.txt 2>/dev/null", "allow")

    def test_fd_dup_stderr_to_stdout_allow(self):
        self._decision("grep PAT in.txt 2>&1", "allow")

    def test_combined_redirect_and_fd_dup_allow(self):
        self._decision("grep PAT in.txt >out.txt 2>&1", "allow")

    def test_fd_close_target_allow(self):
        self._decision("grep PAT in.txt 2>&-", "allow")

    def test_fd_digit_not_leaked_after_cd_outside(self):
        # The motivating bug: after a cd-shift the leaked `2`/`>&`/`1` tokens
        # resolve against the new cwd and spuriously flag. Reading an absolute
        # in-workspace file should stay allow despite the cd.
        abs_in = os.path.join(self.workspace, "in.txt")
        self._decision(f"cd /tmp/q20-fake-dir && grep PAT {sh(abs_in)} 2>&1", "allow")

    def test_fd_prefixed_redirect_to_outside_still_ask(self):
        # Dropping the fd digit must not drop the redirect target itself.
        out = self._decision("grep PAT in.txt 2>/etc/q20-fake-out", "ask")
        self.assertIn(
            "/etc/q20-fake-out",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ampersand_redirect_to_outside_file_still_ask(self):
        # `>&file` (target isn't a bare fd) is a redirect to a file, not a dup.
        out = self._decision("grep PAT in.txt >&/etc/q20-fake-out", "ask")
        self.assertIn(
            "/etc/q20-fake-out",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ampersand_redirect_to_inside_file_allow(self):
        self._decision("grep PAT in.txt >&out.txt", "allow")

    # --- redirect targets track cd-shifts (Q16) -----------------------------
    # A redirect target attaches to the command group it appears in, so it
    # resolves against that group's cwd — a `cd` earlier in the chain shifts
    # where bash actually opens the file.

    def test_redirect_relative_target_tracks_cd_outside_ask(self):
        # The motivating bug: after `cd /etc`, the relative redirect `evil`
        # resolves to /etc/evil — outside the workspace — even though it looks
        # in-workspace at the chain's original cwd. `/dev/null` is an allowed
        # device, so only the redirect target can flag. (Uses /etc, not /tmp, so
        # the redirect-routing intent isn't entangled with the host-temp deny.)
        out = self._decision("cd /etc && cat /dev/null > evil", "ask")
        self.assertIn(
            "evil",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_redirect_relative_target_no_cd_stays_inside_allow(self):
        # Regression: without a cd, a relative redirect still resolves against
        # the original (workspace) cwd and stays allow.
        self._decision("cat /dev/null > evil", "allow")

    def test_redirect_relative_target_tracks_cd_into_workspace_allow(self):
        # cd into a workspace subdir: the relative redirect resolves inside the
        # workspace and stays allow. Reads an absolute in-workspace source so
        # only the redirect routing is under test.
        os.mkdir(os.path.join(self.workspace, "sub"))
        abs_in = os.path.join(self.workspace, "in.txt")
        self._decision(f"cd sub && cat {sh(abs_in)} > out.txt", "allow")

    def test_fd_prefixed_redirect_target_tracks_cd_outside_ask(self):
        # fd-prefix popping must route the surviving target into the post-cd
        # group: `2>err.log` after `cd /etc` writes /etc/err.log (outside).
        abs_in = os.path.join(self.workspace, "in.txt")
        out = self._decision(f"cd /etc && grep PAT {sh(abs_in)} 2>err.log", "ask")
        self.assertIn(
            "err.log",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ampersand_redirect_file_target_tracks_cd_outside_ask(self):
        # `>&file` (DUP operator, target is a filename not an fd) routes into
        # the post-cd group too: /etc/dup.out is outside.
        abs_in = os.path.join(self.workspace, "in.txt")
        out = self._decision(f"cd /etc && grep PAT {sh(abs_in)} >&dup.out", "ask")
        self.assertIn(
            "dup.out",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_here_string_after_cd_not_routed_as_redirect_allow(self):
        # `<<<` here-string content is stdin data, not a redirect target — it
        # must stay skipped even after a cd, so a path-like here-string body
        # doesn't spuriously flag. Absolute in-workspace source stays allow.
        abs_in = os.path.join(self.workspace, "in.txt")
        self._decision(f'cd /tmp && cat {sh(abs_in)} <<<"/etc/foo"', "allow")

    def test_top_level_redirect_still_outside_ask(self):
        # Regression: a top-level (no-cd) absolute redirect target is still
        # checked — the per-group routing didn't drop the common case.
        self._decision("cat in.txt > /etc/q16-fake-target", "ask")

    # --- shell expansions (Q5) ----------------------------------------------

    def test_tilde_path_outside_ask(self):
        # Q19: `~/...` is expanded to $HOME, which is outside this tempdir
        # workspace, so it resolves outside and asks. The reason still names
        # the original `~/.ssh/id_rsa` token.
        out = self._decision("cat ~/.ssh/id_rsa", "ask")
        self.assertIn(
            "~/.ssh/id_rsa",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_tilde_user_path_outside_deny(self):
        # `~user` can't be expanded here (needs a pwd lookup) — still blocked,
        # as a deny naming the rewrite.
        self._decision("cat ~someuser/.ssh/id_rsa", "deny")

    def test_dollar_var_path_outside_deny(self):
        out = self._decision("cat $HOME/.aws/credentials", "deny")
        self.assertIn(
            "$HOME/.aws/credentials",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_quoted_dollar_var_outside_deny(self):
        # Double quotes preserve `$` expansion in bash; shlex strips the
        # quotes but the literal `$HOME` remains in the token. Still blocked.
        self._decision('cat "$HOME/secret"', "deny")

    def test_curly_dollar_var_outside_deny(self):
        self._decision("cat ${HOME}/secret", "deny")

    def test_redirect_to_tilde_outside_ask(self):
        self._decision("cat in.txt > ~/evil", "ask")

    def test_redirect_to_dollar_var_outside_deny(self):
        self._decision("cat in.txt > $LOG/evil", "deny")

    def test_tilde_in_middle_of_token_allowed(self):
        # `~` only triggers when it's the leading character — bash only
        # tilde-expands at word start. A literal `foo~bak` inside workspace
        # should still allow.
        self._decision("cat foo~bak", "allow")

    def test_tilde_path_into_workspace_allow(self):
        # Q19: when the project lives under the home directory, `~/<rel>/in.txt`
        # expands to an in-workspace path and should allow (previously a
        # spurious ask).
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertIsNotNone(home, "no home directory resolves")
        with tempfile.TemporaryDirectory(dir=home) as ws:
            ws = os.path.realpath(ws)
            with open(os.path.join(ws, "in.txt"), "w") as f:
                f.write("hi\n")
            rel = home_rel(ws, home)                       # e.g. "tmpXXXX"
            self._decision(f"cat ~/{rel}/in.txt", "allow", cwd=ws)

    def test_cd_tilde_into_workspace_relative_allow(self):
        # `cd ~/<rel> && cat in.txt` — cd tracks through the expanded home
        # path, so the subsequent relative read resolves in-workspace.
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertIsNotNone(home, "no home directory resolves")
        with tempfile.TemporaryDirectory(dir=home) as ws:
            ws = os.path.realpath(ws)
            with open(os.path.join(ws, "in.txt"), "w") as f:
                f.write("hi\n")
            rel = home_rel(ws, home)
            self._decision(f"cd ~/{rel} && cat in.txt", "allow", cwd=ws)

    # --- cd / pushd / popd shift cwd (Q7) -----------------------------------

    def test_cd_then_relative_outside_ask(self):
        # `cd /etc && cat passwd` — bash runs cat in /etc, so `passwd` is
        # /etc/passwd. The pre-Q7 hook resolved against the original cwd and
        # returned allow.
        out = self._decision("cd /etc && cat passwd", "ask")
        self.assertIn(
            "passwd",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_pushd_then_relative_outside_ask(self):
        self._decision("pushd /etc && cat passwd", "ask")

    def test_cd_with_semicolon_separator_outside_ask(self):
        self._decision("cd /etc; cat passwd", "ask")

    def test_cd_into_subshell_outside_ask(self):
        # `(cd /etc; cat passwd)` — subshell restores cwd for the parent but
        # we still flag the inner `cat passwd` against /etc.
        self._decision("(cd /etc; cat passwd)", "ask")

    def test_cd_workspace_subdir_relative_allow(self):
        # `cd subdir && cat in.txt` where both subdir and in.txt are inside
        # the workspace — re-rooting keeps this an allow.
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        with open(os.path.join(nested, "x.txt"), "w") as f:
            f.write("hi\n")
        self._decision("cd sub && cat x.txt", "allow")

    def test_cd_absolute_workspace_path_allow(self):
        # `cd <workspace>/sub && cat x.txt` — absolute cd into workspace
        # still allows subsequent in-workspace reads.
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        with open(os.path.join(nested, "x.txt"), "w") as f:
            f.write("hi\n")
        self._decision(f"cd {sh(nested)} && cat x.txt", "allow")

    def test_popd_taints_subsequent_relative_outside_deny(self):
        # popd's effect can't be tracked; any subsequent relative path in a
        # guarded group is treated as outside.
        self._decision("popd && cat in.txt", "deny")

    def test_bare_cd_taints_subsequent_relative_outside_deny(self):
        # `cd` with no arg goes to $HOME — we can't track precisely.
        self._decision("cd && cat in.txt", "deny")

    def test_cd_dash_taints_subsequent_relative_outside_deny(self):
        # `cd -` toggles to OLDPWD — same untracked situation.
        self._decision("cd - && cat in.txt", "deny")

    def test_cd_dollar_var_taints_subsequent_relative_outside_deny(self):
        # cd target with `$` can't be resolved at hook time.
        self._decision("cd $HOME && cat in.txt", "deny")

    def test_cd_tilde_to_home_relative_outside_ask(self):
        # Q19: `cd ~` now tracks to $HOME (no longer untracked), so `in.txt`
        # resolves to $HOME/in.txt — outside this tempdir workspace — and asks.
        self._decision("cd ~ && cat in.txt", "ask")

    def test_cd_tilde_user_taints_subsequent_relative_outside_deny(self):
        # `~user` stays unresolvable, so the cd is untracked and the relative
        # read is treated as outside.
        self._decision("cd ~user && cat in.txt", "deny")

    def test_cd_does_not_taint_absolute_paths(self):
        # `cd /etc && cat /etc/passwd` already had `/etc/passwd` flagged via
        # the absolute path. Q7 doesn't change that — verify it still asks.
        self._decision("cd /etc && cat /etc/passwd", "ask")

    def test_cd_outside_literal_keeps_tracking_names_absolute_path(self):
        # Issue 85: a literal cd OUTSIDE the workspace keeps cwd tracked, so
        # the later relative read prompts as a resolved outside-workspace
        # path — naming where it actually lands — not as an untracked-cd
        # unknown.
        out = self._decision("cd /q85-fake-outside && cat notes.txt", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Outside-workspace path(s)", reason)
        landed = resolved_from(self.workspace, "/q85-fake-outside", "notes.txt")
        self.assertIn("notes.txt -> %s" % landed, reason)
        self.assertNotIn("untracked", reason)

    def test_cd_outside_literal_redirect_names_absolute_path(self):
        # Same tracking for a redirect target after the outside cd (Q16 +
        # issue 85): the reason shows the resolved absolute landing path.
        out = self._decision(
            "cd /q85-fake-outside && cat in.txt > out.log", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        landed = resolved_from(self.workspace, "/q85-fake-outside", "out.log")
        self.assertIn("out.log -> %s" % landed, reason)
        self.assertNotIn("untracked", reason)

    def test_cd_only_command_defers(self):
        # `cd /etc` alone has no guarded command — must defer.
        self._defer("cd /etc")

    def test_first_group_unaffected_by_later_cd(self):
        # `cat in.txt; cd /etc; cat passwd` — first cat reads workspace file,
        # only the second is flagged. Decision is the union, so still ask,
        # but the outside list must not contain `in.txt`.
        out = self._decision("cat in.txt; cd /etc; cat passwd", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("passwd", reason)
        self.assertNotIn("in.txt", reason)

    def test_classify_cd_helper_arg(self):
        # The target comes back read the way the shell will read it, so on
        # Windows `/etc` is already the mount-table path (Q52); elsewhere
        # msys_to_native is the identity and these are the literals.
        for tokens, target in ((["cd", "/etc"], "/etc"),
                               (["pushd", "/tmp"], "/tmp"),
                               (["cd", "-L", "/etc"], "/etc")):
            self.assertEqual(guard.classify_cd(tokens),
                             ("arg", guard.msys_to_native(target)))

    def test_classify_cd_helper_unknown(self):
        self.assertEqual(guard.classify_cd(["cd"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["cd", "-"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["cd", "$HOME"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["cd", "~/$VAR"]), ("unknown", None))
        # `~user`/`~+`/`~-` aren't plain `~`/`~/` — still unresolvable (Q19).
        self.assertEqual(guard.classify_cd(["cd", "~user"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["cd", "~+"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["cd", "~-"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["pushd", "+1"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["popd"]), ("unknown", None))
        self.assertEqual(guard.classify_cd(["popd", "+0"]), ("unknown", None))

    def test_classify_cd_helper_expands_tilde(self):
        # Q19: bare `~` and `~/…` expand to the home directory deterministically,
        # so cd tracking follows them instead of dropping to ('unknown', None).
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertIsNotNone(home, "no home directory resolves")
        self.assertEqual(guard.classify_cd(["cd", "~"]), ("arg", home))
        self.assertEqual(
            guard.classify_cd(["cd", "~/foo"]),
            ("arg", os.path.join(home, "foo")),
        )
        self.assertEqual(
            guard.classify_cd(["pushd", "~/a/b"]),
            ("arg", os.path.join(home, "a/b")),
        )

    def test_classify_cd_helper_not_cd(self):
        self.assertEqual(guard.classify_cd(["cat", "foo"]), (None, None))
        self.assertEqual(guard.classify_cd([]), (None, None))

    # --- whitelisted pure substitutions in cd targets (issue 59) -------------
    # `cd "$(git rev-parse --show-toplevel)"` / `cd "$(pwd)"` are resolved from
    # the tracked cwd instead of dropping tracking, so subsequent in-repo
    # relative paths verify normally. The whitelist is closed: any other
    # substitution keeps the untracked-cd behavior. The hook never executes
    # the substitution text — the toplevel is a filesystem walk to `.git`.

    def test_classify_cd_helper_whitelisted_substs(self):
        self.assertEqual(
            guard.classify_cd(["cd", "$(git rev-parse --show-toplevel)"]),
            ("subst", "toplevel"),
        )
        self.assertEqual(guard.classify_cd(["cd", "$(pwd)"]), ("subst", "pwd"))
        self.assertEqual(
            guard.classify_cd(["pushd", "$(git rev-parse --show-toplevel)"]),
            ("subst", "toplevel"),
        )
        # Option flags before the target are skipped, same as the 'arg' path.
        self.assertEqual(
            guard.classify_cd(["cd", "-P", "$(git rev-parse --show-toplevel)"]),
            ("subst", "toplevel"),
        )

    def test_classify_cd_helper_subst_whitespace_normalized(self):
        # Extra internal whitespace and the optional spaces just inside
        # `$( ... )` are canonicalized before the whitelist lookup.
        self.assertEqual(
            guard.classify_cd(["cd", "$(git  rev-parse   --show-toplevel)"]),
            ("subst", "toplevel"),
        )
        self.assertEqual(
            guard.classify_cd(["cd", "$( git rev-parse --show-toplevel )"]),
            ("subst", "toplevel"),
        )
        self.assertEqual(guard.classify_cd(["cd", "$( pwd )"]), ("subst", "pwd"))

    def test_classify_cd_helper_non_whitelisted_subst_unknown(self):
        # Anything outside the closed whitelist stays untracked.
        self.assertEqual(
            guard.classify_cd(["cd", "$(mktemp -d)"]), ("unknown", None))
        self.assertEqual(
            guard.classify_cd(["cd", "$(git rev-parse --git-dir)"]),
            ("unknown", None),
        )
        # A whitelisted substitution with a suffix is NOT the exact canonical
        # token — no general `$( )` evaluation.
        self.assertEqual(
            guard.classify_cd(["cd", "$(git rev-parse --show-toplevel)/docs"]),
            ("unknown", None),
        )
        self.assertEqual(
            guard.classify_cd(["cd", "$(pwd)/sub"]), ("unknown", None))

    def test_normalize_subst_helper(self):
        self.assertEqual(
            guard.normalize_subst("$( git  rev-parse  --show-toplevel )"),
            "$(git rev-parse --show-toplevel)",
        )
        self.assertEqual(guard.normalize_subst("$(pwd)"), "$(pwd)")
        # Non-substitution tokens pass through (possibly collapsed) unmatched.
        self.assertEqual(guard.normalize_subst("/etc"), "/etc")

    def test_git_toplevel_walks_up_to_dot_git_dir(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            os.mkdir(os.path.join(root, ".git"))
            nested = os.path.join(root, "a", "b")
            os.makedirs(nested)
            self.assertEqual(guard.git_toplevel(nested), root)
            self.assertEqual(guard.git_toplevel(root), root)

    def test_git_toplevel_dot_git_file_is_boundary(self):
        # Worktrees and submodules use a `.git` *file* (gitdir pointer).
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            with open(os.path.join(root, ".git"), "w") as f:
                f.write("gitdir: /elsewhere\n")
            nested = os.path.join(root, "sub")
            os.mkdir(nested)
            self.assertEqual(guard.git_toplevel(nested), root)

    def test_git_toplevel_no_boundary_returns_none(self):
        # A tempdir with no `.git` anywhere up its parent chain.
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(guard.git_toplevel(os.path.realpath(d)))

    def test_git_toplevel_discovery_env_disables(self):
        # GIT_DIR & co. can change git's answer — bail to untracked.
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            os.mkdir(os.path.join(root, ".git"))
            for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES"):
                old = os.environ.get(var)
                try:
                    os.environ[var] = "/somewhere"
                    self.assertIsNone(guard.git_toplevel(root), var)
                finally:
                    if old is None:
                        os.environ.pop(var, None)
                    else:
                        os.environ[var] = old

    def _make_git_workspace(self):
        """Mark the E2E workspace tempdir as a git toplevel."""
        os.mkdir(os.path.join(self.workspace, ".git"))

    def test_cd_git_toplevel_subst_relative_allow(self):
        # The issue-59 motivating case: cwd tracking survives the substitution
        # and the in-repo relative read is allowed instead of untracked-asked.
        self._make_git_workspace()
        self._decision(
            'cd "$(git rev-parse --show-toplevel)" && cat in.txt', "allow")

    def test_cd_git_toplevel_subst_from_subdir_allow(self):
        # From a nested cwd the substitution resolves back to the workspace
        # root, so a root-relative read is allowed.
        self._make_git_workspace()
        nested = os.path.join(self.workspace, "a", "b")
        os.makedirs(nested)
        self._decision(
            'cd "$(git rev-parse --show-toplevel)" && cat in.txt', "allow",
            cwd=nested, project_dir=self.workspace)

    def test_cd_git_toplevel_subst_whitespace_variant_allow(self):
        self._make_git_workspace()
        self._decision(
            'cd "$( git  rev-parse --show-toplevel )" && cat in.txt', "allow")

    def test_cd_git_toplevel_subst_no_repo_stays_untracked_deny(self):
        # No `.git` boundary above the workspace tempdir -> the substitution
        # can't be resolved, so the cd stays untracked and the relative read
        # denies (unchanged secure default; the hook can't read the token).
        self._decision(
            'cd "$(git rev-parse --show-toplevel)" && cat in.txt', "deny")

    def test_cd_git_toplevel_subst_outside_file_still_ask(self):
        # Resolving the cd must not weaken the boundary: an outside path
        # after the tracked cd still asks.
        self._make_git_workspace()
        self._decision(
            'cd "$(git rev-parse --show-toplevel)" && cat /etc/q59-fake-target',
            "ask")

    def test_cd_git_toplevel_subst_outside_repo_relative_blocked(self):
        # cd into an outside repo first: the substitution resolves to that
        # repo's root — outside the workspace — so the relative read is
        # blocked. Whether that block is `ask` or `deny` depends on where the
        # OS places the tempdir (a tempdir under /tmp is host-temp -> deny;
        # elsewhere -> ask); the substitution-resolution behavior under test
        # is the same either way, so assert only that it's not allowed and the
        # relative target is named in the reason.
        with tempfile.TemporaryDirectory() as d:
            outside = os.path.realpath(d)
            os.mkdir(os.path.join(outside, ".git"))
            out = run_hook(
                f'cd {sh(outside)} && cd "$(git rev-parse --show-toplevel)" '
                "&& cat data.txt",
                self.workspace,
            )
            self.assertIsNotNone(out)
            self.assertIn(
                out["hookSpecificOutput"]["permissionDecision"], ("ask", "deny"))
            self.assertIn(
                "data.txt",
                out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_cd_git_toplevel_subst_after_untracked_cd_stays_deny(self):
        # An already-untracked cwd can't seed the walk-up — the substitution
        # must not "re-track" from a wrong starting point.
        self._make_git_workspace()
        self._decision(
            'cd - && cd "$(git rev-parse --show-toplevel)" && cat in.txt',
            "deny")

    def test_cd_pwd_subst_relative_allow(self):
        # `$(pwd)` is the identity on the tracked cwd — no `.git` needed.
        self._decision('cd "$(pwd)" && cat in.txt', "allow")

    def test_cd_pwd_subst_after_cd_outside_relative_ask(self):
        # Identity on a tracked *outside* cwd: relative reads still ask.
        self._decision('cd /etc && cd "$(pwd)" && cat passwd', "ask")

    def test_cd_subst_with_suffix_stays_untracked_deny(self):
        # `$(...)/sub` is not the exact canonical token — still untracked.
        self._make_git_workspace()
        self._decision(
            'cd "$(git rev-parse --show-toplevel)/sub" && cat in.txt', "deny")

    def test_cd_non_whitelisted_subst_stays_untracked_deny(self):
        # A non-whitelisted cd substitution whose body is an UNGUARDED command
        # (readlink) leaves the cwd untracked, so the relative read denies. Body
        # has no guarded command, so substitution recursion adds nothing.
        self._decision('cd "$(readlink foo)" && cat in.txt', "deny")

    def test_cd_mktemp_subst_inner_host_temp_deny(self):
        # The inner `mktemp -d` genuinely creates a host-temp dir; substitution
        # recursion now parses it and denies (host-temp steering), on top of the
        # untracked-cd `ask` for the relative read. (Q33)
        self._decision('cd "$(mktemp -d)" && cat in.txt', "deny")

    def test_cd_git_toplevel_subst_git_dir_env_stays_untracked_deny(self):
        # GIT_DIR in the environment can change git's answer, so the
        # substitution is not resolved and the cd stays untracked.
        self._make_git_workspace()
        out = run_hook(
            'cd "$(git rev-parse --show-toplevel)" && cat in.txt',
            self.workspace,
            env_extra={"GIT_DIR": "/somewhere/else"},
        )
        self.assertIsNotNone(out)
        self.assertEqual(
            out["hookSpecificOutput"]["permissionDecision"], "deny")

    # --- whitelisted pure substitutions in file operands (issue 84) ----------
    # The issue-59 cd-target registry (CD_SUBST) also resolves when a
    # substitution LEADS a guarded file operand or redirect target, so
    # `cp x "$(git rev-parse --show-toplevel)/backup/"` classifies the real
    # in-repo path instead of asking. Same closed whitelist, same literal
    # matching; the value is string-concatenated with the remainder (bash
    # inserts no separator), so a `$`/`~` left in the remainder still asks.

    def test_resolve_subst_prefix_pwd(self):
        # `$(pwd)` is the identity on the passed cwd; the remainder is
        # concatenated verbatim (a leading `/` is preserved).
        self.assertEqual(
            guard.resolve_subst_prefix("$(pwd)/backup/", "/ws"),
            "/ws/backup/",
        )
        self.assertEqual(guard.resolve_subst_prefix("$(pwd)", "/ws"), "/ws")
        # No path separator is inserted — bash concatenates the output verbatim.
        self.assertEqual(guard.resolve_subst_prefix("$(pwd)x", "/ws"), "/wsx")

    def test_resolve_subst_prefix_git_toplevel(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            os.mkdir(os.path.join(root, ".git"))
            nested = os.path.join(root, "a", "b")
            os.makedirs(nested)
            self.assertEqual(
                guard.resolve_subst_prefix(
                    "$(git rev-parse --show-toplevel)/backup", nested),
                root + "/backup",
            )

    def test_resolve_subst_prefix_whitespace_variant(self):
        self.assertEqual(
            guard.resolve_subst_prefix("$( pwd )/out", "/ws"),
            "/ws/out",
        )

    def test_resolve_subst_prefix_non_whitelisted_unchanged(self):
        # Not in the registry -> returned verbatim (stays runtime-expanded).
        self.assertEqual(
            guard.resolve_subst_prefix("$(whoami)/x", "/ws"),
            "$(whoami)/x",
        )
        # Not a leading substitution -> unchanged.
        self.assertEqual(
            guard.resolve_subst_prefix("dir/$(pwd)", "/ws"),
            "dir/$(pwd)",
        )

    def test_resolve_subst_prefix_git_no_boundary_unchanged(self):
        # `$(git rev-parse --show-toplevel)` with no `.git` above cwd can't be
        # resolved -> returned verbatim (secure default).
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            self.assertEqual(
                guard.resolve_subst_prefix(
                    "$(git rev-parse --show-toplevel)/x", root),
                "$(git rev-parse --show-toplevel)/x",
            )

    def test_pwd_subst_file_operand_in_workspace_allow(self):
        # The motivating case for `$(pwd)`: an in-workspace file operand is
        # resolved and allowed instead of asking.
        self._decision('cat "$(pwd)/in.txt"', "allow")

    def test_git_toplevel_subst_file_operand_in_workspace_allow(self):
        self._make_git_workspace()
        nested = os.path.join(self.workspace, "a", "b")
        os.makedirs(nested)
        self._decision(
            'cat "$(git rev-parse --show-toplevel)/in.txt"', "allow",
            cwd=nested, project_dir=self.workspace)

    def test_cp_subst_dest_in_workspace_allow(self):
        # The issue's headline example: a write destination under the resolved
        # toplevel is in-workspace, so the cp is allowed.
        self._make_git_workspace()
        os.mkdir(os.path.join(self.workspace, "backup"))
        self._decision(
            'cp in.txt "$(git rev-parse --show-toplevel)/backup/"', "allow")

    def test_subst_file_operand_outside_still_blocked(self):
        # Resolving the substitution must not weaken the boundary: a `..` in the
        # remainder escapes the workspace and is still blocked. Whether that is
        # `ask` or `deny` depends on where the OS places the tempdir (a parent
        # under /tmp or /var/folders is host-temp -> deny; elsewhere -> ask);
        # assert only that it isn't allowed and the target is named.
        out = run_hook('cat "$(pwd)/../q84-fake-target"', self.workspace)
        self.assertIsNotNone(out)
        self.assertIn(
            out["hookSpecificOutput"]["permissionDecision"], ("ask", "deny"))
        self.assertIn(
            "$(pwd)/../q84-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_subst_file_operand_remainder_var_still_deny(self):
        # A `$VAR` left in the remainder is not resolvable -> still blocked, naming
        # the original token.
        out = self._decision('cat "$(pwd)/$OTHER"', "deny")
        self.assertIn(
            "$(pwd)/$OTHER",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_non_whitelisted_subst_file_operand_still_deny(self):
        self._decision('cat "$(whoami)/x"', "deny")

    def test_subst_file_operand_after_untracked_cd_stays_deny(self):
        # `$(pwd)` after an untracked cd can't be resolved from a known cwd, so
        # it stays runtime-expanded and denies.
        self._decision('cd - && cat "$(pwd)/in.txt"', "deny")

    def test_backtick_file_operand_is_runtime_expanded(self):
        # Q274: bash decides a backtick substitution's value at runtime, as it
        # does `$(...)`'s, so ``cat `cat list.txt` `` reads whatever list.txt
        # names. Read as a literal filename it sat inside the workspace and
        # was allowed.
        for cmd in ('cat `cat list.txt`', 'cat "`cat list.txt`"',
                    'grep x `cat list.txt`', 'cp `cat list.txt` out.txt'):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "deny")

    def test_backtick_body_is_judged_as_its_own_command(self):
        # Split on its `;`, the body reached the group loop as a command `rm`
        # whose operand still carried the closing backtick, which read as
        # runtime-expanded and denied. bash runs `rm /etc/...` there, an
        # outside write the user may approve.
        self._decision('echo `cat a; rm /etc/q274-target`', "ask")

    def test_a_backslash_ending_the_command_is_text(self):
        # bash 5.3.15 runs each of these, reading the final `\` as itself;
        # the lexer raised on it and the command went unjudged (Q349).
        d = "rm /q349-fake/target"
        for cmd in (d + ' \\', d + 'x\\', d + ' # \\',
                    'echo \\\\`%s\\\\`' % d, 'echo `%s\\\\`' % d,
                    'echo "`%s\\\\`"' % d,
                    'bash -c "echo \\\\`%s\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\`%s\\\\\\\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\\\`%s\\\\\\\\\\\\`"' % d):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "ask")
        # In a quote that never closes, bash rejects it too.
        self._defer('echo "%s \\' % d)

    def test_a_script_on_a_shells_stdin_is_judged(self):
        # Each runs its script as `bash -c` would, and went unjudged (Q378).
        d = "rm /q378-fake/target"
        for cmd in ("bash <<< '%s'" % d, 'sh <<< "%s"' % d,
                    "bash <<'EOF'\n%s\nEOF\n" % d,
                    "bash <<EOF\necho a\n%s\nEOF\n" % d,
                    "bash <<'EOF'\n# note\n%s\nEOF\n" % d,
                    # Quotes in a `$(…)` in the body, and one that never closes.
                    'bash <<E\necho "$(bash -c "%s")"\nE\n' % d,
                    'bash <<E\nx=$(eval "%s")\nE\n' % d,
                    '%s; bash <<E\necho $((1\nE\n' % d,
                    '%s; bash <<E\necho `a\nE\n' % d,
                    "echo '%s' | bash" % d,
                    "printf '%%s\\n' '%s' | sh -s" % d,
                    "A=1 env B=2 bash -s -- x <<< '%s'" % d,
                    "x=$(bash <<< '%s')" % d,
                    "bash -c \"bash <<< '%s'\"" % d,
                    "bash <<'A'\nbash <<< '%s'\nA\n" % d,
                    # `$((` over two closes apart is a subshell.
                    'echo "$(( bash <<A\n$(%s)\n# x\nA\n)\n)"' % d):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "ask")
        # Not run by a shell, or a pipe whose text the guard cannot see.
        for cmd in ("bash -n <<< '%s'" % d, "bash f.sh <<< '%s'" % d,
                    "bash -c true <<< '%s'" % d,
                    "echo 'bash <<< %s'" % d,
                    "bash <<< 'true'", 'cat f | bash'):
            with self.subTest(cmd=cmd):
                self._defer(cmd)

    # --- ln -s symlink staging (Q8) -----------------------------------------
    #
    # The synthetic targets here sit at the filesystem root rather than under
    # `/tmp`, which is what they used before Q80 guarded `ln`'s own operands.
    # A host-temp operand is reclassified from `ask` to `deny`, so a `/tmp`
    # target would settle every case in this block on the host-temp rule and
    # none of them would still be testing whether the link was staged.

    def test_ln_outside_target_then_cat_link_ask(self):
        # The Q8 motivating case: `ln -s OUTSIDE link && cat link`. Pre-Q8,
        # `link` didn't exist at hook time so realpath kept it lexically inside
        # the workspace and the whole chain was allowed.
        out = self._decision(
            "ln -s /q8-fake-target link && cat link", "ask",
        )
        self.assertIn(
            "link",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ln_inside_target_then_cat_link_allow(self):
        # Innocent in-workspace symlink — staging must not false-positive.
        self._decision("ln -s in.txt link && cat link", "allow")

    def test_ln_long_symbolic_flag_staged(self):
        self._decision(
            "ln --symbolic /q8-fake-target link && cat link", "ask",
        )

    def test_ln_combined_short_flags_staged(self):
        # `-fs` / `-fns` — symbolic mode hides inside the combined flag.
        self._decision(
            "ln -fs /q8-fake-target link && cat link", "ask",
        )
        self._decision(
            "ln -fns /q8-fake-target link && cat link", "ask",
        )

    def test_ln_hard_link_outside_target_then_cat_link_ask(self):
        # Hard-link bypass shape (Q17): identical to the Q8 symlink case
        # without `-s`. Bash hasn't created `link` yet at hook time, so the
        # lexical realpath of `link` lands inside the workspace and would
        # otherwise sneak through. Staging catches it.
        self._decision(
            "ln /q8-fake-target link && cat link", "ask",
        )

    def test_ln_hard_link_inside_target_then_cat_link_allow(self):
        # Innocent hard link to a workspace file — both target and link stay
        # inside, no staging needed.
        self._decision("ln in.txt link && cat link", "allow")

    def test_ln_omitted_link_uses_basename(self):
        # `ln -s /q8-fake-target` creates `q8-fake-target` in cwd.
        self._decision(
            "ln -s /q8-fake-target && cat q8-fake-target", "ask",
        )

    def test_ln_absolute_outside_link_caught_by_existing_check(self):
        # Link itself is outside-workspace; the cat already asks via the
        # absolute-path rule, staging is a no-op. Decision is still ask.
        self._decision(
            "ln -s /q8-fake-target /q8-link && cat /q8-link",
            "ask",
        )

    def test_ln_after_cd_stages_against_shifted_cwd(self):
        # `cd /tmp && ln -s OUTSIDE link && cat link` — link lives in /tmp,
        # so the staged path is /tmp/link and the cat matches it. The verdict
        # is the host-temp `deny` rather than the staged `ask`, because Q80
        # checks the `ln`'s own operands and `link` resolves into host temp:
        # planting a symlink there is a host-temp write like any other.
        out = self._decision(
            "cd /tmp && ln -s /q8-fake-target link && cat link", "deny",
        )
        self.assertIn(
            "link",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ln_inside_target_relative_link_outside_workspace(self):
        # `ln -s ./in.txt /tmp/out` — target inside, link outside, so staging
        # skips and no later read in the workspace is affected. Before Q80 the
        # whole command deferred, because nothing checked `ln`'s operands and
        # there was no other guarded command. The link is a write into host
        # temp, so it now denies on its own.
        out = self._decision("ln -s ./in.txt /tmp/out", "deny")
        self.assertIn(
            "/tmp/out",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_ln_subdir_link_path_stages_correctly(self):
        # `ln -s OUTSIDE ./sub/link && cat ./sub/link` — staged path is
        # <cwd>/sub/link; the cat must match it.
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        self._decision(
            "ln -s /q8-fake-target ./sub/link && cat ./sub/link", "ask",
        )

    def test_ln_dollar_target_stages_link_as_outside(self):
        # `$HOME` target can't be resolved at hook time; secure-by-default
        # treats it as outside, so link gets staged. The verdict is `deny`
        # because that same unreadable token is remediable — which is what
        # `cat $HOME/…` has always done, so the two spellings now agree.
        self._decision(
            "ln -s $HOME/secret link && cat link", "deny",
        )

    def test_ln_dollar_link_not_staged_but_cat_still_denies(self):
        # `link` with `$` is unresolvable — staging can't pin it down. The
        # later `cat $X` still blocks via the existing $/~ rule, and the
        # unreadable token is what sets the verdict even though Q80 added the
        # outside target beside it.
        self._decision(
            "ln -s /q8-fake-target $LINK && cat $LINK", "deny",
        )

    def test_ln_only_command_asks_on_outside_target(self):
        # Q80: `ln -s OUTSIDE link` on its own used to defer — staging caught
        # only a later read *through* the link, and nothing looked at the `ln`
        # operands themselves, so the command that names the outside path was
        # the one command that never had to answer for it.
        out = self._decision("ln -s /q8-fake-target link", "ask")
        self.assertIn(
            "/q8-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_classify_ln_helper_basic(self):
        self.assertEqual(
            guard.classify_ln(["ln", "-s", "/tmp/x", "link"]),
            ("/tmp/x", "link"),
        )

    def test_classify_ln_helper_omitted_link(self):
        self.assertEqual(
            guard.classify_ln(["ln", "-s", "/tmp/x"]),
            ("/tmp/x", None),
        )

    def test_classify_ln_helper_long_flag(self):
        self.assertEqual(
            guard.classify_ln(["ln", "--symbolic", "/tmp/x", "link"]),
            ("/tmp/x", "link"),
        )

    def test_classify_ln_helper_combined_flags(self):
        self.assertEqual(
            guard.classify_ln(["ln", "-fs", "/tmp/x", "link"]),
            ("/tmp/x", "link"),
        )
        self.assertEqual(
            guard.classify_ln(["ln", "-fns", "/tmp/x", "link"]),
            ("/tmp/x", "link"),
        )

    def test_classify_ln_helper_hard_link_returns_positionals(self):
        # Q11 PR4 / Q17: hard-link form is now classified identically to the
        # symbolic form — the threat model (LINK reads outside file later) is
        # the same.
        self.assertEqual(
            guard.classify_ln(["ln", "/tmp/x", "link"]),
            ("/tmp/x", "link"),
        )

    def test_classify_ln_helper_hard_link_single_positional(self):
        # `ln /tmp/x` (no LINK) — POSIX implicitly creates `x` in cwd, same
        # as the symbolic case.
        self.assertEqual(
            guard.classify_ln(["ln", "/tmp/x"]),
            ("/tmp/x", None),
        )

    def test_classify_ln_helper_multi_source_returns_none(self):
        # 3+ positionals — multi-source-to-directory form is out of scope.
        self.assertIsNone(
            guard.classify_ln(["ln", "-s", "a", "b", "destdir"]),
        )

    def test_classify_ln_helper_target_directory_returns_none(self):
        # `-t DIR` puts the link at `DIR/basename(SRC)`, a path built at
        # runtime. classify_ln used to discard DIR and hand back
        # `("/tmp/x", None)`, which staged `./x` — a path bash never creates,
        # so it both false-positived on `cat x` and missed `cat destdir/x`.
        # There is no link token to record, so it declines; `ln_operands` is
        # what covers the form, and the operand check blocks an outside source
        # before any staged read could matter.
        self.assertIsNone(
            guard.classify_ln(["ln", "-s", "-t", "destdir", "/tmp/x"]),
        )

    def test_ln_operands_splits_sources_from_destination(self):
        self.assertEqual(
            guard.ln_operands(["ln", "-s", "src", "link"]),
            (["src"], "link", True),
        )
        # Multi-source: the last positional is the directory they land in, not
        # a link name.
        self.assertEqual(
            guard.ln_operands(["ln", "a", "b", "destdir"]),
            (["a", "b"], "destdir", False),
        )
        # `-t DIR`, bare and inline — every positional is a source.
        self.assertEqual(
            guard.ln_operands(["ln", "-s", "-t", "destdir", "a"]),
            (["a"], "destdir", False),
        )
        self.assertEqual(
            guard.ln_operands(["ln", "--target-directory=destdir", "a", "b"]),
            (["a", "b"], "destdir", False),
        )
        # A lone positional: POSIX derives the link name, so there is no
        # destination token.
        self.assertEqual(
            guard.ln_operands(["ln", "-s", "src"]), (["src"], None, False),
        )
        self.assertIsNone(guard.ln_operands(["cp", "-s", "a", "b"]))
        self.assertIsNone(guard.ln_operands([]))

    def test_classify_ln_helper_not_ln(self):
        self.assertIsNone(guard.classify_ln(["cat", "-s", "/tmp/x"]))
        self.assertIsNone(guard.classify_ln([]))

    # --- ln operands are checked, not only staged (Q80) ----------------------

    def test_ln_link_into_outside_directory_asks(self):
        # The destination half. `ln -s in.txt OUTSIDE/link` creates an entry
        # outside the root even though the source is a workspace file.
        self._decision("ln -s in.txt /q80-fake-dir/link", "ask")

    def test_ln_target_directory_flag_checks_both_halves(self):
        # `-t DIR` names the destination; the positionals are all sources.
        self._decision("ln -s -t /q80-fake-dir in.txt", "ask")
        self._decision("ln -s -t ./sub /q80-fake-target", "ask")
        self._decision("ln -st/q446-fake-dir in.txt", "ask")
        self._decision("ln -st. in.txt", "allow")

    def test_attached_and_clustered_short_values_are_judged(self):
        # Q446: getopt reads `-f/x`, `-nf/x` and `-nf /x` as `-f /x`.
        for cmd, want in (("grep -f/q446-fake pat in.txt", "ask"),
                          ("grep -nf/q446-fake in.txt", "ask"),
                          ("grep -nf /q446-fake in.txt", "ask"),
                          ("grep -epat /q446-fake", "ask"),
                          ("sed -es/a/b/ /q446-fake", "ask"),
                          ("cp -rt/q446-fake in.txt", "ask"),
                          ("cp -t../../q446-fake in.txt", "ask"),
                          ("sort -uo/tmp/q446-fake in.txt", "deny"),
                          ("sort -T /tmp in.txt", "deny"),
                          ("sort -T. in.txt", "allow"),
                          ("diff -rX /q446-fake . .", "ask"),
                          ("file -bm /q446-fake in.txt", "ask"),
                          ("awk -sF '{print}' ../../q446-fake", "ask"),
                          ("awk -sF '{print > \"/q446-fake\"}' in.txt", "ask"),
                          ("awk -nF, '{print $1}' in.txt", "allow"),
                          ('grep -f"$X" in.txt', "deny"),
                          ("cp -rt. in.txt", "allow"),
                          ("grep -nfin.txt in.txt", "allow"),
                          ("cut -sd / -f1 in.txt", "allow")):
            with self.subTest(cmd=cmd):
                self._decision(cmd, want)

    def test_ln_multi_source_form_is_checked(self):
        # 3+ positionals — classify_ln declines to stage this form, so before
        # Q80 nothing looked at it at all.
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        self._decision("ln in.txt /q80-fake-target ./sub", "ask")

    def test_ln_entirely_inside_workspace_allows(self):
        # Every operand in-workspace — the new check must not turn an ordinary
        # link into a prompt.
        self._decision("ln -s in.txt link", "allow")
        self._decision("ln in.txt hard", "allow")
        self._decision("ln -s -t . in.txt", "allow")

    def test_ln_source_is_write_context(self):
        # `ln` operands are judged in write context, the same rule `cp` applies
        # to its sources: a hard link hands the source inode a second name
        # inside the workspace, and a later write through that name resolves
        # to a path the guard reads as in-workspace. So the read-only exemption
        # for Claude-owned dirs does not apply here.
        home = os.path.expanduser("~")
        src = os.path.join(home, ".claude", "projects", "q80-fake-target")
        self._decision(f"ln -s {sh(src)} link", "ask")
        # The same path stays exempt for a genuine read.
        self._decision(f"cat {sh(src)}", "allow")

    # --- cut and base64 (Q75) ------------------------------------------------

    def test_cut_outside_file_asks(self):
        # Q75's motivating case: `cut` was unguarded, so a chain led by a
        # guarded command emitted `allow` for the whole thing.
        self._decision("cut -f1 /q75-fake-target", "ask")
        self._decision("cat in.txt && cut -f1 /q75-fake-target", "ask")

    def test_cut_flag_values_are_consumed_not_read_as_files(self):
        # The reason `cut` has its own row rather than aliasing to `cat`: with
        # cat's flagless spec the delimiter `/` would be a file operand and
        # resolve to the filesystem root, prompting on an in-workspace command.
        self._decision("cut -d / -f1 in.txt", "allow")
        self._decision("cut -d, --output-delimiter=; -f1 in.txt", "allow")
        self.assertEqual(
            guard.files_in_command(["cut", "-d", "/", "-f1", "in.txt"]),
            ["in.txt"],
        )

    def test_base64_outside_file_asks(self):
        self._decision("base64 /q75-fake-target", "ask")
        self._decision("base64 -w 0 in.txt", "allow")

    def test_base64_bsd_input_and_output_flags(self):
        # BSD names input and output through flags; `-o` also flips the whole
        # invocation into write mode, so its target never picks up the
        # read-only exemption for Claude-owned dirs.
        self._decision("base64 -i /q75-fake-target", "ask")
        self._decision("base64 -o /q75-fake-out in.txt", "ask")
        home = os.path.expanduser("~")
        out = os.path.join(home, ".claude", "projects", "q75-fake-out")
        self._decision(f"base64 -o {sh(out)} in.txt", "ask")
        self._decision(f"cat {sh(out)}", "allow")

    # --- unlink (Q77) --------------------------------------------------------

    def test_unlink_outside_path_asks(self):
        # Q77: `unlink` removes a file exactly as `rm` does, but had no row of
        # its own, so it was the unguarded spelling of a guarded command.
        self._decision("unlink /q77-fake-target", "ask")
        self._decision("unlink in.txt", "allow")

    def test_unlink_inherits_rm_entry_operand_treatment(self):
        # Aliasing to `rm` is what carries ENTRY_OPERANDS across: the operand
        # names the link, not what it points at, so removing a symlink that
        # escapes the workspace is an ordinary outside `ask` rather than being
        # judged by its target.
        link = os.path.join(self.workspace, "escape")
        os.symlink("/q77-fake-target", link)
        self.assertEqual(guard.entry_operand_mask(["unlink", "escape"]), [True])
        self._decision("unlink escape", "allow")

    # --- classify_dd helper (Q11 PR3) ---------------------------------------

    def test_classify_dd_helper_if_and_of(self):
        self.assertEqual(
            guard.classify_dd(["dd", "if=./in", "of=/tmp/out", "bs=1M"]),
            ["./in", "/tmp/out"],
        )

    def test_classify_dd_helper_if_only(self):
        self.assertEqual(
            guard.classify_dd(["dd", "if=/dev/urandom", "count=1"]),
            ["/dev/urandom"],
        )

    def test_classify_dd_helper_of_only(self):
        self.assertEqual(
            guard.classify_dd(["dd", "of=/tmp/out", "bs=1M"]),
            ["/tmp/out"],
        )

    def test_classify_dd_helper_no_operands(self):
        # `dd` alone is still guarded (return [] not None) — main() should
        # mark guarded=True and proceed with an empty file list.
        self.assertEqual(guard.classify_dd(["dd"]), [])

    def test_classify_dd_helper_no_file_operands(self):
        # Only value-bearing operands, no if=/of= — guarded with no files.
        self.assertEqual(
            guard.classify_dd(["dd", "bs=1M", "count=10", "conv=fdatasync"]),
            [],
        )

    def test_classify_dd_helper_lookalike_operands_not_matched(self):
        # `iflag=` / `oflag=` are not `if=` / `of=`; the prefix check is strict.
        self.assertEqual(
            guard.classify_dd(["dd", "iflag=fullblock", "oflag=direct"]),
            [],
        )

    def test_classify_dd_helper_not_dd(self):
        self.assertIsNone(guard.classify_dd(["cat", "if=foo"]))
        self.assertIsNone(guard.classify_dd([]))

    # --- classify_mktemp helper (Q26) ---------------------------------------
    # The default-location cases resolve to `default_temp_dir()`; asserting that
    # value directly keeps the tests independent of the developer's $TMPDIR.

    def test_classify_mktemp_not_mktemp(self):
        self.assertIsNone(guard.classify_mktemp(["cat", "-p", "/tmp"]))
        self.assertIsNone(guard.classify_mktemp([]))

    def test_classify_mktemp_bare_is_default_location(self):
        self.assertEqual(guard.classify_mktemp(["mktemp"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_directory_flag_still_default(self):
        self.assertEqual(guard.classify_mktemp(["mktemp", "-d"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_bare_name_template_is_default(self):
        self.assertEqual(guard.classify_mktemp(["mktemp", "foo.XXXXXX"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_slashed_template_names_its_dir(self):
        self.assertEqual(guard.classify_mktemp(["mktemp", "/tmp/foo.XXXXXX"]),
                         ["/tmp/foo.XXXXXX"])

    def test_classify_mktemp_workspace_template(self):
        self.assertEqual(guard.classify_mktemp(["mktemp", "./foo.XXXXXX"]),
                         ["./foo.XXXXXX"])

    def test_classify_mktemp_dash_p_dir(self):
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-p", "/tmp", "foo.XXXXXX"]),
            ["/tmp"])

    def test_classify_mktemp_dash_p_glued_dir(self):
        self.assertEqual(guard.classify_mktemp(["mktemp", "-p/tmp", "foo.XX"]),
                         ["/tmp"])

    def test_classify_mktemp_tmpdir_inline(self):
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "--tmpdir=/tmp", "foo.XX"]),
            ["/tmp"])

    def test_classify_mktemp_tmpdir_bare_is_default(self):
        # GNU `--tmpdir` takes an optional arg only when glued with `=`; bare it
        # uses the default location and the next token stays a template.
        self.assertEqual(guard.classify_mktemp(["mktemp", "--tmpdir", "foo.XX"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_dash_t_is_default(self):
        # -t: GNU (no arg) and BSD (`-t prefix`) both land in default host temp.
        self.assertEqual(guard.classify_mktemp(["mktemp", "-t", "prefix"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_workspace_target_dir(self):
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-p", "./scratch", "foo.XX"]),
            ["./scratch"])

    def test_classify_mktemp_mixed_templates(self):
        # A slashed template names its own dir; a bare-name one adds the default.
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "/tmp/a.XXX", "b.XXX"]),
            ["/tmp/a.XXX", guard.default_temp_dir()])

    def test_classify_mktemp_cluster_dp_dir(self):
        # Q32: -dp DIR == -d -p DIR; the -p value must not leak to a template.
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-dp", "./scratch", "x.XXX"]),
            ["./scratch"])

    def test_classify_mktemp_cluster_dp_glued_dir(self):
        # -dpDIR == -d -p DIR (value glued to the cluster).
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-dp/tmp/q32-fake", "x.XXX"]),
            ["/tmp/q32-fake"])

    def test_classify_mktemp_cluster_boolean_only_is_default(self):
        # -du == -d -u: both boolean, so the target is still the default location.
        self.assertEqual(guard.classify_mktemp(["mktemp", "-du"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_cluster_dt_is_default(self):
        # -dt == -d -t: -t forces the default host-temp location.
        self.assertEqual(guard.classify_mktemp(["mktemp", "-dt", "prefix"]),
                         [guard.default_temp_dir()])

    def test_classify_mktemp_version_is_informational(self):
        self.assertIsNone(guard.classify_mktemp(["mktemp", "--version"]))
        self.assertIsNone(guard.classify_mktemp(["mktemp", "-V"]))

    def test_classify_mktemp_end_of_options(self):
        # After `--`, a slashed token is a template even if it looks flag-ish.
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "--", "/tmp/x.XXX"]),
            ["/tmp/x.XXX"])

    # --- an append prefix poisons the name it assigns (Q174) ----------------

    def test_append_prefix_before_an_arg_assigner_still_denies(self):
        # `f+=…` in command position is an assignment, so `f` must come off the
        # varmap. Left on it at its stale in-workspace value, `$f/passwd`
        # resolves to `docs/passwd` and the read is ALLOWED -- an escape from
        # the workspace, not merely a missed prompt. `export` is an
        # ARG_ASSIGNER_CMD, whose branch returns before the fall-through net.
        self._decision("f=docs; f+=/../../../etc export Y; cat $f/passwd", "deny")

    def test_plain_prefix_before_an_arg_assigner_still_denies(self):
        # The control: the `=` spelling behaved correctly before Q174.
        self._decision("f=docs; f=/etc export Y; cat $f/passwd", "deny")

    # --- inline TMPDIR= override (Q34) --------------------------------------
    # A literal `TMPDIR=<dir>` command prefix relocates mktemp's default
    # location; `inline_tmpdir` captures it and `classify_mktemp` feeds it to
    # the default-location branch (bare / -t / bare-name template) only.

    def test_inline_tmpdir_captures_literal(self):
        self.assertEqual(guard.inline_tmpdir(["TMPDIR=./scratch", "mktemp"]),
                         "./scratch")

    def test_inline_tmpdir_last_assignment_wins(self):
        self.assertEqual(
            guard.inline_tmpdir(["TMPDIR=/a", "TMPDIR=./scratch", "mktemp"]),
            "./scratch")

    def test_inline_tmpdir_among_other_assignments(self):
        self.assertEqual(
            guard.inline_tmpdir(["LC_ALL=C", "TMPDIR=./scratch", "mktemp"]),
            "./scratch")

    def test_inline_tmpdir_none_when_absent(self):
        self.assertIsNone(guard.inline_tmpdir(["LC_ALL=C", "mktemp"]))
        self.assertIsNone(guard.inline_tmpdir(["mktemp", "TMPDIR=./x"]))

    def test_inline_tmpdir_rejects_an_append(self):
        # `TMPDIR+=./scratch` appends to the ambient value, which is not
        # knowable here -- fall back to the host-temp default (Q174).
        self.assertIsNone(guard.inline_tmpdir(["TMPDIR+=./scratch", "mktemp"]))

    def test_inline_tmpdir_append_clears_an_earlier_literal(self):
        self.assertIsNone(
            guard.inline_tmpdir(["TMPDIR=/a", "TMPDIR+=./scratch", "mktemp"]))

    def test_inline_tmpdir_ignores_a_subscript(self):
        # `TMPDIR=./a TMPDIR[0]=/b cmd` hands cmd `./a`: a subscripted prefix
        # sets no TMPDIR, driven on bash 5.3.15 (Q214).
        self.assertEqual(
            guard.inline_tmpdir(["TMPDIR=./a", "TMPDIR[0]=/b", "mktemp"]),
            "./a")

    def test_inline_tmpdir_rejects_unexpanded_value(self):
        # A `$`/backtick value would be expanded by bash; not a trusted literal.
        self.assertIsNone(guard.inline_tmpdir(["TMPDIR=$FOO", "mktemp"]))
        self.assertIsNone(guard.inline_tmpdir(["TMPDIR=`pwd`", "mktemp"]))
        self.assertIsNone(guard.inline_tmpdir(["TMPDIR=", "mktemp"]))

    def test_classify_mktemp_default_dir_override(self):
        # Override replaces the default location for bare / -t / bare-name cases.
        self.assertEqual(
            guard.classify_mktemp(["mktemp"], "./scratch"), ["./scratch"])
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-t", "p"], "./scratch"),
            ["./scratch"])
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "foo.XX"], "./scratch"),
            ["./scratch"])

    def test_classify_mktemp_explicit_dir_beats_override(self):
        # An explicit -p / --tmpdir= wins over the TMPDIR= prefix (real mktemp
        # precedence), and a slashed template names its own dir regardless.
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "-p", "/tmp", "foo.XX"], "./scratch"),
            ["/tmp"])
        self.assertEqual(
            guard.classify_mktemp(["mktemp", "/tmp/foo.XX"], "./scratch"),
            ["/tmp/foo.XX"])

    # --- inline env-var prefix (Q6) -----------------------------------------

    def test_env_prefix_outside_ask(self):
        # `LC_ALL=C cat /etc/passwd` — pre-Q6 the assignment masked the
        # command name and the hook deferred entirely.
        out = self._decision("LC_ALL=C cat /etc/passwd", "ask")
        self.assertIn(
            "/etc/passwd",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_env_prefix_workspace_allow(self):
        self._decision("LC_ALL=C cat in.txt", "allow")

    def test_multiple_env_prefix_outside_ask(self):
        self._decision("FOO=1 BAR=2 cat /etc/passwd", "ask")

    def test_subscripted_env_prefix_outside_ask(self):
        # bash 5.3.15 peels `FOO[0]=x` and runs the reader behind it, array or
        # not; pre-Q214 the hook read `FOO[0]=x` as the command and was silent.
        for prefix in ("FOO[0]=x", "FOO[0]+=x", "FOO[a[0]]=x", 'FOO["0"]=x',
                       "A=1 FOO[1]=x B=2"):
            with self.subTest(prefix=prefix):
                self._decision(f"{prefix} cat /etc/q214-fake", "ask")

    def test_a_word_bash_runs_as_a_command_is_not_peeled(self):
        # The first `]` at depth 0 closes, so this is a command name to bash,
        # which opens no file.
        self._defer("FOO[a]b]=x cat /etc/q214-fake")

    def test_env_prefix_before_grep_outside_ask(self):
        # Make sure prog-suppression still works after stripping env prefix.
        self._decision("LC_ALL=C grep -e PAT /etc/passwd", "ask")

    def test_env_prefix_only_defers(self):
        # `FOO=bar` alone is a pure shell assignment — no command, defer.
        self._defer("FOO=bar")

    def test_env_prefix_in_second_group_outside_ask(self):
        # Prefix on a later group in a chain is still stripped.
        self._decision("cat in.txt && LC_ALL=C cat /etc/passwd", "ask")

    # --- shell-keyword prefix (Q28) -----------------------------------------

    def test_keyword_until_grep_outside_ask(self):
        # `until grep …` — pre-Q28 the `until` keyword masked the SPEC lookup
        # and the whole group deferred.
        out = self._decision("until grep -q PAT /etc/q28-fake-target; do :; done", "ask")
        self.assertIn(
            "/etc/q28-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_keyword_if_cat_outside_ask(self):
        self._decision("if cat /etc/q28-fake-target; then :; fi", "ask")

    def test_keyword_if_cat_workspace_allow(self):
        self._decision("if cat in.txt; then :; fi", "allow")

    def test_keyword_prefix_prog_suppression_preserved(self):
        # prog-suppression must still fire after the keyword is stripped.
        self._decision("if grep -e PAT /etc/q28-fake-target; then :; fi", "ask")

    def test_keyword_prefix_env_prefix_combined_ask(self):
        # bash order: reserved word, then inline env assignment, then command.
        self._decision("until LC_ALL=C grep -q PAT /etc/q28-fake-target; do :; done", "ask")

    def test_loop_body_do_prefix_outside_ask(self):
        # The `do cat …` body group is its own token group after `;` splitting.
        self._decision("for f in a; do cat /etc/q28-fake-target; done", "ask")

    def test_time_options_prefix_outside_ask(self):
        # `time`'s `-p` and `--` are its own; bash 5.3.15 runs `cat` behind
        # each (Q241).
        for c in ("time -p", "time --", "time -p --", "time -p LC_ALL=C"):
            with self.subTest(c=c):
                self._decision(c + " cat /etc/q28-fake-target", "ask")

    def test_time_before_an_option_is_judged_as_usr_bin_time(self):
        # bash 5.3.15 runs a program named `-p` for each of these, but under
        # `--posix` and in dash `time` before an option is `/usr/bin/time`,
        # which runs `cat` (Q319). `time -- -p` runs `-p` in all three.
        for c in ('time -p -p', 'time "-p"', "time '-p'", 'time -p -p --'):
            with self.subTest(c=c):
                self._decision(c + " cat /etc/q28-fake-target", "ask")
        for c in ("sh -c 'time -p -p cat /etc/q28-fake-target'",
                  "bash --posix -c 'time -p -p cat /etc/q28-fake-target'"):
            with self.subTest(c=c):
                self._decision(c, "ask")
        self._defer("time -- -p cat /etc/q28-fake-target")

    def test_oneline_for_do_loopvar_outside_ask(self):
        # Pre-Q28 the `do` on the same line masked the guarded command and the
        # one-line `for … do … done` loop deferred; now the loop variable is
        # resolved and an outside candidate prompts.
        self._decision("for f in /etc/q28-fake-target; do cat $f; done", "ask")

    def test_oneline_for_do_loopvar_workspace_allow(self):
        self._decision("for f in in.txt; do cat $f; done", "allow")

    # --- a loop binding reaches into a command substitution ------------------

    def test_loopvar_inside_substitution_is_resolved(self):
        # The binding is carried into the substitution recursion, so an
        # in-workspace loop no longer blocks. Before this it denied, on advice
        # ("write the literal path") that cannot be followed: the path is
        # already as literal as a loop variable gets. The verdict is `defer`
        # rather than `allow` because a substitution's `guarded` is discarded
        # by design (Q33) — the point is that nothing is flagged.
        self._defer('for f in in.txt sub.txt; do echo "$(wc -l < "$f")"; done')
        self._defer('for f in in.txt sub.txt; do echo "($(wc -l < $f))"; done')
        # The control: identical command with no substitution, which resolved
        # the binding before this change and still does.
        self._decision('for f in in.txt sub.txt; do wc -l < "$f"; done', "allow")

    def test_loopvar_inside_substitution_still_finds_outside(self):
        # Carrying the binding must not stop an outside candidate being found.
        self._decision(
            'for f in in.txt /q1-fake-outside; do echo "$(cat "$f")"; done',
            "ask")

    def test_loopvar_union_covers_every_binding_in_the_string(self):
        # Two loops bind the same name. The substitution scan runs once for the
        # whole string and has no position to snapshot at, so it answers for
        # the UNION of both value sets — a superset of either, which can find
        # more paths and never fewer. Over-strict here, in the secure
        # direction: the substitution sits in the first loop only.
        self._decision(
            'for f in in.txt; do echo "$(cat $f)"; done; '
            'for f in /q1-fake-outside; do :; done', "ask")

    def test_loopvar_poisoned_name_is_not_carried(self):
        # A name reassigned as a scalar, re-bound by `read`, or bound to a list
        # the hook can't read is blacklisted rather than carried: once no
        # binding describes it, leaving the token unexpanded is what blocks it.
        self._decision('for f in in.txt; do read f; echo "$(cat $f)"; done',
                       "deny")
        self._decision('for f in in.txt; do f=/q1-fake-outside; '
                       'echo "$(cat $f)"; done', "deny")
        self._decision('for f in $UNRESOLVABLE; do echo "$(cat $f)"; done',
                       "deny")

    # --- heredoc / here-string (Q4) -----------------------------------------

    def test_here_string_path_like_content_allow(self):
        # `<<<` content is stdin data, not a file path — must not be flagged
        # even when it looks like an outside-workspace path.
        self._decision('cat <<<"/etc/foo"', "allow")

    def test_heredoc_path_like_delimiter_allow(self):
        # `<<TAG` delimiter is a sentinel string, not a file path. Even when
        # the delimiter resembles an outside path, the hook must not flag it.
        # (Heredoc body lines are dropped before parsing as of Q60 — see
        # StripHeredocBodiesTests and Issue60EndToEndTests.)
        self._decision("cat <</etc/passwd\nbody\n", "allow")

    # --- device allowlist ---------------------------------------------------

    def test_cat_dev_null_allow(self):
        self._decision("cat /dev/null", "allow")

    def test_redirect_to_dev_null_allow(self):
        self._decision("cat in.txt > /dev/null", "allow")

    def test_cat_dev_stdin_allow(self):
        # Verifies raw-token match: /dev/stdin realpath-resolves to /dev/fd/0
        # on darwin and /proc/self/fd/0 on Linux, but the literal token is
        # what users write.
        self._decision("cat /dev/stdin", "allow")

    def test_cat_dev_fd_numeric_allow(self):
        self._decision("cat /dev/fd/3", "allow")

    def test_cat_dev_sda_outside_ask(self):
        # Only the explicit allowlist bypasses; other /dev/ paths still ask.
        self._decision("cat /dev/sda1", "ask")

    # --- Claude per-session temp allow (Q21) --------------------------------
    # Claude Code writes each background task's output to
    # /tmp/claude-<uid>/<encoded-project>/<session-uuid>/tasks/<id>.output and
    # the agent reads it back. That is the agent's own scratch, not the boundary
    # this hook guards, so it's allowed — but ONLY for the current session.
    # Paths come from guard.claude_tmp_root() so they match what the script
    # computes on this platform (the Windows root has no uid suffix); the dirs
    # need not exist (the script resolves lexically and the subprocess never
    # execs the command). Synthetic project/uuid segments, per the repo rule on
    # never using real outside paths in fixtures.

    def _session_tmp(self, session_id, name="abc.output"):
        return os.path.join(
            guard.claude_tmp_root(), "-Users-me-proj",
            session_id, "tasks", name)

    def test_claude_session_tmp_read_allow(self):
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self._decision(f"cat {sh(self._session_tmp(sess))}", "allow",
                       session_id=sess)

    def test_claude_session_tmp_tail_allow(self):
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self._decision(f"tail -20 {sh(self._session_tmp(sess))}", "allow",
                       session_id=sess)

    def test_claude_session_tmp_redirect_target_allow(self):
        # Writing into the current session's scratch via a redirect is allowed.
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self._decision(f"cat in.txt > {sh(self._session_tmp(sess, 'log'))}",
                       "allow", session_id=sess)

    def _session_scratchpad(self, session_id, name="note.txt"):
        return os.path.join(
            guard.claude_tmp_root(), "-Users-me-proj",
            session_id, "scratchpad", name)

    def test_claude_session_scratchpad_write_allow(self):
        # The session's whole scratch tree — not just task output — is exempt
        # for write commands too, which is what the README now promises. (#126)
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self._decision(f"echo hi | tee {sh(self._session_scratchpad(sess))}",
                       "allow", session_id=sess)

    def test_claude_other_session_scratchpad_write_denied(self):
        # The read-write exemption stops at the session boundary.
        owner = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        current = "ffffffff-0000-1111-2222-333333333333"
        self._decision(f"cp in.txt {sh(self._session_scratchpad(owner))}",
                       "deny", session_id=current)

    def test_claude_other_session_tmp_read_denied(self):
        # A path carrying a DIFFERENT session's uuid is denied even for a read
        # — the cross-session leak the per-session scope prevents.
        owner = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        current = "ffffffff-0000-1111-2222-333333333333"
        out = self._decision(f"cat {sh(self._session_tmp(owner))}", "deny",
                             session_id=current)
        self.assertIn(self._session_tmp(owner),
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_claude_tmp_without_session_id_denied(self):
        # No session_id field (older CLI) -> nothing proves the tree is this
        # session's, so it is another's and denied.
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self._decision(f"cat {sh(self._session_tmp(sess))}", "deny")

    def test_claude_session_tmp_symlink_escape_still_ask(self):
        # Defense-in-depth: an `ln` staging an OUTSIDE target to a link that
        # lives inside the allowed session scratch must still be flagged. The
        # staged-path check runs before the session-tmp allow.
        sess = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        link = self._session_tmp(sess, "link")
        out = self._decision(
            f"ln -s /q21-fake-target {sh(link)} && cat {sh(link)}", "ask",
            session_id=sess)
        self.assertIn(link,
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    # --- ALLOWED_READ_PREFIXES end-to-end -----------------------------------
    # Claude Code writes workflow journals and sub-agent data under
    # ~/.claude/projects/. Reading them back should not prompt. The tests use a
    # synthetic path under the real ~/.claude/projects/ dir (the dirs need not
    # exist — the hook resolves lexically). Write commands must still prompt.

    def _claude_projects_path(self, *parts):
        """Return a synthetic path under ~/.claude/projects/.

        Plain, like every other path helper here — callers quote it with ``sh()``
        at the point of interpolation. Quoting inside the helper too would double
        it, and the doubled token parses back as a filename that literally
        contains quote characters.
        """
        cpd = guard.claude_projects_dir()
        if cpd is None:
            self.skipTest("home not resolvable, skipping ~/.claude/projects/ tests")
        return os.path.join(cpd, *parts)

    def test_cat_claude_projects_allow(self):
        # Reading a workflow journal under ~/.claude/projects/ is allowed.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"cat {sh(target)}", "allow")

    def test_grep_claude_projects_allow(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "subagents", "data.json")
        self._decision(f"grep 'key' {sh(target)}", "allow")

    def test_head_claude_projects_allow(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"head -20 {sh(target)}", "allow")

    def test_tail_claude_projects_allow(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"tail -f {sh(target)}", "allow")

    def test_cp_from_claude_projects_ask(self):
        # cp reads source and writes dest — write command; prefix exemption
        # does NOT apply even when the source is under ~/.claude/projects/.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"cp {sh(target)} ./local-copy.jsonl", "ask")

    def test_cp_to_claude_projects_ask(self):
        # Writing into ~/.claude/projects/ is also not exempt.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "out.txt")
        self._decision(f"cp ./in.txt {sh(target)}", "ask")

    def test_rm_claude_projects_ask(self):
        # Deletion is a write command; exemption does not apply.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"rm {sh(target)}", "ask")

    def test_redirect_to_claude_projects_ask(self):
        # A redirect target is conservative (is_read=False) even for
        # allowed prefixes — the hook can't verify the redirect direction.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "out.txt")
        self._decision(f"cat in.txt > {sh(target)}", "ask")

    def test_sed_inplace_claude_projects_ask(self):
        # Q36: `sed -i` mutates its file operand — write mode; the read
        # exemption must not apply (memory files feed future sessions'
        # context, so a silent in-place write is an injection vector).
        target = self._claude_projects_path(
            "-Users-me-proj", "memory", "MEMORY.md")
        self._decision(f"sed -i 's/a/b/' {sh(target)}", "ask")

    def test_sed_inplace_cluster_claude_projects_ask(self):
        # `-ni` cluster: the `i` inside a short-option run still counts.
        target = self._claude_projects_path(
            "-Users-me-proj", "memory", "MEMORY.md")
        self._decision(f"sed -ni 's/a/b/p' {sh(target)}", "ask")

    def test_sed_read_only_claude_projects_allow(self):
        # Plain sed (no -i) stays a read — exemption applies.
        target = self._claude_projects_path(
            "-Users-me-proj", "memory", "MEMORY.md")
        self._decision(f"sed -n '1,10p' {sh(target)}", "allow")

    def test_awk_inplace_claude_projects_ask(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "memory", "MEMORY.md")
        self._decision(f"awk -i inplace '{{print}}' {sh(target)}", "ask")

    def test_yq_inplace_claude_projects_ask(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "data.yaml")
        self._decision(f"yq -i '.a = 1' {sh(target)}", "ask")

    def test_sort_output_claude_projects_ask(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "out.txt")
        self._decision(f"sort -o {sh(target)} ./in.txt", "ask")

    def test_sort_read_claude_projects_allow(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"sort {sh(target)}", "allow")

    def test_sed_inplace_workspace_allow(self):
        # Write-mode detection only disables the exemption; in-workspace
        # files are unaffected.
        self._decision("sed -i 's/a/b/' ./notes.txt", "allow")

    def test_sed_bsd_empty_suffix_expanded_script_allow(self):
        # The reported command: `$a` is the script under BSD sed.
        self._decision(
            'a=$(python3 scripts/queue.py rank) && '
            'sed -i \'\' "s/^rank: .*/rank: $a/" ./notes.txt', "allow")

    def test_uniq_output_claude_projects_ask(self):
        # Q37: `uniq IN OUT` writes the second positional — write context,
        # exemption must not apply to the output even under the read prefix.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "out.txt")
        self._decision(f"uniq ./in.txt {sh(target)}", "ask")

    def test_uniq_read_claude_projects_allow(self):
        # Single operand is a pure read — exemption still applies.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"uniq {sh(target)}", "allow")

    def test_uniq_exempt_input_workspace_output_allow(self):
        # Per-operand classification: the input keeps the read exemption
        # while the in-workspace output is fine — no prompt.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"uniq {sh(target)} ./deduped.txt", "allow")

    def test_uniq_flag_value_not_an_output_allow(self):
        # `-f 1` is consumed as a field count; with the old cat alias it
        # became a positional and shifted the operand indices.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"uniq -f 1 {sh(target)}", "allow")

    def test_xxd_output_claude_projects_ask(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "dump.hex")
        self._decision(f"xxd ./in.bin {sh(target)}", "ask")

    def test_xxd_reverse_output_claude_projects_ask(self):
        # `xxd -r IN OUT` also writes the second positional; `-s 0x10` is
        # consumed so the operand indices stay aligned.
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "rebuilt.bin")
        self._decision(f"xxd -r -s 0x10 ./dump.hex {sh(target)}", "ask")

    def test_xxd_read_claude_projects_allow(self):
        target = self._claude_projects_path(
            "-Users-me-proj", "wf_abc123", "journal.jsonl")
        self._decision(f"xxd -l 64 {sh(target)}", "allow")

    def test_uniq_output_workspace_allow(self):
        # Both operands in-workspace: unaffected by the write classification.
        self._decision("uniq ./in.txt ./out.txt", "allow")

    def test_read_allow_prefixes_env_var(self):
        # WORKSPACE_GUARD_READ_ALLOW_PREFIXES lets users add their own prefixes.
        with tempfile.TemporaryDirectory() as td:
            td = os.path.realpath(td)
            target = os.path.join(td, "safe-data.json")
            out = run_hook(f"cat {sh(target)}", self.workspace,
                           env_extra={"WORKSPACE_GUARD_READ_ALLOW_PREFIXES": td})
            self.assertIsNotNone(out)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_read_allow_prefix_does_not_exempt_write_command(self):
        # Even with a user-configured prefix, write commands must still prompt.
        # Use a synthetic path outside /tmp to avoid the host-temp deny path.
        fake_prefix = "/var/fake-read-allow-test"
        target = fake_prefix + "/safe-data.json"
        out = run_hook(f"cp ./in.txt {sh(target)}", self.workspace,
                       env_extra={"WORKSPACE_GUARD_READ_ALLOW_PREFIXES": fake_prefix})
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    # --- alias end-to-end ---------------------------------------------------

    def test_egrep_outside_ask(self):
        self._decision("egrep PAT /etc/hosts", "ask")

    def test_gawk_workspace_allow(self):
        self._decision("gawk '{print}' in.txt", "allow")

    def test_gsed_gets_what_sed_gets(self):
        # Q341: each of these deferred, so the operator's own rules decided.
        for cmd, want in (("gsed -i 's/a/b/' /etc/q341-fake/y", "ask"),
                          ("gsed -n '/x/w /etc/q341-fake/x' in.txt", "ask"),
                          ("/opt/homebrew/bin/gsed 's/a/b/' /etc/q341-fake/y",
                           "ask"),
                          ("gsed 's/a/b/' in.txt", "allow")):
            with self.subTest(cmd=cmd):
                self._decision(cmd, want)

    def test_sed_l_read_both_ways(self):
        # Q374: BSD `-l` takes no argument, so macOS sed reads the outside file
        # after `-l p`; GNU's takes N, and the GNU reading still holds.
        for cmd, want in (("sed -l p /etc/q374-fake", "ask"),
                          ("/usr/bin/sed -l p /etc/q374-fake", "ask"),
                          ("sed -l 5 p /etc/q374-fake", "ask"),
                          ("sed -l 5 p in.txt", "allow"),
                          ("gsed -l 5 p in.txt", "allow"),
                          ("sed -l p in.txt", "allow"),
                          ("""sed -l -i '' "s/x/$v/" in.txt""", "allow")):
            with self.subTest(cmd=cmd):
                self._decision(cmd, want)

    # --- rg end-to-end ------------------------------------------------------

    def test_rg_glob_workspace_allow(self):
        # Q3 motivating case: `-g '*.py'` must not flag '*.py' as outside.
        self._decision("rg -g '*.py' PAT in.txt", "allow")

    def test_rg_outside_ask(self):
        self._decision("rg PAT /etc/hosts", "ask")

    def test_rg_type_workspace_allow(self):
        self._decision("rg -t py PAT in.txt", "allow")

    # --- yq end-to-end (Q10) ------------------------------------------------

    def test_yq_workspace_allow(self):
        self._decision("yq .foo in.txt", "allow")

    def test_yq_outside_ask(self):
        out = self._decision("yq .x /etc/hosts", "ask")
        self.assertIn(
            "/etc/hosts",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_yq_from_file_outside_ask(self):
        # Both kislyuk and mikefarah read the program/expression from FILE.
        self._decision("yq --from-file /etc/evil.yq in.txt", "ask")

    def test_yq_short_f_outside_ask(self):
        # kislyuk's jq-pass-through -f. For mikefarah this is --front-matter
        # (a string value), but an absolute outside path is unusual there and
        # asking is the secure default.
        self._decision("yq -f /etc/evil.jq in.txt", "ask")

    def test_yq_slurpfile_outside_ask(self):
        self._decision("yq --slurpfile d /etc/hosts . in.txt", "ask")

    def test_yq_mikefarah_output_format_outside_file_ask(self):
        # The motivating mikefarah-aware case: expression omitted, flag value
        # is a format name. If `-o` were declared as consume:1, the value
        # would be eaten and the outside file silently allowed.
        out = self._decision("yq -o json /etc/passwd", "ask")
        self.assertIn(
            "/etc/passwd",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_yq_mikefarah_indent_outside_file_ask(self):
        self._decision("yq -I 2 /etc/passwd", "ask")

    def test_yq_kislyuk_arg_outside_ask(self):
        # `--arg NAME VAL` must consume cleanly so the trailing file is the
        # one that gets flagged — not NAME or VAL.
        out = self._decision("yq --arg n v .x /etc/hosts", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("/etc/hosts", reason)
        self.assertNotIn(" n,", reason)
        self.assertNotIn(" v,", reason)

    def test_yq_program_only_workspace_allow(self):
        # `.a/.b` is a yq expression, not a path — same shape as the jq
        # decision-table row.
        self._decision("yq '.a/.b' in.txt", "allow")

    def test_yq_inplace_workspace_allow(self):
        # mikefarah `-i` (boolean inplace) — falls through as zero-arg.
        self._decision("yq -i .foo in.txt", "allow")

    def test_yq_pipe_chain_workspace_allow(self):
        self._decision("cat in.txt | yq .foo", "allow")

    # --- Q9: cat-family commands (dedicated rows + aliases) -----------------

    def test_sort_workspace_allow(self):
        self._decision("sort in.txt", "allow")

    def test_sort_output_outside_ask(self):
        # `-o /etc/out.txt` writes outside — must ask, citing /etc/out.txt.
        out = self._decision("sort -o /etc/out.txt in.txt", "ask")
        self.assertIn(
            "/etc/out.txt",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_sort_output_inside_allow(self):
        self._decision("sort -o sorted.txt in.txt", "allow")

    def test_sort_files0_from_outside_ask(self):
        self._decision("sort --files0-from=/etc/hosts", "ask")

    def test_sort_separator_does_not_leak_as_file(self):
        # Regression: -t : -k 1 must consume values, not flag them.
        self._decision("sort -t : -k 1 in.txt", "allow")

    def test_wc_workspace_allow(self):
        self._decision("wc -l in.txt", "allow")

    def test_wc_outside_ask(self):
        self._decision("wc -l /etc/passwd", "ask")

    def test_wc_files0_from_outside_ask(self):
        # Inline `=` form: pre-Q9 cat-alias would have silently dropped it.
        self._decision("wc --files0-from=/etc/list", "ask")

    def test_diff_workspace_allow(self):
        with open(os.path.join(self.workspace, "other.txt"), "w") as f:
            f.write("hi\n")
        self._decision("diff in.txt other.txt", "allow")

    def test_diff_outside_ask(self):
        self._decision("diff in.txt /etc/hosts", "ask")

    def test_diff_from_file_outside_ask(self):
        self._decision("diff --from-file=/etc/hosts in.txt", "ask")

    def test_file_workspace_allow(self):
        self._decision("file in.txt", "allow")

    def test_file_outside_ask(self):
        self._decision("file /etc/passwd", "ask")

    def test_file_dash_f_outside_ask(self):
        self._decision("file -f /etc/list.txt", "ask")

    def test_hexdump_workspace_allow(self):
        self._decision("hexdump in.txt", "allow")

    def test_hexdump_outside_ask(self):
        self._decision("hexdump /etc/passwd", "ask")

    def test_hexdump_format_file_outside_ask(self):
        self._decision("hexdump -f /etc/fmt.txt in.txt", "ask")

    # Cat-shape aliases: pick a couple of representative end-to-end checks
    # rather than re-testing each alias — the alias resolution table is
    # already covered by SpecShapeTests.
    def test_less_outside_ask(self):
        self._decision("less /var/log/syslog", "ask")

    def test_tac_workspace_allow(self):
        self._decision("tac in.txt", "allow")

    def test_zcat_workspace_allow(self):
        self._decision("zcat in.txt", "allow")

    def test_zcat_outside_ask(self):
        self._decision("zcat /etc/archive.gz", "ask")

    def test_cmp_outside_ask(self):
        self._decision("cmp in.txt /etc/hosts", "ask")

    # --- Q11 PR1: cp / mv / tee end-to-end ----------------------------------

    def test_cp_inside_workspace_allow(self):
        # `cp SRC DEST` where both are inside the workspace — must allow.
        with open(os.path.join(self.workspace, "src.txt"), "w") as f:
            f.write("hi\n")
        self._decision("cp src.txt dst.txt", "allow")

    def test_cp_outside_source_ask(self):
        # `cp /etc/passwd ./local` — outside source must ask.
        out = self._decision("cp /etc/passwd ./local", "ask")
        self.assertIn(
            "/etc/passwd",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_cp_outside_dest_ask(self):
        # `cp ./in.txt /etc/exfil` — outside dest must ask (the net-new
        # coverage Q11 adds).
        out = self._decision("cp ./in.txt /etc/exfil", "ask")
        self.assertIn(
            "/etc/exfil",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_cp_target_directory_outside_ask(self):
        # `cp -t /etc a.txt` — DIR must be checked. (Non-temp outside dir so the
        # target-directory parsing intent isn't entangled with host-temp deny.)
        out = self._decision("cp -t /etc in.txt", "ask")
        self.assertIn(
            "/etc",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_cp_target_directory_inline_outside_ask(self):
        self._decision("cp --target-directory=/etc in.txt", "ask")

    def test_cp_recursive_outside_ask(self):
        self._decision("cp -r ./dir /etc/exfil", "ask")

    def test_cp_after_cd_relative_outside_ask(self):
        # `cd /etc && cp passwd out` — both positionals resolve outside
        # the workspace via Q7's cd-tracking (/etc/passwd, /etc/out).
        self._decision("cd /etc && cp passwd out", "ask")

    def test_mv_inside_workspace_allow(self):
        with open(os.path.join(self.workspace, "src.txt"), "w") as f:
            f.write("hi\n")
        self._decision("mv src.txt dst.txt", "allow")

    def test_mv_outside_dest_tilde_ask(self):
        # `mv .env ~/leaked` — `~` is runtime-expanded; secure-by-default ask.
        out = self._decision("mv in.txt ~/leaked", "ask")
        self.assertIn(
            "~/leaked",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_mv_outside_source_ask(self):
        self._decision("mv /etc/payload ./app.py", "ask")

    def test_tee_inside_workspace_allow(self):
        self._decision("tee log.txt", "allow")

    def test_tee_outside_ask(self):
        out = self._decision("tee /etc/hosts", "ask")
        self.assertIn(
            "/etc/hosts",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_tee_append_outside_ask(self):
        self._decision("tee -a /var/log/syslog", "ask")

    def test_pipe_into_tee_inside_allow(self):
        # `echo foo | tee log.txt` — pipe source is unguarded (echo is not in
        # SPEC), tee target is inside workspace. Decision is allow.
        self._decision("echo foo | tee log.txt", "allow")

    def test_pipe_into_tee_outside_ask(self):
        self._decision("echo foo | tee /etc/hosts", "ask")

    # --- Q11 PR2: rm end-to-end ---------------------------------------------

    def test_rm_inside_workspace_allow(self):
        # `rm ./build` inside the workspace — allow.
        self._decision("rm -rf ./build", "allow")

    def test_rm_outside_absolute_ask(self):
        out = self._decision("rm -rf /etc/q11-fake-target", "ask")
        self.assertIn(
            "/etc/q11-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_rm_traversal_outside_ask(self):
        # `rm -rf ../../../…/etc/foo` from inside the workspace escapes via
        # realpath. Over-traversal clamps at `/`, so this deterministically
        # resolves to /etc/foo (outside, and not host-temp) on any platform —
        # the temp workspace itself may live under /tmp or /var/folders.
        nested = os.path.join(self.workspace, "sub")
        os.mkdir(nested)
        self._decision("rm -rf ../../../../../../../../etc/foo", "ask", cwd=nested)

    def test_rm_tilde_outside_ask(self):
        out = self._decision("rm ~/secret", "ask")
        self.assertIn(
            "~/secret",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_rm_after_cd_outside_ask(self):
        # `cd /etc && rm passwd` — Q7 cd-tracking re-roots `passwd` to /etc.
        self._decision("cd /etc && rm passwd", "ask")

    def test_rm_mixed_positionals_one_outside_ask(self):
        # Mixed list — any outside positional triggers ask, citing only it.
        out = self._decision("rm -rf in.txt /etc/q11-fake-target", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("/etc/q11-fake-target", reason)
        self.assertNotIn("in.txt", reason)

    def test_rm_double_dash_then_outside_ask(self):
        # `rm -- /etc/passwd` — end-of-options doesn't change the workspace
        # check; absolute outside path still asks.
        self._decision("rm -- /etc/q11-fake-target", "ask")

    # --- Q11 PR3: dd end-to-end ---------------------------------------------

    def test_dd_inside_workspace_allow(self):
        # `dd if=./in of=./out` — both operands inside workspace.
        self._decision("dd if=./in of=./out bs=1M", "allow")

    def test_dd_outside_of_ask(self):
        out = self._decision(
            "dd if=/dev/urandom of=/etc/q11-fake-target bs=1M count=1", "ask",
        )
        self.assertIn(
            "/etc/q11-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_dd_outside_if_ask(self):
        out = self._decision("dd if=/etc/passwd of=./out", "ask")
        self.assertIn(
            "/etc/passwd",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_dd_dev_allowlisted_of_inside_allow(self):
        # `/dev/null` is allowlisted; ./out inside workspace.
        self._decision("dd if=./in of=/dev/null", "allow")

    def test_dd_no_operands_allow(self):
        # Bare `dd` is guarded but has no file operands — must allow, not defer.
        self._decision("dd", "allow")

    def test_dd_only_value_operands_allow(self):
        self._decision("dd bs=1M count=10", "allow")

    def test_dd_iflag_lookalike_not_treated_as_file_allow(self):
        # `iflag=fullblock` must not be parsed as `if=lag=fullblock`.
        self._decision("dd if=./in of=./out iflag=fullblock", "allow")

    def test_dd_after_cd_relative_outside_ask(self):
        # `cd /etc && dd if=passwd of=./out` — Q7 cd-tracking re-roots `passwd`
        # to /etc, which is outside the workspace.
        self._decision("cd /etc && dd if=passwd of=./out", "ask")

    def test_dd_tilde_outside_ask(self):
        out = self._decision("dd if=./in of=~/leaked", "ask")
        self.assertIn(
            "~/leaked",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    # --- defer paths --------------------------------------------------------

    def test_unguarded_command_defers(self):
        self._defer("ls /etc")

    def test_empty_command_defers(self):
        self._defer("   ")

    def test_unbalanced_quotes_defers(self):
        # shlex raises -> hook defers silently.
        self._defer('cat "unclosed')

    def test_unguarded_command_redirect_outside_ask(self):
        # A redirect is a shell-level write the hook resolves regardless of the
        # command word, so `ls > /etc/out.txt` — an unguarded command — is
        # honored on its redirect target and asks for the outside path (Q26).
        out = self._decision("ls > /etc/out.txt", "ask")
        self.assertIn(
            "/etc/out.txt",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_unguarded_command_positional_outside_still_defers(self):
        # Only redirect *targets* are checked for unguarded commands, not their
        # positionals: `ls /etc` has no SPEC row and no redirect, so it defers.
        self._defer("ls /etc")


class SplitOperatorRunsTests(unittest.TestCase):
    """`split_operator_runs` decomposes a glued operator-run token into its
    individual operators (Q27) — including the newline peel it subsumes (Q18) —
    while leaving word tokens (quoted strings containing an operator char or a
    newline) untouched."""

    # --- newline peel (formerly split_newline_separators, Q18) ---------------

    def test_semicolon_newline_run_split(self):
        self.assertEqual(
            guard.split_operator_runs([";\n"]), [";", "\n"])

    def test_pipe_newline_run_split(self):
        self.assertEqual(
            guard.split_operator_runs(["|\n"]), ["|", "\n"])

    def test_blank_line_double_newline_split(self):
        self.assertEqual(
            guard.split_operator_runs(["\n\n"]), ["\n", "\n"])

    def test_redirect_newline_run_split(self):
        self.assertEqual(
            guard.split_operator_runs(["&>\n"]), ["&>", "\n"])

    def test_operator_without_newline_unchanged(self):
        self.assertEqual(guard.split_operator_runs(["&&"]), ["&&"])

    def test_quoted_word_with_newline_left_intact(self):
        # A filename/string from quotes contains non-punctuation chars, so it
        # is a word token and must NOT be split even though it has a newline.
        self.assertEqual(
            guard.split_operator_runs(["line1\nline2"]), ["line1\nline2"])

    def test_plain_tokens_pass_through(self):
        self.assertEqual(
            guard.split_operator_runs(["grep", "PAT", "f.txt"]),
            ["grep", "PAT", "f.txt"])

    # --- glued operator runs (Q27) -------------------------------------------

    def test_close_paren_semicolon_split(self):
        self.assertEqual(guard.split_operator_runs([");"]), [")", ";"])

    def test_double_open_paren_split(self):
        self.assertEqual(guard.split_operator_runs(["(("]), ["(", "("])

    def test_close_paren_paren_semicolon_split(self):
        self.assertEqual(
            guard.split_operator_runs(["));"]), [")", ")", ";"])

    def test_close_paren_andand_greedy_longest(self):
        # `)&&` -> `)` then the 2-char `&&`, not `)` `&` `&`.
        self.assertEqual(guard.split_operator_runs([")&&"]), [")", "&&"])

    def test_here_string_beats_double_less(self):
        # Longest-first: `<<<` wins over `<<` + `<`.
        self.assertEqual(guard.split_operator_runs(["<<<"]), ["<<<"])

    def test_ampersand_append_redirect_greedy(self):
        # Longest-first: `&>>` wins over `&>` + `>`.
        self.assertEqual(guard.split_operator_runs(["&>>"]), ["&>>"])

    def test_pipe_open_paren_split(self):
        self.assertEqual(guard.split_operator_runs(["|("]), ["|", "("])


class QuotedOperatorEndToEndTests(unittest.TestCase):
    """A quoted operator-only word is an operand, not a command boundary.

    `cat ';' /etc/passwd` passes `;` to `cat`. Reading it as a separator left
    `cat` with no operands and read `/etc/passwd` as a command name, so no
    guarded reader held an outside path and the guard returned a positive
    ALLOW — suppressing the user's own permission rules on that call rather
    than merely declining to add one.

    No file named `;` has to exist. Measured on bash 5.3.15 in a directory
    holding only `ok.txt`: `cat ';' ok.txt` prints
    `cat: ;: No such file or directory` then `hello`, rc=1 — so the whole
    reachability bar is a command string containing the quoted word."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def test_quoted_separator_does_not_hide_the_operand(self):
        for word in ("';'", '";"', r"\;", "'&&'", "'|'", "'&'"):
            with self.subTest(word=word):
                out = self._decision(
                    "cat %s /etc/qop-fake-target" % word, "ask")
                self.assertIn(
                    "/etc/qop-fake-target",
                    out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_real_separator_still_splits(self):
        # The control the fix must not break: an unquoted `;` is a boundary,
        # so the outside path belongs to the SECOND command and is still named.
        out = self._decision("cat in.txt; cat /etc/qop-real-target", "ask")
        self.assertIn(
            "/etc/qop-real-target",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_word_carrying_an_operator_char_was_never_split(self):
        # The negative control that localizes the mechanism to the split: a
        # token with any non-punctuation byte was left whole all along.
        out = self._decision("cat 'x;y' /etc/qop-mixed-target", "ask")
        self.assertIn(
            "/etc/qop-mixed-target",
            out["hookSpecificOutput"]["permissionDecisionReason"])


class NewlineSeparatorEndToEndTests(unittest.TestCase):
    """Newline-only command boundaries split into separate groups (Q18).

    Before the fix `shlex` swallowed `\\n` as whitespace, merging a command
    with the one on the next line into a single group — producing both false
    positives (the next command's tokens read as file args) and a false
    negative (a guarded command after an unguarded one escaped the guard)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def test_false_negative_guarded_after_unguarded_newline_ask(self):
        # The security regression: `echo` (unguarded) then a newline then a
        # guarded `grep` of an outside path. Pre-fix the whole thing merged
        # into the unguarded `echo` group and deferred (silent allow).
        out = self._decision("echo hi\ngrep PAT /etc/q18-fake-target", "ask")
        self.assertIn(
            "/etc/q18-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_false_positive_next_line_echo_not_a_file_arg(self):
        # The reported case (inverted order): a guarded `grep` of an outside
        # path, then a newline, then `echo` with an outside-looking string.
        # Pre-fix `echo` and its string merged into the grep group and were
        # flagged as file args. Post-fix only the real grep target is named.
        out = self._decision(
            'grep PAT /etc/q18-real-target\necho "/tmp/q18-echo-string"', "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("/etc/q18-real-target", reason)
        self.assertNotIn("/tmp/q18-echo-string", reason)
        self.assertNotIn("echo", reason)

    def test_newline_separates_guarded_groups_like_semicolon(self):
        # `cat in.txt <newline> cat OUTSIDE` — first reads a workspace file,
        # only the second is flagged. Mirrors the `;`-separator behavior.
        out = self._decision("cat in.txt\ncat /etc/q18-fake-target", "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("/etc/q18-fake-target", reason)
        self.assertNotIn("in.txt", reason)

    def test_workspace_only_multiline_allow(self):
        self._decision("cat in.txt\ngrep PAT in.txt", "allow")

    def test_trailing_semicolon_then_newline_allow(self):
        # Exercises the `;\n` combined-run token path end-to-end.
        self._decision("cat in.txt;\ngrep PAT in.txt", "allow")


class GluedOperatorRunEndToEndTests(unittest.TestCase):
    """Glued operator runs split into command boundaries (Q27).

    shlex's `punctuation_chars` returns adjacent operators as one token
    (`(cd x); …` -> `);`, `((cat …` -> `((`, `… ));`). Pre-fix none matched the
    separator vocab, so the group merged and the guarded command inside was
    never isolated — the whole string deferred (a silent pass to builtin
    permissions). Post-fix each operator is its own token, so the guarded
    command is checked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def test_close_paren_semicolon_guards_following_cat(self):
        # `);` glued: pre-fix the whole string merged into the subshell group
        # and deferred, so `cat OUTSIDE` escaped the guard.
        out = self._decision(
            "(echo hi); cat /etc/q27-fake-target", "ask")
        self.assertIn(
            "/etc/q27-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_double_paren_subshell_guarded(self):
        # `((` and `))` both glued (nested subshell). The guarded `cat` inside
        # is still isolated and its outside target flagged.
        out = self._decision(
            "((cat /etc/q27-fake-target))", "ask")
        self.assertIn(
            "/etc/q27-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_glued_operators_workspace_only_allow(self):
        # Same glued shapes but every target is in-workspace -> allow, not a
        # spurious prompt from the split introducing phantom file args.
        self._decision("(cat in.txt); grep PAT in.txt", "allow")

    def test_trailing_comment_removed_newline_kept(self):
        self.assertEqual(
            guard.strip_comments("tee log # note\nEXIT=1"),
            "tee log \nEXIT=1")

    def test_full_line_comment_removed(self):
        self.assertEqual(
            guard.strip_comments("# note\ncat f"), "\ncat f")

    def test_hash_in_single_quotes_kept(self):
        self.assertEqual(
            guard.strip_comments("grep '#include' f"), "grep '#include' f")

    def test_hash_in_double_quotes_kept(self):
        self.assertEqual(
            guard.strip_comments('echo "a # b"'), 'echo "a # b"')

    def test_midword_hash_not_a_comment(self):
        # bash only starts a comment at a word boundary; `file#1` is literal.
        self.assertEqual(guard.strip_comments("cat file#1"), "cat file#1")

    def test_dollar_hash_not_a_comment(self):
        # `$#` (positional count) — the `#` follows `$`, not a word boundary.
        self.assertEqual(guard.strip_comments("echo $#"), "echo $#")

    def test_escaped_hash_kept(self):
        self.assertEqual(guard.strip_comments(r"cat foo\#bar"), r"cat foo\#bar")

    def test_comment_after_operator(self):
        # `#` right after a `|`/`;` operator still starts a comment.
        self.assertEqual(guard.strip_comments("cat f |# c\ngrep x f"),
                         "cat f |\ngrep x f")


class StripHeredocBodiesTests(unittest.TestCase):
    """`strip_heredoc_bodies` drops heredoc body text from the raw command
    string, before shlex, so body content (HTML, scripts, path-like text,
    unbalanced quotes) is never tokenized as commands/file args (Q60, issue 83).
    The `<<WORD` operator and delimiter stay on the command line."""

    def test_body_dropped_terminator_removed(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<EOF\n</div>\nEOF"), "cat <<EOF\n")

    def test_redirect_on_heredoc_line_survives(self):
        # `cat <<EOF > out` — the redirect is on the command line, not the body.
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<EOF > out\nbody\nEOF"),
            "cat <<EOF > out\n")

    def test_quoted_delimiter_effective_form_matches(self):
        # `<<'EOF'` terminates on a line `EOF` (quotes removed for the match);
        # the operator/delimiter chars are preserved verbatim in the output.
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<'EOF'\ndon't\nEOF"),
            "cat <<'EOF'\n")

    def test_tab_strip_dash_delimiter_matches(self):
        # `<<-EOF` lets a tab-indented terminator match `EOF`.
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<-EOF\n\tx\n\tEOF"), "cat <<-EOF\n")

    def test_command_after_heredoc_preserved(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<EOF\nb\nEOF\ncat x"),
            "cat <<EOF\ncat x")

    def test_unbalanced_quote_body_stripped(self):
        # The body's lone quote would abort shlex; stripping it leaves clean
        # shell syntax with the command-line redirect intact.
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<'EOF' > out\nit's a test\nEOF"),
            "cat <<'EOF' > out\n")

    def test_multiple_heredocs_consumed_in_order(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<A <<B\naaa\nA\nbbb\nB"),
            "cat <<A <<B\n")

    def test_unterminated_body_swallowed_to_end(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<EOF\nbody line\nno terminator"),
            "cat <<EOF\n")

    def test_here_string_not_treated_as_heredoc(self):
        # `<<<` is a distinct operator — never arms a delimiter.
        self.assertEqual(
            guard.strip_heredoc_bodies('cat <<<"/etc/foo"'), 'cat <<<"/etc/foo"')

    def test_quoted_double_less_not_heredoc(self):
        # A `<<` inside quotes is literal text, not a heredoc operator.
        self.assertEqual(
            guard.strip_heredoc_bodies('echo "a<<b"\ncat x'), 'echo "a<<b"\ncat x')

    def test_arithmetic_shift_not_heredoc(self):
        # `$((1<<2))` is a shift; the following line must NOT be eaten as a body.
        self.assertEqual(
            guard.strip_heredoc_bodies("echo $((1<<2))\ncat x"),
            "echo $((1<<2))\ncat x")

    def test_double_paren_arithmetic_shift_not_heredoc(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("((1<<2))\ncat x"), "((1<<2))\ncat x")

    def test_double_less_in_comment_not_heredoc(self):
        # A `<<EOF` inside a `#` comment must not arm; the next line survives.
        self.assertEqual(
            guard.strip_heredoc_bodies("grep foo bar # <<EOF\ncat x"),
            "grep foo bar # <<EOF\ncat x")

    def test_no_heredoc_passthrough(self):
        self.assertEqual(
            guard.strip_heredoc_bodies("grep PAT f.txt\ncat g.txt"),
            "grep PAT f.txt\ncat g.txt")

    # --- expanded: hand back the bodies bash expands (Q35, Q50) --------------

    def collect(self, cmd):
        """(stripped command, bodies bash would expand) for `cmd`."""
        expanded = []
        return guard.strip_heredoc_bodies(cmd, expanded=expanded), expanded

    def test_expanded_skips_single_quoted_delimiter_body(self):
        self.assertEqual(
            self.collect("cat <<'EOF'\n$(id)\nEOF"), ("cat <<'EOF'\n", []))

    def test_expanded_skips_double_quoted_delimiter_body(self):
        self.assertEqual(
            self.collect('cat <<"EOF"\n$(id)\nEOF'), ('cat <<"EOF"\n', []))

    def test_expanded_skips_backslash_delimiter_body(self):
        # `<<\EOF` is quoting too — bash leaves the body literal.
        self.assertEqual(
            self.collect("cat <<\\EOF\n$(id)\nEOF"), ("cat <<\\EOF\n", []))

    def test_expanded_collects_unquoted_delimiter_body(self):
        self.assertEqual(
            self.collect("cat <<EOF\n$(id)\nEOF"),
            ("cat <<EOF\n", ["$(id)\nEOF"]))

    def test_expanded_skips_partially_quoted_delimiter_body(self):
        # `<<E'O'F` — any quoting in the word makes the whole delimiter quoted.
        self.assertEqual(
            self.collect("cat <<E'O'F\n$(id)\nEOF"), ("cat <<E'O'F\n", []))

    def test_expanded_mixed_delimiters_collect_only_unquoted(self):
        self.assertEqual(
            self.collect("cat <<'A' <<B\naaa\nA\nbbb\nB"),
            ("cat <<'A' <<B\n", ["bbb\nB"]))

    def test_expanded_command_after_collected_body_survives(self):
        self.assertEqual(
            self.collect("cat <<EOF\nbody\nEOF\ncat x"),
            ("cat <<EOF\ncat x", ["body\nEOF\n"]))

    def test_expanded_unterminated_body(self):
        self.assertEqual(
            self.collect("cat <<EOF\nbody line\nno terminator"),
            ("cat <<EOF\n", ["body line\nno terminator"]))

    def test_expanded_omitted_still_strips(self):
        # Q50: the body never stays in the returned string, so an odd quote in
        # it cannot color the scan of what follows.
        self.assertEqual(
            guard.strip_heredoc_bodies("cat <<EOF\ndon't\nEOF\ncat x"),
            "cat <<EOF\ncat x")

    # --- a substitution opens a fresh quote context (issue 169) -------------

    def test_heredoc_inside_quoted_substitution_stripped(self):
        # `$(…)` re-opens quoting in bash, so this `<<` is unquoted to the
        # shell even with the enclosing `"` still open. Tracked flat, the body
        # survived and its lone `"` aborted the whole parse.
        self.assertEqual(
            guard.strip_heredoc_bodies(
                'git commit -F "$(cat <<\'M\'\nhe said "hi\nM\n)" && cat x'),
            'git commit -F "$(cat <<\'M\'\n)" && cat x')

    def test_heredoc_inside_quoted_backticks_stripped(self):
        self.assertEqual(
            guard.strip_heredoc_bodies(
                'git commit -F "`cat <<\'M\'\nhe said "hi\nM\n`" && cat x'),
            'git commit -F "`cat <<\'M\'\n`" && cat x')

    def test_subshell_paren_does_not_close_substitution(self):
        # The inner `)` closes the subshell; only the outer one ends the body.
        self.assertEqual(
            guard.strip_heredoc_bodies(
                'echo "$( (cat <<\'M\'\nbody "x\nM\n) )" && cat x'),
            'echo "$( (cat <<\'M\'\n) )" && cat x')

    def test_quoted_arithmetic_shift_still_not_heredoc(self):
        # `"$((1<<2))"` is a shift inside quotes — the fresh context must not
        # reach it, or the next line would be eaten as a body.
        self.assertEqual(
            guard.strip_heredoc_bodies('echo "$((1<<2))"\ncat x'),
            'echo "$((1<<2))"\ncat x')

    def test_single_quoted_double_less_in_substitution_not_heredoc(self):
        self.assertEqual(
            guard.strip_heredoc_bodies('echo "$(grep -c \'<<\' f)"\ncat x'),
            'echo "$(grep -c \'<<\' f)"\ncat x')

    def test_nested_quotes_in_substitution_not_heredoc(self):
        self.assertEqual(
            guard.strip_heredoc_bodies('echo "$(echo "a<<b")"\ncat x'),
            'echo "$(echo "a<<b")"\ncat x')

    def test_expanded_collects_body_inside_quoted_substitution(self):
        # An unquoted delimiter is expanded wherever it sits, so the nested
        # body still reaches the command-substitution scan (Q35).
        self.assertEqual(
            self.collect('echo "$(cat <<M\n$(id)\nM\n)"'),
            ('echo "$(cat <<M\n)"', ["$(id)\nM\n"]))


class GlueDollarParenTests(unittest.TestCase):
    """`glue_dollar_paren` re-attaches `(` to a preceding `$` so `$(...)`
    reads as a runtime expansion, not a bare literal `$` filename (Q60)."""

    def test_dollar_paren_glued(self):
        self.assertEqual(
            guard.glue_dollar_paren(["cat", "$", "(", "echo", "x", ")"]),
            ["cat", "$(", "(", "echo", "x", ")"])

    def test_bare_dollar_not_glued_without_paren(self):
        self.assertEqual(
            guard.glue_dollar_paren(["grep", "foo", "bar", "$"]),
            ["grep", "foo", "bar", "$"])

    def test_subshell_paren_not_glued_to_word(self):
        # A `(` after a normal word (subshell group) is left alone.
        self.assertEqual(
            guard.glue_dollar_paren(["(", "cat", "f", ")"]),
            ["(", "cat", "f", ")"])


class CommandSubstitutionsTests(unittest.TestCase):
    """`command_substitutions` extracts the substitution bodies bash evaluates —
    `$(…)` and backtick — in unquoted/double-quoted context, skipping
    single-quoted literals and `$((…))` arithmetic (Q33)."""

    def test_double_quoted_dollar_paren(self):
        self.assertEqual(
            guard.command_substitutions('echo "$(mktemp)"'), ["mktemp"])

    def test_bare_dollar_paren(self):
        self.assertEqual(
            guard.command_substitutions("cat $(mktemp)"), ["mktemp"])

    def test_backtick(self):
        self.assertEqual(
            guard.command_substitutions("x=`mktemp -d`"), ["mktemp -d"])

    def test_single_quoted_skipped(self):
        # bash performs no substitution inside single quotes.
        self.assertEqual(
            guard.command_substitutions("echo '$(mktemp)'"), [])

    def test_backtick_in_single_quotes_skipped(self):
        self.assertEqual(
            guard.command_substitutions("echo '`mktemp`'"), [])

    def test_arithmetic_skipped(self):
        # `$((…))` is arithmetic expansion, not a command.
        self.assertEqual(
            guard.command_substitutions('echo "$((1 + 2))"'), [])

    def test_nested_returns_outermost_only(self):
        # The caller recurses into the returned body to find the inner one.
        self.assertEqual(
            guard.command_substitutions('echo "$(echo "$(cat f)")"'),
            ['echo "$(cat f)"'])

    def test_inner_double_quotes_in_body(self):
        self.assertEqual(
            guard.command_substitutions('echo "$(grep "a b" f)"'),
            ['grep "a b" f'])

    def test_unterminated_dollar_paren_yields_nothing(self):
        self.assertEqual(
            guard.command_substitutions('echo "$(cat f'), [])

    def test_unterminated_backtick_yields_nothing(self):
        self.assertEqual(guard.command_substitutions("echo `cat f"), [])

    def test_escaped_dollar_paren_not_a_substitution(self):
        # A backslash-escaped `$` is a literal, not a substitution.
        self.assertEqual(
            guard.command_substitutions(r'echo \$(mktemp)'), [])

    def test_two_substitutions(self):
        self.assertEqual(
            guard.command_substitutions('echo "$(a)" `b`'), ["a", "b"])

    def test_no_substitution(self):
        self.assertEqual(guard.command_substitutions("cat foo bar"), [])

    # --- quotes=False: how bash reads a heredoc body (Q50) -------------------

    def test_quotes_off_apostrophe_does_not_hide_substitution(self):
        self.assertEqual(
            guard.command_substitutions("don't $(cat f)", quotes=False),
            ["cat f"])

    def test_quotes_off_single_quoted_substitution_is_live(self):
        self.assertEqual(
            guard.command_substitutions("'$(cat f)'", quotes=False), ["cat f"])

    def test_quotes_off_odd_double_quote_does_not_hide_substitution(self):
        self.assertEqual(
            guard.command_substitutions('say "hi $(cat f)', quotes=False),
            ["cat f"])

    def test_quotes_off_backslash_still_escapes(self):
        self.assertEqual(
            guard.command_substitutions(r"don't \$(cat f)", quotes=False), [])

    def test_quotes_off_backtick_still_found(self):
        self.assertEqual(
            guard.command_substitutions("don't `cat f`", quotes=False),
            ["cat f"])

    def test_quotes_off_arithmetic_still_skipped(self):
        self.assertEqual(
            guard.command_substitutions("don't $((1 + 2))", quotes=False), [])


class QuotedSubstBodyEndToEndTests(unittest.TestCase):
    """A guarded command hidden in a quoted `"$(…)"` or backtick substitution is
    now parsed and its file ops flagged — closing the gap that the bare `$(…)`
    subshell split already covered (Q33). Substitution analysis only ever ADDS
    offenders: a clean body never turns a deferring outer command into `allow`,
    and a single-quoted literal stays a defer."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def _defer(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")

    def test_quoted_mktemp_in_unguarded_echo_denies(self):
        # echo is unguarded, so pre-fix the inner mktemp host-temp write was
        # invisible and the whole string deferred.
        self._decision('echo "$(mktemp -p /tmp q33.XXXX)"', "deny")

    def test_quoted_mktemp_assignment_denies(self):
        self._decision('x="$(mktemp)"', "deny")

    def test_backtick_mktemp_assignment_denies(self):
        self._decision("x=`mktemp`", "deny")

    def test_backtick_outside_read_asks(self):
        out = self._decision("echo `cat /etc/q33-fake-target`", "ask")
        self.assertIn("/etc/q33-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_quoted_grep_outside_read_names_inner_path(self):
        # Denies rather than asks: the outer `"$(…)"` is a token the hook can't
        # read, and a command carrying one is remediated before its boundary
        # question reaches a person. The inner path is still named in the
        # reason, which is what the assertion below pins.
        out = self._decision('cat "$(grep foo /etc/q33-fake-target)"', "deny")
        self.assertIn("/etc/q33-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_redirect_inside_subst_body_flagged(self):
        out = self._decision(
            'echo "$(cat in.txt > /etc/q33-fake-target)"', "ask")
        self.assertIn("/etc/q33-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_nested_substitution_outside_read_asks(self):
        out = self._decision(
            'echo "$(echo "$(cat /etc/q33-fake-target)")"', "ask")
        self.assertIn("/etc/q33-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_single_quoted_literal_defers(self):
        # bash does NOT substitute inside single quotes — the body is a literal
        # string, so no command runs and the hook must not fabricate an offender.
        self._defer("echo '$(mktemp -p /tmp q33.XXXX)'")

    def test_clean_in_workspace_subst_does_not_allow(self):
        # A clean guarded command inside a substitution must NOT flip the
        # deferring outer echo into an `allow` (substitution guarded is dropped).
        self._defer('echo "$(cat in.txt)"')

    def test_arithmetic_expansion_defers(self):
        self._defer('echo "$((1 + 2))"')

    def test_a_dollar_double_paren_closed_by_one_paren_is_judged(self):
        # bash runs `$((echo x) ; cmd)` as a substitution around a subshell,
        # not arithmetic (Q338).
        for shape in ('echo $((echo x) ; rm %s)', 'x=$((echo x) ; rm %s)',
                      'echo "$(echo "$((echo x) ; rm %s)")"'):
            with self.subTest(shape=shape):
                self._decision(shape % "/etc/q338-fake-target", "ask")

    def test_a_comment_in_quoted_arithmetic_is_judged(self):
        # In double quotes bash reads ` # ))` as a comment, so the `$((` does
        # not close there and runs as `$( (` (Q375). The heredoc was `allow`.
        for shape in ('echo "$(( 1 # ))\n) ; rm %s)"',
                      'echo "$(( 1 # (\n) ; rm %s ))"',
                      'cat <<EOF\n$(( 1 # ))\n) ; rm %s)\nEOF',
                      'echo "$(( 1 # \\\n))\n) ; rm %s)"'):
            with self.subTest(shape=shape):
                self._decision(shape % "/etc/q375-fake-target", "ask")

    def test_a_quoted_backslash_newline_in_the_comment_body_is_judged(self):
        # In double quotes bash drops it, so rm leaves the root; in a `${…}`
        # word it keeps it, so `<root>\⏎/x` is a sibling and not `<root>/x`.
        # Where `\` separates paths that one is inside the root.
        root = self.workspace
        cmds = ["echo \"$(( 1 # ))\n) ; rm '%s/.\\\n./../q375-x')\"" % root]
        if os.sep == "/":
            cmds.append("echo ${x:-$(( 1 # ))\n) ; rm '%s\\\n/q375-x')}" % root)
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                out = run_hook(cmd, root, project_dir=root)
                self.assertIsNotNone(out)
                self.assertIn(out["hookSpecificOutput"]["permissionDecision"],
                              ("ask", "deny"))
    def test_a_substitution_in_arithmetic_is_judged(self):
        # bash runs it, and a quote in arithmetic is text (Q362).
        for shape in ('echo "$(( $(rm %s) ))"', "echo $(( '$(rm %s)' ))"):
            with self.subTest(shape=shape):
                self._decision(shape % "/etc/q362-fake-target", "ask")

    def test_a_quoted_backslash_newline_in_arithmetic_braces_is_judged(self):
        # bash keeps it in a `${…}` word, so `<root>\⏎/x` is a sibling of the
        # root; where `\` separates paths it is inside, and allowed.
        if os.sep != "/":
            return
        root = self.workspace
        out = run_hook("echo \"$(( ${x:-$(( 1 # ))\n) ; rm '%s\\\n/q384-x'; "
                       "echo 1)} ))\"" % root, root, project_dir=root)
        self.assertIsNotNone(out)
        self.assertIn(out["hookSpecificOutput"]["permissionDecision"],
                      ("ask", "deny"))

    def test_unclosed_brace_levels_are_judged_inside_the_timeout(self):
        # Past 90s on main at d=24 (Q370), against run_hook's 10s. These are
        # the verdicts main gives at d=12; bash runs nothing for either.
        cmd = '${x:-$(' * 24 + 'echo ; rm /etc/q370-fake-target'
        self._defer('echo "' + cmd)
        self._decision('echo ' + cmd, "ask")


class SubstitutionResumesCommandEndToEndTests(unittest.TestCase):
    """The words after a substitution's close belong to the command it sits in
    (Q355). Each row's bash column was driven on 5.3.15 with a planted file."""

    TARGET = "/etc/q355-fake-target"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _verdict(self, cmd):
        out = run_hook(cmd.format(self.TARGET), self.workspace,
                       project_dir=self.workspace)
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def test_words_after_a_substitution_are_operands_not_a_command(self):
        # bash opens no file on any of these: they print words.
        for cmd in ("echo $(date) cat {}", "echo <(date) cat {}",
                    "echo $((1+1)) cat {}", "echo $(a) b $(c) cat {}",
                    "if echo $(date) cat {}; then :; fi", "echo <(date) {}",
                    "echo $(echo $(date) cat {})"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._verdict(cmd))

    def test_a_read_after_a_substitution_is_judged(self):
        # bash reads the file; each of these got an `allow` or a defer before.
        for cmd in ("cat <(echo a) {}", "cat <(echo a) <(echo b) {}",
                    "diff <(sort a) {}", "cat 2>(cat) <(echo a) {}",
                    "head -n $(echo 1) {}", "grep -c $(echo x) {}",
                    "sed -n $(echo 1)p {}",
                    "find . $(echo) -exec cat {} \\;"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")

    def test_a_substitution_that_may_expand_to_nothing_keeps_the_split(self):
        # bash runs the `cat` and reads the file on every row but `$((5))` and
        # `<(echo a)`, which it runs as a command and fails on. A resume here
        # would read `cat` as an operand of something that names no command.
        for cmd in ("$(echo) cat {}", "$(true) $(true) cat {}",
                    "${{X:-$(true)}} cat {}", "$X $(true) cat {}",
                    "$(echo /bin)/cat {}", "x=$(date) cat {}",
                    "x=<(date) cat {}", "x=$((1)) cat {}",
                    "env $(echo) cat {}", "env FOO=1 $(echo) cat {}",
                    "nice $(echo /bin)/cat {}", "timeout 5 $(echo) cat {}",
                    "timeout $((5)) cat {}", "nice -n $((5)) cat {}",
                    "command $(echo) cat {}", "exec $(echo) cat {}",
                    "nohup $(echo) cat {}", "xargs $(echo) cat {}",
                    "eval $(echo) cat {}", "$((5)) cat {}",
                    "<(echo a) cat {}", "> in.txt $(echo) cat {}",
                    "> in.txt env $(echo) cat {}", "env -u X $(echo) cat {}",
                    "nice -n 5 $(echo) cat {}", "sudo -u x $(echo) cat {}",
                    "env nice $(echo) cat {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")

    def test_a_wrapper_that_named_its_command_resumes(self):
        # bash prints the planted file on every row (Q360): the wrapper's own
        # words are peeled with its grammar, and what is left names the
        # command the substitution sits in. Each got an `allow` before.
        for cmd in ("env grep -v <(echo x) {}", "command grep -v <(echo x) {}",
                    "nice grep -v <(echo x) {}", "env cat <(echo a) {}",
                    "env grep -v $(echo x) {}", "env -u X grep -v <(echo x) {}",
                    "nice -n 5 grep -v <(echo x) {}",
                    "timeout 5 grep -v <(echo x) {}",
                    "sudo grep -v <(echo x) {}",
                    "env FOO=1 nice -n 5 grep -v <(echo x) {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")
        self.assertEqual(
            run_hook("env grep -v <(echo x) in.txt", self.workspace,
                     project_dir=self.workspace)
            ["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_the_operand_deny_stands(self):
        for cmd in ("cat $(echo a) {}", "cat $(echo a) in.txt",
                    "cat $((1)) {}", "rm $(echo a) {}",
                    "for f in $(echo a) {}; do cat \"$f\"; done"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "deny")

    def test_a_list_or_a_pattern_is_no_argv(self):
        self.assertEqual(
            self._verdict("case a in $(echo a)) cat {};; esac"), "ask")

    def test_a_process_substitution_keeps_its_redirect_shape(self):
        # The operator moves with the body, so the file after it is an operand,
        # and an fd number moves with its operator rather than becoming one.
        self.assertEqual(
            guard.resume_interrupted_commands(
                guard.tokenize_command("tee 2>(cat) f")),
            ["tee", "/dev/fd/63", "f", "2", ">", "(", "cat", ")"])
        out = run_hook("cat <(echo a) in.txt", self.workspace,
                       project_dir=self.workspace)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")
        for cmd in ("tee >(cat) {}", "echo $(date) > {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")

    def test_a_process_substitution_keeps_its_slot(self):
        # bash passes `/dev/fd/63` as the pattern or program, so the next word
        # is a file: bash printed a planted file for the grep and awk rows
        # (Q354), which got an `allow` while the slot closed up behind the body.
        for cmd in ("grep -v <(echo x) {}", "awk <(echo '{{print}}') {}",
                    "sed <(echo p) {}", "grep <(echo x) <(echo y) {}",
                    "grep -f <(echo x) {}", "cat <(echo a) {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")
        for cmd in ("grep -v <(echo x) in.txt", "awk <(echo '{print}') in.txt",
                    "paste <(cat in.txt) <(cat in.txt)",
                    "while read l; do :; done < <(cat in.txt)"):
            with self.subTest(cmd=cmd):
                self.assertEqual(
                    run_hook(cmd, self.workspace, project_dir=self.workspace)
                    ["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_a_separator_still_ends_the_command(self):
        for cmd in ("echo $(date) a; cat {}", "echo $(date) a | cat {}",
                    "echo $(date) a && cat {}", "(echo $(date) a); cat {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._verdict(cmd), "ask")

    def test_a_cd_inside_a_resumed_substitution_stays_in_its_subshell(self):
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")
        self.assertEqual(self._verdict("echo $(cd /) x; cat in.txt"), "allow")


class CaseClauseSubstEndToEndTests(unittest.TestCase):
    """Q81: a `case` pattern's `)` must not end the substitution around it.

    Pre-fix the body came back as `case $x in a`, so everything the clause ran
    was invisible and the string deferred -- no prompt, on a command bash 5.x
    and zsh run in full. The parenthesised `(a)` form already worked, its
    opener balancing the terminator, which is what kept the gap to the bare
    form and out of sight.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("/etc/q81-fake-target", reason)

    def test_bare_pattern_clause_is_scanned(self):
        self._asks_about_target(
            'echo "$(case $x in a) cat /etc/q81-fake-target;; esac)"')

    def test_parenthesised_pattern_clause_agrees(self):
        # The form that already worked, asserted beside the one that did not so
        # a later edit cannot fix one and drop the other.
        self._asks_about_target(
            'echo "$(case $x in (a) cat /etc/q81-fake-target;; esac)"')

    def test_a_later_clause_is_scanned(self):
        self._asks_about_target(
            'echo "$(case $x in a) echo hi;; *) cat /etc/q81-fake-target;; esac)"')

    def test_a_heredoc_in_a_clause_no_longer_hides_the_rest(self):
        # The row's own measurement: a clause carrying a heredoc was silent,
        # because the clause was never reached to begin with.
        self._asks_about_target(
            'echo "$(case $x in a) cat <<EOF\nplain body\nEOF\n'
            'cat /etc/q81-fake-target;; esac)"')

    def test_an_odd_quote_in_that_heredoc_no_longer_hides_it(self):
        # Was pinned as a defer by Q81 and flips here: the scanner steps over a
        # heredoc body rather than reading it as shell syntax, so the
        # apostrophe no longer opens a run that swallows the substitution.
        self._asks_about_target(
            'echo "$(case $x in a) cat <<EOF\nit\'s fine\nEOF\n'
            'cat /etc/q81-fake-target;; esac)"')

    def test_the_shape_q81_cost_a_prompt_is_restored(self):
        # The other assertion Q81 pinned, and the reason this item was ranked
        # where it was: Q81's accurate parse ended an accidental catch here and
        # left the shape deferring. It asks again, on the mechanism rather than
        # on the accident -- the substitution is now read whole.
        self._asks_about_target(
            'echo "$(case $x in a) cat <<EOF\nit\'s $(cat /etc/q81-fake-target)\n'
            'EOF\n;; esac)"')

    def test_a_tab_stripped_heredoc_is_stepped_over_too(self):
        self._asks_about_target(
            'echo "$(case $x in a) cat <<-EOF\n\tit\'s $(cat /etc/q81-fake-target)\n'
            '\tEOF\n;; esac)"')

    def test_a_quoted_delimiter_keeps_its_body_literal(self):
        # bash runs no substitution in a `<<'EOF'` body, so the hook must not
        # invent an offender from one. Stepping over the body must not turn
        # into scanning it.
        cmd = ('echo "$(case $x in a) cat <<\'EOF\'\n$(cat /etc/q81-fake-target)\n'
               'EOF\n;; esac)"')
        self.assertIsNone(run_hook(cmd, self.workspace, project_dir=self.workspace))

    def test_an_arithmetic_shift_arms_no_heredoc(self):
        # `$((1<<4))` is a shift, not a redirection. Reading it as one would
        # arm a delimiter and swallow the rest of the clause as body text.
        self._asks_about_target(
            'echo "$(case $x in a) n=$((1<<4)); cat /etc/q81-fake-target;; esac)"')

    def test_a_herestring_is_not_a_heredoc(self):
        self._asks_about_target(
            'echo "$(case $x in a) grep pat <<< \"$(cat /etc/q81-fake-target)\";; esac)"')

    def test_case_as_an_operand_is_not_a_clause(self):
        # Reading `case` here as the keyword would swallow the real close and
        # drop a substitution the hook reads correctly today. Passes either way
        # -- it is the regression guard on the command-position rule, not a
        # test of the fix.
        self._asks_about_target(
            'echo "$(grep -c case /etc/q81-fake-target)"')


class StrippedSubstBodyHeredocTests(unittest.TestCase):
    """Q113: a stripped heredoc leaves a `<<WORD` that a second strip re-arms.

    The substitution body handed to the recursion came off the stripped string,
    so its `<<WORD` had lost its body and its terminator line. The recursion
    stripped again, found no terminator, and swallowed the rest of the body as
    an unterminated heredoc -- the guarded read simply was not there by the time
    anything looked, and the string deferred. Q109's clause shapes were spared
    because the top-level strip stops at the pattern's `)` and never disarms
    anything, which is what kept this out of `CaseClauseSubstEndToEndTests`.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("/etc/q113-fake-target", reason)

    def test_read_after_a_stripped_heredoc_is_still_checked(self):
        # The row's own measurement.
        self._asks_about_target(
            'echo "$(cat <<EOF\nbody\nEOF\ncat /etc/q113-fake-target)"')

    def test_a_quoted_delimiter_behaves_the_same(self):
        # Neither an odd quote nor an unquoted delimiter is what arms the trap,
        # which is what separates this from Q50 and Q109.
        self._asks_about_target(
            'echo "$(cat <<\'EOF\'\nbody\nEOF\ncat /etc/q113-fake-target)"')

    def test_a_backtick_substitution_behaves_the_same(self):
        self._asks_about_target(
            'echo "`cat <<EOF\nbody\nEOF\ncat /etc/q113-fake-target`"')

    def test_two_stripped_heredocs_leave_two_armed_operators(self):
        # The second `<<B` re-arms inside what the first already swallowed, so
        # one recovered body has to answer for both.
        self._asks_about_target(
            'echo "$(cat <<A\na\nA\ncat <<B\nb\nB\ncat /etc/q113-fake-target)"')

    def test_a_literal_body_is_still_not_scanned(self):
        # The raw text a body is recovered from carries the heredoc content, so
        # the recursion has to strip it back out. Reading a `<<'EOF'` body as
        # commands would fabricate an offender from data bash never runs.
        # Passes either way -- it is the guard on the recovery, not a test of
        # it, and the direction it guards is the one that costs a false prompt.
        cmd = 'echo "$(cat <<\'EOF\'\n$(cat /etc/q113-fake-target)\nEOF\n)"'
        self.assertIsNone(run_hook(cmd, self.workspace, project_dir=self.workspace))

    def test_an_in_workspace_read_still_earns_no_prompt(self):
        # The recovery must not turn a clean substitution into a decision.
        # Passes either way, for the same reason as the case above.
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("x\n")
        cmd = 'echo "$(cat <<EOF\nbody\nEOF\ncat in.txt)"'
        self.assertIsNone(run_hook(cmd, self.workspace, project_dir=self.workspace))


class RawSubstScanHeredocTests(unittest.TestCase):
    """Q119: an apostrophe in an earlier heredoc body hid the raw scan's work.

    Q113 recovers a substitution body from the raw command string, and matched
    it by re-scanning that string flat. An apostrophe in a top-level heredoc
    body opened a quoted run that swallowed the rest of the scan (the Q50
    mechanism), so no body was found, none was swapped, and the Q113 defect ran
    on -- returning `allow` rather than a defer, because the first `cat` is
    guarded and reads stdin, so the string was vouched for on the strength of a
    substitution whose outside read was never seen.

    The scan now runs over an own-level strip, which drops those bodies and
    leaves each substitution's own heredocs with their terminators.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        decision = out["hookSpecificOutput"]["permissionDecision"]
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", decision, f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("/etc/q119-fake-target", reason)

    def test_an_apostrophe_in_an_earlier_body_no_longer_hides_the_read(self):
        # The row's own measurement, which returned `allow`.
        self._asks_about_target(
            "cat <<EOF\ndon't\nEOF\necho \"$(cat <<X\nb\nX\n"
            "cat /etc/q119-fake-target)\"")

    def test_the_same_command_without_the_apostrophe_is_unchanged(self):
        # The control the row measured at `ask`, pinned so a regression cannot
        # move both arms together and look consistent.
        self._asks_about_target(
            'cat <<EOF\nplain\nEOF\necho "$(cat <<X\nb\nX\n'
            'cat /etc/q119-fake-target)"')

    def test_an_unbalanced_double_quote_in_an_earlier_body_behaves_the_same(self):
        # `"` is the character the strip exists for (issue 83), so the shape
        # belongs beside the apostrophe -- but it asks either way, because a
        # double-quoted run reopens at the `"` before the substitution. Kept as
        # the control that says the apostrophe is what armed this, not "an odd
        # quote in a body".
        self._asks_about_target(
            'cat <<EOF\nsay "hi\nEOF\necho "$(cat <<X\nb\nX\n'
            'cat /etc/q119-fake-target)"')

    def _allows(self, cmd):
        # These strings open with a guarded `cat` reading stdin, so a scan that
        # finds nothing outside earns an `allow` rather than a defer. That is
        # the same verdict Q119 measured, reached the other way -- from a clean
        # substitution instead of an unread one -- which is why both controls
        # assert on the reason as well.
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        self.assertEqual("allow", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r}")
        self.assertIn("workspace", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_literal_body_is_still_not_scanned(self):
        # The own-level strip must not turn heredoc data into commands. This is
        # the direction that would cost a false prompt, so it is pinned beside
        # the fix rather than left to the Q113 class.
        self._allows("cat <<EOF\ndon't\nEOF\necho \"$(cat <<'X'\n"
                     "$(cat /etc/q119-fake-target)\nX\n)\"")

    def test_an_in_workspace_read_still_earns_no_prompt(self):
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("x\n")
        self._allows(
            "cat <<EOF\ndon't\nEOF\necho \"$(cat <<X\nb\nX\ncat in.txt)\"")


class SubstBodyCwdTests(unittest.TestCase):
    """Q169: a substitution body resolved against the string's ENTRY cwd.

    The group loop tracks the cwd across a `cd` chain, so a relative operand is
    checked against the directory bash would open it in. The substitution
    recursion ran once over the whole string afterwards and started from the
    entry cwd, so a body written after a `cd` was judged against a directory the
    command had already left -- wrong in both directions. After a `cd` out of
    the root, a backtick or heredoc-body read landed back inside it and drew no
    prompt at all, where the `$( )` spelling of the same command asked; after a
    `cd` into a subdirectory, `$(cat ../x)` named a path one level above the
    root that the command never touches.

    `/etc` stands in for the outside directory throughout: it is outside any
    workspace and is not host temp, so the verdict is the `ask` a boundary
    crossing earns rather than the constructive `deny` a `/tmp` path gets.
    """

    # The operand under test is RELATIVE — resolved against the directory the
    # `cd` moved to — so the reason names only the resolved path, and that
    # rendering is platform-specific: Git Bash maps `/etc` through its mount
    # table, so Windows reads `C:\Program Files\Git\etc\…` where POSIX reads
    # `/etc/…`. Asserting the basename plus the boundary category is what this
    # class is actually about and holds on both. (The Q113 class beside this one
    # can assert a full POSIX path only because its operand is written absolute,
    # so the literal survives into the reason unresolved.)
    TARGET = "q169-fake-target"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        os.mkdir(os.path.join(self.workspace, "sub"))
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("x\n")
        with open(os.path.join(self.workspace, "sub", "deep.txt"), "w") as f:
            f.write("y\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("Outside-workspace", reason, f"for {cmd!r}")
        self.assertIn(self.TARGET, reason, f"for {cmd!r}")

    def _is_clean(self, cmd):
        """No offender: the hook either defers or vouches for the string."""
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        if out is None:
            return
        decision = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual("allow", decision,
                         f"for {cmd!r} (reason: "
                         f"{out['hookSpecificOutput'].get('permissionDecisionReason')!r})")

    def _names_no_path_above_the_root(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        if out is None:
            return                                # deferring names nothing
        reason = out["hookSpecificOutput"].get("permissionDecisionReason") or ""
        above = os.path.dirname(self.workspace)
        self.assertNotIn(os.path.join(above, "in.txt"), reason)

    # --- the missed offenders: an out-of-root read or write, and no prompt ---

    def test_a_quoted_assignment_does_not_make_a_name_usable(self):
        # Q170 inside Q169's positional rule. `usable` exists so a `cd $d`
        # cannot resolve from an assignment written after it. A quoted
        # `'d=sub'` is a program bash fails to find, so it must not put `d`
        # in that set -- otherwise the real `d=sub` at the end of the string
        # reaches the `cd`, and the read lands in `sub/` instead of the root.
        # Fail-open, because resolving a cwd is what removes the prompt.
        out = run_hook("'d=sub'; cd $d; echo \"$(cat ../in.txt)\"; d=sub",
                       self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, "expected a decision, got defer")
        self.assertEqual("deny", out["hookSpecificOutput"]["permissionDecision"])
        self.assertIn("untracked cd",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_quoted_keyword_does_not_apply_the_cd_behind_it(self):
        # The keyword half of the same defect: `strip_sh_keywords` matched the
        # quote-stripped word, so a quoted reserved word was peeled and the
        # `cd` behind it applied. Bash runs `'if' cd sub` as a program called
        # `if` with two arguments -- no `cd` happens -- so `../in.txt` reads
        # ABOVE the root, and peeling made the guard resolve it back inside
        # and stay silent. Fail-open, and `'time'` is the sharpest spelling:
        # unquoted it is the one reserved word here whose `cd` really does
        # persist.
        for raw in ("'if' cd sub; cat ../in.txt",
                    '"if" cd sub; cat ../in.txt',
                    "'time' cd sub; cat ../in.txt"):
            with self.subTest(raw=raw):
                out = run_hook(raw, self.workspace, project_dir=self.workspace)
                self.assertIsNotNone(out, f"went silent for {raw!r}")
                h = out["hookSpecificOutput"]
                self.assertNotEqual("allow", h["permissionDecision"],
                                    f"vouched for a read above the root: {raw!r}")
                self.assertIn("../in.txt", h["permissionDecisionReason"])

    def test_a_plain_keyword_still_applies_the_cd_behind_it(self):
        # The control. Written plainly these are reserved words, bash runs the
        # `cd`, and the read is the root's own file. `time cd sub` is measured
        # rather than assumed: bash 5.3.15 leaves the shell in `sub` after it,
        # because `time` does not fork.
        self._is_clean("time cd sub; cat ../in.txt")
        self._is_clean("if cd sub; then cat ../in.txt; fi")

    def test_a_quoted_prefix_carrying_a_dollar_does_not_apply_the_cd(self):
        # The group loop's own peel, and the sharpest of these: it ends in an
        # `allow`, which speaks for the whole command string.
        #
        # `sub_g` is rebuilt by `substitute_vars`, which returns a new `str`
        # for any token carrying `$`. So the record of how the word was
        # written survives `'d=x'` and dies on `'d=$H'`, and the peel that
        # finds the command word took the pre-Q170 answer for the second --
        # dropping the quoted word, finding `cd sub`, and applying it. Bash
        # runs no `cd` there, so `../in.txt` reads ABOVE the root, and the
        # guard vouched for it.
        #
        # The `$` is the only difference between these and the control below.
        for raw in ("H=sub; 'd=$H' cd sub; cat ../in.txt",
                    'H=sub; "d=$H" cd sub; cat ../in.txt'):
            with self.subTest(raw=raw):
                out = run_hook(raw, self.workspace, project_dir=self.workspace)
                self.assertIsNotNone(out, f"vouched silently for {raw!r}")
                self.assertNotEqual(
                    "allow", out["hookSpecificOutput"]["permissionDecision"],
                    f"vouched for a read above the root: {raw!r}")

    def test_an_unquoted_prefix_carrying_a_dollar_still_applies_the_cd(self):
        # The control that must not regress: written plainly, bash does set
        # `d` and does run the `cd`, so the same read is the root's own file
        # and the string is vouched for. A `for`/`if` group is included
        # because the peel is now counted with the keywords rather than after
        # them.
        self._is_clean("H=sub; d=$H cd sub; cat deep.txt")
        self._is_clean("H=sub; if d=$H cd sub; then cat deep.txt; fi")

    def test_a_quoted_prefix_does_not_apply_the_cd_beside_it(self):
        # The other assignment reader in the same loop, one call above the
        # one exercised by the test before this. `restored` is rebuilt by
        # `MARK_RE.sub` -- and `re.sub` returns a plain `str` even when
        # nothing matches -- so the peel that finds the `cd` had no record of
        # how the words were written. `'d=sub' cd sub` is a program bash
        # fails to find, so no `cd` runs and `../in.txt` reads ABOVE the root;
        # peeled as an assignment, the guard applies the `cd`, resolves the
        # read back inside the root and says nothing. Fail-open.
        #
        # Asserted on the operand rather than the rendered path: what lies
        # above a temporary root is host temp on this platform and something
        # else elsewhere, which is the variance this class's `/etc` targets
        # exist to dodge. That the guard reports at all is the whole point.
        for raw in ("'d=sub' cd sub; echo \"$(cat ../in.txt)\"",
                    '"d=sub" cd sub; echo "$(cat ../in.txt)"'):
            with self.subTest(raw=raw):
                out = run_hook(raw, self.workspace, project_dir=self.workspace)
                self.assertIsNotNone(out, f"went silent for {raw!r}")
                reason = out["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("../in.txt", reason)

    def test_an_unquoted_prefix_still_applies_the_cd_beside_it(self):
        # The control, and the direction that must not regress: written
        # plainly, bash does set `d` and does run `cd sub`, so `../in.txt` is
        # the root's own file and there is nothing to report.
        self._is_clean("d=sub cd sub; echo \"$(cat ../in.txt)\"")

    def test_a_substitution_in_the_cd_target_still_resolves(self):
        # The peel is now counted on the pre-rebuild tokens and applied to
        # the rebuilt ones by index, so a group whose `cd` target IS a
        # substitution must still line up.
        out = run_hook("d=x cd $(echo sub); echo \"$(cat ../in.txt)\"",
                       self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out)
        self.assertIn("../in.txt",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_an_unquoted_assignment_still_makes_a_name_usable(self):
        # The control, and the direction that must not regress: written
        # plainly, `d` IS usable, the `cd` resolves, `../in.txt` lands back in
        # the root, and there is nothing to report. If this starts denying,
        # the fix has over-reached and Q34's false deny is back.
        self._is_clean("d=sub; cd $d; echo \"$(cat ../in.txt)\"")

    def test_a_backtick_read_after_a_cd_out_is_checked(self):
        self._asks_about_target("cd /etc && echo `cat q169-fake-target`")

    def test_a_backtick_write_after_a_cd_out_is_checked(self):
        # A write, not just a read: the same silence covered `tee`.
        self._asks_about_target("cd /etc && echo `tee q169-fake-target`")

    def test_a_heredoc_body_substitution_after_a_cd_out_is_checked(self):
        self._asks_about_target(
            "cd /etc && cat <<EOF\n$(cat q169-fake-target)\nEOF")

    def test_a_heredoc_body_backtick_after_a_cd_out_is_checked(self):
        # The heredoc body is stripped before the group loop sees it, so the
        # accidental coverage that saved the bare `$( )` never applied here --
        # both spellings were missed.
        self._asks_about_target(
            "cd /etc && cat <<EOF\n`cat q169-fake-target`\nEOF")

    def test_a_nested_backtick_after_a_cd_out_is_checked(self):
        self._asks_about_target(
            "cd /etc && echo $(echo `cat q169-fake-target`)")

    def test_a_quoted_substitution_after_a_cd_out_is_checked(self):
        # Quoted, the whole substitution arrives as one token, so the group
        # loop never splits its operands out either.
        self._asks_about_target('cd /etc && echo "$(cat q169-fake-target)"')

    def test_the_bare_form_that_already_worked_still_works(self):
        # Covered by accident before the fix -- `(` stays in the token stream,
        # so the group loop saw this body's operands with the tracked cwd. It
        # is the regression guard on retiring that accident.
        self._asks_about_target("cd /etc && echo $(cat q169-fake-target)")

    # --- the false positives: a prompt naming a path never touched -----------

    def test_a_substitution_after_a_cd_in_names_no_path_above_the_root(self):
        self._names_no_path_above_the_root('cd sub && echo "$(cat ../in.txt)"')

    def test_a_backtick_after_a_cd_in_names_no_path_above_the_root(self):
        self._names_no_path_above_the_root("cd sub && echo `cat ../in.txt`")

    def test_the_same_read_outside_a_substitution_is_silent(self):
        # The control: bash opens the same file either way, so the two spellings
        # have to agree. This one was always right.
        self._is_clean("cd sub && cat ../in.txt")

    # --- what must not change ------------------------------------------------

    def test_a_literal_heredoc_body_is_still_not_scanned(self):
        # A `<<'EOF'` delimiter makes the body literal, so the `$(…)` in it
        # never runs and must not produce an offender (Q35). Carrying a cwd
        # must not turn a body bash treats as data into a command.
        self._is_clean("cd /etc && cat <<'EOF'\n$(cat q169-fake-target)\nEOF")

    def test_an_in_workspace_read_in_a_substitution_earns_no_prompt(self):
        self._is_clean('echo "$(cat in.txt)"')

    def test_a_literal_variable_cd_target_still_tracks(self):
        # The cwd read runs on its own token stream, so it needs the same
        # literal-variable map the group loop settled on. Without it a `cd $d`
        # reads as untrackable and the substitution form denies a read the
        # plain form beside it allows.
        self._is_clean('d=sub; cd $d; echo "$(cat ../in.txt)"')
        self._is_clean("d=sub; cd $d; cat ../in.txt")

    def test_a_substitution_after_an_untrackable_cd_blocks(self):
        # `cd -` loses the cwd, so a relative operand cannot be resolved. The
        # same operand written outside a substitution already denies; carrying
        # the unknown into the body is what makes the two spellings agree.
        out = run_hook("cd - && echo `cat in.txt`", self.workspace,
                       project_dir=self.workspace)
        self.assertIsNotNone(out, "expected a decision, got defer")
        self.assertEqual("deny", out["hookSpecificOutput"]["permissionDecision"])

    # --- review holds: two ways this fix was looser than what it replaced ---

    def _asks_about(self, cmd, needle):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("Outside-workspace", reason, f"for {cmd!r}")
        self.assertIn(needle, reason, f"for {cmd!r}")

    def test_a_stray_sentinel_byte_does_not_disable_substitution_scanning(self):
        # The marker is a byte the command could itself contain, so marking
        # bails when it does. Bailing to "no bodies" switched substitution
        # scanning off outright and left an out-of-root read silent — looser
        # than the code this replaced, which analysed every body at the entry
        # cwd. The operand is written absolute so the verdict does not depend
        # on the cwd the bail gives up on.
        self._asks_about('echo "\x1e"; echo "$(cat /etc/q169-sentinel-target)"',
                         "q169-sentinel-target")

    def test_a_stray_sentinel_byte_does_not_hide_an_out_of_root_write(self):
        # A write, for the same reason the backtick-write fixture exists above.
        self._asks_about('echo "\x1e"; echo `tee /etc/q169-sentinel-target`',
                         "q169-sentinel-target")

    def test_a_cd_target_assigned_after_the_cd_does_not_resolve(self):
        # `stable_vars` is the map the group loop settled on at the END of the
        # string. Consumed whole it resolves a `cd $d` from an assignment
        # written after it — and resolving a cd target makes the cwd KNOWN,
        # which removes prompts, so the substitution spelling went silent where
        # the plain one denies. The walk consumes it positionally instead.
        for cmd in ('cd $d; echo "$(cat ../in.txt)"; d=sub',
                    "cd $d && echo `cat ../in.txt`; d=sub"):
            out = run_hook(cmd, self.workspace, project_dir=self.workspace)
            self.assertIsNotNone(out,
                                 f"expected a decision, got defer for: {cmd!r}")
            self.assertEqual("deny",
                             out["hookSpecificOutput"]["permissionDecision"],
                             f"for {cmd!r}")

    def test_a_cd_target_assigned_before_the_cd_still_resolves(self):
        # The other direction of the same map: reading it positionally must not
        # cost the case it was added for, at this level or inside a body.
        self._is_clean('d=sub; cd $d; echo "$(cat ../in.txt)"')
        self._is_clean('d=sub; echo "$(cd $d && cat ../in.txt)"')


class OutsideParentFixture(object):
    """A workspace under $HOME with a `sub/` and an `in.txt`, whose parent is a
    plain outside directory that asks rather than host temp that denies."""

    TARGET = "q173-fake-target"

    def setUp(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertTrue(home and os.path.isdir(home),
                        f"no home directory to build the fixture under: {home!r}")
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        self.workspace = os.path.join(os.path.realpath(self._tmp.name), "proj")
        os.makedirs(os.path.join(self.workspace, "sub"))
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("x\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        return out and out["hookSpecificOutput"]["permissionDecision"]


class LoopReassignTests(OutsideParentFixture, unittest.TestCase):
    """Q406: a name a loop body assigns is not read at its pre-loop value.

    bash runs the body again, so a use above the assignment sees the assigned
    value on every pass after the first. Each case below allowed before.
    """

    def test_a_use_above_a_reassignment_is_not_resolved(self):
        for cmd in ("D=./sub; for i in 1 2; do cat \"$D/x\"; D=../%s; done",
                    "D=./sub; while true; do cat \"$D/x\"; D=../%s; done",
                    "D=./sub; until false; do cat \"$D/x\"; D=../%s; done",
                    "D=./sub; select s in a; do cat \"$D/x\"; D=../%s; done",
                    "D=./sub; for i in 1 2; do for j in 1; do cat \"$D/x\"; "
                    "done; D=../%s; done",
                    "D=./sub; for i in 1 2; do cat \"$D/x\"; read D; done",
                    "D=./sub; for i in 1 2; do cat \"$D/x\"; "
                    "for D in ../%s; do :; done; done",
                    "D=./sub; for i in 1; do cat \"$D/x\"; IFS=/; done",
                    # A brace body in place of `do … done` runs again too.
                    "D=./sub; for i in 1 2; { cat \"$D/x\"; D=../%s; }",
                    "D=./sub; select s in a; { cat \"$D/x\"; D=../%s; }",
                    "D=./sub; for ((i=0;i<2;i++)) { cat \"$D/x\"; D=../%s; }"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(
                    cmd.replace("%s", self.TARGET)))

    def test_a_body_that_leaves_the_name_alone_still_resolves(self):
        for cmd in ("D=./sub; for i in 1 2; do cat \"$D/x\"; done",
                    "D=./sub; for i in 1 2; { cat \"$D/x\"; }; cat \"$D/y\"",
                    "D=./sub; for i in 1 2; do cat \"$D/x\"; E=../q; done",
                    # `for` rebinds its own variable on every pass.
                    "for f in in.txt sub; do cat \"$f\"; f=../q; done"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))


class ListAssignmentTests(OutsideParentFixture, unittest.TestCase):
    """Q445: an assignment behind `&&` or `||` may not run, so a later use is
    judged under the value it replaces as well as its own.
    """

    OUT = "/etc/q8-fake"

    def _all(self, want, cmds):
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd.replace("%s", self.OUT)))

    def test_the_value_a_skipped_assignment_leaves_is_judged(self):
        self._all("ask", (
            "D=%s; false && D=./a; cat \"$D/x\"",
            "D=%s; true || D=./a; cat \"$D/x\"",
            "D=%s; test -d x && D=./a; cat \"$D/x\"",
            "D=%s; false && export D=./a; cat \"$D/x\"",
            "D=%s; false && for D in ./a; do true; done; cat \"$D/x\"",
            "for D in %s; do false && D=./a; cat \"$D/x\"; done",
            "D=%s; false && D=./a\ncat \"$D/x\"",
            "D=%s; false &&\n D=./a; cat \"$D/x\"",
            "D=%s; false && true && D=./a; cat \"$D/x\"",
            "D=%s; true || D=./b && true; cat \"$D/x\"",
            "D=%s; false && { true; D=./a; }; cat \"$D/x\"",
            "D=%s; true || { D=./b; D=./a && true; }; cat \"$D/x\"",
            "D=%s; if false && D=./a; then true; fi; cat \"$D/x\"",
            "D=%s; [[ -n $Q && -d x ]] && D=./a; cat \"$D/x\"",
            "eval 'D=%s; false && D=./a; cat \"$D/x\"'",
            # And the value it sets, where that is the outside one.
            "D=./a; false && D=%s; cat \"$D/x\""))

    def test_every_use_of_the_name_is_judged_under_both(self):
        self._all("ask", (
            "D=%s; false && D=./a; echo hi > \"$D/x\"",
            "D=%s; false && D=./a; cd \"$D\"; cat x",
            "D=%s; false && D=./a; sh -c \"cat $D/x\"",
            "D=%s; false && D=./a; E=$D/y; cat \"$E/x\"",
            "D=%s; false && D=./a; ln -s \"$D/x\" l",
            "D=%s; false && D=./a; echo s | sed \"w $D/x\"",
            "C=rm; false && C=true; $C %s/x",
            "C=true; false && C=rm; $C %s/x"))

    def test_two_values_inside_the_project_are_allowed(self):
        self._all("allow", (
            "D=./a; false && D=./b; cat \"$D/x\"",
            "D=./a; test -d x && D=./b; cd \"$D\"; cat x"))

    def test_a_list_carries_whether_its_last_operand_ran(self):
        self._all("allow", (
            # One of the two always runs.
            "D=%s; test -d x && D=./a || D=./b; cat \"$D/x\"",
            # The use runs only where the assignment did.
            "D=%s; test -d x && D=./a && cat \"$D/x\"",
            # An assignment succeeds, so the next one always runs.
            "D=%s; E=1 && D=./a; cat \"$D/x\"",
            "D=%s; E=1 && F=2 && D=./a; cat \"$D/x\"",
            "D=%s; false && E=1 || F=2 && D=./a; cat \"$D/x\""))
        self._all("ask", (
            # Unless the one before it was skipped.
            "D=%s; false && E=1 && D=./a; cat \"$D/x\"",
            "D=%s; false && E=1 && F=2 && D=./a; cat \"$D/x\"",
            "D=%s; E=0; false && E=1 && D=./a; cat \"$D/x\"",
            "D=%s; E=1 && false && D=./a; cat \"$D/x\"",
            "C=rm; false && E=1 && C=true; $C %s/x",
            "D=%s; false && D=./a && true || rm \"$D/x\"",
            "D=%s; true || D=./a && rm \"$D/x\"",
            "D=%s; E=$(false) && D=./a; cat \"$D/x\"",
            "D=%s; E=1 > /dev/null && D=./a; cat \"$D/x\"",
            "D=%s; false | E=1 && D=./a; cat \"$D/x\"",
            # No reading leaves a command out that another does not judge.
            "true || D=./a || rm %s/x",
            "A=1 || rm %s/x"))

    def test_a_value_the_hook_cannot_read_is_kept_too(self):
        self._all("deny", (
            "D=$HOME/x; false && D=./a; cat \"$D/x\"",
            "D=$(mktemp -d); false && D=./a; cat \"$D/x\"",
            "read D; false && D=./a; cat \"$D/x\"",
            "read D; false && for D in ./a; do true; done; cat \"$D/x\"",
            "for D in $Q; do true; done; false && D=./a; cat \"$D/x\"",
            "D=./a; source env.sh; false && D=./a; cat \"$D/x\"",
            "D=$HOME/x; echo \"$(false && D=./a; cat \"$D/x\")\"",
            "D=$HOME/x; eval 'false && D=./a; cat \"$D/x\"'",
            "export D=$HOME/x; find . -exec bash -c "
            "'false && D=./a; cat \"$D/x\"' \\;",
            "D=./a; false && D=$HOME/x; cat \"$D/x\""))

    def test_a_name_the_string_had_not_set_keeps_its_new_value(self):
        self._all("allow", (
            "cd sub && D=./a; cat \"$D/x\"",
            "test -d x && D=./a || D=./b; cat \"$D/x\""))

    def test_a_substitution_in_a_skipped_operand_still_reads_its_names(self):
        self._all("allow", (
            "D=./b; test -d x && D=./a && E=./c && echo \"$(cat \"$E/x\")\"; "
            "cat in.txt",))

    def test_an_anchored_reading_does_not_clear_a_kill(self):
        self._all("deny", (
            "P=ginkgo; test -d x && P=%s; pgrep -f \"$P\" | xargs kill"
            % sh(self.workspace),))

    def test_the_readings_of_one_string_are_bounded(self):
        # Each choice doubles the readings, so the fifth goes past the limit.
        def lists(n):
            return "; ".join(["D=./a"] + ["test -d x && D=./b%d" % i
                                          for i in range(n)]) + "; cat \"$D/x\""
        self.assertEqual("allow", self._decision(lists(4)))
        self.assertEqual("deny", self._decision(lists(5)))
        # One test decides a whole chain, so it is one choice.
        names = ["D%d" % i for i in range(guard.MAX_LIST_READINGS + 1)]
        self.assertEqual("allow", self._decision(
            "; ".join(n + "=./a" for n in names) + "; test -d x && "
            + " && ".join(n + "=./b" for n in names) + "; cat \"$D0/x\""))
        # Text past the limit takes no further reading.
        self.assertEqual("deny", self._decision(
            lists(1) + " #" + "x" * guard.MAX_LIST_TEXT))

    def test_the_value_an_operand_sets_is_judged_past_the_limit(self):
        spent = "; ".join(["k=1"] + ["test -d x && k=%d" % i for i in
                                     range(guard.MAX_LIST_READINGS + 1)]) + "; "
        self._all("ask", (
            spent + "C=true; test -d x && C=rm; $C %s/x",
            spent + "C=echo; test -d x && C=cat; $C %s/x"))
        self._all("deny", (
            spent + "K=true; test -d x && K=pkill; $K -f node",
            spent + "D=%s; test -d x && D=./a; cat \"$D/x\"",
            spent + "D=%s; test -d x && D=./a; sh -c 'cat \"'\"$D\"'/x\"'",
            # The second operand still finds a name the string had set.
            spent + "D=%s; test -d x || D=./a || D=./b; cat \"$D/x\"",
            spent + "D=%s; test -d x && D=./a && D=./b; rm -rf \"$D/x\""))

    def test_a_reading_does_not_vouch_for_another(self):
        for cmd in ("C=cat; which bat && C=bat; $C in.txt",
                    "C=cat; test -d x && C=./run.sh; $C in.txt",
                    "C=cat; true || C=cat; test -d x && C=./run.sh; $C in.txt"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._decision(cmd))
        # A command a list may skip still answers for itself.
        self.assertEqual("allow", self._decision(
            "D=./a; test -d x && D=./b && cat \"$D/x\""))


class SkippedCdTests(OutsideParentFixture, unittest.TestCase):
    """Q466: a `cd` a condition may skip, or that may fail, is judged both ways.

    Every shape was driven under bash 5.3.15, with what `test` looks for there
    and not, and as Claude Code runs it, in an `eval` ahead of `&&`: one that
    asks reads outside in some run and one that allows in none.
    """

    def _all(self, want, cmds):
        root = sh(self.workspace)
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd.replace("@", root)))

    def test_a_cd_that_may_not_run_is_judged_both_ways(self):
        self._all("ask", (
            "false && cd sub; cd ..; cat x",
            "true || cd sub; cd ..; cat x",
            "true || cd sub && true; cd ..; cat x",
            "test -d x && cd sub; cat ../x",
            "test -d x && { true; cd sub; }; cat ../x",
            "(false && cd sub; cd ..; cat x)",
            "if false; then cd sub; else cd ..; fi; cat x",
            "if false; then cd sub; elif true; then cd ..; fi; cat x",
            "if test -d x; then cd sub; fi; cat ../x",
            "if test -d x\nthen\ncd sub\nfi\ncat ../x",
            "case y in x) cd sub;; y) cd ..;; esac; cat x",
            "case y in x) cd sub;; esac; cat ../x",
            "case y in '*') cd sub;; esac; cat ../x",
            "case b in a) cd sub;; b) cd ..;& c) cat x;; esac",
            "if test -d x; then cd ..; else cd @; fi; cat x",
            "until cd .. && false && cd @; do cat x; break; done",
            "false && cd sub; cd ..; exit | true; cat x"))
        self._all("deny", (
            "shopt -s lastpipe; true | cd ..; test -d x && cd @; cat x",))

    def test_a_cd_to_no_directory_may_fail(self):
        self._all("ask", (
            "cd nosuch; cd ..; cat x",
            "cd nosuch && make; cd ..; cat x",
            "test -d nosuch; cd nosuch; cd ..; cat x",
            "cd nosuch || cat ../x",
            "if ! cd nosuch; then cat ../x; fi"))
        # One that is there does not, nor does one the string may have made.
        self._all("allow", (
            "cd sub; cat ../in.txt",
            "cd sub && make; cat ../in.txt",
            "cd sub && make; cd ..; cat in.txt",
            "mkdir -p new; cd new; cat ../in.txt",
            "mkdir -p new/er; cd new; cat ../in.txt",
            "mkdir ./new; cd new; cat ../in.txt",
            "mkdir new; cd ./new; cat ../in.txt",
            "mkdir @/new; cd new; cat ../in.txt",
            "D=new; mkdir $D; cd new; cat ../in.txt",
            "cd sub; mkdir new; cd new; cat ../../in.txt",
            "mkdir sub/new; cd sub; cd new; cat ../../in.txt",
            "git worktree add \"$PWD/new\" && cd nosuch && cat ../in.txt"))

    def test_what_an_earlier_command_did_to_the_directory_counts(self):
        self._all("ask", (
            # Reading it, or sharing an option with the `cd`, makes nothing.
            "ls nosuch; cd nosuch; cd ..; cat x",
            "[[ -d nosuch ]]; cd nosuch; cd ..; cat x",
            "[[ -d sub && -d nosuch ]]; cd nosuch; cd ..; cat x",
            "cd nosuch | cat; cd nosuch; cat ../x",
            "test -d nosuch && cd nosuch; make all; cd nosuch; cat ../x",
            "git diff -- in.txt; cd -- nosuch; cd ..; cat x",
            "cp -P in.txt b; cd -P nosuch; cd ..; cat x",
            "rm -rf sub; cd sub; cd ..; cat x",
            "rm -rf ./sub; cd @/sub; cd @; cd ..; cat x",
            "env rm -rf sub; cd sub; cd ..; cat x",
            "/bin/mv sub old; cd sub; cd ..; cat x",
            "mkdir -p a/b; rm -rf a; cd a/b; cd ..; cat x",
            "mkdir -p sub/in; cd sub; rm -rf in; cd in; cd ..; cd ..; cat x",
            "mkdir -p sub/in; rm -rf sub/in; cd sub; cd in; cd ../..; cat x"))
        self._all("allow", (
            "mv sub old; cd old; cat ../in.txt",
            "rm -rf sub; mkdir sub; cd sub; cat ../in.txt"))

    def test_a_status_bash_does_not_promise_is_not_relied_on(self):
        self._all("ask", (
            "cd sub > nosuch/f; cd ..; cat x",
            "true > nosuch/f && cd sub; cd ..; cat x",
            "cd sub extra; cd ..; cat x",
            "! ! false && cd sub; cd ..; cat x",
            "false && cd sub; { ! cd ..; }; cat x",
            "false && cd sub; ! { cd .. || exit; }; cat x",
            "false && cd sub; cd ..; [[ -n a && false ]] && cat x",
            "false && cd sub; exec {fd}>/dev/null; cd ..; cat x",
            "false && cd sub; exec $Q; cd ..; cat x",
            "pushd -n sub; cd ..; cat x",
            # Outside a function or a loop these only print an error.
            "cd nosuch || return 1; cat ../x",
            "cd nosuch || break; cat ../x",
            "false && cd sub; cd ..; continue; cat x",
            # A definition runs none of its body.
            "{ f() { exit 1; }; true; }; false && cd sub; cd ..; cat x",
            "if true; then f() { exit; }; fi; false && cd sub; cd ..; cat x"))
        self._all("deny", (
            "if true; then cd() { :; }; fi; cd sub; cat ../x",
            "{ pushd() { :; }; }; pushd sub; cat ../x"))
        self._all("allow", (
            "cd sub 2>/dev/null; cat ../in.txt",
            "f() { cd nosuch || return; cat ../in.txt; }",
            "exec true; false && cd sub; cd ..; cat x"))

    def test_errexit_ends_nothing(self):
        # The string runs in an `eval` ahead of `&&`, where bash ignores it.
        self._all("ask", (
            "set -e; cd nosuch; cat ../x",
            "set -euo pipefail; cd nosuch; cat ../x",
            "set -o errexit; cd nosuch; cat ../x",
            "set -e; cd nosuch; cd ..; cat x",
            "eval 'set -e; cd nosuch; cat ../x' || true"))

    def test_a_path_the_shell_cannot_take_is_not_judged(self):
        self._all("allow", (
            "cd sub && make; cat in.txt",
            "cd nosuch || exit 1; cat ../in.txt",
            "cd nosuch || { echo no; exit 1; }; cat ../in.txt",
            "if ! cd nosuch; then exit 1; fi; cat ../in.txt",
            "D=1 && cd sub; cat ../in.txt",
            "true && cd sub; cat ../in.txt",
            "false || cd sub; cat ../in.txt",
            "if test -d x; then cd sub; else cd sub; fi; cat ../in.txt",
            "if test -d x; then cd sub; else exit; fi; cat ../in.txt",
            "case $Q in x) cd sub;; *) cd sub;; esac; cat ../in.txt",
            "case $Q in x) cd sub;; y|*) exit;; esac; cat ../in.txt",
            "for i in 1 2; do test -d x && break; true; done; cat in.txt",
            "(test -d x && cd ..); cat in.txt",
            "{ test -d x && cd ..; } | cat; cat in.txt",
            "f() { test -d x && cd sub; }; cat in.txt"))

    def test_a_loop_whose_next_pass_may_start_elsewhere_is_unknown(self):
        self._all("deny", (
            "for i in 1 2; do cat x; if [ $i = 2 ]; then cd sub; else cd ..; fi;"
            " done",
            "for i in 1 2 3; do cat x; test $i = 1 && cd sub; cd ..; done",
            "for i in 1 2; do cat x; test $i = 1 && cd .. && continue; cd @;"
            " done",
            "for i in 1 2; do cat x; false && cd sub; cd ..; test $i = 1 && continue;"
            " cd @; done",
            "for i in 1; do false && cd sub; cd ..; continue; done; cat x",
            "for i in 1 2; do for j in 1; do cat x; done; test $i = 1 && cd ..;"
            " done"))
        self._all("allow", (
            "for i in 1 2; do cat in.txt; (cd sub; continue); done",
            "for i in 1 2; do test -d x && cd sub; cd @; cat in.txt; done",
            # A loop that cannot drift is not lost because another one is.
            "for i in 1 2; do test $i = 1 && cd sub; done; cd @;"
            " for i in 1 2; do cat in.txt; done"))

    def test_every_body_the_string_holds_is_judged_both_ways(self):
        for body in ("echo \"$(cat x)\"", "echo \"`cat x`\"", "bash -c 'cat x'",
                     "eval 'cat x'", "cat <<E\n$(cat x)\nE",
                     "find . -exec sh -c 'cat x' \\;", "echo ${ cat x; }"):
            self._all("ask", ("false && cd sub; cd ..; " + body,))
        self._all("ask", (
            "bash -c 'false && cd sub; cd ..; cat x'",
            "echo \"$(false && cd sub; cd ..; cat x)\""))
        # Where a funsub leaves the shell is one answer, so two are none.
        self._all("deny", ("echo ${ test -d x && cd sub; }; cat in.txt",
                           "false && cd sub; echo ${ cd ..; }; cat x"))

    def test_the_other_readings_vouch_for_nothing(self):
        for cmd in ("test -d x && cd sub; make", "cd nosuch; ./run.sh"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._decision(cmd))

    def test_the_directories_followed_are_bounded(self):
        for i in range(guard.MAX_CWDS):
            os.mkdir(os.path.join(self.workspace, "d%d" % i))

        def choices(n):
            return "".join("test -d x && cd @/d%d; " % i for i in range(n))
        self._all("allow", (choices(guard.MAX_CWDS - 1) + "cat x",))
        self._all("deny", (choices(guard.MAX_CWDS) + "cat x",))
        # A choice of value takes from the same limit. Past it no other cwd is
        # followed, and the one main took still asks.
        spent = "k=1; " + "".join("test -d x && k=%d; " % i for i in range(5))
        self._all("deny", (spent + "test -d x && cd sub; cat x",))
        self._all("ask", (spent + "cd ..; cat x",))
        self._all("deny", ("test -d x && cd sub; cat x; echo \"$(cat x)\" #"
                           + "x" * guard.MAX_LIST_TEXT,))

    def test_a_directory_too_deep_to_open_is_unknown(self):
        self._all("allow", ("cd " + "d/" * 500 + "; cat in.txt",))
        self._all("deny", (
            "cd " + "d/" * (guard.MAX_CWD_CHARS // 2) + "; cat in.txt",))

    def test_the_readings_share_what_they_resolve(self):
        def resolved(cmd):
            ctx = guard.build_context({"cwd": self.workspace}, cmd)
            guard.analyze_command(cmd, ctx, self.workspace)
            return guard.cached_realpath.cache_info().misses
        one = "cd sub; cat in.txt; "
        self.assertLess(resolved(("test -d x && " + one) * 6),
                        3 * resolved(one * 6))

    def test_nesting_does_not_double_the_work(self):
        def work(name, opener, body, closer, n):
            cmd = opener * n + body + closer * n + "; cat in.txt"
            ctx = guard.build_context({"cwd": self.workspace}, cmd)
            with mock.patch.object(guard, name,
                                   side_effect=getattr(guard, name)) as calls:
                guard.analyze_command(cmd, ctx, self.workspace)
            return calls.call_count
        for shape in (("funsub_cwd", "echo ${ ", "cd sub", "; }"),
                      ("_analyze_reading", "test -d x && cd sub; echo $(",
                       "cat in.txt", ")")):
            with self.subTest(shape=shape):
                self.assertLess(work(*shape, 9), 3 * work(*shape, 6))


class LateLoopCdTests(OutsideParentFixture, unittest.TestCase):
    """Q447: a `cd` below a read in a loop body moves the read on the next pass.

    Every shape was driven under bash 5.3.15 to see which file each pass reads.
    """

    def test_a_read_above_a_cd_is_not_judged_from_the_first_pass(self):
        for cmd in ("for i in 1 2; do cat x; cd ..; done",
                    "for i in 1 2; do cat x; cd ../%s; done",
                    "while true; do cat x; cd ..; done",
                    "until false; do cat x; cd ..; done",
                    "select s in a; do cat x; cd ..; done",
                    "for ((i=0;i<2;i++)); do cat x; cd ..; done",
                    "for i in 1 2; { cat x; cd ..; }",
                    "while cat x; do cd ..; done",
                    "for i in 1 2; do cat < x; cd ..; done",
                    "for i in 1 2; do cat x; pushd ..; done",
                    "for i in 1 2; do cat x; if true; then cd ..; fi; done",
                    "for i in 1 2; do cat x; eval 'cd ..'; done",
                    "m() { cd ..; }; for i in 1 2; do cat x; m; done",
                    "for i in 1 2; do cat x; : ${ cd ..; }; done",
                    "D=..; for i in 1 2; do cat x; cd $D; done",
                    "for i in 1 2; do for j in 1; do cat x; done; cd ..; done",
                    "for i in 1 2; do cat x; for j in 1 2; do cd ..; done; "
                    "cd sub; done",
                    # Two passes of the inner loop, one `cd` back.
                    "for i in 1 2; do cat x; for j in 1 2; do cd sub; done; "
                    "cd ..; done",
                    "for i in 1 2; do cat x; cd ..; done | cat",
                    "(for i in 1 2; do cat x; cd ..; done)",
                    "eval 'for i in 1 2; do cat x; cd ..; done'"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(
                    cmd.replace("%s", self.TARGET)))

    def test_a_substitution_above_a_cd_is_not_either(self):
        for cmd in ("for i in 1 2; do echo \"$(cat x)\"; cd ..; done",
                    "echo \"$(for i in 1 2; do cat x; cd ..; done)\"",
                    "D=..; for i in 1 2; do echo \"$(cat x)\"; cd $D; done",
                    "for i in 1 2; do cat <<E; cd ..; done\n$(cat x)\nE"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_where_a_moving_loop_ends_is_unknown(self):
        for cmd in ("cd sub; for i in 1 2; do cd ..; done; cat x",
                    "cd sub; for i in 1 2; do cd ..; cat x; done",
                    # The hook does not count passes, so one is no exception.
                    "for i in 1; do cd sub; done; cat ../in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_continue_skips_the_cd_back(self):
        for cmd in ("for i in 1 2; do cat x; cd sub; continue; cd ..; done",
                    "for i in 1 2; do cat x; cd sub; "
                    "for j in 1; do continue 2; done; cd ..; done"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_loop_left_partway_through_a_pass(self):
        # Each body ends where it began, and each read lands above the root.
        for cmd in ("for i in 1 2; do cat x; for j in 1; do cd ..; break; "
                    "cd proj; done; done",
                    "for i in 1 2; do cat x; for j in 1; do cd ..; break; "
                    "cd proj; done done",
                    "for i in 1 2; do cd ..; test -e x && break; cd %s; done; "
                    "cat x",
                    "for i in 1; do cd ..; break; cd %s; done; "
                    "echo \"$(cat x)\"",
                    "for i in 1 2; do cat x; until cd ..; test -e x; do "
                    "cd proj; done; done",
                    "while cd ..; test -e x; do cd proj; done; cat x",
                    "while { cd ..; test -e x; } do cd proj; done; cat x",
                    "while cd ..; [[ -e x ]] do cd proj; done; cat x",
                    "for i in 1 2; do cd ..; continue; cd %s; done; cat x",
                    "for i in 1 2; do cat x; for j in 1 2; do cd ..; continue; "
                    "cd %s; done; done",
                    "for i in 1; do for j in 1; do cd ..; break 2; done; "
                    "cd %s; done; cat x",
                    "for i in 1 2; do cat x; eval 'cd ..; continue'; cd %s; done",
                    ": ${ for i in 1; do cd ..; break; cd %s; done; }; cat x",
                    "for i in 1 2; do cat x; for j in 1; do cd ..; break; "
                    "cd proj; done; true; done",
                    # The second inner pass leaves from above the root.
                    "for i in 1 2; do cat x; for j in 1 2; do test -e x && "
                    "continue 2; cd ..; done; cd %s; done",
                    # The hook does not see a `do` straight after `]]`.
                    "while cd ..; [[ -e x ]] do true; cd proj; done; cat x",
                    # No pass runs, so the `cd` back never does.
                    "cd ..; for i in $none; do cd %s; done; cat x",
                    "cd \"$Q\"; for i in $none; do cd %s; done; cat x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(
                    cmd.replace("%s", sh(self.workspace))))

    def test_a_group_after_a_loop_whose_do_was_read_as_a_word(self):
        """Q471: the hook crashed here, which left the string unjudged. bash
        runs all but the first, which it rejects after running line one."""
        for cmd in ("cat ../x\nfor i in 1 2 do cat x; done; { cat in.txt; }",
                    "for i do true; done; { cat ../x; }",
                    "select i do true; done; { cat ../x; }",
                    "for i do true; done | { cat ../x; }",
                    "for i do true; done; f() { cat ../x; }; f",
                    "f() for i do true; done; { cat ../x; }",
                    "(for i do true; done; { cat ../x; })",
                    "for i do for j do true; done; done; { cat ../x; }"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd))
            with self.subTest(cmd=cmd, inside=True):
                self.assertEqual("allow", self._decision(
                    cmd.replace("../x", "in.txt")))
        self.assertEqual("ask", self._decision(
            "bash -c 'for i do true; done; { cat ../x; }'"))
        # The group is not the outer loop's body, so its `}` ends no loop.
        self.assertEqual("deny", self._decision(
            "for i do true; for j do true; done; { true; }; cat x; cd ..; "
            "done"))

    def test_a_cd_behind_a_do_with_no_separator(self):
        # Each was allowed: the `cd`, or what it hides, was the header's (Q470).
        for cmd in ("for i do cd ..; break; done; cat x",
                    "for i do cd ..; break; done; { cat x; }",
                    "while [[ a ]] do cd ..; break; done; cat x",
                    "for i do true; { true; }; cat x; cd ..; done"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_loop_closed_beside_another_compound(self):
        # Only the outermost compound a group closes is the piped subshell.
        for cmd in ("for i in 1 2; { cat x; cd ..; } | cat",
                    "for i in 1 2; { cat x; cd ..; } 2>&1 | cat",
                    "for i in 1 2; { cat x; cd ..; } & wait",
                    "for i in 1 2; do cat x; { cd ..; } done | cat",
                    "for i in 1 2; do cat x; if true; then cd ..; fi done | cat",
                    "for i in 1 2; do cat x; for j in 1; do cd ..; done done "
                    "| cat"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))
        for cmd in ("for i in 1 2; { cat x; cd sub; cat x; cd ..; } | cat; cat x",
                    "for i in 1; do for j in 1; do cd sub; cd ..; done done "
                    "| cat; cat x",
                    "{ { cd ..; } } 2>&1 | cat; cat x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_command_straight_after_a_done(self):
        left = "for i in 1; do cd ..; break; cd %s; done" % sh(self.workspace)
        for cmd in ("if %s then cat x; fi" % left,
                    "if %s then cat < x; fi" % left,
                    "if %s then echo \"$(cat x)\"; fi" % left,
                    "while %s do cat x; done" % left,
                    "if %s then true | cat; fi; cat x" % left,
                    "for i in 1 2; do cat x; if %s then continue; fi; cd %s; "
                    "done" % (left, sh(self.workspace)),
                    # The `break` is the outer loop's, not the one closed.
                    "for i in 1 2; do cd ..; if for j in 1; do true; done "
                    "then break; fi; cd %s; done; cat x" % sh(self.workspace)):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))
        self.assertEqual("allow", self._decision(
            "if for i in 1 2; do cat x; done then cat x; fi"))
        # A redirect on the `done` opens before the first pass.
        self.assertEqual("allow", self._decision(
            "for i in 1 2; do cd sub; cat x || break; cd ..; done > out"))

    def test_a_pipe_after_a_closed_group_is_not_the_groups(self):
        self.assertNotIn(self._decision(
            "if { cd ..; } then true | cat; fi; cat x"), ("allow", None))

    def test_a_redirect_after_a_closer_leaves_the_pipe_to_the_group(self):
        for redir in ("", "> out", "2>&1", "<> in.txt", "2<> in.txt",
                      "{fd}> out", "{fd}< in.txt", "<<< a", "<> then",
                      "{fd}<> then"):
            for body in ("{ cd sub; }", "if true; then cd sub; fi",
                         "case a in a) cd sub;; esac"):
                for end in ("| cat", "& wait"):
                    cmd = "%s %s %s; cat ../%s" % (body, redir, end, self.TARGET)
                    with self.subTest(cmd=cmd):
                        self.assertIn(self._decision(cmd), ("ask", "deny"))

    def test_leaving_early_does_not_move_the_body(self):
        for cmd in ("for i in 1 2; do cat x; cd sub; cat x || break; cd ..; done",
                    "for i in 1 2; do cat x; break; done; cat x",
                    "for i in 1 2; do (cd ..; break); cat x; done; cat x",
                    "for i in 1 2; do cat x; for j in 1 2; do test -e x && "
                    "continue; break; done; done; cat x",
                    "while read l; do cd sub; cat x; cd ..; done; cat x",
                    "while (cd ..); do cat x; done; cat x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_pass_that_ends_where_it_started_is_still_followed(self):
        root = sh(self.workspace)
        for cmd in ("for i in 1 2; do cd sub; cat ../in.txt; cd ..; done",
                    "for i in 1 2; do cat x; cd sub; cat ../in.txt; cd ..; done; "
                    "cat in.txt",
                    "for i in 1 2; do cat x; cd %s; done" % root,
                    "for i in 1 2; do cd %s/sub; cat ../in.txt; done" % root,
                    "for i in 1 2; do cat x; cd \"$(pwd)\"; done",
                    "D=sub; for i in 1 2; do cat x; cd $D; cd ..; done",
                    "for i in 1 2; do (cd ..); cat x; done",
                    "for i in 1 2; do (cat x; cd ..); done",
                    "for i in 1 2; do cat x; cd .. | true; done",
                    "for i in 1 2; do cat x; env cd ..; done",
                    "for i in 1 2; do cat x; (cd sub; continue); done",
                    "for i in 1 2; do cat x; cd sub; "
                    "for j in 1 2; do continue; done; cd ..; done",
                    "for i in 1 2; do cd ..; done; cd %s; cat x" % root):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_session_directory_that_is_not_resolved_is_followed_too(self):
        # `sub/..` stands in for a symlink, which Windows may refuse to create.
        cwd = os.path.join(self.workspace, "sub", "..")
        for cmd, want in (
                ("for i in 1 2; do cat x; cd sub; cat y; cd ..; done", "allow"),
                ("for i in 1 2; do cat x; cd ..; done", "deny")):
            with self.subTest(cmd=cmd):
                out = run_hook(cmd, cwd, project_dir=self.workspace)
                self.assertEqual(
                    want, out["hookSpecificOutput"]["permissionDecision"])

    def test_a_shell_body_in_a_moving_loop_is_judged(self):
        for loop in ("for i in 1 2; do %s; cd ..; done",
                     "for i in 1 2; do cd ..; %s; done",
                     "for i in 1; do cd ..; done; %s"):
            for body, want in (("cat x", "deny"),
                               ("cat /q447-fake-target/f", "ask")):
                for form in ("bash -c '%s'", "timeout 5 sh -c '%s'",
                             "bash <<< '%s'", "echo '%s' | bash"):
                    cmd = loop % (form % body)
                    with self.subTest(cmd=cmd):
                        self.assertEqual(want, self._decision(cmd))

    def test_deep_nesting_is_bounded(self):
        def nested(n):
            return ("for i in 1 2; do cd sub; " * n + "cat in.txt; "
                    + "cd ..; done; " * n)
        os.makedirs(os.path.join(self.workspace, *["sub"] * 20))
        self.assertEqual("allow", self._decision(nested(20)))
        self.assertEqual("deny", self._decision(
            nested(guard.MAX_LOOP_NESTING + 10)))

    def test_the_work_a_string_can_ask_for_is_bounded(self):
        # No answer is reused between these loops, so the work grows as a cube.
        root = sh(self.workspace)

        def cubic(n):
            return ("for i in 1 2; do cd %s/sub; break; " % root * n
                    + "cd %s; done; " % root * n
                    + "cd %s; for i in 1 2; do cat x; done" % root)
        self.assertEqual("allow", self._decision(cubic(5)))
        self.assertEqual("deny", self._decision(cubic(45)))

    def test_a_relative_cd_from_an_unknown_cwd_stays_unknown(self):
        for cmd in ("cd \"$Q\"; cd sub; cat x",
                    "cd \"$Q\"; cd sub; echo \"$(cat x)\""):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))
        self.assertEqual("allow", self._decision(
            "cd \"$Q\"; cd %s; cat x" % sh(self.workspace)))


class SubshellCdTests(OutsideParentFixture, unittest.TestCase):
    """Q173: a `cd` in a subshell moves that subshell and nothing after it.

    The group loop applied every `cd` it met to the rest of the string, so one
    inside `( … )` or a bare `$( … )` moved the tracked cwd for the commands
    after the subshell closed. Into a subdirectory, that made a `../` read
    outside the workspace resolve back inside it and earn `allow`; out of the
    root, it named a path the command never touches. A pipeline segment and a
    backgrounded command run in subshells too. Every shape here was driven under
    bash 5.3.15 to see which file it reads.
    """

    def test_a_subshell_cd_does_not_reach_the_commands_after_it(self):
        # Pre-fix every one of these allowed a read of `<root>/../TARGET`.
        for cmd in ("(cd sub) && cat ../%s",
                    "( cd sub ) && cat ../%s",
                    "(cd sub); (cat ../%s)",
                    "( (cd sub); cat ../%s )",
                    "echo $(cd sub) && cat ../%s",
                    "x=$(cd sub; pwd) && cat ../%s",
                    "cd sub | cat ../%s",
                    "cd sub & wait; cat ../%s"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd % self.TARGET))

    def test_a_subshell_cd_does_not_place_a_later_substitution(self):
        # The walk that places substitution bodies (Q169) had the same leak.
        self.assertEqual("ask", self._decision(
            '(cd sub); echo "$(cat ../%s)"' % self.TARGET))

    def test_a_cd_still_moves_the_rest_of_its_own_subshell(self):
        for cmd in ("(cd sub && cat ../in.txt)",
                    "(cd sub; (cat ../in.txt))",
                    "{ cd sub; } && cat ../in.txt",
                    "cd sub && cat ../in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_leaving_a_subshell_restores_a_cwd_it_lost(self):
        # Pre-fix: deny, as a relative read after an untracked `cd`. The `cd`
        # never left the subshell, so `in.txt` is the workspace's own.
        self.assertEqual("allow", self._decision('(cd "$X") && cat in.txt'))
        self.assertEqual("deny", self._decision('cd "$X" && cat in.txt'))


class HereStringSubstCwdTests(OutsideParentFixture, unittest.TestCase):
    """Q177: a substitution in a `<<<` operand runs where the here-string sits.

    `split_groups` drops a here-string operand from both of its lists, because
    it is content rather than a path, so the walk that places substitution
    bodies (Q169) never saw the marker in it and resolved the body where the
    string started. After a `cd ..`, a read outside the workspace landed back
    inside it and earned `allow`. Each shape was driven
    under bash 5.3.15 to see which file it reads.
    """

    def _names_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for {cmd!r}")
        h = out["hookSpecificOutput"]
        self.assertEqual("ask", h["permissionDecision"], f"for {cmd!r}")
        self.assertIn(self.TARGET, h["permissionDecisionReason"], f"for {cmd!r}")

    def test_a_here_string_body_resolves_after_the_cd(self):
        # Pre-fix the first allowed, the second was silent.
        for cmd in ('cd .. && cat <<<"$(cat %s)"',
                    'cd .. && <<<"$(cat %s)"',
                    'cd .. && cat <<<"a $(cat %s) b"',
                    'cd .. && cat <<<"$(cat in.txt)" <<<"$(cat %s)"'):
            with self.subTest(cmd=cmd):
                self._names_target(cmd % self.TARGET)

    def test_a_here_string_body_inside_stops_prompting(self):
        # Pre-fix this asked about `<root>/../in.txt`, a file the command never
        # opens: bash reads the root's own `in.txt` from `sub/`.
        self.assertEqual("allow", self._decision(
            'cd sub && cat <<<"$(cat ../in.txt)"'))

    def test_a_here_string_operand_is_still_not_a_path(self):
        # The operand is content. Collecting it as a redirect target would
        # check it as a path, which is the shape this row first proposed and
        # measured as wrong.
        for cmd in ('cat <<<"/q177-fake-target"', 'cat <<<"$FOO"',
                    'cat <<<"~/q177-fake-target"'):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))


class FunctionCdTests(OutsideParentFixture, unittest.TestCase):
    """Q265: a `cd` in a function body moves nothing until the function runs.

    The group loop read the body's `cd` as if the definition had run it, so a
    `../` read written after the definition resolved back inside the root and
    earned `allow`. A call does run it, in the calling shell, so after one the
    cwd is unknown rather than wherever the definition pointed. Every shape here
    was driven under bash 5.3.15 to see which file it reads.
    """

    def test_a_definition_does_not_move_the_cwd(self):
        # Pre-fix the `f()` spellings allowed a read of `<root>/../TARGET`.
        for cmd in ("f() { cd sub; }; cat ../%s",
                    "f () { cd sub; }; cat ../%s",
                    "function f { cd sub; }; cat ../%s",
                    "function f() { cd sub; }; cat ../%s",
                    "f() if true; then cd sub; fi; cat ../%s",
                    "f() for i in 1; do cd sub; done; cat ../%s",
                    "f() while true; do cd sub; break; done; cat ../%s",
                    "f() { cd sub; }\ncat ../%s",
                    "f ()\n{\n cd sub\n}\ncat ../%s"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd % self.TARGET))

    def test_a_call_leaves_the_cwd_unknown(self):
        # bash reads the parent's file in every one. Pre-fix the `function`
        # spelling allowed it: its `cd` was never seen, so `in.txt` resolved
        # to the workspace's own.
        for cmd in ("f() { cd ..; }; f; cat in.txt",
                    "function f { cd ..; }; f; cat in.txt",
                    "g() { cd ..; }; f() { g; }; f; cat in.txt",
                    'f() { cd ..; }; f; echo "$(cat in.txt)"',
                    'f() { cd ..; }; echo "$(f; cat in.txt)"'):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_call_that_cannot_move_the_caller_keeps_the_cwd(self):
        # A subshell body, a `cd` in a subshell inside the body, a call in a
        # pipeline stage, and a body with no `cd` at all.
        for cmd in ("f() ( cd ..; ); f; cat in.txt",
                    "f() { (cd ..); }; f; cat in.txt",
                    "f() { cd ..; }; f | cat; cat in.txt",
                    "f() { echo hi; }; f; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_cd_still_moves_the_rest_of_its_body(self):
        self.assertEqual("allow", self._decision(
            "f() { cd sub; cat ../in.txt; }"))


class HeredocCdTests(OutsideParentFixture, unittest.TestCase):
    """Q514: a heredoc's body is judged from where its own `<<` sits.

    The hook counted the `<<` words against the bodies, so one with no body, or
    a body with no word, gave every later body the wrong directory. Every shape
    was driven under bash 5.3.15 in an `eval` ahead of `&&`: one that asks reads
    outside and one that allows does not.
    """

    _all = SkippedCdTests._all
    LATE = "cd ..; cat <<F\n$(cat x)\nF"
    # The `<<F` body starts after `cd @`, and the `<<G` one reads nothing.
    SPLIT = "cd ..; cat <<F; echo %s; cd @; cat <<G\n$(cat x)\nF\nok\nG"
    INNER = "cat <<E\nit's\nE\n"

    def test_a_double_less_with_no_body_moves_no_other(self):
        shifts = ("echo $((1<<2))", "((x=1<<2))", "echo \"$((1<<2))\"",
                  "for ((i=1<<0;i<2;i++)); do :; done", "[[ 1 -lt $((1<<2)) ]]",
                  "echo $((${x:-1}<<2))", "echo ${x:-$((1<<2))}",
                  "echo ${x:-$((${x:-1}<<2))}", "echo ${x:-<<Q}", "echo '<<'",
                  "a=(1); echo ${a[1<<2]}", "let 'x=1<<2'", "cat <<<a",
                  "echo $((1<<2)) $((1<<3)) <(cat <<E\na\nE\n)")
        self._all("ask", [s + "; " + self.LATE for s in shifts])
        self._all("allow", [
            s + "; cd sub; cat <<F\n$(cat ../in.txt)\nF" for s in shifts])

    def test_a_heredoc_in_a_process_substitution_is_its_own(self):
        self._all("ask", (
            "echo <(cat <<E\na\nE\n); " + self.LATE,
            "echo a > >(cat <<E\na\nE\n); " + self.LATE,
            "echo ${x:-<(cat <<E\na\nE\n)}; " + self.LATE,
            "cat <(cat <<E\nit's\nE\n); echo \"$(%s\n)\"" % self.LATE,
            "cd ..; echo <(cat <<E\n$(cat x)\nE\n)",
            "cd ..; echo <(cat <<E\n$(cat x)\nE\n); cd @",
            "echo <(cd ..; cat <<E\n$(cat x)\nE\n)"))
        self._all("allow", (
            "echo <(cat <<E\na\nE\n); cd sub; cat <<F\n$(cat ../in.txt)\nF",
            "echo <(cd sub; cat <<E\n$(cat ../in.txt)\nE\n)",
            "echo <(cd ..); cat <<E\n$(cat x)\nE"))

    def test_a_comment_in_a_brace_expansion_hides_nothing(self):
        for note in ("# it's", '# a "b'):
            for word in ("${x:-<(true %s\n)}", "${x:-$(true %s\n)}",
                         "${x:-${y:-<(true %s\n)}}", "${ true %s\n}"):
                word %= note
                self._all("ask", ("echo %s; cat ../x" % word, "cat ../x; echo " + word,
                                  "echo $(echo %s; cat ../x)" % word))
                self._all("allow", ("echo %s; cat in.txt" % word,))

    def test_a_body_starts_after_its_whole_line(self):
        inner = ["$(%s)" % self.INNER, "`%s`" % self.INNER, "<(%s)" % self.INNER,
                 "\"$(%s)\"" % self.INNER, "${x:-$(%s)}" % self.INNER,
                 "${x:-`%s`}" % self.INNER, "${x:-<(%s)}" % self.INNER,
                 "$(cat <<E\na \"b\nE\n)", "$(cat <<E\na)b\nE\n)",
                 "$(case a in a) true\n;; esac)", "$(true\n)", "<(true\n)"]
        split = [self.SPLIT % i for i in inner]
        self._all("ask", split)
        self._all("ask", ['echo "$(%s\n)"' % s for s in split])
        self._all("allow", [
            "cat <<F; echo %s; cd ..; cat <<'G'\n$(cat x)\nF\n$(cat x)\nG" % i
            for i in inner])

    def test_a_heredoc_on_a_group_or_alone_has_a_place(self):
        shapes = ("(cat) <<F", "(cd sub; cat) <<F", "(true; cat) <<F; true",
                  "true && (cat) <<F")
        self._all("allow", [s + "\n$(cat in.txt)\nF" for s in shapes] + [
            "(cd ..) <<F; cat in.txt\n$(cat in.txt)\nF"])
        self._all("ask", ["cd ..; %s\n$(cat x)\nF" % s for s in shapes] + [
            "cd ..; <<F\n$(cat x)\nF", "cd ..; ((1)) <<F\n$(cat x)\nF"])

    def test_a_delimiter_after_a_blank_is_no_operand(self):
        self._all("allow", ("cd sub << E; cat <<F\na\nE\n$(cat ../in.txt)\nF",))

    def test_a_number_in_the_text_is_not_a_heredocs(self):
        fake = "\ue0000\ue000"
        text, pattern = guard.mark_heredocs("<<F %s" % fake, [2])
        self.assertIsNone(pattern.search(fake))
        self.assertEqual("0", pattern.search(text).group(1))

    def test_a_function_called_in_a_body_runs_there(self):
        self._all("ask", ("m() { cat x; }; echo $((1<<2)); cd ..; cat <<F\n$(m)\nF",
                          "m() { cat x; }; " + (self.SPLIT % "$(true\n)").replace(
                              "$(cat x)", "$(m)")))


class FunctionCallCdTests(OutsideParentFixture, unittest.TestCase):
    """Q465: a function's body is judged from each directory a call runs it in.

    It was judged once, from where the definition sat, so `m() { cat x; }; cd
    ..; m` was allowed. Every shape was driven under bash 5.3.15 as Claude Code
    runs it, in an `eval` ahead of `&&`: one that asks or denies reads outside
    and one that allows does not. Those exporting a function were not run.
    """

    _all = SkippedCdTests._all

    def test_a_body_is_judged_from_the_call(self):
        self._all("ask", (
            "m() { cat x; }; cd ..; m",
            "function m { cat x; }; cd ..; m",
            "m() ( cat x ); cd ..; m",
            "m() for i in 1; do cat x; done; cd ..; m",
            "m() { case b in a) ;; *) cat x;; esac; }; cd ..; m",
            "m() { cat x; }\ncd ..\nm",
            "m() { cat x; } > out; cd ..; m",
            "m() { cd sub; cat x; }; cd ..; m",
            "m() { cat x; }; cd ..; m; cd @; m",
            "m() { cat x; }; cd ..; m; unset -f m; cd @; cat in.txt",
            # From a loop, a branch and a list.
            "m() { cat x; }; test -d t1 && cd ..; m",
            "m() { cat x; }; while m; do cd ..; break; done; m",
            "m() { cat x; }; cd nosuch; cd ..; m",
            "m() { cat x; }; if true; then cd ..; m; fi",
            "m() { cat x; }; cd ..; if false; then :; elif m; then :; fi",
            "m() { cat x; [[ $(true) ]]; }; cd ..; m",
            # Another definition, or one that may not run, takes nothing away.
            "m() { true; }; cd ..; m() { cat x; }; m",
            "m() { cat x; }; cd ..; m; m() { true; }",
            "true && m() { cat x; }; cd ..; m"))
        self._all("allow", (
            "m() { cat x; }; m",
            "m() { cat x; }; cd sub; m",
            "m() { cat x; }; cd sub; m; cd ..; m",
            "m() { cat x; }; cd ..; cd @; m",
            "m() { (cd sub && cat x); }; m; m",
            "m() { cat x; }; m; cd .."))

    def test_a_call_in_another_shell_or_behind_a_word_counts(self):
        self._all("ask", [
            "m() { cat x; }; cd ..; " + call for call in (
                "A=1 m", "m > out", "m 2>/dev/null", "! m", "time -p m",
                "(m)", "{ m; }", "m | true", "true | m", "m & wait",
                "coproc m; wait", "echo $(m)", "echo \"$(m)\"", "echo `m`",
                "echo ${ m; }", "cat <(m)", "a=($(m))", "[[ $(m) ]]",
                "case $(m) in *) ;; esac", "cat <<<\"$(m)\"",
                "cat <<E\n$(m)\nE", "echo \"$(cat <<E\n$(m)\nE\n)\"",
                "echo $(cat <<E\nx\nE\n); cat <<E\n$(m)\nE",
                "eval m", "eval 'm; true'", "eval '\\m'", "echo \"$(\\m)\"")]
            + ["m() { cat x; }; (cd ..; m)",
               "m() { echo \"$(cat x)\"; }; cd ..; m",
               "m() { echo \"$(cat x)\"; }; cd ..; echo \"$(m)\"",
               "m() { echo \"$(cat x)\"; }; cd ..; cat <<E\n$(m)\nE",
               "m() { echo \"$(cat x)\"; }; cd ..; cat <(m)",
               "m() { echo \"$(cat x)\"; }; cd ..; cat < <(m)",
               "m() { echo \"$(cat x)\"; }; cd ..; echo a > >(m)",
               "m() { echo \"$(cat x)\"; }; cd ..; cat <(cat <(m))",
               "m() { bash -c 'cat x'; }; cd ..; m",
               "m() { cat <<E\n$(cat x)\nE\n}; cd ..; m",
               "m() { cat x; }; echo ${ true; }; cd ..; m"])
        # A `cd` in the string that makes the call goes somewhere not followed.
        self._all("deny", (
            "m() { cat x; }; echo \"$(cd ..; m)\"",
            "m() { cat x; }; eval 'cd ..; m'",
            "c() { cd ..; }; m() { cat x; }; echo \"$(c; m)\"",
            "m() { cat x; cd ..; }; echo \"$(m; m)\""))
        self._all("allow", (
            "m() { cat x; cd ..; }; echo \"$(m)\"",
            "m() { cat x; }; echo $(m); cd ..",
            "m() { echo \"$(cat x)\"; }; cd sub; cat <(m); cd ..",
            "m() { cat x; }; cd ..; echo m",
            "m() { cat x; }; cd ..; grep -c m @/in.txt; cat @/in.txt",
            "m() { cat x; }; echo \"$(cat <<E\n$(m)\nE\n)\"; cd .."))

    def test_an_exported_function_is_followed_into_a_new_shell(self):
        self._all("ask", [
            "m() { cat x; }; export -f m; cd ..; " + call for call in (
                "bash -c m", "bash -ec m", "bash <<'E'\nm\nE",
                "find . -maxdepth 0 -exec bash -c m \\;")])
        self._all("deny", (
            "m() { cat x; }; export -f m; bash -c 'cd ..; m'",))

    def test_a_name_the_hook_cannot_read_may_be_any_function(self):
        self._all("ask", (
            "m() { cat x; }; cd ..; F=m; $F",
            "m() { cat x; }; cd ..; F=$(echo m); $F",
            "m() { cat x; }; F=$(echo m); cd ..; echo \"$(A=1 $F)\"",
            "m() { cat x; }; F=$(echo m); cd ..; echo \"$(true;A=1  B=2 $F)\"",
            "m() { cat x; }; F=$(echo m); cd ..; echo \"$(if true; then $F; fi)\"",
            "m() { cat x; }; F=$(echo m); cd ..; echo \"$({ $F; })\"",
            "m() { cat x; }; F=$(echo m); cd ..; echo \"$(true\n$F)\"",
            "m() { cat x; }; cd ..; $(echo m)",
            "m() { cat x; }; cd ..; for f in m; do $f; done",
            "m_a() { cat x; }; cd ..; for t in a; do \"m_$t\"; done",
            "m() { cat x; }; F=$(echo m); cd ..; eval \"$F\"",
            "m() { cat x; }; F=$(echo m); cd ..; echo $($F)",
            "run() { \"$@\"; }; m() { cat x; }; cd ..; run m",
            "run() { o=$(\"$@\"); }; m() { cat x; }; cd ..; run m"))
        # A program's own `-c` takes no shell command.
        self._all("allow", (
            "m() { cat x; }; (cd ..; go test \"$1\" -count=1)",))

    def test_a_body_that_calls_is_followed_through(self):
        self._all("ask", (
            "m() { cat x; }; n() { cd ..; m; }; n",
            "m() { cat x; }; n() { m; }; cd ..; n",
            "n() { m; }; m() { cat x; }; cd ..; n",
            "m() { cat <<E\n$(n)\nE\n}; n() { cat x; }; cd ..; m",
            "g() { cd ..; }; m() { cat x; }; g; m",
            "g() { test -d t1 && return; cd ..; }; m() { cat x; }; g; m",
            "a() { b; }; b() { c; }; c() { cd ..; }; m() { cat x; }; a; m",
            # Each way out of the body that moved the shell.
            "g() { cd ..; true && return; cd @; }; m() { cat x; }; g; m",
            "g() if true; then cd ..; else cd @; fi; m() { cat x; }; g; m",
            "g() if ! cd ..; then cd @; fi; m() { cat x; }; g; m",
            "g() for i in 1; do cd ..; continue; cd @; done; m() { cat x; }; g; m",
            # The call that would have moved the shell may not run.
            "m() { cd sub; }; cd sub; n() { cat ../x; }; cd ..; m > nosuch/f; n",
            "false && m() { cd sub; }; cd sub; n() { cat ../x; }; cd ..; m; n"))
        # How far up the temporary directory is decides between the two.
        for cmd in ("m() { cat x; cd ..; }; m; m",
                    "m() { cat x; cd ..; m; }; m",
                    "m() { cat x; n; }; n() { cd ..; m; }; m"):
            with self.subTest(cmd=cmd):
                self.assertIn(self._decision(cmd), ("ask", "deny"))
        self._all("deny", (
            "m() { cat x; }; for i in 1; do cd ..; m; done",
            "for i in 1 2; do m; cd ..; m() { cat x; }; done"))
        self._all("allow", (
            "m() { cd sub; cat x; cd ..; }; m; m",
            "m() { cat x; m; }; m",
            "m() { n; cat x; }; n() { m; }; cd sub; m"))

    def test_a_trap_may_run_anywhere_the_shell_goes(self):
        self._all("ask", (
            "m() { cat x; }; trap m EXIT; cd ..",
            "m() { cat x; }; trap 'rm -f t; m' EXIT; cd ..",
            "m() { cat x; }; F=$(echo m); trap \"$F\" EXIT; cd ..",
            "m() { cat x; }; trap m DEBUG; cd ..; true",
            "q() { cd ..; exit; }; m() { cat x; }; trap m EXIT; q",
            "n() { trap m EXIT; }; m() { cat x; }; n; cd ..",
            "m() { cat x; }; trap '\\m' EXIT; cd ..",
            # The subshell ends where its last command left it.
            "m() { cat x; }; (trap m EXIT; cd ..)",
            "m() { cat x; }; true | { trap m EXIT; cd ..; }",
            "m() { cat x; }; g() ( trap m EXIT; cd .. ); g"))
        self._all("deny", (
            "m() { cat x; }; trap 'cd ..; m' EXIT",
            "m() { cat x; }; eval 'trap m EXIT'; cd .."))
        self._all("allow", (
            "m() { cat x; }; trap m EXIT",
            "m() { cat x; }; trap m EXIT; cd sub"))

    def test_a_long_text_takes_time_in_proportion_to_its_length(self):
        # A quadratic search took over 10 s here, and this one 0.03 s.
        for unit in (";a=1", "; a=1", "&k=v"):
            with self.subTest(unit=unit):
                text = "$(date)" + unit * (80000 // len(unit))
                began = time.process_time()
                calls = guard.called_functions({"m"}, ["cat"], [text], [], set())
                self.assertLess(time.process_time() - began, 1.5)
                self.assertEqual(calls, {})

    def test_the_rounds_a_string_can_ask_for_are_bounded(self):
        env = mock.patch.dict(os.environ, CLAUDE_PROJECT_DIR=self.workspace)
        env.start()
        self.addCleanup(env.stop)

        def rounds(cmd):
            ctx = guard.build_context({"cwd": self.workspace}, cmd)
            once = guard.PossibleCwds.once
            with mock.patch.object(guard.PossibleCwds, "once", autospec=True,
                                   side_effect=once) as calls:
                offenders, _ = guard.analyze_command(cmd, ctx, self.workspace)
            # The groups and the substitutions are each walked.
            self.assertLessEqual(calls.call_count, 2 * (guard.ROUNDS + 1))
            return offenders

        def chain(n):
            return "f0() { cat x; }; " + "".join(
                "f%d() { f%d; }; " % (i + 1, i) for i in range(n)) \
                + "cd %%s; f%d" % n
        # Past the bound a body is taken to start somewhere unknown.
        self.assertFalse(rounds(chain(2) % "sub"))
        self.assertTrue(rounds(chain(2 * guard.ROUNDS) % ".."))
        self.assertTrue(rounds("m() { cat x; cd d; m; }; m"))
        self.assertTrue(rounds("a() { cd d; b; }; b() { cat x; cd ..; a; }; a"))
        names = range(200)
        cmd = "".join("f%d() { cat x; }; " % i for i in names) + "cd ..; "
        calls = guard.PossibleCwds.ran
        seen = []
        with mock.patch.object(
                guard.PossibleCwds, "ran", autospec=True,
                side_effect=lambda self, k, fun, cd, argv, called: (
                    seen.append(len(called)),
                    calls(self, k, fun, cd, argv, called))[1]):
            rounds(cmd + "$x; " * 200)
        # One entry stands for every function, rather than one each.
        self.assertLessEqual(max(seen), 1)


class InShellCdTests(OutsideParentFixture, unittest.TestCase):
    """Q356: a word that runs code in this shell leaves the cwd unknown.

    `eval`, `source`, `.`, a trap and a `mapfile -C` callback each run a list
    the string does not spell out, in the calling shell, so a `cd` there moves
    every later command. The tracker kept the cwd across them and a relative
    read of the parent's file earned `allow`. Every shape here was driven under
    bash 5.3.15 to see which file it reads.
    """

    def test_an_in_shell_word_leaves_the_cwd_unknown(self):
        # Pre-fix every one allowed; bash reads the parent's `in.txt` in all
        # but the ERR and INT rows, whose trap needs its signal to fire first.
        for cmd in ("eval cd ..; cat in.txt",
                    "eval 'cd ..'; cat in.txt",
                    "builtin eval cd ..; cat in.txt",
                    "source ./up.sh; cat in.txt",
                    ". ./up.sh; cat in.txt",
                    "source ./up.sh && cat in.txt",
                    "trap 'cd ..' DEBUG; cat in.txt",
                    "trap -- 'cd ..' ERR; cat in.txt",
                    "trap 'cd ..' EXIT INT; cat in.txt",
                    "mapfile -C 'cd ..;:' -c 1 a < in.txt; cat in.txt",
                    "mapfile -tC 'cd ..;:' -c1 a < in.txt; cat in.txt",
                    "f() { eval cd ..; }; f; cat in.txt",
                    'echo "$(eval cd ..; cat in.txt)"'):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_word_that_cannot_move_the_caller_keeps_the_cwd(self):
        # An EXIT trap fires after the last command, a reset or a listing
        # sets none, a `C` after `-d` is its delimiter, a piped `eval` runs in
        # a subshell, and a definition calls nothing.
        for cmd in ("trap 'cd ..' EXIT; cat in.txt",
                    "trap - DEBUG; cat in.txt",
                    "trap -p; cat in.txt",
                    "trap '' INT; cat in.txt",
                    "mapfile -t a < in.txt; cat in.txt",
                    "mapfile -dC a < in.txt; cat in.txt",
                    "mapfile -d -C a < in.txt; cat in.txt",
                    "eval cd .. | cat; cat in.txt",
                    "f() { eval cd ..; }; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_literal_trap_body_is_read_for_a_cd(self):
        # Q397: a trap body written out in the string is read like a funsub
        # body, so a cleanup that cannot cd keeps the cwd. Pre-fix every one
        # denied as an untracked cd, the first two lifted from real sessions.
        for cmd in ("trap 'rm -f ./tmp/k.pem' EXIT INT TERM; cat in.txt",
                    "cd sub; trap 'rm -f ./tmp/q215/app.key' EXIT INT TERM; "
                    "cat ../in.txt",
                    "trap \"rm -f ./tmp/k.pem\" INT; cat in.txt",
                    "trap 'rm -f \"$KEY_FILE\"' INT; cat in.txt",
                    "trap 'rm x | cd ..' INT; cat in.txt",
                    "f() { rm x; }; trap f INT; cat in.txt",
                    "g() { trap 'rm x' INT; }; g; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_trap_body_that_can_cd_or_cannot_be_read_drops_the_cwd(self):
        # A body that moves the cwd inline moves it from a trap too, and one
        # bash builds by expanding a word when the trap is set is not in the
        # string to read.
        for cmd in ("trap 'cd sub' INT; cat in.txt",
                    "trap 'rm x; cd ..' INT; cat in.txt",
                    "trap 'pushd ..' INT; cat in.txt",
                    "trap 'eval x' INT; cat in.txt",
                    "trap 'trap \"cd ..\" DEBUG' INT; cat in.txt",
                    "trap '${ cd ..; }' INT; cat in.txt",
                    "trap 'rm x | cd ..' INT; shopt -s lastpipe; cat in.txt",
                    "f() { cd ..; }; trap f INT; cat in.txt",
                    "trap f INT; f() { cd ..; }; cat in.txt",
                    "g() { trap 'cd ..' INT; }; g; cat in.txt",
                    "g() { trap 'rm x | cd ..' INT; }; shopt -s lastpipe; g; "
                    "cat in.txt",
                    "trap 'f() { cd ..; }' INT; f; cat in.txt",
                    "trap 'shopt -s lastpipe' INT; rm x | cd ..; cat in.txt",
                    'trap "$t" INT; cat in.txt',
                    'trap "rm $f" INT; cat in.txt',
                    "trap $t INT; cat in.txt",
                    'trap "$(echo cd ..)" INT; cat in.txt',
                    "trap `echo x` INT; cat in.txt",
                    "trap ~/x INT; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))


class FunsubCdTests(OutsideParentFixture, unittest.TestCase):
    """Q357: a bash 5.3 funsub runs its body in this shell.

    `${ list; }` and `${| list; }` substitute a list's output, or `$REPLY`,
    without the subshell a `$( )` gets, so a `cd` in one moves every later
    command. The lexer had no reading of either: the body's readers were never
    judged, and its `cd` reached the tracker only by accident, when an `x=`
    prefix left it in command position. Every shape here was driven under bash
    5.3.15 to see which file it reads.
    """

    def test_a_funsub_cd_moves_the_commands_after_it(self):
        # Pre-fix all but the `x=` row allowed; bash reads the parent's file.
        for cmd in ("echo ${ cd ..; }; cat in.txt",
                    'echo "${ cd ..; }"; cat in.txt',
                    "echo ${| cd ..; }; cat in.txt",
                    "x=${ cd ..; }; cat in.txt",
                    "echo ${ cd ..; } $(cat in.txt)",
                    "echo ${ echo ${ cd ..; }; }; cat in.txt",
                    "echo ${ cat ../in.txt; }",
                    # A heredoc in the body hid what followed it.
                    "echo ${ cat <<E\nhi\nE\ncd ..; }; cat in.txt",
                    'echo "${ cat <<E\nhi\nE\ncd ..; }"; cat in.txt',
                    "echo ${ cat <<'E'\nhi\nE\ncat ../in.txt; }"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd))

    def test_what_the_tracker_cannot_follow_is_unresolvable(self):
        # A function the funsub defines or holds, an operand built from one,
        # and a name it may reassign.
        for cmd in ("echo ${ f() { cd ..; }; }; f; cat in.txt",
                    "f() { echo ${ cd ..; }; }; f; cat in.txt",
                    "cat ${ cd ..; } in.txt",
                    "d=sub; echo ${ d=..; }; cd $d; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_a_funsub_that_cannot_move_the_caller_keeps_the_cwd(self):
        # A pipeline stage and a subshell hold their own cwd, a quoted one is
        # text, and a `cd` the tracker follows stays followed.
        for cmd in ("echo ${ cd ..; } | cat; cat in.txt",
                    "(echo ${ cd ..; }); cat in.txt",
                    "echo '${ cd ..; }'; cat in.txt",
                    "echo ${ cd sub; }; cat ../in.txt",
                    "echo ${ (cd ..); }; cat in.txt",
                    "for f in in.txt; do echo ${ :; }; cat $f; done",
                    "echo ${ echo }; }; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))


class PipedCompoundCdTests(OutsideParentFixture, unittest.TestCase):
    """Q272: a compound command piped or backgrounded as a whole is a subshell.

    Q173 kept a `cd` that is itself a pipeline stage from moving anything, but
    judged that from the separators around each simple command. A `cd` inside
    a `{ … }` group, loop or `if` sits between `;`s, so when the compound was
    piped or backgrounded its `cd` still moved the cwd for everything after,
    and a `../` read outside the workspace earned `allow`. Every shape here was
    driven under bash 5.3.15 to see which file it reads.
    """

    def test_a_piped_or_backgrounded_compound_keeps_its_cd(self):
        # Pre-fix every one of these allowed a read of `<root>/../TARGET`.
        for cmd in ("{ cd sub; } | cat; cat ../%s",
                    "{ cd sub; } & wait; cat ../%s",
                    "{ cd sub; } |& cat; cat ../%s",
                    "{ cd sub; } > /dev/null | cat; cat ../%s",
                    "for i in 1; do cd sub; done | cat; cat ../%s",
                    "for i in 1; do cd sub; done & wait; cat ../%s",
                    "while true; do cd sub; break; done | cat; cat ../%s",
                    "while true; do cd sub; break; done & wait; cat ../%s",
                    "until false; do cd sub; break; done | cat; cat ../%s",
                    "if true; then cd sub; fi | cat; cat ../%s",
                    "if true; then cd sub; fi & wait; cat ../%s",
                    "( { cd sub; } | cat; cat ../%s )"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd % self.TARGET))

    def test_a_later_stage_compound_keeps_its_cd(self):
        for cmd in ("echo | { cd sub; }; cat ../%s",
                    "echo x | while read l; do cd sub; done; cat ../%s"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd % self.TARGET))

    def test_a_cd_still_moves_the_rest_of_its_compound(self):
        # Pre-fix the later-stage shapes asked: the `cd` was read as a stage
        # of its own and moved nothing, so `../in.txt` named the parent's.
        for cmd in ("{ cd sub; cat ../in.txt; } | cat",
                    "echo | { cd sub; cat ../in.txt; }",
                    "echo | if cd sub; then cat ../in.txt; fi"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_lastpipe_last_stage_leaves_the_cwd_unknown(self):
        # `shopt -s lastpipe` runs the last stage in the current shell, so its
        # `cd` is real; bash reads the parent's `in.txt` in every one. Pre-fix
        # all five allowed, the `while` one only after this PR's first cut.
        for cmd in ("shopt -s lastpipe; echo x | while read x; do cd ..; done;"
                    " cat in.txt",
                    "shopt -s lastpipe; echo x | cd ..; cat in.txt",
                    "shopt -s lastpipe; echo x | { cd ..; }; cat in.txt",
                    "shopt -s lastpipe; x=$(echo | cd ..; cat in.txt)",
                    "shopt -s lastpipe; f() { echo | cd ..; }; f; cat in.txt",
                    "shopt -s lastpipe; false && shopt -u lastpipe;"
                    " echo x | cd ..; cat in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd))

    def test_lastpipe_off_again_or_backgrounded_keeps_the_subshell(self):
        for cmd, want in (
                ("shopt -s lastpipe; shopt -u lastpipe; echo x | while read x;"
                 " do cd sub; done; cat ../%s" % self.TARGET, "ask"),
                ("shopt -s lastpipe; echo x | cd .. & wait; cat in.txt",
                 "allow"),
                ("shopt -s lastpipe; (echo x | cd ..); cat in.txt", "allow")):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd))

    def test_an_unpiped_compound_still_moves_the_cwd(self):
        for cmd in ("{ cd sub; }; cat ../in.txt",
                    "{ cd sub; } && cat ../in.txt",
                    "if true; then cd sub; fi; cat ../in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))


class CasePatternCdTests(OutsideParentFixture, unittest.TestCase):
    """Q273: a `case` pattern's `)` closes no subshell.

    `split_groups` read every `)` as closing the innermost `(`. The `)` ending
    an unparenthesised pattern (`x)`) closes nothing, so inside a subshell it
    ended the subshell's scope early, and a `cd` later in that subshell moved
    the cwd for the rest of the string. Every shape here was driven under bash
    5.3.15 to see which file it reads.
    """

    def test_a_cd_after_a_case_stays_in_its_subshell(self):
        # Pre-fix the unparenthesised patterns allowed a read of
        # `<root>/../TARGET`; the `(x)` spelling already balanced.
        for cmd in ("(case x in x) ;; esac; cd sub); cat ../%s",
                    "(case x in (x) ;; esac; cd sub); cat ../%s",
                    "(case x in x|y) ;; esac; cd sub); cat ../%s",
                    "(case x in x) :;& y) :;;& *) ;; esac; cd sub); cat ../%s",
                    "(case x in\n x) echo a\n ;;\nesac; cd sub); cat ../%s",
                    "(case x in $(echo x)) ;; esac; cd sub); cat ../%s",
                    "(case x in x) case y in y) ;; esac; cd sub;; esac);"
                    " cat ../%s"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd % self.TARGET))

    def test_a_clause_is_still_read_as_commands(self):
        # A pattern is dropped; the clause after it, and whatever follows
        # `esac`, still has its paths checked.
        for cmd, want in (("case x in x) cat ../%s;; esac", "ask"),
                          ("case x in x) :;; y) :;; esac; cat ../%s", "ask"),
                          ("case x in x) echo hi; esac; cat ../%s", "ask")):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd % self.TARGET))

    def test_a_cd_in_a_clause_still_moves_the_cwd(self):
        for cmd in ("case x in *) cd sub;; esac; cat ../in.txt",
                    "(case x in x) cd sub; cat ../in.txt;; esac)"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))


class SubstBodyVarPropagationTests(unittest.TestCase):
    """Q66: a substitution body inherits the string's literal variables.

    `f=in.txt; echo "$(cat "$f")"` asked on an unresolvable `$f` where the same
    command without the `$( )` allowed. The body scan runs once for the whole
    string, so it gets only the names holding one literal throughout — a
    reassigned or poisoned name stays unresolvable and keeps its `ask`.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _defer(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")

    def _blocks_about(self, cmd, path, expected):
        # `expected` is explicit because the two shapes here now diverge: a
        # resolved outside value is an `ask`, while a name the hook could not
        # resolve is a `deny` carrying the literal-path rewrite.
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected,
                         f"expected {expected} for {cmd!r}; got {got!r}")
        self.assertIn(path, out["hookSpecificOutput"]["permissionDecisionReason"])

    # --- the motivating shapes stop prompting --------------------------------

    def test_quoted_subst_resolves_tracked_var(self):
        self._defer('f=in.txt; echo "$(cat "$f")"')

    def test_backtick_subst_resolves_tracked_var(self):
        self._defer('f=in.txt; echo "`cat "$f"`"')

    def test_var_holding_a_directory_prefix_resolves(self):
        self._defer('d=.; echo "$(cat $d/in.txt)"')

    def test_nested_subst_inherits_too(self):
        # `allow` rather than the defer the single-level case gets: the
        # alternating quotes of a nested substitution let shlex split the inner
        # `cat` out as a top-level group, so its `guarded` is not the
        # substitution recursion's to drop. Pre-fix this asked on `$f`.
        out = run_hook('f=in.txt; echo "$(echo "$(cat "$f")")"',
                       self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_nested_subst_outside_value_still_asks(self):
        self._blocks_about('f=/etc/q66-fake-target; echo "$(echo "$(cat "$f")")"',
                           "/etc/q66-fake-target", "ask")

    # --- an outside value still blocks ---------------------------------------

    def test_outside_value_inside_subst_asks(self):
        self._blocks_about('f=/etc/q66-fake-target; echo "$(cat "$f")"',
                           "/etc/q66-fake-target", "ask")

    # --- only string-wide stable names carry in ------------------------------

    def test_later_reassignment_does_not_launder_the_earlier_value(self):
        # The body runs while `f` still holds the outside path; substituting the
        # later in-workspace literal would drop the offender entirely. Being
        # unstable, `f` is not substituted at all, so the block survives as the
        # generic runtime-expanded `deny` rather than one naming the path.
        self._blocks_about('f=/etc/q66-fake-target; echo "$(cat "$f")"; f=in.txt',
                           "$f", "deny")

    def test_reassignment_leaves_the_var_unresolvable(self):
        # Both values are in-workspace, so nothing is hidden — but the name is
        # no longer stable, so the body keeps the runtime-expanded `deny`.
        self._blocks_about('f=in.txt; echo "$(cat "$f")"; f=other.txt', "$f", "deny")

    def test_poisoned_var_stays_unresolvable(self):
        self._blocks_about('f=in.txt; read f; echo "$(cat "$f")"', "$f", "deny")

    def test_ifs_clobber_stops_propagation_into_the_body(self):
        self._blocks_about('f=in.txt; IFS=:; echo "$(cat "$f")"', "$f", "deny")

    def test_pipeline_segment_assignment_does_not_reach_the_body(self):
        # `f=…` in a pipeline segment runs in a subshell, so bash never sets it
        # for the substitution that follows.
        self._blocks_about('true | f=in.txt; echo "$(cat "$f")"', "$f", "deny")

    def test_single_quoted_body_is_still_a_literal(self):
        self._defer("f=/etc/q66-fake-target; echo '$(cat \"$f\")'")

    # --- heredoc bodies get the map too, now that Q67 keeps it alive ---------

    def test_expanded_heredoc_body_subst_resolves_the_var(self):
        self._blocks_about('f=/etc/q66-fake-target\ncat <<EOF\n$(cat "$f")\nEOF',
                           "/etc/q66-fake-target", "ask")

    def test_quoted_heredoc_body_stays_literal(self):
        # A `<<'EOF'` body is data to bash, so its `$(…)` never runs and the
        # seeded map must not conjure an offender out of it.
        out = run_hook("f=/etc/q66-fake-target\ncat <<'EOF'\n$(cat \"$f\")\nEOF",
                       self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")


class SubstDepthCapTests(unittest.TestCase):
    """`MAX_SUBST_DEPTH` bounds the substitution recursion (Q63).

    It went unenforced for as long as `_analyze_command` read the group loop's
    paren-nesting counter — which shadowed the `depth` parameter and is 0 for
    any balanced command — so every level recursed as depth 1 and the cap never
    fired. Deep enough nesting then exhausted Python's own stack, and a hook
    that dies mid-decision is a hook Claude Code treats as a non-blocking
    error: the guard would enforce nothing at all."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _nest(levels, inner="cat /etc/q63-fake-target"):
        for _ in range(levels):
            inner = 'echo "$(%s)"' % inner
        return inner

    def test_recursion_stops_at_the_cap(self):
        # Pre-fix this maxed out at 1 for every input; the assertion below is
        # two-sided so neither the shadowing bug nor a runaway cap slips back.
        depths = []
        real = guard._analyze_command

        def spy(cmd, ctx, base_cwd, depth=0, *a, **kw):
            depths.append(depth)
            return real(cmd, ctx, base_cwd, depth, *a, **kw)

        ctx = guard.build_context(
            {"cwd": self.workspace, "tool_input": {}})
        with mock.patch.object(guard, "_analyze_command", spy):
            guard.analyze_command(self._nest(60), ctx, self.workspace)
        self.assertEqual(max(depths), guard.MAX_SUBST_DEPTH)

    def test_shallow_nesting_recurses_one_level_per_substitution(self):
        depths = []
        real = guard._analyze_command

        def spy(cmd, ctx, base_cwd, depth=0, *a, **kw):
            depths.append(depth)
            return real(cmd, ctx, base_cwd, depth, *a, **kw)

        ctx = guard.build_context(
            {"cwd": self.workspace, "tool_input": {}})
        with mock.patch.object(guard, "_analyze_command", spy):
            guard.analyze_command(self._nest(5), ctx, self.workspace)
        self.assertEqual(max(depths), 5)

    def test_pathological_nesting_does_not_kill_the_hook(self):
        # 1000 levels overflowed the interpreter stack pre-fix, so the hook
        # died with no decision at all. `main` has no catch-all, so a regressed
        # cap raises RecursionError here. In-process rather than `run_hook`:
        # its 10s subprocess bound timed out under parallel load (Q213), and
        # the assertion is about the stack, not the clock.
        payload = json.dumps({"tool_input": {"command": self._nest(1000)},
                              "cwd": self.workspace})
        out = io.StringIO()
        with mock.patch.dict(os.environ,
                             {"CLAUDE_PROJECT_DIR": self.workspace}), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                contextlib.redirect_stdout(out):
            guard.main()
        self.assertIn('"permissionDecision"', out.getvalue())

    def test_capping_recursion_does_not_hide_the_inner_read(self):
        # The cap stops the recursion, not the analysis: shlex does not track
        # quote nesting through `$(…)`, so the innermost command still surfaces
        # in an outer level's token stream and is flagged there.
        out = run_hook(self._nest(60), self.workspace,
                       project_dir=self.workspace)
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("/etc/q63-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])


class ExpansionRegexTests(unittest.TestCase):
    """EXPANSION_RE distinguishes a real `$`-expansion from a literal `$`."""

    def test_variables_are_expansions(self):
        for tok in ("$HOME", "${HOME}", "$1", "$?", "$@", "$(cmd)", "a/$x"):
            self.assertTrue(guard.EXPANSION_RE.search(tok), tok)

    def test_literal_dollars_not_expansions(self):
        for tok in ("$", "foo$", "a$.b", "price$", "$/tmp"):
            self.assertFalse(guard.EXPANSION_RE.search(tok), tok)


class Issue60EndToEndTests(unittest.TestCase):
    """False-positive tokens from issue #60 no longer prompt, while every
    real outside-workspace read/write in the same shapes still does."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    # --- assignment word / PIPESTATUS after a trailing comment --------------

    def test_pipestatus_after_comment_line_allow(self):
        # The reported case: `tee log # note` then a newline then an
        # assignment word. Pre-fix shlex swallowed the newline, merging
        # `EXIT=${PIPESTATUS[0]}` into the tee group as a runtime-expanded arg.
        self._decision(
            "make test 2>&1 | tee build.log # show\nEXIT=${PIPESTATUS[0]}",
            "allow")

    # --- HTML/SVG heredoc body content --------------------------------------

    def test_heredoc_html_body_not_flagged_allow(self):
        # `</div>` etc. in a heredoc body previously parsed as a `<` redirect
        # whose target `/div` looked like an outside path.
        self._decision(
            "cat > page.html <<'EOF'\n<div>hi</div>\n<script>x</script>\nEOF",
            "allow")

    def test_heredoc_svg_body_not_flagged_allow(self):
        self._decision(
            "cat > i.svg <<'EOF'\n<svg><defs><radialGradient/></defs></svg>\nEOF",
            "allow")

    # --- prose in echo/log strings after a comment --------------------------

    def test_echo_prose_after_comment_allow(self):
        self._decision(
            'grep -q ready in.txt # check\necho "worker pod: ${pod:-none}"',
            "allow")

    # --- bare / literal dollar ----------------------------------------------

    def test_lone_dollar_arg_allow(self):
        self._decision("grep foo in.txt $", "allow")

    # --- security preserved: real outside targets in the same shapes --------

    def test_outside_read_with_trailing_comment_ask(self):
        out = self._decision("cat /etc/q60-fake # peek", "ask")
        self.assertIn("/etc/q60-fake",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_guarded_after_commented_line_ask(self):
        # Comment line must not hide a following guarded outside read.
        self._decision("echo note # x\ncat /etc/q60-fake", "ask")

    def test_guarded_after_hash_in_backticks_or_brace_ask(self):
        # Q254: a comment in backticks ends at the closing backtick, and a `#`
        # in `${...}` is text, so neither hides the read after it.
        for head in ("echo `true # c`", 'echo "`echo "a # c"`"', "echo ${x:- #}"):
            with self.subTest(head=head):
                self._decision(head + " ; cat /etc/q60-fake", "ask")

    def test_guarded_after_quote_in_double_quoted_substitution_ask(self):
        # Q257: a `"` inside a substitution in double quotes does not close
        # the outer string, so the read after it is still judged.
        for head in ('echo "$(echo \'"\')"', 'echo "`echo \'"\'`"',
                     'echo "$(printf \'%s"\' x)"', 'echo "$(echo "a # c")"'):
            with self.subTest(head=head):
                self._decision(head + " ; cat /etc/q60-fake", "ask")

    def test_guarded_in_substitution_after_apostrophe_comment_ask(self):
        # Q258: the apostrophe in a comment opened a quote the substitution
        # scan never closed, so the read inside `"$(…)"` was never judged.
        self._decision("# don't\necho \"$(cat /etc/q60-fake)\"", "ask")

    def test_guarded_after_hash_in_extglob_or_test_ask(self):
        # Q258: a `(` or `|` starts no word in an extglob group or in
        # `[[ … ]]`, so the `#` after one is text and the read still runs.
        for cmd in ("[[ x == @(a|#b) ]]; echo $(cat /etc/q60-fake)",
                    "echo @(a|#b)$(cat /etc/q60-fake)"):
            with self.subTest(cmd=cmd):
                self._decision(cmd, "ask")

    def test_substitution_in_a_comment_is_not_judged(self):
        # Q258: bash reads a `#` straight after a subshell or an arithmetic
        # command as a comment, so nothing here reads the file.
        for cmd in ("(true)#$(cat /etc/q60-fake)",
                    "((1))#$(cat /etc/q60-fake)"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(
                    run_hook(cmd, self.workspace, project_dir=self.workspace))

    def test_heredoc_line_redirect_outside_ask(self):
        # The heredoc body is skipped, but a redirect on the command line to
        # an outside path is still checked.
        self._decision("cat <<EOF > /etc/q60-fake\nbody\nEOF", "ask")

    def test_command_after_heredoc_outside_ask(self):
        self._decision(
            "cat > f.txt <<EOF\nbody\nEOF\ncat /etc/q60-fake", "ask")

    def test_command_substitution_still_conservative_deny(self):
        # `$(...)` is unresolvable — must stay ask, not slip through as a
        # literal `$`.
        self._decision("cat $(echo /etc/q60-fake)", "deny")

    def test_quoted_hash_pattern_outside_ask(self):
        # A `#` inside quotes is a pattern char, not a comment — the outside
        # file after it must still be checked.
        self._decision("grep '#include' /etc/q60-fake", "ask")


class Issue83HeredocEndToEndTests(unittest.TestCase):
    """Heredoc bodies are stripped from the raw string before shlex, so body
    content — even an unbalanced quote that would abort the parse — never hides
    a real outside-workspace redirect on the command line (issue 83)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    def test_apostrophe_body_does_not_hide_outside_redirect(self):
        # The core bug: an apostrophe in the body made shlex abort with
        # ValueError, so the whole command deferred and the outside redirect
        # target went unchecked. Now the body is gone before shlex sees it.
        self._decision(
            "cat <<'EOF' > /etc/q83-fake\ndon't do this\nEOF", "ask")

    def test_apostrophe_body_safe_target_allow(self):
        # Same body, but writing to the workspace (stdout here) — allow.
        self._decision("cat <<'EOF'\ndon't do this\nEOF", "allow")

    def test_unbalanced_paren_body_does_not_hide_outside_redirect(self):
        self._decision(
            "cat <<EOF > /etc/q83-fake\nfunc foo( {\nEOF", "ask")

    def test_html_body_workspace_target_allow(self):
        self._decision(
            "cat > page.html <<'EOF'\n<div>x</div>\n<a href=\"/x\">\nEOF", "allow")

    def test_arithmetic_shift_no_longer_arms_delimiter(self):
        # `$((1<<2))` is a shift, not a heredoc — the following outside read must
        # be checked, not swallowed as a bogus body.
        self._decision("echo $((1<<2))\ncat /etc/q83-fake", "ask")

    def test_double_paren_arithmetic_shift_checks_following(self):
        self._decision("((1<<2))\ncat /etc/q83-fake", "ask")

    def test_double_less_in_comment_does_not_arm(self):
        # `<<EOF` inside a trailing comment must not swallow the next command.
        self._decision("echo hi # <<EOF\ncat /etc/q83-fake", "ask")

    def test_tab_strip_heredoc_outside_redirect_ask(self):
        self._decision("cat <<-EOF > /etc/q83-fake\n\thi\n\tEOF", "ask")

    def test_multiple_heredocs_then_outside_read_ask(self):
        self._decision(
            "cat <<A <<B\naaa\nA\nbbb\nB\ncat /etc/q83-fake", "ask")

    # --- `$(…)` in a body: expanded only under an unquoted delimiter (Q35) ---

    def test_substitution_in_quoted_delimiter_body_allow(self):
        # A quoted delimiter makes the body literal text, so the `$(…)` never
        # runs — flagging its outside read was a spurious prompt.
        self._decision(
            "cat > doc.md <<'EOF'\nrun $(cat /etc/q35-fake) to see\nEOF", "allow")

    def test_substitution_in_backslash_delimiter_body_allow(self):
        self._decision(
            "cat > doc.md <<\\EOF\nrun $(cat /etc/q35-fake)\nEOF", "allow")

    def test_substitution_in_unquoted_delimiter_body_ask(self):
        # No quoting: bash expands the body, so the read is real.
        out = self._decision(
            "cat > doc.md <<EOF\nrun $(cat /etc/q35-fake)\nEOF", "ask")
        self.assertIn("/etc/q35-fake",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_backtick_in_quoted_delimiter_body_allow(self):
        self._decision(
            "cat > doc.md <<'EOF'\nrun `cat /etc/q35-fake`\nEOF", "allow")

    def test_substitution_on_quoted_heredoc_command_line_still_blocks(self):
        # Only the BODY is literal; the command line around it still expands.
        # The redirect target is a substitution the hook can't read, so this
        # denies with the rewrite rather than asking.
        self._decision(
            "cat > \"$(cat /etc/q35-fake)\" <<'EOF'\nplain\nEOF", "deny")

    def test_substitution_after_quoted_heredoc_still_ask(self):
        self._decision(
            "cat <<'EOF'\n$(true)\nEOF\necho $(cat /etc/q35-fake)", "ask")

    # --- an odd quote in an expanded body colors nothing (Q50) --------------

    def test_apostrophe_before_substitution_in_body_ask(self):
        # A heredoc body carries no quoting, so the `'` in `don't` is text. Read
        # inline it opened a quoted run that swallowed the live `$(…)` after it.
        out = self._decision(
            "cat > doc.md <<EOF\ndon't run $(cat /etc/q50-fake)\nEOF", "ask")
        self.assertIn("/etc/q50-fake",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_apostrophe_in_body_then_substitution_on_later_line_ask(self):
        # The body's odd quote must not reach the command line that follows it.
        self._decision(
            "cat <<EOF\ndon't\nEOF\necho $(cat /etc/q50-fake)", "ask")

    def test_odd_double_quote_before_substitution_in_body_ask(self):
        self._decision(
            'cat <<EOF\nsay "hi\n$(cat /etc/q50-fake)\nEOF', "ask")

    def test_apostrophe_before_backtick_in_body_ask(self):
        self._decision(
            "cat <<EOF\ndon't\n`cat /etc/q50-fake`\nEOF", "ask")

    def test_escaped_substitution_in_body_after_apostrophe_allow(self):
        # `\$(` is quoted even in a body — bash writes it literally, so the
        # quote-inert scan must still honour the backslash.
        self._decision(
            "cat > doc.md <<EOF\ndon't run \\$(cat /etc/q50-fake)\nEOF", "allow")

    # --- a heredoc in a quoted substitution hides nothing (issue 169) -------

    def test_odd_quote_in_nested_body_still_checks_later_command(self):
        # The shape of a multi-paragraph commit message. The body's lone `"`
        # aborted shlex, so the whole command deferred and the `cp` target went
        # unchecked — a silent pass on an outside-workspace write.
        out = self._decision(
            'git commit -aqF "$(cat <<\'MSG\'\nhe said "hello\nMSG\n)"'
            " && cp notes.md /etc/q169-fake", "ask")
        self.assertIn("/etc/q169-fake",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_odd_quote_in_nested_backtick_body_still_checks(self):
        self._decision(
            'git commit -aqF "`cat <<\'MSG\'\nhe said "hello\nMSG\n`"'
            " && cp notes.md /etc/q169-fake", "ask")

    def test_odd_quote_in_nested_subshell_body_still_checks(self):
        self._decision(
            'echo "$( (cat <<\'MSG\'\nhe said "hello\nMSG\n) )"'
            " && cp notes.md /etc/q169-fake", "ask")

    def test_guarded_command_inside_the_substitution_still_checked(self):
        self._decision(
            'echo "$(cat /etc/q169-fake <<\'MSG\'\nhe said "hello\nMSG\n)"',
            "ask")

    def test_nested_heredoc_with_in_workspace_command_allow(self):
        self._decision(
            'git commit -aqF "$(cat <<\'MSG\'\nhe said "hello\nMSG\n)"'
            " && cat README.md", "allow")


class OffenderDisplayTests(unittest.TestCase):
    """Relative offender tokens are shown with their resolved landing path."""

    def test_relative_token_shows_resolved_path(self):
        self.assertEqual(
            guard.offender_display("notes.txt", "/outside/notes.txt"),
            "notes.txt -> /outside/notes.txt")

    def test_absolute_token_unchanged(self):
        # A leading slash is drive-relative on Windows, not absolute, so the
        # token has to be fully qualified for this branch to be the one under
        # test — resolving it is how the caller gets there anyway.
        tok = resolved_from(os.getcwd(), "/outside/notes.txt")
        self.assertEqual(guard.offender_display(tok, tok), tok)


class BuildReasonTests(unittest.TestCase):
    """The decision reason names offenders AND tailors the fix per category."""

    def test_outside_category_names_path_and_fix(self):
        # Issue 90: the fix must NOT suggest switching to the native
        # Read/Grep/Glob tools as a way to avoid the prompt — those are
        # guarded too (since 1.5.0), so an outside path prompts either way.
        r = guard.build_reason([("/etc/hosts", "outside")])
        self.assertIn("/etc/hosts", r)
        self.assertIn("inside the project root", r)
        self.assertIn("same check", r)
        self.assertNotIn("instead of bash", r)

    def test_expand_category_distinct_advice(self):
        # `~`/`$` tokens get the "write a literal path" advice, not the plain
        # outside-path advice — they may in fact land inside the root.
        r = guard.build_reason([("$HOME/.aws/credentials", "expand")])
        self.assertIn("$HOME/.aws/credentials", r)
        self.assertIn("literal path", r)
        self.assertNotIn("Outside-workspace path(s)", r)

    def test_untracked_category_mentions_cd(self):
        r = guard.build_reason([("data.txt", "untracked")])
        self.assertIn("data.txt", r)
        self.assertIn("cd", r)

    def test_categories_combine_in_stable_order(self):
        r = guard.build_reason([
            ("rel.txt", "untracked"),
            ("$X/y", "expand"),
            ("/etc/hosts", "outside"),
        ])
        # outside, then expand, then untracked — independent of input order.
        self.assertLess(r.index("/etc/hosts"), r.index("$X/y"))
        self.assertLess(r.index("$X/y"), r.index("rel.txt"))

    def test_tokens_deduplicated_and_sorted(self):
        r = guard.build_reason([
            ("/b", "outside"), ("/a", "outside"), ("/a", "outside"),
        ])
        self.assertEqual(r.count("/a"), 1)
        self.assertLess(r.index("/a"), r.index("/b"))

    def test_sibling_category_names_checkout_branch_and_fix(self):
        r = guard.build_reason([(
            "/repo/main/cmd/x.go", "sibling",
            {"root": "/repo/main", "branch": "main",
             "corrected": "/repo/wt/cmd/x.go"},
        )])
        self.assertIn("Sibling-checkout", r)
        self.assertIn("/repo/main", r)
        self.assertIn("on branch main", r)
        self.assertIn("/repo/wt/cmd/x.go", r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_sibling_override_wording_downgrades(self):
        r = guard.build_reason(
            [("/repo/main/x", "sibling",
              {"root": "/repo/main", "branch": "main",
               "corrected": "/repo/wt/x"})],
            override="deliberate")
        self.assertIn("prompting because", r)
        self.assertIn("deliberate", r)

    def test_kill_category_names_pattern_and_both_rewrites(self):
        r = guard.build_reason([(
            "pkill", "kill",
            {"cmd": "pkill", "pattern": "ginkgo", "root": "/repo/wt"},
        )])
        self.assertIn("Unanchored process kill", r)
        self.assertIn("ginkgo", r)
        self.assertIn("pgrep -fl", r)
        self.assertIn("/repo/wt", r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_kill_without_a_pattern_says_so(self):
        r = guard.build_reason([(
            "pkill", "kill", {"cmd": "pkill", "pattern": None, "root": "/repo/wt"},
        )])
        self.assertIn("no pattern at all", r)

    def test_kill_override_wording_downgrades(self):
        r = guard.build_reason(
            [("pkill", "kill",
              {"cmd": "pkill", "pattern": "ginkgo", "root": "/repo/wt"})],
            override="stuck harness")
        self.assertIn("prompting because", r)
        self.assertIn("stuck harness", r)


class DenyRepairOrderTests(unittest.TestCase):
    """A deny's reason is all the agent gets, so the order of its parts is the
    product: what was refused, then the repair the caller can apply, then the
    override. These pin that order for the kill and cross-session hints."""

    def assertInOrder(self, text, *needles):
        at = [text.index(n) for n in needles]
        self.assertEqual(at, sorted(at), "out of order: %r" % (needles,))

    KILL = [("pkill", {"cmd": "pkill", "pattern": "ginkgo", "root": "/repo/wt"})]

    def test_kill_states_the_offence_then_the_rewrite_then_the_override(self):
        r = guard.build_kill_hint(self.KILL, prefixable=True)
        self.assertInOrder(r, "blocked", "`ginkgo`", "Fix: run `pgrep -fl",
                           "`/repo/wt/…`", "WORKSPACE_GUARD_OVERRIDE")

    def test_kill_override_route_comes_last_for_every_tool(self):
        for prefixable, route in ((True, "prefix the command"),
                                  (False, "re-issue this through the Bash"),
                                  (None, "the override is the operator's")):
            with self.subTest(prefixable=prefixable):
                r = guard.build_kill_hint(self.KILL, prefixable=prefixable)
                self.assertInOrder(r, "Fix:", route)
                self.assertTrue(r.endswith(guard.override_hint(
                    "a deliberate cross-workspace kill", prefixable)))
                self.assertEqual(r.count("WORKSPACE_GUARD_OVERRIDE"), 1)

    def test_powershell_kill_leads_with_its_own_rewrite(self):
        kills = [("Stop-Process", {"cmd": "Stop-Process", "pattern": "node",
                                   "root": "C:\\repo\\wt", "shell": "powershell"})]
        r = guard.build_kill_hint(kills, prefixable=None)
        self.assertInOrder(r, "`node`", "Fix: run `Get-Process",
                           "Where-Object", "the override is the operator's")
        self.assertNotIn("pgrep", r)

    def test_taskkill_leads_with_its_own_rewrite_whatever_the_shell(self):
        kills = [("taskkill", {"cmd": "taskkill", "pattern": "node.exe",
                               "root": "C:\\repo\\wt", "shell": "powershell"})]
        r = guard.build_kill_hint(kills, prefixable=None)
        self.assertInOrder(r, "`node.exe`", "Fix: run `tasklist",
                           "the override is the operator's")
        self.assertNotIn("pgrep", r)
        self.assertNotIn("Get-Process", r)

    def test_prompting_kill_offers_no_repair(self):
        # The operator has already chosen the override; a rewrite after it
        # would contradict the choice.
        r = guard.build_kill_hint(self.KILL, override="stuck harness")
        self.assertTrue(r.startswith("Unanchored process kill(s) — prompting"))
        self.assertNotIn("Fix:", r)

    CROSS = [("/claude/s/other/scratchpad/x", {"corrected": "/claude/s/me/scratchpad/x"})]

    def test_crosssession_states_the_offence_then_own_scratchpad_then_override(self):
        r = guard.build_crosssession_hint(self.CROSS, "tmp", prefixable=True)
        self.assertInOrder(r, "blocked", "`/claude/s/other/scratchpad/x`",
                           "Fix: write to `/claude/s/me/scratchpad/x`",
                           "ask it with SendMessage",
                           "WORKSPACE_GUARD_OVERRIDE")
        self.assertNotIn("./tmp/", r)

    def test_crosssession_read_offers_only_the_handoff_before_override(self):
        # A read wants the other session's output, so there is no path of
        # its own to redirect it to.
        crosses = [("/claude/s/other/scratchpad/x",
                    {"corrected": "/claude/s/me/scratchpad/x", "read": True})]
        r = guard.build_crosssession_hint(crosses, "tmp", prefixable=True)
        self.assertInOrder(r, "blocked", "`/claude/s/other/scratchpad/x`",
                           "Fix: to get another session's output",
                           "WORKSPACE_GUARD_OVERRIDE")
        self.assertNotIn("write to", r)

    def test_crosssession_without_a_scratchpad_falls_back_before_override(self):
        crosses = [("/claude/s/other/scratchpad/x", {"corrected": None})]
        r = guard.build_crosssession_hint(crosses, "tmp", prefixable=True)
        self.assertInOrder(r, "`/claude/s/other/scratchpad/x`",
                           "Fix: use the repo-local scratch dir `./tmp/`",
                           "ask it with SendMessage",
                           "WORKSPACE_GUARD_OVERRIDE")

    def test_crosssession_override_route_comes_last_for_every_tool(self):
        for prefixable, route in ((True, "prefix the command"),
                                  (False, "re-issue this through the Bash"),
                                  (None, "the override is the operator's")):
            with self.subTest(prefixable=prefixable):
                r = guard.build_crosssession_hint(self.CROSS, "tmp",
                                                  prefixable=prefixable)
                self.assertInOrder(r, "Fix:", route)
                self.assertTrue(r.endswith(guard.override_hint(
                    "a deliberate cross-session access", prefixable)))
                self.assertEqual(r.count("WORKSPACE_GUARD_OVERRIDE"), 1)

    def test_prompting_crosssession_offers_no_repair(self):
        r = guard.build_crosssession_hint(self.CROSS, "tmp", override="handoff")
        self.assertTrue(r.startswith("Cross-session scratch access — prompting"))
        self.assertNotIn("Fix:", r)

    def test_build_reason_keeps_each_hint_contiguous(self):
        # A combined reason must not interleave one hint's repair into another.
        r = guard.build_reason(
            [("pkill", "kill", self.KILL[0][1]),
             ("/claude/s/other/scratchpad/x", "crosssession", self.CROSS[0][1])],
            prefixable=True)
        self.assertInOrder(r, "Unanchored process kill", "Fix: run `pgrep -fl",
                           "Cross-session scratch access", "Fix: write to")


class ReasonAdviceEndToEndTests(unittest.TestCase):
    """The emitted reason carries actionable advice end-to-end (subprocess)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _reason(self, cmd):
        out = run_hook(cmd, self.workspace)
        self.assertIsNotNone(out, f"expected a decision for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_outside_path_reason_has_fix(self):
        r = self._reason("cat /etc/hosts")
        self.assertIn("/etc/hosts", r)
        self.assertIn("same check", r)

    def test_tilde_home_token_reason_uses_outside_advice(self):
        # Q19: `~/…` now expands to the home directory, which is outside this
        # tempdir workspace, so the offender lands in the 'outside' bucket (not
        # 'expand') and gets the outside-path advice.
        self.assertIsNotNone(guard.resolved_home(), "no home directory resolves")
        r = self._reason("cat ~/.ssh/id_rsa")
        self.assertIn("~/.ssh/id_rsa", r)
        self.assertIn("same check", r)

    def test_tilde_user_token_reason_uses_expand_advice(self):
        # `~user` isn't deterministically resolvable (needs a pwd lookup), so
        # it still defers to the runtime-expanded advice path.
        r = self._reason("cat ~someuser/secret")
        self.assertIn("~someuser/secret", r)
        self.assertIn("literal path", r)

    def test_dollar_token_reason_uses_expand_advice(self):
        r = self._reason("cat $HOME/.aws/credentials")
        self.assertIn("$HOME/.aws/credentials", r)
        self.assertIn("literal path", r)

    def test_untracked_cd_reason_mentions_cd(self):
        r = self._reason("popd && cat data.txt")
        self.assertIn("data.txt", r)
        self.assertIn("untracked cd", r)


class BlockingAttributionTests(unittest.TestCase):
    """Both blocking verdicts open with the guard's name.

    Claude Code names the plugin in neither the ask prompt nor the text handed
    back from a deny, so the opener is the only trace of which hook stopped the
    command either way. The opener is a cross-guard convention
    (foreground-guard's friction report keys its attribution on it), so the
    contract regex is pinned here alongside the literal prefix. Every driver is
    exercised through `decide`, the one place that emits the pair, rather than
    through each handler's fixture.
    """

    # foreground-guard 0.5.1, scripts/friction-report.py: DENY_TEXT. The
    # optional `Error: ` is Claude Code's own wrapping, not part of our string.
    DENY_TEXT = re.compile(r'^(?:Error:\s*)?([a-z0-9-]+-guard):\s')

    SIBLING = ("/repo/main/x", "sibling",
               {"root": "/repo/main", "branch": "main",
                "corrected": "/repo/wt/x"})
    KILL = ("pkill", "kill",
            {"cmd": "pkill", "pattern": "ginkgo", "root": "/repo/wt"})
    OUTSIDE = ("/q5-fake-target", "outside", None)
    HOSTTEMP = ("/tmp/q5-fake-target", "hosttemp", None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _decide(self, offenders, bypass=False, **ctx_kw):
        fields = dict(
            proj=self.workspace, cwd=self.workspace, session_id="",
            session_tmp_root=os.path.join(self.workspace, "no-such-tmp-root"),
            session_proj_dir=None, tmp_roots=(), tmp_allow=(),
            tmp_action="deny", read_prefixes=(), session_wt=None,
            override=None, kill_anchor=None)
        fields.update(ctx_kw)
        return guard.decide(offenders, guard.Ctx(**fields), bypass)

    def _assert_attributed(self, reason):
        m = self.DENY_TEXT.match(reason)
        self.assertIsNotNone(
            m, f"reason does not match the cross-guard opener: {reason!r}")
        self.assertEqual(m.group(1), "workspace-guard")
        self.assertEqual(reason.count(guard.ATTRIBUTION), 1)

    def test_bypass_outside_deny_is_attributed(self):
        decision, reason = self._decide([self.OUTSIDE], bypass=True)
        self.assertEqual(decision, "deny")
        self._assert_attributed(reason)

    def test_host_temp_deny_is_attributed(self):
        decision, reason = self._decide([self.HOSTTEMP])
        self.assertEqual(decision, "deny")
        self._assert_attributed(reason)

    def test_sibling_checkout_deny_is_attributed(self):
        decision, reason = self._decide([self.SIBLING])
        self.assertEqual(decision, "deny")
        self._assert_attributed(reason)

    def test_unanchored_kill_deny_is_attributed(self):
        decision, reason = self._decide([self.KILL])
        self.assertEqual(decision, "deny")
        self._assert_attributed(reason)

    def test_advice_survives_the_prefix(self):
        # The prefix leads; the categorized body and its fix follow unchanged.
        for bypass in (True, False):
            _, reason = self._decide([self.OUTSIDE], bypass=bypass)
            self.assertTrue(reason.startswith(
                guard.ATTRIBUTION + "Outside-workspace path(s): "), reason)
            self.assertIn("/q5-fake-target", reason)
            self.assertIn("Fix:", reason)

    def test_both_verdicts_are_attributed(self):
        # The pair the same offender produces: denied under bypassPermissions,
        # asked otherwise. Neither carries the plugin name without this opener,
        # so a driver that attributes one verdict and not the other is the
        # regression this pins.
        seen = {}
        for bypass in (True, False):
            decision, reason = self._decide([self.OUTSIDE], bypass=bypass)
            self._assert_attributed(reason)
            seen[decision] = reason
        self.assertEqual(set(seen), {"deny", "ask"})

    def test_ask_reason_is_attributed(self):
        decision, reason = self._decide([self.OUTSIDE])
        self.assertEqual(decision, "ask")
        self._assert_attributed(reason)

    def test_host_temp_downgraded_to_ask_is_attributed(self):
        decision, reason = self._decide([self.HOSTTEMP], tmp_action="ask")
        self.assertEqual(decision, "ask")
        self._assert_attributed(reason)

    def test_overridden_cross_workspace_ask_is_attributed(self):
        for offender in (self.SIBLING, self.KILL):
            decision, reason = self._decide([offender], override="deliberate")
            self.assertEqual(decision, "ask")
            self._assert_attributed(reason)


class BlockingAttributionEndToEndTests(unittest.TestCase):
    """The attributed reason reaches the emitted JSON (subprocess)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _out(self, cmd, expected, **kw):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], expected, cmd)
        return hso["permissionDecisionReason"]

    def test_bypass_outside_deny(self):
        r = self._out("cat /q5-fake-target", "deny",
                      permission_mode="bypassPermissions")
        self.assertTrue(r.startswith("workspace-guard: "), r)

    def test_host_temp_deny(self):
        r = self._out("cat /tmp/q5-fake-target", "deny")
        self.assertTrue(r.startswith("workspace-guard: "), r)

    def test_unanchored_kill_deny(self):
        r = self._out("pkill -f ginkgo", "deny")
        self.assertTrue(r.startswith("workspace-guard: "), r)

    def test_outside_ask_is_attributed(self):
        r = self._out("cat /q5-fake-target", "ask")
        self.assertTrue(r.startswith("workspace-guard: "), r)

    def test_allow_reason_stays_bare(self):
        # `allow` surfaces to neither the operator nor the agent — no prompt and
        # no refusal text — so the opener would only add noise to the decision
        # stream, which already carries `hookName`.
        r = self._out("cat ./in-workspace.txt", "allow")
        self.assertFalse(r.startswith("workspace-guard: "), r)

    def test_attribution_appears_once(self):
        # A reason that already named the guard in prose would read
        # "workspace-guard: workspace-guard ..." once the prefix went on
        # unconditionally.
        for cmd, expected, kw in (
                ("cat /q5-fake-target", "ask", {}),
                ("cat /tmp/q5-fake-target", "deny", {}),
                ("cat /q5-fake-target", "deny",
                 {"permission_mode": "bypassPermissions"})):
            r = self._out(cmd, expected, **kw)
            self.assertEqual(r.count("workspace-guard"), 1, r)


class HostTempHelperTests(unittest.TestCase):
    """Unit coverage for the host-temp classification helpers."""

    def test_path_at_or_under_boundary(self):
        # Callers pass realpaths, which carry the platform separator.
        self.assertTrue(guard.path_at_or_under(native("/tmp"), native("/tmp")))
        self.assertTrue(guard.path_at_or_under(native("/tmp/x"), native("/tmp")))
        self.assertTrue(guard.path_at_or_under(native("/tmp/a/b"), native("/tmp")))
        # Sibling lookalikes must NOT match (the os.sep boundary).
        self.assertFalse(guard.path_at_or_under(native("/tmpfoo"), native("/tmp")))
        self.assertFalse(guard.path_at_or_under(native("/tmpfs/x"), native("/tmp")))
        self.assertFalse(
            guard.path_at_or_under(native("/var/tmpx"), native("/var/tmp")))

    def test_is_host_temp_with_explicit_roots(self):
        roots = {native("/tmp"), native("/var/tmp")}
        self.assertTrue(guard.is_host_temp(native("/tmp/out"), roots))
        self.assertTrue(guard.is_host_temp(native("/var/tmp/x"), roots))
        self.assertFalse(guard.is_host_temp(native("/etc/passwd"), roots))
        self.assertFalse(guard.is_host_temp(native("/tmpfoo/x"), roots))

    def test_split_pathlist_colon_and_comma(self):
        # `:` is the POSIX list separator but part of a Windows drive letter,
        # so the split is on os.pathsep — `;` there — plus a comma everywhere.
        self.assertEqual(
            guard._split_pathlist("/a%s/b,/c" % os.pathsep), ["/a", "/b", "/c"])
        self.assertEqual(guard._split_pathlist(""), [])
        self.assertEqual(guard._split_pathlist("  /a , , /b "), ["/a", "/b"])

    def test_matches_allowlist_exact_and_prefix(self):
        # Callers always pass an already-resolved realpath, so mirror that
        # (on macOS /tmp/ok -> /private/tmp/ok); the pattern stays user-written.
        base = os.getcwd()
        ok = resolved_from(base, "/tmp/ok")
        self.assertTrue(guard.matches_allowlist(ok, ["/tmp/ok"], base))
        self.assertTrue(
            guard.matches_allowlist(os.path.join(ok, "x"), ["/tmp/ok"], base))
        self.assertFalse(guard.matches_allowlist(
            resolved_from(base, "/tmp/nope"), ["/tmp/ok"], base))
        self.assertFalse(guard.matches_allowlist(ok, [], base))

    def test_matches_allowlist_glob(self):
        # The resolved realpath (possibly /private-prefixed on macOS) still
        # matches a user-written /tmp glob.
        base = os.getcwd()
        self.assertTrue(guard.matches_allowlist(
            resolved_from(base, "/tmp/build-123"), ["/tmp/build-*"], base))
        self.assertFalse(guard.matches_allowlist(
            resolved_from(base, "/tmp/other"), ["/tmp/build-*"], base))

    def test_host_temp_roots_includes_defaults(self):
        roots = guard.host_temp_roots(os.getcwd())
        # Defaults are always present (resolved), regardless of env.
        self.assertIn(os.path.realpath("/tmp"), roots)
        self.assertIn(os.path.realpath("/var/tmp"), roots)

    def test_host_temp_roots_includes_platform_temp_dir(self):
        # The directory this tier exists to catch. On POSIX it is
        # $TMPDIR-or-/tmp and already among the defaults; on Windows it is
        # %TMP%, which the POSIX names miss entirely.
        roots = guard.host_temp_roots(os.getcwd())
        self.assertIn(os.path.realpath(tempfile.gettempdir()), roots)

    def test_build_scratch_hint_present_vs_absent(self):
        with tempfile.TemporaryDirectory() as proj:
            # No scratch dir yet -> "create it" guidance.
            absent = guard.build_scratch_hint(proj, "tmp/")
            self.assertIn("Create a gitignored `tmp`", absent)
            self.assertIn(".gitignore", absent)
            self.assertIn("WORKSPACE_GUARD_TMP_ACTION=ask", absent)
            # Once present -> names it concretely.
            os.mkdir(os.path.join(proj, "tmp"))
            present = guard.build_scratch_hint(proj, "tmp/")
            self.assertIn("Use the repo-local scratch dir `./tmp/`", present)

    def test_build_scratch_hint_names_session_scratchpad(self):
        # Q56: the second legitimate destination. Absent by default so the
        # message never points at a directory the harness didn't create.
        with tempfile.TemporaryDirectory() as proj:
            self.assertNotIn("scratchpad",
                             guard.build_scratch_hint(proj, "tmp/"))
            pad = os.path.join(proj, "pad")
            hint = guard.build_scratch_hint(proj, "tmp/", pad)
            self.assertIn(pad, hint)
            self.assertIn("allowed read-write", hint)
            # Still steers to the repo-local dir first, knobs still last.
            self.assertLess(hint.index("tmp"), hint.index(pad))
            self.assertIn("WORKSPACE_GUARD_TMP_ALLOW", hint)

    def test_session_scratchpad_requires_an_existing_dir(self):
        with tempfile.TemporaryDirectory() as root:
            sess = "aaaaaaaa-1111-2222-3333-444444444444"
            self.assertIsNone(guard.session_scratchpad(sess, root))
            self.assertIsNone(guard.session_scratchpad("", root))
            self.assertIsNone(guard.session_scratchpad(sess, None))
            pad = os.path.join(root, sess, "scratchpad")
            os.makedirs(pad)
            self.assertEqual(guard.session_scratchpad(sess, root), pad)


class HostTempDenyTests(unittest.TestCase):
    """Host-wide temp (/tmp, /var/tmp, $TMPDIR) is denied (default) and steered
    to a repo-local scratch dir — reusing the same path extraction/resolution as
    the outside-workspace check, so text mentions and lookalike paths don't fire.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _expect(self, cmd, expected, **kw):
        out = self._run(cmd, **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})")
        return out

    # --- DENY cases ---------------------------------------------------------

    def test_cat_tmp_deny(self):
        out = self._expect("cat /tmp/q-hosttemp-out", "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("/tmp/q-hosttemp-out", reason)
        self.assertIn("./tmp/", reason)                 # steers to repo-local
        self.assertIn("WORKSPACE_GUARD_TMP_ACTION=ask", reason)

    def test_rm_quoted_tmp_deny(self):
        self._expect('rm "/tmp/q-hosttemp-x"', "deny")

    def test_var_tmp_deny(self):
        self._expect("cat /var/tmp/q-hosttemp-x", "deny")

    def test_sort_output_tmp_deny(self):
        # `-o /tmp/...` is a write target — host temp, denied.
        self._expect("sort -o /tmp/q-hosttemp-out in.txt", "deny")

    def test_redirect_to_tmp_deny(self):
        # Redirect target under /tmp, with a guarded command present.
        self._expect("cat in.txt > /tmp/q-hosttemp-log", "deny")

    def test_cd_tmp_then_relative_redirect_deny(self):
        # `cd /tmp && cat /dev/null > evil` -> /tmp/evil (host temp).
        self._expect("cd /tmp && cat /dev/null > evil", "deny")

    def test_mktemp_style_dest_under_tmp_deny(self):
        # `cp` into /tmp is the common "scratch file" pattern -> deny.
        self._expect("cp ./in.txt /tmp/q-hosttemp-copy", "deny")

    def test_tmpdir_resolved_path_deny(self):
        # macOS-style: $TMPDIR resolves under /var/folders/...; a path under it
        # is host temp. Simulated cross-platform via a custom TMPDIR root.
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = os.path.realpath(tmpdir)
            target = os.path.join(tmpdir, "session-scratch")
            self._expect(f"cat {sh(target)}", "deny",
                         env_extra={"TMPDIR": tmpdir})

    # --- NO-MATCH cases (must NOT deny) -------------------------------------

    def test_repo_local_dot_tmp_allow(self):
        self._expect("cat ./tmp/out.txt", "allow")

    def test_relative_tmp_allow(self):
        self._expect("cat tmp/out.txt", "allow")

    def test_tmp_in_middle_of_relative_path_allow(self):
        self._expect("cat foo/tmp/bar", "allow")

    def test_tmpfs_lookalike_not_host_temp_ask(self):
        # `/tmpfs` is a different absolute path — outside, but NOT host temp,
        # so it asks (the generic outside decision), it does not deny.
        self._expect("cat /tmpfs/x", "ask")

    def test_tmpfoo_lookalike_not_host_temp_ask(self):
        self._expect("cat /tmpfoo/x", "ask")

    def test_home_tmp_not_host_temp_ask(self):
        # `~/tmp` expands to $HOME/tmp — outside this workspace but not under a
        # host-temp root, so it asks rather than denies.
        self._expect("cat ~/tmp", "ask")

    def test_url_with_tmp_component_not_a_path_allow(self):
        # A URL is not an absolute path token; it resolves cwd-relative and
        # lands in-workspace -> allow (never treated as host temp).
        self._expect("cat https://host/tmp/x", "allow")

    def test_tmp_as_grep_pattern_text_allow(self):
        # `/tmp` as the search *pattern* is not a file argument — the only file
        # is the in-workspace in.txt. No deny, no false positive.
        self._expect("grep /tmp in.txt", "allow")

    def test_tmp_as_sed_program_text_allow(self):
        self._expect("sed 's#/tmp#X#' in.txt", "allow")

    # --- config knobs -------------------------------------------------------

    def test_action_ask_softens_to_prompt(self):
        self._expect("cat /tmp/q-hosttemp-x", "ask",
                     env_extra={"WORKSPACE_GUARD_TMP_ACTION": "ask"})

    def test_unknown_action_falls_back_to_deny(self):
        self._expect("cat /tmp/q-hosttemp-x", "deny",
                     env_extra={"WORKSPACE_GUARD_TMP_ACTION": "bogus"})

    def test_allowlist_exact_path_escapes_to_allow(self):
        self._expect("cat /tmp/ok-scratch", "allow",
                     env_extra={"WORKSPACE_GUARD_TMP_ALLOW": "/tmp/ok-scratch"})

    def test_allowlist_does_not_exempt_other_tmp_paths(self):
        self._expect("cat /tmp/not-listed", "deny",
                     env_extra={"WORKSPACE_GUARD_TMP_ALLOW": "/tmp/ok-scratch"})

    def test_allowlist_glob_escapes_to_allow(self):
        self._expect("cat /tmp/build-42/log", "allow",
                     env_extra={"WORKSPACE_GUARD_TMP_ALLOW": "/tmp/build-*"})

    def test_extra_root_extends_deny(self):
        # An additional root makes a non-default location host temp too.
        with tempfile.TemporaryDirectory() as extra:
            extra = os.path.realpath(extra)
            target = os.path.join(extra, "x")
            self._expect(f"cat {sh(target)}", "deny",
                         env_extra={"WORKSPACE_GUARD_TMP_ROOTS": extra})

    def test_scratch_dir_name_config_in_reason(self):
        out = self._expect("cat /tmp/q-hosttemp-x", "deny",
                           env_extra={"WORKSPACE_GUARD_SCRATCH_DIR": "scratch/"})
        self.assertIn("./scratch/",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_present_scratch_dir_named_concretely(self):
        os.mkdir(os.path.join(self.workspace, "tmp"))
        out = self._expect("cat /tmp/q-hosttemp-x", "deny")
        self.assertIn("Use the repo-local scratch dir `./tmp/`",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    # --- interactions -------------------------------------------------------

    def test_claude_managed_other_session_is_cross_session_not_host_temp(self):
        # Another session's task output under /tmp/claude-<uid> is denied as
        # cross-session scratch, NOT as host temp, whose "use ./tmp/" steer
        # would be wrong for a read.
        owner = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        current = "ffffffff-0000-1111-2222-333333333333"
        path = os.path.join(guard.claude_tmp_root(), "-Users-me-proj",
                            owner, "tasks", "abc.output")
        out = self._expect(f"cat {sh(path)}", "deny", session_id=current)
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Cross-session scratch access", reason)
        self.assertNotIn("Host-wide temp", reason)

    def test_deny_message_names_this_sessions_scratchpad(self):
        # Q56: the deny steers to two destinations, not one — an agent told only
        # about `./tmp/` infers the harness scratchpad is off-limits too.
        sess = "5e551011-1111-2222-3333-444444444444"
        proj_dir = os.path.join(guard.claude_tmp_root(),
                                "-guardtest-q56-%d" % os.getpid())
        pad = os.path.join(proj_dir, sess, "scratchpad")
        try:
            os.makedirs(pad, exist_ok=True)
            out = self._expect("cat in.txt > /tmp/q56-hosttemp-log", "deny",
                               session_id=sess)
            reason = out["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn(pad, reason)
            self.assertIn("./tmp/", reason)     # still names the repo-local dir
        finally:
            shutil.rmtree(proj_dir, ignore_errors=True)

    def test_deny_message_omits_scratchpad_when_absent(self):
        # No session_id -> nothing to name; the message is unchanged.
        out = self._expect("cat in.txt > /tmp/q56-hosttemp-log", "deny")
        self.assertNotIn(
            "scratchpad", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_unguarded_command_to_tmp_still_defers(self):
        # The capability only upgrades paths the hook already extracts. An
        # unguarded command (no SPEC row) is untouched, even targeting /tmp.
        out = self._run("ls /tmp/whatever")
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_bare_redirect_from_unguarded_to_tmp_deny(self):
        # Q26: a redirect target is a shell-level write the hook resolves even
        # when the command word is unguarded, so `echo hi > /tmp/x` now denies
        # (host temp) instead of deferring.
        out = self._expect("echo hi > /tmp/whatever", "deny")
        self.assertIn("/tmp/whatever",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_printf_redirect_from_unguarded_to_tmp_deny(self):
        self._expect("printf hi > /tmp/q26-hosttemp-log", "deny")

    def test_cd_tmp_then_unguarded_redirect_deny(self):
        # cd into host temp + an unguarded command's relative redirect: the
        # target resolves to /tmp/out.txt via cwd tracking (Q26).
        out = self._expect("cd /tmp && echo x > out.txt", "deny")
        self.assertIn("out.txt",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    # --- mktemp (Q26) -------------------------------------------------------
    # mktemp's default location is host temp, so a bare/`-d`/`-t`/`-p /tmp`
    # invocation denies; an explicit in-workspace target allows.

    def test_mktemp_bare_default_deny(self):
        # Clear $TMPDIR so the default resolves to /tmp deterministically.
        out = self._expect("mktemp", "deny", env_extra={"TMPDIR": None})
        self.assertIn("/tmp",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_mktemp_directory_flag_default_deny(self):
        self._expect("mktemp -d", "deny", env_extra={"TMPDIR": None})

    def test_mktemp_dash_t_prefix_deny(self):
        # -t resolves to the default host-temp location on both GNU and BSD.
        self._expect("mktemp -t q26-prefix", "deny", env_extra={"TMPDIR": None})

    def test_mktemp_dash_p_tmp_deny(self):
        self._expect("mktemp -p /tmp q26.XXXXXX", "deny")

    def test_mktemp_tmpdir_inline_tmp_deny(self):
        self._expect("mktemp --tmpdir=/tmp q26.XXXXXX", "deny")

    def test_mktemp_slashed_template_under_tmp_deny(self):
        self._expect("mktemp /tmp/q26.XXXXXX", "deny")

    def test_mktemp_workspace_target_dir_allow(self):
        # -p into a repo-local dir is the steered-to pattern -> allow.
        self._expect("mktemp -p ./scratch q26.XXXXXX", "allow")

    def test_mktemp_workspace_slashed_template_allow(self):
        self._expect("mktemp ./q26.XXXXXX", "allow")

    def test_mktemp_cluster_dp_workspace_allow(self):
        # Q32: -dp ./scratch is -d -p ./scratch -> repo-local target -> allow
        # (previously false-denied because -dp was read as one unknown flag).
        self._expect("mktemp -dp ./scratch q32.XXXXXX", "allow")

    def test_mktemp_cluster_dp_tmp_deny(self):
        # -dp into host temp is still an explicit host-temp target -> deny.
        self._expect("mktemp -dp /tmp q32.XXXXXX", "deny")

    def test_mktemp_version_defers(self):
        # Informational invocation creates nothing -> defer to normal perms.
        out = self._run("mktemp --version")
        self.assertIsNone(out, f"expected defer, got {out!r}")

    # --- inline TMPDIR= relocates the default location (Q34) ----------------

    def test_mktemp_inline_tmpdir_workspace_allow(self):
        # `TMPDIR=./scratch mktemp` writes into the repo -> allow (pre-Q34 the
        # prefix was stripped and it false-denied to host temp).
        self._expect("TMPDIR=./scratch mktemp", "allow")

    def test_mktemp_inline_tmpdir_workspace_dir_flag_allow(self):
        self._expect("TMPDIR=./scratch mktemp -d", "allow")

    def test_mktemp_inline_tmpdir_workspace_dash_t_allow(self):
        # -t uses the (now repo-local) default location.
        self._expect("TMPDIR=./scratch mktemp -t q34-prefix", "allow")

    def test_mktemp_inline_tmpdir_host_temp_deny(self):
        self._expect("TMPDIR=/tmp/q34-fake mktemp", "deny")

    def test_mktemp_inline_tmpdir_unexpanded_deny(self):
        # A `$`-bearing value isn't a trusted literal -> host-temp default deny.
        self._expect("TMPDIR=$SOMEDIR mktemp", "deny", env_extra={"TMPDIR": None})

    def test_mktemp_inline_tmpdir_explicit_p_still_wins(self):
        # Explicit -p into host temp wins over the workspace TMPDIR= prefix.
        self._expect("TMPDIR=./scratch mktemp -p /tmp/q34-fake x.XX", "deny")


def _have_git():
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except Exception:
        return False


# Every wording by which a reason has promised a prompt. Under
# bypassPermissions each offender denies, so none may appear there (Q333).
PROMPT_PROMISES = ("prompting because", "downgrade", "approve this prompt",
                   "soften this to a prompt")


def assert_no_prompt_promise(tc, reason):
    for phrase in PROMPT_PROMISES:
        tc.assertNotIn(phrase, reason)


class BypassReasonTests(unittest.TestCase):
    """Under bypassPermissions no category's reason names a prompt (Q333)."""

    CROSS = {
        "sibling": ("/repo/main/x", "sibling",
                    {"root": "/repo/main", "branch": "main",
                     "corrected": "/repo/wt/x"}),
        "kill": ("pkill", "kill",
                 {"cmd": "pkill", "pattern": "node", "root": "/repo/wt"}),
        "crosssession": ("/s/other/out", "crosssession",
                         {"corrected": "/s/mine/scratchpad"}),
    }

    def test_cross_categories_under_bypass_promise_no_prompt(self):
        for cat, off in self.CROSS.items():
            for prefixable in (True, False, None):
                with self.subTest(cat=cat, prefixable=prefixable):
                    r = guard.build_reason([off], prefixable=prefixable,
                                           bypass=True)
                    assert_no_prompt_promise(self, r)
                    self.assertNotIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_override_under_bypass_says_it_changes_nothing(self):
        for cat, off in self.CROSS.items():
            with self.subTest(cat=cat):
                r = guard.build_reason([off], override="stuck harness",
                                       prefixable=True, bypass=True)
                assert_no_prompt_promise(self, r)
                self.assertIn("WORKSPACE_GUARD_OVERRIDE is set (stuck harness) "
                              "but changes nothing under bypassPermissions", r)
                self.assertIn("blocked", r)

    def test_without_bypass_the_routes_are_still_named(self):
        # The inversion: the same builders outside bypass keep both wordings.
        for cat, off in self.CROSS.items():
            with self.subTest(cat=cat):
                self.assertIn("downgrade",
                              guard.build_reason([off], prefixable=True))
                self.assertIn("prompting because",
                              guard.build_reason([off], override="r",
                                                 prefixable=True))

    def test_outside_and_awk_under_bypass_promise_no_prompt(self):
        for off in (("/q333/x", "outside"), ("$f", "awktarget")):
            with self.subTest(cat=off[1]):
                assert_no_prompt_promise(
                    self, guard.build_reason([off], bypass=True))
                self.assertIn("approve this prompt", guard.build_reason([off]))

    def test_hosttemp_hint_under_bypass_drops_the_soften_knob(self):
        hint = guard.build_scratch_hint("/q333", "tmp", bypass=True)
        assert_no_prompt_promise(self, hint)
        self.assertIn("WORKSPACE_GUARD_TMP_ALLOW", hint)
        self.assertIn("WORKSPACE_GUARD_TMP_ACTION=ask",
                      guard.build_scratch_hint("/q333", "tmp"))


@unittest.skipUnless(_have_git(), "git not available")
class SiblingCheckoutTests(unittest.TestCase):
    """Worktree-aware sibling-checkout deny (issue 62).

    Builds a REAL git repo with linked worktrees (so the parser is exercised
    against git's actual on-disk metadata, not a hand-rolled mock) and asserts
    the Bash + Edit/Write deny behavior. The fixture lives under $HOME rather
    than a system tempdir so its paths are not classified as host-temp — that
    keeps the sibling decision cleanly separated from the /tmp deny.
    """

    def _git(self, args, cwd):
        env = os.environ.copy()
        # Isolate from the developer's global/system git config (templates,
        # hooksPath, signing) and supply a deterministic identity.
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_TERMINAL_PROMPT": "0",
        })
        return subprocess.run(["git"] + args, cwd=cwd, env=env,
                              capture_output=True, text=True, check=True)

    def setUp(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertTrue(home and os.path.isdir(home),
                        f"no home directory to build the fixture under: {home!r}")
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        self.base = os.path.realpath(self._tmp.name)
        self.main = os.path.join(self.base, "main")
        os.mkdir(self.main)
        self._git(["init"], self.main)
        with open(os.path.join(self.main, "root.txt"), "w") as f:
            f.write("x\n")
        self._git(["add", "."], self.main)
        self._git(["commit", "-m", "init"], self.main)
        self.main_branch = self._git(
            ["rev-parse", "--abbrev-ref", "HEAD"], self.main).stdout.strip()
        self.wt = os.path.join(self.base, "wt-a")
        self._git(["worktree", "add", "-b", "feat-a", self.wt], self.main)
        self.other = os.path.join(self.base, "wt-b")
        self._git(["worktree", "add", "-b", "feat-b", self.other], self.main)
        self.main = os.path.realpath(self.main)
        self.wt = os.path.realpath(self.wt)
        self.other = os.path.realpath(self.other)
        # Links living OUTSIDE every checkout, standing in for the documented
        # `~/.claude/skills/<name> -> <repo>/<name>` install layout.
        self.links = os.path.join(self.base, "links")
        os.mkdir(self.links)
        os.symlink(os.path.join(self.main, "root.txt"),
                   os.path.join(self.links, "live"))
        os.symlink(os.path.join(self.main, "gone.txt"),
                   os.path.join(self.links, "dangling"))
        os.symlink(self.main, os.path.join(self.links, "dirlink"))
        # And one inside the session's own checkout, pointing at the sibling.
        os.symlink(os.path.join(self.main, "root.txt"),
                   os.path.join(self.wt, "inlink"))

    def tearDown(self):
        # Worktrees hold no locks once the subprocesses exit; plain cleanup is
        # enough (the whole tree is removed).
        self._tmp.cleanup()

    def _run(self, data, proj=None, cwd=None, env_extra=None):
        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = proj or self.wt
        for k, v in (env_extra or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        data = dict(data)
        data.setdefault("cwd", cwd or self.wt)
        r = subprocess.run(
            [sys.executable, str(SCRIPT)], input=json.dumps(data),
            capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, f"hook errored: {r.stderr!r}")
        out = r.stdout.strip()
        return json.loads(out) if out else None

    def _bash(self, cmd, **kw):
        return self._run({"tool_input": {"command": cmd}}, **kw)

    def _edit(self, tool, file_path, **kw):
        return self._run(
            {"tool_name": tool, "tool_input": {"file_path": file_path}}, **kw)

    def _decision(self, out):
        self.assertIsNotNone(out, "expected a decision, got defer")
        return out["hookSpecificOutput"]["permissionDecision"]

    def _reason(self, out):
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    # --- unit: detection helpers --------------------------------------------

    def test_resolve_session_worktree_in_worktree(self):
        s = guard.resolve_session_worktree(self.wt)
        self.assertIsNotNone(s)
        self.assertTrue(s["in_worktree"])
        self.assertEqual(s["root"], self.wt)
        self.assertEqual(s["common"], os.path.realpath(
            os.path.join(self.main, ".git")))

    def test_resolve_session_worktree_main_checkout_not_worktree(self):
        s = guard.resolve_session_worktree(self.main)
        self.assertIsNotNone(s)
        self.assertFalse(s["in_worktree"])

    def test_resolve_checkout_non_repo_returns_none(self):
        self.assertIsNone(guard._resolve_checkout(self.base))

    def test_sibling_checkout_for_primary(self):
        s = guard.resolve_session_worktree(self.wt)
        root, branch = guard.sibling_checkout_for(
            os.path.join(self.main, "cmd", "main.go"), s)
        self.assertEqual(root, self.main)
        self.assertEqual(branch, self.main_branch)

    def test_sibling_checkout_for_other_worktree(self):
        s = guard.resolve_session_worktree(self.wt)
        root, branch = guard.sibling_checkout_for(
            os.path.join(self.other, "x.py"), s)
        self.assertEqual(root, self.other)
        self.assertEqual(branch, "feat-b")

    def test_sibling_checkout_for_own_workspace_is_none(self):
        s = guard.resolve_session_worktree(self.wt)
        self.assertIsNone(
            guard.sibling_checkout_for(os.path.join(self.wt, "x"), s))

    def test_sibling_checkout_for_unrelated_repo_is_none(self):
        # A different git repo entirely -> different common-dir -> not a sibling.
        with tempfile.TemporaryDirectory(dir=self.base) as other_repo:
            other_repo = os.path.realpath(other_repo)
            self._git(["init"], other_repo)
            s = guard.resolve_session_worktree(self.wt)
            self.assertIsNone(guard.sibling_checkout_for(
                os.path.join(other_repo, "x"), s))

    def test_branch_label_reads_head(self):
        admin = os.path.realpath(os.path.join(self.main, ".git"))
        self.assertEqual(guard._branch_label(admin), self.main_branch)

    # --- Bash: writes into a sibling checkout deny --------------------------

    def test_bash_redirect_into_primary_deny(self):
        target = os.path.join(self.main, "root.txt")
        out = self._bash(f"cat /dev/null > {sh(target)}")
        self.assertEqual(self._decision(out), "deny")
        r = self._reason(out)
        self.assertIn("Sibling-checkout", r)
        self.assertIn(self.main, r)
        self.assertIn(self.main_branch, r)
        # Names the corrected in-session path (same relative path).
        self.assertIn(os.path.join(self.wt, "root.txt"), r)

    def test_bash_cp_into_other_worktree_deny(self):
        target = os.path.join(self.other, "copy.txt")
        out = self._bash(f"cp root.txt {sh(target)}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("feat-b", self._reason(out))

    def test_bash_tee_into_primary_deny(self):
        out = self._bash(f"echo hi | tee {sh(os.path.join(self.main, 'log.txt'))}")
        self.assertEqual(self._decision(out), "deny")

    def test_bash_rm_in_sibling_deny(self):
        out = self._bash(f"rm -f {sh(os.path.join(self.main, 'root.txt'))}")
        self.assertEqual(self._decision(out), "deny")

    # --- Q84: the same writes under a supervising posture -------------------

    def test_bash_redirect_into_primary_asks_under_supervise(self):
        target = os.path.join(self.main, "root.txt")
        out = self._bash(f"cat /dev/null > {sh(target)}",
                         env_extra={"WORKSPACE_GUARD_POSTURE": "supervise"})
        self.assertEqual(self._decision(out), "ask")
        r = self._reason(out)
        # The fix text is what makes the prompt worth answering, so it has to
        # survive the softening rather than be replaced by it.
        self.assertIn("Sibling-checkout", r)
        self.assertIn(os.path.join(self.wt, "root.txt"), r)
        self.assertIn("normally denies", r)

    def test_bash_rm_in_sibling_holds_when_its_own_knob_says_deny(self):
        out = self._bash(
            f"rm -f {sh(os.path.join(self.main, 'root.txt'))}",
            env_extra={"WORKSPACE_GUARD_POSTURE": "supervise",
                       "WORKSPACE_GUARD_SIBLING_ACTION": "deny"})
        self.assertEqual(self._decision(out), "deny")

    def test_bash_sibling_write_denies_with_no_posture_set(self):
        # The default this posture is opt-in against, pinned beside it.
        out = self._bash(f"cp root.txt {sh(os.path.join(self.other, 'c.txt'))}",
                         env_extra={"WORKSPACE_GUARD_POSTURE": None,
                                    "WORKSPACE_GUARD_SIBLING_ACTION": None})
        self.assertEqual(self._decision(out), "deny")

    # --- Bash: an operand that IS a link is judged by the link ---------------
    # `rm link` unlinks the link and never writes the target, so resolving the
    # operand through to a sibling checkout denied a removal that lands nothing
    # on the wrong branch.

    def test_bash_rm_of_link_into_sibling_is_not_denied(self):
        out = self._bash(f"rm {sh(os.path.join(self.links, 'live'))}")
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_rm_of_dangling_link_into_sibling_is_not_denied(self):
        # The target does not exist, so there is nothing there to protect.
        out = self._bash(f"rm {sh(os.path.join(self.links, 'dangling'))}")
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_rm_of_link_to_sibling_checkout_root_is_not_denied(self):
        out = self._bash(f"rm {sh(os.path.join(self.links, 'dirlink'))}")
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_mv_of_link_source_into_sibling_is_not_denied(self):
        src = os.path.join(self.links, "live")
        dst = os.path.join(self.links, "renamed")
        out = self._bash(f"mv {sh(src)} {sh(dst)}")
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_rm_of_link_inside_own_checkout_is_allowed(self):
        # The link lives in this session's worktree; unlinking it is an
        # in-workspace write however far its target points.
        out = self._bash("rm ./inlink")
        self.assertEqual(self._decision(out), "allow")

    # The protection this must not weaken: a *directory* link in the path, with
    # a real file inside the sibling as the operand.
    def test_bash_rm_through_directory_link_still_denies(self):
        target = os.path.join(self.links, "dirlink", "root.txt")
        out = self._bash(f"rm {sh(target)}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_mv_destination_still_follows_link_into_sibling(self):
        # `mv src dirlink/x` writes INTO the checkout the link names, so the
        # destination keeps resolving. Only `mv`'s sources are entry operands.
        dst = os.path.join(self.links, "dirlink", "copy.txt")
        out = self._bash(f"mv root.txt {sh(dst)}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    # --- Bash: a checkout ROOT is inside its own checkout -------------------
    # The walk used to start at dirname(), which for a checkout root is one
    # level too high, so removing a whole sibling escaped the rule while
    # removing one file inside it was denied.

    def test_bash_rm_of_sibling_worktree_root_denies(self):
        out = self._bash(f"rm -rf {sh(self.other)}")
        self.assertEqual(self._decision(out), "deny")
        r = self._reason(out)
        self.assertIn("Sibling-checkout", r)
        self.assertIn("feat-b", r)

    def test_bash_rm_of_primary_checkout_root_denies(self):
        out = self._bash(f"rm -rf {sh(self.main)}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn(self.main_branch, self._reason(out))

    def test_bash_cp_into_sibling_checkout_root_denies(self):
        # Same walk change, reached by a content operand: the destination names
        # the checkout directory itself.
        out = self._bash(f"cp root.txt {sh(self.other)}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("feat-b", self._reason(out))

    # --- Bash: reads keep today's behavior (ask, not deny) ------------------

    def test_bash_read_of_sibling_asks_not_deny(self):
        out = self._bash(f"cat {sh(os.path.join(self.main, 'root.txt'))}")
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_grep_of_sibling_asks(self):
        out = self._bash(f"grep x {sh(os.path.join(self.other, 'root.txt'))}")
        self.assertEqual(self._decision(out), "ask")

    # --- Q208: a symbolic link's target is named, not written ---------------
    # `ln -s TARGET LINK` writes only at LINK. Installing a link outside every
    # checkout that points into the primary is the documented skills layout,
    # and it was denied as a sibling-checkout write.

    def _symlink_into_main(self):
        return sh(os.path.join(self.main, "root.txt"))

    def test_bash_symlink_outside_into_sibling_asks_on_the_link(self):
        link = os.path.join(self.links, "new")
        out = self._bash(f"ln -s {self._symlink_into_main()} {sh(link)}")
        self.assertEqual(self._decision(out), "ask")
        r = self._reason(out)
        self.assertNotIn("Sibling-checkout", r)
        self.assertIn(link, r)

    def test_bash_symlink_spellings_all_relax(self):
        link = sh(os.path.join(self.links, "new"))
        for flags in ("-sf", "-fns", "--symbolic", "--sym", "-b -s"):
            cmd = f"ln {flags} {self._symlink_into_main()} {link}"
            with self.subTest(cmd=cmd):
                out = self._bash(cmd)
                self.assertEqual(self._decision(out), "ask")
                self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_bash_cp_into_sibling_still_denies_beside_it(self):
        # The pair the row asks for: a genuine write into the sibling.
        out = self._bash(f"cp root.txt {sh(os.path.join(self.main, 'c.txt'))}")
        self.assertEqual(self._decision(out), "deny")

    def test_bash_hard_link_into_sibling_still_denies(self):
        # Q80's inode argument stands for a hard link.
        link = sh(os.path.join(self.links, "hard"))
        for flags in ("", "-f", "-S -s", "--suffix -s"):
            cmd = f"ln {flags} {self._symlink_into_main()} {link}"
            with self.subTest(cmd=cmd):
                out = self._bash(cmd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_symlink_landing_in_workspace_still_denies(self):
        # No prompt on the link to fall back on, and a `-t` link is never
        # staged, so a later write through it in the same command would pass.
        os.mkdir(os.path.join(self.wt, "sub"))
        for cmd in (f"ln -s {self._symlink_into_main()} ./newlink",
                    f"ln -s -t ./sub {self._symlink_into_main()}",
                    f"ln -s {self._symlink_into_main()}"):
            with self.subTest(cmd=cmd):
                out = self._bash(cmd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_write_through_a_staged_symlink_denies_as_sibling(self):
        # The link does not exist yet when the hook runs, so realpath cannot
        # follow it; staging carries the target's write judgement instead.
        link = sh(os.path.join(self.links, "new"))
        out = self._bash(
            f"ln -s {self._symlink_into_main()} {link} && echo hi > {link}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_write_through_an_unstaged_symlink_still_denies(self):
        # The link lands at DIR/basename(SRC), a path the hook never stages,
        # so a write through it later in the command would be judged as a
        # plain outside path while landing in the sibling (review of #293).
        src = self._symlink_into_main()
        through = sh(os.path.join(self.links, "root.txt"))
        links = sh(self.links)
        for ln in (f"ln -s {src} {links}",
                   f"ln -s {src} {sh(self.links + '/')}",
                   f"ln -s -t {links} {src}",
                   f"ln -s --target-directory={links} {src}"):
            cmd = f"{ln} && echo hi > {through}"
            with self.subTest(cmd=cmd):
                out = self._bash(cmd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_abbreviated_suffix_option_is_a_hard_link(self):
        # GNU reads `--suf -s` as the suffix `-s`, which makes a hard link.
        out = self._bash(f"ln --suf -s {self._symlink_into_main()} "
                         f"{sh(os.path.join(self.links, 'new'))}")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_no_dereference_over_in_workspace_link_denies(self):
        # `-n` replaces the in-workspace entry `./outlink` with a link into
        # the sibling, so the link lands in-workspace whatever it points at.
        os.symlink(self.links, os.path.join(self.wt, "outlink"))
        for flags in ("-sfn", "-sn"):
            cmd = f"ln {flags} {self._symlink_into_main()} ./outlink"
            with self.subTest(cmd=cmd):
                out = self._bash(cmd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    # --- Q326: a relative symlink target resolves from the link's directory --

    def test_bash_relative_symlink_target_resolves_from_the_link(self):
        # From `wt-a/a/b`, `../main/root.txt` is in-workspace; from the link's
        # directory, `wt-a`, it is the sibling's file, and that is the one the
        # write reaches.
        os.makedirs(os.path.join(self.wt, "a", "b"))
        os.mkdir(os.path.join(self.wt, "sub"))
        for cmd, cwd in (
                ("ln -s ../main/root.txt ../../rel && echo hi > ../../rel",
                 os.path.join(self.wt, "a", "b")),
                ("ln -s ../main/root.txt ../../rel",
                 os.path.join(self.wt, "a", "b")),
                ("ln -s -t sub ../../main/root.txt", self.wt)):
            with self.subTest(cmd=cmd):
                out = self._bash(cmd, cwd=cwd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_relative_symlink_target_inside_from_the_link_allows(self):
        # `../x` from `wt-a` is outside every checkout, from `wt-a/sub` it is
        # `wt-a/x`.
        os.mkdir(os.path.join(self.wt, "sub"))
        self.assertEqual(self._decision(self._bash("ln -s ../x ./sub/link")),
                         "allow")

    def test_bash_relative_hard_link_source_stays_cwd_relative(self):
        os.makedirs(os.path.join(self.wt, "a", "b"))
        out = self._bash("ln ../../root.txt ../../hl",
                         cwd=os.path.join(self.wt, "a", "b"))
        self.assertEqual(self._decision(out), "allow")

    def test_bash_relative_symlink_over_a_directory_link_judges_both(self):
        # `-n` replaces `dl` itself, so the target reads from `wt-a`; without
        # it the link lands inside `dl`'s directory. Only the first reaches
        # the sibling.
        deep = os.path.join(self.wt, "sub", "deep")
        os.makedirs(deep)
        os.symlink(deep, os.path.join(self.wt, "dl"))
        out = self._bash("ln -sfn ../main/root.txt dl")
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_bash_relative_symlink_replacing_a_directory_judges_both(self):
        # BSD's `-F` deletes the empty directory `d` and puts the link in its
        # place, so the target reads from `d`'s parent (review of #311).
        os.mkdir(os.path.join(self.wt, "d"))
        os.makedirs(os.path.join(self.wt, "a", "d"))
        for cmd, cwd in (
                ("ln -sF ../main/root.txt d", self.wt),
                ("ln -sF ../main/root.txt d && echo hi > d", self.wt),
                ("ln -sfF ../main/root.txt d && echo hi > d", self.wt),
                ("ln -sF ../../main/root.txt d && echo hi > d",
                 os.path.join(self.wt, "a"))):
            with self.subTest(cmd=cmd):
                out = self._bash(cmd, cwd=cwd)
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))
        # Without `-F` the link lands inside `d`, where `../x` is `wt-a/x`.
        for cmd in ("ln -s ../x d", "ln -s ../x d/"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._decision(self._bash(cmd)), "allow")

    def _ps_deny_as_sibling(self, cmd):
        out = self._run({"tool_name": "PowerShell",
                         "tool_input": {"command": cmd}})
        self.assertEqual(self._decision(out), "deny", cmd)
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_ps_symlink_with_a_later_write_through_it_still_denies(self):
        # PowerShell has no staging, so any other segment could write through
        # the new link while being judged at the link's path.
        link = ps(os.path.join(self.links, "new"))
        target = ps(os.path.join(self.main, "root.txt"))
        self._ps_deny_as_sibling(
            f"New-Item -ItemType SymbolicLink -Path {link} -Target {target}; "
            f"Set-Content -Path {link} -Value hi")

    def test_ps_symlink_named_under_a_directory_still_denies(self):
        target = ps(os.path.join(self.main, "root.txt"))
        self._ps_deny_as_sibling(
            f"New-Item -ItemType SymbolicLink -Path {ps(self.links)} "
            f"-Name new -Target {target}")
        # `-Name` under a path that does not exist yet, so only the `-Name`
        # check stands between it and the relaxation.
        self._ps_deny_as_sibling(
            f"New-Item -ItemType SymbolicLink "
            f"-Path {ps(os.path.join(self.links, 'sub'))} "
            f"-Name new -Target {target}")
        self._ps_deny_as_sibling(
            f"New-Item -ItemType SymbolicLink -Path {ps(self.links)} "
            f"-Target {target}")

    def _ps_new_item(self, item_type, path, target):
        return self._run({"tool_name": "PowerShell", "tool_input": {
            "command": f"New-Item -ItemType {item_type} "
                       f"-Path {ps(path)} -Target {ps(target)}"}})

    def test_ps_symlink_outside_into_sibling_asks_on_the_link(self):
        link = os.path.join(self.links, "new")
        out = self._ps_new_item("SymbolicLink", link,
                                os.path.join(self.main, "root.txt"))
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    def test_ps_symlink_landing_in_workspace_still_denies(self):
        out = self._ps_new_item("SymbolicLink", "newlink",
                                os.path.join(self.main, "root.txt"))
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("Sibling-checkout", self._reason(out))

    def test_ps_hard_link_and_junction_into_sibling_still_deny(self):
        for item_type in ("HardLink", "Junction", "$t"):
            with self.subTest(item_type=item_type):
                out = self._ps_new_item(item_type,
                                        os.path.join(self.links, "new"),
                                        os.path.join(self.main, "root.txt"))
                self.assertEqual(self._decision(out), "deny")
                self.assertIn("Sibling-checkout", self._reason(out))

    # --- Bash: override downgrades to ask -----------------------------------

    def test_bash_override_downgrades_deny_to_ask(self):
        target = os.path.join(self.main, "root.txt")
        out = self._bash(f"cat /dev/null > {sh(target)}",
                         env_extra={"WORKSPACE_GUARD_OVERRIDE": "deliberate sync"})
        self.assertEqual(self._decision(out), "ask")
        r = self._reason(out)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)
        self.assertIn("deliberate sync", r)

    # --- the two ways out get equal standing (Q155) -------------------------

    def test_bash_deny_names_both_routes_and_says_which_is_which(self):
        # Leading with the same-relative-path rewrite is right for an accidental
        # cross-checkout write and wrong for a session that made the second
        # worktree on purpose — there the corrected path names a file it does
        # not want. Which case it is turns on intent the hook cannot read, so
        # both routes are named and neither is promoted.
        r = self._reason(self._bash("cp root.txt %s"
                                    % sh(os.path.join(self.main, "root.txt"))))
        self.assertIn("Which way out is right turns on which tree you meant.", r)
        self.assertIn("For this session's own, write to the in-session path "
                      "above.", r)
        self.assertIn("For a write meant to land in the other checkout, prefix "
                      "the command with WORKSPACE_GUARD_OVERRIDE", r)

    def test_bash_deny_states_the_corrected_path_without_prescribing_it(self):
        # Still named — it is the accidental case's whole repair — but as a
        # fact, so the pair below can present both routes evenly.
        r = self._reason(self._bash("cp root.txt %s"
                                    % sh(os.path.join(self.main, "root.txt"))))
        self.assertIn(os.path.join(self.wt, "root.txt"), r)
        self.assertNotIn("under this session's checkout instead", r)

    def test_edit_deny_pairs_the_routes_with_the_tool_it_has(self):
        # Same pairing, second route swapped for the one an Edit can take.
        r = self._reason(self._edit("Edit", os.path.join(self.main, "root.txt")))
        self.assertIn("For this session's own, write to the in-session path "
                      "above.", r)
        self.assertIn("For a write meant to land in the other checkout, "
                      "re-issue this through the Bash tool", r)

    def test_prompting_variant_does_not_send_the_write_elsewhere(self):
        # The operator has just said the other tree is the one they meant, so
        # steering them back into this one contradicts the override they set.
        r = self._reason(self._bash(
            "cat /dev/null > %s" % sh(os.path.join(self.main, "root.txt")),
            env_extra={"WORKSPACE_GUARD_OVERRIDE": "porting"}))
        self.assertIn("prompting because", r)
        self.assertIn(os.path.join(self.wt, "root.txt"), r)     # still named
        self.assertNotIn("instead", r)

    def test_bypass_reason_promises_no_prompt(self):
        # Q333: Bash and the native-tool frontend, with and without override.
        target = os.path.join(self.main, "root.txt")
        calls = (("bash", lambda **kw: self._run(
                     {"tool_input": {"command": "cp root.txt %s" % sh(target)},
                      "permission_mode": "bypassPermissions"}, **kw)),
                 ("edit", lambda **kw: self._run(
                     {"tool_name": "Edit", "tool_input": {"file_path": target},
                      "permission_mode": "bypassPermissions"}, **kw)))
        for name, call in calls:
            for env in ({"WORKSPACE_GUARD_OVERRIDE": None},
                        {"WORKSPACE_GUARD_OVERRIDE": "porting"}):
                with self.subTest(frontend=name, env=env):
                    out = call(env_extra=env)
                    self.assertEqual(self._decision(out), "deny")
                    r = self._reason(out)
                    assert_no_prompt_promise(self, r)
                    self.assertIn(os.path.join(self.wt, "root.txt"), r)

    # --- Bash: the inline prefix the deny advertises (Q156) -----------------

    def test_bash_inline_override_prefix_downgrades_deny_to_ask(self):
        # The route every deny names. The hook is a child of Claude Code rather
        # than of the shell, so before Q156 this reached `env_override` as an
        # unset variable and denied with the reason byte-identical to the bare
        # command's — the agent applied the repair and was told the same thing.
        target = os.path.join(self.main, "root.txt")
        out = self._bash('WORKSPACE_GUARD_OVERRIDE="deliberate sync" '
                         "cp root.txt %s" % sh(target))
        self.assertEqual(self._decision(out), "ask")
        self.assertIn("deliberate sync", self._reason(out))

    def test_bash_inline_override_prefix_on_a_later_segment(self):
        target = os.path.join(self.main, "root.txt")
        out = self._bash("cd . && WORKSPACE_GUARD_OVERRIDE=porting "
                         "cp root.txt %s" % sh(target))
        self.assertEqual(self._decision(out), "ask")
        self.assertIn("porting", self._reason(out))

    def test_bash_override_name_as_an_argument_disarms_nothing(self):
        # Only a segment's LEADING assignment run counts, so the name in a
        # commit message, an `echo` or a grep pattern is a positional and lifts
        # nothing. This is the property that makes the prefix safe to read.
        target = os.path.join(self.main, "root.txt")
        for cmd in (
                "cp root.txt %s WORKSPACE_GUARD_OVERRIDE=r" % sh(target),
                'echo "WORKSPACE_GUARD_OVERRIDE=r" && cp root.txt %s'
                % sh(target),
                'git commit -m "WORKSPACE_GUARD_OVERRIDE=r" && cp root.txt %s'
                % sh(target)):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._decision(self._bash(cmd)), "deny")

    def test_bash_empty_inline_override_disarms_nothing(self):
        target = os.path.join(self.main, "root.txt")
        out = self._bash("WORKSPACE_GUARD_OVERRIDE= cp root.txt %s" % sh(target))
        self.assertEqual(self._decision(out), "deny")

    def test_bash_deny_names_the_prefix_route(self):
        out = self._bash("cp root.txt %s"
                         % sh(os.path.join(self.main, "root.txt")))
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("prefix the command with WORKSPACE_GUARD_OVERRIDE",
                      self._reason(out))

    # --- Bash: no-op when the session isn't in a worktree -------------------

    def test_bash_main_session_write_into_worktree_is_ask_not_deny(self):
        # Session is the main checkout (not a worktree): sibling detection is a
        # no-op, so a write into a linked worktree gets the generic outside ask.
        target = os.path.join(self.other, "x.txt")
        out = self._bash(f"cat /dev/null > {sh(target)}",
                         proj=self.main, cwd=self.main)
        self.assertEqual(self._decision(out), "ask")
        self.assertNotIn("Sibling-checkout", self._reason(out))

    # --- Edit/Write/MultiEdit/NotebookEdit ----------------------------------

    def test_edit_into_primary_deny(self):
        target = os.path.join(self.main, "cmd", "main.go")
        out = self._edit("Edit", target)
        self.assertEqual(self._decision(out), "deny")
        r = self._reason(out)
        self.assertIn(self.main_branch, r)
        self.assertIn(os.path.join(self.wt, "cmd", "main.go"), r)

    def test_write_into_other_worktree_deny(self):
        out = self._edit("Write", os.path.join(self.other, "new.txt"))
        self.assertEqual(self._decision(out), "deny")
        self.assertIn("feat-b", self._reason(out))

    def test_multiedit_into_primary_deny(self):
        out = self._edit("MultiEdit", os.path.join(self.main, "root.txt"))
        self.assertEqual(self._decision(out), "deny")

    def test_notebook_edit_notebook_path_into_primary_deny(self):
        out = self._run({"tool_name": "NotebookEdit",
                         "tool_input": {"notebook_path":
                                        os.path.join(self.main, "nb.ipynb")}})
        self.assertEqual(self._decision(out), "deny")

    def test_edit_deny_names_a_route_this_tool_can_take(self):
        # An Edit/Write has no command string, so the prefix has nowhere to sit
        # and naming it sends the caller at a route their own tool cannot take
        # (Q156). Point them at the one that works instead.
        r = self._reason(self._edit("Edit", os.path.join(self.main, "root.txt")))
        self.assertIn("re-issue this through the Bash tool prefixed with "
                      "WORKSPACE_GUARD_OVERRIDE", r)
        self.assertNotIn("prefix the command with", r)

    def test_edit_override_downgrades_to_ask(self):
        out = self._edit("Write", os.path.join(self.main, "root.txt"),
                         env_extra={"WORKSPACE_GUARD_OVERRIDE": "porting"})
        self.assertEqual(self._decision(out), "ask")
        self.assertIn("porting", self._reason(out))

    def test_edit_inside_session_workspace_defers(self):
        out = self._edit("Write", os.path.join(self.wt, "in-session.txt"))
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_edit_unrelated_outside_path_asks(self):
        # Outside the repo and not a sibling checkout -> the widened Edit hook
        # treats it as a generic outside write and asks (was defer before the
        # multi-tool widening; the sibling *deny* stays a no-op here).
        out = self._edit("Write", os.path.join(self.base, "stray.txt"))
        self.assertEqual(self._decision(out), "ask")

    def test_edit_main_session_outside_asks(self):
        # Not in a worktree -> the sibling deny is a no-op, but writing into a
        # sibling worktree is still outside proj(main), so the generic outside
        # `ask` applies.
        out = self._edit("Write", os.path.join(self.other, "x.txt"),
                         proj=self.main, cwd=self.main)
        self.assertEqual(self._decision(out), "ask")

    def test_edit_unresolved_expansion_defers(self):
        # A `$`/`~user` path can't be resolved here (native tools don't
        # shell-expand) -> defer to builtin permissions.
        out = self._edit("Write", "$HOME/somewhere/x.txt")
        self.assertIsNone(out, f"expected defer, got {out!r}")


class EntryOperandMaskTests(unittest.TestCase):
    """Which file operands name a directory entry rather than file contents."""

    def _mask(self, cmd):
        toks = shlex.split(cmd)
        mask = guard.entry_operand_mask(toks)
        # The mask is only usable if it lines up with the file list it labels.
        self.assertEqual(len(mask), len(guard.files_in_command(toks) or []),
                         f"mask does not line up with files for {cmd!r}")
        return mask

    def test_rm_marks_every_operand(self):
        self.assertEqual(self._mask("rm a b c"), [True, True, True])

    def test_rm_flags_do_not_shift_the_mask(self):
        self.assertEqual(self._mask("rm -rf -- a b"), [True, True])

    def test_mv_marks_sources_but_not_the_destination(self):
        self.assertEqual(self._mask("mv a b"), [True, False])
        self.assertEqual(self._mask("mv a b destdir"), [True, True, False])

    def test_mv_target_directory_flag_makes_every_positional_a_source(self):
        # `-t DIR` is a file_flag, so DIR leads the file list and there is no
        # positional destination to exclude.
        self.assertEqual(self._mask("mv -t destdir a b"), [False, True, True])
        self.assertEqual(self._mask("mv --target-directory=destdir a b"),
                         [False, True, True])

    def test_content_commands_mark_nothing(self):
        self.assertEqual(self._mask("cat a b"), [False, False])
        self.assertEqual(self._mask("cp a b"), [False, False])
        self.assertEqual(self._mask("tee a"), [False])

    def test_unguarded_command_has_no_mask(self):
        self.assertEqual(guard.entry_operand_mask(["ls", "a"]), [])


class EntryRealpathTests(unittest.TestCase):
    """`realpath` with the final component left alone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.real = os.path.join(self.base, "real")
        os.mkdir(self.real)
        with open(os.path.join(self.real, "f.txt"), "w") as f:
            f.write("x\n")
        os.symlink(os.path.join(self.real, "f.txt"),
                   os.path.join(self.base, "link"))
        os.symlink(os.path.join(self.base, "nope"),
                   os.path.join(self.base, "dangling"))
        os.symlink(self.real, os.path.join(self.base, "dirlink"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_final_symlink_is_not_followed(self):
        p = os.path.join(self.base, "link")
        self.assertEqual(guard.entry_realpath(p), p)
        self.assertEqual(os.path.realpath(p), os.path.join(self.real, "f.txt"))

    def test_dangling_final_symlink_is_not_followed(self):
        p = os.path.join(self.base, "dangling")
        self.assertEqual(guard.entry_realpath(p), p)

    def test_directory_symlink_in_the_middle_still_resolves(self):
        p = os.path.join(self.base, "dirlink", "f.txt")
        self.assertEqual(guard.entry_realpath(p),
                         os.path.join(self.real, "f.txt"))

    def test_plain_path_matches_realpath(self):
        p = os.path.join(self.real, "f.txt")
        self.assertEqual(guard.entry_realpath(p), os.path.realpath(p))

    def test_trailing_slash_dot_and_dotdot_fall_back_to_realpath(self):
        # None of these name an entry within a directory.
        for raw in (os.path.join(self.base, "dirlink") + os.sep,
                    os.path.join(self.base, "dirlink", os.curdir),
                    os.path.join(self.base, "dirlink", os.pardir)):
            self.assertEqual(guard.entry_realpath(raw), os.path.realpath(raw),
                             f"diverged from realpath for {raw!r}")


class ClassifyPkillTests(unittest.TestCase):
    """Operand extraction for `pkill`/`killall` (issue 125)."""

    def test_non_kill_command_returns_none(self):
        self.assertIsNone(guard.classify_pkill(["pgrep", "-f", "make"]))
        self.assertIsNone(guard.classify_pkill(["kill", "1234"]))
        self.assertIsNone(guard.classify_pkill([]))

    def test_pattern_operand(self):
        self.assertEqual(guard.classify_pkill(["pkill", "-f", "make check"]),
                         ("pkill", ["make check"]))

    def test_signal_flag_is_not_a_value_flag(self):
        # `-9`/`-TERM` are signal selectors, not value-taking options: the
        # pattern after them must survive as an operand.
        self.assertEqual(guard.classify_pkill(["pkill", "-9", "-f", "ginkgo"]),
                         ("pkill", ["ginkgo"]))
        self.assertEqual(guard.classify_pkill(["pkill", "-TERM", "ginkgo"]),
                         ("pkill", ["ginkgo"]))

    def test_value_flags_consume_their_value(self):
        self.assertEqual(guard.classify_pkill(["pkill", "-u", "karl", "node"]),
                         ("pkill", ["node"]))
        self.assertEqual(
            guard.classify_pkill(["pkill", "--signal", "TERM", "-f", "node"]),
            ("pkill", ["node"]))

    def test_inline_value_flag_does_not_consume_next_token(self):
        self.assertEqual(
            guard.classify_pkill(["pkill", "--signal=TERM", "-f", "node"]),
            ("pkill", ["node"]))

    def test_selector_only_invocation_has_no_operands(self):
        # Nothing ties `pkill -u karl` or `pkill -P 1234` to this workspace, so
        # the caller must still deny — an empty list, not None.
        self.assertEqual(guard.classify_pkill(["pkill", "-u", "karl"]),
                         ("pkill", []))
        self.assertEqual(guard.classify_pkill(["pkill", "-P", "1234"]),
                         ("pkill", []))

    def test_end_of_options(self):
        self.assertEqual(guard.classify_pkill(["pkill", "-f", "--", "-weird"]),
                         ("pkill", ["-weird"]))

    def test_clustered_boolean_flags_fall_through(self):
        self.assertEqual(guard.classify_pkill(["pkill", "-fx", "ginkgo"]),
                         ("pkill", ["ginkgo"]))

    def test_killall_and_absolute_command_path(self):
        self.assertEqual(guard.classify_pkill(["killall", "-u", "karl", "node"]),
                         ("killall", ["node"]))
        self.assertEqual(guard.classify_pkill(["/usr/bin/pkill", "-f", "x"]),
                         ("pkill", ["x"]))


class ClassifyTaskkillTests(unittest.TestCase):
    """Selection classification for Windows' `taskkill` (Q58)."""

    def classify(self, text):
        return guard.classify_taskkill(shlex.split(text))

    def test_non_kill_command_returns_none(self):
        self.assertIsNone(self.classify("tasklist /IM node.exe"))
        self.assertIsNone(self.classify("kill 1234"))
        self.assertIsNone(guard.classify_taskkill([]))

    def test_command_word_is_normalized_like_windows_resolves_it(self):
        for head in ("taskkill", "TASKKILL", "taskkill.exe", "TaskKill.EXE",
                     "/c/Windows/System32/taskkill.exe"):
            self.assertEqual(self.classify("%s /IM node.exe" % head),
                             ("other", [2]), head)

    def test_every_flag_prefix_binds(self):
        # `/IM` is the documented form, `-IM` is accepted too, and `//IM` is what
        # Git Bash's MSYS path mangling requires.
        for flag in ("/IM", "//IM", "-IM", "/im", "-Im"):
            self.assertEqual(self.classify("taskkill %s node.exe" % flag),
                             ("other", [2]), flag)

    def test_image_name_and_filter_are_selection(self):
        self.assertEqual(self.classify('taskkill /FI "IMAGENAME eq node.exe"'),
                         ("other", [2]))
        self.assertEqual(
            self.classify('taskkill /IM node.exe /FI "STATUS eq RUNNING"'),
            ("other", [2, 4]))

    def test_literal_pid_needs_no_anchor(self):
        for text in ("taskkill /PID 1234", "taskkill /F /T /PID 1234",
                     "taskkill //PID 1234"):
            self.assertEqual(self.classify(text), ("pid", []), text)

    def test_expandable_pid_is_not_a_pid(self):
        # The `Stop-Process -Id $p.Id` case: host-wide, and the hook cannot tell
        # it from a pid the agent looked up.
        self.assertEqual(self.classify("taskkill /PID $p"), ("other", [2]))

    def test_mixed_pid_and_image_reads_as_selection(self):
        self.assertEqual(self.classify("taskkill /PID 1234 /IM node.exe"),
                         ("other", [4]))

    def test_switches_are_not_selection(self):
        self.assertEqual(self.classify("taskkill /F /T"), ("other", []))

    def test_remote_flags_consume_their_value(self):
        # Without `consume` handling, `box` lands in the operand stream and drags
        # a by-pid kill into a deny.
        self.assertEqual(
            self.classify("taskkill /S box /U karl /P pw /PID 1234"),
            ("pid", []))

    def test_no_selector_at_all_is_denied_selection(self):
        self.assertEqual(self.classify("taskkill"), ("other", []))

    def test_help_invocation_kills_nothing(self):
        self.assertIsNone(self.classify("taskkill /?"))

    def test_bare_operand_is_selection_the_hook_cannot_vouch_for(self):
        # `taskkill node.exe` is a syntax error to Windows — nothing here is
        # positional — but reading it as selection keeps the deny direction.
        self.assertEqual(self.classify("taskkill node.exe"), ("other", [1]))


class WorkspaceAnchorTests(unittest.TestCase):
    """The path fragment that pins a kill pattern to this workspace (issue 125)."""

    def _anchored(self, proj, pattern):
        return guard.workspace_anchor_re(proj).search(pattern) is not None

    def test_component_with_separator_anchors(self):
        for pattern in ("repo/bin/server", "/ws/repo/bin", "bin/repo",
                        "x\\repo\\bin"):
            self.assertTrue(self._anchored("/ws/repo", pattern), pattern)

    def test_bare_word_does_not_anchor(self):
        # A pattern is a substring match against a command line, not a path;
        # without a separator there is nothing making it a path anchor.
        self.assertFalse(self._anchored("/ws/repo", "repo"))

    def test_partial_component_does_not_anchor(self):
        # The whole point: a sibling worktree whose name merely contains the
        # root's name must not read as this workspace.
        for pattern in ("repo-branch1/bin", "x/repo-branch1/bin",
                        "/ws/myrepo/bin", "repo.old/bin", "/ws/repo_2/bin"):
            self.assertFalse(self._anchored("/ws/repo", pattern), pattern)

    def test_trailing_separator_on_root_is_ignored(self):
        self.assertTrue(self._anchored("/ws/repo/", "repo/bin"))

    def test_filesystem_root_has_no_anchor(self):
        self.assertIsNone(guard.workspace_anchor_re(os.sep))


class KillOperandAnchorTests(unittest.TestCase):
    """Expansion handling in the anchor check (issue 125)."""

    def setUp(self):
        self.anchor = guard.workspace_anchor_re("/ws/repo")

    def _ok(self, tok, cwd="/ws/repo", unknown=False):
        return guard.kill_operand_anchored(tok, self.anchor, cwd, unknown)

    def test_literal_path_anchors(self):
        self.assertTrue(self._ok("/ws/repo/bin/server"))

    def test_unresolved_expansion_never_anchors(self):
        # `$HOME/repo/bin` contains the literal text `/repo/`, but bash decides
        # at runtime where it lands, so the text proves nothing.
        self.assertFalse(self._ok("$HOME/repo/bin"))
        self.assertFalse(self._ok("~someuser/repo/bin"))

    def test_trailing_dollar_is_a_regex_anchor_not_an_expansion(self):
        self.assertTrue(self._ok("repo/bin$"))

    def test_pwd_substitution_prefix_resolves(self):
        self.assertTrue(self._ok("$(pwd)/bin/server"))

    def test_pwd_substitution_needs_a_tracked_cwd(self):
        self.assertFalse(self._ok("$(pwd)/bin/server", unknown=True))

    def test_no_anchor_available_denies_everything(self):
        self.assertFalse(
            guard.kill_operand_anchored("/ws/repo/bin", None, "/ws/repo", False))


class UnanchoredKillEndToEndTests(unittest.TestCase):
    """Decisions for `pkill`/`killall` end-to-end (issue 125).

    The workspace is a directory with a distinctive name so an anchored pattern
    is unambiguous, and `wt-b` stands in for a sibling worktree. No process is
    ever signalled: the hook reads the command as a JSON string and the test
    never invokes bash on it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "wt-a")
        os.mkdir(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def _out(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _decision(self, cmd, expected, **kw):
        out = self._out(cmd, **kw)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_bare_program_pattern_denies(self):
        for cmd in ('pkill -f ginkgo', 'pkill -f "make check"',
                    'pkill -9 -f "usr/bin/make check"', 'killall node'):
            self._decision(cmd, "deny")

    def test_sibling_worktree_name_denies(self):
        # The motivating case: a pattern naming a *different* worktree.
        self._decision('pkill -f "wt-b/.build/ginkgo"', "deny")

    def test_anchored_pattern_defers(self):
        # Defer, not allow: an anchored kill is out of this hook's scope, and an
        # `allow` would short-circuit the user's own permission settings on a
        # destructive command.
        self._decision('pkill -f "wt-a/.build/ginkgo"', "defer")
        self._decision('pkill -f %s' % sh(os.path.join(
            self.workspace, "bin", "server")), "defer")

    def test_selector_without_pattern_denies(self):
        r = self._decision('pkill -u karl', "deny")
        self.assertIn("no pattern at all", r)

    def test_kill_by_pid_is_untouched(self):
        # Killing by pid is the rewrite the deny message recommends.
        self._decision('kill 1234', "defer")
        self._decision('pgrep -fl ginkgo', "defer")

    def test_reason_names_the_pattern_and_both_rewrites(self):
        r = self._decision('pkill -f ginkgo', "deny")
        self.assertIn("ginkgo", r)
        self.assertIn("pgrep -fl", r)
        self.assertIn(self.workspace, r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_inline_override_prefix_downgrades_to_ask(self):
        # `ctx.override` is resolved once for the whole invocation, so reading
        # the prefix reaches every cross-workspace deny, not just the sibling
        # one it was filed against (Q156).
        r = self._decision(
            'WORKSPACE_GUARD_OVERRIDE="stuck harness" pkill -f ginkgo', "ask")
        self.assertIn("stuck harness", r)

    def test_a_quoted_override_name_before_a_dollar_paren_disarms_nothing(self):
        # bash 5.3.15 runs each quoted word as a command, exit 127, so only the
        # control assigns (Q175).
        r = self._decision(
            'WORKSPACE_GUARD_OVERRIDE=$(echo why) pkill -f ginkgo', "ask")
        self.assertIn("WORKSPACE_GUARD_OVERRIDE is set", r)
        for name in ("'WORKSPACE_GUARD_OVERRIDE='", "'WORKSPACE_GUARD_OVERRIDE'=",
                     '"WORKSPACE_GUARD_OVERRIDE"=', 'WORKSPACE_GUARD_OVERRIDE\\='):
            with self.subTest(name=name):
                self._decision(name + '$(echo why) pkill -f ginkgo', "deny")

    def test_override_name_in_the_pattern_disarms_nothing(self):
        self._decision('pkill -f WORKSPACE_GUARD_OVERRIDE=r', "deny")

    def test_deny_names_the_prefix_route(self):
        r = self._decision('pkill -f ginkgo', "deny")
        self.assertIn("prefix the command with WORKSPACE_GUARD_OVERRIDE", r)

    def test_override_downgrades_to_ask(self):
        out = self._out('pkill -f ginkgo',
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("stuck harness",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_propagated_literal_variable_is_checked(self):
        self._decision('P=ginkgo; pkill -f $P', "deny")

    def test_kill_inside_command_substitution_is_caught(self):
        self._decision('echo "$(pkill -f ginkgo)"', "deny")

    def test_unanchored_kill_beats_a_clean_guarded_command(self):
        # A clean `cat` would emit `allow` for the whole string; the kill's deny
        # must win rather than being laundered into a blanket allow.
        self._decision('cat ./in.txt && pkill -f ginkgo', "deny")

    def test_bypass_mode_still_denies(self):
        self._decision('pkill -f ginkgo', "deny",
                       permission_mode="bypassPermissions")

    def test_bypass_reason_promises_no_prompt(self):
        # Q333: with or without the override, bypass denies, so the reason
        # names no prompt as a way through.
        for env in ({"WORKSPACE_GUARD_OVERRIDE": None},
                    {"WORKSPACE_GUARD_OVERRIDE": "stuck harness"}):
            with self.subTest(env=env):
                assert_no_prompt_promise(self, self._decision(
                    'pkill -f node', "deny",
                    permission_mode="bypassPermissions", env_extra=env))


class TaskkillEndToEndTests(unittest.TestCase):
    """Decisions for `taskkill` through the Bash frontend (Q58).

    Git Bash is where a bash-tool session reaches Windows' own kill. No process
    is ever signalled: the hook reads the command as a JSON string and the test
    never invokes a shell on it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "wt-a")
        os.mkdir(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def _out(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _decision(self, cmd, expected, **kw):
        out = self._out(cmd, **kw)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_image_name_denies(self):
        # `taskkill /IM node.exe` is `killall node` — every checkout's node.
        for cmd in ("taskkill //IM node.exe", "taskkill /IM node.exe",
                    "taskkill -IM node.exe", "taskkill /F /T //IM node.exe",
                    "TASKKILL.EXE //IM node.exe"):
            self._decision(cmd, "deny")

    def test_filter_denies(self):
        self._decision('taskkill //FI "IMAGENAME eq node.exe"', "deny")

    def test_no_selector_denies(self):
        r = self._decision("taskkill", "deny")
        self.assertIn("no pattern at all", r)

    def test_kill_by_literal_pid_is_untouched(self):
        for cmd in ("taskkill //PID 1234", "taskkill /F //PID 1234",
                    "taskkill //S box //U karl //PID 1234", "taskkill /?"):
            self._decision(cmd, "defer")

    def test_expandable_pid_denies(self):
        self._decision("taskkill //PID $p", "deny")

    def test_anchored_filter_defers(self):
        # Defer, not allow: an anchored kill is out of this hook's scope, and an
        # `allow` would short-circuit the user's own permission settings.
        self._decision('taskkill //FI %s' % sh(
            'WINDOWTITLE eq %s' % os.path.join(self.workspace, '*')), "defer")

    def test_sibling_worktree_filter_denies(self):
        self._decision('taskkill //FI %s' % sh(
            'WINDOWTITLE eq %s' % os.path.join(self.base, 'wt-b', '*')), "deny")

    def test_reason_names_the_taskkill_rewrites(self):
        r = self._decision("taskkill //IM node.exe", "deny")
        self.assertIn("node.exe", r)
        self.assertIn("taskkill /PID", r)
        self.assertIn("tasklist", r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)
        self.assertNotIn("pgrep", r)          # the pkill rewrite, wrong command

    def test_clean_read_never_launders_a_taskkill(self):
        # `allow` speaks for the whole string, so a clean `cat` must not carry
        # even the by-pid form past the user's own permission settings.
        self._decision("cat ./in.txt && taskkill //IM node.exe", "deny")
        self._decision("cat ./in.txt && taskkill //PID 1234", "defer")

    def test_kill_inside_command_substitution_is_caught(self):
        self._decision('echo "$(taskkill //IM node.exe)"', "deny")

    def test_override_downgrades_to_ask(self):
        out = self._out("taskkill //IM node.exe",
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("stuck harness",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_bypass_mode_still_denies(self):
        self._decision("taskkill //IM node.exe", "deny",
                       permission_mode="bypassPermissions")


class SignalCommandTests(unittest.TestCase):
    """Which groups signal a process, and which of those could be pattern-fed."""

    def test_pattern_kill_commands_are_never_launderable(self):
        # pkill/killall carry their own anchor rule; folding them in would let an
        # unrelated unanchored pattern deny a correctly anchored one.
        self.assertEqual(guard.signal_command(["pkill", "-f", "x"]),
                         ("pkill", False))
        self.assertEqual(guard.signal_command(["killall", "node"]),
                         ("killall", False))

    def test_literal_pid_operands_are_not_launderable(self):
        for toks in (["kill", "1234"], ["kill", "-9", "1234", "5678"],
                     ["kill", "-0", "4321"], ["kill", "%1"], ["kill", "%+"],
                     ["kill", "-l"]):
            self.assertEqual(guard.signal_command(toks), ("kill", False), toks)

    def test_non_literal_operands_are_launderable(self):
        for toks in (["kill", "$p"], ["kill", "$("], ["kill", "-9", "$pids"]):
            self.assertEqual(guard.signal_command(toks), ("kill", True), toks)

    def test_xargs_running_a_signal_is_launderable(self):
        for toks in (["xargs", "-r", "kill"], ["xargs", "kill", "-9"],
                     ["xargs", "-I{}", "kill", "{}"],
                     ["xargs", "-r", "/bin/kill"]):
            self.assertEqual(guard.signal_command(toks), ("kill", True), toks)

    def test_a_signal_zero_probe_is_not_launderable(self):
        # `kill -0` sends no signal, so its pid source doesn't matter (Q62).
        for toks in (["kill", "-0", "$p"], ["kill", "-s", "0", "$(pgrep -f x)"],
                     ["kill", "-n", "0", "$pids"], ["kill", "-0", "--", "$p"],
                     ["xargs", "kill", "-0"], ["xargs", "-r", "kill", "-s", "0"]):
            self.assertEqual(guard.signal_command(toks), ("kill", False), toks)

    def test_a_second_signal_selector_forfeits_the_exemption(self):
        # `kill -0 -s 9` really does SIGKILL; `xargs -0` is xargs' own NUL flag.
        for toks in (["kill", "-0", "-s", "9", "$p"],
                     ["kill", "-9", "-s", "0", "$p"],
                     ["kill", "-0", "-9", "$p"],
                     ["kill", "-s0", "$p"],
                     ["xargs", "-0", "kill"]):
            self.assertEqual(guard.signal_command(toks), ("kill", True), toks)

    def test_non_signal_commands_return_none(self):
        for toks in (["pgrep", "-f", "x"], ["xargs", "wc", "-l"],
                     ["grep", "kill", "f.txt"], ["ps", "aux"], []):
            self.assertIsNone(guard.signal_command(toks), toks)

    def test_absolute_command_path(self):
        self.assertEqual(guard.signal_command(["/bin/kill", "1234"]),
                         ("kill", False))


class ShellCGroupTests(unittest.TestCase):
    """Which groups carry a shell `-c` body the hook cannot read (Q60)."""

    def test_the_shell_spellings(self):
        for toks in (["sh", "-c", "kill 1"], ["bash", "-c", "x"],
                     ["zsh", "-c", "x"], ["dash", "-c", "x"],
                     ["ksh", "-c", "x"], ["/bin/sh", "-c", "x"],
                     ["bash", "-lc", "x"], ["bash", "-euc", "x"]):
            self.assertTrue(guard.shell_c_group(toks), toks)

    def test_the_shell_is_usually_not_the_command_word(self):
        # The wrappers that actually appear in real command strings.
        for toks in (["timeout", "5", "bash", "-c", "x"],
                     ["xargs", "-I{}", "sh", "-c", "kill {}"],
                     ["find", ".", "-exec", "sh", "-c", "cat {}", ";"],
                     ["env", "FOO=1", "sh", "-c", "x"]):
            self.assertTrue(guard.shell_c_group(toks), toks)

    def test_a_long_option_is_not_the_c_flag(self):
        # `--version` and `--config=…` both contain a `c`; neither is `-c`.
        for toks in (["bash", "--version"], ["sh", "--help"],
                     ["bash", "--config=x"], ["bash", "script.sh"],
                     ["bash"]):
            self.assertFalse(guard.shell_c_group(toks), toks)

    def test_a_c_flag_on_a_non_shell_does_not_fire(self):
        for toks in (["grep", "-c", "foo", "f.txt"], ["sort", "-c", "f.txt"],
                     ["ps", "aux"], []):
            self.assertFalse(guard.shell_c_group(toks), toks)


class ShellCBodyExtractionTests(unittest.TestCase):
    """Which bodies come back for re-analysis, and which are left alone (Q61)."""

    def test_the_body_is_the_token_after_the_shells_own_c_flag(self):
        for toks in (["sh", "-c", "cat f"], ["bash", "-lc", "cat f"],
                     ["bash", "-euc", "cat f"], ["/bin/sh", "-c", "cat f"],
                     ["bash", "--norc", "-c", "cat f"],
                     ["sh", "-c", "cat f", "arg0", "arg1"]):
            self.assertEqual(guard.shell_c_bodies(toks), ["cat f"], toks)

    def test_local_wrappers_pass_the_body_through(self):
        for toks in (["timeout", "5", "bash", "-c", "cat f"],
                     ["xargs", "-I{}", "sh", "-c", "cat f"],
                     ["find", ".", "-exec", "sh", "-c", "cat f", ";"],
                     ["env", "FOO=1", "sh", "-c", "cat f"],
                     ["/usr/bin/time", "-p", "sh", "-c", "cat f"],
                     ["nohup", "sh", "-c", "cat f"]):
            self.assertEqual(guard.shell_c_bodies(toks), ["cat f"], toks)

    def test_a_body_that_does_not_run_on_this_host_is_left_alone(self):
        # The paths in these bodies belong to another filesystem. Naming the
        # local wrappers rather than the remote ones is what makes an unlisted
        # runtime (`sudo`, a container tool nobody has heard of) safe by
        # omission — it reads as remote and the body stays unanalyzed.
        for toks in (["docker", "exec", "c", "sh", "-c", "cat f"],
                     ["kubectl", "exec", "p", "--", "sh", "-c", "cat f"],
                     ["podman", "exec", "c", "sh", "-c", "cat f"],
                     ["ssh", "host", "sh", "-c", "cat f"],
                     ["sudo", "sh", "-c", "cat f"]):
            self.assertEqual(guard.shell_c_bodies(toks), [], toks)

    def test_the_c_must_be_an_option_of_the_shell_itself(self):
        # `shell_c_group` scans every token and over-reports on purpose; picking
        # a body cannot afford that. `^FAIL` is a grep pattern, not a command,
        # and feeding it to the tokenizer invents offenders out of text.
        for toks in (["bash", "run.sh", "|", "grep", "-c", "^FAIL"],
                     ["sh", "foo.sh", "-c", "cat f"],
                     ["bash", "--version"], ["bash", "--config=x"],
                     ["bash"], []):
            self.assertEqual(guard.shell_c_bodies(toks), [], toks)

    def test_a_c_flag_with_no_body_after_it(self):
        self.assertEqual(guard.shell_c_bodies(["sh", "-c"]), [])


class PidSourcePatternTests(unittest.TestCase):
    """Pattern extraction from the commands that produce a pid list."""

    def test_pgrep_reuses_the_pkill_flag_table(self):
        self.assertEqual(guard.pgrep_operands(["pgrep", "-f", "make check"]),
                         ["make check"])
        self.assertEqual(guard.pgrep_operands(["pgrep", "-u", "karl", "node"]),
                         ["node"])
        self.assertEqual(guard.pgrep_operands(["pgrep", "-fl", "ginkgo"]),
                         ["ginkgo"])

    def test_pgrep_only(self):
        self.assertIsNone(guard.pgrep_operands(["pkill", "-f", "x"]))
        self.assertIsNone(guard.pgrep_operands([]))

    def test_grep_positional_pattern(self):
        self.assertEqual(guard.grep_pattern_operands(["grep", "ginkgo"]),
                         ["ginkgo"])
        self.assertEqual(
            guard.grep_pattern_operands(["egrep", "-i", "ginkgo"]), ["ginkgo"])

    def test_grep_e_values_are_collected(self):
        self.assertEqual(
            guard.grep_pattern_operands(["grep", "-e", "a", "-e", "b"]),
            ["a", "b"])
        self.assertEqual(guard.grep_pattern_operands(["grep", "--regexp=a"]),
                         ["a"])

    def test_a_file_operand_is_never_read_as_a_pattern(self):
        # The unsafe direction: a file whose path carries the root's name would
        # otherwise anchor a pipeline it has nothing to do with.
        self.assertEqual(
            guard.grep_pattern_operands(["grep", "-e", "x", "wt-a/list.txt"]),
            ["x"])
        self.assertEqual(
            guard.grep_pattern_operands(
                ["grep", "-f", "pats.txt", "wt-a/list.txt"]),
            [guard.UNREADABLE_PATTERN])

    def test_flag_values_are_not_patterns(self):
        self.assertEqual(
            guard.grep_pattern_operands(["grep", "-m", "1", "ginkgo"]),
            ["ginkgo"])
        self.assertEqual(
            guard.grep_pattern_operands(["grep", "--include", "*.py", "gink"]),
            ["gink"])

    def test_inverting_grep_contributes_no_anchorable_pattern(self):
        # `-v` excludes rather than selects, so its pattern is not what the kill
        # receives; counting it would let an exclusion anchor the pipeline.
        for toks in (["grep", "-v", "wt-a/skip"], ["grep", "-iv", "wt-a/skip"],
                     ["grep", "--invert-match", "wt-a/skip"],
                     ["grep", "--invert", "wt-a/skip"]):
            self.assertEqual(guard.grep_pattern_operands(toks),
                             [guard.UNREADABLE_PATTERN], toks)

    def test_non_grep_commands_return_none(self):
        for toks in (["awk", "{print $1}"], ["ps", "aux"], ["cat", "f"]):
            self.assertIsNone(guard.grep_pattern_operands(toks), toks)


class PatternFedKillEndToEndTests(unittest.TestCase):
    """A kill that derives its pids from a pattern gets the pattern's verdict.

    The five laundering shapes measured against the hook at 13bb4d1, plus the
    safe forms that must stay untouched. No process is ever signalled: the hook
    reads the command as a JSON string and the test never invokes bash on it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "wt-a")
        os.mkdir(self.workspace)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _out(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _decision(self, cmd, expected, **kw):
        out = self._out(cmd, **kw)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_the_five_measured_laundering_shapes_deny(self):
        for cmd in (
                'pkill -f ginkgo',
                'kill $(pgrep -f ginkgo)',
                'pgrep -f ginkgo | xargs -r kill',
                "ps -eo pid,command | grep ginkgo | grep -v grep "
                "| awk '{print $1}' | xargs -r kill",
                'for p in $(pgrep -f ginkgo); do kill $p; done'):
            self._decision(cmd, "deny")

    def test_the_clean_guarded_pipeline_no_longer_allows(self):
        # The worst case: `grep` and `awk` are clean guarded commands, so the
        # whole string used to come back `allow` — the guard green-lit the
        # laundered kill rather than merely missing it.
        r = self._decision(
            "ps -eo pid,command | grep ginkgo | grep -v grep "
            "| awk '{print $1}' | xargs -r kill", "deny")
        self.assertIn("ginkgo", r)
        self.assertIn("pgrep -fl", r)

    def test_a_clean_guarded_command_never_speaks_for_a_kill(self):
        # Part 1 on its own: no pattern source, so no deny — but `allow` would
        # short-circuit the user's permission settings for the kill too.
        for cmd in ('cat ./in.txt && kill 1234',
                    'grep foo ./in.txt; kill $pid',
                    'cat ./in.txt && pkill -f "wt-a/.build/ginkgo"'):
            self._decision(cmd, "defer")

    def test_safe_kill_forms_stay_untouched(self):
        for cmd in ('kill 1234', 'kill -9 1234 5678', 'kill -0 1234',
                    'kill %1', 'kill $pid', 'sleep 5 & pid=$!; kill $pid'):
            self._decision(cmd, "defer")

    def test_a_literal_pid_kill_is_not_laundering(self):
        # The proof the literal-pid rule buys: inspecting by pattern and then
        # killing a pid you already know is the rewrite the deny recommends.
        self._decision('pgrep -f ginkgo; kill 1234', "defer")
        self._decision('ps aux | grep ginkgo; kill 1234', "defer")

    def test_a_signal_zero_probe_is_not_laundering(self):
        # A liveness wait sends no signal, so an unanchored pid source in it is
        # not a kill this workspace has to answer for (Q62).
        for cmd in ('kill -0 $(pgrep -f ginkgo)',
                    'while kill -0 $(pgrep -f ginkgo); do sleep 1; done',
                    'pgrep -f ginkgo | xargs kill -0',
                    'kill -s 0 $(pgrep -f ginkgo)',
                    "ps -eo pid,command | grep ginkgo | awk '{print $1}' "
                    "| xargs kill -0"):
            self._decision(cmd, "defer")

    def test_a_signal_zero_probe_that_also_kills_still_denies(self):
        # `-s 9` overrides the earlier `-0`, and `xargs -0` is xargs' own flag.
        for cmd in ('kill -0 -s 9 $(pgrep -f ginkgo)',
                    'pgrep -f ginkgo | xargs -0 kill'):
            self.assertIn("ginkgo", self._decision(cmd, "deny"))

    def test_anchored_patterns_defer(self):
        for cmd in ('kill $(pgrep -f "wt-a/bin/server")',
                    'pgrep -f "wt-a/bin/server" | xargs -r kill',
                    "ps -eo pid,command | grep 'wt-a/bin/server' "
                    "| grep -v grep | awk '{print $1}' | xargs -r kill"):
            self._decision(cmd, "defer")

    def test_an_exclusion_cannot_anchor_the_pipeline(self):
        # `grep -v wt-a/skip` names this workspace but *removes* those pids, so
        # what the kill receives is every OTHER checkout's ginkgo.
        self._decision("ps aux | grep ginkgo | grep -v 'wt-a/skip' "
                       "| xargs kill", "deny")
        self._decision("ps aux | grep -v foo | xargs kill", "deny")

    def test_an_unreadable_pattern_cannot_clear_the_pipeline(self):
        # `grep -f` takes its patterns from a file the hook can't read; that is
        # the case it cannot clear, not evidence there is no pid source.
        r = self._decision("ps aux | grep -f ./in.txt | awk '{print $1}' "
                           "| xargs kill", "deny")
        self.assertIn(guard.UNREADABLE_PATTERN, r)

    def test_grep_not_fed_by_ps_is_not_a_pid_source(self):
        self._decision('grep ginkgo ./in.txt; kill $pid', "defer")
        self._decision('cat ./in.txt | grep ginkgo | xargs kill', "defer")

    def test_a_ps_pipeline_with_no_kill_still_allows(self):
        for cmd in ('ps -eo pid,command | grep ginkgo',
                    "ps aux | grep ginkgo | awk '{print $1}'"):
            self._decision(cmd, "allow")

    def test_source_and_kill_on_opposite_sides_of_a_substitution(self):
        # Quoting hides the body from the outer tokenizer, so neither half is an
        # offender on its own — the facts have to cross the recursion.
        self._decision('kill "$(pgrep -f ginkgo)"', "deny")

    def test_reason_reuses_the_kill_category(self):
        r = self._decision('pgrep -f ginkgo | xargs -r kill', "deny")
        self.assertIn("Unanchored process kill", r)
        self.assertIn("ginkgo", r)
        self.assertIn(self.workspace, r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_override_downgrades_to_ask(self):
        out = self._out('pgrep -f ginkgo | xargs -r kill',
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("stuck harness",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_bypass_mode_still_denies(self):
        self._decision('pgrep -f ginkgo | xargs -r kill', "deny",
                       permission_mode="bypassPermissions")


class PsPidSourceEndToEndTests(unittest.TestCase):
    """`ps` is the pid source, so the filter reading it need not be a grep (Q60).

    No process is ever signalled: the hook reads the command as a JSON string
    and the test never invokes bash on it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "wt-a")
        os.mkdir(self.workspace)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _out(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _decision(self, cmd, expected, **kw):
        out = self._out(cmd, **kw)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_a_filter_that_is_not_grep_no_longer_escapes(self):
        # Each measured at d076eb4 as a defer. All kill the same processes as the
        # already-denied `pkill -f ginkgo`.
        for cmd in ("ps -eo pid,command | awk '/ginkgo/ {print $1}' "
                    "| xargs -r kill",
                    "ps aux | awk '/ginkgo/ {print $2}' | xargs kill -9",
                    "ps -eo pid,command | sed -n '/ginkgo/s/^ *\\([0-9]*\\).*"
                    "/\\1/p' | xargs kill",
                    "ps -eo pid,command | cut -d' ' -f1 | xargs kill",
                    "ps -eo pid,command | head -5 | awk '{print $1}' "
                    "| xargs kill"):
            self._decision(cmd, "deny")

    def test_a_pipeline_with_no_filter_at_all_is_caught(self):
        # The shape the grep-as-source framing could never see: nothing to read.
        self._decision('ps -eo pid= | xargs kill', "deny")
        self._decision('ps -eo pid= | xargs -r kill -9', "deny")

    def test_an_anchored_grep_still_clears_the_pipeline(self):
        # The ps stand-in never anchors, but the unchanged any-pattern-anchors
        # rule means a readable grep pattern in the same pipeline still does.
        for cmd in ("ps -eo pid,command | grep 'wt-a/bin/server' "
                    "| awk '{print $1}' | xargs -r kill",
                    "ps aux | grep wt-a/api | cut -d' ' -f1 | xargs kill"):
            self._decision(cmd, "defer")

    def test_an_anchored_awk_program_still_denies(self):
        # The documented cost. The hook cannot read an awk program, and reading
        # one would be unsafe rather than imprecise: an inverting program
        # (`!/wt-a/`) would read as anchored while killing every other checkout.
        self._decision("ps -eo pid,command | awk '/wt-a\\/ginkgo/ {print $1}' "
                       "| xargs -r kill", "deny")

    def test_the_background_child_idiom_is_untouched(self):
        # `ps -p $pid` CONSUMES a pid the shell already knows; it is in its own
        # group, so no pids flow to the kill. Two real corpus commands have this
        # shape — without the same-pipeline rule the guard would deny them.
        for cmd in ('./run.sh & pid=$!; sleep 2; kill -TERM $pid; '
                    'ps -p $pid >/dev/null && echo alive',
                    'make check & p=$!; kill $p; ps -p $p',
                    'ps aux > ./procs.txt; kill $p',
                    'ps aux; kill $p'):
            self._decision(cmd, "defer")

    def test_a_ps_pipeline_with_no_kill_is_unaffected(self):
        # No launderable kill, so the ps contributes nothing and each pipeline
        # keeps the verdict its own commands earn: `awk` and `cut` are guarded
        # and name nothing outside the root, `tr` isn't guarded at all.
        self._decision("ps aux | awk '{print $1}'", "allow")
        self._decision("ps -eo pid,command | cut -d' ' -f1", "allow")
        self._decision("ps -eo pid,command | tr -d ' '", "defer")

    def test_awk_outside_a_ps_pipeline_is_not_a_pid_source(self):
        self._decision("awk '/ginkgo/ {print $1}' ./in.txt", "allow")
        self._decision("cat ./in.txt | awk '{print $1}' | xargs kill", "defer")

    def test_the_substitution_boundary(self):
        # A body's output is consumed by the enclosing command by definition, so
        # a `ps` anywhere in one reaches an outer launderable kill.
        self._decision('kill $(ps -eo pid= | head -1)', "deny")
        self._decision('kill "$(ps aux | awk \'/ginkgo/ {print $1}\')"', "deny")
        self._decision("kill $(ps -eo pid,command | grep wt-a/api "
                       "| awk '{print $1}')", "defer")

    def test_a_literal_pid_kill_is_not_laundering(self):
        self._decision("ps -eo pid,command | awk '{print $1}'; kill 1234",
                       "defer")

    def test_reason_names_the_unreadable_source(self):
        r = self._decision("ps -eo pid= | xargs kill", "deny")
        self.assertIn("Unanchored process kill", r)
        self.assertIn(guard.UNREADABLE_PATTERN, r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)

    def test_override_downgrades_to_ask(self):
        out = self._out("ps -eo pid= | xargs kill",
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_bypass_mode_still_denies(self):
        self._decision("ps -eo pid= | xargs kill", "deny",
                       permission_mode="bypassPermissions")


class ShellCSuppressesAllowTests(unittest.TestCase):
    """A shell `-c` body never earns the string an `allow` (Q60).

    Measured at d076eb4: `cat in.txt; sh -c 'cat /q60-fake-target'` came back
    `allow`, green-lighting an unreadable outside read. Q61 went on to analyze
    the bodies the hook can read, but the suppression is what covers the ones it
    can't — so every body here is clean or unreadable, and the assertion is that
    none of them reaches `allow`. Targets are synthetic (repo rule); nothing here
    is ever executed.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_a_clean_guarded_command_no_longer_speaks_for_a_body(self):
        # A body with nothing to flag still costs the string its `allow`: the
        # body's own `guarded` is discarded, so reading a workspace file inside
        # one buys nothing.
        for cmd in ("cat in.txt; sh -c 'cat in.txt'",
                    "grep foo in.txt && sh -c 'kill 1234'",
                    "cat in.txt | xargs -I{} sh -c 'kill {}'",
                    "cat in.txt; timeout 5 bash -c 'kill 1'",
                    "cat in.txt; find . -exec sh -c 'kill 1' \\;"):
            self._decision(cmd, "defer")

    def test_a_body_the_hook_declines_to_read_is_still_suppressed(self):
        # Q61 does not analyze these — a container path is not a host path — so
        # the Q60 suppression is the only thing standing between the clean `cat`
        # and a blanket `allow`.
        for cmd in ("cat in.txt; docker exec c sh -c 'cat /q61-fake-target'",
                    "cat in.txt; kubectl exec p -- sh -c 'pkill -f ginkgo'",
                    "cat in.txt; ssh host sh -c 'cat /q61-fake-target'"):
            self._decision(cmd, "defer")

    def test_a_body_on_its_own_with_nothing_to_flag_defers(self):
        for cmd in ("sh -c 'kill 1234'", "sh -c 'cat in.txt'",
                    "sh -c 'echo hello'"):
            self._decision(cmd, "defer")

    def test_a_shell_without_the_c_flag_still_allows(self):
        for cmd in ("cat in.txt; bash --version", "cat in.txt; sh --help",
                    "cat in.txt; bash ./script.sh"):
            self._decision(cmd, "allow")

    def test_an_ordinary_guarded_command_still_allows(self):
        self._decision("cat in.txt", "allow")
        self._decision("grep -c foo in.txt", "allow")


class SuppressionEscalationTests(unittest.TestCase):
    """A withheld `allow` escalates in the modes where defer RUNS (Q74).

    `docs/permission-modes.md` measures the baseline: a defer is blocked in
    `manual`, `dontAsk` and `plan`, and RUNS in `auto`, `acceptEdits` and
    `bypassPermissions`. So a suppression — the hook declining to vouch for a
    string it admits it cannot read — hands the decision to permission rules
    that say yes in exactly those three, and protects nothing there.

    Two axes, and the tests below pin both because collapsing either is the way
    this goes wrong. WHICH MODES escalate is the defer-runs set. WHAT VERDICT
    they get splits inside it: `bypassPermissions` has nobody at a prompt, so an
    `ask` would block and strand the agent where a `deny` blocks and hands back
    the rewrite, while `auto` and `acceptEdits` do reach a person and get the
    `ask` their own rules would have raised -- unless the reason carries a
    rewrite, which denies there too (Q310).

    Targets are synthetic (repo rule); nothing here is ever executed.
    """

    # The modes a defer runs in, and what each escalates to.
    ESCALATING = (("auto", "ask"), ("acceptEdits", "ask"),
                  ("bypassPermissions", "deny"))
    # The modes where a defer already blocks, so escalating buys nothing.
    DEFERRING = ("manual", "dontAsk", "plan", "default", None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd, permission_mode=None, scope=None):
        # A scope of None deletes the key, so an operator's own setting in the
        # test runner's environment cannot decide the assertion.
        return run_hook(cmd, self.workspace, project_dir=self.workspace,
                        permission_mode=permission_mode,
                        env_extra={"WORKSPACE_GUARD_ESCALATE": scope})

    def _decision(self, cmd, expected, permission_mode=None, scope=None):
        out = self._run(cmd, permission_mode, scope)
        if expected == "defer":
            self.assertIsNone(
                out, f"expected defer for {cmd!r} in {permission_mode!r}, "
                     f"got {out!r}")
            return None
        self.assertIsNotNone(
            out, f"expected {expected!r}, got defer for {cmd!r} "
                 f"in {permission_mode!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r} in {permission_mode!r}; "
            f"got {got!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    # --- the two escalating signals, on both frontends ----------------------

    SCOPED = (
        "cat in.txt; docker exec c sh -c 'cat /q74-fake-target'",   # sh -c
        "cat in.txt; grep foo in.txt | xargs kill",                 # kill
    )

    def test_scoped_signals_escalate_where_defer_runs(self):
        # Both have a rewrite the reason can carry -- run the `-c` call or the
        # kill as its own call -- so both deny in every escalating mode (Q310).
        for mode, _ in self.ESCALATING:
            for cmd in self.SCOPED:
                self._decision(cmd, "deny", permission_mode=mode)

    def test_scoped_signals_keep_deferring_where_defer_blocks(self):
        # The other half of the mode condition. Escalating here would spend a
        # prompt on a command the fallback already stops.
        for cmd in self.SCOPED:
            for mode in self.DEFERRING:
                self._decision(cmd, "defer", permission_mode=mode)

    def test_bypass_is_not_auto(self):
        # The distinction the whole rule turns on, asserted on its own so a
        # future mode-set edit that collapses them fails here by name. An `ask`
        # under `auto` reaches somebody who can answer it; under
        # `bypassPermissions` nobody can, so a deny is what teaches the agent.
        cmd = self.INTERPRETED
        self.assertEqual(
            "ask",
            self._run(cmd, "auto", "all")
            ["hookSpecificOutput"]["permissionDecision"])
        self.assertEqual(
            "deny",
            self._run(cmd, "bypassPermissions", "all")
            ["hookSpecificOutput"]["permissionDecision"])

    # --- the interpreter signal is opt-in ------------------------------------

    INTERPRETED = "cat in.txt && python3 - <<'PY'\nimport os\nPY"

    def test_interpreter_defers_in_every_mode_by_default(self):
        # Measured 2026-09-09 over 89,133 corpus commands: 4,160 (4.67%) carry
        # this signal against 83 for the other two, and an interpreter's own
        # file access is a documented non-goal. Escalating it by default would
        # spend a prompt every ~21 commands to guard a shape that runs
        # unprompted whenever it is NOT sharing a string with a guarded command.
        for mode, _ in self.ESCALATING:
            self._decision(self.INTERPRETED, "defer", permission_mode=mode)
        for mode in self.DEFERRING:
            self._decision(self.INTERPRETED, "defer", permission_mode=mode)

    def test_interpreter_escalates_under_all(self):
        for mode, expected in self.ESCALATING:
            self._decision(self.INTERPRETED, expected, permission_mode=mode,
                           scope="all")
        for mode in self.DEFERRING:
            self._decision(self.INTERPRETED, "defer", permission_mode=mode,
                           scope="all")

    # --- the knob ------------------------------------------------------------

    def test_off_restores_the_pre_q74_silence(self):
        for cmd in self.SCOPED + (self.INTERPRETED,):
            for mode, _ in self.ESCALATING:
                self._decision(cmd, "defer", permission_mode=mode, scope="off")

    def test_an_unrecognised_scope_falls_back_to_the_default(self):
        # Secure-by-default: a typo must not switch the escalation off, and
        # must not switch the interpreter half on either.
        for bad in ("", "  ", "yes", "al l", "scoped-ish"):
            self._decision(self.SCOPED[0], "deny", permission_mode="auto",
                           scope=bad)
            self._decision(self.INTERPRETED, "defer", permission_mode="auto",
                           scope=bad)

    def test_scope_is_case_and_space_insensitive(self):
        for good in (" ALL", "All\t", "OFF "):
            want = "defer" if good.strip().lower() == "off" else "ask"
            self._decision(self.INTERPRETED, want, permission_mode="auto",
                           scope=good)

    # --- nothing else moves --------------------------------------------------

    def test_a_clean_guarded_command_never_escalates(self):
        # The escalation reads a suppression, not a mode: a string with nothing
        # withheld allows, or defers where Q407 withholds the `allow`.
        for mode, _ in self.ESCALATING:
            want = "allow" if mode == "acceptEdits" else "defer"
            self._decision("cat in.txt", want, permission_mode=mode)
            self._decision("cat in.txt", want, permission_mode=mode,
                           scope="all")

    def test_a_string_with_no_guarded_command_still_defers(self):
        # Nothing was withheld here — the hook never had a verdict to suppress,
        # and guarding an interpreter is a documented non-goal. This is the
        # bucket the escalation must NOT reach, in either scope.
        for cmd in ("python3 -c 'import os'", "sh -c 'cat in.txt'",
                    "echo hi"):
            for mode, _ in self.ESCALATING:
                self._decision(cmd, "defer", permission_mode=mode)
                self._decision(cmd, "defer", permission_mode=mode, scope="all")

    def test_a_real_offender_still_outranks_the_escalation(self):
        # An offender takes the `decide` path, which the escalation never
        # reaches: the reason must name the path, not the suppression. `ask`
        # rather than `deny` because an outside path only denies under
        # bypassPermissions -- what this pins is which verdict path ran.
        reason = self._decision("cat /q74-fake-target && python3 -c 'import os'",
                                "ask", permission_mode="auto")
        self.assertIn("/q74-fake-target", reason)
        self.assertNotIn("WORKSPACE_GUARD_ESCALATE", reason)

    # --- what the reason has to carry ----------------------------------------

    def test_the_reason_names_the_plugin_the_mode_and_a_fix(self):
        reason = self._decision(self.SCOPED[0], "deny", permission_mode="auto")
        self.assertTrue(reason.startswith("workspace-guard: "), reason)
        self.assertIn("auto", reason)
        self.assertIn("Fix:", reason)
        self.assertIn("WORKSPACE_GUARD_ESCALATE=off", reason)

    def test_the_kill_reason_names_the_kill_rewrite(self):
        # The pid is not literal here, so the reason has to say how to find
        # one as well as where to run it.
        for cmd in (self.SCOPED[1], "cat in.txt; kill $pid"):
            for mode in ("auto", "bypassPermissions"):
                reason = self._decision(cmd, "deny", permission_mode=mode)
                self.assertIn("pgrep -fl", reason)
                self.assertIn("`kill <pid>` as its own call", reason)

    def test_a_literal_pid_kill_is_told_to_split_and_the_split_clears(self):
        # The pid is already literal here, so "signal the literal pid" alone
        # would hand back the command it just refused. What the hook cannot
        # vouch for is the string as a whole, and running the kill on its own
        # is the rewrite that clears.
        for cmd in ("cat in.txt; kill 12345", "cat in.txt; kill -0 12345"):
            for mode in ("auto", "bypassPermissions"):
                reason = self._decision(cmd, "deny", permission_mode=mode)
                self.assertIn("`kill <pid>` as its own call", reason)
        for mode, _ in self.ESCALATING:
            self._decision("kill 12345", "defer", permission_mode=mode)
            self._decision("cat in.txt",
                           "allow" if mode == "acceptEdits" else "defer",
                           permission_mode=mode)

    def test_the_interpreter_reason_names_the_repo_resident_rewrite(self):
        reason = self._decision(self.INTERPRETED, "ask", permission_mode="auto",
                                scope="all")
        self.assertIn("inside the project root", reason)

    # --- the override, and which signals it reaches (Q310) -------------------

    REWRITABLE = (
        "git ls-files | xargs grep foo",                            # wrapper
        "cat in.txt; grep foo in.txt | xargs kill",                 # kill
        "cat in.txt; docker exec c sh -c 'cat /q74-fake-target'",   # sh -c
    )
    OVERRIDE = "WORKSPACE_GUARD_OVERRIDE=q310 "

    def test_a_rewritable_signal_denies_with_its_fix_and_the_override(self):
        for cmd in self.REWRITABLE:
            for mode in ("auto", "acceptEdits"):
                reason = self._decision(cmd, "deny", permission_mode=mode)
                self.assertIn("Fix:", reason)
                self.assertIn("prefix the command with "
                              "WORKSPACE_GUARD_OVERRIDE=<reason>", reason)
                # A deny reaches the model, and the model cannot approve it.
                self.assertNotIn("approve this one", reason)

    def test_the_override_downgrades_a_rewritable_deny_to_ask(self):
        for cmd in self.REWRITABLE:
            for mode in ("auto", "acceptEdits"):
                reason = self._decision(self.OVERRIDE + cmd, "ask",
                                        permission_mode=mode)
                self.assertIn("WORKSPACE_GUARD_OVERRIDE is set (q310)", reason)

    def test_the_override_clears_nothing(self):
        # Allowing would run a body the hook says it cannot read, on the
        # caller's word; the most the override buys is a person's look.
        for cmd in self.REWRITABLE + self.SCOPED:
            for mode, _ in self.ESCALATING:
                out = self._run(self.OVERRIDE + cmd, mode)
                self.assertIsNotNone(out, cmd)
                self.assertNotEqual(
                    "allow", out["hookSpecificOutput"]["permissionDecision"])

    def test_bypass_keeps_its_deny_under_the_override(self):
        # An `ask` there has nobody to answer it (Q210).
        for cmd in self.REWRITABLE + self.SCOPED:
            self._decision(self.OVERRIDE + cmd, "deny",
                           permission_mode="bypassPermissions")

    def test_the_override_moves_nothing_for_interpreter_code(self):
        # Interpreter code already asks where a person is present.
        for mode in ("auto", "acceptEdits"):
            self._decision(self.OVERRIDE + self.INTERPRETED, "ask",
                           permission_mode=mode, scope="all")

    def test_the_override_still_defers_where_defer_blocks(self):
        for cmd in self.REWRITABLE:
            for mode in self.DEFERRING:
                self._decision(self.OVERRIDE + cmd, "defer",
                               permission_mode=mode)

    # --- each verdict names only routes its reader can take (Q210) ----------

    OPERATOR_ONLY = "cannot be set from inside this session"

    def test_a_bypass_deny_offers_neither_approval_nor_the_override(self):
        # Nobody is at the prompt to approve, and the override cannot lift a
        # bypass deny, so naming either would send the agent at a dead end.
        cases = [(cmd, None) for cmd in self.SCOPED + self.REWRITABLE]
        cases.append((self.INTERPRETED, "all"))
        for cmd, scope in cases:
            reason = self._decision(cmd, "deny",
                                    permission_mode="bypassPermissions",
                                    scope=scope)
            self.assertIn("Fix:", reason)
            self.assertNotIn("approve this one", reason)
            self.assertNotIn("WORKSPACE_GUARD_OVERRIDE", reason)
            self.assertIn(self.OPERATOR_ONLY, reason)
            self.assertNotIn("Set WORKSPACE_GUARD_ESCALATE=off", reason)

    def test_an_attended_deny_names_the_knob_as_the_operators(self):
        for cmd in self.REWRITABLE:
            reason = self._decision(cmd, "deny", permission_mode="auto")
            self.assertIn(self.OPERATOR_ONLY, reason)
            self.assertNotIn("Set WORKSPACE_GUARD_ESCALATE=off", reason)

    def test_an_ask_keeps_approval_and_the_knob_for_the_person(self):
        # An ask's reason reaches the person at the prompt, who can do both.
        for cmd in (self.OVERRIDE + self.SCOPED[0],
                    self.OVERRIDE + self.REWRITABLE[0]):
            reason = self._decision(cmd, "ask", permission_mode="auto")
            self.assertIn("or approve this one.", reason)
            self.assertIn("Set WORKSPACE_GUARD_ESCALATE=off to restore the "
                          "silence.", reason)
            self.assertNotIn(self.OPERATOR_ONLY, reason)


class ShellCEscalationReadsOnlyUnreachableBodiesTests(unittest.TestCase):
    """The `sh -c` escalation fires only on a body nobody could read (Q211).

    The suppression scanned for a shell word plus a short-option cluster
    carrying `c` and never asked `shell_c_bodies` whether the body had in fact
    been extracted -- so `timeout 240 bash -c 'until grep -q DONE tmp/w.log; do
    sleep 5; done'; cat tmp/a` asked in `auto` while the hook was checking that
    body's paths a few lines later. Targets are synthetic (repo rule); nothing
    here is ever executed.
    """

    # A local wrapper the hook reads through, and the two shapes it cannot:
    # a container runtime and a remote shell, both of whose paths name another
    # filesystem.
    READABLE = "cat in.txt; timeout 5 bash -c 'grep -q DONE in.txt'"
    OPAQUE = (
        "cat in.txt; docker exec c sh -c 'cat /q211-fake-target'",
        "cat in.txt; ssh host sh -c 'cat /q211-fake-target'",
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd, permission_mode=None):
        return run_hook(cmd, self.workspace, project_dir=self.workspace,
                        permission_mode=permission_mode,
                        env_extra={"WORKSPACE_GUARD_ESCALATE": None})

    def test_a_readable_body_does_not_escalate(self):
        self.assertIsNone(self._run(self.READABLE, "auto"))
        self.assertIsNone(self._run(self.READABLE, "bypassPermissions"))

    def test_an_unreachable_body_still_escalates(self):
        for cmd in self.OPAQUE:
            out = self._run(cmd, "auto")
            self.assertIsNotNone(out, cmd)
            self.assertEqual(
                "deny", out["hookSpecificOutput"]["permissionDecision"], cmd)
            reason = out["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn("could not reach", reason)
            self.assertIn("as its own call", reason)

    def test_the_split_the_reason_names_clears(self):
        # The rewrite has to be one the hook then accepts, or the deny hands
        # back a command it refuses again. Each half on its own: the `-c` call
        # has no guarded command to withhold an `allow` from, so it defers,
        # and the rest is a clean guarded command.
        self.assertIsNone(self._run("docker exec c sh -c 'cat /q211-fake-target'",
                                    "auto"))
        self.assertIsNone(self._run("ssh host sh -c 'cat /q211-fake-target'",
                                    "auto"))
        self.assertIsNone(self._run("cat in.txt", "auto"))

    def test_the_readable_body_still_withholds_allow(self):
        # Q60's guarantee is untouched: the `allow` is withheld, by
        # `interp_code_source` firing on the same shell word. What changed is
        # the label, and the label is what the escalation reads.
        self.assertIsNone(self._run(self.READABLE))

    def test_an_offender_inside_a_readable_body_is_still_caught(self):
        out = self._run("cat in.txt; timeout 5 bash -c 'cat /q211-fake-target'",
                        "auto")
        self.assertIsNotNone(out)
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"])
        self.assertIn("/q211-fake-target",
                      out["hookSpecificOutput"]["permissionDecisionReason"])


class NestedSignalOutranksTheInterpreterLabelTests(unittest.TestCase):
    """A signal found inside a readable `-c` body is not masked by it (Q212).

    Reading the body stopped labelling the group `sh -c` (Q211), so the label
    left standing was `interpreter`, which the shell word sets on its own group
    and which the default `scoped` scope does not escalate. An unscoped kill
    written inside a local `bash -c` body therefore deferred, and under
    `bypassPermissions` a defer runs. Targets are synthetic (repo rule); nothing
    here is ever executed.
    """

    WRAPPED_KILL = (
        "cat in.txt; bash -c 'kill -9 -1'",
        "cat in.txt; timeout 5 bash -c 'kill -9 -1'",
        "cat in.txt; xargs sh -c 'kill -9 -1'",
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd, permission_mode=None):
        return run_hook(cmd, self.workspace, project_dir=self.workspace,
                        permission_mode=permission_mode,
                        env_extra={"WORKSPACE_GUARD_ESCALATE": None})

    def test_a_wrapped_kill_escalates_under_the_default_scope(self):
        for cmd in self.WRAPPED_KILL:
            out = self._run(cmd, "auto")
            self.assertIsNotNone(out, cmd)
            self.assertEqual(
                "deny", out["hookSpecificOutput"]["permissionDecision"], cmd)

    def test_the_reason_names_the_kill_rather_than_the_body(self):
        out = self._run(self.WRAPPED_KILL[0], "auto")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("`kill`, which signals a process the hook cannot judge",
                      reason)
        self.assertNotIn("could not reach", reason)

    def test_bypass_permissions_denies_rather_than_running_it(self):
        out = self._run(self.WRAPPED_KILL[0], "bypassPermissions")
        self.assertIsNotNone(out)
        self.assertEqual("deny", out["hookSpecificOutput"]["permissionDecision"])

    def test_a_body_with_no_signal_still_does_not_escalate(self):
        # The Q211 fix stands: an ordinary readable body keeps its silence.
        self.assertIsNone(
            self._run("cat in.txt; timeout 5 bash -c 'grep -q DONE in.txt'",
                      "auto"))

    def test_hidden_operands_outrank_interpreter_code_in_any_order(self):
        for cmd in ("cat in.txt; bash -c 'ls sub | xargs rm'",
                    "cat in.txt; bash -c 'ls sub | xargs grep foo'",
                    "cat in.txt; find . -exec sh -c 'ls sub | xargs rm' \\;",
                    "cat in.txt; bash -c true; ls sub | xargs rm",
                    "cat in.txt; python3 -c pass; ls sub | xargs rm",
                    'cat in.txt; python3 -c pass; echo "$(ls sub | xargs rm)"',
                    "cat in.txt; ls sub | xargs rm; python3 -c pass"):
            for mode in ("auto", "acceptEdits", "bypassPermissions"):
                out = self._run(cmd, mode)
                self.assertIsNotNone(out, (cmd, mode))
                out = out["hookSpecificOutput"]
                self.assertEqual("deny", out["permissionDecision"], cmd)
                self.assertIn("an `xargs`, or a wrapper flag",
                              out["permissionDecisionReason"], cmd)
            self.assertIsNone(self._run(cmd, "default"), cmd)

    def test_a_command_wholly_inside_a_body(self):
        for cmd in ("bash -c 'ls sub | xargs rm'", "eval 'ls sub | xargs rm'",
                    "bash -c 'cat in.txt; ls sub | xargs rm'",
                    "bash -c 'cat in.txt; kill 12'",
                    """bash -c 'bash -c "ls sub | xargs rm"'""",
                    'echo "$(ls sub | xargs rm)"',
                    "find . -maxdepth 0 -exec sh -c 'ls sub | xargs rm' \\;"):
            for mode in ("auto", "acceptEdits", "bypassPermissions"):
                with self.subTest(cmd=cmd, mode=mode):
                    out = self._run(cmd, mode)
                    self.assertIsNotNone(out)
                    self.assertEqual(
                        "deny", out["hookSpecificOutput"]["permissionDecision"])
            self.assertIsNone(self._run(cmd, "default"), cmd)

    def test_a_remote_body_read_from_a_file_gets_a_rewrite_that_runs(self):
        out = self._run('docker exec c sh -c "$(cat in.txt)"', "auto")
        self.assertIn("`docker exec -i <container> sh < f`",
                      out["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIsNone(self._run("docker exec -i c sh < in.txt", "auto"))

    def test_a_body_with_half_of_it_stays_silent(self):
        for cmd in ("bash -c 'cat in.txt'", "bash -c 'kill 12'",
                    "bash -c 'ls sub | xargs echo'", 'echo "$(cat in.txt)"'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._run(cmd, "auto"))

    def test_an_xargs_of_an_unjudged_command_in_a_body_stays_silent(self):
        self.assertIsNone(
            self._run("cat in.txt; bash -c 'ls sub | xargs echo'", "auto"))


class MissingSeparatorTests(OutsideParentFixture, unittest.TestCase):
    """A command behind a reserved word bash takes with no `;` (Q470)."""

    def test_a_heredoc_or_comment_held_in_arithmetic(self):
        # bash runs `@` in each.
        for row in ("@; (( n = $(wc -l <<F\nit's\nF\n) ))",
                    "(( n = $(wc -l <<F\nit's\nF\n) )); @",
                    "(( n = $(wc -l <<F\nit's\nF\n) ))\n@",
                    "@; n=$(( $(wc -l <<F\nit's\nF\n) ))",
                    "@; for ((i=$(wc -l <<F\nit's\nF\n);i<1;i++)); do :; done",
                    "@; (( n = $(ls # it's\n) ))"):
            with self.subTest(row=row):
                self.assertEqual(
                    "ask", self._decision(row.replace("@", "cat ../x")))

    def test_a_path_python_cannot_encode(self):
        for word in (r"$'/q477/a\uD800'", r"$'/q477/a\x41'", "$'/q477/\\c\u00df'"):
            with self.subTest(word=word):
                self.assertEqual("ask", self._decision("cat " + word))
                self.assertEqual("ask", self._decision("cat ../x; ls " + word))

    def test_a_path_spelled_in_escapes(self):
        for word in (r"$'\x{2e}\x{2e}/x'", r"$'../x\400'", r"$'../x\c@'",
                     r"$'../x\c`/../proj/x'"):
            with self.subTest(word=word):
                self.assertEqual("ask", self._decision("cat " + word))

    def test_the_command_is_judged(self):
        for row in ("for i do @; done", "! for i do @; done",
                    "f() { for i do @; done; }; f a", "{ for i do @; done; }",
                    "bash -c 'for i do @; done' x a", "if [[ a ]] then @; fi",
                    "while [[ a && b ]] do @; break; done",
                    "if a; then [[ b ]] else @; fi",
                    "if a; then b; elif [[ c ]] then @; fi",
                    "for i do bash <<< '@'; done"):
            with self.subTest(row=row):
                self.assertEqual(
                    "ask", self._decision(row.replace("@", "cat ../x")))

    def test_a_word_that_only_looks_reserved_splits_nothing(self):
        for row in ("echo for i do @", "echo ]] then @", "[ a ]] then @",
                    "echo '[[ a ]] then @'", "for i in a do @",
                    "echo <<'E'\nfor i do @\nE"):
            with self.subTest(row=row):
                self.assertIsNone(self._decision(row.replace("@", "cat ../x")))

    def test_an_operand_after_a_substitution_is_still_checked(self):
        for cmd in ("cat <(true) for i do ../x", "tee >(true) for i do ../x",
                    "rm -f <(true) [[ a ]] then ../x",
                    "cat <(case a in esac) for i do ../x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd))

    def test_a_path_behind_a_case_in_a_substitution(self):
        for body in ("case a in b) ;; esac", "case a in b) true;; esac",
                     "case a in (b) ;; esac", "case a in a|b) ;; esac",
                     "case a in b) ;; *) ;; esac", "case a in (*) ;; esac",
                     "case a in @(a|b)) ;; x?) ;; esac",
                     "case a in b) ;; case) ;; esac", "case in in b) ;; esac",
                     "case a in $(echo b)) ;; esac", "case a in esac",
                     "case a in b) (true) ;& (c) ;;& d) ;; esac",
                     "case a in b) case c in d) ;; esac;; esac"):
            for cmd, want in (("cat <(%s) ../x", "ask"),
                              ("cat >(%s) ../x", "ask"),
                              ("rm -f <(%s) ../x", "ask"),
                              ("cat <(%s) x", "allow"),
                              ("cat <(%s); cat x", "allow")):
                with self.subTest(cmd=cmd % body):
                    self.assertEqual(want, self._decision(cmd % body))

    def test_a_keyword_in_an_array_opens_nothing(self):
        for array in ("a=(for x)", "a+=(while x)", "a=(x\nfor y)",
                      "a=({ if)", "a=(b x)"):
            for cmd, want in (
                    ("for i; do cd sub && %s ; done | for i; do cat ../x; done",
                     "ask"),
                    ("for i; do %s; cat ../x; done", "ask"),
                    ("%s; cat x", "allow")):
                with self.subTest(cmd=cmd % array):
                    self.assertEqual(want, self._decision(cmd % array))
        # A `!` ahead of a `(` negates a command.
        self.assertEqual("deny", self._decision(
            "! (for i; do cd ..; done; cat x)"))

    def test_a_group_behind_time_or_a_function_name_is_no_array(self):
        loop = "for i in 1 2; do cat x; cd ..; done"
        for cmd in ("time -p ! (%s)", "time -- ! (%s)", "time -p -- ! (%s)",
                    "! time -p ! (%s)", "if time -p ! (%s); then true; fi",
                    "function f? (%s); f?", "function f@ (%s); f@",
                    "function f+ (%s); f+", "function f! (%s); f!",
                    "function f= (%s); f=", "f?() (%s); f?",
                    "time -p %s", "time -- %s", "time -p { %s; }"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd % loop))
        for cmd in ("echo -p " + loop, "time -p a=(for b); cat x",
                    "a=(-p for i); cat x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_the_lines_before_a_quote_that_never_closes(self):
        for cmd, want in (('cat ../x\necho "', "ask"),
                          ("ls\ncat ../x\necho 'a\nb", "ask"),
                          ("bash -c 'cat ../x\necho \"'", "ask"),
                          ('cd ..\ncat x\necho "', "ask"),
                          ('echo `cat ../x\necho "`', "ask"),
                          ('cat x\necho "$(echo "it\'s")"\ncat ../x\necho \'a', "ask"),
                          ('cat x\necho "$(echo "it\'s")"\ncat ../x\n'
                           'echo "$(echo "it\'s")"', "ask"),
                          ('cat ../x; echo "', None),
                          ('{ cat ../x\necho "', None),
                          ('echo "\ncat ../x', None),
                          # An `allow` would speak for the lines not read.
                          ('cat x\necho "', None), ("cat x\nls", "allow")):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd))

    def test_what_a_coproc_runs_is_judged(self):
        for cmd, want in (("coproc cat ../x", "ask"),
                          ("coproc cat ../x | cat", "ask"),
                          ("coproc N { cat ../x; }", "ask"),
                          ("coproc if cat ../x; then true; fi", "ask"),
                          ("coproc N while cat ../x; do break; done", "ask"),
                          ("case a in (a) coproc cat ../x;; esac", "ask"),
                          ("bash -c 'coproc cat ../x'", "ask"),
                          ("coproc bash <<< 'cat ../x'", "ask"),
                          ("cd ..; coproc cat x", "ask"),
                          ("coproc N { cd ..; cat x; }", "ask"),
                          ("F=../x; coproc cat $F", "ask"),
                          ("if coproc { true; } then cd ..; fi; cat x", "ask"),
                          ("while coproc (true) do cd ..; break; done; cat x",
                           "deny"),
                          # A `cd` in one stays there.
                          ("coproc cd ..; cat x", "allow"),
                          ("coproc N { cd ..; }; cat x", "allow"),
                          ("echo coproc cat ../x", None),
                          ("'coproc' cat ../x", None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, self._decision(cmd))


class AllowDefersInAutoTests(unittest.TestCase):
    """A clean string defers in `auto` and `bypassPermissions` (Q407).

    An `allow` speaks for every command in the string. In `auto` it also skips
    the classifier, so a force-push joined to an in-repo `cat` ran on the
    hook's allow and was refused without it (measured 2026-11-27). Every other
    mode keeps the `allow`, and `ask` and `deny` move nowhere. Targets are
    synthetic (repo rule); nothing here is ever executed.
    """

    WITHHELD = ("auto", "bypassPermissions")
    ALLOWING = ("acceptEdits", "manual", "default", "plan", "dontAsk", None)
    BASH = ("cat in.txt",
            "cat in.txt && gh pr comment 1 --body x",
            "cat in.txt; git push --force origin main")
    POWERSHELL = ("Get-Content .\\in.txt",
                  "Get-Content .\\in.txt; git push --force origin main")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _verdict(self, cmd, mode, tool_name=None):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       permission_mode=mode, tool_name=tool_name)
        return out["hookSpecificOutput"]["permissionDecision"] if out \
            else "defer"

    def _cases(self):
        return ([(c, None) for c in self.BASH]
                + [(c, "PowerShell") for c in self.POWERSHELL])

    def test_a_clean_string_defers_where_allow_skips_the_check(self):
        for cmd, tool in self._cases():
            for mode in self.WITHHELD:
                self.assertEqual("defer", self._verdict(cmd, mode, tool),
                                 f"{cmd!r} in {mode!r}")

    def test_every_other_mode_keeps_the_allow(self):
        for cmd, tool in self._cases():
            for mode in self.ALLOWING:
                self.assertEqual("allow", self._verdict(cmd, mode, tool),
                                 f"{cmd!r} in {mode!r}")

    def test_an_outside_path_still_blocks(self):
        for cmd, tool in (("cat /q407-fake-target", None),
                          ("Get-Content /q407-fake-target", "PowerShell")):
            self.assertEqual("ask", self._verdict(cmd, "auto", tool), cmd)
            self.assertEqual("deny",
                             self._verdict(cmd, "bypassPermissions", tool), cmd)


class PowerShellSuppressionEscalationTests(unittest.TestCase):
    """The PowerShell frontend escalates on the same terms (Q74).

    Its suppression was a bool, so it could say THAT something was withheld and
    not WHAT — and the escalation's default scope turns on which construct it
    was. Naming it is what lets a `Stop-Process` escalate while interpreter code
    beside it keeps deferring, as on the bash side.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def _ps(self, cmd, permission_mode=None, scope=None):
        return run_hook(cmd, self.workspace, project_dir=self.workspace,
                        permission_mode=permission_mode,
                        tool_name="PowerShell",
                        env_extra={"WORKSPACE_GUARD_ESCALATE": scope})

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, permission_mode=None, scope=None):
        out = self._ps(cmd, permission_mode, scope)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected {expected!r}, got defer: {cmd!r}")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"],
                         expected, f"for {cmd!r} in {permission_mode!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    # An anchored kill and a literal-pid kill earn no offender, so the
    # suppression is the only thing between them and the caller's `allow`.
    KILL = "Get-Content .\\in.txt; Stop-Process -Id 1234"
    INTERPRETED = "Get-Content .\\in.txt; python3 -c 'import os'"

    def test_a_kill_escalates_where_defer_runs(self):
        for mode in ("auto", "acceptEdits", "bypassPermissions"):
            self._decision(self.KILL, "deny", permission_mode=mode)

    def test_a_kill_keeps_deferring_where_defer_blocks(self):
        for mode in ("manual", "dontAsk", "plan", None):
            self._decision(self.KILL, "defer", permission_mode=mode)

    def test_a_kill_and_a_read_in_one_subexpression(self):
        for mode in ("auto", "acceptEdits", "bypassPermissions"):
            self._decision("$(%s)" % self.KILL, "deny", permission_mode=mode)
        self._decision("$(%s)" % self.KILL, "defer", permission_mode="default")
        for cmd in ("$(Stop-Process -Id 1234)", "$(Get-Content .\\in.txt)"):
            self._decision(cmd, "defer", permission_mode="auto")

    def test_interpreter_code_is_opt_in_here_too(self):
        self._decision(self.INTERPRETED, "defer", permission_mode="auto")
        self._decision(self.INTERPRETED, "ask", permission_mode="auto",
                       scope="all")

    def test_a_kill_outranks_interpreter_code_in_any_order(self):
        for cmd, kill in (
                (self.INTERPRETED + "; Stop-Process -Id 1234", "Stop-Process"),
                (self.INTERPRETED + "; taskkill /PID 1234", "taskkill"),
                (self.INTERPRETED + "; $(Stop-Process -Id 1234)", "Stop-Process"),
                (self.KILL + "; python3 -c 'import os'", "Stop-Process")):
            for mode in ("auto", "acceptEdits", "bypassPermissions"):
                reason = self._decision(cmd, "deny", permission_mode=mode)
                self.assertIn("a `%s`, which signals" % kill, reason)
            self._decision(cmd, "defer", permission_mode="default")

    def test_the_kill_reason_names_the_powershell_rewrite(self):
        # The bash rewrite (`pgrep -fl`) is not runnable here, so a shared
        # message would send the reader at a command their shell does not have.
        reason = self._decision(self.KILL, "deny", permission_mode="auto")
        self.assertIn("Get-Process", reason)
        self.assertNotIn("pgrep", reason)

    def test_the_kill_reason_names_the_operators_override(self):
        # The Bash re-issue the reason used to name defers, and runs in `auto`
        # without the prompt the override promised (Q315).
        reason = self._decision(self.KILL, "deny", permission_mode="auto")
        self.assertIn("the override is the operator's", reason)
        self.assertNotIn("re-issue this through the Bash tool", reason)
        self.assertIsNone(run_hook(
            'WORKSPACE_GUARD_OVERRIDE=r pwsh -c "%s"' % self.KILL.replace("\\", "/"),
            self.workspace, project_dir=self.workspace, permission_mode="auto"))

    def test_a_literal_pid_stop_process_is_told_to_split(self):
        reason = self._decision(self.KILL, "deny", permission_mode="auto")
        self.assertIn("`Stop-Process -Id <pid>` as its own call", reason)
        self._decision("Stop-Process -Id 1234", "defer", permission_mode="auto")

    def test_a_clean_cmdlet_allows_or_defers_by_mode(self):
        self._decision("Get-Content .\\in.txt", "allow",
                       permission_mode="acceptEdits")
        for mode in ("auto", "bypassPermissions"):
            self._decision("Get-Content .\\in.txt", "defer",
                           permission_mode=mode)


class InterpreterSuppressesAllowTests(unittest.TestCase):
    """A clean guarded command never speaks for interpreter code (Q72).

    `shell_c_group`'s rule one layer out. Measured at 0219b04:
    `cat README.md && python3 -c '…'` came back `allow`, so the hook was
    short-circuiting the user's own permission settings on arbitrary code — the
    same defect Q60 fixed for `sh -c`, in a spelling `SHELL_C_CMDS` misses.

    Interpreters stay out of `SPEC`: deferring on a bare `python3 x.py` is the
    documented threat model. Only the blanket `allow` is withdrawn, and only for
    code the hook cannot read — a script resolving *inside* the workspace is
    repo-resident and still allows. Targets are synthetic (repo rule); nothing
    here is ever executed.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {cmd!r}")

    def test_inline_code_suppresses_the_allow(self):
        # `-c` for python, `-e` for the perl/ruby/node family, and both read off
        # short-option clusters so `perl -pe` and `perl -0pi -e` fire too.
        for cmd in ("cat in.txt && python3 -c 'import os'",
                    "cat in.txt && perl -e 'print 1'",
                    "cat in.txt && perl -pe 's/a/b/' in.txt",
                    "cat in.txt && perl -0pi -e 's/a/b/' in.txt",
                    "cat in.txt && ruby -e 'puts 1'",
                    "cat in.txt && node -e 'console.log(1)'"):
            self._decision(cmd, "defer")

    def test_stdin_and_heredoc_bodies_suppress_the_allow(self):
        # The heredoc body is stripped before shlex, so the hook has nothing to
        # read — the same blind spot as a `-c` operand, and far more common.
        for cmd in ("cat in.txt && python3 - <<'PY'\nimport os\nPY",
                    "cat in.txt && python3 <<'PY'\nimport os\nPY",
                    "cat in.txt && python3"):
            self._decision(cmd, "defer")

    # An outside script is no longer merely suppressed — it is a real offender.
    # See test_a_script_outside_the_workspace_is_a_real_offender below.

    def test_a_workspace_resident_script_still_allows(self):
        # Repo-resident code is what the boundary already trusts; exempting it
        # is what keeps this rule from costing far more friction than it buys.
        for cmd in ("cat in.txt && python3 ./scripts/run.py",
                    "cat in.txt && bash ./script.sh",
                    "cat in.txt && node subdir/app.js"):
            self._decision(cmd, "allow")

    def test_a_script_the_string_writes_does_not_vouch(self):
        # Code the same call writes is authored, not repo-resident. Measured at
        # workspace-guard/v1.15.0: each of these returned `allow`, the first
        # with an outside read in the heredoc body it then ran.
        for cmd in ("cat > t2.sh <<'EOF'\ncat /q72-fake-target/f\nEOF\n"
                    "bash t2.sh",
                    "cat in.txt > t.sh; bash t.sh",
                    "cp in.txt t.sh && bash t.sh",
                    "cat in.txt | tee t.sh; sh t.sh",
                    "cat in.txt; cp in.txt sub/ && python3 sub/in.txt",
                    "cat in.txt; bash t.sh; cp in.txt t.sh",
                    "cat in.txt; x=\"$(cp in.txt t.sh)\"; bash t.sh",
                    "cat in.txt > t.sh; ./t.sh",
                    "cat in.txt > t.sh; source t.sh"):
            self._decision(cmd, "defer")

    def test_a_written_script_still_counts_when_its_run_is_hard_to_read(self):
        # Review of PR 368: an operand the hook cannot resolve, a case the
        # filesystem folds, and an option argument read as the script.
        for cmd in ("cat > t.sh <<'EOF'\ncat /q72-fake-target/f\nEOF\n"
                    "source -- t.sh",
                    "cat in.txt > t.sh; . -- t.sh",
                    "cat in.txt > t.sh; \"$PWD\"/t.sh",
                    "cat in.txt > t.sh; source $PWD/t.sh",
                    "cat > T.SH <<'EOF'\ncat /q72-fake-target/f\nEOF\n"
                    "bash t.sh",
                    "cat in.txt > t.sh; bash -o errexit t.sh",
                    "cat in.txt > t.py; python3 -W ignore t.py"):
            self._decision(cmd, "defer")
        # Once `errexit` stops being read as the script, `$PWD/t.sh` is, and
        # gets the deny `bash $PWD/t.sh` always had. (Q402)
        self._decision("cat in.txt > t.sh; bash -o errexit $PWD/t.sh", "deny")

    def test_an_option_argument_is_not_read_as_the_script(self):
        # Measured at c0bc0235: each of these returned `allow`, the option's
        # argument read as the script and vouching while the real one went
        # unread. Clusters, attached values, `+o` and long options are the
        # ways an argument hides. (Q402)
        t = "/q72-fake-target/t"
        for cmd in (f"cat in.txt; bash -o errexit {t}.sh",
                    f"cat in.txt; bash -O extglob {t}.sh",
                    f"cat in.txt; bash -eo pipefail {t}.sh",
                    f"cat in.txt; bash -oo errexit nounset {t}.sh",
                    f"cat in.txt; bash +o errexit {t}.sh",
                    f"cat in.txt; bash --rcfile in.txt {t}.sh",
                    f"cat in.txt; ksh -o errexit {t}.sh",
                    f"cat in.txt; python3 -W ignore {t}.py",
                    f"cat in.txt; python3 -X dev {t}.py",
                    f"cat in.txt; perl -I lib {t}.pl",
                    f"cat in.txt; perl -wlI lib {t}.pl",
                    f"cat in.txt; ruby -E utf-8 {t}.rb",
                    f"cat in.txt; node -r ./in.txt {t}.js",
                    f"cat in.txt; node --title x {t}.js",
                    f"cat in.txt; php -d x=1 {t}.php",
                    f"cat in.txt; dash -V {t}.sh",
                    f"cat in.txt; zsh -V {t}.sh"):
            self._decision(cmd, "ask")

    def test_an_attached_value_is_not_read_as_a_code_flag(self):
        # `-Wignore` holds an `e`, which the old cluster scan read as `-e`
        # and deferred on, so the outside script was never checked. (Q402)
        self._decision("cat in.txt; python3 -Wignore /q72-fake-target/t.py",
                       "ask")

    def test_a_shell_dash_ends_the_options(self):
        # A shell runs the word after `-` as its script, where Python reads
        # stdin. Measured: `bash - t.sh x` runs `t.sh`. (Q402)
        self._decision("cat in.txt; bash - /q72-fake-target/t.sh", "ask")

    def test_an_option_that_reads_code_withholds_the_allow(self):
        # `bash -s` runs stdin with the operands as `$1`…, and `php -r` runs
        # its argument. Both read the code's first word as a script. (Q402)
        for cmd in ("cat in.txt; bash -s in.txt",
                    "cat in.txt; php -r 'echo 1;'"):
            self._decision(cmd, "defer")

    def test_a_loaded_file_is_read_wherever_it_sits(self):
        # `node -r` loads its argument as code, and `ruby -C` moves where the
        # script resolves, so both are reads beside the script. (Q402)
        for cmd in ("cat in.txt; node -r ./in.txt -r /q72-fake-target/t.js "
                    "./in.txt",
                    "cat in.txt; ruby -C ./sub /q72-fake-target/t.rb"):
            self._decision(cmd, "ask")

    def test_an_option_outside_the_row_reads_every_operand(self):
        # The walk cannot say which word an unlisted option consumed, so every
        # later word is a checked read and none of them vouches. (Q402)
        self._decision("cat in.txt; node --zz-unlisted ./in.txt "
                       "/q72-fake-target/t.js", "ask")
        self._decision("cat in.txt; node --zz-unlisted ./in.txt", "defer")

    def test_a_script_argument_past_an_unlisted_option_is_not_an_option(self):
        # Review of PR 378 at 5afd0bc: the walk read the script's own `-h`
        # past an unlisted option as a query and dropped every read, so each
        # of these allowed. The `=` forms consume no word, so the walk stays
        # aligned past them and reads the value as well. (Q402)
        t = "/q72-fake-target/t"
        for cmd in (f"cat in.txt; node --max-old-space-size=4096 {t}.js --help",
                    f"cat in.txt; node --max-old-space-size=4096 {t}.js -v",
                    f"cat in.txt; node --stack-size=1000 {t}.js -h",
                    f"cat in.txt; node --stack-size=1000 {t}.js -v",
                    f"cat in.txt; ruby --parser=prism {t}.rb -h",
                    f"cat in.txt; ruby --jit-wait {t}.rb -h",
                    f"cat in.txt; Rscript --default-packages=stats {t}.R --help",
                    f"cat in.txt; node --zz -C {t}.js",
                    f"cat in.txt; node --zz-loader={t}.js ./in.txt"):
            self._decision(cmd, "ask")
        self._decision("cat in.txt; ruby --jit-wait ./in.txt -h", "defer")
        self._decision("cat in.txt; node --max-old-space-size=4096 ./in.txt",
                       "allow")

    def test_a_c_body_after_an_option_argument_is_read(self):
        # bash takes a `-c` body from the first operand after its options, so
        # an option argument ahead of it or between them is not the body.
        # Measured at c0bc0235: the first two deferred, the third read `-o` as
        # the body. (Q402)
        for cmd in ("cat in.txt; bash -o pipefail -c 'cat /q72-fake-target/f'",
                    "cat in.txt; bash -eo pipefail -c 'cat /q72-fake-target/f'",
                    "cat in.txt; bash -c -o errexit 'cat /q72-fake-target/f'"):
            self._decision(cmd, "ask")

    def test_an_unresolvable_run_with_no_write_still_allows(self):
        self._decision("cat in.txt; \"$PWD\"/t.sh", "allow")

    def test_reading_a_resident_script_before_running_it_still_allows(self):
        # A read is not a write: the documented exemption holds.
        self._decision("cat in.txt; bash in.txt", "allow")
        self._decision("cat in.txt > out.txt; bash in.txt", "allow")

    def test_an_interpreter_on_another_filesystem_still_allows(self):
        # Locality is decided the way `shell_c_bodies` decides it: the code runs
        # on another host, so this workspace's boundary has nothing to say.
        for cmd in ("cat in.txt && kubectl exec p -- python3 -c 'import os'",
                    "cat in.txt && ssh host python3 /q72-fake-target/x.py",
                    "cat in.txt && docker exec c ruby -e 'puts 1'"):
            self._decision(cmd, "allow")

    def test_a_local_wrapper_still_reaches_the_interpreter(self):
        for cmd in ("cat in.txt && timeout 5 python3 -c 'import os'",
                    "cat in.txt && env python3 -c 'import os'",
                    "cat in.txt && nohup perl -e 'print 1'"):
            self._decision(cmd, "defer")

    def test_a_query_flag_runs_no_code_and_still_allows(self):
        for cmd in ("cat in.txt; python3 --version", "cat in.txt; node --version",
                    "cat in.txt; perl --help", "cat in.txt; python3 -V"):
            self._decision(cmd, "allow")

    def test_an_interpreter_name_in_a_pattern_does_not_suppress(self):
        # The rule keys on the group's command word. A loose token scan would
        # read these as interpreter invocations and defer a clean grep.
        for cmd in ("grep -n 'kindest/node' in.txt",
                    "grep -rn python3 in.txt",
                    "cat in.txt | grep -c perl"):
            self._decision(cmd, "allow")

    def test_inline_code_on_its_own_still_defers(self):
        # No guarded command, so there was never an `allow` to suppress, and
        # inline code carries no path to check. Interpreters remain outside
        # `SPEC`; only a script operand is treated as a file argument.
        for cmd in ("python3 -c 'import os'", "perl -e 'print 1'",
                    "python3 ./scripts/run.py"):
            self._decision(cmd, "defer")

    def test_an_outside_read_still_asks(self):
        # The suppression withdraws `allow`; it must not mask a real offender.
        self._decision("cat in.txt && cat /q72-fake-target/secret", "ask")

    def test_a_script_outside_the_workspace_is_a_real_offender(self):
        # Not merely suppressed: a script operand is a file the interpreter
        # reads, so it is checked like any other read and yields `ask`. That is
        # the part that survives the permission-mode matrix — a suppression only
        # withholds `allow`, which still runs under `auto`/`acceptEdits`/
        # `bypassPermissions` (docs/permission-modes.md).
        for cmd in ("python3 /q72-fake-target/x.py",
                    "bash /q72-fake-target/x.sh",
                    "cat in.txt && ruby /q72-fake-target/x.rb"):
            self._decision(cmd, "ask")

    def test_an_outside_script_denies_under_bypass(self):
        out = run_hook("python3 /q72-fake-target/x.py", self.workspace,
                       project_dir=self.workspace,
                       permission_mode="bypassPermissions")
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_remote_interpreter_script_is_not_an_offender(self):
        # The path names another filesystem, so checking it here would block a
        # file this host never touches.
        self._decision("cat in.txt && ssh host python3 /q72-fake-target/x.py",
                       "allow")

    def test_a_python_module_operand_suppresses_the_allow(self):
        # `-m` resolves its operand on `sys.path`, so the code is as unreadable
        # as a `-c` body and `allow` must not speak for it. Measured at 1.11.0:
        # `cat in.txt && python3 -m unittest` returned `allow`, because the
        # module name resolved as an in-workspace path and vouched. The cluster
        # form goes through the same short-option scan `-pe` does. (Q143)
        for cmd in ("cat in.txt && python3 -m unittest",
                    "cat in.txt && python3 -m pytest tests/unit",
                    "cat in.txt && python3 -Bm unittest",
                    "cat in.txt && timeout 5 python3 -m unittest"):
            self._decision(cmd, "defer")

    def test_a_python_module_name_is_not_read_as_a_path(self):
        # The row's own reproduction. `unittest` has never been a file, so
        # joining it to the tracked cwd reported an outside path that does not
        # exist — a reason with no in-root literal to substitute, which the
        # operator can only approve blind. (Q143)
        out = run_hook("cd /q72-fake-target && python3 -m unittest discover"
                       " -s tests", self.workspace, project_dir=self.workspace)
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_the_module_operand_rule_is_python_only(self):
        # `-m` takes a following module name only for Python: perl's is
        # attached (`-Mstrict`), php's lists modules and exits, and node has
        # none. So for every other interpreter the operand is still a script
        # path, checked like any other read. This is what pins the narrowing --
        # widened to INTERP_CMDS, these would stop asking. (Q143)
        for cmd in ("ruby -m /q72-fake-target/x.rb",
                    "node -m /q72-fake-target/app.js"):
            self._decision(cmd, "ask")


class InstalledExtensionReadExemptionTests(unittest.TestCase):
    """Installed plugin/skill code is read-exempt (Q72).

    82% of outside-root interpreter script arguments in a measured corpus were
    plugin scripts launched by a hook or skill, so without this the interpreter
    check would prompt on the extension ecosystem and be turned off. Reads only.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        self._home = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self._home.name)
        self.env = {"HOME": self.home, "USERPROFILE": self.home}
        for name in ("plugins", "skills"):
            os.makedirs(os.path.join(self.home, ".claude", name), exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()
        self._home.cleanup()

    def _decision(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       env_extra=self.env)
        return None if out is None else \
            out["hookSpecificOutput"]["permissionDecision"]

    # The exempt case is tier-stable: `classify_outside` consults the read
    # prefixes before the host-temp rule, so it answers the same on a platform
    # where this fixture's temp home is itself host-temp. The two negative cases
    # are not, so they assert only that SOME blocking tier was reached.
    def test_reading_installed_plugin_code_is_exempt(self):
        p = os.path.join(self.home, ".claude", "plugins", "p", "run.sh")
        self.assertNotIn(self._decision(f"bash {sh(p)}"), ("ask", "deny"))

    def test_writing_installed_plugin_code_is_not_exempt(self):
        p = os.path.join(self.home, ".claude", "plugins", "p", "run.sh")
        self.assertIn(self._decision(f"cp ./in.txt {sh(p)}"), ("ask", "deny"))

    def test_an_unrelated_outside_script_is_not_exempt(self):
        p = os.path.join(self.home, "elsewhere", "run.sh")
        self.assertIn(self._decision(f"bash {sh(p)}"), ("ask", "deny"))

    # A skill you wrote yourself is installed by symlinking the repo it lives
    # in, which resolves out of the dir above (issue 167). It gets the same
    # read exemption a bundled one does, and nothing more.
    def _install_symlinked_skill(self, name="mine", manifest=True):
        repo = os.path.join(self.home, "workspace", "skills")
        os.makedirs(os.path.join(repo, name))
        if manifest:
            open(os.path.join(repo, name, "SKILL.md"), "w").close()
        os.symlink(os.path.join(repo, name),
                   os.path.join(self.home, ".claude", "skills", name))
        return repo

    def test_reading_a_symlinked_skills_script_is_exempt(self):
        repo = self._install_symlinked_skill()
        p = os.path.join(repo, "mine", "lint.py")
        self.assertNotIn(self._decision(f"python3 {sh(p)}"), ("ask", "deny"))
        self.assertNotIn(self._decision(f"cat {sh(p)}"), ("ask", "deny"))

    def test_writing_into_a_symlinked_skill_is_not_exempt(self):
        repo = self._install_symlinked_skill()
        p = os.path.join(repo, "mine", "lint.py")
        self.assertIn(self._decision(f"cp ./in.txt {sh(p)}"), ("ask", "deny"))

    def test_a_symlinked_skill_exempts_its_target_and_not_its_neighbours(self):
        repo = self._install_symlinked_skill()
        p = os.path.join(repo, "theirs", "lint.py")
        self.assertIn(self._decision(f"cat {sh(p)}"), ("ask", "deny"))

    def test_an_entry_that_is_not_a_skill_launders_nothing(self):
        # No SKILL.md at the target, so the link is a slot someone dropped a
        # path into rather than a skill anyone installed.
        repo = self._install_symlinked_skill(manifest=False)
        p = os.path.join(repo, "mine", "lint.py")
        self.assertIn(self._decision(f"cat {sh(p)}"), ("ask", "deny"))


class ShellCBodyAnalysisTests(unittest.TestCase):
    """A shell `-c` body the host runs is checked like any command string (Q61).

    Measured at 8ebdc10, every one of these came back `defer`. The bar the
    change was held to: each body gets exactly the decision the shipped hook
    already gives it written unwrapped — `sh -c` buys an exemption, and this
    takes it away. Targets are synthetic (repo rule); nothing here is executed.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"],
                         expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_an_outside_read_inside_a_body(self):
        for cmd in ("sh -c 'cat /q61-fake-target'",
                    "cat in.txt; sh -c 'cat /q61-fake-target'",
                    "timeout 5 bash -c 'cat /q61-fake-target'",
                    "xargs -I{} sh -c 'cat /q61-fake-target'",
                    "find . -exec sh -c 'cat /q61-fake-target' \\;",
                    "env FOO=1 sh -c 'cat /q61-fake-target'"):
            self._decision(cmd, "ask")

    def test_an_outside_write_inside_a_body(self):
        reason = self._decision("cat in.txt; sh -c 'echo x > /q61-fake-target'",
                                "ask")
        self.assertIn("q61-fake-target", reason)

    def test_an_unanchored_kill_inside_a_body(self):
        for cmd in ("sh -c 'pkill -f ginkgo'",
                    "cat in.txt; sh -c 'pkill -f ginkgo'",
                    "bash -c 'kill $(pgrep -f ginkgo)'",
                    "cat in.txt; sh -c 'ps -eo pid= | xargs kill'"):
            self._decision(cmd, "deny")

    def test_an_anchored_kill_inside_a_body_is_not_an_offender(self):
        self._decision(f"sh -c 'pkill -f {os.path.basename(self.workspace)}/x'",
                       "defer")

    def test_the_body_resolves_against_its_own_groups_cwd(self):
        # `cd` runs before the body does, so a relative path inside it lands
        # where the `cd` left the shell, not where the string started.
        self._decision("cd /etc && sh -c 'cat passwd'", "ask")

    def test_a_nested_body_is_reached(self):
        self._decision("""cat in.txt; sh -c 'sh -c "cat /q61-fake-target"'""",
                       "ask")

    def test_a_body_inside_a_substitution_is_reached(self):
        # `in_subst` carries into the body, so the enclosing `kill` still gets
        # `ps` as its pid source.
        self._decision("kill $(sh -c 'ps -eo pid= | head -1')", "deny")

    def test_a_bare_ps_in_a_body_is_not_a_pid_source_on_its_own(self):
        # The commonest debugging idiom there is: background a child, kill it,
        # confirm it died. A `sh -c` body is not a pipe, so the `ps` inside one
        # stays a CONSUMER of an already-known pid.
        self._decision("./run.sh & p=$!; kill $p; sh -c 'ps -p $p'", "defer")

    def test_a_body_the_hook_cannot_tokenize_defers(self):
        self._decision("cat in.txt; sh -c 'cat \"unbalanced'", "defer")

    def test_an_untracked_cwd_is_untracked_for_the_body(self):
        # A relative path gets the deny `cd - && cat passwd` does, an absolute
        # one its own verdict, and a body with neither stays clean.
        self._decision("cd - && sh -c 'cat passwd'", "deny")
        self._decision("cd - && sh -c 'cat /q447-fake-target/f'", "ask")
        self._decision("cd - && sh -c 'echo hi'", "defer")


class EvalBodyAnalysisTests(unittest.TestCase):
    """An `eval` body is checked the way a `-c` body is (Q399).

    `eval` joins its operands with spaces and runs them in this shell. Measured
    at 920e2fe4, `eval 'cat <outside>'` deferred where `bash -c` asked, and
    beside a guarded command it allowed. Targets are synthetic (repo rule);
    nothing is executed.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, mode=None):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       permission_mode=mode)
        got = out["hookSpecificOutput"]["permissionDecision"] if out else "defer"
        self.assertEqual(got, expected, f"for {cmd!r}")

    def test_an_outside_read_inside_the_body(self):
        t = "/q399-fake-target/f"
        for cmd in (f"eval 'cat {t}'",
                    f"bash -c 'eval \"cat {t}\"'",
                    f"cat in.txt; eval 'cat {t}'",
                    f"eval cat {t}",
                    f"eval -- 'cat {t}'",
                    f"command eval 'cat {t}'",
                    f"eval 'cat {t}' | head -1",
                    "cat in.txt; eval 'D=/q399-fake-target; cat $D/f'",
                    f"cat in.txt; eval 'echo `cat {t}`'",
                    f"cat in.txt; eval 'echo $(cat {t})'"):
            self._decision(cmd, "ask")

    def test_a_body_under_an_untracked_cwd_reads_as_inline_text(self):
        # The body runs where the next command would, so a relative path gets
        # the same deny `cd $X; cat f` does, and a body with none stays clean.
        for mode, clean in ((None, "allow"), ("auto", "defer")):
            self._decision("cat in.txt; cd $X; eval 'cat f'", "deny", mode)
            for cmd in ("cat in.txt; eval 'echo a' && eval 'echo b'",
                        "cat in.txt; cd $X; eval 'echo hi'"):
                self._decision(cmd, clean, mode)

    def test_a_body_past_the_depth_cap_withholds_the_allow(self):
        cmd = "cat in.txt; " + "eval " * 26 + "cat /q399-fake-target/f"
        self._decision(cmd, "defer")
        self._decision(cmd, "deny", mode="auto")


class PeelWrappersTests(unittest.TestCase):
    """`peel_wrappers` finds the command behind a wrapper by its grammar (Q219).

    Each spelling was driven on bash 5.3.15 against GNU coreutils 9.11 and the
    macOS `env`, except GNU `xargs`'s `-i` and `-a`, which are from its manual.
    """

    def peel(self, cmd):
        return guard.peel_wrappers(shlex.split(cmd))

    def assertRuns(self, cmd, argv, opaque=False):
        p = self.peel(cmd)
        self.assertEqual(p.argv, argv, cmd)
        self.assertEqual(p.opaque, opaque, cmd)

    def test_each_wrapper_and_its_value_spellings(self):
        cat = ["cat", "f"]
        for cmd in ("env cat f", "/usr/bin/env cat f", "nohup cat f",
                    "nice cat f", "nice -n5 cat f", "nice -n 5 cat f",
                    "nice -5 cat f", "nice --5 cat f", "nice --adjustment=5 cat f",
                    "timeout 5 cat f", "timeout -k5 10 cat f",
                    "timeout -k 5 10 cat f", "timeout --kill-after=5 10 cat f",
                    "timeout --kill-after 5 10 cat f", "timeout --ki=5 10 cat f",
                    "timeout -sKILL 5 cat f", "timeout -vk 5 10 cat f",
                    "timeout -fv -sKILL 5 cat f", "stdbuf -oL -eL cat f",
                    "stdbuf --output=L cat f", "setsid -fw cat f",
                    "ionice -c3 cat f", "time cat f", "time -o log cat f",
                    "command cat f", "command -p cat f", "builtin cat f",
                    "exec cat f", "exec -a name cat f", "exec -cl cat f"):
            self.assertRuns(cmd, cat)

    def test_end_of_options(self):
        for cmd in ("env -- cat f", "nice -- cat f", "timeout -- 5 cat f",
                    "nohup -- cat f"):
            self.assertRuns(cmd, ["cat", "f"])

    def test_env_operands_and_flags(self):
        # env(1) assigns from any operand holding `=`, whatever bash would make
        # of the name (Q218).
        for cmd in ("env A=1 cat f", "env 'a b=c' cat f", "env FOO[0]=x cat f",
                    "env 1=x cat f", "env - cat f", "env -iu FOO cat f",
                    "env -i0v cat f", "env -S 'cat f'", "env -S'cat f'",
                    "env --split-string='cat f'", "env -S 'A=1 cat' f"):
            self.assertRuns(cmd, ["cat", "f"])

    def test_env_chdir_is_recorded_in_order(self):
        p = self.peel("env -C a --chdir=b cat f")
        self.assertEqual((p.argv, p.chdirs), (["cat", "f"], ["a", "b"]))

    def test_nested_wrappers(self):
        self.assertRuns("nice nohup env A=1 timeout 5 cat f", ["cat", "f"])
        self.assertTrue(self.peel("env cat f").external)
        self.assertFalse(self.peel("command builtin cd d").external)

    def test_xargs_appends_its_input(self):
        for cmd in ("xargs cat f", "xargs -0r cat f", "xargs -0n1 cat f",
                    "xargs -I{} cat f", "xargs -i cat f", "xargs -i{} cat f",
                    "xargs -- cat f"):
            p = self.peel(cmd)
            self.assertEqual((p.argv, p.opaque, p.appends),
                             (["cat", "f"], True, True), cmd)

    def test_files_the_wrapper_opens(self):
        self.assertEqual(self.peel("time -o log make").files,
                         [("log", False, 0)])
        self.assertEqual(self.peel("xargs --arg-file=list cat").files,
                         [("list", True, 0)])
        self.assertEqual(self.peel("env -C d time --output=log make").files,
                         [("log", False, 1)])

    def test_a_wrapper_that_runs_nothing(self):
        for cmd in ("command -v cat f", "command -V cat", "ionice -p 1 cat f",
                    "timeout --help cat f", "env --version", "env", "nohup",
                    "timeout -k"):
            self.assertRuns(cmd, [])

    def test_lost_grammar_is_never_guessed_past(self):
        # A flag outside the row, or a word the shell rewrites, could take any
        # number of the words after it -- so the command is the first later
        # word naming one the hook judges, and the peel is marked opaque.
        for cmd in ("timeout --bogus 5 cat f", "timeout -Z 5 cat f",
                    "timeout $T cat f", "nice -n $N cat f", "env $OPTS cat f",
                    "timeout --verbose=1 5 cat f"):
            self.assertRuns(cmd, ["cat", "f"], opaque=True)
        # env splits `-S` by its own escape rules, so the scan reads the words.
        self.assertRuns("env -S 'cat \\f'", ["cat", "\\f"], opaque=True)
        # And it expands `${VAR}` there itself, so the value is the command.
        self.assertRuns("env -S 'cat ${HOME}/f'", ["cat", "${HOME}/f"],
                        opaque=True)

    def test_a_lost_env_flag_may_have_been_a_chdir(self):
        self.assertEqual(self.peel("env --bogus cat f").chdirs, [None])
        self.assertEqual(self.peel("env -C \"$D\" cat f").chdirs, [None])
        # Past the options, an assignment cannot move the cwd.
        self.assertEqual(self.peel('env A="$X" cat f').chdirs, [])

    def test_privilege_and_scheduling_wrappers(self):
        # Q236. A value-taking option swallows the next word, so a wrong arity
        # reads the value as the command; each operand-taking wrapper skips
        # exactly its operand. Grammars from sudo 1.9.17p2's usage, macOS
        # caffeinate(8), util-linux 2.41.2 source, and OpenBSD doas(1).
        cat = ["cat", "f"]
        for cmd in ("sudo cat f", "sudo -u root cat f", "sudo -uroot cat f",
                    "sudo --user root cat f", "sudo --us=root cat f",
                    "sudo -nu root cat f", "sudo -g wheel -C 5 -T 9 cat f",
                    "sudo -p pw -E -k cat f", "sudo -u root -- cat f",
                    "sudo A=1 'a b=c' cat f", "sudo -s cat f",
                    "doas cat f", "doas -u root cat f", "doas -nuroot cat f",
                    "doas -a style cat f", "doas -- cat f",
                    "caffeinate cat f", "caffeinate -t 5 cat f",
                    "caffeinate -it5 cat f", "caffeinate -w 123 -dim cat f",
                    "chrt 1 cat f", "chrt -r 5 cat f", "chrt -o 0 cat f",
                    "chrt --rr 5 cat f", "chrt -T 100 -d 0 cat f",
                    "chrt -R -- 5 cat f", "taskset 1 cat f",
                    "taskset -c 0-3 cat f", "taskset --cpu-list 0 cat f",
                    "taskset 0x3 cat f", "flock l cat f", "flock -w 5 l cat f",
                    "flock -w5 l cat f", "flock -xn -E 3 l cat f",
                    "flock --timeout 5 l cat f", "flock --wait=5 l cat f",
                    "flock -- l cat f"):
            self.assertRuns(cmd, cat)

    def test_sudo_takes_no_assignment_that_starts_a_path(self):
        # sudo's `is_envar`: a word starting with `/` is the command.
        self.assertRuns("sudo /bin/a=b f", ["/bin/a=b", "f"])

    def test_privilege_and_scheduling_modes_that_run_nothing(self):
        for cmd in ("sudo -l cat f", "sudo -lU bob cat f", "sudo -U bob cat f",
                    "sudo -v cat f", "sudo -K cat f", "sudo -V cat f",
                    "sudo --list cat f", "sudo -u root -l cat f", "sudo",
                    "doas -L cat f", "doas -s cat f", "caffeinate",
                    "chrt -p 5 123", "chrt -m cat f", "chrt --pid 5 123",
                    "taskset -p 1 123", "taskset -pc 0 123", "taskset 1",
                    "flock 9", "flock -u 9", "flock l -c", "flock l -c a b"):
            self.assertRuns(cmd, [])

    def test_sudo_moves_or_hides_the_cwd(self):
        p = self.peel("sudo -D d --chdir=e cat f")
        self.assertEqual((p.argv, p.chdirs), (["cat", "f"], ["d", "e"]))
        # `-i` runs a login shell, which starts in the target user's home.
        self.assertEqual(self.peel("sudo -i cat f").chdirs, [None])
        self.assertEqual(self.peel("sudo --login cat f").chdirs, [None])
        # Under `-R` no path means what it says, so nothing is vouched for.
        self.assertRuns("sudo -R /r cat f", ["cat", "f"], opaque=True)

    def test_files_the_privilege_wrappers_open(self):
        # `sudo -e` edits its operands; `flock` creates its lock file;
        # `doas -C` reads a config file and then exits.
        p = self.peel("sudo -u root -e a b")
        self.assertEqual((p.argv, p.files), ([], [("a", False, 0),
                                                  ("b", False, 0)]))
        self.assertEqual(self.peel("flock -w 5 l cat f").files,
                         [("l", False, 0)])
        p = self.peel("doas -C conf cat f")
        self.assertEqual((p.argv, p.files), ([], [("conf", True, 0)]))

    def test_flock_c_runs_a_shell_string(self):
        for cmd in ("flock l -c 'cat f'", "flock -n l --command 'cat f'"):
            self.assertRuns(cmd, ["sh", "-c", "cat f"])

    def test_chrt_skips_only_a_numeric_priority(self):
        # A word that is no priority is not skipped, so the command it starts
        # is judged rather than read as chrt's operand.
        self.assertRuns("chrt -o cat f", ["cat", "f"])

    def test_sudo_h_names_a_host_and_runs_what_follows_it(self):
        # sudo 1.8.8 through 1.9.17 takes a plain word after `-h` as the host
        # and runs the command after it (CVE-2025-32462), so the command is
        # judged rather than the host (Q158). The help form reads the same way
        # here, which judges a command that never runs.
        for cmd in ("sudo -h host cat f", "sudo -hhost cat f",
                    "sudo --host host cat f", "sudo -u bob -h host cat f"):
            self.assertRuns(cmd, ["cat", "f"])
        self.assertRuns("sudo -h cat f", ["f"])

    def test_a_lost_privilege_wrapper_is_never_guessed_past(self):
        for cmd in ("sudo -h $H cat f", "sudo -Z cat f",
                    "sudo -u $U cat f", "sudo $OPT cat f", "sudo A=$X cat f",
                    "doas -Z cat f", "caffeinate -h cat f", "chrt $P cat f",
                    "taskset $M cat f", "flock $L cat f", "flock -h l cat f"):
            self.assertRuns(cmd, ["cat", "f"], opaque=True)


class WrappedCommandTests(unittest.TestCase):
    """A guarded command behind a wrapper gets its bare decision (Q219).

    Measured at 442c86e, every `ask` row below came back silent: the wrapper
    took the command head and the `SPEC` lookup missed. The two `cd` rows came
    back `allow`, because the `cd` was never tracked. Targets are synthetic
    (repo rule); nothing here is ever executed.
    """

    WRAPPED = ("env cat /q219-fake-target", "env A=1 cat /q219-fake-target",
               "nohup cat /q219-fake-target", "nice cat /q219-fake-target",
               "timeout 5 cat /q219-fake-target",
               "command cat /q219-fake-target",
               "stdbuf -o0 cat /q219-fake-target",
               "xargs cat /q219-fake-target",
               "exec cat /q219-fake-target",
               "/usr/bin/time cat /q219-fake-target",
               "nohup cp in.txt /q219-fake-target",
               "timeout --bogus 5 cat /q219-fake-target")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        os.mkdir(os.path.join(self.workspace, "sub"))
        for name in ("in.txt", os.path.join("sub", "in.txt")):
            with open(os.path.join(self.workspace, name), "w") as f:
                f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, permission_mode=None, escalate=None):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       permission_mode=permission_mode,
                       env_extra={"WORKSPACE_GUARD_ESCALATE": escalate})
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"],
                         expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_an_outside_operand_behind_a_wrapper_asks(self):
        for cmd in self.WRAPPED:
            self.assertIn("/q219-fake-target", self._decision(cmd, "ask"), cmd)

    def test_an_in_workspace_command_behind_a_wrapper_allows(self):
        for cmd in ("env cat in.txt", "nohup cat in.txt",
                    "timeout 5 grep x in.txt", "env -C sub cat in.txt"):
            self._decision(cmd, "allow")

    def test_a_wrapped_cd_moves_only_when_the_shell_runs_it(self):
        # `command` and `builtin` run the shell's own `cd`; `env cd` runs a
        # separate program, which moves nothing the next command sees.
        self._decision("command cd / && cat q219-fake-target", "ask")
        self._decision("builtin cd / && cat q219-fake-target", "ask")
        self._decision("env cd / && cat in.txt", "allow")
        # The same holds where the read is a substitution body.
        self._decision('command cd / && echo "$(cat q219-fake-target)"', "ask")
        self._decision('builtin cd / && echo `cat q219-fake-target`', "ask")
        self._decision('env cd / && echo "$(cat in.txt)"', "defer")

    def test_env_chdir_moves_the_command_it_runs(self):
        self._decision("env -C / cat q219-fake-target", "ask")
        self._decision('env -C "$D" cat in.txt', "deny")

    def test_a_file_the_wrapper_opens_is_checked(self):
        # The path, not the keyword: bash's `time` takes no `-o`.
        self._decision("/usr/bin/time -o /q219-fake-target make", "ask")
        self._decision("xargs -a /q219-fake-target cat", "ask")

    def test_privilege_and_scheduling_wrappers_are_read_through(self):
        # Q236: every one of these deferred at b76477a, outside path or not.
        for cmd in ("sudo -u root cat /q219-fake-target",
                    "doas -u root cat /q219-fake-target",
                    "caffeinate -t 5 cat /q219-fake-target",
                    "chrt -r 5 cat /q219-fake-target",
                    "taskset -c 0 cat /q219-fake-target",
                    "flock -w 5 l cat /q219-fake-target",
                    "flock l -c 'cat /q219-fake-target'",
                    "sudo sh -c 'cat /q219-fake-target'",
                    "sudo -D / cat q219-fake-target",
                    "sudo -e /q219-fake-target",
                    "flock /q219-fake-target true",
                    "doas -C /q219-fake-target true"):
            self.assertIn("q219-fake-target", self._decision(cmd, "ask"), cmd)
        for cmd in ("sudo -u root cat in.txt", "doas cat in.txt",
                    "caffeinate -i cat in.txt", "chrt -f 10 cat in.txt",
                    "taskset 0x3 cat in.txt", "flock -n l cat in.txt",
                    "sudo -D sub cat in.txt"):
            self._decision(cmd, "allow")
        # A home the hook cannot know, a chroot, and a mode running nothing.
        self._decision("sudo -i cat in.txt", "deny")
        for cmd in ("sudo -R /r cat in.txt", "sudo -l cat /q219-fake-target",
                    "chrt -p 5 123", "taskset -p 1 123"):
            self._decision(cmd, "defer")

    def test_a_wrapped_kill_is_judged(self):
        self._decision("timeout 5 pkill node", "deny")

    def test_xargs_input_withholds_allow_and_escalates(self):
        # Its operands arrive on stdin, so the hook cannot vouch. Where a defer
        # runs it escalates the way a `sh -c` body does; `off` restores it.
        for cmd in ("xargs cat in.txt", "git ls-files | xargs grep foo"):
            self._decision(cmd, "defer")
            reason = self._decision(cmd, "deny", permission_mode="auto")
            self.assertIn("an `xargs`, or a wrapper flag", reason)
            self._decision(cmd, "deny", permission_mode="bypassPermissions")
            self._decision(cmd, "defer", permission_mode="auto", escalate="off")

    def test_env_split_string_expansion_keeps_the_command(self):
        # Both `env`s expand `${HOME}` inside `-S` and run the `cat`.
        self._decision("env -S 'cat ${HOME}/q219-fake-target'", "deny")

    def test_xargs_running_an_unjudged_command_does_not_suppress(self):
        # The hidden operands go to `echo`, which reads no file, so `allow`
        # still speaks for the clean `cat` beside it. In `auto` and
        # `bypassPermissions` a suppression would escalate to a deny, so the
        # defer Q407 leaves there shows none fired.
        for mode, want in ((None, "allow"), ("auto", "defer"),
                           ("bypassPermissions", "defer")):
            self._decision("cat in.txt; ls | xargs -n1 echo", want,
                           permission_mode=mode)

    def test_the_wrapper_label_does_not_mask_a_kill(self):
        reason = self._decision("cat in.txt; xargs cat in.txt; kill $pid",
                                "deny", permission_mode="auto")
        self.assertIn("`kill`, which signals a process the hook cannot judge",
                      reason)


class FindPartsTests(unittest.TestCase):
    """`find_parts` splits a `find` into what it touches (Q237)."""

    def test_starts_commands_and_terminators(self):
        fp = guard.find_parts(["find", "a", "b", "-name", "x", "-exec", "cat",
                               "{}", ";", "-execdir", "grep", "p", "{}", "+"])
        self.assertEqual(fp.starts, ["a", "b"])
        self.assertEqual(fp.commands, [(["cat", "{}"], False, False),
                                       (["grep", "p", "{}"], True, True)])

    def test_a_plus_ends_the_command_only_after_a_brace_pair(self):
        # Both finds read `+` elsewhere as an argument, measured on BSD find
        # (macOS) and GNU findutils 4.10.0.
        fp = guard.find_parts(["find", ".", "-exec", "echo", "+", "{}", "+"])
        self.assertEqual(fp.commands, [(["echo", "+", "{}"], False, True)])

    def test_no_start_point_is_the_cwd(self):
        self.assertEqual(guard.find_parts(["find", "-name", "x"]).starts, ["."])

    def test_options_ahead_of_the_starts(self):
        self.assertEqual(guard.find_parts(["find", "-L", "-D", "tree", "-O2",
                                           "a", "-print"]).starts, ["a"])
        # BSD's `-f PATH`, separate or attached, is a start.
        self.assertEqual(guard.find_parts(["find", "-f", "a", "-fb"]).starts,
                         ["a", "b"])
        self.assertEqual(guard.find_parts(["find", "-follow"]).starts, ["."])

    def test_files_find_opens_itself(self):
        fp = guard.find_parts(["find", "a", "-delete", "-fprint", "o",
                               "-fprintf", "p", "%p"])
        self.assertTrue(fp.deletes)
        self.assertEqual(fp.writes, ["o", "p"])
        fp = guard.find_parts(["find", "-files0-from", "list"])
        self.assertTrue(fp.opaque)
        self.assertEqual((fp.starts, fp.reads), ([], ["list"]))


class FindExecTests(unittest.TestCase):
    """A command `find` runs is judged, and `{}` stands for its start points
    (Q237).

    Measured at 26962b0, every `ask` and `deny` row below came back `defer`:
    `find` is not in `SPEC`, so neither its start points nor the command its
    `-exec` runs were looked at. `{}` is substituted at runtime, so it is
    never resolved as a literal; it is replaced by each start point, since
    each match is one or sits under one. Targets are synthetic (repo rule);
    nothing here is executed.
    """

    TARGET = "/q237-fake-target"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        os.mkdir(os.path.join(self.workspace, "sub"))
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, permission_mode=None):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       permission_mode=permission_mode)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {cmd!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"],
                         expected, f"expected {expected!r} for {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_an_outside_operand_in_the_command_asks(self):
        for primary in ("-exec", "-execdir", "-ok", "-okdir"):
            for end in ("\\;", "{} +"):
                cmd = f"find . {primary} cat {self.TARGET} {end}"
                self.assertIn(self.TARGET, self._decision(cmd, "ask"), cmd)

    def test_braces_under_an_outside_start_ask(self):
        for primary in ("-exec", "-execdir", "-ok", "-okdir"):
            for end in ("\\;", "+"):
                cmd = f"find {self.TARGET} -name f {primary} cat {{}} {end}"
                self.assertIn(self.TARGET, self._decision(cmd, "ask"), cmd)

    def test_braces_inside_a_word_are_substituted(self):
        # `X{}Y` became `Xa/b/fY` on both finds.
        self._decision(f"find {self.TARGET} -exec cat {{}}/x \\;", "ask")
        self._decision("find . -exec cat X{}Y \\;", "defer")

    def test_braces_under_an_unreadable_start_deny(self):
        self._decision('find "$D" -exec cat {} \\;', "deny")

    def test_every_start_is_a_candidate(self):
        self._decision(f"find sub {self.TARGET} -exec cat {{}} \\;", "ask")
        self._decision(f"find sub {self.TARGET} -exec cat {{}} +", "ask")

    def test_in_workspace_runs_stay_as_they_were(self):
        # The command is read at one remove, as a `sh -c` body is, so a clean
        # one adds no `allow` of its own and takes none away from a neighbour.
        for cmd in ("find . -name '*.txt' -exec grep hello {} +",
                    "find sub -execdir cat {} \\;", "find . -delete",
                    "find . -execdir cat in.txt \\;"):
            self._decision(cmd, "defer")
        self._decision("cat in.txt; find . -exec cat {} \\;", "allow")

    def test_execdir_resolves_from_the_start_points_parent(self):
        # GNU findutils runs `-execdir` on a start point from the directory
        # part of its spelling, so a start that IS the workspace reads beside
        # it. That parent is host temp here, which denies rather than asks.
        out = run_hook(f"find {sh(self.workspace)} -execdir cat foo \\;",
                       self.workspace, project_dir=self.workspace)
        self.assertIn(os.path.join(os.path.dirname(self.workspace), "foo"),
                      out["hookSpecificOutput"]["permissionDecisionReason"])
        # BSD find runs it from find's own cwd instead, the only candidate
        # outside the workspace here.
        sub = sh(os.path.join(self.workspace, "sub"))
        reason = self._decision(f"cd /q237 && find {sub} -execdir cat foo \\;",
                                "ask")
        self.assertIn(os.path.join("q237", "foo"), reason)
        self._decision(f"find {sub} -execdir cat foo \\;", "defer")
        out = run_hook("find sub -execdir cat ../../x \\;", self.workspace,
                       project_dir=self.workspace)
        self.assertIn(out["hookSpecificOutput"]["permissionDecision"],
                      ("ask", "deny"))

    def test_files_find_writes(self):
        self._decision(f"find {self.TARGET} -delete", "ask")
        self._decision(f"find . -fprint {self.TARGET}", "ask")
        self._decision(f"find . -fls {self.TARGET}", "ask")

    def test_hidden_start_points_withhold_allow(self):
        self._decision(f"find -files0-from {self.TARGET} -exec cat {{}} \\;",
                       "ask")
        self._decision("cat in.txt; find -files0-from list -exec cat {} \\;",
                       "defer")
        reason = self._decision("cat in.txt; find -files0-from list -delete",
                                "deny", permission_mode="auto")
        self.assertIn("a wrapper flag", reason)

    def test_the_command_is_judged_whole(self):
        self._decision(f"find . -exec env cat {self.TARGET} \\;", "ask")
        self._decision(f"find . -exec sh -c 'cat {self.TARGET}' \\;", "ask")
        self._decision("find . -exec pkill node \\;", "deny")
        self._decision(f"timeout 5 find {self.TARGET} -exec cat {{}} \\;", "ask")
        # A lost wrapper grammar resumes at the `find`, not the `cat` in it.
        self._decision(f"timeout --bogus 5 find {self.TARGET} -exec cat {{}} \\;",
                       "ask")

    def test_bsd_start_flag_and_untracked_cwd(self):
        self._decision(f"find -f {self.TARGET} -exec cat {{}} \\;", "ask")
        self._decision("cd - && find . -exec cat {} \\;", "deny")


class ShortScratchE2ETests(unittest.TestCase):
    """The short scratch layout, ``<tmp_root>/s/<n>/scratchpad``, names no
    session, so ownership comes from the transcript's `environment` records and
    every other session's scratchpad is denied for reads and writes alike.

    Plants pid-tagged folders under the real Claude temp root, since the hook
    computes the root itself; cleaned up in tearDown. The transcript is a temp
    file the test writes."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")
        self.short = os.path.join(guard.claude_tmp_root(), "s")
        tag = "guardtest%d" % os.getpid()
        self.own_dir = os.path.join(self.short, tag + "own")
        self.old_dir = os.path.join(self.short, tag + "old")
        self.other_dir = os.path.join(self.short, tag + "other")
        self.own = os.path.join(self.own_dir, "scratchpad")
        self.old = os.path.join(self.old_dir, "scratchpad")
        self.other = os.path.join(self.other_dir, "scratchpad")
        for d in (self.own, self.other):
            os.makedirs(d, exist_ok=True)
        self.transcript = os.path.join(self.workspace, "t.jsonl")
        self._write_transcript([self.own])

    def tearDown(self):
        self._tmp.cleanup()
        for d in (self.own_dir, self.old_dir, self.other_dir):
            shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    def _env_record(path):
        return json.dumps({"type": "attachment", "attachment": {
            "type": "environment",
            "snapshot": {"scratchpadDirectory": path}}})

    def _write_transcript(self, scratchpads, extra=()):
        with open(self.transcript, "w") as f:
            for line in list(extra) + [self._env_record(p)
                                       for p in scratchpads]:
                f.write(line + "\n")

    def _expect(self, cmd, expected, transcript=True, **kw):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       session_id="11111111-2222-3333-4444-555555555555",
                       transcript_path=self.transcript if transcript else None,
                       **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"{cmd!r}: {out!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_own_scratchpad_read_and_write_allowed(self):
        f = os.path.join(self.own, "x.log")
        self._expect(f"cat {sh(f)}", "allow")
        self._expect(f"cat in.txt > {sh(f)}", "allow")

    def test_earlier_run_scratchpad_is_still_own(self):
        # A resumed session records a second scratchpad; both are its own.
        self._write_transcript([self.old, self.own])
        self._expect(f"cat {sh(os.path.join(self.old, 'x'))}", "allow")

    def test_other_scratchpad_read_denied(self):
        reason = self._expect(f"cat {sh(os.path.join(self.other, 'x'))}",
                              "deny")
        self.assertIn("SendMessage", reason)
        self.assertNotIn("write to", reason)

    def test_other_scratchpad_write_denied_names_own(self):
        reason = self._expect(
            f"cp ./in.txt {sh(os.path.join(self.other, 'x'))}", "deny")
        self.assertIn(self.own, reason)
        self.assertIn("this session's own scratchpad", reason)

    def test_no_transcript_denies_own_path(self):
        # Without a transcript nothing proves ownership, so the deny holds.
        self._expect(f"cat {sh(os.path.join(self.own, 'x'))}", "deny",
                     transcript=False)

    def test_escaped_key_in_tool_output_is_not_a_record(self):
        # A tool result that prints a record is a string inside JSON; its key
        # is escaped and must not grant the path it names.
        fake = json.dumps({"type": "user", "toolUseResult":
                           self._env_record(self.other)})
        self._write_transcript([self.own], extra=[fake])
        self._expect(f"cat {sh(os.path.join(self.other, 'x'))}", "deny")

    def test_override_downgrades_to_ask(self):
        self._expect(f"cat {sh(os.path.join(self.other, 'x'))}", "ask",
                     env_extra={"WORKSPACE_GUARD_OVERRIDE": "seeding a worker"})

    def test_copy_out_of_other_scratchpad_names_sharing_routes(self):
        # A cp source is judged as a write, so the read flag never reaches the
        # reason; the sharing routes have to be there anyway.
        reason = self._expect(
            f"cp {sh(os.path.join(self.other, 'x'))} ./x", "deny")
        self.assertIn("SendMessage", reason)

    def test_outside_ask_never_reads_the_transcript(self):
        # Naming the scratchpad reads the transcript; only a host-temp hit
        # uses that name, so nothing else may pay for it.
        def boom(_path):
            raise AssertionError("transcript read for a non-host-temp reason")
        real = guard.transcript_scratchpads
        guard.transcript_scratchpads = boom
        try:
            ctx = guard.Ctx(
                proj=self.workspace, cwd=self.workspace, session_id="",
                session_tmp_root=guard.claude_tmp_root(),
                session_proj_dir=None, tmp_roots=(), tmp_allow=(),
                tmp_action="deny", read_prefixes=(), session_wt=None,
                override=None, kill_anchor=None,
                transcript_path=self.transcript)
            decision, _ = guard.decide(
                [("/q428-fake-target", "outside", None)], ctx, False)
        finally:
            guard.transcript_scratchpads = real
        self.assertEqual(decision, "ask")

    def test_newest_existing_scratchpad_is_named(self):
        # The newest record names a folder that is gone, so the older one
        # that still exists is the one to steer at.
        self._write_transcript([self.own, self.old])
        reason = self._expect(
            f"cp ./in.txt {sh(os.path.join(self.other, 'x'))}", "deny")
        self.assertIn(self.own, reason)
        self.assertNotIn(self.old, reason)


class SiblingSessionScratchE2ETests(unittest.TestCase):
    """End-to-end: another session's Claude scratch under the same project slug
    is denied for reads and writes alike, with this session's own scratchpad
    named (Q97). The same-project read exemption (#61) is gone; another
    project's scratch is denied the same way.

    Creates a synthetic ``<tmp_root>/<slug>/<session>/`` layout under the real
    Claude temp root so the hook's directory scan (claude_session_project_dir)
    can anchor on the current session; cleaned up in tearDown. The slug and both
    session ids carry os.getpid() to avoid colliding with real session dirs or
    parallel runs. No real outside paths are used as targets (repo rule)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")
        self.root = guard.claude_tmp_root()
        self.slug = "-guardtest-sibling-%d" % os.getpid()
        self.proj_dir = os.path.join(self.root, self.slug)
        # The scan anchors on the session id, not on the slug, so a sharded run
        # where two workers plant the same id under their own slugs resolves to
        # whichever listdir returns first. Both ids carry the pid for that.
        tag = "%012x" % os.getpid()
        self.current = "cccccccc-1111-2222-3333-" + tag
        self.worker = "wwwwwwww-1111-2222-3333-" + tag
        # The current session's own scratch dir (scan anchor) and a sibling
        # worker session's dir, both under the same project slug. The current
        # session gets a scratchpad/ too — it is what the cross-session deny
        # steers at, and session_scratchpad() only names one that exists.
        os.makedirs(os.path.join(self.proj_dir, self.current, "tasks"),
                    exist_ok=True)
        os.makedirs(os.path.join(self.proj_dir, self.worker, "tasks"),
                    exist_ok=True)
        self.scratchpad = os.path.join(self.proj_dir, self.current, "scratchpad")
        os.makedirs(self.scratchpad, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()
        shutil.rmtree(self.proj_dir, ignore_errors=True)

    def _sibling(self, session_id, name="out.output"):
        return os.path.join(self.proj_dir, session_id, "tasks", name)

    def _expect(self, cmd, expected, **kw):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})")
        return out

    def test_sibling_worker_tail_denied(self):
        # Once the #61 exemption: a dispatcher tailing a worker's task output.
        out = self._expect(f"tail -20 {sh(self._sibling(self.worker))}", "deny",
                           session_id=self.current)
        self.assertIn("SendMessage",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_sibling_worker_grep_denied(self):
        self._expect(f'grep -q "EXIT=" {sh(self._sibling(self.worker))}', "deny",
                     session_id=self.current)

    def test_own_session_read_allow(self):
        # Own-session scratch is allowed here too (via the per-session rule).
        self._expect(f"cat {sh(self._sibling(self.current))}", "allow",
                     session_id=self.current)

    def test_sibling_worker_cp_write_denied(self):
        # Copying INTO a sibling session's scratch is a write -> not exempt.
        self._expect(f"cp ./in.txt {sh(self._sibling(self.worker))}", "deny",
                     session_id=self.current)

    def test_redirect_into_sibling_worker_denied(self):
        # Redirect targets pass is_read=False, so they stay guarded.
        self._expect(f"cat in.txt > {sh(self._sibling(self.worker))}", "deny",
                     session_id=self.current)

    def test_rm_sibling_worker_denied(self):
        self._expect(f"rm {sh(self._sibling(self.worker))}", "deny",
                     session_id=self.current)

    def test_deny_names_this_sessions_scratchpad(self):
        # The whole point of the category: the reason carries the path to use,
        # so the agent rewrites it instead of the operator answering a prompt.
        out = self._expect(f"cp ./in.txt {sh(self._sibling(self.worker))}",
                           "deny", session_id=self.current)
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(self.scratchpad, reason)
        self.assertIn("this session's own scratchpad", reason)

    def test_deny_falls_back_when_no_scratchpad_exists(self):
        # Steering at a scratchpad that isn't there trades a deny for a "no
        # such file or directory", so the repo-local dir is named instead.
        shutil.rmtree(self.scratchpad, ignore_errors=True)
        out = self._expect(f"cp ./in.txt {sh(self._sibling(self.worker))}",
                           "deny", session_id=self.current)
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertNotIn(self.scratchpad, reason)
        self.assertIn("./tmp/", reason)

    def test_override_downgrades_cross_session_write_to_ask(self):
        # A dispatcher deliberately seeding a worker's scratch says so.
        out = self._expect(f"cp ./in.txt {sh(self._sibling(self.worker))}",
                           "ask", session_id=self.current,
                           env_extra={"WORKSPACE_GUARD_OVERRIDE":
                                      "seeding a worker"})
        self.assertIn("seeding a worker",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_bypass_reason_promises_no_prompt(self):
        # Q333: with or without the override, bypass denies.
        for env in ({"WORKSPACE_GUARD_OVERRIDE": None},
                    {"WORKSPACE_GUARD_OVERRIDE": "seeding a worker"}):
            with self.subTest(env=env):
                out = self._expect(
                    f"cp ./in.txt {sh(self._sibling(self.worker))}", "deny",
                    session_id=self.current, env_extra=env,
                    permission_mode="bypassPermissions")
                assert_no_prompt_promise(
                    self, out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_no_session_id_denied(self):
        # Without session_id nothing proves any scratch is this session's.
        self._expect(f"tail -20 {sh(self._sibling(self.worker))}", "deny")

    def test_cross_project_session_denied(self):
        # A different project slug is denied the same way.
        other_proj = os.path.join(self.root, "-guardtest-other-%d" % os.getpid())
        other_path = os.path.join(other_proj, self.worker, "tasks", "out.output")
        try:
            os.makedirs(os.path.dirname(other_path), exist_ok=True)
            self._expect(f"cat {sh(other_path)}", "deny", session_id=self.current)
        finally:
            shutil.rmtree(other_proj, ignore_errors=True)

    def test_sibling_symlink_escape_still_blocked(self):
        # The ln-staging defense runs before the sibling-read exemption: a link
        # inside the sibling scratch pointing outside is still flagged. Since
        # Q80 the `ln` also answers for its own operands, and creating that
        # link is a write into a sibling's scratch — so the verdict is the
        # cross-session `deny` rather than the staged read's `ask`.
        link = self._sibling(self.worker, "link")
        out = self._expect(
            f"ln -s /q61-fake-target {sh(link)} && cat {sh(link)}", "deny",
            session_id=self.current)
        self.assertIn(link,
                      out["hookSpecificOutput"]["permissionDecisionReason"])


class InstalledReadTreesE2ETests(unittest.TestCase):
    """Q311: bundled skills and the desktop app's side-session notes are exempt
    for reads, and a notes run folder for writes too. Builds a fake home under the real one, so a path that is NOT
    exempt reads as an outside ``ask`` rather than a host-temp deny."""

    def setUp(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertTrue(home and os.path.isdir(home))
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(base, "ws")
        os.mkdir(self.workspace)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("x\n")
        self.home = os.path.join(base, "home")
        self.notes = os.path.join(self.home, "Library", "Application Support",
                                  "Claude", "side-session-notes")
        self.run_dir = os.path.join(self.notes, "family")
        os.makedirs(os.path.join(self.run_dir, "sub"))
        self.env = {"HOME": self.home, "USERPROFILE": self.home}

    def tearDown(self):
        self._tmp.cleanup()

    def _expect(self, cmd, expected, tool_name=None, **env):
        out = run_hook(cmd, self.workspace, env_extra=dict(self.env, **env),
                       tool_name=tool_name)
        if expected is None:
            self.assertIsNone(out, f"expected a defer for: {cmd!r}")
            return
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})")

    def test_side_session_notes_read_allowed(self):
        self._expect(f"cat {sh(os.path.join(self.notes, 'family', 'n.md'))}",
                     "allow")

    def _run_path(self, *parts):
        return sh(os.path.join(self.run_dir, *parts))

    def _file_tool(self, tool, path):
        """The decision for a native file tool on ``path``, None on a defer."""
        env = dict(os.environ, CLAUDE_PROJECT_DIR=self.workspace, **self.env)
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        r = subprocess.run(
            [sys.executable, str(SCRIPT)], capture_output=True, text=True,
            input=json.dumps({"tool_name": tool, "cwd": self.workspace,
                              "tool_input": {key: path}}), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        if not r.stdout.strip():
            return None
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_notes_run_folder_write_allowed(self):
        n = self._run_path("n.md")
        for cmd in (f"cp ./in.txt {n}", f"echo x > {n}; cat in.txt",
                    f"cat in.txt >> {n}", f"cat in.txt | tee {n}",
                    f"rm {n}", f"rm -rf {n}", f"sed -i.bak s/a/b/ {n}",
                    f"mv ./in.txt {n}",
                    f"rm -rf {self._run_path('sub')}",
                    f"cp ./in.txt {self._run_path('sub', '..', 'n.md')}",
                    f"cd {sh(self.run_dir)} && echo x > n.md && cat n.md"):
            with self.subTest(cmd=cmd):
                self._expect(cmd, "allow")

    def test_copy_into_notes_run_folder_allowed(self):
        run = sh(self.run_dir)
        with open(os.path.join(self.workspace, "b.txt"), "w") as f:
            f.write("x\n")
        for cmd in (f"cp ./in.txt {run}", f"cp ./in.txt {run}/",
                    f"cp ./in.txt ./b.txt {run}/", f"mv ./in.txt {run}",
                    f"cp -t {run} ./in.txt ./b.txt",
                    f"S=.; cp $S/in.txt {run}/",
                    f"cd {run} && cp {sh(os.path.join(self.workspace, 'in.txt'))} ."):
            with self.subTest(cmd=cmd):
                self._expect(cmd, "allow")

    def test_copy_into_notes_run_folder_still_asks(self):
        run = sh(self.run_dir)
        away = os.path.join(self.home, "elsewhere")
        os.mkdir(away)
        os.symlink(os.path.join(away, "f"), os.path.join(self.run_dir, "l.txt"))
        os.symlink(away, os.path.join(self.notes, "linked-run"))
        with open(os.path.join(self.workspace, "l.txt"), "w") as f:
            f.write("x\n")
        for cmd in (
                f"cp ./l.txt {run}/",                 # lands on a link out
                f"cp ./in.txt ./l.txt {run}/",
                f"cp -T ./in.txt {run}",              # replaces the folder
                f"mv --no-target-directory ./d {run}",
                f"cp ./*.txt {run}/",                 # names the hook cannot see
                f"cp -R ./ {run}/",
                f"cp ./in.txt {sh(self.notes)}/",     # a file beside the runs
                f"cp ./in.txt {sh(os.path.join(self.notes, 'no-such-run'))}",
                f"cp ./in.txt {sh(os.path.join(self.notes, 'linked-run'))}/",
                f"cp ./in.txt {sh(self.notes + '-old')}/",
                f"mv {run} ./here",                   # the folder as a source
                f"cp {run}",
                f"rm -rf {run}/"):
            with self.subTest(cmd=cmd):
                self._expect(cmd, "ask")
        self._expect(f"ln -s {sh(away)} {self._run_path('in.txt')} "
                     f"&& cp ./in.txt {run}/", "ask")

    def test_notes_run_folder_file_tools_defer(self):
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            with self.subTest(tool=tool):
                self.assertIsNone(
                    self._file_tool(tool, os.path.join(self.run_dir, "n.md")))

    def test_notes_run_folder_powershell_write_allowed(self):
        n = ps(os.path.join(self.run_dir, "n.md"))
        for cmd in (f"Set-Content -Path {n} -Value x",
                    f"Copy-Item ./in.txt {n}", f"Remove-Item {n}"):
            with self.subTest(cmd=cmd):
                self._expect(cmd, "allow", tool_name="PowerShell")

    def test_notes_root_and_run_folder_writes_ask(self):
        for path in (self.notes, self.run_dir, self.run_dir + os.sep,
                     os.path.join(self.run_dir, "sub", ".."),
                     os.path.join(self.run_dir, "..", "family"),
                     os.path.join(self.run_dir, ".."),
                     os.path.join(self.run_dir, "..", "..", "n.md"),
                     os.path.join(self.notes, "loose.md"),
                     os.path.join(self.notes, "no-such-run", "n.md")):
            with self.subTest(path=path):
                self._expect(f"rm -rf {sh(path)}", "ask")
                self._expect(f"Remove-Item -Recurse {ps(path)}", "ask",
                             tool_name="PowerShell")
                self.assertEqual(self._file_tool("Write", path), "ask")
        self._expect(f"mv {sh(self.run_dir)} ./here", "ask")
        self._expect(f"find {sh(self.run_dir)} -delete", "ask")

    def test_notes_pattern_write_asks(self):
        # bash expands each of these into a run folder, or into something in
        # one that realpath never saw.
        for tail in ("/*", "/*/", "/fam*", "/*/n.md", "/family/*",
                     "/family/**", "/family/[n].md", "/family/?.md"):
            with self.subTest(tail=tail):
                self._expect(f"rm -rf {sh(self.notes)}{tail}", "ask")
        # The quoted root makes each brace word partly quoted, which the hook
        # cannot expand (Q404).
        for tail in ("/{family,other}", "/family{,/sub}", "/family/{,sub}",
                     "/family/{sub,../other}", "/family/{,../}../other"):
            with self.subTest(tail=tail):
                self._expect(f"rm -rf {sh(self.notes)}{tail}", "deny")
        for tail in ("/*", "/family/*"):
            with self.subTest(tail=tail, tool="PowerShell"):
                self._expect(f"Remove-Item -Recurse {ps(self.notes + tail)}",
                             "ask", tool_name="PowerShell")

    def test_notes_sibling_sharing_the_prefix_asks(self):
        for name in ("side-session-notes-old", "side-session-notes2"):
            path = os.path.join(os.path.dirname(self.notes), name, "family")
            os.makedirs(path)
            with self.subTest(name=name):
                n = os.path.join(path, "n.md")
                self._expect(f"cp ./in.txt {sh(n)}", "ask")
                self.assertEqual(self._file_tool("Write", n), "ask")

    def test_notes_symlink_out_asks(self):
        away = os.path.join(self.home, "elsewhere")
        os.mkdir(away)
        os.symlink(away, os.path.join(self.run_dir, "dir"))
        os.symlink(os.path.join(away, "f"), os.path.join(self.run_dir, "file"))
        os.symlink(self.notes, os.path.join(self.run_dir, "up"))
        os.symlink(away, os.path.join(self.notes, "linked-run"))
        for path in (os.path.join(self.run_dir, "dir", "n.md"),
                     os.path.join(self.run_dir, "file"),
                     os.path.join(self.run_dir, "up", "family"),
                     os.path.join(self.notes, "linked-run", "n.md")):
            with self.subTest(path=path):
                # `up/family` is the run folder, so `cp` puts `in.txt` in it.
                self._expect(f"cp ./in.txt {sh(path)}",
                             "allow" if path.endswith("family") else "ask")
                self._expect(f"cp -T ./in.txt {sh(path)}", "ask")
                self._expect(f"Copy-Item ./in.txt {ps(path)}", "ask",
                             tool_name="PowerShell")
                self.assertEqual(self._file_tool("Write", path), "ask")
        # Deleting the link touches only the entry, which is in the run folder.
        self._expect(f"rm {self._run_path('file')}", "allow")

    def test_notes_link_planted_in_the_same_call_asks(self):
        away = sh(os.path.join(self.home, "elsewhere"))
        link = self._run_path("l")
        self._expect(f"ln -s {away} {link} && echo x > {link}", "ask")
        self._expect(f"ln -s {away} {link}", "ask")
        self._expect(f"ln {away} {link}", "ask")

    def test_notes_script_is_never_vouched_for(self):
        # Forward slashes: a path run as a command is recognised by its `/`.
        s = sh(Path(self.run_dir, "s.sh").as_posix())
        self._expect(f"cp ./in.txt {s} && bash {s}", None)
        self._expect(f"cp ./in.txt {s} && {s}", None)

    def test_notes_write_beside_an_outside_write_asks(self):
        other = sh(os.path.join(self.home, "other"))
        self._expect(f"cp ./in.txt {self._run_path('n.md')} && cp ./in.txt {other}",
                     "ask")

    def test_linked_notes_root_write_asks(self):
        real = os.path.join(self.home, "elsewhere")
        os.makedirs(os.path.join(real, "family"))
        shutil.rmtree(self.notes)
        os.symlink(real, self.notes)
        self._expect(f"cp ./in.txt {self._run_path('n.md')}", "ask")

    def test_no_home_directory_exempts_nothing(self):
        with mock.patch.object(guard, "resolved_home", return_value=None):
            guard.side_session_notes_root.cache_clear()
            try:
                self.assertIsNone(guard.side_session_notes_root())
                self.assertFalse(guard.is_notes_run_path(
                    os.path.join(self.run_dir, "n.md")))
            finally:
                guard.side_session_notes_root.cache_clear()

    def test_linked_notes_root_is_not_exempt(self):
        real = os.path.join(self.home, "elsewhere")
        os.mkdir(real)
        shutil.rmtree(self.notes)
        os.symlink(real, self.notes)
        self._expect(f"cat {sh(os.path.join(real, 'n.md'))}", "ask")

    def test_go_source_is_opt_in_and_go_never_runs(self):
        # The first `go` on PATH can be any file a session wrote, so the hook
        # neither runs it nor guesses where Go lives.
        goroot = os.path.join(self.home, "goroot")
        os.makedirs(os.path.join(goroot, "src", "runtime"))
        os.mkdir(os.path.join(goroot, "bin"))
        ran = os.path.join(self.home, "go-ran")
        with open(os.path.join(goroot, "bin", "go"), "w") as f:
            f.write("#!/bin/sh\ntouch %s\n" % sh(ran))
        os.chmod(os.path.join(goroot, "bin", "go"), 0o755)
        with open(os.path.join(goroot, "bin", "go.cmd"), "w") as f:
            f.write('@type nul > "%s"\r\n' % ran)
        path = os.path.join(goroot, "bin") + os.pathsep + os.environ.get("PATH", "")
        target = sh(os.path.join(goroot, "src", "runtime", "x.go"))
        self._expect(f"cat {target}", "ask", PATH=path)
        self.assertFalse(os.path.exists(ran), "the hook ran go")
        self._expect(f"cat {target}", "allow", PATH=path,
                     WORKSPACE_GUARD_READ_ALLOW_PREFIXES=os.path.join(goroot, "src"))

    def test_bundled_skills_read_allowed_write_asks(self):
        root = os.path.join(guard.claude_tmp_root(), "bundled-skills")
        made_root = not os.path.isdir(root)
        skill = os.path.join(root, "guardtest-%d" % os.getpid())
        os.makedirs(skill, exist_ok=True)
        try:
            target = sh(os.path.join(skill, "SKILL.md"))
            self._expect(f"cat {target}", "allow")
            self._expect(f"cp ./in.txt {target}", "ask")
        finally:
            shutil.rmtree(root if made_root else skill, ignore_errors=True)


class LiteralAssignmentValueTests(unittest.TestCase):
    """Purity check for assignment RHS values (issue 58)."""

    def test_plain_relative_path_pure(self):
        self.assertEqual(guard.literal_assignment_value("sub/x.txt"), "sub/x.txt")

    def test_plain_absolute_path_pure(self):
        self.assertEqual(guard.literal_assignment_value("/opt/x"), "/opt/x")

    def test_empty_value_impure(self):
        # `f=(a b)` tokenizes as `f=` + a paren run; treating the empty
        # scalar as the value would miss the array's real $f.
        self.assertIsNone(guard.literal_assignment_value(""))

    def test_dollar_impure(self):
        self.assertIsNone(guard.literal_assignment_value("$HOME/x"))

    def test_backtick_impure(self):
        self.assertIsNone(guard.literal_assignment_value("`cmd`"))

    def test_glob_chars_impure(self):
        for v in ("*.txt", "a?b", "a[0]"):
            self.assertIsNone(guard.literal_assignment_value(v), v)

    def test_whitespace_impure(self):
        # An unquoted use would word-split on default IFS.
        for v in ("a b", "a\tb", "a\nb"):
            self.assertIsNone(guard.literal_assignment_value(v), repr(v))

    def test_colon_impure(self):
        # PATH-style values are excluded so an IFS the hook didn't see can't
        # split them into pieces the single-token check misses.
        self.assertIsNone(guard.literal_assignment_value("/a:/b"))

    def test_drive_prefix_pure_only_where_drives_resolve(self):
        # Q48: the drive colon is the one `:` that isn't a list separator. On
        # POSIX `C:/proj/x` is a directory literally named `C:`, so the rule
        # above stands there and nothing changes.
        for v in ("C:/proj/x", r"C:\proj\x", r"c:\proj"):
            self.assertEqual(guard.literal_assignment_value(v),
                             v if guard.DRIVE_PATHS else None, v)

    def test_second_colon_impure_even_after_drive_prefix(self):
        # The exemption covers the prefix, not the rest of the value.
        self.assertIsNone(guard.literal_assignment_value("C:/proj:/etc"))

    def test_drive_letter_without_separator_impure(self):
        # Bash tilde-expands after a `:` in an assignment RHS, so `C:~/x` is
        # really `C:/Users/…` — never the literal. `C:` alone is drive-relative,
        # which resolves against a cwd the hook doesn't track.
        for v in ("C:~/x", "C:", "C:proj"):
            self.assertIsNone(guard.literal_assignment_value(v), v)

    def test_leading_tilde_slash_expands_to_home(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertIsNotNone(home, "no home directory resolves")
        # A Windows home carries a drive colon; Q48 exempts that prefix, so the
        # expansion is usable as a literal on both platforms.
        self.assertEqual(guard.literal_assignment_value("~/x"),
                         os.path.join(home, "x"))

    def test_tilde_user_impure(self):
        self.assertIsNone(guard.literal_assignment_value("~someuser/x"))

    def test_embedded_tilde_pure(self):
        # Bash only tilde-expands at value start; `x~y` is literal.
        self.assertEqual(guard.literal_assignment_value("x~y"), "x~y")


class SubstituteVarsTests(unittest.TestCase):
    """$NAME / ${NAME} substitution against known literals (issue 58)."""

    MAP = {"SP": "/opt/scratch", "f": "in.txt"}

    def test_plain_use_substituted(self):
        self.assertEqual(
            guard.substitute_vars("$SP/q.csv", self.MAP), "/opt/scratch/q.csv")

    def test_braced_use_substituted(self):
        self.assertEqual(
            guard.substitute_vars("${SP}.bak", self.MAP), "/opt/scratch.bak")

    def test_name_boundary_respected(self):
        # `$SPX` is a different variable — must not match `SP`.
        self.assertEqual(guard.substitute_vars("$SPX", self.MAP), "$SPX")

    def test_unknown_name_left_in_place(self):
        self.assertEqual(guard.substitute_vars("$nope/x", self.MAP), "$nope/x")

    def test_expansion_operator_not_substituted(self):
        # `${f%.txt}` is a parameter expansion the hook can't evaluate.
        self.assertEqual(
            guard.substitute_vars("${f%.txt}", self.MAP), "${f%.txt}")

    def test_backtick_token_untouched(self):
        self.assertEqual(
            guard.substitute_vars("$f`cmd`", self.MAP), "$f`cmd`")

    def test_empty_map_untouched(self):
        self.assertEqual(guard.substitute_vars("$SP", {}), "$SP")


class ApplyAssignmentGroupTests(unittest.TestCase):
    """Recognition and folding of assignment-only groups (issue 58)."""

    def test_single_assignment_sets(self):
        m = {}
        self.assertEqual(
            guard.apply_assignment_group(["f=in.txt"], m, True), ["f"])
        self.assertEqual(m, {"f": "in.txt"})

    def test_multiple_assignments_set_sequentially(self):
        # bash applies assignment-only commands left to right: `a=x b=$a`.
        m = {}
        guard.apply_assignment_group(["a=sub", "b=$a/x.txt"], m, True)
        self.assertEqual(m, {"a": "sub", "b": "sub/x.txt"})

    def test_export_form_sets(self):
        m = {}
        self.assertEqual(
            guard.apply_assignment_group(["export", "f=in.txt"], m, True),
            ["f"])
        self.assertEqual(m, {"f": "in.txt"})

    def test_export_bare_name_is_noop(self):
        # `export NAME` re-exports without changing the value.
        m = {"f": "in.txt"}
        self.assertEqual(
            guard.apply_assignment_group(["export", "f"], m, True), [])
        self.assertEqual(m, {"f": "in.txt"})

    def test_impure_value_poisons(self):
        m = {"f": "in.txt"}
        guard.apply_assignment_group(["f=$(cmd)"], m, True)
        self.assertEqual(m, {})

    def test_a_subscript_drops_the_name_whatever_the_index(self):
        # `$P` is `${P[0]}`: `P=/lit; P[0]=/arr` gives `/arr` and `P[1]=/arr`
        # leaves `/lit`, driven on bash 5.3.15. The subscript can be
        # arithmetic, so neither value is recorded (Q214).
        for tok in ("P[0]=/arr", "P[1]=/arr", "P[1-1]=/arr"):
            with self.subTest(tok=tok):
                m = {"P": "/lit"}
                self.assertEqual(
                    guard.apply_assignment_group([tok], m, True), ["P"])
                self.assertEqual(m, {})

    def test_append_poisons_rather_than_replacing(self):
        # `f+=x` resolves to the old value plus `x`. Treating it as a plain set
        # would resolve `$f` to `x` and classify the wrong path, so the name is
        # dropped -- the same answer this already gives an unprovable value
        # (Q174).
        m = {"f": "in.txt"}
        self.assertEqual(
            guard.apply_assignment_group(["f+=x"], m, True), ["f"])
        self.assertEqual(m, {})

    def test_export_append_poisons_too(self):
        m = {"f": "in.txt"}
        guard.apply_assignment_group(["export", "f+=x"], m, True)
        self.assertEqual(m, {})

    def test_non_persisting_group_poisons(self):
        # Subshell / pipeline-segment / backgrounded assignment: pop, not set.
        m = {"f": "old.txt"}
        guard.apply_assignment_group(["f=new.txt"], m, False)
        self.assertEqual(m, {})

    def test_special_names_never_propagate(self):
        m = {}
        guard.apply_assignment_group(["RANDOM=5", "PWD=/x", "_=/y"], m, True)
        self.assertEqual(m, {})

    def test_command_with_prefix_assignment_not_an_assignment_group(self):
        m = {}
        self.assertIsNone(
            guard.apply_assignment_group(["f=x", "cat", "y"], m, True))
        self.assertEqual(m, {})

    def test_plain_command_not_an_assignment_group(self):
        self.assertIsNone(
            guard.apply_assignment_group(["cat", "x"], {}, True))


class PoisonVarsTests(unittest.TestCase):
    """Conservative invalidation for groups that might mutate variables."""

    def test_eval_clears_map(self):
        m = {"f": "x", "g": "y"}
        guard.poison_vars(["eval", "echo"], m)
        self.assertEqual(m, {})

    def test_source_and_dot_clear_map(self):
        for cmd in ("source", "."):
            m = {"f": "x"}
            guard.poison_vars([cmd, "lib.sh"], m)
            self.assertEqual(m, {}, cmd)

    def test_read_poisons_named_vars(self):
        m = {"f": "x", "g": "y"}
        guard.poison_vars(["read", "-r", "f"], m)
        self.assertEqual(m, {"g": "y"})

    def test_read_with_dollar_arg_clears_map(self):
        # `read $n` assigns to a variable the hook can't name.
        m = {"f": "x"}
        guard.poison_vars(["read", "$n"], m)
        self.assertEqual(m, {})

    def test_append_prefix_poisons_the_bare_name(self):
        # `strip_env_prefix` peels `f+=v`, so the name recovered from it has to
        # be `f`. Splitting on `=` poisons `f+` and leaves `f` on the map at its
        # stale value, which a later `cat $f/x` then resolves and allows -- the
        # ARG_ASSIGNER_CMDS branch returns before the fall-through net that
        # would otherwise have caught it (Q174).
        m = {"f": "docs", "g": "y"}
        guard.poison_vars(["f+=/../etc", "export", "Y"], m)
        self.assertEqual(m, {"g": "y"})

    def test_plain_prefix_poisons_the_name(self):
        # The control: the `=` spelling was already handled.
        m = {"f": "docs", "g": "y"}
        guard.poison_vars(["f=/etc", "export", "Y"], m)
        self.assertEqual(m, {"g": "y"})

    def test_read_clobbers_reply(self):
        m = {"REPLY": "x", "g": "y"}
        guard.poison_vars(["read"], m)
        self.assertEqual(m, {"g": "y"})

    def test_keyword_prefix_skipped_before_dispatch(self):
        # `while read -r f` — the `while` keyword must not hide `read`.
        m = {"f": "x"}
        guard.poison_vars(["while", "read", "-r", "f"], m)
        self.assertEqual(m, {})

    def test_for_poisons_loop_var(self):
        m = {"f": "x"}
        guard.poison_vars(["for", "f", "in", "a", "b"], m)
        self.assertNotIn("f", m)

    def test_env_prefix_skipped_before_dispatch(self):
        # Q69: an inline env assignment must not hide the assigning command.
        for pre in (["LC_ALL=C"], ["LC_ALL=C", "TZ=UTC"], ["while", "LC_ALL=C"]):
            for cmd in (["read", "-r", "f"], ["printf", "-v", "f", "%s", "y"],
                        ["unset", "f"], ["source", "lib.sh"], ["eval", "echo"]):
                with self.subTest(prefix=pre, cmd=cmd):
                    m = {"f": "x"}
                    guard.poison_vars(pre + cmd, m)
                    self.assertEqual(m, {})

    def test_env_prefix_name_still_poisoned(self):
        # A special builtin under `set -o posix` keeps the prefix assignment.
        m = {"f": "x", "g": "y"}
        guard.poison_vars(["f=/y", "read", "g"], m)
        self.assertEqual(m, {})

    def test_prefix_assignment_poisons(self):
        m = {"f": "x"}
        guard.poison_vars(["f=/y", "cat", "z"], m)
        self.assertEqual(m, {})

    def test_append_and_array_and_increment_poison(self):
        for tok in ("f+=/y", "f[0]=/y", "f++"):
            m = {"f": "x"}
            guard.poison_vars([tok], m)
            self.assertEqual(m, {}, tok)

    def test_torn_arithmetic_assignment_poisons(self):
        # `(( f = x ))` tokenizes with `f` and `=` as separate tokens.
        m = {"f": "x"}
        guard.poison_vars(["f", "=", "5"], m)
        self.assertEqual(m, {})

    def test_plain_command_leaves_map_alone(self):
        m = {"f": "x"}
        guard.poison_vars(["grep", "PAT", "y.txt"], m)
        self.assertEqual(m, {"f": "x"})

    def test_printf_without_v_leaves_map_alone(self):
        # Q65: only `-v` assigns, and bash stops reading options at the format,
        # so nothing after it can name a variable.
        for args in (["%s\n", "f"], ["%s\n", "$UNSET"], ["value: %s", "$HOME"],
                     ["--", "-v", "f"], ["%s", "-v", "f"]):
            with self.subTest(args=args):
                m = {"f": "x"}
                guard.poison_vars(["printf"] + args, m)
                self.assertEqual(m, {"f": "x"})

    def test_printf_v_forms_still_poison(self):
        for args in (["-v", "f", "%s", "y"], ["-vf", "%s", "y"]):
            with self.subTest(args=args):
                m = {"f": "x"}
                guard.poison_vars(["printf"] + args, m)
                self.assertEqual(m, {})

    def test_printf_option_region_dollar_clears_map(self):
        # Unquoted, `$fmt` word-splits into `-v f` and does assign.
        m = {"f": "x"}
        guard.poison_vars(["printf", "$fmt", "%s", "y"], m)
        self.assertEqual(m, {})


class PrintfAssignsTests(unittest.TestCase):
    """`printf` assigns only under `-v`, read from the option region (Q65)."""

    def test_assigning_forms(self):
        for args in (["-v", "f", "%s"], ["-vf", "%s"], ["$fmt", "%s"],
                     ["-v", "$n", "%s"]):
            self.assertTrue(guard.printf_assigns(args), args)

    def test_non_assigning_forms(self):
        for args in ([], ["%s\n", "f"], ["%s", "$f"], ["--", "-v", "f"],
                     ["%s", "-v", "f"]):
            self.assertFalse(guard.printf_assigns(args), args)

    def test_unglue_v(self):
        self.assertEqual(guard.unglue_printf_v("-vf"), "f")
        self.assertEqual(guard.unglue_printf_v("-v"), "-v")
        self.assertEqual(guard.unglue_printf_v("%s"), "%s")


class ClobbersIfsTests(unittest.TestCase):
    """Groups that set IFS outside the plain/`export` assignment forms (Q49)."""

    def test_arg_assigners_naming_ifs(self):
        for cmd in (["declare", "IFS=x"], ["local", "IFS=x"],
                    ["typeset", "IFS=x"], ["readonly", "IFS=x"],
                    ["declare", "-x", "IFS=x"], ["read", "IFS"],
                    ["printf", "-v", "IFS", "x"], ["printf", "-vIFS", "x"],
                    ["for", "IFS", "in", "a"]):
            self.assertTrue(guard.clobbers_ifs(cmd), cmd)

    def test_printf_without_v_does_not_clobber_ifs(self):
        # Q65: reading `$IFS` is not setting it.
        for cmd in (["printf", "%s", "$IFS"], ["printf", "%s\n", "IFS"]):
            self.assertFalse(guard.clobbers_ifs(cmd), cmd)

    def test_eval_and_source_clobber(self):
        for cmd in ("eval", "source", "."):
            self.assertTrue(guard.clobbers_ifs([cmd, "lib.sh"]), cmd)

    def test_unnameable_arg_clobbers(self):
        # `declare $n=x` could name IFS.
        self.assertTrue(guard.clobbers_ifs(["declare", "$n=x"]))

    def test_keyword_prefix_skipped_before_dispatch(self):
        self.assertTrue(guard.clobbers_ifs(["while", "read", "IFS"]))

    def test_env_prefix_skipped_before_dispatch(self):
        # Q69: `LC_ALL=C read IFS` sets IFS for every later group.
        for cmd in (["LC_ALL=C", "read", "IFS"], ["LC_ALL=C", "source", "lib.sh"],
                    ["LC_ALL=C", "TZ=UTC", "declare", "IFS=x"],
                    ["while", "LC_ALL=C", "read", "IFS"]):
            self.assertTrue(guard.clobbers_ifs(cmd), cmd)

    def test_ifs_env_prefix_alone_does_not_clobber(self):
        # The assignment is scoped to `cat`, which bash splits with the old IFS.
        self.assertFalse(guard.clobbers_ifs(["IFS=x", "cat", "y.txt"]))

    def test_unset_is_exempt(self):
        # bash splits on the default IFS while IFS is unset, which is the
        # behaviour the hook already models.
        self.assertFalse(guard.clobbers_ifs(["unset", "IFS"]))

    def test_other_names_do_not_clobber(self):
        for cmd in (["declare", "IFSX=1"], ["read", "-r", "f"],
                    ["for", "f", "in", "a"], ["grep", "PAT", "y.txt"], []):
            self.assertFalse(guard.clobbers_ifs(cmd), cmd)


class LiteralForItemTests(unittest.TestCase):
    """Purity check for `for VAR in <list>` items (issue 70)."""

    def test_plain_word_literal(self):
        self.assertEqual(guard.literal_for_item("unit-test"), "unit-test")

    def test_relative_path_literal(self):
        self.assertEqual(guard.literal_for_item("docs/plan"), "docs/plan")

    def test_dollar_item_impure(self):
        self.assertIsNone(guard.literal_for_item("$x"))

    def test_glob_item_kept_as_pattern(self):
        # A pattern resolves where every path it expands to resolves (issue 99).
        for v in ("*.md", "docs/*.md", "doc?/plan", "docs/[ab]*.md"):
            self.assertEqual(guard.literal_for_item(v), v)

    def test_escaping_glob_kept_and_resolves_outside(self):
        # `../*.md` needs no separate containment rule — kept as the pattern, it
        # resolves above the root and the caller prompts on it.
        self.assertEqual(guard.literal_for_item("../*.md"), "../*.md")
        self.assertEqual(guard.literal_for_item("/etc/*.conf"), "/etc/*.conf")

    def test_glob_with_expansion_still_impure(self):
        # Keeping `*?[` doesn't relax anything else in the purity test.
        for v in ("$x/*.md", "a b/*.md", "`x`/*.md", "a:b/*.md"):
            self.assertIsNone(guard.literal_for_item(v), v)

    def test_glob_assignment_rhs_still_impure(self):
        # The relaxation is for-list items only; an assignment RHS is unchanged.
        self.assertIsNone(guard.literal_assignment_value("docs/*.md"))

    def test_brace_item_impure(self):
        # Unlike an assignment RHS, a for-list item IS brace-expanded by bash,
        # so `{a,b}` must not be treated as the literal string `{a,b}`.
        for v in ("{a,b}", "a{1..3}", "x{y"):
            self.assertIsNone(guard.literal_for_item(v), v)

    def test_tilde_slash_expands(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertIsNotNone(home, "no home directory resolves")
        self.assertEqual(guard.literal_for_item("~/x"),
                         os.path.join(home, "x"))         # drive prefix: Q48


class ForLoopBindingTests(unittest.TestCase):
    """Classification of `for NAME in <list>` headers (issue 70)."""

    def test_all_literal_list_binds(self):
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "a", "b", "c"], {}),
            ("f", ["a", "b", "c"]))

    def test_braced_name_form_returns_poison(self):
        # `for f in a $x` — a non-literal item poisons the variable.
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "a", "$x"], {}),
            ("f", None))

    def test_glob_item_binds_to_pattern(self):
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "docs/*.md"], {}),
            ("f", ["docs/*.md"]))

    def test_mixed_literal_and_glob_list_binds(self):
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "a", "docs/*.md"], {}),
            ("f", ["a", "docs/*.md"]))

    def test_for_name_without_in_poisons(self):
        # `for f; do …` iterates "$@" — unresolvable.
        self.assertEqual(guard.for_loop_binding(["for", "f"], {}), ("f", None))

    def test_empty_list_poisons(self):
        self.assertEqual(guard.for_loop_binding(["for", "f", "in"], {}), ("f", None))

    def test_special_name_not_bound(self):
        self.assertIsNone(guard.for_loop_binding(["for", "IFS", "in", "a"], {}))

    def test_arithmetic_form_not_a_binding(self):
        # `for ((i=0;…))` tokenizes with `(` at index 1 — not `for NAME in`.
        self.assertIsNone(guard.for_loop_binding(["for", "(", "(", "i=0"], {}))

    def test_non_for_group_ignored(self):
        self.assertIsNone(guard.for_loop_binding(["grep", "PAT", "x"], {}))

    def test_item_using_outer_loop_var_binds_cross_product(self):
        # Q41: `for d in a b; do for f in "$d"/*.md` — one candidate per
        # (outer candidate, item) pair.
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "$d/*.md"],
                                   {"d": ["a", "b"]}),
            ("f", ["a/*.md", "b/*.md"]))

    def test_item_using_unbound_var_still_poisons(self):
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "$d/*.md"],
                                   {"other": ["a"]}),
            ("f", None))

    def test_expanded_item_with_brace_poisons(self):
        # The brace check runs on the expanded item.
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "$d/x"],
                                   {"d": ["a", "{b,c}"]}),
            ("f", None))

    def test_over_cap_candidate_set_poisons(self):
        items = ["a%d" % i for i in range(guard.MAX_LOOP_CANDIDATES + 1)]
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in"] + items, {}),
            ("f", None))

    def test_at_cap_candidate_set_binds(self):
        items = ["a%d" % i for i in range(guard.MAX_LOOP_CANDIDATES)]
        name, values = guard.for_loop_binding(["for", "f", "in"] + items, {})
        self.assertEqual(len(values), guard.MAX_LOOP_CANDIDATES)

    def test_cross_product_over_cap_poisons(self):
        # Depth multiplies: the cap bounds the nested cross product too.
        outer = ["d%d" % i for i in range(20)]
        items = ["$d/x%d" % i for i in range(20)]
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in"] + items, {"d": outer}),
            ("f", None))

    def test_single_over_cap_item_poisons(self):
        # One item can be over-cap on its own — `$a/$b` over two full outer
        # loops is 65536 pairs. The answer was always poison; Q46 is what
        # reaches it without materialising the 65536 first.
        n = guard.MAX_LOOP_CANDIDATES
        loopmap = {"a": ["x%d" % i for i in range(n)],
                   "b": ["y%d" % i for i in range(n)]}
        self.assertEqual(
            guard.for_loop_binding(["for", "f", "in", "$a/$b"], loopmap),
            ("f", None))


class ExpandLoopCandidatesTests(unittest.TestCase):
    """Cross-product expansion of loop-variable file tokens (issue 70)."""

    def test_single_var_expands_each_candidate(self):
        self.assertEqual(
            guard.expand_loop_candidates("wf/$f.yml", {"f": ["a", "b"]}),
            ["wf/a.yml", "wf/b.yml"])

    def test_braced_use_expands(self):
        self.assertEqual(
            guard.expand_loop_candidates("wf/${f}.yml", {"f": ["a"]}),
            ["wf/a.yml"])

    def test_no_loop_var_unchanged(self):
        self.assertEqual(
            guard.expand_loop_candidates("$other/x", {"f": ["a"]}),
            ["$other/x"])

    def test_two_vars_cross_product(self):
        self.assertEqual(
            guard.expand_loop_candidates("$a/$b", {"a": ["x", "y"],
                                                   "b": ["p", "q"]}),
            ["x/p", "x/q", "y/p", "y/q"])

    def test_backtick_token_not_expanded(self):
        self.assertEqual(
            guard.expand_loop_candidates("$f`cmd`", {"f": ["a"]}),
            ["$f`cmd`"])

    def test_empty_map_unchanged(self):
        self.assertEqual(guard.expand_loop_candidates("$f", {}), ["$f"])

    def test_at_cap_cross_product_expands(self):
        n = guard.MAX_LOOP_CANDIDATES
        loopmap = {"a": ["x%d" % i for i in range(n // 2)], "b": ["p", "q"]}
        self.assertEqual(len(guard.expand_loop_candidates("$a/$b", loopmap)), n)

    def test_over_cap_cross_product_returns_none(self):
        # Q46: the product is known from the per-variable candidate counts, so
        # an over-cap token is rejected without expanding anything. None is a
        # poison — the caller keeps the runtime-expanded `ask`.
        n = guard.MAX_LOOP_CANDIDATES
        loopmap = {"a": ["x%d" % i for i in range(n)], "b": ["p", "q"]}
        self.assertIsNone(guard.expand_loop_candidates("$a/$b", loopmap))


class VarPropagationEndToEndTests(unittest.TestCase):
    """Issue 58: `VAR=literal; use $VAR` resolves through the workspace check.

    Every uncertain shape must land on today's `ask` (or the pre-existing
    defer) — the feature is a precision improvement, never a new allow for a
    path bash could resolve differently.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected, *, cwd=None):
        out = run_hook(cmd, cwd or self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    # --- the motivating shapes resolve ---------------------------------------

    def test_literal_var_inside_workspace_allow(self):
        self._decision("f=in.txt; cat $f", "allow")

    def test_braced_use_inside_workspace_allow(self):
        self._decision("f=in.txt; cat ${f}", "allow")

    def test_export_literal_var_allow(self):
        self._decision("export f=in.txt; cat $f", "allow")

    def test_literal_var_outside_workspace_ask(self):
        out = self._decision("f=/etc/q58-fake-target; cat $f", "ask")
        # The resolved path (not the $f token) is named in the reason.
        self.assertIn(
            "/etc/q58-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_absolute_workspace_path_var_allow(self):
        # The value is the whole workspace path, which on Windows carries a
        # drive colon — impure before Q48, so propagation was dead there.
        target = os.path.join(self.workspace, "in.txt")
        self._decision("f=%s; cat $f" % sh(target), "allow")

    def test_absolute_outside_path_var_ask(self):
        # Same shape, outside the workspace: Q48 lets the path resolve, it does
        # not exempt it from the boundary check.
        drive = os.path.splitdrive(self.workspace)[0]
        target = os.path.join(drive + os.sep, "q48-fake-target")
        self._decision("f=%s; cat $f" % sh(target), "ask")

    def test_literal_var_host_temp_deny(self):
        # The issue's motivating example: `SP=/tmp/...; tail -5 $SP/x.csv`.
        self._decision("SP=/tmp/q58-fake-dir; tail -5 $SP/q265.csv", "deny")

    def test_quoted_assignment_does_not_bind_the_name(self):
        # Q170: bash runs a program called `f=in.txt` and leaves `f` unset, so
        # `$f` is unresolved and the read is not vouched for. The old reading
        # bound the name and emitted `allow` — for a value bash never assigned.
        for cmd in ("'f=in.txt'; cat $f",
                    '"f=in.txt"; cat $f',
                    "f'='in.txt; cat $f"):
            with self.subTest(cmd=cmd):
                out = run_hook(cmd, self.workspace)
                got = None if out is None else \
                    out["hookSpecificOutput"]["permissionDecision"]
                self.assertNotEqual("allow", got, cmd)

    def test_a_quoted_export_operand_still_binds(self):
        # `export` is a builtin and parses its own operands after quote
        # removal, so `export 'f=x'` assigns where a bare `'f=x'` does not.
        # The contrast is the row below it in this suite: the same word
        # without `export` is a command bash fails to find (Q170).
        self._decision("export 'f=in.txt'; cat $f", "allow")
        self._decision('export "f=in.txt"; cat $f', "allow")

    def test_quoted_value_still_binds_the_name(self):
        # The other direction: `f="in.txt"` IS an assignment, so the precision
        # Q170 buys must not cost the ordinary quoted-value form.
        self._decision('f="in.txt"; cat $f', "allow")
        self._decision("f='in.txt'; cat $f", "allow")

    def test_chained_assignment_allow(self):
        # `b=$a/…` sees the already-known literal `a` (bash does the same).
        self._decision("a=sub; b=$a/x.txt; cat $b", "allow")

    def test_cd_through_literal_var_allow(self):
        # cd tracking benefits too: `cd $d` re-roots later relative paths.
        self._decision("d=sub; cd $d && cat x.txt", "allow")

    def test_cd_through_literal_var_outside_ask(self):
        self._decision("d=/etc; cd $d && cat q58-fake", "ask")

    def test_redirect_target_through_literal_var_allow(self):
        self._decision("o=out.txt; cat in.txt > $o", "allow")

    def test_redirect_target_through_literal_var_outside_ask(self):
        self._decision("o=/etc/q58-fake-target; cat in.txt > $o", "ask")

    def test_use_inside_subshell_allow(self):
        # The subshell inherits the parent's variables.
        self._decision("f=in.txt; (cat $f)", "allow")

    def test_expanded_command_name_becomes_guarded(self):
        # Closes a former silent bypass: `C=cat; $C /etc/x` used to defer.
        self._decision("C=cat; $C /etc/q58-fake-target", "ask")
        self._decision("C=cat; $C in.txt", "allow")

    # --- uncertainty keeps blocking ----------------------------------------

    def test_unknown_var_still_deny(self):
        self._decision("cat $q58_unset_var", "deny")

    def test_command_substitution_value_still_deny(self):
        self._decision('f="x$(cmd)"; cat $f', "deny")

    def test_reassigned_literal_uses_last_value(self):
        self._decision("f=in.txt; f=/etc/q58-fake-target; cat $f", "ask")

    def test_impure_reassignment_poisons(self):
        self._decision('f=in.txt; f="x$(cmd)"; cat $f', "deny")

    def test_pipeline_segment_assignment_does_not_persist(self):
        self._decision("true | f=in.txt; cat $f", "deny")

    def test_backgrounded_assignment_does_not_persist(self):
        self._decision("f=in.txt & cat $f", "deny")

    def test_read_poisons_var(self):
        self._decision("f=in.txt; read f; cat $f", "deny")

    def test_keyword_hidden_read_poisons_var(self):
        self._decision("f=in.txt; while read -r f; do :; done; cat $f", "deny")

    def test_eval_clears_all(self):
        self._decision("f=in.txt; eval echo hi; cat $f", "deny")

    def test_env_prefix_does_not_hide_the_poisoning_command(self):
        # Q69: the prefix left `read`/`source` unrecognised, so `f` kept its
        # stale in-workspace literal and the later `cat` allowed.
        for cmd in ("read f", "read -r f", "printf -v f /etc/q69-fake",
                    "unset f", "source lib.sh", "eval echo hi"):
            with self.subTest(cmd=cmd):
                self._decision(f"f=in.txt; LC_ALL=C {cmd}; cat $f", "deny")

    def test_unset_poisons_var(self):
        self._decision("f=in.txt; unset f; cat $f", "deny")

    def test_declare_reassignment_poisons(self):
        self._decision("f=in.txt; declare f=/etc/q58-fake; cat $f", "deny")

    def test_printf_v_poisons(self):
        self._decision("f=in.txt; printf -v f /etc/q58-fake; cat $f", "deny")

    def test_printf_v_glued_poisons(self):
        # bash accepts the name glued to the flag: `printf -vf x` sets f.
        self._decision("f=in.txt; printf -vf /etc/q58-fake; cat $f", "deny")

    def test_printf_without_v_keeps_var(self):
        # Q65: a plain printf assigns nothing, so the map survives it.
        for pf in ('printf "%s\\n" f', 'printf "%s\\n" "$q65_unset"',
                   'printf "value: %s" "$HOME"', "printf -- -v f",
                   'printf "%s" -v f'):
            with self.subTest(pf=pf):
                self._decision(f"f=in.txt; {pf}; cat $f", "allow")

    def test_printf_unresolvable_format_still_poisons(self):
        # Unquoted, `$fmt` word-splits into `-v f` and does assign.
        self._decision('f=in.txt; printf $fmt "%s" y; cat $f', "deny")

    def test_array_element_assignment_poisons(self):
        # `f[0]=…` mutates f (a scalar f is f[0]).
        self._decision("f=in.txt; f[0]=/etc/q58-fake; cat $f", "deny")

    def test_function_body_assignment_poisons(self):
        self._decision("f=in.txt; g() { f=/etc/q58-fake; }; g; cat $f", "deny")

    def test_value_with_space_not_propagated(self):
        # An unquoted use would word-split into multiple paths.
        self._decision('f="a b"; cat $f', "deny")

    def test_value_with_glob_not_propagated(self):
        self._decision("f=*.txt; cat $f", "deny")

    def test_expansion_operator_still_deny(self):
        self._decision("f=in.txt; cat ${f%.txt}", "deny")

    def test_ifs_reassignment_disables_propagation(self):
        self._decision("IFS=,; f=in.txt; cat $f", "deny")

    def test_arg_assigner_setting_ifs_disables_propagation(self):
        # Q49: these reach IFS without going through apply_assignment_group.
        for setter in ("declare IFS=x", "local IFS=x", "typeset IFS=x",
                       "readonly IFS=x", "read IFS", "printf -v IFS x",
                       "for IFS in a b; do :; done", "eval 'IFS=x'"):
            with self.subTest(setter=setter):
                self._decision(f"{setter}; f=in.txt; cat $f", "deny")

    def test_ifs_split_reaches_a_second_outside_word(self):
        # The reason the rule exists: bash splits `docs/x/opt/q49-fake-target`
        # into `docs/` and `/opt/q49-fake-target` under IFS=x, so a value that
        # resolves inside the workspace reads a file outside it.
        self._decision(
            "declare IFS=x; f=docs/x/opt/q49-fake-target; cat $f", "deny")

    def test_env_prefixed_ifs_setter_disables_propagation(self):
        # Q69: same setters, hidden behind an inline env assignment.
        for setter in ("declare IFS=x", "read IFS", "eval 'IFS=x'"):
            with self.subTest(setter=setter):
                self._decision(f"LC_ALL=C {setter}; f=in.txt; cat $f", "deny")

    def test_ifs_env_prefix_keeps_propagation(self):
        # The assignment is scoped to `true`, and bash splits that command's
        # own words with the old IFS, so later groups are unaffected.
        self._decision("IFS=x true; f=in.txt; cat $f", "allow")

    def test_unset_ifs_keeps_propagation(self):
        # Unsetting IFS restores the default splitting the hook models.
        self._decision("unset IFS; f=in.txt; cat $f", "allow")

    def test_heredoc_keeps_propagation(self):
        # Q67: bodies are stripped from the raw string before shlex, so no body
        # line reaches the group loop and the map survives the `<<`.
        self._decision('f=in.txt; cat $f <<EOF\nx\nEOF', "allow")

    def test_heredoc_before_use_keeps_propagation(self):
        self._decision('f=in.txt\ncat <<EOF > out.txt\nx\nEOF\ncat $f', "allow")

    def test_heredoc_body_assignment_does_not_seed_map(self):
        # The body is data: `f=in.txt` written there assigns nothing, so `$f`
        # must stay unresolved rather than being laundered into an allow.
        self._decision('cat <<EOF > out.txt\nf=in.txt\nEOF\ncat "$f"', "deny")

    def test_heredoc_keeps_outside_value_flagged(self):
        self._decision(
            'f=/etc/q67-fake-target\ncat <<EOF > out.txt\nx\nEOF\ncat $f', "ask")

    def test_arithmetic_shift_keeps_propagation(self):
        # `$((1<<2))` leaves a `<<` token in the stream but is a shift, not a
        # heredoc — the old token scan turned propagation off for it too.
        self._decision('f=in.txt; n=$((1<<2)); cat $f', "allow")

    def test_heredoc_then_ifs_still_disables_propagation(self):
        self._decision('f=in.txt\ncat <<EOF > out.txt\nx\nEOF\nIFS=,\ncat $f',
                       "deny")

    def test_prefix_assignment_does_not_persist(self):
        # `F=… cat …` exports F only into cat's environment; a later $F is
        # NOT the assigned value (and F is poisoned, not propagated).
        self._decision(
            "F=/etc/q58-fake cat in.txt; cat $F", "deny")

    def test_expanded_token_cannot_form_assignment(self):
        # bash decides what is an assignment before expansion: `$g` expanding
        # to `f=…` runs a command named `f=…`, it does not assign f. The map
        # must not be polluted by the expanded token (f stays in.txt here;
        # conservative poisoning keeps this at ask, never allow-with-wrong-f).
        out = run_hook("f=/etc/q58-fake-target; g=f=in.txt; $g; cat $f",
                       self.workspace)
        self.assertIsNotNone(out)
        self.assertNotEqual(
            out["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_subshell_assignment_overwrite_not_trusted(self):
        # `f=out; (f=in); cat $f` — bash reads the OUTER f. The inner
        # assignment must not overwrite the map with the "safe" value.
        out = run_hook(
            "f=/etc/q58-fake-target; (f=in.txt; cat $f); cat $f",
            self.workspace)
        self.assertIsNotNone(out)
        self.assertNotEqual(
            out["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_array_assignment_not_treated_as_empty_scalar(self):
        # `f=(x)` tokenizes as `f=` + parens; the empty-looking scalar must
        # not enter the map (bash's $f is the first array element). The glued
        # `);` run keeps this a pre-existing defer — assert only that it can
        # never become allow.
        out = run_hook("f=(/etc/q58-fake-target); cat $f", self.workspace)
        if out is not None:
            self.assertNotEqual(
                out["hookSpecificOutput"]["permissionDecision"], "allow")


class ForLoopPropagationEndToEndTests(unittest.TestCase):
    """Issue 70: `for VAR in <literal list>` binds VAR's candidate set instead
    of poisoning it, so `$VAR` in a file arg is checked against every value.

    As with issue 58, every uncertain shape must keep today's `ask`/defer — a
    superset of candidates can prompt but never wrongly allow.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        os.makedirs(os.path.join(self.workspace, "wf"))
        for n in ("a", "b", "c"):
            with open(os.path.join(self.workspace, "wf", n + ".yml"), "w") as f:
                f.write("x\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd, expected):
        out = run_hook(cmd, self.workspace)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {cmd!r}; got {got!r} "
            f"(reason: {out['hookSpecificOutput'].get('permissionDecisionReason')!r})",
        )
        return out

    # --- the motivating shape resolves ---------------------------------------

    def test_all_candidates_inside_allow(self):
        # The issue's motivating example (body on its own line after `do`).
        self._decision(
            "for f in a b c\ndo\n  grep -n x wf/$f.yml\ndone", "allow")

    def test_outside_candidate_ask_names_resolved_path(self):
        out = self._decision(
            "for f in a /etc/q70-fake-target\ndo\n  cat $f\ndone", "ask")
        # The resolved candidate (not the $f token) is named in the reason.
        self.assertIn(
            "/etc/q70-fake-target",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_host_temp_candidate_deny(self):
        self._decision(
            "for f in a /tmp/q70-fake-target\ndo\n  cat $f\ndone", "deny")

    def test_scalar_var_resolved_into_list_allow(self):
        # `SP=wf; for f in $SP/a.yml …` — the list items resolve via issue 58
        # before binding, so the candidate set matches what bash iterates.
        self._decision(
            "SP=wf; for f in $SP/a.yml $SP/b.yml\ndo\n  cat $f\ndone", "allow")

    def test_braced_use_of_loop_var_allow(self):
        self._decision(
            "for f in a b\ndo\n  cat wf/${f}.yml\ndone", "allow")

    # --- glob items resolve as their own pattern (issue 99) -------------------

    def test_glob_item_allow(self):
        # The issue's largest prompt source: an in-workspace survey loop.
        self._decision("for f in wf/*.yml\ndo\n  cat $f\ndone", "allow")
        self._decision(
            'for f in docs/*.md\ndo\n  echo "=== $f"\n  grep -E "^# " "$f"\ndone',
            "allow")

    def test_glob_item_other_metachars_allow(self):
        self._decision("for f in w?/[ab]*.yml\ndo\n  cat $f\ndone", "allow")

    def test_escaping_glob_item_ask(self):
        # A pattern that resolves above the root prompts on the pattern itself —
        # no expansion needed to see it escapes.
        out = self._decision(
            "for f in ../../../etc/q99-fake/*.conf\ndo\n  cat $f\ndone", "ask")
        self.assertIn(
            "/etc/q99-fake",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_absolute_glob_item_ask(self):
        self._decision("for f in /etc/q99-fake/*.conf\ndo\n  cat $f\ndone", "ask")

    def test_glob_item_escaping_body_path_flagged(self):
        # `$f` is in-workspace, but the body climbs out of it. The pattern has
        # the same segment count as every path it expands to, so it climbs
        # exactly as far as bash will — here to the fixture's parent, which is
        # the host temp dir (deny), not merely outside (ask).
        out = self._decision(
            "for f in wf/*.yml\ndo\n  cat $f/../../../q99-fake\ndone", "deny")
        self.assertIn(
            "wf/*.yml/../../../q99-fake",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_glob_item_reassigned_in_body_deny(self):
        # The glob binding is poisoned by the same rules as a literal one.
        self._decision(
            "for f in wf/*.yml\ndo\n  read f\n  cat $f\ndone", "deny")

    def test_glob_item_outside_sibling_in_list_ask(self):
        # One outside item taints the loop, glob or not.
        self._decision(
            "for f in wf/*.yml /etc/q99-fake\ndo\n  cat $f\ndone", "ask")

    def test_glob_item_after_cd_outside_deny(self):
        # The pattern is relative, so it tracks the cd like any relative path.
        self._decision(
            "cd /tmp/q99-fake && for f in *.log\ndo\n  cat $f\ndone", "deny")

    # --- a nested loop's list may use the outer variable (Q41) ---------------

    def test_nested_glob_over_glob_allow(self):
        # Q41's motivating shape: both levels glob, and the inner list is built
        # from the outer variable. The inner binding is `wf/*/*.yml`.
        self._decision(
            'for d in wf/*\ndo\n  for f in "$d"/*.yml\n  do\n    cat "$f"\n'
            '  done\ndone', "allow")

    def test_nested_loop_one_line_allow(self):
        # Same shape written on one line — the inner header shares its group
        # with the enclosing `do`.
        self._decision(
            'for d in wf/*; do for f in "$d"/*.yml; do cat "$f"; done; done',
            "allow")

    def test_nested_literal_outer_binds_cross_product_allow(self):
        self._decision(
            'for d in wf sub\ndo\n  for f in "$d"/*.yml\n  do\n    cat "$f"\n'
            '  done\ndone', "allow")

    def test_nested_three_deep_allow(self):
        self._decision(
            'for a in wf\ndo\n  for b in "$a"/*\n  do\n    for c in "$b"/*.yml\n'
            '    do\n      cat "$c"\n    done\n  done\ndone', "allow")

    def test_nested_outer_candidate_outside_ask(self):
        # An outside outer candidate carries into every inner binding built
        # from it, so the inner loop's reads prompt.
        out = self._decision(
            'for d in wf /etc/q41-fake\ndo\n  for f in "$d"/*.yml\n  do\n'
            '    cat "$f"\n  done\ndone', "ask")
        self.assertIn(
            "/etc/q41-fake",
            out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_nested_inner_item_climbs_out_ask(self):
        # The inner list escapes the root even though the outer one doesn't.
        self._decision(
            'for d in wf\ndo\n  for f in "$d"/../../../etc/q41-fake/*\n  do\n'
            '    cat "$f"\n  done\ndone', "ask")

    def test_nested_poisoned_outer_poisons_inner_deny(self):
        # `$d` is unresolvable, so `"$d"/*.yml` keeps its `$` and poisons `f`.
        self._decision(
            'for d in $x\ndo\n  for f in "$d"/*.yml\n  do\n    cat "$f"\n'
            '  done\ndone', "deny")

    def test_nested_brace_in_inner_item_poisons_deny(self):
        # Brace rejection applies to the expanded item, not just a bare one.
        self._decision(
            'for d in wf\ndo\n  for f in "$d"/{a,b}.yml\n  do\n    cat "$f"\n'
            '  done\ndone', "deny")

    def test_nested_inner_reusing_outer_name_allow(self):
        # `for d in "$d"/*.yml` reads the OUTER d to build the list, then
        # rebinds it — the expansion must happen before the rebind.
        self._decision(
            'for d in wf/*\ndo\n  for d in "$d"/*.yml\n  do\n    cat "$d"\n'
            '  done\ndone', "allow")

    # --- the candidate cross product is bounded (Q46) ------------------------

    def _cap_lists(self, *prefixes):
        n = guard.MAX_LOOP_CANDIDATES
        return tuple(" ".join("%s%d" % (p, i) for i in range(n))
                     for p in prefixes)

    def test_deep_cross_product_denies_without_hanging(self):
        # Three nested loops over the cap's worth of literals each make
        # `$a/$b/$c` stand for 16.7M paths. Enumerating them ran past two
        # minutes, and a hook that never answers is a non-blocking error — the
        # guard would enforce nothing at all. run_hook's timeout fails this on
        # a hang rather than wedging the suite.
        self._decision(
            "for a in %s; do for b in %s; do for c in %s; do cat $a/$b/$c; "
            "done; done; done" % self._cap_lists("a", "b", "c"), "deny")

    def test_deep_cross_product_in_inner_list_denies(self):
        # The same blowup one level up, where the over-cap product is a
        # for-LIST item: the bound has to apply before the list is built, not
        # only when a file arg is checked.
        self._decision(
            "for a in %s; do for b in %s; do for c in %s; do "
            "for d in $a/$b/$c; do cat $d; done; done; done; done"
            % self._cap_lists("a", "b", "c"), "deny")

    def test_at_cap_cross_product_still_resolves_allow(self):
        # The bound is on the product, not the nesting depth: a cap-sized outer
        # list times a single inner candidate is exactly at the cap, so it
        # still expands and an in-workspace read allows as before.
        outer, = self._cap_lists("a")
        self._decision(
            "for a in %s; do for b in wf; do cat $b/$a; done; done" % outer,
            "allow")

    def test_over_cap_cross_product_poisons_rather_than_truncates(self):
        # One candidate past the cap and the same in-workspace read prompts.
        # Over-cap must poison: truncating to the first N candidates would
        # check a prefix and silently allow whatever the rest resolved to.
        outer, = self._cap_lists("a")
        self._decision(
            "for a in %s; do for b in wf sub; do cat $b/$a; done; done" % outer,
            "deny")

    # --- uncertainty keeps blocking ---------------------------------------

    def test_brace_item_poisons(self):
        # bash brace-expands a for-list item; treating `{a,b}` literally would
        # miss the real paths, so the variable is poisoned.
        self._decision("for f in wf/{a,b}.yml\ndo\n  cat $f\ndone", "deny")

    def test_nonliteral_item_poisons(self):
        self._decision("for f in a $x\ndo\n  cat wf/$f.yml\ndone", "deny")

    def test_for_name_without_in_poisons(self):
        self._decision("for f\ndo\n  cat $f\ndone", "deny")

    def test_reassigned_loop_var_poisons(self):
        self._decision(
            "for f in a b\ndo\n  f=/etc/q70-fake\n  cat $f\ndone", "ask")

    def test_read_in_body_poisons_loop_var(self):
        self._decision(
            "for f in a b\ndo\n  read f\n  cat $f\ndone", "deny")

    def test_eval_in_body_poisons_loop_var(self):
        self._decision(
            "for f in a b\ndo\n  eval echo hi\n  cat $f\ndone", "deny")

    def test_arithmetic_for_form_poisons(self):
        # `for ((i=0;i<3;i++))` isn't a `for NAME in` list — the loop var keeps
        # today's poison behavior.
        self._decision(
            "for ((i=0;i<3;i++))\ndo\n  cat $i\ndone", "deny")

    def test_heredoc_keeps_loop_propagation(self):
        # Q67: the stripped body can't pollute the maps, so loopmap survives a
        # heredoc the same way varmap does.
        self._decision(
            "for f in a b\ndo\n  cat $f <<EOF\nx\nEOF\ndone", "allow")

    def test_heredoc_keeps_outside_candidate_tainting(self):
        self._decision(
            "for f in a ../../../etc/q67-fake\ndo\n  cat $f <<EOF\nx\nEOF\ndone",
            "ask")

    def test_one_outside_candidate_taints_whole_loop(self):
        # bash visits every value, so a single outside candidate must prompt
        # even when the rest are in-workspace.
        self._decision(
            "for f in a b c ../../../etc/q70-fake\ndo\n  cat wf/$f.yml\ndone",
            "ask")


class PluginWiringTests(unittest.TestCase):
    """The config plumbing that connects the script to Claude Code.

    Unit/e2e tests can be green while the plugin silently fails to load
    because a config file has a typo, a bad hook path, or invalid JSON.
    These tests assert the wiring itself.
    """

    def _load_json(self, relpath):
        path = REPO / relpath
        self.assertTrue(path.is_file(), f"missing config file: {relpath}")
        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            self.fail(f"{relpath} is not valid JSON: {e}")

    # --- hooks/hooks.json ----------------------------------------------------

    def _shell_matcher(self, data):
        pre = data.get("hooks", {}).get("PreToolUse")
        self.assertIsInstance(pre, list, "hooks.PreToolUse must be a list")
        matchers = [e.get("matcher") for e in pre]
        matcher = next((m for m in matchers if m and "Bash" in m), None)
        self.assertIsNotNone(matcher, "no PreToolUse entry matches Bash")
        return matcher

    def test_hooks_json_registers_pretooluse_shell_tools(self):
        # Q51: PowerShell is the shell tool on a Windows box without Git for
        # Windows. Unmatched, the plugin loads, reports itself active, and
        # checks no shell command at all.
        data = self._load_json("hooks/hooks.json")
        matcher = self._shell_matcher(data)
        for tool in ("Bash", "PowerShell"):
            self.assertIn(tool, matcher,
                          f"{tool} not covered by matcher {matcher!r}")

    def test_hooks_json_registers_pretooluse_edit_tools(self):
        # Issue 62: the sibling-checkout deny also hooks the file-editing tools.
        data = self._load_json("hooks/hooks.json")
        pre = data.get("hooks", {}).get("PreToolUse")
        self.assertIsInstance(pre, list)
        matchers = [e.get("matcher") for e in pre]
        edit_matcher = next(
            (m for m in matchers if m and "Edit" in m and "Write" in m), None)
        self.assertIsNotNone(
            edit_matcher, "no PreToolUse entry matches the Edit/Write tools")
        for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            self.assertIn(tool, edit_matcher,
                          f"{tool} not covered by matcher {edit_matcher!r}")

    def test_hooks_json_registers_pretooluse_read_tools(self):
        # Q29: native read/search tools get the outside-workspace check too.
        data = self._load_json("hooks/hooks.json")
        pre = data.get("hooks", {}).get("PreToolUse")
        self.assertIsInstance(pre, list)
        matchers = [e.get("matcher") for e in pre]
        read_matcher = next(
            (m for m in matchers if m and "Read" in m and "Grep" in m), None)
        self.assertIsNotNone(
            read_matcher, "no PreToolUse entry matches the Read/Grep/Glob tools")
        for tool in ("Read", "Grep", "Glob"):
            self.assertIn(tool, read_matcher,
                          f"{tool} not covered by matcher {read_matcher!r}")

    def test_hooks_json_command_path_exists(self):
        data = self._load_json("hooks/hooks.json")
        matcher = self._shell_matcher(data)
        entry = next(
            e for e in data["hooks"]["PreToolUse"] if e.get("matcher") == matcher
        )
        commands = [
            h["command"] for h in entry["hooks"]
            if h.get("type") == "command" and "command" in h
        ]
        self.assertTrue(commands, "shell matcher has no command-type hook")
        # Every referenced "${CLAUDE_PLUGIN_ROOT}/<rel>" path must exist in the
        # repo (the plugin root is the repo root at install time).
        marker = "${CLAUDE_PLUGIN_ROOT}/"
        found_ref = False
        for cmd in commands:
            idx = cmd.find(marker)
            while idx != -1:
                rest = cmd[idx + len(marker):]
                # The path runs until the next quote/space that ends the token.
                rel = rest.split('"')[0].split("'")[0].split()[0]
                self.assertTrue(
                    (REPO / rel).is_file(),
                    f"hook command references missing file: {rel}",
                )
                found_ref = True
                idx = cmd.find(marker, idx + 1)
        self.assertTrue(
            found_ref, "no hook command references ${CLAUDE_PLUGIN_ROOT}/"
        )
        # Sanity: the load-bearing script is the one that's wired up.
        self.assertTrue(
            any("bash-workspace-guard.py" in c for c in commands),
            "the guard script is not registered as a hook command",
        )

    # --- scripts/run-python-hook.cmd -----------------------------------------

    def test_hook_shim_is_executable(self):
        # The hook command execs the shim directly, so a missing execute bit
        # means exit 126. Claude Code treats that as a non-blocking hook error,
        # which leaves the guard enforcing nothing with no visible symptom.
        if os.name == "nt":
            self.skipTest("POSIX permission bits")
        shim = REPO / "scripts" / "run-python-hook.cmd"
        self.assertTrue(shim.is_file(), "missing scripts/run-python-hook.cmd")
        self.assertTrue(os.access(shim, os.X_OK),
                        "run-python-hook.cmd is not executable")

    def test_hook_shim_has_lf_line_endings(self):
        # CRLF makes the POSIX half of the polyglot a syntax error.
        shim = REPO / "scripts" / "run-python-hook.cmd"
        self.assertNotIn(b"\r", shim.read_bytes(),
                         "run-python-hook.cmd must stay LF-only")

    def test_gitattributes_pins_cmd_line_endings(self):
        # Without the pin, a clone under core.autocrlf=true rewrites the shim.
        path = REPO / ".gitattributes"
        self.assertTrue(path.is_file(), "missing .gitattributes")
        self.assertIn("*.cmd text eol=lf", path.read_text())

    def test_hook_shim_emits_the_same_decision_as_a_direct_run(self):
        if os.name == "nt":
            self.skipTest("the shim runs through cmd.exe on Windows")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = os.path.realpath(tmp)
            payload = json.dumps({
                "tool_name": "Bash",
                "cwd": workspace,
                "tool_input": {"command": "cat ../q94-fake-target"},
            })
            env = os.environ.copy()
            env["CLAUDE_PROJECT_DIR"] = workspace
            shim = REPO / "scripts" / "run-python-hook.cmd"
            # Claude Code runs hook commands through a shell, and the shim has
            # no shebang -- it relies on the shell retrying an ENOEXEC exec as
            # /bin/sh. Launching it any other way doesn't exercise that.
            outputs = []
            for argv in ([sys.executable, str(SCRIPT)],
                         ["/bin/sh", "-c", f'"{shim}" bash-workspace-guard.py']):
                r = subprocess.run(argv, input=payload, capture_output=True,
                                   text=True, env=env, timeout=10)
                self.assertEqual(r.returncode, 0,
                                 f"{argv[0]} exited {r.returncode}: "
                                 f"{r.stderr!r}")
                outputs.append(r.stdout)
            # Two silent defers would compare equal, so pin the decision too.
            self.assertIn("permissionDecision", outputs[1])
            self.assertEqual(outputs[0], outputs[1])

    # --- .claude-plugin/*.json -----------------------------------------------

    def test_plugin_json_valid_and_named(self):
        data = self._load_json(".claude-plugin/plugin.json")
        self.assertEqual(data.get("name"), "workspace-guard")
        self.assertIn("version", data)

    def test_marketplace_json_valid_and_lists_plugin(self):
        self.assertTrue(MARKETPLACE.is_file(), f"missing {MARKETPLACE}")
        with open(MARKETPLACE) as f:
            data = json.load(f)
        entry = next((p for p in data.get("plugins", [])
                      if p.get("name") == "workspace-guard"), None)
        self.assertIsNotNone(
            entry, "marketplace.json does not list the workspace-guard plugin")
        # The source is what actually resolves at install time: a name listed
        # against a path that no longer exists installs nothing.
        self.assertEqual(entry.get("source"), "./plugins/workspace-guard")
        self.assertTrue((MARKETPLACE.parent.parent / "plugins" /
                         "workspace-guard" / ".claude-plugin" /
                         "plugin.json").is_file(),
                        "marketplace source path has no plugin.json")


class CIWiringTests(unittest.TestCase):
    """Q45: a skipped test reads as OK, so a plain `unittest discover` on
    Windows can't tell "passes there" from "quietly stopped running there".
    The job runs through the skip ceiling instead."""

    def test_windows_job_runs_the_suite_through_the_skip_ceiling(self):
        self.assertTrue((REPO / "scripts" / "run-tests.py").is_file(),
                        "missing scripts/run-tests.py")
        workflow = (REPO.parent.parent / ".github" / "workflows" / "tests.yml").read_text()
        self.assertRegex(
            workflow, r"run-tests\.py --max-skips \d+",
            "the Windows job must run the suite through --max-skips",
        )

    def test_windows_suite_also_runs_under_git_bash(self):
        # Q44: the hook process and the shell it parses for are different
        # processes with different environments. run-python-hook.cmd gives the
        # hook a cmd.exe environment (what the default-shell job covers), while
        # the commands it reads were written for Git Bash. Dropping the Git Bash
        # job leaves every environment-reading helper verified in one of the two
        # Windows environments it has to be right in.
        workflow = (REPO.parent.parent / ".github" / "workflows" / "tests.yml").read_text()
        self.assertRegex(
            workflow, r"run-tests\.py --max-skips \d+\n\s+shell: bash",
            "a Windows job must run the suite under Git Bash (shell: bash)",
        )


@unittest.skipUnless(guard.DRIVE_PATHS, "MSYS forms only differ where paths "
                                        "carry drive letters")
class MsysPathFormWindowsTests(unittest.TestCase):
    """Q52 end-to-end: the decision a real command in MSYS form gets on Windows.

    MsysPathFormTests covers the rewrite itself everywhere; these run the whole
    chain -- tokenizer, cwd tracking, config resolution, decision -- and so only
    mean anything where a leading slash is genuinely ambiguous.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hello\n")

    @staticmethod
    def _msys(path):
        """Native path -> the form a command would be written in under Git Bash."""
        drive, rest = os.path.splitdrive(path)
        return "/" + drive[0].lower() + rest.replace("\\", "/")

    def _decision(self, cmd, expected, **kw):
        out = run_hook(cmd, self.workspace, **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        hook = out["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], expected,
                         f"{cmd!r} -> {hook!r}")
        return hook.get("permissionDecisionReason", "")

    def test_workspace_file_in_msys_form_is_allowed(self):
        # The drive mapping's whole point: this names a file inside the root,
        # and before Q52 it resolved to `<drive>\c\...` and prompted.
        self._decision("cat %s" % self._msys(
            os.path.join(self.workspace, "in.txt")), "allow")

    def test_cd_in_msys_form_keeps_tracking(self):
        self._decision("cd %s && cat in.txt" % self._msys(self.workspace),
                       "allow")

    def test_outside_prompt_names_the_path_bash_will_open(self):
        reason = self._decision("cat /c/Users/nobody/q52-fake-target", "ask")
        self.assertIn(r"C:\Users\nobody\q52-fake-target", reason)
        self.assertNotIn(r"\c\Users\nobody", reason)

    def test_tmp_deny_names_the_real_temp_dir(self):
        # `/tmp` is the usertemp mount, not <drive>\tmp. The deny already fired
        # before Q52 -- on a path the command was never going to write.
        reason = self._decision("echo hi > /tmp/q52-fake-target", "deny")
        self.assertIn(
            os.path.join(os.path.realpath(tempfile.gettempdir()),
                         "q52-fake-target"),
            reason)

    def test_read_allow_prefix_in_msys_form_matches(self):
        # The dead-knob half of Q52: an entry written the way a Git Bash user
        # writes paths resolved onto another drive and exempted nothing.
        outside = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        target = os.path.join(outside, "shared.txt")
        with open(target, "w") as f:
            f.write("x\n")
        self._decision("cat %s" % sh(target), "allow", env_extra={
            "WORKSPACE_GUARD_READ_ALLOW_PREFIXES": self._msys(outside)})


class MsysEnvironmentTests(unittest.TestCase):
    """Q44: what the guard reads from the environment under Git Bash.

    MSYS rewrites path-shaped variables on the way into a native binary: the
    shell holds `HOME=/c/Users/x` and `TMP=/tmp`, and the Python it launches
    sees `C:\\Users\\x` and the real temp directory. Every path the guard
    derives from the environment rides on that conversion, and a leading-slash
    path is not absolute under ntpath -- so if it ever stopped, `resolved_home`
    would return None (no tilde expansion, Q43 undone) and the real temp
    directory would drop out of the host-temp roots, both silently.

    These assert the conversion, not the guard's parsing, and only mean
    anything in the environment that performs it.
    """

    def setUp(self):
        if os.name != "nt" or not os.environ.get("MSYSTEM"):
            self.skipTest("not running under MSYS/Git Bash on Windows")

    def test_home_arrives_in_native_form(self):
        self.assertIsNotNone(
            guard.resolved_home(),
            "resolved_home() is None under Git Bash: $HOME reached Python in "
            "MSYS form, which ntpath does not consider absolute",
        )

    def test_platform_temp_dir_is_a_host_temp_root(self):
        # tempfile.gettempdir() reads %TMP%, which is `/tmp` in the shell. In
        # MSYS form it resolves to <drive>\tmp -- a directory that does not
        # exist -- and the real temp dir stops being a host-temp root at all,
        # downgrading its `deny` tier to a plain `ask`.
        real_temp = os.path.realpath(tempfile.gettempdir())
        self.assertTrue(os.path.isabs(real_temp))
        self.assertIn(real_temp, guard.host_temp_roots(os.getcwd()))


class NativeToolTests(unittest.TestCase):
    """Q29: the native Read/Grep/Glob (read) and Edit/Write (write) tools get the
    same outside-workspace verdict as the equivalent bash command, routed through
    the shared classify_outside/decide core.

    The workspace lives under $HOME so an outside path is NOT classified as
    host-temp — that keeps the plain outside `ask` cleanly separated from the
    /tmp `deny`. No real sensitive paths are used as targets (repo rule)."""

    def setUp(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertTrue(home and os.path.isdir(home),
                        f"no home directory to build the fixture under: {home!r}")
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "proj")
        os.mkdir(self.workspace)
        with open(os.path.join(self.workspace, "in.txt"), "w") as f:
            f.write("hi\n")
        self.outside_dir = os.path.join(self.base, "outside")
        os.makedirs(self.outside_dir, exist_ok=True)
        self.outside = os.path.join(self.outside_dir, "secret.txt")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, tool, tool_input, env_extra=None, permission_mode=None,
             session_id=None, cwd=None):
        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = self.workspace
        for k, v in (env_extra or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        data = {"tool_name": tool, "tool_input": tool_input,
                "cwd": cwd or self.workspace}
        if permission_mode is not None:
            data["permission_mode"] = permission_mode
        if session_id is not None:
            data["session_id"] = session_id
        r = subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(data),
                           capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, f"hook errored: {r.stderr!r}")
        out = r.stdout.strip()
        return json.loads(out) if out else None

    def _decision(self, out):
        self.assertIsNotNone(out, "expected a decision, got defer")
        return out["hookSpecificOutput"]["permissionDecision"]

    # --- reads: Read / Grep / Glob ------------------------------------------

    def test_read_outside_asks(self):
        out = self._run("Read", {"file_path": self.outside})
        self.assertEqual(self._decision(out), "ask")

    def test_read_inside_defers(self):
        out = self._run("Read",
                        {"file_path": os.path.join(self.workspace, "in.txt")})
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_grep_outside_path_asks(self):
        out = self._run("Grep", {"pattern": "x", "path": self.outside_dir})
        self.assertEqual(self._decision(out), "ask")

    def test_glob_outside_path_asks(self):
        out = self._run("Glob",
                        {"pattern": "**/*.txt", "path": self.outside_dir})
        self.assertEqual(self._decision(out), "ask")

    def test_read_host_temp_denies(self):
        # Mirrors bash `cat /tmp/…`: host-temp is a steered deny, reads included.
        out = self._run("Read", {"file_path": "/tmp/q29-fake-target"})
        self.assertEqual(self._decision(out), "deny")

    def test_read_read_prefix_exempt_defers(self):
        # WORKSPACE_GUARD_READ_ALLOW_PREFIXES exempts READS under the prefix.
        allow = os.path.join(self.base, "allowed")
        os.makedirs(allow, exist_ok=True)
        out = self._run("Read", {"file_path": os.path.join(allow, "x.txt")},
                        env_extra={"WORKSPACE_GUARD_READ_ALLOW_PREFIXES": allow})
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_read_own_session_output_defers(self):
        # The agent reading back its own background-task output is exempt, same
        # as a bash `tail` of it (see SiblingSessionScratchE2ETests).
        root = guard.claude_tmp_root()
        slug = "-guardtest-native-%d" % os.getpid()
        session = "aaaaaaaa-1111-2222-3333-555555555555"
        d = os.path.join(root, slug, session, "tasks")
        os.makedirs(d, exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.join(root, slug), True)
        out = self._run("Read", {"file_path": os.path.join(d, "out.output")},
                        session_id=session)
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_read_unresolved_expansion_defers(self):
        # Native tools don't shell-expand; a `$` path is unresolvable -> defer.
        out = self._run("Read", {"file_path": "$HOME/x.txt"})
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_grep_missing_path_defers(self):
        # No path -> Grep searches cwd (in workspace) -> nothing to flag.
        out = self._run("Grep", {"pattern": "x"})
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_read_outside_bypass_denies(self):
        # bypassPermissions has no human to answer an ask -> deny for feedback.
        out = self._run("Read", {"file_path": self.outside},
                        permission_mode="bypassPermissions")
        self.assertEqual(self._decision(out), "deny")

    # --- writes: Edit / Write / NotebookEdit --------------------------------

    def test_write_outside_asks(self):
        out = self._run("Write", {"file_path": self.outside})
        self.assertEqual(self._decision(out), "ask")

    def test_edit_outside_asks(self):
        out = self._run("Edit", {"file_path": self.outside})
        self.assertEqual(self._decision(out), "ask")

    def test_write_host_temp_denies(self):
        out = self._run("Write", {"file_path": "/tmp/q29-fake-target"})
        self.assertEqual(self._decision(out), "deny")

    def test_write_inside_defers(self):
        out = self._run("Edit",
                        {"file_path": os.path.join(self.workspace, "in.txt")})
        self.assertIsNone(out, f"expected defer, got {out!r}")

    def test_write_read_prefix_not_exempt_asks(self):
        # The read-prefix exemption is READ-only: a WRITE under it still asks.
        allow = os.path.join(self.base, "allowed")
        os.makedirs(allow, exist_ok=True)
        out = self._run("Write", {"file_path": os.path.join(allow, "x.txt")},
                        env_extra={"WORKSPACE_GUARD_READ_ALLOW_PREFIXES": allow})
        self.assertEqual(self._decision(out), "ask")

    def test_notebook_edit_outside_asks(self):
        out = self._run("NotebookEdit",
                        {"notebook_path": os.path.join(self.outside_dir, "n.ipynb")})
        self.assertEqual(self._decision(out), "ask")


# --- Q51: the PowerShell tool ------------------------------------------------

# Lets a fixture pass `tool_input=None` to mean "omit the key entirely", which
# `None` as a default could not express.
_UNSET = object()


def ps(path):
    """Quote a native path for a PowerShell fixture — the `sh()` of this
    frontend, and deliberately not `sh()` itself.

    `shlex.quote` is POSIX quoting: it leaves a backslash bare, which is right
    for bash and wrong here only in the other direction — what actually breaks a
    Windows-CI fixture is a space in the interpolated path. Single quotes are
    literal in PowerShell, so they carry the backslashes through intact and
    survive a `C:\\Program Files`-shaped home.
    """
    return "'" + path.replace("'", "''") + "'"


def _ps_rows():
    """Every row the binder can be handed, PS_SPEC plus the `New-Item` variant
    the swap in `ps_analyze_segment` reaches. A row outside PS_SPEC is bound by
    the same code, so the shape invariants have to cover it too."""
    return dict(guard.PS_SPEC, __new_item_link__=guard.PS_NEW_ITEM_LINK_SPEC)


class PowerShellSpecShapeTests(unittest.TestCase):
    """Invariants the PS_SPEC table has to hold for the binder to be correct."""

    def test_spec_covers_documented_cmdlets(self):
        self.assertEqual(
            set(guard.PS_SPEC.keys()),
            {"get-content", "select-string", "import-csv", "import-clixml",
             "set-content", "add-content", "out-file", "tee-object",
             "export-csv", "export-clixml",
             "copy-item", "move-item", "remove-item", "rename-item",
             "new-item",
             # A function over `New-Item` rather than an alias of it, so it
             # needs a row instead of a PS_ALIASES entry (Q121).
             "mkdir"},
        )

    def test_new_item_specs_agree_on_parameter_names(self):
        # `ps_new_item_makes_link` reads `-ItemType` through whichever spec is
        # in hand, before the swap. Prefix resolution is a property of `names`,
        # so the two rows have to carry the same one or an abbreviation could
        # resolve one way before the swap and another way after.
        self.assertEqual(guard.PS_SPEC["new-item"]["names"],
                         guard.PS_NEW_ITEM_LINK_SPEC["names"])

    def test_the_link_row_moves_value_and_target_into_files(self):
        base, link = guard.PS_SPEC["new-item"], guard.PS_NEW_ITEM_LINK_SPEC
        for param in ("value", "target"):
            self.assertIn(param, base["consume"], f"-{param} in the base row")
            self.assertEqual(link["files"].get(param), "write",
                             f"-{param} in the link row")

    def test_positional_slots_are_declared_parameter_names(self):
        # A slot is a parameter name, not a role: binding `-Pattern` by name has
        # to close slot 0 so the file lands in slot 1. A typo'd slot name would
        # silently never match a file parameter and never be checked.
        rows = dict(_ps_rows(), __location__=guard.PS_LOCATION_SPEC)
        for name, row in rows.items():
            for slot in row["positional"]:
                self.assertIn(slot, row["names"],
                              f"{name}: positional slot {slot!r} is not a "
                              f"declared parameter")

    def test_file_roles_are_read_or_write(self):
        for name, row in _ps_rows().items():
            for param, role in row["files"].items():
                self.assertIn(role, ("read", "write"), f"{name}.-{param}")

    def test_file_and_consume_are_disjoint(self):
        # A parameter declared both ways would have its path swallowed as a
        # value — the silent-allow direction.
        for name, row in _ps_rows().items():
            self.assertFalse(set(row["files"]) & row["consume"],
                             f"{name}: parameter is both a file and a value")

    def test_aliases_resolve_to_real_rows(self):
        known = set(guard.PS_SPEC) | guard.PS_LOCATION_CMDS | guard.PS_KILL_CMDS
        for alias, target in guard.PS_ALIASES.items():
            self.assertIn(target, known, f"alias {alias!r} -> unknown {target!r}")

    def test_kill_selectors_are_declared_values(self):
        # A selector missing from `consume` would leave its value in the
        # positional stream, where a literal pid reads as the safe 'pid' mode —
        # `Stop-Process -Name 1234` would defer.
        self.assertTrue(guard.PS_KILL_SELECTORS <= guard.PS_KILL_SPEC["consume"])

    def test_posix_lookalike_aliases_do_not_reach_the_bash_spec(self):
        # `cat`, `rm`, `cp`, `mv`, `tee` name cmdlets with entirely different
        # flag sets here. Routing them to the SPEC row of the same name is the
        # aliasing mistake Q3 recorded.
        for alias in ("cat", "rm", "cp", "mv", "tee", "sc", "type"):
            self.assertIn(alias, guard.PS_ALIASES)
            self.assertIn(guard.PS_ALIASES[alias], guard.PS_SPEC)


class PowerShellTokenizerTests(unittest.TestCase):
    """The tokenizer is the load-bearing difference from the bash frontend."""

    def words(self, text):
        toks = guard.ps_tokenize(text)
        self.assertIsNotNone(toks, f"unexpected defer for {text!r}")
        return [t[1] for t in toks if t[0] == "word"]

    def test_backslash_is_a_path_character_not_an_escape(self):
        # The whole reason this is not shlex. In POSIX mode `C:\Users\x`
        # tokenizes to `C:Usersx`, which resolves INSIDE the project root.
        self.assertEqual(self.words(r"Get-Content C:\Users\bob\x"),
                         ["Get-Content", r"C:\Users\bob\x"])

    def test_shlex_would_have_eaten_the_backslashes(self):
        # Pins the premise above rather than trusting it.
        self.assertEqual(shlex.split(r"Get-Content C:\Users\bob\x"),
                         ["Get-Content", "C:Usersbobx"])

    def test_backtick_is_the_escape_character(self):
        # An escaped space joins the token; an unescaped one still separates.
        self.assertEqual(self.words("Get-Content a` b"), ["Get-Content", "a b"])
        self.assertEqual(self.words("Get-Content a b"), ["Get-Content", "a", "b"])

    def test_backtick_before_a_path_letter_is_the_letter(self):
        self.assertEqual(self.words(r"Get-Content `C:\x"), ["Get-Content", r"C:\x"])

    def test_single_quotes_are_literal(self):
        self.assertEqual(self.words(r"Get-Content 'C:\a b\$x'"),
                         ["Get-Content", r"C:\a b\$x"])

    def test_doubled_quote_inside_a_quoted_run(self):
        self.assertEqual(self.words("Get-Content 'it''s'"), ["Get-Content", "it's"])

    def test_unbalanced_quote_defers(self):
        self.assertIsNone(guard.ps_tokenize('Get-Content "unterminated'))
        self.assertIsNone(guard.ps_tokenize("Get-Content 'unterminated"))

    def test_dollar_marks_a_token_expandable(self):
        toks = guard.ps_tokenize(r'Get-Content $env:USERPROFILE\x')
        self.assertTrue(toks[1][2], "token with $ should be expandable")

    def test_dollar_inside_single_quotes_is_not_expandable(self):
        toks = guard.ps_tokenize(r"Get-Content '$env:USERPROFILE'")
        self.assertFalse(toks[1][2])

    def test_dollar_inside_double_quotes_is_expandable(self):
        toks = guard.ps_tokenize(r'Get-Content "$env:USERPROFILE"')
        self.assertTrue(toks[1][2])

    def test_stream_selector_glues_to_the_redirect(self):
        toks = guard.ps_tokenize(r"Get-Content a 2> C:\x")
        self.assertIn(("redir", "2>", False, False), toks)
        self.assertEqual([t[1] for t in toks if t[0] == "word"],
                         ["Get-Content", "a", r"C:\x"])

    def test_separators_split_segments(self):
        toks = guard.ps_tokenize("a | b; c && d")
        self.assertEqual([t[1] for t in toks if t[0] == "op"], ["|", ";", "&&"])

    def test_line_comment_is_dropped(self):
        self.assertEqual(self.words("Get-Content a # Get-Content C:\\x"),
                         ["Get-Content", "a"])

    def test_hash_inside_a_token_is_not_a_comment(self):
        self.assertEqual(self.words("Get-Content 'a#b'"), ["Get-Content", "a#b"])

    def test_block_comment_is_dropped(self):
        self.assertEqual(self.words("<# note #> Get-Content a"),
                         ["Get-Content", "a"])

    def test_backtick_newline_continues_the_line(self):
        self.assertEqual(self.words("Get-Content `\na"), ["Get-Content", "a"])


class PowerShellHereStringTests(unittest.TestCase):
    def test_literal_here_string_body_is_dropped(self):
        out = guard.ps_strip_here_strings("Set-Content x @'\n$(evil)\n'@\n")
        self.assertNotIn("evil", out)

    def test_expandable_body_survives_the_literal_only_pass(self):
        # It has to: PowerShell runs a `$(…)` written in an @"…"@ body, so the
        # subexpression scan needs to see it.
        text = 'Set-Content x @"\n$(Get-Content C:\\x)\n"@\n'
        self.assertIn("Get-Content C:", guard.ps_strip_here_strings(
            text, literal_only=True))
        self.assertNotIn("Get-Content C:", guard.ps_strip_here_strings(text))

    def test_unterminated_here_string_defers(self):
        self.assertIsNone(guard.ps_strip_here_strings('Set-Content x @"\nbody'))


class PowerShellSubexpressionTests(unittest.TestCase):
    def test_body_is_extracted_and_masked(self):
        masked, bodies = guard.ps_subexpressions(r"Write-Output $(Get-Content C:\x)")
        self.assertEqual(bodies, [r"Get-Content C:\x"])
        self.assertEqual(masked, "Write-Output $")

    def test_body_inside_double_quotes_is_extracted(self):
        _, bodies = guard.ps_subexpressions(r'Write-Output "$(Get-Content C:\x)"')
        self.assertEqual(bodies, [r"Get-Content C:\x"])

    def test_paren_in_quoted_prose_does_not_close_the_body(self):
        _, bodies = guard.ps_subexpressions(r'$(Get-Content "a)b" C:\x)')
        self.assertEqual(bodies, [r'Get-Content "a)b" C:\x'])

    def test_only_the_outermost_body_is_returned(self):
        # Descendants are the caller's business: it re-scans each body it
        # recurses into. Returning them here as well made that recursion
        # quadratic in bodies and exponential in nesting depth (Q64).
        _, bodies = guard.ps_subexpressions(r"$(a $(Get-Content C:\x))")
        self.assertEqual(bodies, [r"a $(Get-Content C:\x)"])

    def test_a_nested_body_is_found_by_re_scanning(self):
        _, bodies = guard.ps_subexpressions(r"$(a $(Get-Content C:\x))")
        self.assertEqual(guard.ps_subexpressions(bodies[0])[1],
                         [r"Get-Content C:\x"])

    def test_unbalanced_quote_is_not_closed_for_the_tokenizer(self):
        # Fabricating the missing quote here would hand the tokenizer a
        # balanced string and turn a defer into a parse.
        masked, _ = guard.ps_subexpressions('Get-Content "unterminated')
        self.assertIsNone(guard.ps_tokenize(masked))

    def _marks(self, cmd):
        text = guard.ps_strip_here_strings(cmd, literal_only=True)
        toks = guard.ps_tokenize(
            guard.ps_subexpressions(guard.ps_strip_here_strings(cmd))[0])
        return toks, guard.ps_subexpression_marks(text, toks)

    def test_each_token_names_the_bodies_written_in_it(self):
        # Q172: the numbers index `bodies`, so the segment walk can say where
        # each one sat.
        toks, marks = self._marks('Set-Location x; Write-Output "a$(b)c" $(d)')
        self.assertEqual([t[1] for t in toks],
                         ['Set-Location', 'x', ';', 'Write-Output', 'a$c', '$'])
        self.assertEqual(marks, [[], [], [], [], [0], [1]])

    def test_a_body_in_an_expandable_here_string_keeps_its_word(self):
        _, marks = self._marks('Set-Content x @"\n$(Get-Content y)\n"@')
        self.assertEqual(marks, [[], [], [0]])

    def test_a_string_already_holding_the_sentinel_places_nothing(self):
        # Its own byte could not be told from a marker, so every body falls
        # back to the cwd the string started in, as before Q172.
        _, marks = self._marks('Write-Output $(Get-Content y) "\x1e0\x1e"')
        self.assertIsNone(marks)


class PowerShellSubexpressionRecursionTests(unittest.TestCase):
    """Nested `$(…)` costs one analysis per level, not 2^n (Q64).

    `ps_subexpressions` used to return every descendant body alongside the
    outermost ones, and `_ps_analyze_command` then recursed into each and
    re-flattened it — so a body `n` deep was analyzed once per ancestor. 20
    levels meant 1,048,576 analyses and about 9 seconds, and a hook that stalls
    is one Claude Code abandons as a non-blocking error, leaving the guard
    enforcing nothing. Counting calls rather than clocking them keeps this
    honest on a loaded CI box, where a timing assertion is either flaky or too
    loose to catch a regression.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        self.ctx = guard.build_context(
            {"cwd": self.workspace, "tool_input": {}})

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _nest(levels, inner="Get-Content /q64-fake-target"):
        return "$(" * levels + inner + ")" * levels

    def _depths(self, command):
        depths = []
        real = guard._ps_analyze_command

        def spy(cmd, ctx, base_cwd, depth=0, *rest):
            depths.append(depth)
            return real(cmd, ctx, base_cwd, depth, *rest)

        with mock.patch.object(guard, "_ps_analyze_command", spy):
            guard.ps_analyze_command(command, self.ctx, self.workspace)
        return depths

    def test_each_nesting_level_is_analyzed_exactly_once(self):
        # Pre-fix: 4096 calls for 12 levels. One per level plus the outer
        # command is the whole budget.
        self.assertEqual(len(self._depths(self._nest(12))), 13)

    def test_recursion_stops_at_the_cap(self):
        # Two-sided, matching the bash side's cap test: neither a cap that
        # stopped firing nor one that runs away slips back in.
        self.assertEqual(max(self._depths(self._nest(60))),
                         guard.MAX_SUBST_DEPTH)

    def test_an_offender_nested_at_the_cap_is_still_found(self):
        offenders, guarded = guard.ps_analyze_command(
            self._nest(guard.MAX_SUBST_DEPTH), self.ctx, self.workspace)
        self.assertTrue(offenders)
        self.assertFalse(guarded)

    def test_nesting_past_the_cap_defers_rather_than_allows(self):
        # The unanalyzed tail must never read as clean: `allow` speaks for the
        # whole string, and past the cap the guard has not looked at it.
        offenders, guarded = guard.ps_analyze_command(
            self._nest(guard.MAX_SUBST_DEPTH + 1), self.ctx, self.workspace)
        self.assertFalse(offenders)
        self.assertFalse(guarded)


class PowerShellBindArgsTests(unittest.TestCase):
    """Parameter binding — the layer where a shifted operand becomes a silent
    allow."""

    def bind(self, cmdlet, text):
        toks = guard.ps_tokenize(text)
        return [(t, role) for t, _, _, role, _entry in
                guard.ps_bind_args(toks[1:], guard.PS_SPEC[cmdlet])]

    def entries(self, cmdlet, text):
        """`(token, entry)` per bound operand — the Q76 half of the contract."""
        toks = guard.ps_tokenize(text)
        return [(t, entry) for t, _, _, _role, entry in
                guard.ps_bind_args(toks[1:], guard.PS_SPEC[cmdlet])]

    def test_positional_path(self):
        self.assertEqual(self.bind("get-content", r"Get-Content C:\x"),
                         [(r"C:\x", "read")])

    def test_named_path(self):
        self.assertEqual(self.bind("get-content", r"Get-Content -Path C:\x"),
                         [(r"C:\x", "read")])

    def test_literalpath_is_a_file_parameter(self):
        self.assertEqual(self.bind("get-content", r"Get-Content -LiteralPath C:\x"),
                         [(r"C:\x", "read")])

    def test_colon_bound_value(self):
        self.assertEqual(self.bind("get-content", r"Get-Content -Path:C:\x"),
                         [(r"C:\x", "read")])

    def test_unambiguous_prefix_resolves(self):
        self.assertEqual(self.bind("get-content", r"Get-Content -Pat C:\x"),
                         [(r"C:\x", "read")])

    def test_ambiguous_prefix_falls_back_to_a_switch(self):
        # `-P` matches Path and PipelineVariable. Unresolved, it reads as a
        # switch and the value stays a positional — so the file is still
        # checked, which is the safe way to be wrong.
        self.assertEqual(self.bind("get-content", r"Get-Content -P C:\x"),
                         [(r"C:\x", "read")])

    def test_value_taking_parameter_does_not_shift_the_operand(self):
        # Undeclared, `-Encoding` would leak UTF8 into slot 0 (-Path) and push
        # the real target into slot 1 (-Value), where it is never checked.
        self.assertEqual(
            self.bind("set-content", r"Set-Content -Encoding UTF8 C:\x hi"),
            [(r"C:\x", "write")])

    def test_named_binding_closes_its_positional_slot(self):
        # `-Pattern` bound by name means the file takes slot 1 (-Path), whatever
        # the order. A one-pass binder gives it slot 0 and never checks it.
        self.assertEqual(
            self.bind("select-string", r"Select-String -Pattern foo C:\x"),
            [(r"C:\x", "read")])
        self.assertEqual(
            self.bind("select-string", r"Select-String C:\x -Pattern foo"),
            [(r"C:\x", "read")])

    def test_destination_bound_by_name_frees_the_source_slot(self):
        self.assertEqual(
            self.bind("copy-item", r"Copy-Item -Destination C:\d C:\s"),
            [(r"C:\d", "write"), (r"C:\s", "read")])

    # --- the entry flag (Q76) -----------------------------------------------

    def test_remove_item_marks_every_operand_an_entry(self):
        self.assertEqual(self.entries("remove-item", r"Remove-Item a b c"),
                         [("a", True), ("b", True), ("c", True)])

    def test_move_item_marks_sources_but_not_the_destination(self):
        # `Move-Item x dirlink` moves INTO what the link names.
        self.assertEqual(self.entries("move-item", r"Move-Item src dst"),
                         [("src", True), ("dst", False)])
        self.assertEqual(
            self.entries("move-item", r"Move-Item -Destination dst src"),
            [("dst", False), ("src", True)])

    def test_copy_item_marks_nothing_an_entry(self):
        # A copy opens what the link names, so it follows the link.
        self.assertEqual(self.entries("copy-item", r"Copy-Item src dst"),
                         [("src", False), ("dst", False)])

    def test_a_read_cmdlet_marks_nothing_an_entry(self):
        self.assertEqual(self.entries("get-content", r"Get-Content x"),
                         [("x", False)])

    def test_recurse_leaves_the_entry_role_on_every_operand(self):
        # Q114 measured `Remove-Item -Recurse` over a directory link: it unlinks
        # the entry and leaves the target intact, so the withdrawal this used to
        # assert had nothing left to protect. Every spelling PowerShell accepts
        # is still listed, because each has to BIND as a switch -- one read as an
        # operand would be checked as a file rather than ignored.
        for text in (r"Remove-Item -Recurse a", r"Remove-Item -recurse a",
                     r"Remove-Item -RECURSE a", r"Remove-Item -Rec a",
                     r"Remove-Item -Recurse:true a", r"Remove-Item a -Recurse",
                     r"Remove-Item -Force -Recurse a"):
            self.assertEqual(self.entries("remove-item", text), [("a", True)],
                             text)
        # And the switch changes nothing that was not already true without it.
        self.assertEqual(self.entries("remove-item", r"Remove-Item -Force a"),
                         [("a", True)])

    def test_an_expandable_switch_is_not_read_as_recurse(self):
        # `-Recurse:$true` carries a variable, so the binder cannot read it as
        # a parameter at all and it falls through to the operand list. That
        # costs nothing now that `-Recurse` withdraws nothing, but the operand
        # itself is expandable, so the string denies on it -- which is what the
        # end-to-end sibling pins.
        self.assertEqual(
            self.entries("remove-item", r"Remove-Item -Recurse:$true a"),
            [("-Recurse:$true", True), ("a", True)])

    def test_pattern_positional_is_not_a_file(self):
        self.assertEqual(self.bind("select-string", r"Select-String foo C:\x"),
                         [(r"C:\x", "read")])

    def test_value_positional_is_not_a_file(self):
        self.assertEqual(self.bind("set-content", r"Set-Content C:\x C:\y"),
                         [(r"C:\x", "write")])

    def test_trailing_operands_repeat_the_last_slot(self):
        self.assertEqual(self.bind("remove-item", r"Remove-Item C:\a C:\b C:\c"),
                         [(r"C:\a", "write"), (r"C:\b", "write"),
                          (r"C:\c", "write")])

    def test_switches_do_not_consume_the_operand(self):
        self.assertEqual(
            self.bind("remove-item", r"Remove-Item -Recurse -Force C:\x"),
            [(r"C:\x", "write")])

    def test_stop_parsing_marker_ends_binding(self):
        self.assertEqual(self.bind("get-content", r"Get-Content --% C:\x"), [])

    def test_negative_number_is_not_a_parameter(self):
        self.assertEqual(self.bind("get-content", r"Get-Content -Tail -5 C:\x"),
                         [(r"C:\x", "read")])


class PowerShellPathPartsTests(unittest.TestCase):
    def test_unquoted_array_operand_splits(self):
        self.assertEqual(guard.ps_path_parts(r"a,C:\x", False), ["a", r"C:\x"])

    def test_quoted_operand_keeps_its_comma(self):
        self.assertEqual(guard.ps_path_parts(r"a,b.txt", True), [r"a,b.txt"])


class PowerShellKillClassifyTests(unittest.TestCase):
    """Selection classification for `Stop-Process` (Q57)."""

    def classify(self, text):
        toks = guard.ps_tokenize(text)
        self.assertIsNotNone(toks, f"unexpected defer for {text!r}")
        return guard.ps_classify_kill([t for t in toks if t[0] == "word"])

    def test_pid_list_accepts_only_literal_digits(self):
        for tok in ("1234", "12,34"):
            self.assertTrue(guard.ps_pid_list(tok), tok)
        for tok in ("", "node", "12,", "12a"):
            self.assertFalse(guard.ps_pid_list(tok), tok)

    def test_non_kill_returns_none(self):
        self.assertIsNone(self.classify("Get-Process -Name node"))
        self.assertIsNone(self.classify("Get-Content in.txt"))
        self.assertIsNone(guard.ps_classify_kill([]))

    def test_aliases_and_case_are_kills(self):
        for text in ("Stop-Process -Name node", "stop-process -Name node",
                     "kill -Name node", "spps -Name node"):
            self.assertEqual(self.classify(text), ("name", ["node"]), text)

    def test_literal_pid_needs_no_anchor(self):
        for text in ("Stop-Process -Id 1234", "Stop-Process 1234",
                     "Stop-Process -Id 1234,5678", "Stop-Process -Id:1234"):
            self.assertEqual(self.classify(text)[0], "pid", text)

    def test_expandable_pid_is_not_a_pid(self):
        # `$p = Get-Process -Name node; Stop-Process -Id $p.Id` is host-wide, and
        # the hook cannot tell it from a pid the agent looked up.
        self.assertEqual(self.classify("Stop-Process -Id $p.Id"),
                         ("other", ["$p.Id"]))

    def test_name_binds_by_prefix_and_by_colon(self):
        for text in ("Stop-Process -Na node", "Stop-Process -Name:node"):
            self.assertEqual(self.classify(text), ("name", ["node"]), text)

    def test_no_selector_reads_as_pipeline_input(self):
        self.assertEqual(self.classify("Stop-Process"), ("other", []))
        self.assertEqual(self.classify("Stop-Process -Force"), ("other", []))

    def test_inputobject_is_anchorable_selection(self):
        self.assertEqual(self.classify("Stop-Process -InputObject $p"),
                         ("other", ["$p"]))

    def test_ordinary_value_parameter_is_not_selection(self):
        # Without `consume` handling, `SilentlyContinue` lands in the positional
        # stream and drags a by-pid kill into a deny.
        self.assertEqual(
            self.classify("Stop-Process -ErrorAction SilentlyContinue -Id 1234"),
            ("pid", []))

    def test_switches_are_not_selection(self):
        self.assertEqual(
            self.classify("Stop-Process -Id 1234 -Force -PassThru -WhatIf"),
            ("pid", []))

    def test_stop_parsing_tail_is_selection_it_cannot_vouch_for(self):
        self.assertEqual(self.classify("Stop-Process --% /IM node.exe")[0],
                         "other")


class PowerShellKillAnchorTests(unittest.TestCase):
    """Expansion handling in the PowerShell anchor check (Q57)."""

    def setUp(self):
        # A slash-separated root, so `os.path.basename` finds `repo` on a POSIX
        # test host as well as on Windows. Given `C:\ws\repo`, POSIX basename
        # returns the whole string and every assertion below tests the wrong
        # regex.
        self.anchor = guard.workspace_anchor_re("/ws/repo")

    def test_literal_path_anchors_with_either_separator(self):
        for tok in (r"C:\ws\repo\bin\*", "C:/ws/repo/bin/*", r"repo\bin"):
            self.assertTrue(
                guard.ps_kill_operand_anchored(tok, False, self.anchor), tok)

    def test_expandable_token_never_anchors(self):
        # PowerShell decides at runtime where this lands, so the `\repo\` in it
        # proves nothing — the same rule the file checks apply.
        self.assertFalse(guard.ps_kill_operand_anchored(
            r"$env:USERPROFILE\repo\bin", True, self.anchor))

    def test_partial_component_does_not_anchor(self):
        self.assertFalse(guard.ps_kill_operand_anchored(
            r"C:\ws\repo-branch1\bin", False, self.anchor))

    def test_unresolved_tilde_never_anchors(self):
        self.assertFalse(guard.ps_kill_operand_anchored(
            r"~someone\repo\bin", False, self.anchor))

    def test_no_anchor_available_denies_everything(self):
        self.assertFalse(guard.ps_kill_operand_anchored(
            r"C:\ws\repo\bin", False, None))


class PowerShellKillFixture(object):
    """Workspace and hook-invocation harness for the PowerShell kill suites.

    `wt-a` is this session's workspace and `wt-b` stands in for a sibling
    worktree. No process is ever signalled: the hook reads the command as a JSON
    string and the tests never invoke a shell on it. A mixin rather than a base
    TestCase so the loader doesn't collect it, and so neither suite re-runs the
    other's cases.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "wt-a")
        os.mkdir(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def _glob(self, *parts):
        return ps(os.path.join(self.base, *parts, "*"))

    def _out(self, command, permission_mode=None, env_extra=None):
        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = self.workspace
        env.update(env_extra or {})
        data = {"tool_name": "PowerShell", "cwd": self.workspace,
                "tool_input": {"command": command}}
        if permission_mode is not None:
            data["permission_mode"] = permission_mode
        r = subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(data),
                           capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, f"hook errored: {r.stderr!r}")
        out = r.stdout.strip()
        return json.loads(out) if out else None

    def _decision(self, command, expected, **kw):
        out = self._out(command, **kw)
        if expected == "defer":
            self.assertIsNone(out, f"expected defer for {command!r}, got {out!r}")
            return None
        self.assertIsNotNone(out, f"expected {expected}, got defer for {command!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"expected {expected!r} for {command!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]


class PowerShellUnanchoredKillEndToEndTests(PowerShellKillFixture,
                                            unittest.TestCase):
    """Decisions the script emits for a PowerShell `Stop-Process` (Q57)."""

    def test_kill_by_name_denies(self):
        for cmd in ("Stop-Process -Name node", "kill -Name node",
                    "spps -Name node -Force"):
            self._decision(cmd, "deny")

    def test_pipeline_kill_denies(self):
        # The idiomatic form, and the one an agent denied on -Name reaches for
        # next. Leaving it would make the -Name deny train the bypass.
        self._decision("Get-Process node | Stop-Process", "deny")

    def test_anchored_pipeline_defers(self):
        # Defer, not allow: an anchored kill is out of this hook's scope, and an
        # `allow` would short-circuit the user's own permission settings on a
        # destructive command.
        self._decision(
            "Get-Process | Where-Object { $_.Path -like %s } | Stop-Process"
            % self._glob("wt-a"), "defer")

    def test_sibling_worktree_filter_denies(self):
        self._decision(
            "Get-Process | Where-Object { $_.Path -like %s } | Stop-Process"
            % self._glob("wt-b"), "deny")

    def test_name_kill_denies_even_inside_an_anchored_pipeline(self):
        # A process name carries no path, so nothing around it can scope it.
        self._decision(
            "Get-Process | Where-Object { $_.Path -like %s } | "
            "Stop-Process -Name node" % self._glob("wt-a"), "deny")

    def test_kill_by_literal_pid_is_untouched(self):
        for cmd in ("Stop-Process -Id 1234", "Stop-Process 1234",
                    "Get-Process -Name node"):
            self._decision(cmd, "defer")

    def test_expandable_pid_denies(self):
        self._decision("Stop-Process -Id $p.Id", "deny")

    def test_anchor_does_not_carry_across_a_statement_boundary(self):
        for sep in (";", "\n", "&&"):
            self._decision(
                "Get-ChildItem %s%s Get-Process node | Stop-Process"
                % (ps(self.workspace), sep), "deny")

    def test_kill_in_a_script_block_is_seen(self):
        self._decision(
            "Get-Process node | ForEach-Object { Stop-Process -Id $_.Id }",
            "deny")
        self._decision(
            "Get-Process | Where-Object { $_.Path -like %s } | "
            "ForEach-Object { Stop-Process -Id $_.Id }" % self._glob("wt-a"),
            "defer")

    def test_kill_inside_a_subexpression_is_caught(self):
        self._decision("Write-Output $(Stop-Process -Name node)", "deny")

    def test_reason_names_the_powershell_rewrites(self):
        r = self._decision("Stop-Process -Name node", "deny")
        self.assertIn("node", r)
        self.assertIn("Stop-Process -Id", r)
        self.assertIn("Where-Object", r)
        self.assertIn(self.workspace, r)
        self.assertIn("WORKSPACE_GUARD_OVERRIDE", r)
        self.assertNotIn("pgrep", r)      # the bash rewrite, wrong shell

    def test_command_string_never_grants_an_override_here(self):
        # PowerShell has no `NAME=value cmd` prefix form, so the command string
        # is deliberately not read for an override: setting the variable the
        # PowerShell way sets it in the tool's shell, which is not the hook's
        # parent, so it must still deny. The tail then names a route this caller
        # can take rather than a prefix that has nowhere to sit (Q156).
        r = self._decision(
            "$env:WORKSPACE_GUARD_OVERRIDE='r'; Stop-Process -Name node", "deny")
        self.assertIn("the override is the operator's", r)
        self.assertNotIn("prefix the command with", r)

    def test_reason_never_routes_through_the_bash_tool(self):
        # A Bash re-issue of the cmdlet, bare or in a `pwsh -c` body, defers:
        # the Bash handler judges neither, and in `auto` a defer runs (Q315).
        # So the reason names the operator's route and warns off that one.
        r = self._decision("Stop-Process -Name node", "deny")
        self.assertNotIn("re-issue this through the Bash tool", r)
        self.assertIn("Do not re-issue it through the Bash tool", r)
        for cmd in ("WORKSPACE_GUARD_OVERRIDE=r Stop-Process -Name node",
                    'WORKSPACE_GUARD_OVERRIDE=r pwsh -c "Stop-Process -Name node"'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, self.workspace,
                                           project_dir=self.workspace,
                                           permission_mode="auto"))

    def test_override_downgrades_to_ask(self):
        out = self._out("Stop-Process -Name node",
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("stuck harness",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_bypass_mode_still_denies(self):
        self._decision("Stop-Process -Name node", "deny",
                       permission_mode="bypassPermissions")

    def test_bypass_reason_promises_no_prompt(self):
        # Q333, PowerShell frontend.
        for env in ({}, {"WORKSPACE_GUARD_OVERRIDE": "stuck harness"}):
            with self.subTest(env=env):
                assert_no_prompt_promise(self, self._decision(
                    "Stop-Process -Name node", "deny",
                    permission_mode="bypassPermissions", env_extra=env))

    # --- Q59: a clean guarded cmdlet never speaks for the kill ---------------

    def test_a_clean_guarded_cmdlet_never_speaks_for_a_kill(self):
        # These kills earn no offender — by literal pid, or anchored — but
        # `allow` speaks for the WHOLE string and short-circuits the user's own
        # permission settings, so the cmdlet must not launder them into one.
        for cmd in (r"Get-Content .\in.txt; Stop-Process -Id 1234",
                    r"Stop-Process -Id 1234; Get-Content .\in.txt",
                    r"Get-Content .\in.txt && kill 1234",
                    r"Get-Content .\in.txt; Get-Process | Where-Object "
                    r"{ $_.Path -like %s } | Stop-Process" % self._glob("wt-a"),
                    r"Get-Content .\in.txt; Get-Process | Where-Object "
                    r"{ $_.Path -like %s } | ForEach-Object "
                    r"{ Stop-Process -Id $_.Id }" % self._glob("wt-a")):
            self._decision(cmd, "defer")

    def test_a_kill_in_a_subexpression_suppresses_the_allow(self):
        # The body is masked out of the outer text, so the clean cmdlet and the
        # kill sit on opposite sides of the recursion.
        self._decision(r"Get-Content .\in.txt; $(Stop-Process -Id 1234)",
                       "defer")

    def test_a_guarded_cmdlet_with_no_kill_still_allows(self):
        self._decision(r"Get-Content .\in.txt", "allow")

    def test_an_offending_kill_outranks_a_clean_cmdlet(self):
        # Suppression removes the `allow`; it must not also swallow the deny.
        self._decision(r"Get-Content .\in.txt; Stop-Process -Name node", "deny")


class PowerShellTaskkillEndToEndTests(PowerShellKillFixture, unittest.TestCase):
    """Decisions for `taskkill` through the PowerShell frontend (Q58).

    The same verdicts the Bash frontend gives the same command — `taskkill` is
    one program, and the two frontends must not disagree about it.
    """

    def test_image_name_denies(self):
        for cmd in ("taskkill /IM node.exe", "taskkill /F /T /IM node.exe",
                    "TASKKILL.EXE /IM node.exe"):
            self._decision(cmd, "deny")

    def test_filter_denies(self):
        self._decision('taskkill /FI "IMAGENAME eq node.exe"', "deny")

    def test_no_selector_denies(self):
        self._decision("taskkill", "deny")

    def test_kill_by_literal_pid_is_untouched(self):
        for cmd in ("taskkill /PID 1234", "taskkill /F /PID 1234",
                    "taskkill /?"):
            self._decision(cmd, "defer")

    def test_expandable_pid_denies(self):
        self._decision("taskkill /PID $p", "deny")

    def test_anchored_filter_defers(self):
        self._decision("taskkill /FI %s"
                       % ps("WINDOWTITLE eq %s"
                            % os.path.join(self.base, "wt-a", "*")), "defer")

    def test_sibling_worktree_filter_denies(self):
        self._decision("taskkill /FI %s"
                       % ps("WINDOWTITLE eq %s"
                            % os.path.join(self.base, "wt-b", "*")), "deny")

    def test_upstream_anchor_does_not_reach_a_taskkill(self):
        # The divergence from `Stop-Process`: `taskkill` reads no pipeline, so a
        # filter written upstream of it is not what selects the processes.
        self._decision(
            "Get-Process | Where-Object { $_.Path -like %s } | "
            "taskkill /IM node.exe" % self._glob("wt-a"), "deny")

    def test_reason_names_the_taskkill_rewrites(self):
        r = self._decision("taskkill /IM node.exe", "deny")
        self.assertIn("node.exe", r)
        self.assertIn("taskkill /PID", r)
        self.assertIn("tasklist", r)
        self.assertNotIn("Where-Object", r)   # the Stop-Process rewrite

    def test_override_downgrades_to_ask(self):
        out = self._out("taskkill /IM node.exe",
                        env_extra={"WORKSPACE_GUARD_OVERRIDE": "stuck harness"})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_bypass_mode_still_denies(self):
        self._decision("taskkill /IM node.exe", "deny",
                       permission_mode="bypassPermissions")

    def test_a_clean_guarded_cmdlet_never_speaks_for_a_taskkill(self):
        # Q59's suppression has to reach this kill too: `taskkill /PID 1234`
        # earns no offender, which is exactly what leaves it available for a
        # clean `Get-Content` to launder into a blanket `allow`.
        for cmd in (r"Get-Content .\in.txt; taskkill /PID 1234",
                    r"taskkill /PID 1234; Get-Content .\in.txt",
                    r"Get-Content .\in.txt | taskkill /PID 1234",
                    r"Get-Content .\in.txt; $(taskkill /PID 1234)"):
            self._decision(cmd, "defer")

    def test_a_help_invocation_does_not_suppress_the_allow(self):
        # `taskkill /?` kills nothing, so there is no kill to speak for.
        self._decision(r"Get-Content .\in.txt; taskkill /?", "allow")

    def test_an_offending_taskkill_outranks_a_clean_cmdlet(self):
        # Suppression removes the `allow`; it must not also swallow the deny.
        self._decision(r"Get-Content .\in.txt; taskkill /IM node.exe", "deny")


class PowerShellEntryOperandTests(unittest.TestCase):
    """PowerShell judges an unlinked symlink by the link, as bash does (Q76).

    `Remove-Item ./link` unlinks the link and cannot reach what it points at,
    so resolving the final component reported a file the cmdlet never touches
    and asked about a boundary the command does not cross. `ENTRY_OPERANDS`
    fixed that for bash; the plan doc left PowerShell to this row.

    Pairs again, for the Q73 reason: each shape runs through both frontends and
    demands the same decision, so an assertion cannot pass by bash drifting to
    meet it. The controls carry the weight here — entry semantics must not
    reach a read, or a symlink could launder itself past the read exemptions.

    The fixture lives under $HOME so an outside sibling is a plain `outside`
    ask rather than a host-temp deny, and uses forward slashes: PowerShell
    accepts them, and a backslash is a literal filename character on the POSIX
    host this suite runs on, so `.\\link` would never resolve to the symlink.
    """

    def setUp(self):
        home = guard.resolved_home()
        self.assertTrue(home and os.path.isdir(home), f"no home: {home!r}")
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "proj")
        os.makedirs(os.path.join(self.workspace, "sub"))
        self.outside_dir = os.path.join(self.base, "outside")
        os.makedirs(self.outside_dir)
        for path, body in ((os.path.join(self.outside_dir, "secret.txt"), "s"),
                           (os.path.join(self.workspace, "plain.txt"), "p"),
                           (os.path.join(self.workspace, "sub/inner.txt"), "i")):
            with open(path, "w") as f:
                f.write(body + "\n")
        os.symlink(os.path.join(self.outside_dir, "secret.txt"),
                   os.path.join(self.workspace, "link"))
        os.symlink(os.path.join(self.outside_dir, "gone.txt"),
                   os.path.join(self.workspace, "dangling"))
        os.symlink(self.outside_dir, os.path.join(self.workspace, "dirlink"))
        os.symlink(os.path.join(self.workspace, "plain.txt"),
                   os.path.join(self.workspace, "inlink"))

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, tool, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name=tool)
        return "defer" if out is None \
            else out["hookSpecificOutput"]["permissionDecision"]

    def _agree(self, ps, bash, expected):
        self.assertEqual(self._decision("PowerShell", ps), expected, f"PS {ps!r}")
        self.assertEqual(self._decision("Bash", bash), expected, f"sh {bash!r}")

    # --- the fix ------------------------------------------------------------

    def test_unlinking_an_outward_link_is_judged_by_the_link(self):
        self._agree("Remove-Item ./link", "rm ./link", "allow")

    def test_a_dangling_link_unlinks_the_same_way(self):
        # Nothing to resolve to at all; the entry is still the thing removed.
        self._agree("Remove-Item ./dangling", "rm ./dangling", "allow")

    def test_moving_and_renaming_a_link_are_entries_too(self):
        self._agree("Move-Item ./link ./new", "mv ./link ./new", "allow")
        self._agree("Rename-Item ./link new", "mv ./link ./new", "allow")

    def test_array_binding_marks_every_operand(self):
        self._agree("Remove-Item ./link ./dangling", "rm ./link ./dangling",
                    "allow")

    def test_literalpath_binds_the_entry_role(self):
        self._agree("Remove-Item -LiteralPath ./link", "rm ./link", "allow")

    # --- controls: entry must not reach a read or a follow-through write ----

    def test_reading_through_the_link_still_asks(self):
        # The load-bearing one. `Get-Content` follows the link, so the boundary
        # question is about the target -- exempting a final component on a read
        # path is how a symlink launders itself past a read exemption.
        self._agree("Get-Content ./link", "cat ./link", "ask")

    def test_writing_through_the_link_still_asks(self):
        self._agree("Set-Content ./link x", "echo x > ./link", "ask")

    def test_copy_reads_through_the_link(self):
        # `Copy-Item` opens what the link names, so it carries no entry role.
        self._agree("Copy-Item ./link ./c", "cp ./link ./c", "ask")

    def test_a_destination_keeps_following_links(self):
        # `Move-Item x dirlink` moves INTO what the link names -- the
        # `mv: sources` half of ENTRY_OPERANDS.
        self._agree("Move-Item ./plain.txt ./link", "mv ./plain.txt ./link",
                    "ask")

    def test_a_directory_link_in_the_middle_still_resolves(self):
        # Only the FINAL component is left alone.
        self._agree("Remove-Item ./dirlink/secret.txt",
                    "rm ./dirlink/secret.txt", "ask")

    # --- controls: ordinary paths unmoved -----------------------------------

    def test_ordinary_paths_are_unaffected(self):
        self._agree("Remove-Item ./plain.txt", "rm ./plain.txt", "allow")
        self._agree("Remove-Item ./sub/inner.txt", "rm ./sub/inner.txt", "allow")
        self._agree("Remove-Item ./inlink", "rm ./inlink", "allow")

    def test_an_outside_operand_and_a_traversal_still_ask(self):
        # Each frontend gets the path in its OWN quoting. A native Windows path
        # interpolated bare is read by the POSIX tokenizer as escapes --
        # `C:\\ws\\x` arrives as `C:wsx`, a relative name that lands back
        # inside the root and allows. That is what `sh()` and `ps()` are for,
        # and it is invisible on a POSIX host, where the path has no
        # backslashes to eat.
        target = os.path.join(self.outside_dir, "secret.txt")
        self._agree("Remove-Item %s" % ps(target), "rm %s" % sh(target), "ask")
        self._agree("Remove-Item ./sub/../../outside/secret.txt",
                    "rm ./sub/../../outside/secret.txt", "ask")

    def test_a_trailing_separator_names_a_directory_not_an_entry(self):
        self._agree("Remove-Item ./dirlink/", "rm ./dirlink/", "ask")

    # --- the last divergence Q114 closed ------------------------------------

    def test_an_expandable_recurse_switch_still_denies(self):
        # An expandable operand is an offender in its own right, whatever the
        # switch beside it binds to, so this stops here rather than reaching the
        # entry question at all. Pinned as a decision rather than as reasoning.
        self.assertEqual(
            self._decision("PowerShell", "Remove-Item -Recurse:$true ./dirlink"),
            "deny")

    def test_recurse_agrees_with_bash(self):
        # Was the one shape Q76 measured as divergent, and it was a withholding
        # rather than a finding: `-Recurse` might have walked into the link's
        # target on Windows, and the repo had not asked. It does not -- CI run
        # 32692159539, both hosts, both link kinds, target intact every time --
        # so this is a parity assertion now.
        self.assertEqual(
            self._decision("PowerShell", "Remove-Item -Recurse ./dirlink"),
            "allow")
        self.assertEqual(self._decision("Bash", "rm -rf ./dirlink"), "allow")


class PowerShellNewItemTests(unittest.TestCase):
    """Q103: `New-Item` had no PS_SPEC row, so neither operand was seen.

    The bash counterpart is Q80's `ln_operands` half -- sources and destination
    both checked, both in write context, because a hard link hands the source
    inode a second name inside the workspace. A symbolic link's target drops to
    a read where its link path is blocked anyway (Q208), which
    `SiblingCheckoutTests` asserts for both frontends. `New-Item` needs the same two
    halves plus one the bash side does not: `-Value` is the new file's content
    for every item type but a link, where the FileSystem provider takes it (and
    its `-Target` alias) as the path the link points at. So the role of one
    operand is decided by another parameter's value, which is why a PS_SPEC row
    alone could not do it.

    The row was written about the link forms. Ordinary creation was silent too
    -- `New-Item -ItemType File -Path <outside>` is a plain outside write with
    no link in it -- and one row closes both, so both are asserted here.

    No PowerShell on the host that measured this (`command -v pwsh powershell`
    exits 1 on macOS), so the parameter grammar is asserted as the hook reads
    it, not as PowerShell was observed to bind it. The Windows jobs run these
    fixtures but drive the same hook, so they do not settle it either.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        with open(os.path.join(self.workspace, "notes.md"), "w") as f:
            f.write("n\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name="PowerShell")
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("/q103-fake-target", reason)

    def _allows(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name="PowerShell")
        self.assertIsNotNone(out, f"expected allow, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("allow", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")

    # --- the link's target, the row's own measurement --------------------

    def test_symlink_target_outside_is_checked(self):
        self._asks_about_target(
            "New-Item -ItemType SymbolicLink -Path link "
            "-Target /q103-fake-target")

    def test_hardlink_target_outside_is_checked(self):
        self._asks_about_target(
            "New-Item -ItemType HardLink -Path link -Target /q103-fake-target")

    def test_junction_target_outside_is_checked(self):
        self._asks_about_target(
            "New-Item -ItemType Junction -Path link -Target /q103-fake-target")

    def test_the_ni_alias_agrees(self):
        self._asks_about_target(
            "ni -ItemType SymbolicLink -Path link -Target /q103-fake-target")

    def test_value_is_the_target_under_a_link_type(self):
        # `-Target` is the FileSystem provider's alias for `-Value`, so the two
        # spellings have to reach the same check.
        self._asks_about_target(
            "New-Item -ItemType SymbolicLink -Path link "
            "-Value /q103-fake-target")

    def test_the_target_binds_before_the_positional_path(self):
        # `-Target` and `-Path` share the write role, and the binder closes
        # every slot sharing a role when it binds one -- so this shape leans on
        # the positional loop repeating its last slot. Asserted because the
        # conflation would otherwise drop the link's own path silently.
        self._asks_about_target(
            "New-Item -ItemType SymbolicLink -Target /q103-fake-target link")

    def test_a_positional_link_path_with_a_named_target(self):
        self._asks_about_target(
            "New-Item -ItemType SymbolicLink link -Target /q103-fake-target")

    def test_the_colon_attached_form_binds(self):
        self._asks_about_target(
            "New-Item -ItemType:SymbolicLink -Path link "
            "-Target:/q103-fake-target")

    def test_the_type_alias_names_the_item_type(self):
        self._asks_about_target(
            "New-Item -Type SymbolicLink -Path link -Target /q103-fake-target")

    def test_an_abbreviated_link_type_still_reads_as_a_link(self):
        self._asks_about_target(
            "New-Item -ItemType Symbolic -Path link -Target /q103-fake-target")

    def test_an_unreadable_item_type_is_treated_as_a_link(self):
        # The secure direction: an `-ItemType $t` the hook cannot expand costs a
        # prompt on content that looks like a path, rather than losing a link
        # target silently.
        self._asks_about_target(
            "New-Item -ItemType $t -Path link -Target /q103-fake-target")

    # --- the link's own path --------------------------------------------

    def test_the_link_path_outside_is_checked(self):
        self._asks_about_target(
            "New-Item -ItemType SymbolicLink -Path /q103-fake-target "
            "-Target notes.md")

    # --- ordinary creation, which the row understated --------------------

    def test_creating_a_file_outside_is_checked(self):
        self._asks_about_target("New-Item -ItemType File -Path /q103-fake-target")

    def test_creating_a_directory_outside_is_checked(self):
        self._asks_about_target(
            "New-Item -ItemType Directory -Path /q103-fake-target")

    def test_a_positional_path_binds_without_the_parameter(self):
        self._asks_about_target("New-Item /q103-fake-target -ItemType File")

    def test_an_abbreviated_content_type_still_checks_the_path(self):
        self._asks_about_target("New-Item -ItemType d -Path /q103-fake-target")

    def test_an_array_operand_is_split(self):
        self._asks_about_target(
            "New-Item -ItemType File -Path a.txt,/q103-fake-target")

    # --- controls: content is not a path --------------------------------

    def test_value_under_a_content_type_is_not_a_path(self):
        # The direction that would cost friction rather than safety: file
        # content that happens to look like an outside path must not prompt.
        self._allows(
            "New-Item -ItemType File -Path made.txt -Value /q103-fake-target")

    def test_value_under_a_directory_type_is_not_a_path(self):
        self._allows(
            "New-Item -ItemType Directory -Path sub -Value /q103-fake-target")

    def test_value_under_an_abbreviated_content_type_is_not_a_path(self):
        self._allows(
            "New-Item -ItemType f -Path made.txt -Value /q103-fake-target")

    def test_no_item_type_cannot_be_a_link(self):
        # The FileSystem provider cannot create a link without `-ItemType`, so
        # this is decided rather than uncertain.
        self._allows("New-Item -Path made.txt -Value /q103-fake-target")

    def test_an_in_workspace_creation_still_allows(self):
        self._allows("New-Item -ItemType File -Path made.txt")


class PowerShellMkdirTests(unittest.TestCase):
    """Q121: `mkdir` and `md` are functions over `New-Item`, so its row missed
    them.

    Q103's row closed `New-Item -ItemType Directory -Path <outside>`, and left
    deferring the two spellings a session actually reaches for. `mkdir` is a
    PowerShell FUNCTION that calls the cmdlet rather than an alias of it, so
    `PS_ALIASES` never resolved it, and `md` is an alias of the function.

    It gets its own PS_SPEC row instead of an alias entry, which is Q3's rule:
    an alias whose parameter set diverges from the row it points at is the
    mistake. `mkdir` has no `-LiteralPath` and no `-ItemType`, so `New-Item`'s
    row would bind two parameters the function rejects.

    Its slot list and its `-Name` are measured rather than read --
    `tests/test_windows_mkdir_binding.py`, both hosts, CI run 32753995074. The
    first draft of the row had `positional=('path', 'value')` and omitted
    `-Name`, both from the documentation, and both were wrong: `mkdir two three`
    is a binding error, so there is one positional slot, and `-Name` exists. The
    assertions here are about how the hook reads a string, which is
    establishable anywhere.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name="PowerShell")
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        return out["hookSpecificOutput"]["permissionDecision"]

    def _asks_about_target(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name="PowerShell")
        self.assertIsNotNone(out, f"expected a decision, got defer for: {cmd!r}")
        reason = out["hookSpecificOutput"].get("permissionDecisionReason")
        self.assertEqual("ask", out["hookSpecificOutput"]["permissionDecision"],
                         f"for {cmd!r} (reason: {reason!r})")
        self.assertIn("/q121-fake-target", reason)

    # --- the row's own measurement: both spellings deferred --------------

    def test_mkdir_outside_is_checked(self):
        self._asks_about_target("mkdir /q121-fake-target")

    def test_the_md_alias_agrees(self):
        self._asks_about_target("md /q121-fake-target")

    def test_the_named_path_form_binds(self):
        self._asks_about_target("mkdir -Path /q121-fake-target")

    def test_a_switch_after_the_operand_does_not_displace_it(self):
        self._asks_about_target("mkdir /q121-fake-target -Force")

    def test_new_item_still_agrees(self):
        # The row Q103 wrote is untouched; this is the spelling it already had.
        self._asks_about_target(
            "New-Item -ItemType Directory -Path /q121-fake-target")

    # --- the divergence from New-Item's row ------------------------------

    def test_a_second_positional_repeats_the_path_slot(self):
        # One positional slot, so the binder repeats it and checks the second
        # operand too. PowerShell refuses the statement outright ("A positional
        # parameter cannot be found that accepts argument ..."), so this is a
        # prompt on something that cannot run -- the safe way to be wrong, and
        # the same treatment `New-Item a b` already gets.
        self._asks_about_target("mkdir inside /q121-fake-target")

    def test_the_named_value_form_is_not_a_path(self):
        # `-Value` is named-only and is content, so it is consumed.
        self.assertEqual(self._decision("mkdir inside -Value /q121-fake-target"),
                         "allow")

    def test_the_named_name_form_is_not_a_path(self):
        # `-Name` is a leaf name appended to `-Path`, as on `New-Item`. Omitted
        # from the row's first draft, which left it to fall into the positional
        # list and be checked as a path of its own.
        self.assertEqual(self._decision("mkdir inside -Name /q121-fake-target"),
                         "allow")

    # --- and it still stays quiet in the workspace -----------------------

    def test_an_in_workspace_creation_still_allows(self):
        self.assertEqual(self._decision("mkdir made"), "allow")
        self.assertEqual(self._decision("md made"), "allow")


class PowerShellNewItemTargetAliasControlTests(unittest.TestCase):
    """Measures PowerShell, not the hook (Q103).

    `PS_NEW_ITEM_LINK_SPEC` gives `-Value` and `-Target` one role because the
    FileSystem provider takes the second as an alias of the first, and the
    README says so. Every other assertion in this file is about how the hook
    reads a string, which a POSIX host can establish; this premise is about how
    PowerShell BINDS one, and nothing on a POSIX host can establish it at all.
    So it is asserted here and demonstrated only by the Windows jobs.

    The assertion is that the two spellings AGREE, which is the property being
    claimed and is robust to whether the runner can create a link at all: if
    both are refused for want of privilege they still agree, and the pair that
    would disprove the alias is one succeeding while the other does not. Where
    both succeed, the link each produced is checked to point at the same target,
    so agreement cannot be satisfied by two identical failures in the direction
    that matters.

    A runner that refuses to create a link at all skips, and the skip caps are
    deliberately left alone: `--max-skips 3` on the Git Bash job has no room for
    it, so "could not measure" comes back as a visible red rather than a green
    run that proved nothing. The orchestrating session measured the runner
    allowing `New-Item -ItemType SymbolicLink` on 2026-08-23, so it should not
    fire; if it does, that measurement is what has changed.
    """

    @classmethod
    def setUpClass(cls):
        cls.shell = shutil.which("pwsh") or shutil.which("powershell")
        if not cls.shell:
            raise unittest.SkipTest("no pwsh/powershell on this host")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self._tmp.name)
        self.target = os.path.join(self.dir, "target.txt")
        with open(self.target, "w") as f:
            f.write("t\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _new_link(self, param, name):
        """Create a link with `-Target` or `-Value`. Returns (rc, combined)."""
        link = os.path.join(self.dir, name)
        script = ("$ErrorActionPreference='Stop'; "
                  "New-Item -ItemType SymbolicLink "
                  f"-Path '{link}' -{param} '{self.target}'")
        r = subprocess.run([self.shell, "-NoProfile", "-Command", script],
                           capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr), link

    def test_target_and_value_bind_the_same_parameter(self):
        t_rc, t_out, t_link = self._new_link("Target", "by-target")
        v_rc, v_out, v_link = self._new_link("Value", "by-value")
        self.assertEqual(
            t_rc == 0, v_rc == 0,
            "-Target and -Value disagree, so they are not aliases: "
            f"-Target rc={t_rc} ({t_out.strip()!r}); "
            f"-Value rc={v_rc} ({v_out.strip()!r})")
        if t_rc != 0:
            self.skipTest(
                "the runner refused to create a symlink for both spellings, "
                f"so the alias holds vacuously here: {t_out.strip()!r}")
        for link in (t_link, v_link):
            self.assertTrue(os.path.islink(link) or os.path.exists(link), link)
            self.assertEqual(os.path.realpath(link),
                             os.path.realpath(self.target), link)


class PowerShellNewItemLinkClassifierTests(unittest.TestCase):
    """`ps_new_item_makes_link` on its own, where the end-to-end cases cannot
    separate "read the item type wrong" from "bound the operand wrong"."""

    def _makes_link(self, cmd):
        tokens = guard.ps_tokenize(cmd)
        words = guard.ps_strip_head([t for t in tokens if t[0] == "word"])
        return guard.ps_new_item_makes_link(words[1:],
                                            guard.PS_SPEC["new-item"])

    def test_link_types(self):
        for t in ("SymbolicLink", "symboliclink", "HardLink", "Junction",
                  "sym", "h", "j", "SYMBOLICLINK"):
            self.assertTrue(self._makes_link(f"New-Item -ItemType {t} x"),
                            f"-ItemType {t}")

    def test_content_types(self):
        for t in ("File", "file", "Directory", "dir", "d", "f", "FILE"):
            self.assertFalse(self._makes_link(f"New-Item -ItemType {t} x"),
                             f"-ItemType {t}")

    def test_absent_item_type_is_not_a_link(self):
        self.assertFalse(self._makes_link("New-Item -Path x -Value y"))

    def test_an_unreadable_item_type_is_a_link(self):
        self.assertTrue(self._makes_link("New-Item -ItemType $t -Path x"))

    def test_a_trailing_item_type_with_no_value_is_a_link(self):
        self.assertTrue(self._makes_link("New-Item -Path x -ItemType"))

    def test_an_unknown_type_is_a_link(self):
        # Another provider's type, or a typo. Checking `-Value` as a path there
        # costs a prompt at worst; the reverse loses a target.
        self.assertTrue(self._makes_link("New-Item -ItemType Key x"))

    def test_stop_parsing_ends_the_scan(self):
        self.assertFalse(self._makes_link("New-Item x --% -ItemType SymbolicLink"))


class PowerShellInterpreterSuppressesAllowTests(unittest.TestCase):
    """PowerShell withholds `allow` from interpreter code, as bash does (Q73).

    Q72 fixed this for bash and the PowerShell frontend kept vouching:
    `Get-Content .\\README.md; python3 -c '…'` returned `allow`, and `allow`
    speaks for the WHOLE string, so a clean cmdlet was short-circuiting the
    user's own permission settings on code the hook cannot read.

    The pairs below are the point. Each asserts the two frontends reach the SAME
    decision on the same shape, because a divergence is what the item is about
    -- an assertion naming only PowerShell would pass just as well if bash
    drifted to meet it.

    Withheld, never escalated: these land on `defer`, which is what bash does.
    Raising an `ask` would absorb Q74, a separate item. Targets are synthetic
    (repo rule); nothing here is executed.
    """

    PY = "import os"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)
        os.makedirs(os.path.join(self.workspace, "scripts"))
        for rel in ("README.md", "scripts/run.py"):
            with open(os.path.join(self.workspace, rel), "w") as f:
                f.write("hi\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _decision(self, tool, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name=tool)
        if out is None:
            return "defer"
        return out["hookSpecificOutput"]["permissionDecision"]

    def _agree(self, ps, bash, expected):
        got_ps = self._decision("PowerShell", ps)
        got_sh = self._decision("Bash", bash)
        self.assertEqual(got_ps, expected, f"PowerShell {ps!r}")
        self.assertEqual(got_sh, expected, f"Bash {bash!r}")

    def test_inline_code_suppresses_the_allow_on_both(self):
        self._agree("Get-Content .\\README.md; python3 -c '%s'" % self.PY,
                    "cat ./README.md; python3 -c '%s'" % self.PY, "defer")

    def test_the_e_spelling_suppresses_too(self):
        self._agree("Get-Content .\\README.md; node -e 'console.log(1)'",
                    "cat ./README.md; node -e 'console.log(1)'", "defer")

    def test_a_repl_with_no_operand_suppresses(self):
        self._agree("Get-Content .\\README.md; python3",
                    "cat ./README.md; python3", "defer")

    def test_a_stdin_dash_suppresses(self):
        self._agree("Get-Content .\\README.md; python3 -",
                    "cat ./README.md; python3 -", "defer")

    def test_a_module_operand_suppresses_on_both(self):
        # `-m` is read inside `interp_code_source`, which both frontends call,
        # so the fix reaches PowerShell without a second code path. Asserted as
        # a pair anyway: this class exists because Q72 landed on bash alone, and
        # a PowerShell-only assertion would pass just as well if bash drifted to
        # meet it. (Q143)
        self._agree("Get-Content .\\README.md; python3 -m unittest",
                    "cat ./README.md; python3 -m unittest", "defer")

    def test_an_unlisted_option_withholds_the_allow_on_both(self):
        # Past an option outside `INTERP_OPTIONS` the walk cannot say which
        # word is the script, so the resident one no longer vouches. (Q402)
        self._agree("Get-Content .\\README.md; python3 -Z .\\scripts\\run.py",
                    "cat ./README.md; python3 -Z ./scripts/run.py", "defer")

    def test_a_workspace_resident_script_still_vouches(self):
        # Repo-resident code is what the boundary already trusts. Without this
        # exemption the rule costs far more friction than it buys.
        self._agree("Get-Content .\\README.md; python3 .\\scripts\\run.py",
                    "cat ./README.md; python3 ./scripts/run.py", "allow")

    def test_a_query_flag_runs_no_code_and_still_vouches(self):
        self._agree("Get-Content .\\README.md; python3 --version",
                    "cat ./README.md; python3 --version", "allow")

    def test_interpreter_code_on_another_host_is_left_alone(self):
        # `ssh h python3 -c …` runs elsewhere, so the local boundary has no
        # claim on it -- the locality rule `shell_c_bodies` already applies.
        self._agree("Get-Content .\\README.md; ssh h python3 -c '%s'" % self.PY,
                    "cat ./README.md; ssh h python3 -c '%s'" % self.PY, "allow")

    def test_a_clean_cmdlet_alone_still_allows(self):
        # The control: suppression must not reach a string with no interpreter
        # in it, or the item would read as fixed while having broken the guard.
        self._agree("Get-Content .\\README.md", "cat ./README.md", "allow")

    def test_windows_spellings_of_the_interpreter_suppress(self):
        # PowerShell resolves a command name case-insensitively and PATHEXT
        # makes the extension optional, so these are one command. Matching only
        # the bare lowercase spelling would leave the defect reachable on the
        # one platform this frontend runs on.
        for cmd in ("Get-Content .\\README.md; Python3.exe -c '%s'" % self.PY,
                    "Get-Content .\\README.md; PYTHON3 -c '%s'" % self.PY,
                    "Get-Content .\\README.md; .\\venv\\Scripts\\python.exe -c '%s'"
                    % self.PY):
            self.assertEqual(self._decision("PowerShell", cmd), "defer", cmd)


class PowerShellEndToEndTests(unittest.TestCase):
    """Decisions the script emits for `tool_name: PowerShell`.

    The workspace lives under $HOME so an outside sibling is a plain `outside`
    ask rather than a host-temp deny. Windows-native targets are synthetic
    placeholders (repo rule) — the check is lexical, so nothing needs to exist.
    """

    OUT = r"C:\q51-fake-target\x"

    def setUp(self):
        home = guard.resolved_home()                      # Q43: not $HOME
        self.assertTrue(home and os.path.isdir(home),
                        f"no home directory to build the fixture under: {home!r}")
        self._tmp = tempfile.TemporaryDirectory(dir=home)
        self.base = os.path.realpath(self._tmp.name)
        self.workspace = os.path.join(self.base, "proj")
        os.makedirs(os.path.join(self.workspace, "docs"))
        for rel in ("in.txt", "docs/note.md"):
            with open(os.path.join(self.workspace, rel), "w") as f:
                f.write("hi\n")
        self.outside_dir = os.path.join(self.base, "outside")
        os.makedirs(self.outside_dir)
        self.outside = os.path.join(self.outside_dir, "secret.txt")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, command, *, tool="PowerShell", tool_input=_UNSET,
             permission_mode=None, cwd=None):
        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = self.workspace
        data = {"tool_name": tool, "cwd": cwd or self.workspace,
                "tool_input": {"command": command}
                if tool_input is _UNSET else tool_input}
        if tool_input is None:
            data.pop("tool_input")
        if permission_mode is not None:
            data["permission_mode"] = permission_mode
        r = subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(data),
                           capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, f"hook errored: {r.stderr!r}")
        out = r.stdout.strip()
        return json.loads(out) if out else None

    def _decide(self, command, expected, **kw):
        out = self._run(command, **kw)
        self.assertIsNotNone(out, f"expected {expected}, got defer for {command!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(
            got, expected,
            f"expected {expected!r} for {command!r}; got {got!r} (reason: "
            f"{out['hookSpecificOutput'].get('permissionDecisionReason')!r})")
        return out

    def _defer(self, command, **kw):
        out = self._run(command, **kw)
        self.assertIsNone(out, f"expected defer for {command!r}, got {out!r}")

    # --- the gap Q51 closes --------------------------------------------------

    def test_native_windows_path_is_not_mangled_into_the_workspace(self):
        # Routed through the POSIX tokenizer this becomes `C:q51-fake-targetx`,
        # resolves under the project root, and allows silently.
        self._decide(r"Get-Content C:\q51-fake-target\x", "ask")

    def test_powershell_never_reaches_the_bash_handler(self):
        # `cat` is Get-Content here. Under the bash SPEC row the same string
        # would parse with cat's (empty) flag set — a different grammar.
        self._decide(r"cat C:\q51-fake-target\x", "ask")

    def test_missing_command_field_asks_rather_than_defers(self):
        # The field name is read off the installed binary, not documented
        # schema. Deferring here would be indistinguishable from the wiring bug
        # it would be hiding: a guard that reports itself active and checks
        # nothing.
        out = self._run(None, tool_input={"timeout": 5})
        self.assertIsNotNone(out, "a PowerShell call with no command must not defer")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("tool_input.command", reason)
        # This ask is emitted directly rather than through `decide`, and it used
        # to name the guard in prose. It carries the same opener as every other
        # blocking reason, and names the guard exactly once.
        self.assertTrue(reason.startswith(guard.ATTRIBUTION), reason)
        self.assertEqual(reason.count("workspace-guard"), 1, reason)

    def test_absent_tool_input_asks(self):
        out = self._run(None, tool_input=None)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    # --- parity with the bash frontend ---------------------------------------

    def test_read_outside_asks(self):
        self._decide("Get-Content %s" % ps(self.outside), "ask")

    def test_read_inside_allows(self):
        self._decide("Get-Content in.txt", "allow")

    def test_write_outside_asks(self):
        self._decide("Set-Content %s hi" % ps(self.outside), "ask")

    def test_out_file_outside_asks(self):
        self._decide("Out-File -FilePath %s" % ps(self.outside), "ask")

    def test_select_string_outside_asks(self):
        self._decide("Select-String -Pattern foo %s" % ps(self.outside), "ask")

    def test_copy_item_outside_destination_asks(self):
        self._decide("Copy-Item in.txt %s" % ps(self.outside), "ask")

    def test_redirect_target_outside_asks_whatever_the_command(self):
        # Q26 parity: a redirect is a shell-level write, honored even though
        # Write-Output is not a guarded cmdlet.
        self._decide("Write-Output hi > %s" % ps(self.outside), "ask")

    def test_redirect_target_inside_defers(self):
        self._defer("Write-Output hi > out.txt")

    def test_unguarded_cmdlet_defers(self):
        self._defer(r"Get-ChildItem C:\q51-fake-target")

    def test_bypass_permissions_denies(self):
        self._decide("Get-Content %s" % ps(self.outside), "deny",
                     permission_mode="bypassPermissions")

    # --- location tracking ---------------------------------------------------

    def test_set_location_moves_the_resolution_base(self):
        self._decide("Set-Location %s; Get-Content secret.txt"
                     % ps(self.outside_dir), "ask")

    def test_set_location_inside_still_allows(self):
        self._decide("Set-Location docs; Get-Content note.md", "allow")

    def test_untracked_location_flags_relative_operands(self):
        out = self._decide("Set-Location $d; Get-Content secret.txt", "deny")
        self.assertIn("untracked",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_bare_cd_drops_tracking(self):
        self._decide("cd; Get-Content secret.txt", "deny")

    def test_pop_location_drops_tracking(self):
        self._decide("Push-Location docs; Pop-Location; Get-Content note.md", "deny")

    # --- a subexpression resolves where it sits (Q172) ------------------------

    def test_a_subexpression_after_set_location_resolves_there(self):
        # Pre-fix every one of these was silent: the body was judged against
        # the workspace the string started in, where `secret.txt` is inside.
        for body in ('$(Get-Content secret.txt)', '"$(Get-Content secret.txt)"',
                     '@(Get-Content secret.txt)',
                     '$(Write-Output $(Get-Content secret.txt))',
                     '@"\n$(Get-Content secret.txt)\n"@'):
            for sep in ('; ', '\n'):
                with self.subTest(body=body, sep=sep):
                    self._decide("Set-Location %s%sWrite-Output %s"
                                 % (ps(self.outside_dir), sep, body), "ask")

    def test_a_subexpression_before_set_location_resolves_where_it_started(self):
        self._defer("Write-Output $(Get-Content in.txt); Set-Location %s"
                    % ps(self.outside_dir))

    def test_a_subexpression_in_set_locations_arguments_runs_before_it(self):
        # The body builds the argument the `Set-Location` then runs with, so it
        # resolves where the string stood -- not in the location the call
        # leaves behind, which here is untracked and would deny.
        self._defer("Set-Location $(Get-Content in.txt)")

    def test_identical_bodies_are_placed_apart(self):
        # Keying on body text would collapse these into one placement.
        self._decide("Write-Output $(Get-Content secret.txt); Set-Location %s; "
                     "Write-Output $(Get-Content secret.txt)"
                     % ps(self.outside_dir), "ask")

    def test_set_location_inward_stops_naming_a_path_nothing_reads(self):
        # Pre-fix this asked about `outside/in.txt`, a file the command never
        # opens.
        self._defer("Set-Location %s; Write-Output $(Get-Content in.txt)"
                    % ps(self.workspace), cwd=self.outside_dir)

    def test_an_untracked_location_reaches_the_subexpression(self):
        out = self._decide("Set-Location $d; Write-Output $(Get-Content secret.txt)",
                           "deny")
        self.assertIn("untracked",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    # --- deferring, and what must not defer ----------------------------------

    def test_empty_command_defers(self):
        self._defer("   ")

    def test_unbalanced_quote_defers(self):
        self._defer('Get-Content "unterminated')

    def test_commented_out_command_defers(self):
        self._defer(r"# Get-Content C:\q51-fake-target\x")

    def test_expandable_operand_denies(self):
        out = self._decide(r"Get-Content $env:USERPROFILE\x", "deny")
        self.assertIn("Runtime-expanded",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_subexpression_body_is_analyzed(self):
        self._decide('Write-Output "$(Get-Content %s)"' % ps(self.outside), "ask")

    def test_script_block_body_is_analyzed(self):
        self._decide("Get-ChildItem | ForEach-Object { Get-Content %s }"
                     % ps(self.outside), "ask")

    def test_literal_here_string_body_is_inert(self):
        self._decide("Set-Content in.txt @'\nGet-Content %s\n'@" % ps(self.outside),
                     "allow")

    def test_expandable_here_string_body_is_analyzed(self):
        self._decide('Set-Content in.txt @"\n$(Get-Content %s)\n"@'
                     % ps(self.outside), "ask")

    def test_assignment_head_is_stripped(self):
        self._decide("$x = Get-Content %s" % ps(self.outside), "ask")

    def test_array_operand_flags_the_outside_element(self):
        # An unquoted comma-joined operand, so a synthetic Windows-native
        # target rather than the fixture path: quoting it would suppress the
        # split this is about, and the check is lexical either way.
        self._decide("Get-Content -Path in.txt,%s" % self.OUT, "ask")


class SessionGrantTests(unittest.TestCase):
    """The remembered-approval loop (Q139) and the worktree grant (Q144).

    Every case drives the real script over a real store, because the whole
    mechanism is two hook invocations agreeing about a file: a unit test over
    either half alone would pass with the other half disconnected.
    """

    def setUp(self):
        # Only $HOME is a real directory, because the store writes there. The
        # guarded paths are SYNTHETIC absolute paths that need not exist -- the
        # hook resolves them lexically -- and they must not live under a temp
        # root: `/tmp` is a built-in host-temp root that no env var can clear,
        # so a fixture there denies as host-temp on Linux and measures that
        # rule instead of this one. The pid keeps parallel shards apart.
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        # Rooted on the running drive rather than at a bare "/": on Windows a
        # leading slash is DRIVE-relative, so a bare "/x" resolves differently
        # in the hook process than in this one and the fixture stops measuring
        # what it names. Empty on POSIX, so the paths there are unchanged.
        tag = "q139-%d" % os.getpid()
        self.drive = os.path.splitdrive(os.getcwd())[0]
        self.proj = "%s%s%s-proj" % (self.drive, os.sep, tag)
        self.outside = "%s%s%s-outside" % (self.drive, os.sep, tag)
        self.target = os.path.join(self.outside, "notes.md")

    def run_hook(self, command, event="PreToolUse", enabled=True,
                 session="sess-1", tool=None, file_path=None):
        env = dict(os.environ)
        env["HOME"] = self.home
        env["CLAUDE_PROJECT_DIR"] = self.proj
        env.pop("WORKSPACE_GUARD_READ_ALLOW_PREFIXES", None)
        # The fixtures sit under the inherited $TMPDIR, which the guard would
        # otherwise classify as host temp and deny -- a venue artifact that has
        # nothing to do with what these cases measure.
        env.pop("TMPDIR", None)
        if enabled:
            env["WORKSPACE_GUARD_SESSION_GRANTS"] = "1"
        else:
            env.pop("WORKSPACE_GUARD_SESSION_GRANTS", None)
        data = {"cwd": self.proj, "session_id": session,
                "hook_event_name": event}
        if tool:
            data["tool_name"] = tool
            data["tool_input"] = {"file_path": file_path}
        else:
            data["tool_input"] = {"command": command}
        r = subprocess.run([sys.executable, str(SCRIPT)],
                           input=json.dumps(data), capture_output=True,
                           text=True, env=env, timeout=20)
        self.assertEqual(0, r.returncode, r.stderr)
        out = r.stdout.strip()
        if not out:
            return None
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"]

    # --- how a grant is keyed ------------------------------------------------

    def test_a_rooted_token_is_keyed_whatever_isabs_says(self):
        """The Windows regression, pinned so it cannot go quiet again.

        Since Python 3.13 `os.path.isabs()` reports False for a leading-slash
        path on Windows, because it is drive-relative there. Keying on isabs
        therefore returned None for every token on that platform, so nothing
        was ever recorded and no approval was ever remembered -- and the whole
        class passed on POSIX, where isabs says True. Joining against cwd is
        what makes the key right on both.
        """
        shape = guard.grant_shape("/q139-rooted/notes.md", "outside", None,
                                  os.getcwd())
        self.assertIsNotNone(shape)
        self.assertTrue(shape.startswith("outside:"), shape)
        self.assertTrue(shape.endswith("q139-rooted"), shape)

    def test_a_rooted_token_is_keyed_under_windows_path_semantics(self):
        """The same rule, exercised where it actually broke.

        The case above passes on POSIX with the bug present, because
        `os.path.isabs` says True there -- so on its own it would have gone on
        being green everywhere except the one job that failed. Swapping the
        path module to `ntpath` runs the Windows rules on any host, which is
        what makes this a gate rather than a note.
        """
        with mock.patch.object(guard.os, "path", ntpath):
            shape = guard.grant_shape("/q139-rooted/notes.md", "outside", None,
                                      "D:\\work")
        self.assertEqual("outside:D:\\q139-rooted", shape)

    def test_a_relative_token_is_not_keyed(self):
        """The conservative direction, and the reason the check is rootedness
        rather than "resolve everything": a relative token resolves against
        whatever cwd the command had after any `cd`, which this function cannot
        see. Guessing would grant a directory nobody approved."""
        self.assertIsNone(guard.grant_shape("notes.md", "outside", None,
                                            os.getcwd()))
        self.assertIsNone(guard.grant_shape("../up/notes.md", "outside", None,
                                            os.getcwd()))

    def test_an_unparseable_token_is_not_keyed(self):
        """A token the hook could not expand has no resolved home at all, so
        it stays askable rather than being remembered under a guess."""
        for cat in sorted(guard.UNPARSED_CATS):
            self.assertIsNone(guard.grant_shape("$f", cat, None, os.getcwd()))

    # --- the shape-grant lifecycle -----------------------------------------

    def test_first_read_asks_and_a_repeat_defers_after_the_tool_ran(self):
        cmd = "cat %s" % shlex.quote(self.target)
        self.assertEqual("ask", self.run_hook(cmd))
        self.assertIsNone(self.run_hook(cmd, event="PostToolUse"))
        self.assertIsNone(self.run_hook(cmd))

    def test_an_approved_ask_is_what_mints_a_grant(self):
        """The other side of the deny case: the store is empty until the tool
        runs, and holds exactly the approved directory afterwards."""
        cmd = "cat %s" % shlex.quote(self.target)
        self.run_hook(cmd)
        self.assertEqual(set(), self._stored_grants("workspace-guard"))
        self.run_hook(cmd, event="PostToolUse")
        self.assertEqual({"outside:%s" % os.path.realpath(self.outside)},
                         self._stored_grants("workspace-guard"))

    def test_the_grant_covers_the_directory_not_just_the_one_file(self):
        sibling = os.path.join(self.outside, "other.md")
        self.run_hook("cat %s" % shlex.quote(self.target))
        self.run_hook("cat %s" % shlex.quote(self.target), event="PostToolUse")
        self.assertIsNone(self.run_hook("cat %s" % shlex.quote(sibling)))

    def test_a_different_directory_still_asks(self):
        far = os.path.join("%s%s" % (self.drive, os.sep),
                           "q139-%d-further" % os.getpid(), "f.md")
        self.run_hook("cat %s" % shlex.quote(self.target))
        self.run_hook("cat %s" % shlex.quote(self.target), event="PostToolUse")
        self.assertEqual("ask", self.run_hook("cat %s" % shlex.quote(far)))

    def test_another_session_does_not_inherit_the_grant(self):
        cmd = "cat %s" % shlex.quote(self.target)
        self.run_hook(cmd)
        self.run_hook(cmd, event="PostToolUse")
        self.assertEqual("ask", self.run_hook(cmd, session="sess-2"))

    def test_with_the_feature_off_nothing_is_recorded_and_nothing_changes(self):
        """The control that makes every case above mean something: the same
        two calls, feature off, and the third still asks."""
        cmd = "cat %s" % shlex.quote(self.target)
        self.assertEqual("ask", self.run_hook(cmd, enabled=False))
        self.assertIsNone(self.run_hook(cmd, event="PostToolUse",
                                        enabled=False))
        self.assertEqual("ask", self.run_hook(cmd, enabled=False))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude",
                                                     "workspace-guard")))

    def test_post_tool_use_never_emits_a_decision(self):
        """A PostToolUse hook that printed a PreToolUse verdict would have
        Claude Code apply a decision to a call that already ran."""
        for enabled in (True, False):
            self.assertIsNone(
                self.run_hook("cat %s" % shlex.quote(self.target),
                              event="PostToolUse", enabled=enabled))

    def test_a_deny_is_never_remembered(self):
        """A deny never reached a human, so there is no approval to record.
        A sibling-checkout write denies; running the PostToolUse branch over
        it must not grant the path."""
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "a@b.c"],
                       check=True)
        subprocess.run(["git", "-C", repo, "config", "user.name", "t"],
                       check=True)
        with open(os.path.join(repo, "f.txt"), "w") as f:
            f.write("hi\n")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-qm", "i"], check=True)
        wt_a = os.path.join(repo, "wt-a")
        wt_b = os.path.join(repo, "wt-b")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q",
                        "-b", "a", wt_a], check=True)
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q",
                        "--detach", wt_b], check=True)
        self.proj = wt_a
        victim = os.path.join(wt_b, "f.txt")
        self.assertEqual("deny", self.run_hook(
            None, tool="Edit", file_path=victim))
        self.run_hook(None, event="PostToolUse", tool="Edit",
                      file_path=victim)
        # Assert the STORE, not the next verdict. A deny is never suppressed
        # whatever the store holds, so re-running the call passes with or
        # without the bug -- the question is whether a grant was minted with
        # no human approval behind it, and only the file answers that.
        self.assertEqual(set(), self._stored_grants("workspace-guard"))
        self.assertEqual("deny", self.run_hook(
            None, tool="Edit", file_path=victim))

    # --- the worktree grant --------------------------------------------------

    def _synthetic(self, name):
        """A rooted path that need not exist, on the drive this run uses."""
        return "%s%s%s-%d-%s" % (self.drive, os.sep, "q139", os.getpid(), name)

    def _stored_grants(self, namespace, session="sess-1"):
        """Every grant target on record, straight off disk."""
        path = os.path.join(self.home, ".claude", namespace, "session-grants",
                            session + ".json")
        if not os.path.exists(path):
            return set()
        with open(path) as f:
            return {g["target"] for g in json.load(f).get("grants", [])}

    def _grant_worktree(self, path, session="sess-1"):
        """Stand in for branch-guard, which is what writes this namespace.

        The path is stored resolved because that is what the producer stores
        (`worktree_add_path` returns a realpath). It matters on macOS, where
        the fixtures live under /var/folders and the guard resolves that to
        /private/var/folders -- an unresolved grant would silently never match.
        """
        store = os.path.join(self.home, ".claude", "bouncer", "session-grants")
        os.makedirs(store, exist_ok=True)
        with open(os.path.join(store, session + ".json"), "w") as f:
            json.dump({"grants": [{"target": os.path.realpath(path),
                                   "reason": "t", "ts": time.time()}]}, f)

    def test_a_granted_worktree_is_readable_and_writable(self):
        """The two verdicts differ on purpose. A worktree grant is an
        exemption -- it puts the path in-workspace -- so a bash command whose
        every operand is now in-workspace gets the same `allow` the session
        scratchpad and the read prefixes already get, while a native tool with
        nothing left to object to emits nothing. A shape grant is the other
        act, withdrawing one objection, and defers instead; the case below
        pins that."""
        wt = self._synthetic("wt")
        inside = os.path.join(wt, "f.md")
        self.assertEqual("ask", self.run_hook("cat %s" % shlex.quote(inside)))
        self._grant_worktree(wt)
        self.assertEqual("allow", self.run_hook("cat %s" % shlex.quote(inside)))
        self.assertIsNone(self.run_hook(None, tool="Edit", file_path=inside))

    def test_a_shape_grant_defers_rather_than_allowing(self):
        """The control for the case above: an `allow` speaks for the whole
        command and short-circuits the operator's own permission rules, which
        is wider than the approval they gave to one prompt."""
        cmd = "cat %s" % shlex.quote(self.target)
        self.run_hook(cmd)
        self.run_hook(cmd, event="PostToolUse")
        self.assertIsNone(self.run_hook(cmd))

    def test_a_worktree_grant_does_not_leak_to_a_sibling_path(self):
        wt = self._synthetic("wt")
        outside_file = os.path.join(self._synthetic("wt-other"), "f.md")
        self._grant_worktree(wt)
        self.assertEqual("ask",
                         self.run_hook("cat %s" % shlex.quote(outside_file)))

    def test_a_worktree_grant_is_inert_with_the_feature_off(self):
        wt = self._synthetic("wt")
        inside = os.path.join(wt, "f.md")
        self._grant_worktree(wt)
        self.assertEqual("ask", self.run_hook("cat %s" % shlex.quote(inside),
                                              enabled=False))



class SupervisePostureTests(unittest.TestCase):
    """Q84: `supervise` turns the deny classes back into prompts.

    The posture exists so an operator can watch the cross-checkout denies land
    as prompts before deciding to keep them, and it is an opt-in: `enforce` is
    the default and every unrecognised value falls back to it. What it can and
    cannot reach is the interesting part, so these cover the four categories it
    does reach, the one (`unparsed`) it deliberately does not, and the two
    things that outrank it -- `bypassPermissions` and a stricter sibling
    category in the same command.
    """

    ENV_VARS = ('WORKSPACE_GUARD_POSTURE', 'WORKSPACE_GUARD_TMP_ACTION',
                'WORKSPACE_GUARD_SIBLING_ACTION', 'WORKSPACE_GUARD_KILL_ACTION',
                'WORKSPACE_GUARD_CROSSSESSION_ACTION')

    SIBLING = ("/repo/main/x", "sibling",
               {"root": "/repo/main", "branch": "main",
                "corrected": "/repo/wt/x"})
    KILL = ("pkill", "kill",
            {"cmd": "pkill", "pattern": "ginkgo", "root": "/repo/wt"})
    CROSS = ("/tmp/claude-501/slug/other/scratchpad/x", "crosssession", None)
    EXPAND = ("$f", "expand", None)
    OUTSIDE = ("/q84-fake-target", "outside", None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.realpath(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _env(self, **kw):
        """Every knob explicitly empty, then the case's own values on top. An
        empty string reads as unset to all of them, so this pins the case
        against whatever the developer running the suite has exported."""
        env = {k: '' for k in self.ENV_VARS}
        env.update(kw)
        return mock.patch.dict(os.environ, env)

    def _decide(self, offenders, bypass=False, **ctx_kw):
        fields = dict(
            proj=self.workspace, cwd=self.workspace, session_id="",
            session_tmp_root=os.path.join(self.workspace, "no-such-tmp-root"),
            session_proj_dir=None, tmp_roots=(), tmp_allow=(),
            tmp_action="deny", read_prefixes=(), session_wt=None,
            override=None, kill_anchor=None)
        fields.update(ctx_kw)
        return guard.decide(offenders, guard.Ctx(**fields), bypass)

    def _supervised(self, offenders, **ctx_kw):
        """`decide` with every cross category supervised."""
        actions = {c: "ask" for c in guard.CROSS_ACTION_CATS}
        actions.update(ctx_kw.pop("actions", {}))
        return self._decide(offenders, cat_actions=actions, **ctx_kw)

    # --- reading the knobs --------------------------------------------------

    def test_posture_defaults_to_enforce(self):
        with self._env():
            self.assertEqual(guard.guard_posture(), "enforce")
            for cat in guard.SUPERVISABLE_CATS:
                self.assertEqual(guard.category_action(cat), "deny", cat)

    def test_unknown_posture_falls_back_to_enforce(self):
        # Not " SUPERVISE " -- that one is recognised, and the test below
        # pins the trim-and-fold that recognises it.
        for bogus in ("supervize", "supervise!", "1", "on", "ask"):
            with self._env(WORKSPACE_GUARD_POSTURE=bogus):
                self.assertEqual(guard.guard_posture(), "enforce", bogus)

    def test_supervise_is_the_all_categories_spelling(self):
        with self._env(WORKSPACE_GUARD_POSTURE="supervise"):
            self.assertEqual(guard.guard_posture(), "supervise")
            for cat in guard.SUPERVISABLE_CATS:
                self.assertEqual(guard.category_action(cat), "ask", cat)

    def test_posture_value_is_trimmed_and_case_folded(self):
        with self._env(WORKSPACE_GUARD_POSTURE="  SuperVise \n"):
            self.assertEqual(guard.guard_posture(), "supervise")

    def test_category_knob_overrides_the_posture(self):
        # Supervise everything except the kill: the more specific signal wins,
        # which is what makes the posture usable one category at a time.
        with self._env(WORKSPACE_GUARD_POSTURE="supervise",
                       WORKSPACE_GUARD_KILL_ACTION="deny"):
            self.assertEqual(guard.category_action("kill"), "deny")
            self.assertEqual(guard.category_action("sibling"), "ask")
            self.assertEqual(guard.category_action("hosttemp"), "ask")

    def test_category_knob_softens_without_any_posture(self):
        with self._env(WORKSPACE_GUARD_SIBLING_ACTION="ask"):
            self.assertEqual(guard.category_action("sibling"), "ask")
            self.assertEqual(guard.category_action("kill"), "deny")

    def test_unknown_category_value_falls_back_to_deny(self):
        # Under `supervise` too: a typo fails toward the boundary, not away
        # from it, so a misspelled knob cannot silently widen the guard.
        for env in ({}, {"WORKSPACE_GUARD_POSTURE": "supervise"}):
            with self._env(WORKSPACE_GUARD_SIBLING_ACTION="asky", **env):
                self.assertEqual(guard.category_action("sibling"), "deny", env)

    def test_tmp_action_contract_is_unchanged(self):
        # The knob Q84 generalized shipped before it. Unset, `ask` and a bogus
        # value all still mean what they meant with no posture in the picture.
        with self._env():
            self.assertEqual(guard.host_temp_action(), "deny")
        with self._env(WORKSPACE_GUARD_TMP_ACTION="ask"):
            self.assertEqual(guard.host_temp_action(), "ask")
        with self._env(WORKSPACE_GUARD_TMP_ACTION="bogus"):
            self.assertEqual(guard.host_temp_action(), "deny")

    def test_every_supervisable_category_has_an_env_name(self):
        self.assertEqual(set(guard.CATEGORY_ENV), set(guard.SUPERVISABLE_CATS))
        self.assertEqual(len(set(guard.CATEGORY_ENV.values())),
                         len(guard.SUPERVISABLE_CATS))

    def test_cross_action_cats_is_supervisable_minus_hosttemp(self):
        # hosttemp rides in `tmp_action`; the other three ride in `cat_actions`.
        # One category, one source -- this pins that split.
        self.assertEqual(set(guard.CROSS_ACTION_CATS),
                         set(guard.SUPERVISABLE_CATS) - {"hosttemp"})

    # --- what decide() does with them ---------------------------------------

    def test_cross_categories_deny_when_unsupervised(self):
        for offender in (self.SIBLING, self.KILL, self.CROSS):
            decision, _ = self._decide([offender])
            self.assertEqual(decision, "deny", offender[1])

    def test_cross_categories_ask_when_supervised(self):
        for offender in (self.SIBLING, self.KILL, self.CROSS):
            decision, _ = self._supervised([offender])
            self.assertEqual(decision, "ask", offender[1])

    def test_absent_cat_actions_denies(self):
        # A Ctx built without the field -- an older caller, or a test -- gets
        # the posture the guard shipped with rather than the loosest one.
        decision, _ = self._decide([self.SIBLING], cat_actions=None)
        self.assertEqual(decision, "deny")

    def test_strictest_category_governs_a_mixed_command(self):
        # One string, two classes, one still enforced: the deny stands. The
        # inverse -- softening `sibling` and having the kill ride along on it --
        # is the regression this exists to catch.
        decision, _ = self._supervised(
            [self.SIBLING, self.KILL], actions={"kill": "deny"})
        self.assertEqual(decision, "deny")
        decision, _ = self._supervised(
            [self.SIBLING, self.KILL], actions={"sibling": "deny"})
        self.assertEqual(decision, "deny")

    def test_bypass_permissions_outranks_the_posture(self):
        # `bypassPermissions` has nobody to answer a prompt, so the posture
        # reads UNDER that term and never over it.
        for offender in (self.SIBLING, self.KILL, self.CROSS):
            decision, _ = self._supervised([offender], bypass=True)
            self.assertEqual(decision, "deny", offender[1])

    def test_unparsed_is_not_supervisable(self):
        # `expand`/`untracked` deny because the person at the prompt sees the
        # same unexpanded token the hook did. Supervising the classes beside it
        # must not drag it along.
        decision, _ = self._supervised([self.EXPAND])
        self.assertEqual(decision, "deny")
        decision, _ = self._supervised([self.SIBLING, self.EXPAND])
        self.assertEqual(decision, "deny")

    def test_host_temp_still_reads_its_own_field(self):
        decision, _ = self._supervised([("/tmp/x", "hosttemp", None)],
                                       tmp_action="deny")
        self.assertEqual(decision, "deny")
        decision, _ = self._decide([("/tmp/x", "hosttemp", None)],
                                   tmp_action="ask")
        self.assertEqual(decision, "ask")

    def test_supervise_never_turns_a_block_into_an_allow(self):
        # The posture's safety claim: it moves a verdict between the two
        # blocking ones and never off them. Paired against the unsupervised
        # verdict so the assertion can actually fail.
        for offender in (self.SIBLING, self.KILL, self.CROSS):
            enforced, _ = self._decide([offender])
            supervised, _ = self._supervised([offender])
            self.assertEqual((enforced, supervised), ("deny", "ask"),
                             offender[1])

    # --- the softened verdict says so ---------------------------------------

    def test_softened_ask_names_the_knob_that_softened_it(self):
        _, reason = self._supervised([self.SIBLING])
        self.assertIn("WORKSPACE_GUARD_POSTURE", reason)
        self.assertIn("normally denies", reason)
        # The categorized body and its fix survive ahead of the note.
        self.assertIn("Sibling-checkout", reason)

    def test_unsoftened_verdicts_do_not_claim_supervision(self):
        # An `outside` path always asked, an overridden cross write always
        # asked, and a plain deny never asked. None of the three was softened
        # by anything, so none may say it was.
        _, plain_ask = self._decide([self.OUTSIDE])
        _, overridden = self._decide([self.SIBLING], override="deliberate")
        _, denied = self._decide([self.SIBLING])
        for reason in (plain_ask, overridden, denied):
            self.assertNotIn("normally denies", reason)

    def test_softened_reason_is_attributed_once(self):
        _, reason = self._supervised([self.KILL])
        self.assertTrue(reason.startswith(guard.ATTRIBUTION), reason)
        self.assertEqual(reason.count(guard.ATTRIBUTION), 1)

    # --- end to end: the env var reaches the emitted decision ---------------

    def _hook(self, cmd, **kw):
        return run_hook(cmd, self.workspace, project_dir=self.workspace, **kw)

    def _e2e(self, cmd, expected, **kw):
        out = self._hook(cmd, **kw)
        self.assertIsNotNone(out, f"expected a decision, got defer for {cmd!r}")
        got = out["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(got, expected, f"{cmd!r} under {kw!r}")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_e2e_kill_follows_the_posture(self):
        self._e2e("pkill -f ginkgo", "deny",
                  env_extra={"WORKSPACE_GUARD_POSTURE": None})
        reason = self._e2e("pkill -f ginkgo", "ask",
                           env_extra={"WORKSPACE_GUARD_POSTURE": "supervise"})
        self.assertIn("normally denies", reason)

    def test_e2e_category_knob_holds_a_category_back(self):
        self._e2e("pkill -f ginkgo", "deny",
                  env_extra={"WORKSPACE_GUARD_POSTURE": "supervise",
                             "WORKSPACE_GUARD_KILL_ACTION": "deny"})

    def test_e2e_category_knob_works_without_the_posture(self):
        self._e2e("pkill -f ginkgo", "ask",
                  env_extra={"WORKSPACE_GUARD_POSTURE": None,
                             "WORKSPACE_GUARD_KILL_ACTION": "ask"})

    def test_e2e_host_temp_follows_the_posture(self):
        self._e2e("cat /tmp/q84-hosttemp-x", "deny",
                  env_extra={"WORKSPACE_GUARD_POSTURE": None,
                             "WORKSPACE_GUARD_TMP_ACTION": None})
        self._e2e("cat /tmp/q84-hosttemp-x", "ask",
                  env_extra={"WORKSPACE_GUARD_POSTURE": "supervise",
                             "WORKSPACE_GUARD_TMP_ACTION": None})

    def test_e2e_bypass_permissions_still_denies(self):
        self._e2e("pkill -f ginkgo", "deny",
                  permission_mode="bypassPermissions",
                  env_extra={"WORKSPACE_GUARD_POSTURE": "supervise"})

    def test_e2e_dont_ask_is_not_special_cased(self):
        # Measured at CLI 2.1.261: in `dontAsk` an unanswered `ask` blocks AND
        # delivers permissionDecisionReason to the agent, exactly as `deny`
        # does -- so there is nothing for the posture to route around here.
        # See ../docs/permission-modes.md.
        reason = self._e2e("pkill -f ginkgo", "ask",
                           permission_mode="dontAsk",
                           env_extra={"WORKSPACE_GUARD_POSTURE": "supervise"})
        self.assertIn("normally denies", reason)

# --- Q276: process-substitution bodies -----------------------------------


class ProcessSubstBodyTests(OutsideParentFixture, unittest.TestCase):
    """Q276: a guarded command in `<(…)` or `>(…)` is judged like a plain one.

    bash runs a process substitution's body, so `true >(rm -rf ../x)` removes
    `../x` as surely as `rm -rf ../x` does. Only `$(…)` and backtick bodies were
    recursed into, so on an unguarded outer command the body went unjudged and
    the string deferred.
    """

    BODIES = ("rm -rf ../q276-x", "tee ../q276-x", "cat ../q276-x",
              "rm -rf $HOME/q276-x")
    WRAPS = ("true <(%s)", "true >(%s)", "true 2>(%s)", "true x<(%s)",
             "x=<(%s); true", "true <(true >(%s))", "true $(true >(%s))",
             "true <(echo $(%s))")

    def test_a_body_gets_the_decision_it_gets_written_plainly(self):
        for body in self.BODIES:
            plain = self._decision(body)
            self.assertIn(plain, ("ask", "deny"), body)
            for wrap in self.WRAPS:
                cmd = wrap % body
                with self.subTest(cmd=cmd):
                    self.assertEqual(plain, self._decision(cmd))

    def test_the_outer_command_still_reads_the_body_words(self):
        # The control the row keeps: this asked before Q276, through the
        # outer `cat` reading the body's words as its own operands.
        self.assertEqual("ask", self._decision("cat <(cat ../q276-x)"))
        self.assertEqual("allow", self._decision("cat <(cat in.txt)"))

    def test_a_redirect_before_the_substitution_still_asks(self):
        self.assertEqual("ask", self._decision("true > >(rm -rf ../q276-x)"))

    def test_a_body_resolves_against_its_own_cd(self):
        # Read from the root, `in.txt` is inside; only the body's own `cd ..`
        # puts it outside, so this asks only if the body itself was judged.
        self.assertEqual("ask", self._decision("true <(cd ..; cat in.txt)"))

    def test_a_cd_before_the_substitution_moves_its_body(self):
        self.assertEqual("ask", self._decision("cd ..; true <(rm -rf q276-x)"))
        # The body is a group of its own, as a bare `$(…)` one is, so it gets
        # the `allow` `rm -rf in.txt` gets written plainly (Q282).
        self.assertEqual("allow",
                         self._decision("cd sub; true <(rm -rf ../in.txt)"))

    def test_a_cd_in_the_body_stays_in_it(self):
        # Q282: bash reads `sub/../in.txt`, the workspace's own file. The outer
        # read took the `<` as a redirect onto the `(` and opened no subshell,
        # so it resolved `../in.txt` from the root and asked.
        for cmd in ("true <(cd sub; cat ../in.txt)",
                    "cat <(cd sub; cat ../in.txt)",
                    "tee >(cd sub; cat ../in.txt) < in.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))
        # Behind an assignment the `cd` leaked into the rest of the string, so
        # the outside `../q282-x` got an `allow` bash reads it under.
        for cmd in ("true <(cd sub; cat ../../q282-x)",
                    "true <(cd sub); cat ../q282-x",
                    "x=<(cd sub); cat ../q282-x"):
            with self.subTest(cmd=cmd):
                self.assertEqual("ask", self._decision(cmd))

    def test_a_substitution_inside_one_is_left_to_the_recursion(self):
        # The `$(id)` inside the `<(…)` is that body's own; listing it beside
        # the outer one would hand the marker walk two overlapping spans.
        text = "cd sub; true <(echo $(id)) $(pwd)"
        pairs = guard.all_substitutions(text)
        self.assertEqual(["echo $(id)", "pwd"], [b for b, _ in pairs])
        self.assertEqual(["<(echo $(id))", "$(pwd)"],
                         [text[s:e] for _, (s, e) in pairs])

    def test_what_bash_does_not_run_is_not_judged(self):
        for cmd in ('echo "<(rm -rf ../q276-x)"', "echo '>(rm -rf ../q276-x)'",
                    "true >>(rm -rf ../q276-x)", "true &>(rm -rf ../q276-x)"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._decision(cmd))


# --- Q266: a command already holding the marker byte -----------------------


class MarkerByteTests(OutsideParentFixture, unittest.TestCase):
    """Q266: a `\x1e` byte in the command, which the substitution marking uses.

    A string holding one cannot be marked, so no body can be placed by
    position. Every body used to keep the cwd the string started in, which a
    `cd` earlier in the string had already moved: a read outside the workspace
    went silent, and a read inside it asked. Now a `cd` anywhere makes every
    body's cwd unknown, and with no `cd` the starting cwd is still exact.
    """

    RS = "\x1e"

    def _ps(self, cmd):
        out = run_hook(cmd, self.workspace, project_dir=self.workspace,
                       tool_name="PowerShell")
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def test_a_body_after_a_cd_is_untracked(self):
        self.assertEqual("ask", self._decision('cd ..; echo "$(cat q266-x)"'))
        self.assertEqual("deny", self._decision(
            'cd ..; echo "$(cat q266-x)" "%s"' % self.RS))
        self.assertEqual("deny", self._decision(
            'cd sub; echo "$(cat ../in.txt)" "%s"' % self.RS))

    def test_a_cd_in_a_function_body_moves_it_too(self):
        self.assertEqual("deny", self._decision(
            'f() { cd ..; }; f; echo "$(cat q266-x)" "%s"' % self.RS))

    def test_a_marker_shaped_run_places_nothing(self):
        self.assertEqual("deny", self._decision(
            'cd ..; echo "$(cat q266-x)" "%s0%s"' % (self.RS, self.RS)))

    def test_with_no_cd_the_starting_cwd_still_answers(self):
        self.assertIsNone(self._decision('echo "$(cat in.txt)" "%s"' % self.RS))
        self.assertEqual("ask", self._decision(
            'echo "$(cat ../q266-x)" "%s"' % self.RS))

    def test_the_deny_names_the_byte(self):
        out = run_hook('cd ..; echo "$(cat q266-x)" "%s"' % self.RS,
                       self.workspace, project_dir=self.workspace)
        self.assertIn("0x1E",
                      out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_heredoc_body_is_still_placed(self):
        # Heredocs have a marker of their own, so the walk places them even here:
        # the body reads `sub/../in.txt`, inside the workspace.
        self.assertEqual("allow", self._decision(
            'cd sub; cat <<EOF "%s"\n$(cat ../in.txt)\nEOF' % self.RS))

    def test_powershell(self):
        self.assertEqual("ask", self._ps(
            "Set-Location ..; Write-Output $(Get-Content q266-x)"))
        self.assertEqual("deny", self._ps(
            'Set-Location ..; Write-Output $(Get-Content q266-x) "%s"'
            % self.RS))
        self.assertIsNone(self._ps(
            'Write-Output $(Get-Content in.txt) "%s"' % self.RS))


class BraceExpandUnitTests(unittest.TestCase):
    """Q404: ``brace_expand`` makes the words bash makes.

    Each expectation is what bash 5.3.15 printed for the word, empty words
    dropped. They are pinned here because a Windows runner's `bash` need not
    brace-expand at all.
    """

    BASH = {
        'docs/{a,../../x}': ['docs/a', 'docs/../../x'],
        '{,../}x': ['x', '../x'],
        'a{b,c{d,e}f}g': ['abg', 'acdfg', 'acefg'],
        '{a}': ['{a}'],
        '{}': ['{}'],
        'x{1..3}': ['x1', 'x2', 'x3'],
        '{01..03}': ['01', '02', '03'],
        '{3..1}': ['3', '2', '1'],
        '{1..9..4}': ['1', '5', '9'],
        '{a..c}': ['a', 'b', 'c'],
        '{-../}': ['{-../}'],
        '{a,b}{c,d}': ['ac', 'ad', 'bc', 'bd'],
        'a{,}b': ['ab', 'ab'],
        '{a,{b}': ['{a,{b}'],
        '{a,b': ['{a,b'],
        'a}b{c,d}': ['a}bc', 'a}bd'],
        '{a,b}}': ['a}', 'b}'],
        '{{a,b}': ['{a', '{b'],
        '{1..a}': ['{1..a}'],
        '{A..Z..5}': ['A', 'F', 'K', 'P', 'U', 'Z'],
        '{-03..2}': ['-03', '-02', '-01', '000', '001', '002'],
        '{a,,b}': ['a', 'b'],
        '{,}': [],
        '{5..1..2}': ['5', '3', '1'],
        'f.{txt,bak}': ['f.txt', 'f.bak'],
    }

    def test_matches_bash(self):
        for word, want in self.BASH.items():
            with self.subTest(word=word):
                self.assertEqual(want, [w for w in guard.brace_expand(word) if w])

    def test_a_parameter_brace_is_not_a_list(self):
        self.assertEqual(["${a,b}"], guard.brace_expand("${a,b}"))

    def test_past_the_cap_is_none(self):
        self.assertIsNone(guard.brace_expand("x{1..300}"))
        self.assertIsNone(guard.brace_expand("{1..20}{1..20}"))


class BraceOperandTests(OutsideParentFixture, unittest.TestCase):
    """Q404: an operand is judged by the words bash brace-expands it to.

    Each outside case below allowed before the fix, because the unexpanded
    word resolved with `{a,..` as one path component that the next `..`
    cancelled. Driven under bash 5.3.15: `cat < {../f,}` reads `../f`, since
    bash drops the empty word and the redirect gets one target.
    """

    def test_an_outside_alternative_is_judged(self):
        for cmd in ("cat sub/{a,../../%s}", "rm {,../}%s", "cat < {../%s,}",
                    "cat in.txt > {../%s,}", "echo w > {../%s,}",
                    "cat sub/{in,../../%s}.txt", "cat {../%s,in.txt}",
                    "grep --file=sub/{a,../../%s} x in.txt"):
            with self.subTest(cmd=cmd):
                self.assertIn(self._decision(cmd % self.TARGET),
                              ("ask", "deny"))

    def test_in_workspace_alternatives_allow(self):
        for cmd in ("cat {in,sub/x}.txt", "cat sub/{a,b}", "cat in{,}.txt",
                    "cat sub/{a..c}", "cat {}"):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd))

    def test_a_wholly_quoted_brace_is_literal(self):
        # bash reads `sub/{a,..` + `..` + `x}`: a name in the root.
        for cmd in ("cat 'sub/{a,../../%s}'", 'cat "sub/{a,../../%s}"'):
            with self.subTest(cmd=cmd):
                self.assertEqual("allow", self._decision(cmd % self.TARGET))

    def test_a_partly_quoted_brace_denies(self):
        # Quoting inside a word decides which braces bash expands, and the
        # lexer's record does not say where the quotes were.
        for cmd in ('cat "sub/"{a,../../%s}', "cat sub/{a,'../../%s'}",
                    "cat sub/\\{a,../../%s}"):
            with self.subTest(cmd=cmd):
                self.assertEqual("deny", self._decision(cmd % self.TARGET))

    def test_a_cd_target_is_its_expanded_word(self):
        # bash: `cd {..,} && pwd` prints the parent, the empty word dropped.
        for cmd in ("cd {..,} && cat %s", "pushd {..,} && cat %s",
                    "cd {sub,..} && cat %s"):
            with self.subTest(cmd=cmd):
                self.assertIn(self._decision(cmd % self.TARGET),
                              ("ask", "deny"))
        self.assertEqual("allow", self._decision("cd {sub,} && cat ../in.txt"))

    def test_a_list_past_the_cap_denies(self):
        self.assertEqual("deny", self._decision("cat in{1..300}.txt"))

    def test_an_unbounded_word_denies_inside_the_timeout(self):
        # Unbounded, the first ran 5s and the second out of stack, which
        # exits the hook non-zero and enforces nothing.
        for word in ("{" * 20000 + ",", "{a,b}" * 2000):
            with self.subTest(size=len(word)):
                self.assertEqual("deny", self._decision("cat " + word))


class UntrackedBodyReasonTests(OutsideParentFixture, unittest.TestCase):
    """A `-c` body it read, in a directory it cannot work out, gets a reason
    that says so and a rewrite that clears (Q489)."""

    def _run(self, cmd, mode="auto"):
        return run_hook(cmd, self.workspace, project_dir=self.workspace,
                        permission_mode=mode,
                        env_extra={"WORKSPACE_GUARD_ESCALATE": None})

    def _reason(self, cmd, mode="auto"):
        out = self._run(cmd, mode)
        self.assertIsNotNone(out, (cmd, mode))
        out = out["hookSpecificOutput"]
        self.assertEqual("deny", out["permissionDecision"], (cmd, mode))
        return out["permissionDecisionReason"]

    def test_a_body_in_an_unknown_directory_names_the_cd(self):
        for cmd in ("cat x; cd \"$Q\"; bash -c 'echo hi'",
                    "cat x; env -C \"$Q\" bash -c 'echo hi'",
                    "cat x; eval \"$Q\"; bash -c 'echo hi'",
                    "f() { cd sub; }; cat x; f; bash -c 'echo hi'"):
            for mode in ("auto", "acceptEdits", "bypassPermissions"):
                reason = self._reason(cmd, mode)
                self.assertIn("give the `cd` a literal path", reason, cmd)
                self.assertNotIn("container", reason, cmd)
                self.assertNotIn("loop", reason, cmd)
            self.assertIsNone(self._run(cmd, "default"), cmd)

    def test_a_body_in_a_loop_that_changes_directory_names_the_loop(self):
        # The `cd` has a literal path already, so that is no fix here.
        f = sh(os.path.join(self.workspace, "x"))
        for cmd in ("for i in 1 2; do cat %s; bash -c 'echo hi'; cd sub; done",
                    "for i in 1 2; do cat %s; cd sub; bash -c 'echo hi'; done",
                    "cat %s; for i in 1 2; do cd sub; done; bash -c 'echo hi'"):
            reason = self._reason(cmd % f)
            self.assertIn("outside the loop", reason, cmd)
            self.assertNotIn("container", reason, cmd)
            self.assertNotIn("literal path", reason, cmd)

    def test_an_unreadable_body_keeps_the_container_advice(self):
        reason = self._reason(
            "cat x; cd \"$Q\"; docker exec c sh -c 'echo hi'")
        self.assertIn("could not reach (a container or remote wrapper)", reason)
        self.assertNotIn("literal path", reason)

    def test_each_rewrite_clears(self):
        for cmd in ("cat x; cd sub; bash -c 'echo hi'",
                    "cd \"$Q\"; bash -c 'echo hi'"):
            self.assertIsNone(self._run(cmd), cmd)


if __name__ == "__main__":
    unittest.main()
