import unittest
from bot_mentions import _strip_bot_mention


class MentionTests(unittest.TestCase):
    def test_aliases(self):
        for alias in ('R3dSter_Bot', 'redster_bot', 'redsterbot', 'redster', 'r3dster'):
            with self.subTest(alias=alias):
                self.assertEqual(_strip_bot_mention(f'@{alias}: hello'), 'hello')

    def test_unrelated_messages(self):
        for text in ('', 'hello', '@redster2', 'hi@redster.example'):
            self.assertIsNone(_strip_bot_mention(text))

    def test_trailing_mention(self):
        self.assertEqual(_strip_bot_mention('Hello, @redster!'), 'Hello')
