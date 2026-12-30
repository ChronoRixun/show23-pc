"""The Rewards page after a game: the level bar shows the level the player has now, and how far it is to the next."""

import copy
import json
import sys
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import patch

import olserver as server

SEASON = server.SeasonPath('', server.LEGACY_PATH_TIERS, ())     # level 1 at 0, a level every 2,500, level 40 at 97,500


def answer(tickets, pending):
    """The answer after a game, and the state that was saved."""
    state = {'profile': {'program_tickets': tickets, 'pending_xp': pending, 'program_tier_claims': []}}
    saved = []
    with patch.object(server, 'load_state', return_value=state), \
            patch.object(server, 'save_state', side_effect=lambda s: saved.append(copy.deepcopy(s)) or True), \
            patch.object(server, 'effective_season_path', return_value=SEASON):
        post = ET.fromstring(server.view_post_game('{}')).find('post_game')
    return post, saved[-1]


def page(tickets, pending):
    post, state = answer(tickets, pending)
    return post.find('program'), state['profile']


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


class RewardsJustReached(unittest.TestCase):
    """The Rewards window names the cards and packs of the levels this game reached: xp_reward lists only what is to come."""

    def test_a_pack_just_reached_is_named_once(self):
        post, state = answer(9500, 600)      # level 5 at 10,000 is a pack
        (row,) = post.findall('rewards/reward')
        self.assertEqual((row.get('name'), row.get('source_name')), (server.program_pack_fields(510001)['name'], 'Level 5'))
        self.assertEqual(list(state['pack_shop']['owned_packs'].values()), [510001])     # and it is really there
        self.assertEqual(answer(10100, 0)[0].findall('rewards/reward'), [])              # the next game says nothing of it

    def test_a_card_just_reached_is_named(self):
        card = {'item_id': 7, 'name': 'Somebody', 'uuid': 'c' * 32, 'display_position': 'CF'}
        row = lambda card, quantity, *, tag: ET.Element(tag, uuid=card['uuid'], name=card['name'], quantity=str(quantity))
        tiers = tuple(t._replace(card=card, stubs=0) if t.level == 3 else t for t in SEASON.tiers)
        with patch.object(sys.modules[__name__], 'SEASON', SEASON._replace(tiers=tiers)), \
                patch.object(server, 'program_card_item', side_effect=row):      # what a card's row holds is tested elsewhere
            (row,) = answer(4900, 200)[0].findall('rewards/reward')
        self.assertEqual((row.get('uuid'), row.get('name'), row.get('quantity')), (card['uuid'], card['name'], '1'))

    def test_stubs_and_no_new_level_name_nothing(self):
        for tickets, pending in ((2000, 1000), (3000, 500), (97500, 5000)):      # level 2 pays Stubs
            with self.subTest(tickets=tickets):
                self.assertEqual(answer(tickets, pending)[0].findall('rewards/reward'), [])


