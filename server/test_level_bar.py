"""The Rewards page after a game: the level bar shows the level the player has now, and how far it is to the next."""

import copy
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import olserver as server

SEASON = server.SeasonPath('', server.LEGACY_PATH_TIERS, ())     # level 1 at 0, a level every 2,500, level 40 at 97,500


def page(tickets, pending):
    """The answer after a game, and the state that was saved."""
    state = {'profile': {'program_tickets': tickets, 'pending_xp': pending, 'program_tier_claims': []}}
    saved = []
    with patch.object(server, 'load_state', return_value=state), \
            patch.object(server, 'save_state', side_effect=lambda s: saved.append(copy.deepcopy(s)) or True), \
            patch.object(server, 'effective_season_path', return_value=SEASON):
        program = ET.fromstring(server.view_post_game('{}')).find('post_game/program')
    return program, saved[-1]['profile']


def bar(tickets, pending):
    """What the game makes of it (0xbfbd30, 0xbf8890): current level, next level, percent."""
    program, _ = page(tickets, pending)
    table = [int(row.get('tickets_required')) for row in program.findall('reward_data')]
    rows, now = program.findall('xp_reward'), int(program.get('ticket_earned'))
    if not rows:
        return None
    level, goal = int(rows[0].get('level')) - 1, int(rows[0].get('tickets_required'))
    start = table[level]
    return level, level + 1, 100 * (now - start) // (goal - start) if goal > start else 0


class LevelBar(unittest.TestCase):
    def test_the_bar_shows_the_level_after_the_game(self):
        for tickets, pending, expected in (
                (0, 0, (1, 2, 0)),                 # a new player
                (3000, 500, (2, 3, 40)),           # no new level: there was no bar at all
                (2000, 1000, (2, 3, 20)),          # one new level
                (2000, 500, (2, 3, 0)),            # exactly on a threshold
                (24950, 11310, (15, 16, 50)),      # 12-28 in the game: "10 to 11" and an empty bar with 36,260 XP
                (95000, 2499, (39, 40, 99))):
            with self.subTest(tickets=tickets, pending=pending):
                self.assertEqual(bar(tickets, pending), expected)

    def test_a_full_path_has_nothing_to_come(self):
        for pending in (0, 100000):
            self.assertIsNone(bar(97500, pending))
            program, _ = page(97500, pending)
            self.assertEqual(program.get('ticket_earned'), program.get('total_tickets'))

    def test_the_next_levels_come_first_and_at_most_eight(self):
        for tickets, levels in ((0, range(2, 10)), (80000, range(34, 41)), (95000, [40])):
            program, _ = page(tickets, 0)
            self.assertEqual([int(row.get('level')) for row in program.findall('xp_reward')], list(levels))

    def test_paying_is_what_it_was(self):
        program, profile = page(2000, 9000)
        self.assertEqual((profile['program_tickets'], profile['pending_xp']), (11000, 0))
        self.assertEqual(profile['program_tier_claims'], [1, 2, 3, 4, 5])
        self.assertEqual(profile['stubs'], sum(tier.stubs for tier in SEASON.tiers[:5]))
        _, again = page(11000, 0)
        self.assertEqual(again['program_tickets'], 11000)


if __name__ == '__main__':
    unittest.main()
