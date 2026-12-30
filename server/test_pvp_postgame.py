import asyncio
import struct
import unittest
from unittest.mock import patch

import olserver as ol
import pvp_match as pm
from test_pvp_slow_link import GAME, config


def score(outcome, *, home=1, away=0, scheduled=1, home_outs=3, away_outs=2, full_innings=None):
    return {
        'outcome': outcome, 'scheduled': scheduled,
        'totals': {'home': {'runs': home, 'hits': home}, 'away': {'runs': away, 'hits': away}},
        'pitching_outs': {'home': home_outs, 'away': away_outs},
        'full_line_score_innings': full_innings,
    }


def score_bytes(record, *, game_type='EXHIBITION', game_id=GAME, sub_mode=0, players=(0, 0), teams=(8, 7)):
    w = ol.Writer().string(game_type).string(record['outcome']).string(game_id)
    w.u32(0).u32(sub_mode).u64(0).string('').raw(bytes(28))
    for player in players:
        w.u8(3).u64(player).raw(bytes(16))
    w.u32(teams[0]).u32(teams[1]).raw(bytes(8)).u32(record['scheduled']).raw(bytes(8))
    for side in ol.SUMMARY_SIDES:
        totals = record['totals'][side]
        words = [0] * 35
        words[0], words[7], words[22] = totals['hits'], totals['runs'], record['pitching_outs'][side] // 3
        words[ol.TEAM_STAT_WORDS['errors']] = record.get('fielding_errors', {}).get(side, 0)
        w.raw(struct.pack('<35I', *words))
    w.u8(26).raw(bytes(104)).string(record.get('log', ''))
    for _side in ol.SUMMARY_SIDES:
        w.raw(bytes(8)).u8(5).raw(bytes(20)).u8(7).raw(bytes(32))
    for _ in range(3):
        w.string('').raw(bytes(12))
    for team in teams:
        w.string('').u32(team).raw(bytes(8))
        for _ in range(3):
            w.u8(9).raw(bytes(36))
        w.raw(bytes(4 + 24 + 8 + 4)).string('').raw(bytes(20 + 4))
    w.raw(bytes(41))
    for side in ol.SUMMARY_SIDES:
        pitching = bytearray(66)
        struct.pack_into('<h', pitching, 2 * ol.CARD_PITCHING_WORDS['pitching_outs'],
                         record['pitching_outs'][side])
        # Rated rows need no card IDs to prove a final score.
        w.u32(1).raw(bytes(55)).string('').raw(bytes(63)).raw(pitching).string('')
    return bytes(w.b)


