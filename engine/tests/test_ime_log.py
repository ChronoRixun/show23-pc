import re
import unittest

from paths import ROOT


class ImeLogTests(unittest.TestCase):
    def test_ime_logs_only_status_and_length(self):
        source = (ROOT / 'src/runtime_services.c').read_text(encoding='utf-8')
        ime = source.split('/* ImeDialog:', 1)[1].split('/* ---- PlayGo:', 1)[0]
        formats = re.findall(r'"Runtime: ImeDialog [^"\n]*"', ime)

        self.assertTrue(formats, 'Expected diagnostics in the IME service.')
        for fmt in formats:
            self.assertNotRegex(fmt, r'%(?!zu)', 'IME logs may format only a length.')
        self.assertIn(r'"Runtime: ImeDialog text entered (%zu UTF-8 bytes)\n"', formats)
        self.assertIn('"Runtime: ImeDialog cancelled"', formats)