class OtherProgramRewards(unittest.TestCase):
    def setUp(self):
        self.state = {'profile': {'program_tickets': 9500, 'pending_xp': 600}}
        self.card = dict(item_id=7, uuid='c' * 32, name='Player', display_position='CF')
        self.program = dict(id=1, name='Summer & Fall', total_points=10,
                            stages=[dict(goals=[dict(mission_id=2, points=10)])], tiers=[
                                dict(threshold=1, reward=dict(kind='stubs', amount=50)),
                                dict(threshold=5, reward=dict(kind='card', item_id=7, uuid=self.card['uuid'])),
                                dict(threshold=10, reward=dict(kind='pack', product_id=510005))])
        self.content = SimpleNamespace(programs={1: self.program}, missions={2: dict(id=2, target=1, shows_in=['program'])},
                                       team_affinity={})
        for name, value in dict(
                active_title_content=self.content,
                effective_season_path=SEASON, decode_summary_record=dict(game_type='ARENA', sub_mode=3),
                cpu_upload_win=True, mission_game_credits={'2': 1}, settle_parallel_pxp=([], {}),
                affinity_upload_clubs=[], migrate_local_team=None, remember_summary_upload=None,
                card_by_id=self.card, player_art={'override': {7: ('ART7', 7)}}, choice_pack_products={}).items():
            mock = patch.object(server, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        for mock in (patch.object(server, 'load_state', side_effect=lambda **kw: json.loads(json.dumps(self.state))),
                     patch.object(server, 'save_state', side_effect=self.save)):
            mock.start()
            self.addCleanup(mock.stop)
        face = patch.object(server, 'program_card_item', side_effect=lambda card, quantity, tag:
                            ET.Element(tag, name=card['name'], quantity=str(quantity)))
        face.start()
        self.addCleanup(face.stop)

    def save(self, state):
        self.state = json.loads(json.dumps(state))
        return True

    def rewards(self):
        return ET.fromstring(server.view_post_game('{}')).findall('post_game/rewards/reward')

    def test_finished_game_names_paid_rewards_once_after_xp(self):
        server.game_create('{}', b'game')
        server.game_create('{}', b'game')
        rows = self.rewards()
        self.assertEqual([r.get('source_name') for r in rows], ['Level 5', 'Summer & Fall', 'Summer & Fall'])
        self.assertEqual(rows[1].get('name'), 'Player')
        self.assertEqual(rows[2].get('item_id'), '510005')
        self.assertEqual(self.rewards(), [])
        shop = self.state['pack_shop']
        self.assertEqual(shop['gained_cards'], {self.card['uuid']: 1})
        self.assertEqual(list(shop['owned_packs'].values()), [510005, 510001])
        self.assertEqual(self.state['profile']['stubs'], 50 + server.STUBS_PER_GAME + sum(t.stubs for t in SEASON.tiers[:5]))

    def test_parallel_packs_use_the_actual_draw_and_share_the_eight_row_limit(self):
        self.program['parallel_goals'] = True
        self.program['tiers'] = [dict(threshold=1, reward=dict(kind='pack', products=[510001, 510005], quantity=9))]
        with patch.object(server.PACK_RANDOM, 'choice', return_value=510005) as draw:
            server.game_create('{}', b'game')
            rows = self.rewards()
        self.assertEqual(draw.call_count, 9)
        self.assertEqual([r.get('item_id') for r in rows], ['510001'] + ['510005'] * 7)
        self.assertEqual(list(self.state['pack_shop']['owned_packs'].values()), [510005] * 9 + [510001])
        self.assertEqual(self.rewards(), [])

    def test_affinity_uses_the_division_and_season(self):
        track = SimpleNamespace(id=server.AFFINITY_PROGRAM_BASE, division=0, season=5, revised=0, choices={},
                                groups={'tasks': [SimpleNamespace(id=2, kind='voucher', target=1, ta=10)]},
                                tiers=[dict(ta=10, reward='show', quantity=2)])
        self.content.team_affinity = {track.id: track}
        self.content.programs.clear()
        self.state['profile']['pending_xp'] = 0
        with patch.object(server, 'seasonal_affinity_appearances', return_value=[(7, self.card, {}, 1)]), \
                patch.object(server, 'affinity_task_units', return_value=1):
            server.game_create('{}', b'game')
        self.assertEqual([r.get('source_name') for r in self.rewards()], ['AL East - Season 5'] * 2)
        self.assertEqual(self.rewards(), [])

    def test_conquest_completion_names_the_goal_and_linked_program(self):
        self.state['profile']['pending_xp'] = 0
        self.program['tiers'] = self.program['tiers'][-1:]
        goal = SimpleNamespace(id=1, metric='strongholds', target=2, stubs=0, xp=0, pack=510001)
        board = dict(name='Test Map', start=1, strongholds=[2], cells={1: [], 2: []}, completion=1,
                     goals=[goal], program_credit=dict(program_id=1, mission_ids=[2]))
        record = dict(uuid='game', conquest_challenge_id=3, outcome='FINISHED',
                      ids=dict(home=1, away=server.DD_TEAM_ID), totals=dict(home=dict(runs=0), away=dict(runs=1)))
        battle = {'uuid': 'game', 'from': 1, 'to': 2, 'revision': 0, 'skill_level': 0,
                  'upload': dict(record=record, digest='test', affinity_clubs=[])}
        run = dict(challenge_id=3, pending=battle, cells={'1': [server.CQ_MINE, 2], '2': [1, 1]},
                   revision=0, cycle=1, turn=1, phase=1, pool=0, progress={}, claimed=[], notices=[], receipts={})
        with patch.object(server, 'conquest_map', return_value=board), \
                patch.object(server, 'conquest_opponent', return_value=1):
            server.conquest_settle(self.state, run)
        self.assertEqual([r.get('source_name') for r in self.rewards()], ['Test Map', 'Summer & Fall'])
        self.assertEqual(self.rewards(), [])

    def test_missing_card_pays_stubs_without_a_row(self):
        self.state['profile']['pending_xp'] = 0
        self.program['tiers'] = self.program['tiers'][:2]
        with patch.object(server, 'card_by_id', return_value=None):
            server.game_create('{}', b'game')
        self.assertEqual(self.rewards(), [])
        self.assertEqual(self.state['profile']['owed_rewards'], [dict(program=1, threshold=5)])


if __name__ == '__main__':
    unittest.main()
