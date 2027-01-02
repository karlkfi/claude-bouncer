"""Tests for the rewrite of a shell's stdin script into its `-c` form.

Each guard's own suite checks the verdict the rewrite leads to. What is checked
here is the rewritten text, and that bash does the same thing with both.
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'lib'))
from bouncer_stdin import shell_stdin_as_c  # noqa: E402

# (command, its rewrite). bash prints the same for both.
REWRITTEN = [
    ("bash <<< 'echo a b'", "bash -c 'echo a b' "),
    ('bash <<< "echo $X"', 'bash -c "echo $X" '),
    ("0<<<'echo a' bash", " bash -c 'echo a'"),
    ("bash 0<<< 'echo a'", "bash -c 'echo a' "),
    ("bash - <<< 'echo a'", "bash -c 'echo a'  "),
    ("bash /dev/stdin <<< 'echo a'", "bash -c 'echo a'  "),
    ("bash -eu <<< 'false; echo a'", "bash -eu -c 'false; echo a' "),
    ("bash -o pipefail <<< 'false | true; echo $?'",
     "bash -o pipefail -c 'false | true; echo $?' "),
    # A `-s` operand is `$1`, so the string needs a `$0` ahead of it.
    ("bash -s -- p q <<< 'echo $1 $#'", "bash  -c 'echo $1 $#' bash p q    "),
    ("bash -es p <<< 'echo $1'", "bash -e -c 'echo $1' bash p  "),
    # Of two redirects of fd 0, bash reads the last.
    ("bash <<'A' <<'B'\necho a\nA\necho b\nB\n",
     "bash -c 'echo b' <<'A' \necho a\nA\n"),
    ("cat <<'A'; bash <<'B'\nx\nA\necho b\nB\n",
     "cat <<'A'; bash -c 'echo b' \nx\nA\n"),
    ("bash <<-'E'\n\techo a\n\tE\n", "bash -c 'echo a' \n"),
    ("bash <<'E' && echo ok\necho \"it's\"\nE\n",
     "bash -c 'echo \"it'\\''s\"'  && echo ok\n"),
    # An unquoted heredoc is expanded as a double-quoted word is, and stays.
    ('bash <<E\necho "${X}" \\$X \\\\a \\a $X\nE\n',
     'bash -c "echo \\"${X}\\" \\$X \\\\a \\\\a $X" <<E\n'
     'echo "${X}" \\$X \\\\a \\a $X\nE\n'),
    # Without a `$NAME` of the parent's, or holding a `$(…)` or a heredoc, it
    # is written out as text.
    ('bash <<E\necho "a" \\$X\nE\n',
     'bash -c \'echo "a" $X\' <<E\necho "a" \\$X\nE\n'),
    ('bash <<E\ncat <<F\n$X\nF\nE\n',
     "bash -c 'cat <<F\n$X\nF' <<E\ncat <<F\n$X\nF\nE\n"),
    ('bash <<E\necho "\\$X" "$(printf "<%s>" "a b")"\nE\n',
     'bash -c \'echo "$X" "$(printf "<%s>" "a b")"\' <<E\n'
     'echo "\\$X" "$(printf "<%s>" "a b")"\nE\n'),
    # Wrappers and keywords ahead of the shell, and where the command sits.
    ("A=1 env -u Z nice -n 1 bash <<< 'echo a'",
     "A=1 env -u Z nice -n 1 bash -c 'echo a' "),
    ("if true; then bash <<< 'echo a'; fi",
     "if true; then bash -c 'echo a' ; fi"),
    ("set -- p; for i do bash <<< 'echo a'; done",
     "set -- p; for i do bash -c 'echo a' ; done"),
    ("set -- p; for i do echo 'echo a' | bash; done",
     "set -- p; for i do echo 'echo a' | bash -c 'echo a'; done"),
    ("for ((i=0;i<1;i++)) do bash <<< 'echo a'; done",
     "for ((i=0;i<1;i++)) do bash -c 'echo a' ; done"),
    ("( bash <<< 'echo a' )", "( bash -c 'echo a'  )"),
    ("x=$(bash <<< 'echo a'); echo $x", "x=$(bash -c 'echo a' ); echo $x"),
    ("x=`bash <<< 'echo a'`; echo $x", "x=$(bash -c 'echo a' ); echo $x"),
    ('echo "$(bash <<< "echo a")"', 'echo "$(bash -c "echo a" )"'),
    ("cat <(bash <<< 'echo a')", "cat <(bash -c 'echo a' )"),
    # What a literal echo or printf writes.
    ("echo 'echo a' | bash", "echo 'echo a' | bash -c 'echo a'"),
    ("echo echo a |\nbash", "echo echo a |\nbash -c echo\\ a"),
    ("echo 'echo a' 2>/dev/null | bash",
     "echo 'echo a' 2>/dev/null | bash -c 'echo a'"),
    ("echo -e 'echo a\\necho b' | bash",
     "echo -e 'echo a\\necho b' | bash -c 'echo a\necho b'"),
    ("printf '%s\\n' 'echo a' | bash",
     "printf '%s\\n' 'echo a' | bash -c 'echo a''\n'"),
    ("printf 'echo %s;' a b | bash",
     "printf 'echo %s;' a b | bash -c 'echo 'a';''echo 'b';'"),
    # A backslash ahead of a quote: echo -e and %b keep it, a format drops it.
    ("echo -e \"echo it\\'s\" | bash",
     "echo -e \"echo it\\'s\" | bash -c 'echo it\\'\\''s'"),
    ("printf %b \"echo it\\'s\" | bash",
     "printf %b \"echo it\\'s\" | bash -c 'echo it\\'\\''s'"),
    # `\\0` takes three more octal digits, and echo -e reads no other octal.
    ("echo -e 'echo\\0040a\\0101 \\\\101' | bash",
     "echo -e 'echo\\0040a\\0101 \\\\101' | bash -c 'echo aA \\101'"),
    ("printf %b 'echo\\0040a\\101' | bash",
     "printf %b 'echo\\0040a\\101' | bash -c 'echo aA'"),
    # A shell skips a zero byte on stdin, and `\\c` and `\\x{` are text.
    (r"printf 'echo a\400b\000c\x0\u0000d\x7\0e' | bash",
     r"printf 'echo a\400b\000c\x0\u0000d\x7\0e' | bash -c 'echo abcd" + "\x07e'"),
    (r"printf %b 'echo a\400b\0000c' | bash",
     r"printf %b 'echo a\400b\0000c' | bash -c 'echo abc'"),
    (r"printf 'echo a\c \x{0}\x{}\x{3b}b' | bash",
     r"printf 'echo a\c \x{0}\x{}\x{3b}b' | bash -c 'echo a\c \x{0}\x{}\x{3b}b'"),
    (r"echo -e 'echo a\x{0}b\x00c' | bash",
     r"echo -e 'echo a\x{0}b\x00c' | bash -c 'echo a\x{0}bc'"),
    ("printf \"echo \\'a  b\\'\" | bash",
     "printf \"echo \\'a  b\\'\" | bash -c 'echo '\\''a  b'\\'''"),
]

UNCHANGED = [
    'ls -l',
    # Not a script bash reads from stdin, or not one it runs.
    "echo bash <<< 'echo a'",
    "cat <<'E'\nbash <<< 'echo a'\nE\n",
    "echo \"bash <<< 'echo a'\"",
    "echo hi # bash <<< 'echo a'",
    "bash -c cat <<< 'echo a'",
    "bash /dev/null <<< 'echo a'",
    "bash -n <<< 'echo a'",
    "bash -o noexec <<< 'echo a'",
    "bash --version <<< 'echo a'",
    "bash <<< 'echo a' < /dev/null",
    "echo 'echo a' | bash < /dev/null",
    "echo 'echo a' > /dev/null | bash",
    "command -v bash <<< 'echo a'",
    "xargs bash <<< 'echo a'",
    'bash <<< ""',
    # Each guard judges a heredoc's substitutions as commands of their own.
    "cat <<E\n$(bash <<< 'echo a')\nE\n",
    # A script whose text is not in a literal echo or printf.
    'cat f | bash',
    'curl -s https://example.com/x | sh',
    "cat <<'E' | bash\necho a\nE\n",
    "echo 'echo a' | tee f | bash",
    "{ echo 'echo a'; } | bash",
    "printf '%x' 10 | bash",
    # Text bash rejects.
    "bash <<< 'echo a",
]


def run(cmd):
    p = subprocess.run(['bash', '--norc', '--noprofile', '-c', cmd],
                       env={'PATH': os.environ['PATH'], 'X': 'x  y'},
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, universal_newlines=True)
    return p.stdout, p.returncode


class ShellStdinTests(unittest.TestCase):
    maxDiff = None

    def test_the_script_becomes_the_c_string(self):
        for cmd, expected in REWRITTEN:
            with self.subTest(cmd=cmd):
                self.assertEqual(shell_stdin_as_c(cmd), expected)

    def test_a_script_behind_a_test_with_no_separator(self):
        # bash 3.2 takes none of these, so they are not run.
        for head in ('if [[ a ]] then', 'if [[ a && b ]] then',
                     'while [[ a ]] do', 'if [[ a ]] 2>f; then',
                     'if false; then [[ a ]] else', 'if ((1)) then'):
            with self.subTest(head=head):
                self.assertEqual(shell_stdin_as_c(head + " bash <<< 'echo a'"),
                                 head + " bash -c 'echo a' ")
        for head in ('echo for i do', 'echo [[ a ]] then'):
            with self.subTest(head=head):
                cmd = head + " bash <<< 'echo a'"
                self.assertEqual(shell_stdin_as_c(cmd), cmd)

    def test_a_script_behind_a_coproc(self):
        # bash 3.2 has no `coproc`, so these are not run.
        for before, after in (
                ("coproc @", "coproc bash -c 'echo a' "),
                ("coproc N { @; }", "coproc N { bash -c 'echo a' ; }"),
                ("coproc N for i do @; done",
                 "coproc N for i do bash -c 'echo a' ; done"),
                ("coproc N(@)", "coproc N(bash -c 'echo a' )"),
                ("echo 'echo a' | coproc bash",
                 "echo 'echo a' | coproc bash -c 'echo a'"),
                ("echo coproc @", "echo coproc bash <<< 'echo a'"),
                ("coproc N @", "coproc N bash <<< 'echo a'")):
            with self.subTest(before=before):
                self.assertEqual(
                    shell_stdin_as_c(before.replace('@', "bash <<< 'echo a'")),
                    after)

    def test_bash_does_the_same_with_both(self):
        for cmd, expected in REWRITTEN:
            with self.subTest(cmd=cmd):
                before = run(cmd)
                self.assertEqual(before, run(expected))
                # A pair that both failed to parse would agree too.
                self.assertTrue(before[0] or before[1] == 1, before)

    def test_anything_else_is_left_alone(self):
        for cmd in UNCHANGED:
            with self.subTest(cmd=cmd):
                self.assertEqual(shell_stdin_as_c(cmd), cmd)

    def test_an_unclosed_expansion_keeps_its_heredoc(self):
        # bash runs what comes before it, so the rest has to stay readable.
        for body in ('echo $((1', 'echo `a', 'echo "$(a'):
            with self.subTest(body=body):
                cmd = 'ls; bash <<E\n%s\nE\n' % body
                self.assertEqual(
                    shell_stdin_as_c(cmd),
                    cmd.replace('bash', "bash -c '%s'" % body))

    def test_a_surrogate_is_not_made(self):
        # A guard that prints one back dies on the encode.
        shell_stdin_as_c("echo -e 'a\\uD800' | bash").encode()

    def test_a_script_inside_a_script_waits_for_the_guards_own_pass(self):
        # Each guard reads the `-c` string as a command, and rewrites again.
        self.assertEqual(
            shell_stdin_as_c("bash <<'A'\nbash <<< 'echo a'\nA\n"),
            "bash -c 'bash <<< '\\''echo a'\\''' \n")

    def test_nesting_past_the_limit_is_left_alone(self):
        deep = 'echo $(' * 3000 + "bash <<< 'echo a'" + ')' * 3000
        self.assertEqual(shell_stdin_as_c(deep), deep)


if __name__ == '__main__':
    unittest.main()
