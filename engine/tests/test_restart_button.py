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
            r'Restart\(\);',
            source,
        )
        # Saved first; and off the drawing thread, because the restart waits for a save in progress.
        self.assertRegex(source, r'void Restart\(\) \{[^\0]{0,160}?\s*BbSettings::Save\(\);\s*std::thread\(runtime_restart\)\.detach\(\);')
        self.assertEqual(len(re.findall(r'runtime_restart\b', source)), 2)
        self.assertIsNotNone(
            gate,
            'The restart button must require a command and save before restarting.',
        )
