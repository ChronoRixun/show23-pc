"""The online reward packs offer the cards that the original game's previews show."""

import unittest
from unittest.mock import patch

import olserver as server

RATING = (519401, 519402, 519403, 519404)


class RecordedPackTests(unittest.TestCase):
    def options(self, pack):
        (row,) = server.choice_pack_products()[pack]['rounds']
        self.assertEqual(len(set(row['options'])), len(row['options']), f'pack {pack} names a card twice')
        return row['picks'], row['options']

    def test_rating_rewards_offer_every_card_of_the_rewind_pack(self):
        for pack, count in zip(RATING, (18, 18, 16, 27)):
            with self.subTest(pack=pack):
                picks, cards = self.options(pack)
                self.assertEqual((picks, len(cards)), (1, count))
                self.assertEqual(self.options(pack + 10), (2, cards))

    def test_events_packs(self):
        for pack, count in {519501: 6, 519502: 16, 519503: 10, 519504: 18, 519505: 10, 519512: 3}.items():
            with self.subTest(pack=pack):
                picks, cards = self.options(pack)
                self.assertEqual((picks, len(cards)), (1, count))

    def test_only_one_events_pack_is_still_a_local_choice(self):
        local = [pack for pack, row in server.event_choice_packs().items() if row['event_local']]
        self.assertEqual(local, [519511])

    def test_events_track(self):
        wins = {row[0]: row[1:] for row in server.EVENT_TRACK}
        for win, season, count in ((1, 1, 3), (5, 2, 4), (10, 3, 2), (15, 4, 2), (20, 5, 2), (30, 1, 3), (40, 2, 4),
                                   (50, 3, 2), (60, 4, 4), (70, 5, 2), (80, 2, 4), (90, 3, 3), (110, 4, 4), (130, 5, 3),
                                   (150, 2, 4), (170, 3, 3), (190, 4, 4), (210, 5, 3), (230, 4, 4)):
            self.assertEqual(wins[win], (519500 + season, count), f'{win} wins')
        for win, count in ((25, 1), (160, 2), (220, 2), (280, 3), (300, 1)):
            self.assertEqual((wins[win][0] in range(519511, 519516), wins[win][1]), (True, count), f'{win} wins')
        self.assertEqual(wins[25], (519512, 1), 'the preview at 25 wins shows the Season 2 cards')

    def test_a_pack_stays_owned_without_its_cards(self):
        with patch.object(server, 'choice_card_catalogue', return_value={}):
            for pack in (*RATING, 519501, 519502, 519503, 519512):
                with self.subTest(pack=pack), self.assertRaisesRegex(server.ShopRefusal,
                                                                               'Cards page of the launcher.*stays yours'):
                    server.choice_pack_offer(server.choice_pack_products()[pack])

    def test_a_pack_that_an_older_version_opened_keeps_its_cards(self):
        shop = {'owned_packs': {'610001': 519501}, 'choice_drafts': {'610001': {
            'rounds': [{'picks': 1, 'options': [990001, 990002]}], 'receipts': [], 'allow_live': True,
            'open_reply': '<response><draft/></response>'}}}
        self.assertEqual(server.shop_choice_open({'pack_shop': shop}, shop, {'item_id': '610001'}),
                         '<response><draft/></response>')
        self.assertEqual(shop['owned_packs'], {'610001': 519501})

    def test_a_smaller_import_offers_what_is_there(self):
        cards = self.options(519404)[1][:3]
        with patch.object(server, 'choice_card_catalogue', return_value={item: {} for item in cards}):
            rounds, _ = server.choice_pack_offer(server.choice_pack_products()[519404])
        self.assertEqual(rounds, [{'picks': 1, 'options': list(cards)}])


if __name__ == '__main__':
    unittest.main()
