"""Conquest games count for the seasonal Team Affinity missions. Every value here is made up."""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server

ITEM = 990001
CLUB = 2
CARD = dict(item_id=ITEM, uuid='00000000000000000000000000990001', roster_player_id=1, name='Test Batter',
            team_id=CLUB, team_short_name='NYY', display_position='CF', is_hitter=True, ovr=80,
            rarity='Gold', series='Live', quantity=1)


@unittest.skipUnless(server.active_title_content().team_affinity, 'the active content has no seasonal Team Affinity')
class ConquestAffinityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.path.write_text(json.dumps({'profile': {'stubs': 0}, 'squad': {'lineup': [[ITEM, 8]]}}), encoding='utf-8')
        self.records = {}
        for item in (patch.object(server, 'STATE_FILE', str(self.path)),
                     patch.object(server, '_affinity_lineup', None),
                     patch.object(server, '_summary_setup', None),
                     patch.object(server, 'all_cards', return_value=[CARD]),
                     patch.object(server, 'cards', side_effect=lambda state=None: [CARD]),
                     patch.object(server, 'affinity_upload_clubs', return_value=[]),
                     patch.object(server, 'decode_line_score', side_effect=ValueError('not part of this test')),
                     patch.object(server, 'mini_game_mode', return_value=8),
                     patch.object(server, 'decode_summary_record',
                                  side_effect=lambda data, **_: copy.deepcopy(self.records[bytes(data)]))):
            item.start()
            self.addCleanup(item.stop)
        self.task = next(task for track in server.active_title_content().team_affinity.values()
                         for tasks in track.groups.values() for task in tasks
                         if task.kind == 'PXP' and task.club == CLUB)

    def request(self, name, query=None, data=None):
        wire, _ = server.reply_body(name, 'empty', json.dumps(query or {}), data)
        root = ET.fromstring(wire)
        self.assertEqual(root.findtext('status/id'), '0', wire)

    def stage(self, *, outcome='FINISHED', won=True):
        """Prepare one battle on map 101 and return its fight request and its upload."""
        self.request('arena_quests.view')
        self.request('arena_quests.attack_empty', {'hex_id_from': 107, 'hex_id_to': 108})
        self.request('arena_quests.challenge_team_view', {'terr_id_from': 108, 'terr_id_to': 109})
        self.request('game_option.view', {'game_type': 'ARENACONQ'})
        run = server.load_state()['conquest']
        data = b'conquest-upload'
        self.records[data] = {
            'uuid': 'test-game', 'game_type': 'ARENA', 'sub_mode': 8, 'scheduled': 3, 'outcome': outcome,
            'conquest_challenge_id': run['challenge_id'], 'log': '',
            'ids': {'home': server.conquest_opponent(run, 108, 109), 'away': server.DD_TEAM_ID},
            'players': {'home': 4, 'away': server.ACCOUNT_ID},
            'totals': {'home': {'runs': 0 if won else 2, 'hits': 0, 'errors': 0},
                       'away': {'runs': 1, 'hits': 1, 'errors': 0}},
            'stats': {'home': {'team': {}, 'cards': {}},
                      'away': {'team': {}, 'cards': {ITEM: {'batting': dict(
                          dict.fromkeys(server.PXP_CARD_FIELDS, 0), plate_appearances=9, hits=1, home_runs=1)}}}}}
        return dict(terr_from=108, terr_id=109, uuid='test-game', skill_level=0, action=1), data

    def units(self):
        """PXP thirds that count for the club's Team Build mission."""
        tracks = server.load_state().get('team_affinity', {}).get('tracks', {})
        return sum(row.get('units', {}).get(str(self.task.id), 0) for row in tracks.values())

    def earned(self):
        rows = server.load_state().get('parallel_xp', {}).get('cards', {})
        return rows.get(CARD['uuid'], {}).get('xp', 0)

    def play(self, upload_first, **result):
        fight, data = self.stage(**result)
        steps = [lambda: self.request('mlb_game.create', data=data), lambda: self.request('arena_quests.fight', fight)]
        if not upload_first:
            steps.reverse()
        steps[0]()
        self.assertEqual((self.units(), self.earned()), (0, 0), 'paid before the battle was settled')
        steps[1]()
        return fight, data

    def test_both_orders_credit_the_club_once(self):
        fresh = self.path.read_bytes()
        for upload_first in (True, False):
            with self.subTest(upload_first=upload_first):
                self.path.write_bytes(fresh)
                fight, data = self.play(upload_first)
                self.assertGreater(self.earned(), 0)
                seasons = sum(any(task.id == self.task.id for tasks in track.groups.values() for task in tasks)
                              for track in server.active_title_content().team_affinity.values())
                self.assertEqual(self.units(), 3 * self.earned() * seasons)
                settled = self.path.read_bytes()
                self.request('mlb_game.create', data=data)
                self.request('arena_quests.fight', fight)
                self.assertEqual(self.path.read_bytes(), settled)

    def test_the_stat_lines_leave_the_save_after_the_payout(self):
        self.play(True)
        self.assertNotIn('affinity_lines', self.path.read_text(encoding='utf-8'))

    def test_a_game_that_was_quit_gives_nothing(self):
        self.play(True, outcome='QUIT')
        self.assertEqual((self.units(), self.earned()), (0, 0))

    def test_an_upload_staged_by_an_older_server_still_settles(self):
        fight, data = self.stage()
        self.request('mlb_game.create', data=data)
        state = server.load_state()
        state['conquest']['pending']['upload'].pop('affinity_lines')
        server.save_state(state)
        self.request('arena_quests.fight', fight)
        self.assertIsNone(server.load_state()['conquest']['pending'])
        self.assertGreater(self.earned(), 0)
        self.assertEqual(self.units(), 0)


if __name__ == '__main__':
    unittest.main()
