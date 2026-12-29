"""Tests for lib/bouncer_crash.py, what a guard says when it fails."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                '..', 'lib'))
from bouncer_crash import leading_override, unread_reason  # noqa: E402


class LeadingOverrideTests(unittest.TestCase):
    def test_a_value_at_the_start_counts(self):
        for text in ("X_OVERRIDE=why cmd", "  X_OVERRIDE=why cmd",
                     "\nX_OVERRIDE=why\ncmd", 'X_OVERRIDE="a b" cmd',
                     "X_OVERRIDE=why; for i in 1; do cmd; done",
                     "Y_OVERRIDE=why cmd"):
            with self.subTest(text=text):
                self.assertTrue(leading_override(
                    text, "X_OVERRIDE", "Y_OVERRIDE"))

    def test_nothing_else_does(self):
        for text in ("cmd", "", "X_OVERRIDE", "X_OVERRIDE= cmd",
                     "X_OVERRIDE=", "X_OVERRIDE=; cmd", 'X_OVERRIDE="" cmd',
                     "X_OVERRIDE='' cmd", "X_OVERRIDE[0]=a cmd",
                     '"X_OVERRIDE=a" cmd', "AX_OVERRIDE=a cmd",
                     "XxOVERRIDE=a cmd", "# X_OVERRIDE=a\ncmd",
                     "echo X_OVERRIDE=a", "cmd; X_OVERRIDE=a cmd",
                     "git commit -m 'X_OVERRIDE=a'", "Z_OVERRIDE=a cmd"):
            with self.subTest(text=text):
                self.assertFalse(leading_override(text, "X_OVERRIDE"))


class UnreadReasonTests(unittest.TestCase):
    def reason(self, *args, **kwargs):
        try:
            raise IndexError("a secret")
        except IndexError as error:
            return unread_reason("x-guard", "which matters", error,
                                 *args, **kwargs)

    def test_a_deny_gives_the_rewrite_before_the_override(self):
        reason = self.reason("X_OVERRIDE")
        self.assertRegex(
            reason, r"^x-guard: could not read this command, which matters "
            r"\(IndexError at test_bouncer_crash\.py:\d+\)\. Run its parts as "
            r"separate commands.*`X_OVERRIDE=<reason>;` for a confirmation "
            r"prompt\.$")
        self.assertNotIn("secret", reason)

    def test_no_override_is_named_where_nobody_can_answer(self):
        self.assertNotIn("OVERRIDE", self.reason())

    def test_a_prompt_says_what_approving_does(self):
        reason = self.reason("X_OVERRIDE", asked=True)
        self.assertRegex(reason, r"^x-guard: ")
        self.assertTrue(reason.endswith("approving runs it unjudged."))

    def test_an_error_that_was_never_raised(self):
        self.assertIn("(ValueError)", unread_reason("x-guard", "a",
                                                    ValueError()))


if __name__ == "__main__":
    unittest.main()
