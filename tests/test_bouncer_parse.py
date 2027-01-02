r"""Tests for the parser shared by every claude-bouncer guard.

Two of these lock in behaviour that only exists because the copies were merged.
Before the merge each guard had a version of `strip_heredoc_bodies` and
`strip_comments`, and each version was missing something the other had:
workspace-guard could not fold a `\`-newline continuation, and
exit-status-guard could not see a heredoc whose body held an unbalanced quote.
Neither gap was visible from inside the repo that had it -- both suites were
green. They are asserted here so a future edit cannot quietly reintroduce
either one.
"""
import glob
import io
import json
import os
import runpy
import sys
import time
import unittest
from importlib import util
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, 'lib', 'bouncer_parse.py')


def load():
    spec = util.spec_from_file_location('bouncer_parse', LIB)
    mod = util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bp = load()


class StripCommentsTests(unittest.TestCase):
    def test_unquoted_comment_goes_and_its_newline_stays(self):
        # The newline has to survive: shlex's own comment handling eats it, and
        # the next line's tokens then merge into the commented command.
        self.assertEqual('echo hi \ncat x', bp.strip_comments('echo hi # note\ncat x'))

    def test_quoted_hash_is_text(self):
        self.assertEqual("echo 'a # b'", bp.strip_comments("echo 'a # b'"))
        self.assertEqual('echo "a # b"', bp.strip_comments('echo "a # b"'))

    def test_mid_word_hash_is_not_a_comment(self):
        # bash starts a comment only at the start of a word; shlex does not.
        self.assertEqual('echo file#1', bp.strip_comments('echo file#1'))

    def test_a_hash_after_an_escaped_blank_is_text(self):
        # bash reads `\ ` as a space inside the word and runs `id` in each
        # (Q324); an escaped backslash leaves the blank unescaped, so there the
        # `#` does start a comment.
        for cmd in ('echo a\\ #b ; id', '[[ x =~ a\\ #b ]] || id',
                    'echo a\\\t#b ; id'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        self.assertEqual('echo a\\\\ ', bp.strip_comments('echo a\\\\ #b ; id'))
        self.assertEqual('echo a ', bp.strip_comments('echo a \\\n#b ; id'))

    def test_continuation_is_folded(self):
        # Came from exit-status-guard. Left in place, `tokenize` makes the
        # newline a command boundary and an `&&` chain written across two lines
        # reads as a `;` sequence -- a different rule, and the wrong verdict.
        self.assertEqual('make check  && echo ok',
                         bp.strip_comments('make check \\\n && echo ok'))

    def test_an_assignment_subscript_holds_no_comment(self):
        # bash 5.3.15 reads `FOO[a #b]=x cat f` as a prefix and prints f (Q217).
        for cmd in ('FOO[a #b]=x cat f', 'X=1 FOO[a #b]+=x cat f'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        # Outside an assignment, bash starts the comment there.
        self.assertEqual('echo a[x ', bp.strip_comments('echo a[x #y]'))

    def test_a_substitution_close_holds_no_comment(self):
        # bash 5.3.15 prints each `#b` as part of its word and runs `id`: the
        # close of a substitution does not end the word (Q264). Read as a
        # comment, the `#b` took the `; id` with it.
        for cmd in ('echo $(true)#b; id', 'cat <(true)#b; id', 'echo >(true)#b; id',
                    'echo $((1))#b; id', 'x=$(cat <(echo a)#b); id',
                    'echo $(case x in a) echo;; esac)#b; id',
                    'echo $(echo ")")#b; id'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        # A continuation joins `$(true)` and `#b` into the same word.
        self.assertEqual('echo $(true)#b; id', bp.strip_comments('echo $(true)\\\n#b; id'))
        # A subshell's close does end the word, and so does a space.
        self.assertEqual('(true)', bp.strip_comments('(true)#b; id'))
        self.assertEqual('echo $(true) ', bp.strip_comments('echo $(true) #b; id'))

    def test_an_extglob_group_or_regex_operand_holds_no_comment(self):
        # bash 5.3.15 runs `id` after each (Q293): a `#` anywhere in an extglob
        # group or a `(( … ))` is text, so is one glued after an extglob close,
        # and in a `=~` operand one glued to `(`, `|` or `)`.
        for cmd in ('[[ x == @(a|#b) ]]; id', 'echo @(a|#b); id',
                    'echo @(a #b); id', 'echo @(a\n#b); id', 'echo @(a)#b; id',
                    'echo !(a|#b) *(#) +(a|#x) ?(#); id',
                    '[[ a =~ (#x) ]] || id', '[[ x =~ a|#b ]] || id',
                    '[[ x =~ (a)#b ]] || id', '[[ x ]] && [[ y =~ (#a) ]]; id',
                    '(( 1 #2 )); id', 'f() { (( 1 #2 )); id; }',
                    '(( (1+2) #c )); id', '((x=(1) #c\n)); id'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))

    def test_a_dbracket_still_holds_comments(self):
        # Inside `[[ … ]]` bash starts a comment after a blank and after a
        # grouping `(`, and `id` runs on the next line. Kept as text, the `'`
        # in the first would open a quote over the rest of the string.
        for cmd, want in (("[[ -n x #it's\n]] && id", '[[ -n x \n]] && id'),
                          ('[[ (#c\n-n x) ]] && id', '[[ (\n-n x) ]] && id'),
                          ('[[ x =~ ( #c\n) ]] || id', '[[ x =~ ( \n) ]] || id'),
                          ('[[ x =~ a ]] #c\nid', '[[ x =~ a ]] \nid'),
                          ('[[ x ]] && echo a|#b\nid', '[[ x ]] && echo a|\nid'),
                          ('[[ x =~ @(a) ]] && echo a|#b\nid',
                           '[[ x =~ @(a) ]] && echo a|\nid')):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bp.strip_comments(cmd))
        # `!(` in command position is a negated subshell, unless extglob is on.
        self.assertEqual('!(true \n) ; id', bp.strip_comments('!(true #c\n) ; id'))
        # `((` with no adjacent `))` is two subshells, not arithmetic.
        for cmd, want in (("((echo a) #it's\nid)", '((echo a) \nid)'),
                          ("((cd /tmp) # it's done\nid)", '((cd /tmp) \nid)')):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bp.strip_comments(cmd))

    def test_an_operand_or_a_word_ends_a_dbracket_comment_rule(self):
        # bash 5.3.15 runs `id` after each (Q346): the operand ends at the blank
        # whatever it opens with, and a `[[` that is only an argument opens no
        # test. Kept as text, the `'` would hide `id`.
        for cmd in ("[[ x =~ \"a\" ]];#it's\nid", "[[ x =~ 'a' ]];#it's\nid",
                    "[[ x =~ $'a' ]];#it's\nid", "[[ x =~ \\a ]];#it's\nid",
                    "[[ x =~ `true` ]];#it's\nid", "[[ x =~ ${y:-a} ]];#it's\nid",
                    "if [[ x =~ \"a\" ]];#it's\nid", "! [[ x =~ \"a\" ]];#it's\nid",
                    "time -p [[ x =~ \"a\" ]];#it's\nid",
                    "case x in a) [[ x =~ \"a\" ]];#it's\nid",
                    "echo [[ =~ x;#it's\nid", "echo $(true) [[ =~ x;#it's\nid",
                    "-p [[ =~ x;#it's\nid"):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd.replace("#it's", ''), bp.strip_comments(cmd))
        # A `[[` after a reserved word, or as the body of a function or a named
        # coproc, is still a test, so a glued `#` is text.
        for cmd in ('if [[ a =~ (#x) ]]; then id; fi', '! [[ x =~ (a|#b) ]] || id',
                    'while [[ x =~ (#a) ]]; do id; done',
                    'time -p [[ x =~ (a|#b) ]] || id', '{ [[ x =~ (#a) ]] || id; }',
                    'case x in a) [[ x =~ (#a) ]] || id;; esac',
                    '[[ x =~ "a"#b ]] || id', 'coproc [[ a =~ (#x) ]]; id',
                    'coproc { [[ a =~ (#x) ]]; }; id',
                    'coproc NAME { [[ a =~ (#x) ]]; }; id',
                    'coproc NAME [[ a =~ (#x) ]]; id',
                    'function f { [[ a =~ (#x) ]]; }; id',
                    'function f [[ a =~ (#x) ]]; id'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))

    def test_a_backtick_or_brace_expansion_holds_no_comment(self):
        # bash 5.3.15 runs `id` after each: a comment in backticks ends at the
        # closing backtick, and a `#` in `${...}` is text (Q254).
        for cmd in ('echo `true # c` ; id', 'echo `true # c`#x ; id',
                    'echo "`echo "a # c"`" ; id', 'echo ${x:- #} ; id',
                    'echo ${x:-${y:- #}} ; id', 'echo ${x:-$(echo }) #} ; id',
                    'echo ${x:-`echo } #`} ; id', 'echo "${x:-" #"}" ; id',
                    "echo ${x:-$'\\'} #'} ; id",
                    # A `"` in a `$(...)` in double quotes ends nothing (Q257).
                    'echo "$(echo "a # c")" ; id',
                    # Nor in a `$((` that is a subshell in a `$(`.
                    'echo "$(( echo "a\n# c")\n)" ; id'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        self.assertEqual('echo ${x:-a #} ; id',
                         bp.strip_comments('echo ${x:-a\\\n #} ; id'))
        # A quoted `}` does not close one, and a bare `{` does not nest, so the
        # comment after the real close still goes.
        for cmd in ('echo ${x:-"}"} #c', "echo ${x:-'}'} #c", 'echo ${x:-\\}} #c',
                    'echo ${x:-{a} #c}', 'echo ${#x} #c', 'echo $# #c',
                    'echo `echo a`#x #c'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd[:cmd.rindex(' #c') + 1], bp.strip_comments(cmd))
        # Unterminated, each is read as before.
        self.assertEqual('echo ${x:- ', bp.strip_comments('echo ${x:- # c'))
        self.assertEqual('echo `true ', bp.strip_comments('echo `true # c'))

    def test_a_list_in_a_brace_expansion_holds_comments(self):
        # Each is a list bash 5.3.15 reads with its own comments, and it runs
        # `id` after each. A `'` left in one hid `id` from the guards (Q514).
        for cmd in ("echo ${x:-<(true%s\n)}; id", "echo ${x:->(true%s\n)}; id",
                    "echo ${x:-$(true%s\n)}; id", "echo ${x:-${y:-<(true%s\n)}}; id",
                    "echo $(echo ${x:-<(true%s\n)}; id)", "echo ${ true%s\n}; id",
                    "echo ${x:-${ true%s\n}}; id", "echo ${ echo <(true%s\n); }; id",
                    "echo ${x:-$(echo ${y:- #}%s\n) #}; id",
                    "echo ${x:-<([[ a =~ b ]]%s\n)}; id"):
            for note in ("# it's", '# a "b', '# ${', '# )'):
                with self.subTest(cmd=cmd, note=note):
                    self.assertEqual(cmd % ' ', bp.strip_comments(cmd % (' ' + note)))
        self.assertEqual("[[ a =~ ${x:-$(\necho a)} ]]; id", bp.strip_comments(
            "[[ a =~ ${x:-$(# it's\necho a)} ]]; id"))

    def test_arithmetic_in_a_brace_expansion_holds_no_comment(self):
        # A `#` there is an error that ends only the subshell it is in, so
        # bash 5.3.15 runs `id` after each.
        for cmd in ("echo ${x:-$( (echo $((1 #2))); id)}",
                    "echo ${x:-<(echo $((1 #2)))}; id",
                    "echo ${x:-$(echo $((1))#b)}; id"):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        self.assertEqual("echo ${x:-\\$((} \nid",
                         bp.strip_comments("echo ${x:-\\$((} # it's\nid"))
        # Neither a subshell nor an unclosed one is arithmetic.
        self.assertEqual("echo $((echo a \n) ); id",
                         bp.strip_comments("echo $((echo a # b\n) ); id"))
        self.assertEqual("echo $((echo a \n) ); id",
                         bp.strip_comments("echo $((echo a # it's\n) ); id"))

    def test_a_list_in_arithmetic_loses_its_comments(self):
        # Left in, the `'` opens a quote that hides `id`.
        for cmd in ("echo $(( $(echo 1 %s\n) + 1 )); id",
                    "x=$(( $(wc -l < in.txt %s\n) + 1 ))\nid",
                    "echo $(( $(cat <<E %s\n1\nE\n) )); id",
                    "echo ${x:-$(( $(echo 1 %s\n) ))}; id",
                    "echo ${x:-$(echo $(( $(echo 1 %s\n) )))}; id",
                    "echo ${x:-<(echo $(( $(( $(echo 1 %s\n) )) )))}; id",
                    "echo ${ echo $(( $(echo 1 %s\n) )); }; id"):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd % '', bp.strip_comments(cmd % "# it's"))

    def test_text_beside_a_list_in_a_brace_expansion_stays(self):
        for cmd in ("echo ${x:-$(true) #}; id", "echo ${x:-<(true) # it}; id",
                    "echo ${x:-$(a)#b}#c; id",
                    # bash reads no comment anywhere in an extglob group.
                    "shopt -s extglob\necho @(a|$(true # ${\n)); id",
                    "shopt -s extglob\necho @(a|$(true # )); id",
                    "shopt -s extglob\necho @(a|${x:-$(true # ${\n)}); id",
                    "shopt -s extglob\necho ${x:-a} @(a|$(true # ${\n)); id",
                    "shopt -s extglob\necho ${x:-$(echo @(a|$(true # ${\n)))}; id",
                    "[[ a == ${x:-b} || a =~ (#b) ]]; id"):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_comments(cmd))
        # A quote left open in a list ends with it.
        for word in ("%s", "${y:-%s}", "@(%s)"):
            cmd = "echo " + word % "${x:-$(cat <<E\nit's\nE\n)}" + ' '
            self.assertEqual(cmd, bp.strip_comments(cmd + '# c'))
        self.assertEqual("[[ a =~ ${x:-$(true \n)}(#b) ]] ", bp.strip_comments(
            "[[ a =~ ${x:-$(true # c\n)}(#b) ]] # d"))

    def test_a_misread_comment_stops_at_the_close(self):
        # The scan that finds the close reads this `#` as text and the walk as
        # a comment. bash rejects the command; the two must not disagree on
        # where the `${…}` ends.
        self.assertEqual('echo ${x:-$(a[(( )}; id',
                         bp.strip_comments('echo ${x:-$(a[(( #)))}; id'))

    def test_deep_lists_in_brace_expansions_stay_quick(self):
        for opener, close in (('${x:-<(', ')}'), ('${x:-$(', ')}'), ('${ ', '; }')):
            with self.subTest(opener=opener):
                cmd = opener * 5000 + 'true # c\n' + close * 5000
                start = time.process_time()
                self.assertNotIn('#', bp.strip_comments(cmd))
                self.assertLess(time.process_time() - start, 1.5)

    def test_arithmetic_stays_quick(self):
        # A `#` in one ends no scan for its close, so each must be scanned
        # once and not to the end of the command.
        for before, unit, after in (
                ('(', '$((1 #2)) ' * 8000, ')'), ('', '${A:-$((1 #2))} ' * 5000, ''),
                ('${A:-$( (', '$((1 #2)) ' * 8000, ') )}'),
                ('${A:-$(', '$((1 ' * 8000, ')}'), ('${A:-$(', '$((1+' * 8000, ''),
                ('${A:-$(', '$((1+' * 8000 + '1' + '))' * 8000, ')}'),
                ('${A:-$(', '$(( $( ' * 6000 + '1' + ') ))' * 6000, ')}'),
                ('', '${A:-$(echo $((1+' * 4000 + '1' + '))) }' * 4000, '')):
            with self.subTest(before=before, unit=unit[:20]):
                start = time.process_time()
                bp.strip_comments('echo ' + before + unit + after)
                self.assertLess(time.process_time() - start, 2)


class NewlinesToSemicolonsTests(unittest.TestCase):
    def test_only_an_unquoted_newline_separates(self):
        for text, want in (('a\nb', 'a;b'), ("a 'x\ny'\nb", "a 'x\ny';b"),
                           ('a "x\ny"\nb', 'a "x\ny";b'),
                           ('a "$(c "x")\ny"\nb', 'a "$(c "x")\ny";b'),
                           ("a $'x\\'\ny'\nb", "a $'x\\'\ny';b"),
                           ('a \\"\nb', 'a \\";b'),
                           # A quote that never closes holds nothing.
                           ("a 'x\ny", "a 'x;y")):
            with self.subTest(text=text):
                self.assertEqual(want, bp.newlines_to_semicolons(text))


