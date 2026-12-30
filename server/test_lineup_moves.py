"""The two ways to move players in Manage Squad, using the field and batting-order requests."""
import copy
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server

SQUAD = {'lineup': [[10, 8], [20, 2], [30, 4], [40, 7], [50, 9]], 'bench': [60, 70], 'starters': [80, 81], 'relief': [90, 91]}


class LineupMoves(unittest.TestCase):
    def swap(self, **request):
        squad = copy.deepcopy(SQUAD)
        self.assertTrue(server.swap_squad_slots(squad, request))
        return squad

    def test_move_on_the_field_trades_the_positions(self):
        squad = self.swap(slot_from='3', slot_to='0')
        self.assertEqual(squad['lineup'], [[10, 7], [20, 2], [30, 4], [40, 8], [50, 9]])      # the batting order stays

    def test_the_batting_order_page_trades_the_places(self):
        squad = self.swap(slot_from='0', slot_to='1', type1='lineup', type2='lineup')
        self.assertEqual(squad['lineup'], [[20, 2], [10, 8], [30, 4], [40, 7], [50, 9]])      # everybody keeps the position

    def test_a_bench_player_takes_place_and_position(self):
        squad = self.swap(slot_from='1', slot_to='2', type1='bench', type2='lineup')
        self.assertEqual((squad['lineup'][2], squad['bench']), ([70, 4], [60, 30]))

    def test_pitchers_trade_their_places(self):
        self.assertEqual(self.swap(slot_from=0, slot_to=1, type1='starters', type2='starters')['starters'], [81, 80])
        self.assertEqual(self.swap(slot_from=0, slot_to=1, type1='starters', type2='relief')['relief'], [90, 80])

    def test_dh_and_pitcher_keep_their_roles_on_order_moves(self):
        field = self.swap(slot_from=3, slot_to=4)
        self.assertEqual(field['lineup'][3:], [[40, 9], [50, 7]])
        order = self.swap(slot_from=3, slot_to=4, type1='lineup', type2='lineup')
        self.assertEqual(order['lineup'][3:], [[50, 9], [40, 7]])
        pitcher = self.swap(slot_from=0, slot_to=4, type1='starters', type2='lineup')
        self.assertEqual((pitcher['starters'], pitcher['lineup'][4]), ([50, 81], [80, 9]))

    def test_event_moves_keep_the_other_groups_and_input(self):
        before = copy.deepcopy(SQUAD)
        after = server.edit_event_squad(before, dict(slot_from=0, slot_to=1, squad_type=2),
                                        'arena_squad.swap_position', [])
        self.assertEqual(after['lineup'][:2], [[10, 2], [20, 8]])
        self.assertEqual(before, SQUAD)

    def test_captain_and_out_of_position_flags_follow_the_player(self):
        cards = {item: dict(item_id=item, roster_player_id=item, uuid=str(item),
                            team_id=1, name=f'Player {item}', rarity='Gold', ovr=80,
                            quantity=1, display_position=pos, is_hitter=True)
                 for item, pos in [(10, 'RF'), (20, '1B')]}
        with patch.object(server, 'card_by_id', cards.get), patch.object(server, 'player_art', return_value={'override': {}}):
            for request, order, oop in [(dict(slot_from=0, slot_to=1), ['10', '20'], '1'),
                                        (dict(slot_from=0, slot_to=1, type1='lineup', type2='lineup'), ['20', '10'], '0')]:
                squad = server.current_squad(self.swap(**request))
                report = {'position': (cards[10], server.captain_status(cards[10], squad))}
                xml = ET.fromstring(server.lineup_reply(squad, {'name': 'Club'}, captains=report))
                self.assertEqual(xml.find('arena_lineups').get('capt_pos'), '10')
                self.assertEqual([row.get('id') for row in xml.findall('.//lineup/position')], order)
                self.assertEqual(xml.find(".//position[@id='10']").get('is_oop'), oop)

    def test_squad_rows_show_each_cards_overall(self):
        def card(ovr, position):
            return dict(item_id=ovr, roster_player_id=ovr, uuid=str(ovr), team_id=1,
                        name=f'Player {ovr}', rarity='Gold', quantity=1, ovr=ovr,
                        display_position=position)

        squad = ([card(80, 'RF')], [card(81, '1B')], [card(82, 'C')],
                 [card(83, 'SP')], [card(84, 'RP')])
        with patch.object(server, 'player_art', return_value={'override': {}}):
            xml = ET.fromstring(server.lineup_reply(squad, {'name': 'Club'}))
        for group, ratings in [('lineup', ['80', '81']), ('bench', ['82']),
                               ('starters', ['83']), ('relief', ['84'])]:
            rows = xml.findall(f'.//{group}/position')
            self.assertEqual([row.get('new_rank') for row in rows], ratings)

    def test_a_place_that_is_not_there_changes_nothing(self):
        for request in (dict(slot_from='0', slot_to='9'), dict(slot_from='x', slot_to='1'), dict(slot_from='0'), {}):
            squad = copy.deepcopy(SQUAD)
            self.assertFalse(server.swap_squad_slots(squad, request))
            self.assertEqual(squad, SQUAD)


if __name__ == '__main__':
    unittest.main()
