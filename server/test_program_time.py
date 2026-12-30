"""The Programs menu shows the same time at every visit, because the local programs never end."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server


class ProgramTimeTest(unittest.TestCase):
    def test_the_menu_shows_a_full_year_at_any_time(self):
        with tempfile.TemporaryDirectory() as folder:
            with (patch.object(server, 'STATE_FILE', str(Path(folder) / 'state.json')),
                  patch.object(server, 'all_cards', return_value=[]), patch.object(server, 'base_cards', return_value=[]),
                  patch.object(server, 'inventory_data', return_value={'catalogue': {}, 'records': {}})):
                for now in (1_800_000_000, 1_802_000_000):
                    with self.subTest(now=now), patch.object(server.time, 'time', return_value=now):
                        panel = ET.fromstring(server.home_panels('{}')).find(f'.//program[@id="{server.PROGRAM_ID}"]')
                        days, rest = divmod(int(panel.get('remaining_time')), 86400)
                        self.assertEqual((days, rest // 3600), (365, 0))


if __name__ == '__main__':
    unittest.main()