class StripHeredocBodiesTests(unittest.TestCase):
    def test_body_and_terminator_go(self):
        self.assertEqual('cat <<EOF\n', bp.strip_heredoc_bodies('cat <<EOF\nbody\nEOF\n'))

    def test_tab_stripping_form(self):
        self.assertEqual('cat <<-EOF\n', bp.strip_heredoc_bodies('cat <<-EOF\n\tb\n\tEOF\n'))

    def test_unquoted_delimiter_body_comes_back_expanded(self):
        expanded = []
        bp.strip_heredoc_bodies('cat <<EOF\nbody\nEOF\n', expanded)
        self.assertEqual(['body\nEOF\n'], expanded)

    def test_quoted_delimiter_body_does_not(self):
        expanded = []
        bp.strip_heredoc_bodies("cat <<'EOF'\nbody\nEOF\n", expanded)
        self.assertEqual([], expanded)

    def test_heredoc_inside_a_quoted_substitution_with_a_stray_quote(self):
        # Came from workspace-guard. The other copy pre-scanned for the closing
        # `)` while tracking quotes, so the unbalanced `"` in the body read as
        # an unterminated substitution and the whole body survived -- and a
        # commit message containing a quote is the shape that produces it.
        cmd = 'git commit -F "$(cat <<\'MSG\'\nhello "world\nMSG\n)"'
        self.assertEqual('git commit -F "$(cat <<\'MSG\'\n)"',
                         bp.strip_heredoc_bodies(cmd))

    def test_arithmetic_shift_is_not_a_heredoc(self):
        self.assertEqual('echo $((1<<3))', bp.strip_heredoc_bodies('echo $((1<<3))'))
        self.assertEqual('((a<<b)); echo hi', bp.strip_heredoc_bodies('((a<<b)); echo hi'))
        cmd = 'echo $((1<<2\n+1)); id'
        self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd))

    # Each runs `id` on bash 5.3.15, which reads the `<<` as text (Q486).
    BRACE_TEXT = (
        'echo ${x:-<<E}\nid\nE}', 'echo ${x:-<<E}\nid', "echo ${x:-<<'E'}\nid",
        'echo ${x:- a <<E }\nid', 'echo ${x:-${y:-<<E}}\nid', 'echo ${x:1<<2}\nid',
        'echo ${x[1<<1]}\nid', 'echo "${x:-"<<E"}"\nid', 'echo ${x:-a #<<E}\nid',
        'echo ${x:-(<<E}\nid', 'echo ${x:-<<<E}\nid', 'echo $(echo ${x:-<<E}\nid)',
        'echo `echo ${x:-<<E}\nid`', 'echo ${x:-$(echo ${y:-<<E}\nid)}')

    def test_a_double_less_in_a_brace_expansion_is_not_a_heredoc(self):
        for cmd in self.BRACE_TEXT:
            for own in (False, True):
                with self.subTest(cmd=cmd, own_level_only=own):
                    expanded, unterminated = [], []
                    self.assertEqual(cmd, bp.strip_heredoc_bodies(
                        cmd, expanded, unterminated, own_level_only=own))
                    self.assertEqual(([], []), (expanded, unterminated))

    def test_a_heredoc_in_a_substitution_in_a_brace_expansion_is_one(self):
        for cmd, want in (
                ("echo ${x:-$(cat <<E\nit's\nE\n)}\nid", 'echo ${x:-$(cat <<E\n)}\nid'),
                ("echo ${x:-`cat <<E\nit's\nE\n`}\nid", 'echo ${x:-`cat <<E\n`}\nid'),
                ('cat ${x:-<(cat <<E\na\nE\n)}\nid', 'cat ${x:-<(cat <<E\n)}\nid'),
                ('echo "${x:-$(cat <<E\nit\'s\nE\n)}"\nid', 'echo "${x:-$(cat <<E\n)}"\nid')):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bp.strip_heredoc_bodies(cmd))
                self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd, own_level_only=True))

    def test_a_heredoc_beside_a_brace_expansion_is_one(self):
        # A quote or a newline in the `${…}` is its own, so the body after the
        # line is still found and a `<<F` past it still armed.
        for head in ('cat <<F ${x:-<<E}', 'cat <<F ${x:-\n}', 'cat ${x:-<<E} <<F',
                     'cat ${x:-a #} <<F', 'cat "${x:-"a"}" <<F', 'cat ${x:-(} <<F',
                     'cat ${x:-)} <<F', 'cat ${x:-((} <<F', 'cat "${x:-\'a"b\'}" <<F'):
            for own in (False, True):
                with self.subTest(head=head, own_level_only=own):
                    self.assertEqual(head + '\nid', bp.strip_heredoc_bodies(
                        head + "\nit's\nF\nid", own_level_only=own))

    def test_a_newline_in_a_substitution_opens_no_outer_body(self):
        # The `<<F` body starts after the line, past the `)`. Each runs `id` on
        # bash 5.3.15.
        for inner in ('$(a\n)', '"$(a\n)"', '`a\n`', '<(a\n)', '>(a\n)', '${ a\n}',
                      '$(case a in a) b\n;; esac)', '${x:-$(a\n)}', '${x:-<(a\n)}',
                      '$(a <(b\n))', '$(a $(b\n))'):
            for own in (False, True):
                with self.subTest(inner=inner, own_level_only=own):
                    head = 'cat <<F ' + inner
                    self.assertEqual(head + '\nid', bp.strip_heredoc_bodies(
                        head + "\nit's\nF\nid", own_level_only=own))

    def test_a_closed_backtick_leaves_the_next_line_whole(self):
        # `id` runs on bash 5.3.15.
        self.assertEqual('echo `a`; cat <<F $(b\n)\nid', bp.strip_heredoc_bodies(
            "echo `a`; cat <<F $(b\n)\nit's\nF\nid"))

    def test_a_body_ends_at_the_first_whole_line(self):
        for op, body, rest in (('<<E', 'E\n', 'id'), ('<<E', 'a\nE\n', 'id'),
                               ('<<E', 'Ex\nxE\n E\n\tE\nE \nE\n', 'id'),
                               ('<<E', 'a\nE', ''), ('<<E', 'E', ''),
                               ('<<-E', '\t\tE\n', 'id'), ('<<-E', 'a\n \tE\n\tE', ''),
                               ('<<E.', 'Ex\nE.\n', 'id'), ('<<-E.', 'Ex\nE.\n', 'id')):
            with self.subTest(op=op, body=body):
                unterminated = []
                self.assertEqual('cat %s\n%s' % (op, rest), bp.strip_heredoc_bodies(
                    'cat %s\n%s%s' % (op, body, rest), unterminated=unterminated))
                self.assertEqual([], unterminated)

    def test_many_unclosed_substitutions_stay_quick(self):
        for unit in ('$(cat <<E\n', '$(cat <<-E\n', '${ a ', '<(a '):
            with self.subTest(unit=unit):
                start = time.process_time()
                bp.strip_heredoc_bodies('cat <<F\nF\n' + unit * 4000)
                self.assertLess(time.process_time() - start, 1.5)

    def test_a_process_substitution_keeps_its_body_when_asked(self):
        cmd = "cat <(cat <<E\nit's\nE\n) <<F\na\nF\nid"
        self.assertEqual('cat <(cat <<E\n) <<F\nid',
                         bp.strip_heredoc_bodies(cmd, own_level_only=True))
        self.assertEqual("cat <(cat <<E\nit's\nE\n) <<F\nid", bp.strip_heredoc_bodies(
            cmd, own_level_only=True, keep_process=True))

    def test_text_that_opens_nothing_leaves_the_next_line_whole(self):
        # `id` runs on bash 5.3.15 after each.
        for head in ('echo "<("; cat <<F <(a\n)', 'echo "`a`" \'<(\'; cat <<F ${ a\n}',
                     'echo $(a)#b; cat <<F', 'echo ${ a; }#b <(a)#b; cat <<F'):
            for own in (False, True):
                with self.subTest(head=head, own_level_only=own):
                    self.assertEqual(head + '\nid', bp.strip_heredoc_bodies(
                        head + "\nit's\nF\nid", own_level_only=own))

    def test_an_unclosed_substitution_hides_nothing_new(self):
        # bash runs none of these. The body still ends at its own line.
        for head in ('echo $(a; cat <<F', 'cat <(a; cat <<F', 'echo `a; cat <<F'):
            with self.subTest(head=head):
                self.assertEqual(head + '\nid', bp.strip_heredoc_bodies(
                    head + "\nit's\nF\nid"))
        # At its own level the body belongs to the substitution, and stays.
        cmd = "echo $(\ncat <<F\nit's\nF\nid"
        self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd, own_level_only=True))

    def test_a_heredoc_in_a_funsub_is_one(self):
        self.assertEqual('echo ${ cat <<E\n}\nid',
                         bp.strip_heredoc_bodies("echo ${ cat <<E\nit's\nE\n}\nid"))

    def test_an_unclosed_brace_expansion_holds_nothing(self):
        # bash runs none of it, so the reading before Q486 stands.
        self.assertEqual('echo ${x:-<<E\n', bp.strip_heredoc_bodies('echo ${x:-<<E\nid\nE'))

    def test_a_heredoc_after_an_escaped_blank_and_hash_is_one(self):
        # bash 5.3.15 reads the `#` in the first two as text, so `<<EOF` opens
        # a body; in the last two it is a comment and `id` runs (Q324).
        self.assertEqual('cat a\\ #<<EOF\n',
                         bp.strip_heredoc_bodies('cat a\\ #<<EOF\nid\nEOF'))
        self.assertEqual('echo a\\\n#<<EOF\n',
                         bp.strip_heredoc_bodies('echo a\\\n#<<EOF\nid\nEOF'))
        for cmd in ('cat a\\\\ #<<EOF\nid\nEOF', 'echo a \\\n#<<EOF\nid\nEOF'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd))

    def test_a_backtick_body_keeps_the_line_after_an_escaped_blank(self):
        # bash halves a backtick body's `\\` before parsing it, so 3 or 7
        # backslashes there leave an even run, the `#` is a comment, and `id`
        # runs. Inside backticks the body is kept whatever the count.
        for k in (1, 3, 7):
            cmd = 'echo `cat a%s #<<EOF\nid\nEOF\n`' % ('\\' * k)
            with self.subTest(k=k):
                self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd))

    def test_here_string_is_a_different_operator(self):
        self.assertEqual('grep x <<< "$v"', bp.strip_heredoc_bodies('grep x <<< "$v"'))

    def test_quoted_operator_is_text(self):
        self.assertEqual("echo '<<EOF' ; echo real",
                         bp.strip_heredoc_bodies("echo '<<EOF' ; echo real"))

    def test_unterminated_body_is_swallowed_and_reportable(self):
        # Bash hands an unterminated body over as data, so it is stripped. A
        # guard that would rather keep judging the text reads it back out.
        cmd = "cat <<'EOF'\nkubectl delete ns payments"
        seen = []
        self.assertEqual("cat <<'EOF'\n", bp.strip_heredoc_bodies(cmd, None, seen))
        self.assertEqual(['kubectl delete ns payments'], seen)

    def test_terminated_body_is_not_reported_as_unterminated(self):
        seen = []
        bp.strip_heredoc_bodies('cat <<EOF\nbody\nEOF\n', None, seen)
        self.assertEqual([], seen)


