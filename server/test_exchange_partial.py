"""A trade that does not reach the goal keeps its points, as in the original game. Every card here is made up."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server

RULE_ID, RULE = next(iter(server.EXCHANGE_RULES.items()))
COUNT = -(-RULE.target // RULE.points)      # cards for one whole exchange


def card(item, quantity):
    return dict(item_id=item, uuid=f'{item:032x}', roster_player_id=item, name=f'Player {item}', team_id=2,
                team_short_name='NYY', display_position='C', is_hitter=True, ovr=60, rarity=RULE.rarity,
                series='Live', set_name='CORE', quantity=quantity)


class PartialExchangeTests(unittest.TestCase):
    def setUp(self):
        self.assertGreater(COUNT, 2, 'these tests need a goal of at least three cards')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.catalogue = [card(101, 10 * COUNT), card(102, 10 * COUNT)]
        for item in (patch.object(server, 'STATE_FILE', str(self.path)),
                     patch.object(server, 'CARD_SOURCE', 'disc'),
                     patch.object(server, 'all_cards', side_effect=lambda: self.catalogue),
                     patch.object(server, 'base_cards', side_effect=lambda: self.catalogue),
                     patch.object(server, '_all_cards', self.catalogue),
                     patch.object(server, 'unlock_all_cards_enabled', return_value=False),
                     patch.object(server, 'exchange_reward_available', return_value=True),
                     patch.object(server, 'player_art', return_value={'override': {}}),
                     patch.object(server, 'inventory_data', return_value={'catalogue': {}, 'records': {}})):
            item.start()
            self.addCleanup(item.stop)
        server.save_state({'profile': {'stubs': 0}, 'squad': {'lineup': []}})

    def trade(self, **cards):
        """Hand in cards, for example _101=2, and return whether the game reports a finished exchange."""
        ids = [name[1:] for name in cards]
        body, _ = server.reply_body('mission.advance', 'empty', json.dumps(
            {'mission_id': RULE_ID, 'item_ids': ','.join(ids), 'item_qtys': ','.join(map(str, cards.values()))}))
        return ET.fromstring(body).find('response/advancement_results').get('state_id') == '1'

    def open_page(self):
        """Load the page as the game does after every trade; returns the progress on the bar."""
        body, _ = server.reply_body('mission.view_exchange', 'empty', json.dumps({'mission_id': RULE_ID, 'page': 1}))
        mission = ET.fromstring(body).find('response/feed/mission')
        self.assertEqual(int(mission.get('max_progress')), RULE.target)
        return int(mission.get('current_progress'))

    def spent(self):
        return sum(server.load_state().get('exchanges', {}).get('spent_cards', {}).values())

    def packs(self):
        return list(server.load_state().get('pack_shop', {}).get('owned_packs', {}).values())

    def test_a_smaller_trade_stays_on_the_bar(self):
        self.assertEqual(self.open_page(), 0)
        self.assertFalse(self.trade(_101=1))
        self.assertEqual((self.spent(), self.packs()), (1, []))
        for _ in range(2):      # leaving and opening the page again
            self.assertEqual(self.open_page(), RULE.points)

    def test_several_trades_finish_one_exchange(self):
        for number in range(1, COUNT):
            self.assertFalse(self.trade(_101=1))
            self.assertEqual(self.open_page(), number * RULE.points)
        self.assertTrue(self.trade(_102=1))
        self.assertEqual((self.spent(), self.packs()), (COUNT, [RULE.pack_id]))
        self.assertEqual(self.open_page(), 0, 'points over the goal are dropped, as before')

    def test_a_whole_trade_works_as_before(self):
        self.assertTrue(self.trade(_101=COUNT))
        self.assertTrue(self.trade(_101=COUNT), 'the same request again is confirmed')
        self.assertEqual((self.spent(), self.packs()), (COUNT, [RULE.pack_id]))

    def test_the_same_request_takes_the_cards_once(self):
        self.trade(_101=1)
        self.assertFalse(self.trade(_101=1))
        self.assertEqual((self.spent(), self.open_page()), (1, RULE.points))
        self.trade(_101=1)      # after the page was loaded it is a new trade
        self.assertEqual((self.spent(), self.open_page()), (2, 2 * RULE.points))

    def test_the_last_request_again_pays_one_pack(self):
        self.trade(_101=1)
        self.open_page()
        for _ in range(2):
            self.assertTrue(self.trade(_102=COUNT - 1))
        self.assertEqual((self.spent(), self.packs()), (COUNT, [RULE.pack_id]))

    def test_a_card_too_many_is_refused(self):
        self.assertFalse(self.trade(_101=COUNT + 1))
        self.assertEqual((self.spent(), self.open_page()), (0, 0))
        self.trade(_101=1)
        self.open_page()
        self.assertFalse(self.trade(_102=COUNT))
        self.assertEqual((self.spent(), self.packs(), self.open_page()), (1, [], RULE.points))

    def test_the_last_card_may_be_worth_more_than_is_missing(self):
        # For every exchange, every progress and every number of cards: only a trade that reaches the goal
        # without one of its cards is refused.
        for number, rule in server.EXCHANGE_RULES.items():
            self.catalogue[:] = [dict(card(101, 99), rarity=rule.rarity)]
            for progress in (*range(0, rule.target, rule.points), rule.target - 1):
                for count in range(1, rule.target // rule.points + 3):
                    with self.subTest(exchange=number, progress=progress, cards=count):
                        state = {'profile': {'stubs': 0}, 'squad': {'lineup': []},
                                 'exchanges': {'progress': {str(number): progress}}}
                        total = progress + count * rule.points
                        done = server.exchange_advance(state, number, {'item_ids': '101', 'item_qtys': str(count)})
                        spare = total - rule.points >= rule.target
                        self.assertEqual(done, total >= rule.target and not spare)
                        self.assertEqual(state['exchanges'].get('spent_cards', {}),
                                         {} if spare else {self.catalogue[0]['uuid']: count})

    def test_cards_the_player_does_not_have_change_nothing(self):
        before = self.path.read_bytes()
        self.catalogue[0]['quantity'] = 1
        self.assertFalse(self.trade(_101=2))
        self.assertFalse(self.trade(_999=1))
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_partial_trade_keeps_the_last_events_copy(self):
        event = next(iter(server.EVENTS))
        self.catalogue[0]['quantity'] = 1
        server.save_state({'profile': {'stubs': 0}, 'squad': {'lineup': []}, 'h2h': {server.EVENT_MODE: {event: {
            'active_run': None, 'squad': {'lineup': [[101, 2]], 'bench': [], 'starters': [], 'relief': []}}}}})
        self.assertFalse(self.trade(_101=1))
        self.assertEqual((self.spent(), self.open_page()), (0, 0))

    def test_each_exchange_has_its_own_bar(self):
        self.trade(_101=1)
        others = [number for number in server.EXCHANGE_RULES if number != RULE_ID]
        state = server.load_state()
        self.assertEqual([server.exchange_progress(state, number, server.EXCHANGE_RULES[number]) for number in others],
                         [0] * len(others))

    def test_a_save_from_before_the_change(self):
        server.save_state({'profile': {'stubs': 0}, 'squad': {'lineup': []}, 'exchanges': {
            'completed': {str(RULE_ID): [[101, COUNT]]}, 'spent_cards': {self.catalogue[0]['uuid']: COUNT}}})
        self.assertEqual(self.open_page(), 0)
        self.assertFalse(self.trade(_101=1))
        self.assertEqual((self.spent(), self.open_page()), (COUNT + 1, RULE.points))

    def test_a_damaged_or_too_high_value_still_needs_a_card(self):
        for value, shown in ((RULE.target * 5, RULE.target - 1), ('x', 0), (-3, 0)):
            with self.subTest(value=value):
                state = server.load_state()
                state['exchanges'] = {'progress': {str(RULE_ID): value}}
                server.save_state(state)
                self.assertEqual(self.open_page(), shown)


if __name__ == '__main__':
    unittest.main()
