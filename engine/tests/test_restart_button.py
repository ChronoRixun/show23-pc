import re
import unittest

from paths import ROOT


class RestartButtonTests(unittest.TestCase):
    def test_restart_button_requires_a_nonempty_command(self):
        source = (ROOT / 'gpu/shim/bbport_overlay.cpp').read_text(encoding='utf-8')
        self.assertEqual(source.count('ImGui::Button("Apply and restart the game")'), 1)
        gate = re.search(
            r'if\s*\(const char\* (\w+) = std::getenv\("BB_RESTART_COMMAND"\);\s*'
            r'\1 && \*\1\)\s*\{\s*'
            r'if \(ImGui::Button\("Apply and restart the game"\)\)\s*\{\s*'
            r'BbSettings::Save\(\);\s*runtime_restart\(\);',
            source,
        )
        self.assertIsNotNone(
            gate,
            'The restart button must require a command and save before restarting.',
        )