class LexTests(unittest.TestCase):
    def test_operators_become_their_own_tokens(self):
        self.assertEqual(['a', '&&', 'b', '|', 'c'], self.lex('a && b | c'))

    def test_pipe_both_streams_is_one_operator(self):
        # `|&` split into `|` and `&` reads as a backgrounded command that never
        # ran. Only exit-status-guard's copy had it in SEPARATORS.
        self.assertEqual(['a', '|&', 'b'], self.lex('a |& b'))

    def test_newline_is_a_boundary_not_whitespace(self):
        self.assertEqual(['a', '\n', 'b'], self.lex('a\nb'))

    def test_double_quotes_drop_the_backslashes_bash_drops(self):
        # Inside double quotes bash removes `\` before `$`, a backtick, `"`,
        # `\` and a newline, and only those (Q322).
        for cmd, word in (('"\\$X k"', '$X k'), ('"echo \\`k\\`"', 'echo `k`'),
                          ('"a\\\nb"', 'ab'), ('"a\\\\b"', 'a\\b'),
                          ('"\\"q"', '"q'), ('"\\a"', '\\a'),
                          ("'\\$X'", '\\$X'), ('"\\\\\\$X"', '\\$X')):
            with self.subTest(cmd=cmd):
                self.assertEqual(['echo', word], bp.lex('echo ' + cmd))

    def test_unbalanced_quote_raises_so_callers_defer(self):
        with self.assertRaises(ValueError):
            bp.lex('echo "unclosed')

    def test_a_backslash_ending_the_input_is_itself(self):
        # bash 5.3.15 runs `rm x \` with a last argument of `\`, where shlex
        # raised `No escaped character` and every guard deferred (Q349).
        for cmd, words in (('rm x \\', ['rm', 'x', '\\']),
                           ('rm x\\', ['rm', 'x\\']),
                           ('rm x \\\\\\', ['rm', 'x', '\\\\']),
                           ('rm x \\\\', ['rm', 'x', '\\']),
                           ('a |\\', ['a', '|', '\\'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(words, self.lex(cmd))
        # Inside a quote that never closes it stays unreadable, as in bash.
        # A backslash before a newline is not the last character, so it lexes
        # as it did; `strip_comments` is what joins a continuation.
        for cmd in ('echo "a \\', "echo 'a \\"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                bp.lex(cmd)
        self.assertEqual(['rm', 'x', '\ny'], self.lex('rm x \\\ny'))

    def test_a_word_knows_whether_an_operator_followed_it_directly(self):
        self.assertTrue(bp.lex('echo 2>f')[1].glued)
        self.assertFalse(bp.lex('echo 2 > f')[1].glued)
        self.assertFalse(bp.lex('echo 2 >f')[1].glued)

    def test_a_backtick_substitution_is_one_word(self):
        # bash parses the body on its own, so neither its spaces nor its `;`
        # split the word it sits in (Q274). Split, each fragment was judged as
        # a path or a command of its own.
        for cmd, words in (('cat `cat list.txt`', ['cat', '`cat list.txt`']),
                           ('echo `a; b` c', ['echo', '`a; b`', 'c']),
                           ('echo a`b c`d e', ['echo', 'a`b c`d', 'e']),
                           ('echo `echo "a b"` c', ['echo', '`echo "a b"`', 'c']),
                           ('echo `echo \\`x\\`` c', ['echo', '`echo \\`x\\``', 'c']),
                           ('x=`date` cmd', ['x=`date`', 'cmd'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(words, self.lex(cmd))
        self.assertTrue(bp.is_assignment(bp.lex('x=`date` cmd')[0]))
        # Quoted or escaped, a backtick opens nothing, and one that never
        # closes is left as it was.
        self.assertEqual(['cat', 'a`b', 'c'], self.lex("cat 'a`b' c"))
        self.assertEqual(['echo', '`', 'a'], self.lex('echo \\` a'))
        self.assertEqual(['echo', '`a', 'b'], self.lex('echo `a b'))

    def test_a_quote_in_a_substitution_in_double_quotes_closes_nothing(self):
        # bash 5.3.15 parses each body on its own and runs `id` after it, so
        # the inner `"` does not close the outer string (Q257). Read as
        # closing it, the real closing `"` was unbalanced and lex raised.
        for cmd, word in (('echo "$(echo \'"\')" ; id', '$(echo \'"\')'),
                          ('echo "$(echo $\'"\')" ; id', '$(echo $\'"\')'),
                          ('echo "`echo \'"\'`" ; id', '`echo \'"\'`'),
                          ('echo "$(printf \'%s"\' x)" ; id', '$(printf \'%s"\' x)'),
                          ('echo "$(case x in x) echo \'"\';; esac)" ; id',
                           '$(case x in x) echo \'"\';; esac)')):
            with self.subTest(cmd=cmd):
                self.assertEqual(['echo', word, ';', 'id'], self.lex(cmd))
        # Where POSIX quoting reads the line anyway, it is read as before. A
        # nested body's command then spills into the outer words, which is
        # what judges one nested past MAX_SUBST_DEPTH.
        self.assertEqual(['echo', '$(echo ")', ';', 'id'],
                         self.lex('echo "$(echo \\")" ; id'))
        self.assertIn('cat', self.lex('echo "$(echo "$(cat f)")"'))
        self.assertEqual(['echo', 'a$x', 'b'], self.lex('echo "a$x" b'))
        with self.assertRaises(ValueError):
            bp.lex('echo "$(echo a) b')

    def lex(self, cmd):
        return bp.glue_dollar_paren(bp.split_operator_runs(bp.lex(cmd)))


class CommandSubstitutionTests(unittest.TestCase):
    def test_single_quoted_substitution_is_literal(self):
        self.assertEqual([], bp.command_substitutions("echo '$(rm -rf /)'"))

    def test_double_quoted_substitution_is_live(self):
        self.assertEqual(['id'], bp.command_substitutions('echo "$(id)"'))

    def test_quotes_off_makes_every_substitution_live(self):
        # How bash reads an unquoted heredoc body: the apostrophe in a `don't`
        # must not switch the scanner off for the rest of the body.
        self.assertEqual(['id'], bp.command_substitutions("don't $(id)", quotes=False))

    def test_arithmetic_holds_no_command(self):
        self.assertEqual([], bp.command_substitutions('echo $((1+2))'))


class FunsubTests(unittest.TestCase):
    """bash 5.3's ``${ list; }`` and ``${| list; }`` substitute a list (Q357).

    Each command was driven under `env -i /opt/homebrew/bin/bash --norc
    --noprofile -c` (5.3.15), with the output noted beside it.
    """

    def test_each_form_is_a_body(self):
        for cmd, body in (
                ('echo ${ cd OUT; }; cat x', ' cd OUT; '),
                ('echo "${ cd OUT; }"; cat x', ' cd OUT; '),
                ('echo ${| cd OUT; }; cat x', ' cd OUT; '),
                ('x=${ cd OUT; }; cat x', ' cd OUT; '),
                ('echo ${\tcat x; }', '\tcat x; '),
                ('echo ${\ncat x\n}', '\ncat x\n'),
                ('echo ${x:-${ cat y; }}', ' cat y; ')):
            with self.subTest(cmd=cmd):
                funsubs = []
                self.assertEqual([body], bp.command_substitutions(
                    cmd, funsubs=funsubs))
                self.assertEqual([True], funsubs)

    def test_it_closes_at_a_brace_in_command_position(self):
        for cmd, body in (
                ('echo ${ echo }; }', ' echo }; '),           # }
                ('echo ${ { echo a; }; }', ' { echo a; }; '),  # a
                ('echo ${ echo a;}b', ' echo a;'),            # ab
                ('echo ${ echo a& }', ' echo a& '),           # (empty)
                ("echo ${ echo '}'; }", " echo '}'; "),       # }
                ('echo ${ echo $(echo }); }', ' echo $(echo }); '),  # }
                ('echo ${ case x in x) echo c;; esac; }',
                 ' case x in x) echo c;; esac; ')):           # c
            with self.subTest(cmd=cmd):
                self.assertEqual([body], bp.command_substitutions(cmd))

    def test_what_bash_does_not_run_is_no_body(self):
        for cmd in ('echo ${ echo a }',       # unexpected EOF
                    "echo '${ cd OUT; }'",    # literal
                    'echo \\${ cd OUT; }',    # escaped
                    'echo ${x}'):
            with self.subTest(cmd=cmd):
                self.assertEqual([], bp.command_substitutions(cmd))

    def test_other_bodies_are_not_funsubs(self):
        funsubs = []
        self.assertEqual(['a', 'b'], bp.command_substitutions(
            'echo $(a) `b`', funsubs=funsubs))
        self.assertEqual([False, False], funsubs)

    def test_a_funsub_holds_its_own_close_inside_a_substitution(self):
        # `a b`. Read as a parameter, it ended at the `}` in its comment, and
        # the `)` after that closed the `$( )` before `echo b`.
        cmd = 'echo $( echo ${ echo a; # } )\n}; echo b )'
        self.assertEqual([' echo ${ echo a; # } )\n}; echo b '],
                         bp.command_substitutions(cmd))


class OwnLevelHeredocTests(unittest.TestCase):
    def test_a_funsub_keeps_its_heredoc_as_a_substitution_does(self):
        # Stripped, the body handed on was `cat <<E\nP;`, whose `P` a second
        # strip then swallows as heredoc data (Q357).
        for cmd in ('echo $( cat <<E\nhi\nE\nP; )',
                    'echo ${ cat <<E\nhi\nE\nP; }',
                    'echo "${ cat <<E\nhi\nE\nP; }"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(cmd, bp.strip_heredoc_bodies(
                    cmd, own_level_only=True))


class ArithmeticCloseTests(unittest.TestCase):
    """Whether bash reads a `((` as arithmetic, and where it ends (Q338, Q361).

    Each command was driven under `env -i /opt/homebrew/bin/bash --norc
    --noprofile -c` (5.3.15), with the output noted beside it.
    """
    QUOTED_PARENS = ('$(( $(echo ")" | wc -c) ))',           # 2
                     '$(( $(echo "(" | wc -c) ))',           # 2
                     '$(( $(( $(echo "(" | wc -c) )) + 1 ))')  # 3

    def test_the_delimiter_decides_not_the_text(self):
        for cmd, bodies in (
                ('echo $((echo x))', []),             # arithmetic syntax error
                ('echo $(( 1 ) )', ['( 1 ) ']),       # `1: command not found`
                ('echo $((echo x) ; echo P)', ['(echo x) ; echo P']),  # x P
                ('echo $((1)+(2))', ['(1)+(2)']),     # syntax error near `+`
                ('x=1; echo $(( ${x:-(} ) ))', []),   # arithmetic: `(` counts
                ('echo ${x:-$((echo x) ; echo ID)}', ['(echo x) ; echo ID'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(bodies, bp.command_substitutions(cmd))

    def test_a_quoted_paren_in_arithmetic_closes_nothing(self):
        # Counted flat, the quoted paren closed the `$((` early or left it open,
        # and the commands after it were cut from a body or never scanned.
        for arith in self.QUOTED_PARENS:
            body = 'echo %s ; cat /etc/passwd' % arith
            wrapped = '${x:-%s}' % arith
            with self.subTest(arith=arith):
                self.assertEqual(bp.command_substitutions(arith) + ['echo ID'],
                                 bp.command_substitutions(
                                     'echo %s ; echo $(echo ID)' % arith))
                self.assertEqual([body], bp.command_substitutions('x=$(%s)' % body))
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)"' % body))
                self.assertEqual(len(wrapped), bp._brace_end(wrapped, 0))
                self.assertEqual(['echo RAN'], bp.process_substitutions(
                    'echo %s <(echo RAN)' % arith))
                self.assertEqual(len(arith) + 3, bp._subscript_end(
                    'A[%s]=1' % arith, 1))

    def test_a_subshell_substitution_in_double_quotes_is_scanned(self):
        for inner in ('$((echo x) ; echo ID)',                # x, ID
                      '$((echo ")") ; echo ID)'):             # ), ID
            body = 'echo "%s"' % inner
            with self.subTest(inner=inner):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)"' % body))
                self.assertEqual([inner[2:-1]], bp.command_substitutions(body))

    def test_an_arithmetic_command_holds_no_comment(self):
        cmd = '(( $(echo "(" | wc -c) #2 )); echo $(echo ID)'  # error, then ID
        self.assertEqual(cmd, bp.strip_comments(cmd))
        self.assertEqual(['echo "(" | wc -c', 'echo ID'],
                         bp.command_substitutions(cmd))

    def test_an_arithmetic_shift_arms_no_heredoc(self):
        cmd = '(( $(echo "(" | wc -c) << 2 )) ; cat <<EOF\nbody\nEOF\necho ID'
        self.assertEqual('(( $(echo "(" | wc -c) << 2 )) ; cat <<EOF\necho ID',
                         bp.strip_heredoc_bodies(cmd))                 # body, ID

    def test_nested_arithmetic_holds_at_any_depth(self):
        # The close is found through the trampoline and stepped over, so depth
        # costs neither a Python frame nor a rescan of what it closed.
        for depth in (1, 1000, 2000):
            arith = '$(( 1 + ' * depth + '1' + ' ))' * depth
            with self.subTest(depth=depth):
                self.assertEqual(['id'], bp.command_substitutions(
                    'echo %s ; echo $(id)' % arith))
                self.assertEqual(['echo "%s" ; id' % arith],
                                 bp.command_substitutions(
                                     'x=$(echo "%s" ; id)' % arith))
                self.assertEqual(['(echo x) ; ' + '$((echo x) ; ' * (depth - 1)
                                  + 'id' + ')' * (depth - 1)],
                                 bp.command_substitutions(
                                     'echo ' + '$((echo x) ; ' * depth
                                     + 'id' + ')' * depth))

    def test_a_subshell_substitution_keeps_its_heredoc(self):
        # bash ends the substitution at its `)`, so the heredoc there is
        # unterminated and `hi` and `EOF` run as commands.
        cmd = 'echo $((cat <<EOF) ; echo ID)\nhi\nEOF\n'
        self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd))

    def test_a_comment_in_quoted_arithmetic_can_make_it_a_substitution(self):
        # Quoted, bash reads the span with and without comments, and it is
        # arithmetic only when both close on the same `))` (Q375).
        for cmd, bodies in (
                ('echo "$(( 1 # ))\n) ; echo RAN)"',          # 1: not found, RAN
                 ['( 1 # ))\n) ; echo RAN']),
                ('echo "$(( 1 # (\n) ; echo RAN ))"',         # 1: not found, RAN)
                 ['( 1 # (\n) ; echo RAN ']),
                ('echo "$(( 1 # ))\n))"', ['( 1 # ))\n)']),   # 1: not found
                ('echo "$(( 1 # )\n echo RAN ))"',            # 1: not found, RAN
                 ['( 1 # )\n echo RAN )']),
                ('echo ${x:-$(( 1 # ))\n) ; echo RAN)}',      # 1: not found, RAN
                 ['( 1 # ))\n) ; echo RAN']),
                ('echo "$(echo "$(( 1 # ))\n) ; echo RAN)")"',
                 ['echo "$(( 1 # ))\n) ; echo RAN)"']),
                # In the comment `\⏎` continues it, and bash drops it from
                # the body it runs.
                ('echo "$(( 1 # \\\n))\n) ; echo RAN)"',        # 1: not found, RAN
                 ['( 1 # ))\n) ; echo RAN']),
                ('echo "$(( 1 # \\\n echo A ))\n) ; echo RAN)"',  # 1, RAN; no A
                 ['( 1 #  echo A ))\n) ; echo RAN'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(bodies, bp.command_substitutions(cmd))
        self.assertEqual(['( 1 # ))\n) ; echo RAN'], bp.command_substitutions(
            '$(( 1 # ))\n) ; echo RAN)\n', quotes=False))   # an unquoted heredoc

    def test_a_hash_that_starts_no_comment_keeps_arithmetic(self):
        for cmd in ('echo "$(( 1# ))\n) ; echo RAN)"',    # invalid arithmetic base
                    'echo "$(( x# ))\n) ; echo RAN)"',    # invalid operator
                    'echo "$(( 1;# ))\n) ; echo RAN)"',   # invalid operator
                    'echo "$(( 2#11 ))"',                 # 3
                    'echo "$(( 1 # c\n ))"',              # invalid operator
                    'echo "$(( "a # b" ))"',
                    'echo "$(( ${x:- # } ))"',            # syntax error, nothing
                    'echo "$(( 1 # \\\\\n))\n) ; echo RAN)"',  # error on `# \⏎`
                    'echo $(( 1 # ))\n) ; echo RAN)'):    # syntax error, nothing
            with self.subTest(cmd=cmd):
                self.assertEqual([], bp.command_substitutions(cmd))
        # A bare `((` in a quoted body keeps the unquoted rule: ` ; echo RAN)`
        # is printed, not run.
        self.assertEqual([' (( 1 # ))\n'], bp.command_substitutions(
            'echo "$( (( 1 # ))\n) ; echo RAN)"'))

    def test_the_comment_body_drops_a_quoted_backslash_newline(self):
        # bash drops `\⏎` in single quotes too, a pair at a time, unless the
        # `$((` is written in a `${…}` word. The comments are what printf printed.
        keep = "( 1 # ))\n) ; printf %s 'a\\\nb'"
        for cmd, quotes, body in (
                ('echo "$(( 1 # ))\n) ; printf %s \'a\\\nb\')"', True,   # ab
                 "( 1 # ))\n) ; printf %s 'ab'"),
                ('echo "$(( 1 # ))\n) ; printf %s \'a\\\\\nb\')"', True,  # a\\⏎b
                 "( 1 # ))\n) ; printf %s 'a\\\\\nb'"),
                ('echo "$(( 1 # ))\n) ; printf %s \'a\\\\\\\nb\')"', True,  # a\\b
                 "( 1 # ))\n) ; printf %s 'a\\\\b'"),
                ('$(( 1 # ))\n) ; printf %s \'a\\\nb\')\n', False,       # ab
                 "( 1 # ))\n) ; printf %s 'ab'"),
                ('${x:-$(( 1 # ))\n) ; printf %s \'a\\\nb\')}\n', False,  # ab
                 "( 1 # ))\n) ; printf %s 'ab'"),
                ('echo "${x:-y}$(( 1 # ))\n) ; printf %s \'a\\\nb\')"', True,
                 "( 1 # ))\n) ; printf %s 'ab'"),                         # yab
                ('echo "${x:-"$(( 1 # ))\n) ; printf %s \'a\\\nb\')"}"', True,
                 "( 1 # ))\n) ; printf %s 'ab'"),                         # ab
                ('echo ${x:-$(( 1 # ))\n) ; printf %s \'a\\\nb\')}', True,
                 keep),                                                    # a\⏎b
                ('echo "${x:-$(( 1 # ))\n) ; printf %s \'a\\\nb\')}"', True,
                 keep)):                                                   # a\⏎b
            with self.subTest(cmd=cmd):
                self.assertEqual([body], bp.command_substitutions(
                    cmd, quotes=quotes))
    def test_a_substitution_in_arithmetic_is_returned(self):
        # bash expands a `$((` body like an unquoted heredoc body (Q362).
        for cmd, bodies in (
                ('echo $(( $(make check | tail -1 | wc -c) ))',   # 2
                 ['make check | tail -1 | wc -c']),
                ('echo "$(( $(echo RAN) ))"', ['echo RAN']),
                ("echo $(( '$(echo RAN)' ))", ['echo RAN']),      # RAN, error
                ('echo $(( "$(echo RAN)" ))', ['echo RAN']),
                ('echo $(( `echo RAN` ))', ['echo RAN']),
                ('echo "$(( 1 # $(echo RAN)\n ))"', ['echo RAN']),  # RAN, error
                ('echo $(( ${x:-$(echo RAN)} ))', ['echo RAN']),
                ('echo $(( ${ echo RAN; } ))', [' echo RAN; ']),
                ('echo $(( a[$(echo RAN)] ))', ['echo RAN']),
                ('echo $(( $(( $(echo RAN) )) + 1 ))', ['echo RAN']),
                ('x=$(( $(echo A) + $(echo B) )); $(echo C)',
                 ['echo A', 'echo B', 'echo C']),
                ("echo $(( '$(( 1 # ))\n) ; echo RAN)' ))",       # 1: not found
                 ['( 1 # ))\n) ; echo RAN']),
                ('echo "$(( "$(( 1 # ))\n) ; echo RAN)" ))"',      # 1: not found
                 ['( 1 # ))\n) ; echo RAN']),
                ('echo $(( 1 ))#x $(echo ID)', ['echo ID']),
                ('echo $(( \\$(echo RAN) ))', [])):                # error only
            with self.subTest(cmd=cmd):
                self.assertEqual(bodies, bp.command_substitutions(cmd))
        spans = []
        bp.command_substitutions('echo $(( $(a) + 1 ))', spans=spans)
        self.assertEqual([(9, 13)], spans)

    def test_a_quote_in_an_arithmetic_command_or_dollar_bracket_is_text(self):
        # bash expands those bodies the way it does a `$((` one (Q415).
        for cmd, bodies in (
                ("(( '$(echo RAN)' ))", ['echo RAN']),           # RAN, error
                ("echo $[ '$(echo RAN)' ]", ['echo RAN']),       # RAN, error
                ("for (( i='$(echo RAN)'; i<0; )); do :; done", ['echo RAN']),
                ("for((i='$(echo RAN)'; i<0; )); do :; done", ['echo RAN']),
                ("x=1; ((x)) && (( '$(echo RAN)' ))", ['echo RAN']),
                ("if ! (( '$(echo RAN)' )); then :; fi", ['echo RAN']),
                ("case a in a) (( '$(echo RAN)' ));; esac", ['echo RAN']),
                ("echo ${x:-$[ '$(echo RAN)' ]}", ['echo RAN']),
                ("(( $[ '$(echo RAN)' ] ))", ['echo RAN']),
                ("echo $[ 1 ] '$(echo X)' ; (( 1 )) '$(echo Y)'", []),
                ('((1))#c; echo $(echo X)', []),                 # nothing
                ('echo $[1]#c $(echo RAN)', ['echo RAN']),       # 1#c RAN
                # Not an arithmetic command, so the quotes hold.
                ("cat <(( '$(echo X)' ))", []),     # `$(echo X)`: not found
                ("cat <((echo '$(echo X)'))", []),               # $(echo X)
                ("echo (( '$(echo X)' ))", []),                  # syntax error
                ("[[ a == @(('$(echo X)')) ]]", []),
                ("[[ ! (( '$(echo X)' == 1 )) ]]", []),
                ("[[ ( (('$(echo X)')) ) ]]", []),
                ("case a in @( (('$(echo X)')) )) :;; esac", []),
                ("(( '$(echo X)' + 1", []),                      # syntax error
                ("echo $[ '$(echo X)'", [])):                    # syntax error
            with self.subTest(cmd=cmd):
                self.assertEqual(bodies, bp.command_substitutions(cmd))

    def test_a_brace_word_in_arithmetic_keeps_a_quoted_backslash_newline(self):
        # As outside arithmetic, a comment-made `$( (` written in a `${…}` word
        # keeps `\⏎` in single quotes; printf printed the comment's column.
        keep = "( 1 # ))\n) ; printf %s 'a\\\nb'"
        drop = "( 1 # ))\n) ; printf %s 'ab'"
        for cmd, body in (
                ('echo "$(( ${x:-$(( 1 # ))\n) ; printf %s \'a\\\nb\')} ))"',
                 keep),                                                    # a\⏎b
                ('echo "$(( ${x:-"y"$(( 1 # ))\n) ; printf %s \'a\\\nb\')} ))"',
                 keep),                                                    # a\⏎b
                ('echo "$(( ${x:-"$(( 1 # ))\n) ; printf %s \'a\\\nb\')"} ))"',
                 drop),                                                    # ab
                ('echo $(( "$(( 1 # ))\n) ; printf %s \'a\\\nb\')" ))',
                 drop),                                                    # ab
                ('echo $(( ${x:-"$(( 1 # ))\n) ; printf %s \'a\\\nb\')"} ))',
                 drop),                                                    # ab
                ('echo "$(( ${x:-\'$(( 1 # ))\n) ; printf %s \'a\\\nb\')\'} ))"',
                 drop)):                                                   # 'ab'
            with self.subTest(cmd=cmd):
                self.assertEqual([body], bp.command_substitutions(cmd))


class ProcessSubstitutionTests(unittest.TestCase):
    """`<(…)` and `>(…)` bodies, which command_substitutions never returns (Q277).

    Each "runs" case created a file under `env -i /opt/homebrew/bin/bash
    --norc --noprofile -c` (5.3.15) with `touch` as the body, and each "runs
    nothing" case did not.
    """
    def test_bash_runs_these(self):
        for cmd, body in (('tail <(make check)', 'make check'),
                          ('true >(rm x)', 'rm x'),
                          ('echo x 2>(touch two)', 'touch two'),
                          ('echo a=<(touch eq)', 'touch eq'),
                          ('make check > >(tee log)', 'tee log'),
                          ('diff <(a | b) <(c)', 'a | b')):
            with self.subTest(cmd=cmd):
                self.assertIn(body, bp.process_substitutions(cmd))

    def test_bash_runs_none_of_these(self):
        for cmd in ('echo "<(id)"', "echo '<(id)'", 'echo \\<(id)',
                    'echo >>(id)', 'echo &>(id)', 'cat <<(id)'):
            with self.subTest(cmd=cmd):
                self.assertEqual([], bp.process_substitutions(cmd))

    def test_command_substitutions_still_returns_none(self):
        # The new function is additive: no other guard's view of `<(…)` moves.
        self.assertEqual([], bp.command_substitutions('tail <(make check)'))

    def test_one_inside_a_funsub_is_left_for_the_rescan(self):
        for cmd in ('echo ${ cat <(id); }', 'echo "${ cat <(id); }"',
                    'echo ${ cat ${x:-<(id)}; }'):
            with self.subTest(cmd=cmd):
                self.assertEqual([], bp.process_substitutions(cmd))
        self.assertEqual(['id'], bp.process_substitutions('echo ${ a; }; cat <(id)'))
        # One that never closes hides nothing after it.
        self.assertEqual(['id'], bp.process_substitutions('echo ${ a; cat <(id)'))

    def test_one_inside_a_command_substitution_is_left_for_the_rescan(self):
        cmd = 'x=$(cat <(make check))'
        self.assertEqual([], bp.process_substitutions(cmd))
        self.assertEqual(['make check'],
                         bp.process_substitutions(bp.command_substitutions(cmd)[0]))

    def test_a_span_covers_the_whole_substitution(self):
        text = 'diff <(a) x'
        spans = []
        bp.process_substitutions(text, spans=spans)
        start, end = spans[0]
        self.assertEqual('<(a)', text[start:end])


class BacktickBodyTests(unittest.TestCase):
    """A backtick body is returned as the command bash runs (Q226).

    bash drops the backslash before a backtick, `$` or backslash inside one,
    and before `"` too when the substitution sits in double quotes. Returned
    raw, ``echo `echo \\`id\\``` came back as ``echo \\`id\\``` and re-scanning
    found nothing. Driven under `env -i /opt/homebrew/bin/bash --norc
    --noprofile -c` (5.3.15).
    """
    def walk(self, cmd):
        bodies = bp.command_substitutions(cmd)
        return bodies + [b for body in bodies for b in self.walk(body)]

    def test_a_nested_substitution_is_found_on_the_rescan(self):
        # bash runs the inner command in each of these.
        for cmd in ('echo `echo \\`id\\``', 'echo "`echo \\`id\\``"',
                    'x=`echo \\`id\\``', 'echo `echo $(echo \\`id\\`)`'):
            with self.subTest(cmd=cmd):
                self.assertIn('id', self.walk(cmd))

    def test_what_bash_leaves_escaped_stays_escaped(self):
        # bash runs no inner command for these.
        for cmd in ('echo `echo \\\\\\`id\\\\\\``', "echo `echo '\\`id\\`'`",
                    'echo "\\`id\\`"'):
            with self.subTest(cmd=cmd):
                self.assertNotIn('id', self.walk(cmd))

    def test_a_double_quote_unescapes_only_inside_double_quotes(self):
        # printf prints `<a b>` for the first and `<"a><b">` for the second.
        self.assertEqual(['printf x "a b"'],
                         bp.command_substitutions('echo "`printf x \\"a b\\"`"'))
        self.assertEqual(['printf x \\"a b\\"'],
                         bp.command_substitutions('echo `printf x \\"a b\\"`'))


class SubstitutionSpanTests(unittest.TestCase):
    """`spans` says where each body's substitution sat, which its text cannot.

    A caller resolving a body's relative paths needs the directory in force at
    that point in the string, and two identical bodies written on either side of
    a `cd` are indistinguishable by text alone (Q169).
    """
    def test_a_span_covers_the_whole_substitution(self):
        text = 'cd sub && echo $(cat ../x)'
        spans = []
        self.assertEqual(['cat ../x'],
                         bp.command_substitutions(text, spans=spans))
        start, end = spans[0]
        self.assertEqual('$(cat ../x)', text[start:end])

    def test_a_backtick_span_covers_its_own_delimiters(self):
        text = 'echo `cat x`'
        spans = []
        bp.command_substitutions(text, spans=spans)
        start, end = spans[0]
        self.assertEqual('`cat x`', text[start:end])

    def test_two_identical_bodies_get_distinct_spans(self):
        # The whole reason a position beats keying on body text.
        text = 'cat $(id) && cd sub && cat $(id)'
        spans = []
        self.assertEqual(['id', 'id'],
                         bp.command_substitutions(text, spans=spans))
        self.assertEqual(2, len(set(spans)))
        for start, end in spans:
            self.assertEqual('$(id)', text[start:end])

    def test_a_skipped_substitution_contributes_no_span(self):
        # Single-quoted and arithmetic are not substitutions, so the spans stay
        # aligned with the bodies rather than counting what was passed over.
        text = "echo '$(a)' $((1+2)) $(b)"
        spans = []
        self.assertEqual(['b'], bp.command_substitutions(text, spans=spans))
        start, end = spans[0]
        self.assertEqual('$(b)', text[start:end])


class HeredocBodySequenceTests(unittest.TestCase):
    """`bodies` reports every heredoc; `expanded` reports a subset (Q169).

    A caller pairing a body with the `<<WORD` the tokenizer still sees has to
    count them the way the tokenizer does, and one quoted delimiter earlier in
    the string shifts every later body by one.
    """
    CMD = "cat <<'A' && cat <<B\nliteral\nA\nlive\nB\n"

    def test_every_body_is_reported_with_its_quoting(self):
        bodies = []
        bp.strip_heredoc_bodies(self.CMD, bodies=bodies)
        self.assertEqual([("literal\nA\n", True), ("live\nB\n", False)], bodies)

    def test_expanded_alone_would_shift_the_index(self):
        bodies, expanded = [], []
        bp.strip_heredoc_bodies(self.CMD, bodies=bodies, expanded=expanded)
        self.assertEqual(["live\nB\n"], expanded)
        self.assertEqual(1, [b for b, _ in bodies].index(expanded[0]))

    def test_own_level_only_reports_only_the_top_levels(self):
        # A substitution's own heredoc stays inside the body the recursion gets,
        # so it must not be counted against a `<<` the outer stream never shows.
        cmd = 'cat <<A && echo "$(cat <<X\nb\nX\n)"\ntop\nA\n'
        bodies = []
        bp.strip_heredoc_bodies(cmd, own_level_only=True, bodies=bodies)
        self.assertEqual([("top\nA\n", False)], bodies)

    def test_a_place_is_the_double_less_of_each_body(self):
        for head in ('echo $((1<<2)); cat <<%s', '((x=1<<2)); cat << %s',
                     'echo ${x:-<<E}; cat <<%s', 'cat <<%s; echo ${x:1<<2}',
                     'echo "<<"; cat <<-%s', 'cat <<<E <<%s; ((1<<2))',
                     "echo $(cat <<E\nit's\nE\n); cat <<%s",
                     "cat <<%s; echo $(cat <<E\nit's\nE\n)",
                     'cat <<%s <<%s; echo a'):
            for own in (False, True):
                with self.subTest(head=head, own_level_only=own):
                    bodies, places = [], []
                    names = ['F%d' % k for k in range(head.count('%s'))]
                    cmd = head % tuple(names) + ''.join(
                        '\n$(id)\n' + n for n in names) + '\nid'
                    text = bp.strip_heredoc_bodies(
                        cmd, own_level_only=own, bodies=bodies, places=places)
                    self.assertEqual(len(bodies), len(places))
                    got = [(text[at-2:at], text[at:].lstrip(' -')[:2])
                           for (body, _), at in zip(bodies, places)
                           if '$(id)' in body]
                    self.assertEqual([('<<', n) for n in names], got)


class CasePatternScanTests(unittest.TestCase):
    """A `case` pattern's `)` needs no opener, so it must not end a `$(…)` (Q81).

    Every command here was run under bash 5.3 while these were written: each
    prints its clause's output followed by the `T` after the substitution,
    which is what says bash read the whole clause as inside it. Only bash 3.2
    agrees with the pre-fix reading, where the body came back as `case $x in a`
    and the clause -- heredocs included -- was never scanned.
    """
    def test_bare_pattern_does_not_close_the_substitution(self):
        self.assertEqual(['case $x in a) cat /etc/passwd;; esac'],
                         bp.command_substitutions(
                             'echo "$(case $x in a) cat /etc/passwd;; esac)" T'))

    def test_parenthesised_pattern_still_works(self):
        self.assertEqual(['case $x in (a) cat /etc/passwd;; esac'],
                         bp.command_substitutions(
                             'echo "$(case $x in (a) cat /etc/passwd;; esac)" T'))

    def test_every_clause_terminator_returns_to_a_pattern(self):
        for term in (';;', ';&', ';;&'):
            body = 'case $x in a) echo P%s b) cat /etc/passwd;; esac' % term
            self.assertEqual([body],
                             bp.command_substitutions('echo "$(%s)" T' % body),
                             term)

    def test_a_nested_case_closes_only_its_own_clause(self):
        body = 'case $x in a) case $y in b) cat /etc/passwd;; esac;; esac'
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_esac_may_stand_where_a_pattern_would(self):
        # `case $x in esac` is a clause with no patterns, so the next `)` is
        # the substitution's own.
        self.assertEqual(['case $x in esac'],
                         bp.command_substitutions('echo "$(case $x in esac)" T'))

    def test_a_quoted_pattern_keeps_its_paren_literal(self):
        body = 'case $x in "a)b") cat /etc/passwd;; esac'
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_case_is_a_keyword_only_in_command_position(self):
        # `echo case` passes an operand. Reading it as the keyword would swallow
        # the real close and drop a substitution that reads fine today.
        for body in ('echo case', 'grep -c case /dev/null', 'echo esac in case'):
            self.assertEqual([body],
                             bp.command_substitutions('echo "$(%s)" T' % body), body)

    def test_a_keyword_reopens_command_position(self):
        body = 'if true; then case $x in a) cat /etc/passwd;; esac; fi'
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_a_bang_brace_or_closer_reopens_command_position(self):
        # Each prints `in` under bash 5.3: the pattern's `)` is the clause's.
        # Read as an operand, `case` let it close the substitution there.
        clause = 'case a in a) echo in;; esac'
        for body in (' ! %s ' % clause,
                     ' time ! ! %s ' % clause,
                     '{ %s; }' % clause,
                     ' if { :; } then %s; fi ' % clause,
                     ' if if :; then :; fi then %s; fi ' % clause,
                     ' if while false; do :; done then %s; fi ' % clause,
                     ' if case a in esac then %s; fi ' % clause,
                     ' if case a in a) :;; esac then %s; fi ' % clause):
            self.assertEqual([body],
                             bp.command_substitutions('echo $(%s) T' % body), body)

    def test_a_bang_brace_or_closer_as_an_operand_opens_nothing(self):
        # bash ends each at the pattern's `)`, so `x` is an argument to it.
        for body in (' echo ! case a in a', '!case a in a', ' echo { case a in a',
                     ' echo } case a in a', ' echo fi case a in a',
                     ' echo done case a in a'):
            self.assertEqual([body],
                             bp.command_substitutions('echo $(%s) x' % body), body)

    def test_esac_as_an_operand_ends_no_clause(self):
        # bash prints `esac x`, so the `b)` is a pattern, not the close.
        body = 'case a in a) echo esac x;; b) y;; esac'
        self.assertEqual([body], bp.command_substitutions('echo $(%s)' % body))

    def test_a_heredoc_in_a_clause_is_reached(self):
        # The gap this closes: the clause body was never scanned, so a heredoc
        # written there went with it. An odd quote in that body was a second
        # mechanism, closed since by HeredocInSubstitutionTests below.
        body = "case $x in a) cat <<EOF\n$(cat /etc/passwd)\nEOF\n;; esac"
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))


class HeredocInSubstitutionTests(unittest.TestCase):
    """A heredoc body inside a `$(…)` is data, so the scan steps over it (Q109).

    Read as shell syntax, an apostrophe in the body opened a single-quoted run
    that never closed: the scan ran to end-of-input, returned no terminator,
    and `command_substitutions` yielded nothing -- the whole substitution went
    unexamined. `strip_heredoc_bodies` does not pre-empt this in a `case`
    clause, where its own context tracking ends the substitution at the
    pattern's `)` before the `<<` is reached.
    """
    def test_an_apostrophe_in_a_body_does_not_swallow_the_substitution(self):
        body = "case $x in a) cat <<EOF\nit's fine\nEOF\ncat /etc/passwd;; esac"
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_a_tab_stripped_delimiter_is_recognised(self):
        body = "case $x in a) cat <<-EOF\n\tit's fine\n\tEOF\ncat /etc/passwd;; esac"
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_a_quoted_delimiter_still_ends_its_body(self):
        body = "case $x in a) cat <<'EOF'\nit's fine\nEOF\ncat /etc/passwd;; esac"
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_an_unterminated_body_runs_to_the_end(self):
        # bash swallows a body with no terminator to end-of-input, so no `)`
        # after it can close the substitution -- returning nothing is correct.
        self.assertEqual([], bp.command_substitutions(
            'echo "$(cat <<EOF\nit\'s fine\n)" T'))

    def test_a_herestring_arms_nothing(self):
        body = 'grep pat <<< "it\'s fine"'
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))

    def test_an_arithmetic_shift_arms_nothing(self):
        # `1<<4` is a shift. Armed as a delimiter it would swallow `4));…` as
        # body text and the substitution would never close.
        body = 'n=$((1<<4)); cat /etc/passwd'
        self.assertEqual([body], bp.command_substitutions('echo "$(%s)" T' % body))


class CommentInSubstitutionTests(unittest.TestCase):
    """A comment inside a `$(…)` is text to its newline (Q230).

    Read as syntax, a `)` in the comment closed the substitution there and an
    apostrophe opened a quoted run that never closed, so the command on the
    next line was either outside the body or no body came back at all. Driven
    under `env -i /opt/homebrew/bin/bash --norc --noprofile -c` (5.3.15), each
    body below runs its second line.
    """
    def test_a_paren_or_apostrophe_in_a_comment_is_text(self):
        for body in ('# )\ncat /etc/passwd', 'echo a # )\ncat /etc/passwd',
                     "# don't\ncat /etc/passwd", '# <<EOF\ncat /etc/passwd',
                     ' (echo a)# )\ncat /etc/passwd', 'echo a;# )\ncat /etc/passwd',
                     "echo $'a' #b)\ncat /etc/passwd", 'cat <(echo a) #b)\ncat /etc/passwd',
                     'echo a \\\n#b )\ncat /etc/passwd'):
            with self.subTest(body=body):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))
                self.assertEqual([body], bp.command_substitutions(
                    'x=$(%s) T' % body))

    def test_a_hash_inside_a_word_starts_no_comment(self):
        # None of these `#` starts a comment in bash (`$(echo a)#b` prints
        # `a#b`, `<(true)#b` prints `/dev/fd/63#b`), so the `)` after each
        # still closes the substitution.
        for body in ('echo a#', 'echo $#', 'echo ${#x}', 'echo $(echo a)#b',
                     'echo $((1))#b', 'echo \\ #', 'echo "a"#b', "echo $'a'#b",
                     'cat <(echo a)#b', 'tee >(cat)#b', 'echo a<(true)#b',
                     'echo a\\\n#b'):
            with self.subTest(body=body):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))

    def test_a_brace_or_backtick_span_holds_no_comment_or_close(self):
        # bash runs the `cat` in each (Q292): a `#` in `${…}` is text, a
        # backtick ends the comment inside it, and a `)` in either is text.
        for body in ('echo ${y:- #}; cat /etc/passwd',
                     'echo `true # c`; cat /etc/passwd',
                     'echo `echo a #c`cat /etc/passwd',
                     'echo ${y:-)} ; cat /etc/passwd',
                     'echo `echo )` ; cat /etc/passwd',
                     'echo ${y:-"#"} #c\ncat /etc/passwd',
                     'echo "${y:-"#)"}" ; cat /etc/passwd',
                     'echo "`echo ")"`" ; cat /etc/passwd'):
            with self.subTest(body=body):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))

    def test_a_nested_substitution_in_double_quotes_holds_its_quotes(self):
        # bash runs the `cat` in each (Q325): a `"` inside the nested `$(…)`,
        # in `$((…))` or not, closes nothing in the outer body.
        for body in ('echo "$(echo ")")" ; cat /etc/passwd',
                     'echo "$(echo "#)")" ; cat /etc/passwd',
                     'echo "$(( $(echo "(" | wc -c) ))" ; cat /etc/passwd',
                     'echo "$(( "1" + 2 ))" ; cat /etc/passwd'):
            with self.subTest(body=body):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))
                self.assertEqual([body], bp.command_substitutions(
                    'x=$(%s) T' % body))
        # The nested body still comes back when the outer one is scanned.
        self.assertEqual(['echo ")"'], bp.command_substitutions(
            'echo "$(echo ")")" ; cat /etc/passwd'))

    def test_deep_double_quoted_nesting_holds_its_quotes_at_any_depth(self):
        # Depth 26 is past MAX_SUBST_DEPTH, where a capped recursion read
        # flat again and closed the outer body before the `cat`.
        for depth in (1, 25, 26, 27, 1000):
            body = 'echo ")"'
            for _ in range(depth):
                body = 'echo "$(%s)"' % body
            body += ' ; cat /etc/passwd'
            with self.subTest(depth=depth):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))
                bp.strip_comments('echo "$(%s)"' % body)

    def test_nested_brace_spans_hold_at_any_depth(self):
        # A thousand of either shape raised RecursionError (Q337), so the
        # hook exited 1 and nothing judged the `cat` after it.
        shapes = (lambda b: '${y:-%s}' % b,
                  lambda b: '"${x:-$(echo %s)}"' % b,
                  lambda b: '${x:-$(echo %s)}' % b)
        for depth in (1, 24, 25, 26, 27, 1000):
            for shape in shapes:
                inner = '")"'
                for _ in range(depth):
                    inner = shape(inner)
                body = 'echo %s ; cat /etc/passwd' % inner
                with self.subTest(depth=depth, sample=shape('…')):
                    self.assertEqual([body], bp.command_substitutions(
                        'echo "$(%s)" T' % body))
                    self.assertEqual([body], bp.command_substitutions(
                        'x=$(%s) T' % body))
                    wrapped = '${y:-%s}' % body
                    self.assertEqual(len(wrapped), bp._brace_end(wrapped, 0))

    def test_unclosed_brace_levels_are_scanned_once(self):
        # Rescanning each failed `${` doubled the scans per level (Q370):
        # about 2^24 at d=24, and 553 once a scan is remembered.
        calls, real = [0], bp._brace_end_steps
        def counted(*args):
            calls[0] += 1
            if calls[0] > 10000:
                raise AssertionError('over 10,000 brace scans')
            return real(*args)
        for q in ('"', ''):
            calls[0] = 0
            with self.subTest(quoted=bool(q)), mock.patch.object(
                    bp, '_brace_end_steps', counted):
                self.assertEqual([], bp.command_substitutions(
                    'echo ' + q + '${x:-$(' * 24 + 'echo ; rm /etc/q370-x'))

    def test_unclosed_brace_levels_cost_linear_resumes(self):
        # A `$(` scan that read on past a failed `${` walked to the end of the
        # text once per level (Q421): d*(d+1) resumes, 4,002,000 at d=2000.
        resumes, real = [0], bp._scan_dollar_paren_steps
        def counted(*args, **kwargs):
            steps, result = real(*args, **kwargs), None
            while True:
                resumes[0] += 1
                if resumes[0] > 20000:
                    raise AssertionError('over 20,000 $( scan resumes')
                try:
                    result = yield steps.send(result)
                except StopIteration as done:
                    return done.value
        for head, level in (('echo ', '${x:-$('), ('echo "', '${x:-$('),
                            ('echo $(', '"${x:-$(')):
            resumes[0] = 0
            with self.subTest(head=head, level=level), mock.patch.object(
                    bp, '_scan_dollar_paren_steps', counted):
                self.assertEqual([], bp.command_substitutions(
                    head + level * 2000 + 'echo ; rm /etc/q421-x'))

    def test_an_unclosed_brace_ends_the_substitution_holding_it(self):
        # bash reads on to the end for the `}`, so nothing in the line runs,
        # and zsh too unless only its reading of a `'` lets the `}` close.
        for cmd, bodies in (
                ('echo $(echo ${x) ; echo RAN', []),        # EOF looking for `}'
                ('echo "$(echo "${x")" ; echo RAN', []),    # EOF looking for `}'
                ('echo $(echo ${x:-$(echo y)) ; echo RAN', []),
                ('echo $(echo ${x:-a}b ${y) $(echo RAN)', []),
                ('echo $(echo ${x}) ; echo $(echo RAN)',     # RAN
                 ['echo ${x}', 'echo RAN']),
                # zsh 5.9 reads a `'` in "${…}" as text and runs these.
                ('echo "$(echo RAN; echo "${x-it\'s}")"',
                 ['echo RAN; echo "${x-it\'s}"']),
                ('echo $(echo RAN; echo "${x/a/it\'s}")',
                 ['echo RAN; echo "${x/a/it\'s}"'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(bodies, bp.command_substitutions(cmd))
        self.assertEqual([], bp.process_substitutions('cat <(echo ${x) ; echo RAN'))


class CommentOutsideSubstitutionTests(unittest.TestCase):
    """A top-level comment opens no substitution and no quote (Q258).

    The companion to Q230's comment inside a `$(…)`. Driven under `env -i
    /opt/homebrew/bin/bash --norc --noprofile -c` (5.3.15) with `echo R''AN` as
    P, so a syntax error quoting the line cannot read as a run: bash runs P as
    a command of its own in the first loop, inside a substitution in the
    second (the extglob ones outside `[[ … ]]` once `shopt -s extglob` has
    run), and not at all for the two `#` that end a subshell or an
    arithmetic command.
    """
    P = 'rm /etc/probe-target'

    def test_a_dollar_paren_backtick_or_apostrophe_in_a_comment_is_text(self):
        for cmd, found in (
                ('echo hi # $(\nP\n# )', []),
                ('echo hi # $(\nP\necho )', []),
                ('echo hi # `\nP\n# `', []),
                ('true # `\nP\necho `', []),
                ('echo "a" #$(\nP\n#)', []),
                ('echo a&#$(\nP\n#)', []),
                ('echo a;#`\nP\n#`', []),
                ('echo x;#$(echo y)\nP', []),
                ('(true)#$(P)', []),
                ('((1))#$(P)', []),
                ('cat <<EOF\nx\nEOF\n# $(\nP\n# )', []),
                ('[[ a == b ]] #$(\nP\n#)', []),
                ('(#$(\nP\n#)\n)', []),
                ('echo a|#$(\nP\n#)', []),
                ("# don't\necho \"$(P)\"", ['P']),
                ("# don't\necho $(P)", ['P'])):
            cmd = cmd.replace('P', self.P)
            with self.subTest(cmd=cmd):
                self.assertEqual([b.replace('P', self.P) for b in found],
                                 bp.command_substitutions(cmd))

    def test_a_hash_bash_reads_as_text_opens_no_comment(self):
        for cmd in ('echo a#$(P)', 'echo $(true)#$(P)', 'echo `true`#$(P)',
                    'echo $((1))#$(P)', 'echo ${x}#$(P)', 'echo a\\\n#$(P)',
                    'echo a\\#$(P)', "echo $'x'#$(P)", 'echo "x"#$(P)',
                    "echo 'x'#$(P)", 'echo \\"#$(P)', 'echo $#$(P)',
                    'cat <(true)#$(P)', 'echo {a,#$(P)}', 'echo ${x:- #$(P)}',
                    'X[a #$(P)]=1', 'X[a #b]=$(P)', '(( 1 #$(P)\n))',
                    'echo $[1 #$(P)\n]', 'cat <<EOF\n# $(P)\nEOF',
                    # A `(` or `|` starts no word in an extglob group or in
                    # `[[ … ]]`. bash parses extglob there always, and
                    # elsewhere once `shopt -s extglob` has run.
                    '[[ x == @(a|#b) ]]; $(P)', '[[ a =~ (#$(P)) ]]',
                    'echo @(a|#b)$(P)', 'echo !(#b)$(P)', 'echo @(a)#$(P)',
                    'case x in @(a|#b)) $(P);; esac'):
            cmd = cmd.replace('P', self.P)
            with self.subTest(cmd=cmd):
                self.assertIn(self.P, bp.command_substitutions(cmd))

    def test_a_comment_inside_double_brackets_hides_no_later_substitution(self):
        # Inside `[[ … ]]` a `#` after a blank or a grouping `(` starts a
        # comment, so the `'` in one opens no quote (Q320). A `#` glued into a
        # `=~` operand stays text, and a `$(…)` there still runs.
        for cmd in ("[[ -n x #it's\n]] && echo \"$(P)\"",
                    "[[ (#it's\n-n x) ]] && echo $(P)",
                    "[[ x =~ ( #it's\n) ]] || $(P)",
                    "[[ x =~ \"a\" ]] #it's\n$(P)",
                    "[[ x =~ \"a\" ]];#it's\n$(P)", "[[ x =~ \\a ]];#it's\n$(P)",
                    "[[ x =~ $(true) ]];#it's\n$(P)",
                    '[[ x =~ (a|#$(P)) ]]', '[[ x =~ a(#$(P)) ]]',
                    # Q346: an extglob group is skipped whole, so its `(` is no
                    # depth, and a `[[` that is only an argument opens no test.
                    "[[ x =~ @(a) ]];#it's\n$(P)", "echo [[ =~ x;#it's\n$(P)",
                    "case [[ in [[) echo =~ x;#it's\n;; esac; echo $(P)",
                    'if [[ x =~ (a|#$(P)) ]]; then :; fi',
                    'x && [[ a =~ (#$(P)) ]]'):
            cmd = cmd.replace('P', self.P)
            with self.subTest(cmd=cmd):
                self.assertIn(self.P, bp.command_substitutions(cmd))

    def test_a_heredoc_waits_for_the_end_of_a_nested_substitution(self):
        # Each prints `T` last on bash 5.3.15.
        for inner in ("$(cat <<E\nit's\nE\n)", "<(cat <<E\nit's\nE\n)", '$(a\n)',
                      "${x:-<(cat <<E\nit's }\nE\n)}", '${x:-<(echo })}'):
            body = "cat <<F %s\nit's )\nF\ncat /etc/f" % inner
            with self.subTest(inner=inner):
                self.assertEqual([body], bp.command_substitutions(
                    'echo "$(%s)" T' % body))


class OwnLevelHeredocStripTests(unittest.TestCase):
    """`own_level_only` drops the top level's bodies and copies the rest (Q119).

    A caller re-scanning the raw string for substitution bodies needs the top
    level's heredoc data gone -- an apostrophe in one opens a quoted run that
    swallows the scan -- and needs each substitution's own heredocs left whole,
    terminators included, because that is the text the recursion strips next.
    Stripping every level gives it a body whose `<<WORD` has lost its
    terminator, which is the Q113 trap the recovery exists to avoid.
    """
    def test_a_top_level_body_is_dropped(self):
        self.assertEqual("cat <<EOF\necho after",
                         bp.strip_heredoc_bodies("cat <<EOF\nbody\nEOF\necho after",
                                                 own_level_only=True))

    def test_a_substitutions_own_body_is_copied_through(self):
        cmd = 'echo "$(cat <<X\nb\nX\ncat /outside)"'
        self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd, own_level_only=True))

    def test_the_default_still_strips_every_level(self):
        self.assertEqual('echo "$(cat <<X\ncat /outside)"',
                         bp.strip_heredoc_bodies(
                             'echo "$(cat <<X\nb\nX\ncat /outside)"'))

    def test_an_apostrophe_above_no_longer_hides_the_substitution(self):
        # The row's mechanism at parser level: flat, the `'` in the first body
        # opens a run that swallows the `$(…)` and the scan returns nothing.
        cmd = "cat <<EOF\ndon't\nEOF\necho \"$(cat <<X\nb\nX\ncat /outside)\""
        self.assertEqual(["cat <<X\nb\nX\ncat /outside"],
                         bp.command_substitutions(
                             bp.strip_heredoc_bodies(cmd, own_level_only=True)))
        self.assertEqual([], bp.command_substitutions(cmd))

    def test_a_yielded_body_survives_the_full_strip_the_recursion_runs(self):
        # The property the recovery rests on, and it is about the BODIES rather
        # than the returned string: each still carries its terminator, so the
        # full strip that follows drops the data and leaves the read after it.
        # The returned string itself is not re-strippable -- the top level's own
        # `<<EOF` is disarmed there exactly as the default strip disarms it, and
        # a second pass would swallow the rest (the Q113 trap, one level up).
        cmd = "cat <<EOF\ndon't\nEOF\necho \"$(cat <<X\nb\nX\ncat /outside)\""
        body, = bp.command_substitutions(
            bp.strip_heredoc_bodies(cmd, own_level_only=True))
        self.assertEqual("cat <<X\ncat /outside", bp.strip_heredoc_bodies(body))

    def test_a_backtick_substitution_keeps_its_body_too(self):
        cmd = "echo \"`cat <<X\nb\nX\ncat /outside`\""
        self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd, own_level_only=True))


