"""A choice pack opened before the card import, a pack of a newer version, and a clock that was set back."""

import struct
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server

PACK = 519404


class ChoicePackBeforeTheImport(unittest.TestCase):
    def setUp(self):
        self.cards = list(server.choice_pack_products()[PACK]['rounds'][0]['options'])
        self.shop = {'owned_packs': {'610001': PACK}}
        self.state = {'pack_shop': self.shop}
        for name in ('save_shop_state', 'save_state'):
            patcher = patch.object(server, name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def offer(self, count):
        """What the pack offers while this many of its cards are installed."""
        there = {item: {} for item in self.cards[:count]}
        with patch.object(server, 'choice_card_catalogue', side_effect=lambda items, **_: {i: there[i] for i in items if i in there}), \
                patch.object(server, 'choice_draft_xml', side_effect=lambda state, rounds, *_: repr(rounds)):
            server.shop_choice_open(self.state, self.shop, {'item_id': '610001'})
        return self.shop['choice_drafts']['610001']['rounds'][0]['options']

    def test_the_cards_of_a_later_import_come_in(self):
        self.assertEqual(self.offer(3), self.cards[:3])
        self.assertEqual(self.offer(len(self.cards)), self.cards)

    def test_an_offer_never_gets_smaller(self):
        self.assertEqual(self.offer(5), self.cards[:5])
        self.assertEqual(self.offer(2), self.cards[:5])     # the import folder is gone for now
        self.assertEqual(self.offer(0), self.cards[:5])

    def test_after_the_first_pick_it_stays(self):
        self.offer(3)
        self.shop['choice_drafts']['610001']['receipts'].append({'picks': [self.cards[0]], 'reply': ''})
        self.assertEqual(self.offer(len(self.cards)), self.cards[:3])


class PackOfANewerVersion(unittest.TestCase):
    def test_it_hides_no_other_pack(self):
        shop = {'owned_packs': {'1': 510001, '2': 999999, '3': 510001}}
        items = ET.fromstring(server.shop_owned_packs(shop)).findall('.//item')
        self.assertEqual([item.get('id') for item in items], ['1', '3'])
        self.assertEqual(shop['owned_packs']['2'], 999999)   # it waits for the newer version


class ClockSetBack(unittest.TestCase):
    def setUp(self):
        self.state = {}
        for name, value in (('load_state', lambda *_, **__: self.state), ('save_state', lambda *_, **__: None)):
            patcher = patch.object(server, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = int(time.time())

    def play(self, when, count=3):
        events = b''.join(struct.pack('<IQ', 4, when + i) + bytes(6) for i in range(count))
        server.xp_grant_answer(struct.pack('<I', count) + events + bytes(16))
        return self.state['profile']['xp']

    def test_play_counts_again_after_the_correction(self):
        first = self.play(self.now + 6 * 3600)
        self.assertGreater(first, 0)
        self.assertEqual(self.play(self.now - 60), 2 * first)
        self.assertEqual(self.play(self.now - 60), 2 * first)    # the same events again: paid once
        self.assertEqual(self.play(self.now), 3 * first)

    def test_a_clock_a_little_ahead_changes_nothing(self):
        first = self.play(self.now + 60)
        self.assertEqual(self.play(self.now + 60), first)
        self.assertEqual(self.play(self.now - 60), first)


if __name__ == '__main__':
    unittest.main()
