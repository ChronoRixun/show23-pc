"""An exchange keeps the last copy of every card in a saved lineup. Every card here is made up."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server

EVENT = next(iter(server.EVENTS))
RULE_ID, RULE = next(iter(server.EXCHANGE_RULES.items()))


def card(item, quantity, *, rarity='Common', ovr=60):
    return dict(item_id=item, uuid=f'{item:032x}', roster_player_id=item, name=f'Player {item}', team_id=2,
                team_short_name='NYY', display_position='C', is_hitter=True, ovr=ovr, rarity=rarity,
                series='Live', set_name='CORE', quantity=quantity)


class SavedLineupExchangeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.catalogue = []
        for item in (patch.object(server, 'STATE_FILE', str(self.path)),
                     patch.object(server, 'CARD_SOURCE', 'disc'),
                     patch.object(server, 'all_cards', side_effect=lambda: self.catalogue),
                     patch.object(server, 'base_cards', side_effect=lambda: self.catalogue),
                     patch.object(server, 'unlock_all_cards_enabled', return_value=False),
                     patch.object(server, 'exchange_reward_available', return_value=True),
                     patch.object(server, 'player_art', return_value={'override': {}}),
                     patch.object(server, 'inventory_data', return_value={'catalogue': {}, 'records': {}})):
            item.start()
            self.addCleanup(item.stop)

    def save(self, **state):
        server.save_state({'profile': {'stubs': 0}, 'squad': {'lineup': []}, **state})

    def event(self, item):
        return {'h2h': {server.EVENT_MODE: {EVENT: {'active_run': None, 'squad': {
            'lineup': [[item, 2]], 'bench': [], 'starters': [], 'relief': []}}}}}

    def advance(self, mission, ids, quantities):
        body, _ = server.reply_body('mission.advance', 'empty', json.dumps(
            {'mission_id': mission, 'item_ids': ids, 'item_qtys': quantities}))
        result = ET.fromstring(body).find('response/advancement_results')
        return result is not None and result.get('state_id') == '1'

    def spent(self):
        return server.load_state().get('exchanges', {}).get('spent_cards', {})

    def test_an_ordinary_exchange_keeps_the_last_event_copy(self):
        count = -(-RULE.target // RULE.points)
        self.catalogue[:] = [card(101, count, rarity=RULE.rarity)]
        self.save(**self.event(101))
        self.assertFalse(self.advance(RULE_ID, '101', str(count)))
        self.assertEqual(self.spent(), {})
        # One more copy, and the spare ones can go.
        self.catalogue[0]['quantity'] = count + 1
        self.assertTrue(self.advance(RULE_ID, '101', str(count)))
        self.assertEqual(self.spent(), {card(101, 1)['uuid']: count})

    def test_the_grid_offers_only_the_spare_event_copies(self):
        self.catalogue[:] = [card(101, 3, rarity=RULE.rarity), card(102, 1, rarity=RULE.rarity)]
        self.save(**self.event(101))
        state = server.load_state()
        offered = {item: server.exchange_spare(row, server.exchange_reserved_uuids(state))
                   for item, row in server.exchange_eligible(state, RULE).items()}
        self.assertEqual(offered, {101: 2, 102: 1})

    def program(self):
        mission = next((task.id for track in server.active_title_content().team_affinity.values()
                        for task in track.groups.get('Exchanges', ())
                        if server.program_exchange_rule(task.id)
                        and server.program_exchange_rule(task.id).matches(card(101, 1))), None)
        if mission is None:
            self.skipTest('the active content has no Team Affinity exchange')
        return mission

    def test_a_team_affinity_exchange_keeps_the_last_event_copy(self):
        mission = self.program()
        self.catalogue[:] = [card(101, 1)]
        self.save(**self.event(101))
        self.assertFalse(self.advance(mission, '101', '1'))
        self.assertEqual(self.spent(), {})
        self.catalogue[0]['quantity'] = 2
        self.assertTrue(self.advance(mission, '101', '1'))

    def test_mini_seasons_lineups_were_already_kept(self):
        mission = self.program()
        self.catalogue[:] = [card(101, 1)]
        squad = {'lineup': [[101, 2]], 'bench': [], 'starters': [], 'relief': []}
        for saved in ({'mini_season': {'squad': squad}}, {'mini_season_archive': {'1': {'squad': squad}}}):
            with self.subTest(saved=saved):
                self.save(**saved)
                self.assertFalse(self.advance(mission, '101', '1'))

    def test_a_battle_royale_draft_needs_no_owned_copy(self):
        # Drafts use the whole catalogue, so trading the card away cannot break the run.
        self.catalogue[:] = [card(101, 0)]
        self.assertIn(101, server.br_cards())


if __name__ == '__main__':
    unittest.main()