class CommandHeadTests(unittest.TestCase):
    def test_env_prefix_is_peeled(self):
        self.assertEqual(['cmd', 'arg'], bp.strip_env_prefix(['A=1', 'B=2', 'cmd', 'arg']))

    def test_a_bare_assignment_is_not_a_command(self):
        self.assertEqual([], bp.strip_env_prefix(['A=1']))

    def test_shell_keywords_are_peeled(self):
        self.assertEqual(['cmd'], bp.strip_sh_keywords(['if', 'cmd']))

    def test_an_append_prefix_is_peeled(self):
        # `NAME+=v` assigns in command position exactly as `NAME=v` does; bash
        # 5.3.15 runs `cmd` for both (Q174).
        self.assertEqual(['cmd'], bp.strip_env_prefix(['A+=1', 'cmd']))
        self.assertEqual(['cmd'], bp.strip_env_prefix(['A=1', 'B+=2', 'cmd']))

    def test_a_plus_inside_the_name_is_not_an_assignment(self):
        # `S+P=/x` is `command not found` -- the `+` is only an operator
        # directly before the `=`.
        self.assertEqual(['S+P=/x', 'cmd'],
                         bp.strip_env_prefix(['S+P=/x', 'cmd']))

    def test_a_quoted_keyword_is_not_peeled(self):
        self.assertEqual(['if', 'cmd'], bp.strip_sh_keywords(bp.lex("'if' cmd")))

    def test_a_plain_keyword_is_still_peeled(self):
        self.assertEqual(['cmd'], bp.strip_sh_keywords(bp.lex('if cmd')))

    def test_time_takes_its_own_options(self):
        # bash 5.3.15 runs `cmd` for each of these (Q241).
        for c in ('time -p cmd', 'time -- cmd', 'time -p -- cmd',
                  '! time -p cmd', 'time -p ! cmd', 'time -p time -- cmd',
                  'if time -p cmd'):
            with self.subTest(c=c):
                self.assertEqual(['cmd'], bp.strip_sh_keywords(bp.lex(c)))
        self.assertEqual(['A=1', 'cmd'],
                         bp.strip_sh_keywords(bp.lex('time -p A=1 cmd')))

    def test_time_options_out_of_place_are_the_command(self):
        # Each of these runs a program named `-p` or `--` on bash 5.3.15.
        for c, head in (('time -- -p cmd', '-p'), ('time -p -p cmd', '-p'),
                        ("time '-p' cmd", '-p'), ('time -- -- cmd', '--'),
                        ('time -pp cmd', '-pp')):
            with self.subTest(c=c):
                self.assertEqual(head, bp.strip_sh_keywords(bp.lex(c))[0])
        # Only after `time`: `if -p` names a program too.
        self.assertEqual(['-p', 'cmd'],
                         bp.strip_sh_keywords(bp.lex('if -p cmd')))


