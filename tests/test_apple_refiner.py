"""engine.apple_refiner: the fidelity guard and the never-raise fallbacks.
The model itself is not called here (that needs Apple Intelligence)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import apple_refiner as ar  # noqa: E402


class FidelityGuard(unittest.TestCase):
    said = ('so um for the launch next week we need to finalize the pricing page '
            'and the onboarding emails need a review by Priya')

    def test_structured_output_that_keeps_everything_passes(self):
        out = ('Launch next week:\n- We need to finalize the pricing page.\n'
               '- The onboarding emails need a review by Priya.')
        self.assertFalse(ar._looks_wrong(out, self.said, 'structured'))

    def test_an_answer_is_rejected(self):
        self.assertTrue(ar._looks_wrong('- Paris', 'what is the capital of France', 'structured'))

    def test_a_summary_that_drops_content_is_rejected(self):
        self.assertTrue(ar._looks_wrong('- Finalize pricing.', self.said, 'structured'))

    def test_a_refusal_is_rejected(self):
        self.assertTrue(ar._looks_wrong("I'm sorry, I can't help with that.", self.said, 'clean'))

    def test_preamble_and_fences_are_stripped(self):
        self.assertEqual(ar._clean_output("Here is the edited text:\n- a b c", 'a b c'), '- a b c')
        self.assertEqual(ar._clean_output('```markdown\n- a\n```', 'a'), '- a')


class Fallbacks(unittest.TestCase):
    def test_short_or_empty_text_is_untouched(self):
        self.assertEqual(ar.refine('', 'structured'), '')
        self.assertEqual(ar.refine('ok thanks', 'structured'), 'ok thanks')

    def test_unavailable_model_returns_input(self):
        text = 'one two three four five six'
        with mock.patch.object(ar, 'is_available', return_value=False):
            self.assertEqual(ar.refine(text, 'structured'), text)

    def test_helper_error_returns_input(self):
        text = 'one two three four five six'
        res = mock.Mock(stdout='{"ok": false, "code": "guardrail"}', returncode=0)
        with mock.patch.object(ar, 'is_available', return_value=True), \
                mock.patch.object(ar.subprocess, 'run', return_value=res):
            self.assertEqual(ar.refine(text, 'structured'), text)

    def test_helper_crash_returns_input(self):
        text = 'one two three four five six'
        with mock.patch.object(ar, 'is_available', return_value=True), \
                mock.patch.object(ar.subprocess, 'run', side_effect=OSError('gone')):
            self.assertEqual(ar.refine(text, 'structured'), text)


if __name__ == '__main__':
    unittest.main()
