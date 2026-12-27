"""Triangle on an owned choice pack lists what is in it. The page reads the pack's item_exclusives from
inventory.view_packs and asks for nothing else; without any it says that the pack has no featured items."""

import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import olserver as server

CHOICE = 519501
RANDOM = next(iter(server.SHOP_PACKS))


def fake_cards(item_ids, **_):
    return {item: {'item_id': item, 'name': f'Card {item}', 'uuid': f'{item:032x}'} for item in item_ids}


def fake_row(card, quantity, *, tag='item'):     # what a card looks like in a reply is tested with the programs
    return ET.Element(tag, item_id=str(card['item_id']), name=card['name'], uuid=card['uuid'], quantity=str(quantity))


def packs(*products):
    owned = {str(610001 + n): product for n, product in enumerate(products)}
    return ET.fromstring(server.shop_owned_packs({'owned_packs': owned})).findall('items/item')


def listed(item):
    return [int(row.get('item_id')) for row in item.findall('item_exclusives/item_exclusive')]


class PackContents(unittest.TestCase):
    def test_a_choice_pack_lists_the_cards_of_its_choice(self):
        with patch.object(server, 'choice_card_catalogue', side_effect=fake_cards), \
                patch.object(server, 'program_card_item', side_effect=fake_row):
            (item,) = packs(CHOICE)
            rounds, _ = server.choice_pack_offer(server.choice_pack_products()[CHOICE])
            self.assertEqual(listed(item), rounds[0]['options'])
        row = item.find('item_exclusives/item_exclusive')
        self.assertTrue(row.get('name') and row.get('uuid'))
        self.assertEqual(len(item.findall('item_exclusives')), 1)

    def test_everything_a_pack_can_hold_is_listed(self):
        """All rounds, and nothing depends on what is owned: the same rule in every game."""
        several = {pack: row for pack, row in server.choice_pack_products().items() if len(row.get('rounds') or ()) > 1}
        self.assertTrue(several)
        for pack, row in several.items():
            with self.subTest(pack=pack), patch.object(server, 'choice_card_catalogue', side_effect=fake_cards), \
                    patch.object(server, 'program_card_item', side_effect=fake_row):
                (item,) = packs(pack)
                self.assertEqual(listed(item), [card for part in row['rounds'] for card in part['options']])

    def test_two_of_the_same_pack_both_list_them(self):
        with patch.object(server, 'choice_card_catalogue', side_effect=fake_cards), \
                patch.object(server, 'program_card_item', side_effect=fake_row):
            first, second = packs(CHOICE, CHOICE)
        self.assertTrue(listed(first))
        self.assertEqual(listed(first), listed(second))

    def test_a_pack_whose_cards_are_not_installed_stays_in_the_list(self):
        with patch.object(server, 'choice_card_catalogue', return_value={}):
            (item,) = packs(CHOICE)
        self.assertEqual(listed(item), [])
        self.assertIn('Its cards are not installed yet', item.get('description'))

    def test_a_random_pack_lists_nothing(self):
        (item,) = packs(RANDOM)
        self.assertEqual(listed(item), [])

    def test_every_choice_pack_can_be_shown_at_once(self):
        products = list(server.choice_pack_products())
        with patch.object(server, 'choice_card_catalogue', side_effect=fake_cards), \
                patch.object(server, 'program_card_item', side_effect=fake_row):
            items = packs(*products)
        self.assertEqual(len(items), len(products))
        rows = [len(listed(item)) for item in items]
        self.assertLessEqual(sum(rows), server.PACK_CONTENT_ROWS)
        self.assertGreater(sum(rows), server.PACK_CONTENT_ROWS - 30)

    def test_a_smaller_pack_still_fits_after_one_that_did_not(self):
        size = len(fake_cards(server.choice_pack_products()[CHOICE]['rounds'][0]['options']))
        small = next(pack for pack in (519512,) if pack in server.choice_pack_products())     # three cards
        with patch.object(server, 'choice_card_catalogue', side_effect=fake_cards), \
                patch.object(server, 'program_card_item', side_effect=fake_row), \
                patch.object(server, 'PACK_CONTENT_ROWS', size + 3):
            first, second, third = packs(CHOICE, CHOICE, small)
        self.assertEqual((len(listed(first)), len(listed(second)), len(listed(third))), (size, 0, 3))


if __name__ == '__main__':
    unittest.main()
