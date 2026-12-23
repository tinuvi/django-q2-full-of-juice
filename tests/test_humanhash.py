from django.test import SimpleTestCase

from django_q.humanhash import DEFAULT_WORDLIST, HumanHasher


class HumanHasherTests(SimpleTestCase):
    def test_a_list_without_256_words_is_refused(self):
        for words in (DEFAULT_WORDLIST[1:], (*DEFAULT_WORDLIST, "one-more")):
            with self.subTest(len(words)), self.assertRaisesRegex(ValueError, "256"):
                HumanHasher(words)