class SplitAssignmentTests(unittest.TestCase):
    """The `+` and a subscript sit on the name's side of the `=`, so a name
    recovered from the token has them removed and the form says which was
    there -- except after `env`, which is not the shell (Q174, Q214)."""

    def test_a_plain_assignment(self):
        self.assertEqual(('A', bp.ASSIGN_PLAIN, '1'), bp.split_assignment('A=1'))

    def test_an_append_is_reported_with_the_bare_name(self):
        self.assertEqual(('A', bp.ASSIGN_APPEND, '1'),
                         bp.split_assignment('A+=1'))

    def test_a_subscript_is_reported_with_the_bare_name(self):
        for word in ('A[0]=1', 'A[0]+=1', 'A[a[0]]=1', 'A[]=1'):
            with self.subTest(word=word):
                self.assertEqual(('A', bp.ASSIGN_SUBSCRIPT, '1'),
                                 bp.split_assignment(word))

    def test_an_equals_inside_the_subscript_is_not_the_operator(self):
        # `FOO[a=b]=x cat f` reads f on bash 5.3.15, so the value is `x`.
        self.assertEqual(('A', bp.ASSIGN_SUBSCRIPT, 'x'),
                         bp.split_assignment('A[a=b]=x'))

    def test_env_takes_the_plus_as_part_of_the_name(self):
        # `env 'A+=1' cmd` exports `A+` and leaves `A` alone. Measured:
        # `env 'SP+=/x' printenv 'SP+'` prints `/x`.
        self.assertEqual(('A+', bp.ASSIGN_PLAIN, '1'),
                         bp.split_assignment('A+=1', append_is_operator=False))

    def test_env_takes_the_subscript_as_part_of_the_name(self):
        self.assertEqual(('A[0]', bp.ASSIGN_PLAIN, '1'),
                         bp.split_assignment('A[0]=1', append_is_operator=False))

    def test_env_and_shell_agree_on_a_plain_assignment(self):
        self.assertEqual(bp.split_assignment('A=1'),
                         bp.split_assignment('A=1', append_is_operator=False))

    def test_an_equals_in_the_value_is_kept(self):
        self.assertEqual(('A', bp.ASSIGN_APPEND, 'b=c'),
                         bp.split_assignment('A+=b=c'))

    def test_an_empty_append_value(self):
        self.assertEqual(('A', bp.ASSIGN_APPEND, ''), bp.split_assignment('A+='))


