import asyncio
import unittest
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pvp_match as pm


GAME = 'ab' * 16
OLDER = 'cd' * 16
TIMEOUT = (0, {'error': {'code': 'TimeoutError'}})
MALFORMED = (0, {'error': {'code': 'invalid_response'}})
MATCHED = (200, {'state': 'matched'})
STORED = (200, {'stored': True})
PEER = (200, {'peer_squad': {'view_sha256': 'peer'}})
READY = (200, {'peer_ready': True})


def settings_record():
    record = bytearray(pm.RECORD_SIZE)
    for offset, count in ((0, 20), (41, 20), (62, 5), (83, 7), (116, 5), (137, 7)):
        record[offset] = count
    return bytes(record)


def config(**kwargs):
    return pm.Config(('127.0.0.1', 1), {'title': pm.TITLE, 'version': pm.VERSION, 'build': 'b',
                                        'data_hash': 'a' * 64}, 'HomeCopy', '127.0.0.1',
                     b'', '127.0.0.1', 10000, board=pm.FixtureBoard(),
                     game_control=pm.GameControlBoard(), **kwargs)


class DeadlineSplit(unittest.IsolatedAsyncioTestCase):
    def test_connect_and_reply_get_separate_deadlines(self):
        client = pm.PairingClient('127.0.0.1', 1)
        clock = SimpleNamespace(now=0.0)
        sock = SimpleNamespace(close=lambda: None)

        def connect(deadline):
            self.assertEqual(deadline, 10.0)
            clock.now = 9.5
            return SimpleNamespace(sock=sock, request=send, close=lambda: None)

        def send(*args, **kwargs):
            clock.now += 4.5

        class Reply(BytesIO):
            length = None
            status = 200

            def begin(self):
                pass

        with patch.object(client, 'connect', connect), \
                patch.object(pm, 'time', SimpleNamespace(monotonic=lambda: clock.now)), \
                patch.object(pm.http.client, 'HTTPResponse', return_value=closing(Reply(b'{}'))):
            self.assertEqual(client.health(), (200, {}))
        self.assertEqual(clock.now, 14.0)

    async def test_shutdown_calls_use_a_single_short_deadline(self):
        cfg = config()
        matcher = pm.Matcher(cfg, None, self.fail)
        cfg.shutting_down = True
        budgets = []

        def connect(deadline):
            budgets.append(deadline)
            raise TimeoutError()

        with patch.object(matcher.client, 'connect', connect), \
                patch.object(pm, 'time', SimpleNamespace(monotonic=lambda: 100.0)):
            self.assertEqual((await matcher.call('health'))[0], 0)
        self.assertEqual(budgets, [104.0])
        self.assertIsNone(matcher.client.timeout)


