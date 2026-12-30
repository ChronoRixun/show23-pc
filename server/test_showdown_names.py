"""A Showdown's name is only part of its cover picture. Without that picture the text starts with the name."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import olserver

LONGEST_TEXT = 190          # the entry page's box holds about eleven lines of forty characters


class ShowdownNamesTest(unittest.TestCase):
    def setUp(self):
        self.definitions = olserver.active_title_content().showdowns
        if not self.definitions:
            self.skipTest('active content has no Showdowns')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.live = Path(folder.name, 'CROSS', 'LIVE')
        self.live.mkdir(parents=True)
        layout = patch.object(olserver, 'LAYOUT', olserver.LAYOUT._replace(update=folder.name, base=None))
        layout.start()
        self.addCleanup(layout.stop)

    def page(self, definition):
        available, in_progress = ET.Element('available'), ET.Element('in_progress')
        olserver.showdown_catalogue_authored(available, in_progress, None, definition)
        return available.find('Raid')

    def test_without_the_picture_the_text_starts_with_the_name(self):
        for definition in self.definitions.values():
            raid = self.page(definition)
            name = definition['name'].removesuffix(' Showdown')
            self.assertEqual(raid.get('CoverTexture'), 'BKG_SHOWDOWN_BOSS')
            self.assertEqual(raid.get('Description'), f"{name}: {definition['description']}")
            self.assertEqual(raid.get('Name'), definition['name'])
            self.assertLessEqual(len(raid.get('Description')), LONGEST_TEXT, definition['name'])
        texts = [self.page(definition).get('Description') for definition in self.definitions.values()]
        self.assertEqual(len({text.split(':')[0] for text in texts}), len(texts))     # no two alike

    def test_with_its_picture_the_text_stays_as_it_was(self):
        for definition in self.definitions.values():
            (self.live / (definition['cover'] + '.WEBP')).write_bytes(b'RIFF')
        named = []
        for definition in self.definitions.values():
            raid = self.page(definition)
            self.assertEqual(raid.get('CoverTexture'), definition['cover'])
            if raid.get('Description') != definition['description']:
                named.append(definition['cover'])
        self.assertEqual(named, [c for c in (d['cover'] for d in self.definitions.values())
                                 if c in olserver.UNTITLED_SHOWDOWN_COVERS])

    def test_only_the_missing_picture_counts(self):
        first, second = list(self.definitions.values())[:2]
        (self.live / (first['cover'] + '.WEBP')).write_bytes(b'RIFF')
        self.assertEqual(self.page(first).get('Description'), first['description'])
        self.assertTrue(self.page(second).get('Description').startswith(re.sub(' Showdown$', '', second['name']) + ': '))


if __name__ == '__main__':
    unittest.main()