class SubscriptAssignmentTests(unittest.TestCase):
    """`FOO[0]=x cat f` reads f: bash peels a subscripted prefix whether or not
    FOO is an array, and runs the command behind it (Q214).

    Both tables are bash's own answer, taken on 5.3.15 as
    ``env -i /opt/homebrew/bin/bash --norc --noprofile -c '<word> cat f'`` and
    read for whether f's contents printed; 3.2.57 agrees on every row. The
    brackets match by depth, so `FOO[a[0]]=x` is one subscript and the first
    `]` at depth 0 closes: `FOO[a]b]=x` and `FOO[]]=x` are command names.
    An unclosed `[` runs nothing at all: both bashes reject the whole string
    (`unexpected EOF while looking for matching ']'`, rc 2).
    """

    PEELS = ('FOO[0]=x', 'FOO[0]+=x', 'FOO[]=x', 'FOO[a]=x', 'FOO[a[0]]=x',
             'FOO[0]="a b"', 'FOO[1]=x', 'FOO[-1]=x', 'FOO[@]=x', 'FOO[*]=x',
             'FOO[i+1]=x', 'FOO[0]=', 'FOO[[0]]=x', 'FOO[a=b]=x', '_[0]=x',
             'F1[0]=x', 'FOO[0]==', 'FOO[$i]=x', 'FOO[${i}]=x',
             'FOO["0"]=x', "FOO['a']=x")
    RUNS_A_COMMAND = ('FOO[a]b]=x', 'FOO[]]=x',
                      '0FOO[0]=x', "'FOO[0]=x'", '"FOO[0]=x"', r'FOO\[0]=x',
                      "F'O'O[0]=x", 'FOO[0]"=x"', r'FOO[0]\=x', "'FOO'[0]=x",
                      'FOO"[0]"=x',
                      'FOO[0]x=y', 'FOO[0]+x=y', 'FOO[0]', '[0]=x',
                      'FOO[0][1]=x')
    SYNTAX_ERRORS = ('FOO[0=x', 'FOO[a[b]=x')

    def test_a_subscripted_prefix_is_peeled(self):
        for word in self.PEELS:
            with self.subTest(word=word):
                self.assertEqual(['cat', 'f'],
                                 bp.strip_env_prefix(bp.lex(word + ' cat f')))

    def test_a_word_bash_runs_as_a_command_is_not_peeled(self):
        for word in self.RUNS_A_COMMAND:
            with self.subTest(word=word):
                toks = bp.lex(word + ' cat f')
                self.assertEqual(toks, bp.strip_env_prefix(toks))

    def test_an_unclosed_subscript_is_not_peeled(self):
        # bash runs nothing here; reading the word as a command name keeps
        # every later word in view, which errs toward more checking.
        for word in self.SYNTAX_ERRORS:
            with self.subTest(word=word):
                toks = bp.lex(word + ' cat f')
                self.assertEqual(toks, bp.strip_env_prefix(toks))

    def test_a_subscript_is_one_word_whatever_it_holds(self):
        """Each of these peels in bash 5.3.15 (Q217). shlex splits on a space
        or operator first and strips quotes, so the lexer reads the subscript
        from the raw text, closing at the `]` bash closes at: not a quoted or
        escaped one, nor one inside an expansion."""
        for word in ('FOO[a b]=x', 'FOO[a;b]=x', 'FOO[a|b]=x', 'FOO[a<b]=x',
                     'FOO[$(echo 0)]=x', 'FOO[$((1+1))]=x',
                     'FOO[`echo 0`]=x', 'FOO[""]=x', 'FOO["a]b"]=x',
                     r'FOO[a\]b]=x', r'FOO[a\[b]=x', 'FOO[${x:-]}]=x',
                     'FOO[$(echo ])]=x', 'FOO[a\nb]=x', 'FOO[a #b]=x',
                     'FOO[a b]+=x', 'FOO[a b]="c d"'):
            with self.subTest(word=word):
                self.assertEqual(['cat', 'f'],
                                 bp.strip_env_prefix(bp.lex(word + ' cat f')))

    def test_a_subscript_is_read_wherever_an_assignment_can_stand(self):
        # bash 5.3.15 peels the subscript in each of these and runs `cat f`.
        for cmd in ('X=1 FOO[a;b]=x cat f', 'true; FOO[a;b]=x cat f',
                    'true && FOO[a;b]=x cat f', 'if FOO[a;b]=x cat f',
                    '( FOO[a;b]=x cat f', '2>/dev/null FOO[a;b]=x cat f',
                    '>/dev/null FOO[a;b]=x cat f', 'time FOO[a;b]=x cat f',
                    'time -p FOO[a;b]=x cat f', 'time -- FOO[a;b]=x cat f',
                    'time -p -- FOO[a;b]=x cat f',
                    'x=$(true) FOO[a;b]=x cat f', '(true) && FOO[a;b]=x cat f',
                    'case x in x) FOO[a;b]=x cat f',
                    'case x in (x) FOO[a;b]=x cat f',
                    'case x in y) :;; x) FOO[a;b]=x cat f'):
            with self.subTest(cmd=cmd):
                toks = bp.lex(cmd)
                self.assertIn('FOO[a;b]=x', toks)
                self.assertEqual(['cat', 'f'], toks[-2:])

    def test_an_operand_subscript_still_splits(self):
        # Only an assignment keeps its subscript whole: `echo FOO[a;b]=x` runs
        # `b]=x` as a second command, and `FOO[a b] cat f` runs `FOO[a b]`.
        self.assertEqual(['echo', 'FOO[a', ';', 'b]=x'],
                         bp.lex('echo FOO[a;b]=x'))

    def test_a_time_option_out_of_place_is_the_command(self):
        # bash 5.3.15 runs a program named `-p` or `--`, then `b]=x`: `time`
        # takes one unquoted `-p`, then one `--`, and nothing after either.
        for cmd in ('time -- -p FOO[a;b]=x cat f', 'time -p -p FOO[a;b]=x cat f',
                    'time -- -- FOO[a;b]=x cat f', "time '-p' FOO[a;b]=x cat f"):
            with self.subTest(cmd=cmd):
                self.assertEqual(['FOO[a', ';', 'b]=x', 'cat', 'f'],
                                 bp.lex(cmd)[-5:])
        self.assertEqual(['cat', 'f', '>', 'x', 'FOO[a', ';', 'b]=x'],
                         bp.lex('cat f >x FOO[a;b]=x'))
        self.assertEqual(['FOO[a b]', 'cat', 'f'], bp.lex('FOO[a b] cat f'))
        self.assertEqual(['FOO[a b]', ';', 'cat', 'f'], bp.lex('FOO[a b];cat f'))
        # A substitution's `)` puts back the position before its `(`: bash
        # 5.3.15 runs `cat f` in each of these.
        for cmd in ('diff <(true) FOO[a;cat f;]', 'echo $((1)) FOO[a;cat f;]',
                    'echo $(true) FOO[a;cat f;]', 'cat < <(true) FOO[a;cat f;]',
                    'echo $(echo $(true)) FOO[a;cat f;]',
                    'time echo -p FOO[a;cat f;]',
                    'echo $(case x in x) true;; esac) FOO[a;cat f;]',
                    'echo $(case x in x) (true);; esac) FOO[a;cat f;]',
                    'echo $(case x in x|y) :;; z) :;; esac) FOO[a;cat f;]'):
            with self.subTest(cmd=cmd):
                self.assertIn('FOO[a', bp.lex(cmd))

    def test_an_unclosed_subscript_falls_back_to_the_split(self):
        # bash reports a syntax error and runs nothing; splitting reads more.
        self.assertEqual(['FOO[a', 'b'], bp.lex('FOO[a b'))


class AssignmentTests(unittest.TestCase):
    """Bash decides what a word IS before it removes the quotes (Q170, Q139).

    The table is bash's own answer, taken on 5.3.15 with
    ``bash -c "<word>; printf '[%s]' \"$SP\""``: a set variable prints its
    value, an unset one prints ``[]`` and ``SP=/x: No such file or directory``
    -- the word holds a `/`, so bash runs it as a path. Quoting
    anywhere up to and including the ``=`` disarms the assignment; quoting
    after it is ordinary, which is how a break-glass reason with a space in it
    is written.

    `RUNS_A_COMMAND` is Q139's nine spellings, grouped by the mechanism that
    disarms each -- because that row measured the class and warned it is a
    floor, not a census. A fix written as *quoting the name* passes the first
    six and still arms on ``SP\\=/x``, where the escape falls on the ``=``
    itself and so belongs to neither name nor value. The empty pairs are here
    for the same reason: they put no characters in the token, so only an offset
    can see them.
    """

    ASSIGNS = ('SP=/x', 'SP="/x"', "SP='/x'", 'SP=/x"y"', 'SP=$(echo /x)',
               'SP=one"two"')
    RUNS_A_COMMAND = ("'SP=/x'", '"SP=/x"',            # the whole word quoted
                      "S'P'=/x", 'S"P"=/x',            # part of the name
                      "S''P=/x", 'SP""=/x',            # an empty pair
                      'SP"="/x',                       # the `=` itself
                      r'\SP=/x', r'S\P=/x', r'SP\=/x')  # escaped, not quoted

    def test_a_plain_prefix_assigns(self):
        for word in self.ASSIGNS:
            with self.subTest(word=word):
                self.assertTrue(bp.is_assignment(bp.lex(word)[0]))

    def test_a_quoted_name_or_equals_runs_a_command(self):
        for word in self.RUNS_A_COMMAND:
            with self.subTest(word=word):
                self.assertFalse(bp.is_assignment(bp.lex(word)[0]))

    def test_a_word_that_is_no_assignment_at_all_is_never_one(self):
        for word in ('cat', "'cat'", '1A=x', '-A=x'):
            with self.subTest(word=word):
                self.assertFalse(bp.is_assignment(bp.lex(word)[0]))

    def test_a_word_glued_to_a_dollar_paren_keeps_its_record(self):
        """`glue_dollar_paren` appends a `(`, so the word is still what it was
        written as (Q175)."""
        for word, assigns in (("'SP='$(x)", False), ("'SP'=$(x)", False),
                              ('"SP="$(x)', False), (r'\SP=$(x)', False),
                              ('SP=$(x)', True), ("SP='a b'$(x)", True)):
            toks = bp.lex(word)
            glued = bp.glue_dollar_paren(bp.split_operator_runs(toks))[0]
            with self.subTest(word=word):
                self.assertTrue(glued.endswith('$('))
                self.assertEqual(toks[0].quoted_from, glued.quoted_from)
                self.assertEqual(assigns, bp.is_assignment(glued))

    def test_a_plain_str_reads_as_written_plain(self):
        """A hand-built token carries no record, so it keeps the old reading."""
        self.assertTrue(bp.is_assignment('SP=/x'))

    def test_a_quoted_prefix_is_not_peeled_as_env(self):
        toks = bp.lex("'LC_ALL=C' cat /x")
        self.assertEqual(['LC_ALL=C', 'cat', '/x'], bp.strip_env_prefix(toks))

    def test_a_plain_prefix_is_still_peeled_as_env(self):
        toks = bp.lex('LC_ALL=C cat /x')
        self.assertEqual(['cat', '/x'], bp.strip_env_prefix(toks))

    def test_the_offset_is_into_the_stripped_token(self):
        self.assertEqual(2, bp.lex('SP"="/x')[0].quoted_from)
        self.assertIsNone(bp.lex('SP=/x')[0].quoted_from)

    def test_quoted_chars_tells_a_wholly_quoted_word_apart(self):
        """prod-guard reads it to tell `'a$C'` from `'a'$C` (Q269)."""
        for word, count in (("'k $C'", 4), ("'k '$C", 2), ("'a'$C'b'", 2),
                            ("'a''b'", 2), ('"k $C"', 4), ('k$C', 0),
                            ("''", 0)):
            with self.subTest(word=word):
                self.assertEqual(count, bp.lex(word)[0].quoted_chars)
        self.assertEqual(0, bp.QuotedStr('x').quoted_chars)

    def test_quoted_runs_say_where_each_quoted_run_sits(self):
        """prod-guard reads them to split only the unquoted part of a word
        that mixes quoting (Q424)."""
        for word, runs in (
                ('"$A"=$B', ((0, 2, '"'),)),
                ("\"$X\"''", ((0, 2, '"'), (2, 2, "'"))),
                ("a'b c'd\\ e", ((1, 4, "'"), (5, 6, '\\'))),
                ('"f\\"g"', ((0, 1, '"'), (1, 2, '\\'), (2, 3, '"'))),
                ('plain', ())):
            with self.subTest(word=word):
                self.assertEqual(runs, bp.lex(word)[0].quoted_runs)
        self.assertEqual((), bp.QuotedStr('x').quoted_runs)

    def test_the_quote_characters_are_still_recorded(self):
        """prod-guard reads `.quotes` to tell a `-c` body's expander apart."""
        self.assertEqual(frozenset("'"), bp.lex("'a b'")[0].quotes)
        self.assertEqual(frozenset('"'), bp.lex('"a b"')[0].quotes)
        self.assertEqual(frozenset(), bp.lex('ab')[0].quotes)


class ReservedWordTests(unittest.TestCase):
    """The keyword half of Q170: quoting decides this too, and more bluntly.

    An assignment has an ``=`` for the quoting to sit after, so `is_assignment`
    compares offsets. A reserved word has no such split -- quoting ANY part of
    it makes bash look for a program of that name -- so the test is simply
    whether the word carries a quote at all.

    Measured on bash 5.3.15 with ``cd /tmp; <word> cd /etc; pwd``. The plain
    keyword changes directory (``time``, ``!``) or opens a compound command;
    every quoted spelling leaves the shell in ``/tmp``, because the ``cd`` is an
    argument to a program: ``<word>: command not found`` for all but ``'time'``,
    which finds macOS's ``/usr/bin/time`` and runs ``cd`` in a child (3.2.57
    agrees on every row). ``\\if`` is the case a ``.quotes`` check would miss:
    it carries no quote character and is still not the keyword.
    """

    RUNS_A_COMMAND = ("'if'", '"if"', 'i"f"', r'\if',   # if
                      "'then'", "'do'", "'time'",       # more of SH_KEYWORDS
                      "'!'", "'{'")                     # the punctuation ones

    def test_a_plain_keyword_is_reserved(self):
        for word in ('if', 'then', 'do', 'time', '!', '{', '[['):
            with self.subTest(word=word):
                self.assertTrue(bp.is_reserved_word(bp.lex(word)[0]))

    def test_a_quoted_keyword_runs_a_command(self):
        for word in self.RUNS_A_COMMAND:
            with self.subTest(word=word):
                self.assertFalse(bp.is_reserved_word(bp.lex(word)[0]))

    def test_a_word_that_is_no_keyword_at_all_is_never_one(self):
        for word in ('cat', 'iff', 'IF'):
            with self.subTest(word=word):
                self.assertFalse(bp.is_reserved_word(bp.lex(word)[0]))

    def test_a_plain_str_reads_as_written_plain(self):
        """A hand-built token carries no record, so it keeps the old reading."""
        self.assertTrue(bp.is_reserved_word('if'))

    def test_quoting_after_the_first_character_still_disarms(self):
        """Where the assignment rule and this one part company.

        `SP="/x"` assigns because the quote falls past the `=`; there is no
        `=` here, so the same shape (`i"f"`) is just a command name.
        """
        self.assertTrue(bp.is_assignment(bp.lex('SP="/x"')[0]))
        self.assertFalse(bp.is_reserved_word(bp.lex('i"f"')[0]))