class PairingFixture:
    def setUp(self):
        self.now = 1000.0
        self.calls, self.pauses, self.lines, self.sent = [], [], [], []
        clock = patch.object(pm, 'time', SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            self.pauses.append(seconds)
            self.now += seconds
            await real_sleep(0)

        pacing = patch.object(pm.asyncio, 'sleep', sleep)
        pacing.start()
        self.addCleanup(pacing.stop)

    def matcher(self, script, cost=0):
        cfg = config(fixtures=False)
        cfg.dd_freeze = lambda: ({'view_sha256': 'own'}, 'own squad')
        cfg.dd_restore = lambda snapshot: ('peer squad', snapshot['view_sha256'])
        cfg.dd_bind = lambda *args: args

        async def send(*args):
            self.sent.append(args)

        matcher = pm.Matcher(cfg, send, self.lines.append)
        matcher.game = (GAME, 'token', 'host')

        def method(what):
            def respond(*args):
                self.calls.append(what)
                self.now += cost
                replies = script[what]
                return replies.pop(0) if len(replies) > 1 else replies[0]
            return respond

        matcher.client = SimpleNamespace(**{what: method(what) for what in script})
        return matcher


class ScriptedPairing(PairingFixture, unittest.IsolatedAsyncioTestCase):
    async def test_squad_upload_download_and_ready_retry_after_transient_errors(self):
        matcher = self.matcher({
            'put_squad': [TIMEOUT, TIMEOUT, STORED],
            'peer_squad': [(429, {}), (503, {}), (200, {'peer_squad': None}), PEER],
            'ready_squad': [TIMEOUT, (200, {'peer_ready': False}), READY],
            'heartbeat': [MATCHED],
        })
        await matcher.exchange_dd_squads(GAME, 'join', {'mode': 'dd_casual', 'team2': 7})
        self.assertEqual(matcher.dd_match, ('own squad', ('peer squad', 'peer'), 'host',
                                           pm.player_word(GAME, 'join'), 'dd_casual', 7))
        calls = [what for what in self.calls if what != 'heartbeat']
        self.assertEqual(calls, ['put_squad'] * 3 + ['peer_squad'] * 4 + ['ready_squad'] * 3)
        self.assertEqual(self.pauses, [1.0, 2.0, 4.0, 4.0, 2.0, 4.0, 2.0])

    async def test_squad_exchange_retries_past_the_old_limit_and_heartbeats(self):
        matcher = self.matcher({'put_squad': [TIMEOUT] * 6 + [STORED], 'peer_squad': [PEER],
                                'ready_squad': [READY], 'heartbeat': [MATCHED]}, cost=2)
        await matcher.exchange_dd_squads(GAME, 'join', {'mode': 'dd_casual'})
        self.assertIsNotNone(matcher.dd_match)
        self.assertLess(18, self.now - 1000)
        self.assertLess(self.now - 1000, 45)
        self.assertIn('heartbeat', self.calls)

    async def test_invalid_replies_and_refusals_end_the_exchange(self):
        for reply in (MALFORMED, (409, {}), (200, {})):
            with self.subTest(reply=reply):
                matcher = self.matcher({'put_squad': [reply]})
                with self.assertRaisesRegex(ValueError, 'DD snapshot upload failed'):
                    await matcher.exchange_dd_squads(GAME, 'join', {'mode': 'dd_casual'})
        self.assertEqual(self.calls, ['put_squad'] * 3)
        self.assertEqual(self.pauses, [])

    async def test_confirmation_retries_before_the_game_gets_its_match_result(self):
        matcher = self.matcher({'put_squad': [STORED], 'peer_squad': [PEER],
                                'ready_squad': [READY], 'heartbeat': [TIMEOUT, (503, {}), MATCHED]})

        async def offer(*args):
            return object()

        matcher.offer_fixture = offer
        self.assertTrue(await matcher.found({'mode': 'dd_casual'}, GAME, 'join', 'Peer',
                                            (1, 2, settings_record())))
        self.assertEqual(self.calls[-3:], ['heartbeat'] * 3)
        self.assertEqual(self.pauses, [1.0, 2.0])
        self.assertEqual(len(self.sent), 1)

    async def test_unanswered_search_rounds_back_off_and_recover(self):
        matcher = self.matcher({'join_quick': [TIMEOUT] * 4 + [(200, {})]})

        async def joined(*args):
            self.calls.append('joined')

        matcher.joined = joined
        await matcher._search({'mode': 'online_rated', 'team': 1, 'pitcher': 2,
                               'fixed': bytes(pm.H2H_FIXED), 'record': settings_record()}, matcher.cfg.identity)
        self.assertEqual(self.pauses, [2.0, 4.0, 8.0, 8.0])
        self.assertEqual(self.calls, ['join_quick'] * 5 + ['joined'])

    async def test_known_unanswered_join_only_retries_if_its_game_is_still_open(self):
        for still_open in (True, False):
            with self.subTest(still_open=still_open):
                self.calls.clear()
                games = [{'game_id': OLDER}] if still_open else [{'game_id': GAME}]
                matcher = self.matcher({'join_game': [TIMEOUT, (200, {})],
                                        'list_games': [(200, {'games': games})]})
                status, _ = await matcher.join_older(matcher.cfg.identity, OLDER)
                self.assertEqual(status, 200 if still_open else 0)
                self.assertEqual(self.calls, ['join_game', 'list_games'] + ['join_game'] * still_open)