class Completion(unittest.TestCase):
    def test_departure_promotes_only_a_provably_decided_game(self):
        for expected, changes in (
            ('finished', {}),
            ('finished', {'away_outs': 0}),
            ('finished', {'home': 0, 'away': 1, 'away_outs': 3, 'full_innings': 1}),
            ('finished', {'home_outs': 6, 'away_outs': 4}),
            ('disconnected_on', {'home_outs': 2, 'away_outs': 0}),
            ('disconnected_on', {'scheduled': 3}),
            ('disconnected_on', {'home': 1, 'away': 1, 'away_outs': 3}),
            ('disconnected_on', {'home': 0, 'away': 1}),
            ('disconnected_on', {'home': 0, 'away': 1, 'away_outs': 3}),
            ('disconnected_on', {'home_outs': 6, 'away_outs': 2}),
            ('disconnected_on', {'away_outs': None}),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(pm.result_report(score('DISCONNECTED_ON', **changes), 'away')['reason'], expected)
        self.assertEqual(pm.result_report(score('QUIT_ON'), 'away')['reason'], 'finished')
        self.assertEqual(pm.result_report(score('QUIT'), 'away')['reason'], 'quit')

    def test_exact_outs_come_from_the_compact_tails_without_card_attribution(self):
        data = score_bytes(score('DISCONNECTED_ON'))
        record = ol.decode_summary_record(data, include_outs=True)
        self.assertEqual(record['pitching_outs'], {'home': 3, 'away': 2})
        self.assertNotIn('stats', record)
        self.assertEqual(pm.result_report(record, 'away')['reason'], 'finished')
        short = ol.decode_summary_record(data[:-1], include_outs=True)
        self.assertFalse(short.get('pitching_outs'))
        self.assertEqual(pm.result_report(short, 'away')['reason'], 'disconnected_on')

    def test_equal_outs_alone_cannot_certify_an_away_lead_in_extras(self):
        record = score('DISCONNECTED_ON', home=0, away=1, away_outs=3)
        record['log'] = ('Inning 1:^n^Stars batting. Play.^n^Runs: 1 Hits: 1 Walks: 0 Errors: 0 Pitches: 1'
                         '^n^Stars batting. Play.^n^Runs: 0 Hits: 0 Walks: 0 Errors: 0 Pitches: 1')
        resolved = ol.decode_summary_record(score_bytes(record), include_outs=True)
        self.assertEqual(resolved['full_line_score_innings'], 1)
        self.assertEqual(pm.result_report(resolved, 'away')['reason'], 'finished')
        record['log'] += '^n^Inning 2:^n^Stars batting. A run scores before the first out.'
        record['totals']['away'] = {'runs': 2, 'hits': 2}
        still_playing = ol.decode_summary_record(score_bytes(record), include_outs=True)
        self.assertEqual(pm.result_report(still_playing, 'away')['reason'], 'disconnected_on')


class PostgameLinger(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = config(control=pm.CONTROL_STOCK)
        self.matcher = pm.Matcher(self.cfg, None, lambda _line: None)
        self.matcher.game = (GAME, 'token', 'host')
        self.cfg.game_control.register(GAME, 'host', 'Home', 'Away', owner=self.matcher)
        self.cfg.board.publish(GAME, 'host', {'host': '127.0.0.1', 'port': 34500, 'credential': 'test'})
        self.matcher.fixture_id = GAME
        self.reports = []
        self.peer = False
        self.loop = asyncio.get_running_loop()
        self.loop.slow_callback_duration = 100
        self.start = self.loop.time()
        self.clock = self.start
        timing = patch.object(self.loop, 'time', lambda: self.clock)
        timing.start()
        self.addCleanup(timing.stop)

        async def call(what, *_args):
            if what == 'report_result':
                self.reports.append(_args[-1])
            return 200, {'settlement': {'status': 'agreed', 'winner': 'home'} if self.peer
                         else {'status': 'pending'}}

        self.matcher.call = call

    async def asyncTearDown(self):
        if self.matcher.fixture_id:
            handle = self.cfg.game_control.matches[GAME].get('release_handle')
            if handle is not None:
                handle.cancel()
        tasks = [task for task in (self.matcher.settling, *self.matcher.casual_watches.values())
                 if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def tick(self, seconds):
        self.clock += seconds
        for _ in range(8):
            await asyncio.sleep(0)

    async def test_finished_report_is_immediate_and_fixture_survives_45_seconds(self):
        board = self.cfg.game_control
        # A long presentation before control closes must not consume the grace period.
        await self.tick(75)
        await board.game_over(GAME, score('FINISHED'))
        self.assertEqual([report['reason'] for report in self.reports], ['finished'])
        self.matcher.result_sent = True
        await self.matcher.close()
        self.assertEqual(self.matcher.game, (GAME, 'token', 'host'))
        await board.game_over(GAME, score('FINISHED'))
        self.assertEqual(len(self.reports), 1)
        await self.tick(44)
        self.assertIsNotNone(self.cfg.board.current)
        self.assertFalse(board.matches[GAME]['closed'])
        await self.tick(2)
        self.assertIsNone(self.cfg.board.current)
        self.assertTrue(board.matches[GAME]['closed'])

    async def test_agreement_releases_the_fixture_early(self):
        await self.cfg.game_control.game_over(GAME, score('DISCONNECTED_ON'))
        self.assertEqual(self.reports[0]['reason'], 'finished')
        self.peer = True
        await self.tick(0)
        await self.tick(3)
        self.assertIsNone(self.cfg.board.current)
        self.assertIn(GAME, self.matcher.settled)

    async def test_a_midgame_departure_releases_without_the_grace_period(self):
        await self.cfg.game_control.game_over(GAME, score('DISCONNECTED_ON', home_outs=1, away_outs=0))
        self.assertEqual(self.reports[0]['reason'], 'disconnected_on')
        self.assertIsNone(self.cfg.board.current)