class MissingSeparatorTests(unittest.TestCase):
    """Reserved words bash takes with no separator in front (Q470).

    `;` marks each place one is missing. bash 5.3.15 runs every row of
    `MISSING`; 3.2.57 rejects those with a `]]`. In each row of `NONE` the word
    is an operand, a pattern or data, or has its separator.
    """

    MISSING = (
        "for i | do x; done", "select i | do x; done", "for do | do x; done",
        "for i | do for j | do x; done; done", "! for i | do x; done",
        "time -p -- for i | do x; done",
        "a && for i | do x; done", "f() { for i | do x; done; }",
        "function f for i | do x; done", "(for i | do x; done)",
        "case a in b) for i | do x; done;; esac",
        "if [[ a ]] | then x; fi", "while [[ a ]] | do x; done",
        "if a; then [[ b ]] | else x; fi",
        "if a; then b; elif [[ c ]] | then x; fi",
        "if a; then [[ b ]] | elif c; then x; fi",
        "if a; then [[ b ]] | fi; x", "while a; do [[ b ]] | done",
        "{ [[ a ]] | }; x", "case a in b) [[ c ]] | esac; x",
        "if ! [[ a && ( b || c ) ]] | then x; fi",
        "if [[ a == ']]' || b < c ]] | then x; fi",
        "if [[ do == then ]] | then x; fi", "if [[ for == do ]] | then x; fi",
        "if [[ a\n]] | then x; fi",
        "if [[ a ]] | then for i | do x; done; fi",
        "! (a) && for i | do x; done", "f() for i | do x; done",
        "cat <(for i | do x; done) y", "a=($(for i | do x; done) b)",
        "echo $(case a in b) for i | do x; done;; esac); for i | do x; done",
        "case a in (b) for i | do x; done;; c) for i | do x; done;; esac",
        "if [[ a ]] | then b; fi; (case a in b) c;; esac); for i | do x; done",
        "case a in b);; [[) for i | do x; done;; esac",
        "case a in b) c;; for|[[) for i | do x; done;; esac",
        "case a in b) c;& (@(a|[[))) for i | do x; done;; esac",
        "case in in $(case case in b) c;; esac)) for i | do x; done;; esac",
        "case a in b) c\n;;\n\nesac; for i | do x; done",
        "case a in b) case c in d) e;; esac;; [[) for i | do x; done;; esac",
    )
    NONE = (
        "for i in a b do; do x; done", "for do in a; do x; done",
        "for i; do x; done", "for i\ndo x; done", "for i in do; do x; done",
        "if [[ a ]]; then x; fi", "if ((1)) then x; fi", "if (a) then x; fi",
        "if { a; } then x; fi", "echo ]] then x", "[ a ]] then x",
        "echo [[ a ]] then x", "echo for i do x", "x=1 for i do x",
        "a 'for' i do x", "for i 'do' x", "'for' i do x", "for i \\do x",
        "'[[' a ]] then x", "[[ a ']]' then x ]]", "[[ a ]] 'then' x",
        "[[ $x == do ]]", "[[ a ]] && then", "echo '[[ a ]] then' \"for i do\"",
        "case for in do) x;; esac", "case a in ]]) x;; esac", "[[ a then x",
        "case a in b) c;; for) do x;; esac", "case a in b) c;; [[) ]] then x",
        "cat > for i do", "time x -p for i do", "-p for i do",
        # The `)` ends part of a word, so what follows is an operand.
        "cat <(a) for i do x", "tee >(a) [[ a ]] then x",
        "echo $(a) for i do x", "echo $(a; b) for i do x",
        "echo $((1)) [[ a ]] then x", "echo $(case a in b) c;; esac) for i do x",
        "echo $(case a in esac) for i do x",
        "a=(b) for i do x", "a=(for i do x)", "a=(\nfor i do x\n)",
        "a=($(b) for i do x)", "ls !(a) for i do x", "ls @(for) for i do x",
    )

    def _mark(self, command):
        tokens = bp.split_operator_runs(bp.lex(command))
        found = bp.missing_separators(tokens)
        out = bp.separate_keywords(tokens)
        for n, i in enumerate(found):
            self.assertEqual(';', out[i + n])
        self.assertEqual(len(tokens) + len(found), len(out))
        return ' '.join(('| ' if i in found else '') + t
                        for i, t in enumerate(tokens))

    def test_each_missing_separator_is_found(self):
        for row in self.MISSING:
            with self.subTest(row=row):
                want = ' '.join(bp.split_operator_runs(bp.lex(
                    row.replace(' | ', " '|' "))))
                self.assertEqual(want, self._mark(row.replace(' | ', ' ')))

    def test_nothing_else_is_split(self):
        for row in self.NONE:
            with self.subTest(row=row):
                self.assertNotIn('|', self._mark(row))

    def test_the_time_is_linear(self):
        tokens = bp.lex('if [[ a ]] then for i do x; done; fi; ' * 20000)
        self.assertEqual(40000, len(bp.missing_separators(
            bp.split_operator_runs(tokens))))


class CoprocTests(unittest.TestCase):
    """`coproc [NAME] X` runs X as `{ X & }` does (Q553).

    Each left side was run under bash 5.3.15 to see which command it starts and
    what a `cd` in it leaves behind. 3.2.57 has no `coproc`.
    """

    REWRITTEN = (
        ("coproc a b; c", "{ a b & } ; c"),
        ("coproc a | b", "{ a & } | b"),
        ("coproc a |& b && c", "{ a & } |& b && c"),
        ("coproc a & b", "{ a & } & b"),
        ("coproc a\nb", "{ a & } \n b"),
        # A name counts only ahead of a compound command.
        ("coproc N a", "{ N a & }"),
        ("coproc N { a; b; } > f; c", "{ { a ; b ; } > f & } ; c"),
        ("coproc 'N' { a; }", "{ { a ; } & }"),
        ("coproc $N { a; }", "{ { a ; } & }"),
        ("coproc N(a; b) | c", "{ ( a ; b ) & } | c"),
        ("coproc { a; }; b", "{ { a ; } & } ; b"),
        ("coproc N ((1 + 2)) || a", "{ ( ( 1 + 2 ) ) & } || a"),
        ("coproc N [[ a && b ]] && c", "{ [[ a && b ]] & } && c"),
        ("coproc N for i do a; done; b", "{ for i ; do a ; done & } ; b"),
        ("coproc for i do a; done", "{ for i ; do a ; done & }"),
        ("coproc while a; do for i in b; do c; done; done; d",
         "{ while a ; do for i in b ; do c ; done ; done & } ; d"),
        ("coproc N if a; then b; else c; fi; d",
         "{ if a ; then b ; else c ; fi & } ; d"),
        ("coproc case a in (b) c;; if) d;; e) coproc f;; esac; g",
         "{ case a in ( b ) c ; ; if ) d ; ; e ) { f & } ; ; esac & } ; g"),
        ("coproc case a in esac; b", "{ case a in esac & } ; b"),
        # bash needs no separator between a compound's end and these.
        ("if coproc { a; } then b; fi", "if { { a ; } & } then b ; fi"),
        ("if a; then coproc N (b) else c; fi",
         "if a ; then { ( b ) & } else c ; fi"),
        ("if a; then b; elif coproc if c; then d; fi then e; fi",
         "if a ; then b ; elif { if c ; then d ; fi & } then e ; fi"),
        ("while coproc ((1)) do a; done", "while { ( ( 1 ) ) & } do a ; done"),
        ("coproc N until a; do b; done", "{ until a ; do b ; done & }"),
        # Where it can stand, and what it can hold.
        ("case a in (b) coproc c;; d) coproc e; esac; f",
         "case a in ( b ) { c & } ; ; d ) { e & } ; esac ; f"),
        ("if coproc a; then b; fi", "if { a & } ; then b ; fi"),
        ("if [[ a ]] then coproc b; fi", "if [[ a ]] ; then { b & } ; fi"),
        ("! coproc a; time coproc b", "! { a & } ; time { b & }"),
        ("( coproc a )", "( { a & } )"),
        ("{ coproc ( a ) }; b", "{ { ( a ) & } } ; b"),
        ("coproc N { coproc { a; }; b; }; c",
         "{ { { { a ; } & } ; b ; } & } ; c"),
        ("coproc X=1 a <(b; c) d; e", "{ X=1 a < ( b ; c ) d & } ; e"),
        ("coproc 2>f a; b", "{ 2 > f a & } ; b"),
        ("coproc X=(1 2) a; b", "{ X= ( 1 2 ) a & } ; b"),
        ("coproc $(a; b) c; d", "{ $ ( a ; b ) c & } ; d"),
        ("coproc {", "{ { & }"),
    )
    ALONE = ("echo coproc a; b", "'coproc' a; b", "\\coproc a", "x=1 coproc a",
             ">f coproc a", "coproc", "coproc; a", "for coproc in a; do b; done",
             "case a in coproc) b;; esac", "[[ coproc == a ]]",
             "echo 'coproc a'; b")

    def _rewrite(self, command):
        return bp.separate_keywords(bp.split_operator_runs(bp.lex(command)))

    def test_each_becomes_a_background_subshell(self):
        for command, want in self.REWRITTEN:
            with self.subTest(command=command):
                self.assertEqual(want.split(' '), self._rewrite(command))

    def test_a_run_that_holds_a_redirect_stays_whole(self):
        self.assertEqual(
            ['{', 'a', '<(', 'b', ')', '<>', 'c', '&', '}', ';', 'd', '>(', 'e',
             ')'],
            bp.separate_keywords(bp.lex("coproc a <(b) <> c; d >(e)")))

    def test_any_other_word_is_left_alone(self):
        for command in self.ALONE:
            with self.subTest(command=command):
                tokens = bp.split_operator_runs(bp.lex(command))
                self.assertEqual(tokens, bp.separate_keywords(tokens))

    def test_the_time_is_linear(self):
        for part, count in (("coproc N { a; }; ", 20000), ("coproc { ", 20000),
                            ("coproc a; if ", 20000), ("done; coproc a; ", 20000)):
            with self.subTest(part=part):
                tokens = bp.split_operator_runs(bp.lex(part)) * count
                self.assertEqual(
                    count, bp.separate_keywords(tokens).count('&'))


class StricterReadingTests(unittest.TestCase):
    """A guard judges the whole of a text it cut as well (Q520)."""

    CUT = "m 1\nm 'a"

    def read(self, part, whole, cmd=CUT, event="PreToolUse"):
        calls = []

        def main():
            text = bp.readable_lines(json.load(sys.stdin)["command"])
            calls.append(text)
            verdict = whole if text == cmd else part
            if verdict == "raise":
                raise ValueError
            if verdict:
                print(json.dumps({"hookSpecificOutput": {
                    "permissionDecision": verdict}}))
        given = json.dumps({"hook_event_name": event, "command": cmd})
        with mock.patch("sys.stdin", io.StringIO(given)), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            bp.stricter_reading(main)
        found = out.getvalue()
        return found and json.loads(found)["hookSpecificOutput"][
            "permissionDecision"], calls

    def test_the_stricter_verdict_is_printed_once(self):
        for part, whole, want in (
                ("", "deny", "deny"), ("", "ask", "ask"), ("ask", "deny", "deny"),
                ("deny", "ask", "deny"), ("ask", "", "ask"), ("", "allow", ""),
                ("ask", "allow", "ask"), ("", "", ""), ("ask", "raise", "ask")):
            with self.subTest(part=part, whole=whole):
                self.assertEqual((want, ["m 1", self.CUT]), self.read(part, whole))

    def test_one_reading_is_enough(self):
        self.assertEqual(("allow", ["m 1"]), self.read("", "allow", "m 1"))
        self.assertEqual(("", ["m 1"]), self.read("", "deny", event="PostToolUse"))

    def test_every_guard_starts_through_it(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        scripts = glob.glob(os.path.join(root, "plugins/*/scripts/bash-*-guard.py")) \
            + [os.path.join(root, "plugins/branch-guard/hooks/branch-guard.py")]
        self.assertEqual(5, len(scripts))
        for script in scripts:
            with self.subTest(script=os.path.basename(script)), \
                    mock.patch.object(sys, "path", list(sys.path)), \
                    mock.patch.dict(sys.modules, {"bouncer_parse": bp}), \
                    mock.patch.object(bp, "stricter_reading") as start:
                runpy.run_path(script, run_name="__main__")
                self.assertEqual("main", start.call_args[0][0].__name__)

    def test_the_next_call_cuts_again(self):
        self.read("", "deny")
        self.assertEqual("m 1", bp.readable_lines(self.CUT))

    def test_input_that_is_not_text_says_nothing(self):
        stdin = io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8")
        with mock.patch("sys.stdin", stdin):
            self.assertIsNone(bp.stricter_reading(self.fail))


class ReadableLinesTests(unittest.TestCase):
    """Which lines bash runs ahead of a quote that never closes (Q520). Each
    row was run in bash 5.3.15 with a stand-in for the numbered command."""

    def test_the_lines_bash_runs(self):
        for before, after in (
                ("m 1", ""), ("m 1\nm 2", ""), ("{\nm 1\n}", ""),
                ("m 1 'a\nb'", ""), ("m 1 <<E\nit's\nE", ""),
                ("m 1 <<'E'\nit's\nE\nm 2", ""),
                ("m 1 <<E\n" + "it's\n" * 40 + "E\n\n# it's\n", ""), ("# it's\nm 1", ""),
                ("if true; then\nm 1\nfi", ""), ("m 1 &", ""),
                ("case a in\na) m 1\n;;\n(b) m 2;; esac", ""),
                ("f() {\nm 1\n}", ""), ("[[ a ]] && {\nm 1\n}", ""),
                ("m 1", "m 2; "), ("m 1", "m 2 &&\n"), ("m 1", "m 2 |\n\n"),
                ("m 1", "m 2 \\\n"), ("m 1", "{ m 2\n"), ("m 1", "(m 2\n"),
                ("m 1", "if true; then\nm 2\n"),
                ("m 1", "for i in a; do\nm 2\n"),
                ("m 1", "case a in a) m 2\n"), ("m 1", "f() {\nm 2\n"),
                ("m 1", "case a in (a) m 2\n"), ("m 1", "[[ a &&\n"),
                ("m 1", "x=(a\n"), ("m 1", "echo $(m 2\n"),
                ("m 1", "((1 +\n"), ("m 1", "{ (m 2)\n")):
            for tail in ('echo "', "echo '", "echo $'", 'echo "a\nm 3\nm 4'):
                with self.subTest(before=before, after=after, tail=tail):
                    self.assertEqual(
                        before, bp.readable_lines(
                            "%s\n%s%s" % (before, after, tail)))

    def test_a_list_held_in_arithmetic_has_its_own_heredocs_and_comments(self):
        odd = ("$(m <<E\nit's\nE\n)", "$(m # it's\n)", '"$(m <<E\n\"\nE\n)"',
               "${x:-$(m <<E\nit's\nE\n)}", '"$((m "it\'s"))"',
               '${x:-"${x:-"it\'s"}"}', "$((1 << $(m <<E\nit's\nE\n)))")
        for held in ("(( %s ))", "n=$((1<<%s))", "a[1<<%s]=2", "((%s, 1 <(2)))",
                     "for ((i=%s;i<1;i++)); do m; done", 'm "$((%s))"',
                     "m ${a:$((%s))}", "n=$((2*(%s)))", "m $[1<<%s]",
                     'm "$[%s]"'):
            for text in odd:
                cmd = held % text + "\nm <<E\nit's\nE\nm 2"
                with self.subTest(cmd=cmd):
                    self.assertIs(cmd, bp.readable_lines(cmd))
                    self.assertEqual(["m", "2"], bp.readable_tokens(cmd)[-2:])
        self.assertEqual("(( 1<<E ))\nE\nm", bp.strip_heredoc_bodies("(( 1<<E ))\nE\nm"))
        for cmd in ("a[1<<2]=3\nm", "m $[1<<2]\nm", 'm "$[1<<2]"\nm',
                    "a=([1<<2]=3)\nm", "a[1<<2]+=3\nm"):
            self.assertEqual(cmd, bp.strip_heredoc_bodies(cmd))

    def test_deep_arithmetic_is_read_in_time(self):
        for opener in ("$((", '"$((', "(( $(m "):
            start = time.process_time()
            bp.strip_heredoc_bodies("m <<E\nE\nn=" + opener * 3000)
            bp.strip_heredoc_bodies(
                "m <<E\nE\nn=" + "$((" * 3000 + "1" + "))" * 3000)
            self.assertLess(time.process_time() - start, 5, opener)

    def test_nothing_ran(self):
        for cmd in ('m 1\n', 'echo "\nm 1', "{ m 1\necho '", '\necho "',
                    'm 1 |\necho "'):
            want = cmd if cmd == 'm 1\n' else ''
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bp.readable_lines(cmd))

    def test_a_quote_nested_in_a_substitution(self):
        # Its `'` once paired with the next one, and hid what stood between.
        for word in ('"$(echo "it\'s")"', '"${x:-"it\'s"}"', '"`echo "it\'s"`"',
                     '"a $(echo "$(echo "it\'s")") b"'):
            for last in ("echo 'a'", "echo " + word, "echo \\'"):
                cmd = "m 1 %s\nm 2\n%s" % (word, last)
                with self.subTest(cmd=cmd):
                    self.assertIs(cmd, bp.readable_lines(cmd))
                    self.assertIn(["\n", "m", "2", "\n"],
                                  [bp.lex(cmd)[i:i + 4] for i in range(9)])
            for tail in ("echo 'a", 'echo "'):
                with self.subTest(word=word, tail=tail):
                    self.assertEqual("m 1 %s\nm 2" % word, bp.readable_lines(
                        "m 1 %s\nm 2\n%s" % (word, tail)))
        # The part and the whole are cut by one reading of this pair.
        part = "m 1 \"${x:-don't}\" && m 2 \"${x:-it's}\"\n" \
               "m 3 \"$(echo \"a'b'c\")$(true)\""
        self.assertEqual(part, bp.readable_lines(part + '\nm "a'))

    def test_its_tokens(self):
        self.assertEqual(["m", "1", ";", "m", "\n", ";", "a\nb"],
                         bp.readable_tokens("m 1\nm '\n'; 'a\nb'"))
        self.assertIsNone(bp.readable_tokens("m 1\nm 'a"))

    def test_substitutions_that_never_close_are_scanned_once(self):
        for opener in ("$( ", "${x ", "$(case a in a) ", "$(cat <<E\nx\n"):
            with self.subTest(opener=opener), mock.patch.object(
                    bp, "_dq_expansion_end",
                    wraps=bp._dq_expansion_end) as scans:
                bp.requote('echo "' + opener * 50 + '"')
                self.assertEqual(1, scans.call_count)

    def test_a_command_that_can_be_read_is_left_alone(self):
        for cmd in ('m 1\necho "a\nb"', "cat <<E\nit's\nE\nm 1",
                    "m 1\n# it's", 'm 1; echo "', "m 1\n{ m 2"):
            with self.subTest(cmd=cmd):
                self.assertIs(cmd, bp.readable_lines(cmd))

    def test_a_search_out_of_time_reads_more_not_less(self):
        bp._readable_lines.cache_clear()
        self.addCleanup(bp._readable_lines.cache_clear)
        with mock.patch.object(bp, "_CUT_SECONDS", -1):
            self.assertEqual('m 1\n{\nm 2 "a"', bp.readable_lines(
                'm 1\n{\nm 2 "a'))

    def test_a_long_command(self):
        # Each pass reads the whole text, so their number is what it costs.
        line = "echo 'x y'\n"
        for head, tail, most in ((line * 3000, "", 5),
                                 (line * 1500, "{\n" + line * 1500, 20)):
            with mock.patch.object(bp, "_CUT_SECONDS", 600), \
                    mock.patch.object(bp, "_tokens_read",
                                      wraps=bp._tokens_read) as passes:
                self.assertEqual(head[:-1], bp.readable_lines(
                    head + tail + 'echo "'))
            self.assertLessEqual(passes.call_count, most)

    def test_the_note(self):
        note = bp.note_open_quote
        self.assertEqual("no.", note("no.", "m 1\nm 2"))
        self.assertIn("quote that never closes", note("no.", 'm 1\necho "'))


class OperatorTests(unittest.TestCase):
    """The operator half of the same quoting rule.

    A word made entirely of punctuation chars has the TEXT of an operator and
    is not one: `cat ';' f` passes `;` to `cat`. Reading it as a separator
    cuts the command there, so `cat` keeps no operands and `f` is read as a
    command name -- for workspace-guard a positive ALLOW rather than a missed
    prompt, since no guarded reader is left holding a path.

    Measured on bash 5.3.15 in a directory holding only `ok.txt`:
    ``cat ';' ok.txt`` prints ``cat: ;: No such file or directory`` then
    ``hello``, rc=1. So no file named `;` has to exist -- `cat` reports the
    missing operand and reads the rest.
    """

    def test_a_plain_operator_is_one(self):
        for op in (';', '|', '&&', '\n', '(', ')'):
            with self.subTest(op=op):
                self.assertTrue(bp.is_operator(bp.lex('a %s b' % op)[1],
                                               bp.SEPARATORS))

    def test_a_quoted_operator_is_a_word(self):
        for word in ("';'", '";"', r'\;', "'&&'", "'|'", "')'"):
            with self.subTest(word=word):
                self.assertFalse(bp.is_operator(bp.lex('cat %s f' % word)[1],
                                                bp.SEPARATORS))

    def test_a_quoted_redirect_is_a_word(self):
        self.assertFalse(bp.is_operator(bp.lex("cat '>' f")[1], bp.REDIR))
        self.assertTrue(bp.is_operator(bp.lex('cat > f')[1], bp.REDIR))

    def test_a_word_outside_the_vocab_is_never_an_operator(self):
        self.assertFalse(bp.is_operator(bp.lex('cat f')[1], bp.SEPARATORS))

    def test_a_plain_str_reads_as_written_plain(self):
        """A hand-built token carries no record, so it keeps the old reading."""
        self.assertTrue(bp.is_operator(';', bp.SEPARATORS))

    def test_a_quoted_operator_run_is_not_decomposed(self):
        """`split_operator_runs` asks the same question before splitting."""
        self.assertEqual([';', ';'], bp.split_operator_runs(bp.lex('a ;; b')[1:2]))
        self.assertEqual([';;'],
                         [str(t) for t in
                          bp.split_operator_runs(bp.lex("cat ';;' f")[1:2])])


class DiscardedWritesTests(unittest.TestCase):
    """Q204. Narrow on purpose: every miss leaves a reason as it was, and every
    phantom write is a false sentence in it."""

    def test_the_writes_it_names(self):
        for cmd, want in (
                ('echo hi > out.txt', ['`> out.txt`']),
                ('echo hi >> out.txt', ['`>> out.txt`']),
                ('echo hi &> out.txt', ['`&> out.txt`']),
                ('echo hi >& out.txt', ['`>& out.txt`']),
                ('echo hi 2>err.log', ['`2> err.log`']),
                ("cat > t.py <<'EOF'\nx\nEOF\nmake check | tail",
                 ['`> t.py`']),
                ("python3 <<'EOF'\nopen('f', 'w')\nEOF\n",
                 ['the heredoc script fed to `python3`']),
                ('make check | tee log.txt', ['`tee log.txt`']),
                ("sed -i '' s/a/b/ f.go", ['`sed -i`']),
                ('sed --in-place s/a/b/ f.go', ['`sed -i`']),
                ('cp a b && make', ['`cp` to `b`']),
                ('mv -t dir a b', ['`mv`']),
                ('FOO=1 tee x < in', ['`tee x`']),
                # A spaced digit is an argument, so stdout is what is redirected.
                ('echo 2 > f', ['`> f`']),
                ('head -n 5 >out', ['`> out`']),
                ("echo '2'>f", ['`> f`']),
                ('cp a b 3 > log', ['`> log`', '`cp` to `3`']),
                ('tee x 2>/dev/null', ['`tee x`']),
                ('cp a b 2&>log', ['`&> log`', '`cp` to `2`']),
                ('cp a b 2&>>log', ['`&>> log`', '`cp` to `2`']),
                ('echo $(( 1 > 0 )) > r.txt', ['`> r.txt`'])):
            with self.subTest(cmd=cmd):
                self.assertEqual(want, bp.discarded_writes(cmd))

    def test_what_writes_nothing_is_not_named(self):
        for cmd in ('make check | tail',
                    'make check 2>&1 | tail',
                    'make check >/dev/null 2>&1',
                    'echo hi >&2',
                    'make | tee -a /dev/stderr',
                    'cat <<EOF | python3\nx\nEOF\n',  # the heredoc feeds cat
                    "sed -n 's/a/b/p' f.go",
                    'cp -r src',
                    '[[ a > b ]] && make',
                    '(( x > 3 )) && echo y',
                    'diff <(sort a) <(sort b)',
                    "echo 'a > b'",
                    'git status',
                    "echo 'unbalanced"):
            with self.subTest(cmd=cmd):
                self.assertEqual([], bp.discarded_writes(cmd))

    def test_a_digit_the_lexer_could_not_place_names_nothing(self):
        # A shlex without the lookahead `glued` reads leaves it None, and
        # `2>/dev/null` would otherwise make `2` cp's destination.
        tokens = bp.lex('cp a b 2>/dev/null')
        tokens[3].glued = None
        self.assertEqual([], bp._segment_writes(tokens))

    def test_the_note_leaves_a_reason_with_no_write_alone(self):
        self.assertEqual('R.', bp.note_discarded_writes('R.', 'make | tail'))

    def test_the_note_is_appended_after_the_reason(self):
        self.assertEqual(
            'R. Nothing in this call ran, so these did not happen either: '
            '`> a`. Any file they would have written is unchanged.',
            bp.note_discarded_writes('R.', 'echo x > a; make | tail'))

    def test_the_note_caps_its_list(self):
        cmd = '; '.join('echo x > f%d' % k for k in range(7))
        self.assertIn('`> f4`, and 2 more.',
                      bp.note_discarded_writes('R.', cmd))

    def test_a_failure_costs_the_note_and_never_the_reason(self):
        self.assertEqual('R.', bp.note_discarded_writes('R.', None))


class AnsiCQuoteTests(unittest.TestCase):
    """`$'\\''` is one apostrophe to bash (Q225).

    Read as a closed single quote followed by an opening one, it inverted the
    quote state for everything after it. Driven under
    `env -i /opt/homebrew/bin/bash --norc --noprofile -c` (5.3.15): each
    command below runs the one written after the `$'...'`.
    """
    def test_substitutions_after_one_are_found(self):
        for cmd, body in (("echo $'\\'' \"$(id)\"", 'id'),
                          ("echo $'\\'' $(id)", 'id'),
                          ("echo $'it\\'s' `id`", 'id'),
                          ("echo \"$(echo $'\\'' ; id)\"", "echo $'\\'' ; id")):
            with self.subTest(cmd=cmd):
                self.assertEqual([body], bp.command_substitutions(cmd))

    def test_its_inside_is_literal(self):
        # Nothing substitutes inside `$'...'`, and inside double quotes `$'`
        # is two characters of text.
        self.assertEqual([], bp.command_substitutions("echo $'$(id)'"))
        self.assertEqual([], bp.command_substitutions("echo $'\\'' '$(id)'"))
        self.assertEqual(['id'], bp.command_substitutions("echo \"it's $'\" $(id)"))

    def test_a_hash_inside_one_is_text(self):
        cmd = "echo $'\\' #' ; id"
        self.assertEqual(cmd, bp.strip_comments(cmd))

    def test_one_in_a_subscript_closes_where_bash_closes_it(self):
        # bash runs `id` after `FOO[$'\']=x #'];id`: the subscript holds
        # `']=x #`. Closed at the escaped quote, the `]=` after it read as an
        # assignment and the `#` as a comment hiding `id`. Inside double
        # quotes `$'` is text, so `FOO["$'"]` closes at its first `]`.
        cmd = "FOO[$'\\']=x #'];id"
        self.assertEqual(cmd, bp.strip_comments(cmd))
        for word, end in (("FOO[$'a\\'];b']=x", 14), ("FOO[$'\\']=x #']", 15),
                          ("FOO[\"$'\"]=x", 9)):
            with self.subTest(word=word):
                self.assertEqual(end, bp._subscript_end(word, 3))

    def test_a_heredoc_after_one_is_found(self):
        self.assertEqual("cat <<EOF ; echo $'\\''\nid",
                         bp.strip_heredoc_bodies("cat <<EOF ; echo $'\\''\nx\nEOF\nid"))

    def test_one_as_a_heredoc_delimiter_ends_where_bash_ends_it(self):
        # bash ends `<<$'E\x4fF'` at an `EOF` line, prints `$(echo SUB)`
        # unexpanded, and runs the line after. Read as `$` and a quoted word,
        # the body ran to the end of the input and swallowed that line.
        for word in ("$'EOF'", "$'E\\x4fF'"):
            with self.subTest(word=word):
                exp = []
                self.assertEqual(
                    'cat <<%s\nid' % word,
                    bp.strip_heredoc_bodies(
                        'cat <<%s\n$(echo SUB)\nEOF\nid' % word, exp))
                self.assertEqual([], exp)

    def test_the_lexer_reads_the_word_bash_does(self):
        self.assertEqual(['echo', "'", ';', 'id'], bp.lex("echo $'\\'' ; id"))
        self.assertEqual(["x=a'b", 'id'], bp.lex("x=$'a\\'b' id"))
        self.assertEqual(['kubectl', 'get'], bp.lex("$'\\x6bubectl' get"))
        self.assertEqual(['echo', "$'", ';', 'id'], bp.lex('echo "$\'" ; id'))
        # Quoting, so not an assignment: bash looks for a program `SP=x`.
        self.assertFalse(bp.is_assignment(bp.lex("$'SP=x'")[0]))

    def test_escapes_decode_as_bash_decodes_them(self):
        # printf '<%s>' on each of these under bash 5.3.15, read through od -c.
        for body, word in ((r"a\x41\101\u00e9\q", 'aAA\u00e9\\q'),
                           (r'\x', '\\x'), (r"\'", "'"), (r'x\0yz', 'x'),
                           (r'\cA', '\x01'), (r'\e', '\x1b'), (r'\"\?', '"?'),
                           (r'\ud7ff\ue000', '\ud7ff\ue000'),
                           (r'\x{2e}\x{0002E}/a', '../a'), (r'\x{141}b', 'Ab'),
                           (r'\x{4gb', '\x04gb'), (r'a\x{}b', 'a'),
                           (r'a\x{0}b', 'a'), (r'a\400b', 'a'),
                           (r'\501', 'A'), (r'a\c@b', 'a'), (r'a\c`b', 'a'),
                           (r'\c7\c?\c{', '\x17\x7f\x1b'),
                           (r'\c\\b', '\x1cb'), (r'\c\b', '\x1cb')):
            with self.subTest(body=body):
                self.assertEqual(word, bp._ansi_c_decode(body))

    def test_what_no_character_stands_for(self):
        for body in (r'a\ud800b', r'a\uDFFFb', r'a\U0000d800b', 'a\\c\u00dfb',
                     'a\\c\u00e9b'):
            with self.subTest(body=body):
                self.assertEqual('a\ufffdb', bp._ansi_c_decode(body))


class VendoringTests(unittest.TestCase):
    """The copies under each plugin are what actually ship."""

    def test_every_plugin_carries_an_identical_copy(self):
        with open(LIB) as f:
            canonical = f.read()
        plugins = os.path.join(ROOT, 'plugins')
        names = sorted(d for d in os.listdir(plugins)
                       if os.path.isdir(os.path.join(plugins, d)))
        self.assertTrue(names, 'no plugins found')
        for name in names:
            copy = os.path.join(plugins, name, 'lib', 'bouncer_parse.py')
            self.assertTrue(os.path.isfile(copy), 'missing vendored copy: %s' % name)
            with open(copy) as f:
                body = f.read()
            self.assertIn(canonical, body,
                          '%s has a stale copy; run scripts/sync-lib.py' % name)



class ReadmeTests(unittest.TestCase):
    """The root README's table names a version per plugin, which goes stale
    silently: nothing installs from it, so nobody finds out by being wrong."""

    def test_version_table_matches_the_manifest(self):
        import json
        import re
        with open(os.path.join(ROOT, '.claude-plugin', 'marketplace.json')) as f:
            entries = {p['name']: p['version'] for p in json.load(f)['plugins']}
        with open(os.path.join(ROOT, 'README.md')) as f:
            readme = f.read()
        # The leading cell is the plugin's icon, so the name cell is optionally
        # preceded by one. assertEqual below is what keeps this honest: a regex
        # that stops matching finds fewer than five rows and fails.
        rows = dict(re.findall(
            r'^\|(?:[^|]*\|)? \[([a-z-]+)\]\(plugins/[a-z-]+\) \| ([0-9][^ |]*) \|',
            readme, re.M))
        self.assertEqual(entries, rows,
                         'README version table and marketplace.json disagree')

if __name__ == '__main__':
    unittest.main()
