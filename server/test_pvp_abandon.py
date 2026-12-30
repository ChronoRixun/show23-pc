import asyncio
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import olserver as ol
import pvp_match as pm
from test_pvp_postgame import score, score_bytes
from test_pvp_slow_link import GAME, OLDER, config


def request(game_id=GAME):
    return pm.endpoint('127.0.0.1', 10000) + bytes.fromhex(game_id)


def info(outcome):
    return bytes.fromhex(GAME) + score_bytes(score(outcome))


class AbandonRule(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000.0
        clock = patch.object(pm, 'time', SimpleNamespace(monotonic=lambda: self.now, time=lambda: 12345.6))
        clock.start()
        self.addCleanup(clock.stop)
        self.lines = []
        self.cfg = config(control=pm.CONTROL_STOCK)
        self.board = self.cfg.game_control
        self.board.clock = lambda: self.now
        self.matcher = pm.Matcher(self.cfg, None, self.lines.append)
        self.matcher.game = (GAME, 'token', 'host')
        self.board.register(GAME, 'host', 'Home', 'Away', owner=self.matcher)

    def start(self, game_id=GAME):
        answers, _ = self.board.answers('olGameRequestSession', request(game_id))
        self.assertEqual(answers[0][0], 'olGameSession')

    async def test_a_silent_match_ignores_its_late_final_and_does_not_settle(self):
        self.start()
        self.now += 599
        self.assertFalse(self.board.check_progress(GAME))
        self.now += 1
        self.assertTrue(self.board.check_progress(GAME))
        self.assertFalse(self.board.check_progress(GAME))
        self.assertFalse(self.board.score_progress(GAME, info('FINISHED')))
        self.assertEqual(self.board.match_status()['match'], GAME[:8])
        self.assertEqual(self.board.match_status()['mode'], 'online_rated')
        self.assertEqual(self.board.match_status()['since'], 12345)

        async def unexpected(*args):
            self.fail(f'abandoned match called the pairing service: {args[0]}')

        self.matcher.call = unexpected
        self.cfg.on_settled = lambda view: self.fail('abandoned match was recorded')
        await self.board.game_over(GAME, None)
        self.assertIsNone(self.matcher.settling)
        self.assertTrue(self.board.matches[GAME]['closed'])
        self.board.register(OLDER, 'host', 'Home', 'Away', owner=self.matcher)
        self.start(OLDER)
        self.assertEqual(self.board.match_status(), {'state': 'none'})

    async def test_scoreinfo_refreshes_the_clock_but_a_foreign_session_does_not(self):
        self.start()
        for _ in range(5):
            self.now += 300
            self.assertTrue(self.board.score_progress(GAME, info('IN_PROGRESS')))
        self.now += 599
        self.assertFalse(self.board.score_progress(GAME, bytes.fromhex(OLDER) + b'score'))
        self.now += 1
        self.assertTrue(self.board.check_progress(GAME))

    async def test_unopened_and_terminal_matches_do_not_abandon(self):
        self.now += 1000
        self.assertFalse(self.board.check_progress(GAME))
        self.start()
        self.board.matches[GAME]['score'] = score('FINISHED')
        self.now += 600
        self.assertFalse(self.board.check_progress(GAME))


class AbandonOverTheWire(unittest.IsolatedAsyncioTestCase):
    async def test_control_stream_with_zero_ping_abandons_and_discards_late_xp(self):
        cfg = config(control=pm.CONTROL_STOCK)
        matcher = pm.Matcher(cfg, None, lambda _line: None)
        matcher.game = (GAME, 'token', 'host')
        cfg.game_control.register(GAME, 'host', 'Home', 'Away', owner=matcher)
        state = {'profile': {'xp': 0}}
        handled = asyncio.Event()

        async def control(reader, writer):
            try:
                await ol.handle(reader, writer, lambda _line: None, {'ping': 0})
            finally:
                handled.set()

        async def status(server):
            reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
            try:
                writer.write(b'GET /__pvp/match HTTP/1.1\r\nHost: localhost\r\n\r\n')
                await writer.drain()
                header = await reader.readuntil(b'\r\n\r\n')
                length = next(int(line.split(b':', 1)[1]) for line in header.split(b'\r\n')
                              if line.startswith(b'Content-Length:'))
                return json.loads(await reader.readexactly(length))
            finally:
                writer.close()
                await writer.wait_closed()

        async def abandoned_status(server):
            while (current := await status(server)).get('state') != 'abandoned':
                await asyncio.sleep(0.01)
            return current

        web = await asyncio.start_server(lambda r, w: ol.handle_web(r, w, lambda _line: None), '127.0.0.1', 0)
        server = await asyncio.start_server(control, '127.0.0.1', 0)
        with patch.object(pm, 'PVP_ABANDON_SECONDS', 0.08, create=True), \
                patch.object(pm, 'PVP_ABANDON_CHECK_SECONDS', 0.01, create=True), \
                patch.object(ol, 'pvp_setup', return_value=(pm, cfg)), \
                patch.object(ol, 'load_state', return_value=state), \
                patch.object(ol, 'save_state'), patch.object(ol, 'live_module', return_value=None):
            async with server, web:
                reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
                try:
                    writer.write(ol.chunk(ol.frame('olGameRequestSession', request())))
                    await writer.drain()
                    await asyncio.wait_for(ol.read_chunk(reader), 1)
                    current = await status(web)
                    self.assertEqual(current, {'state': 'none'})
                    current = await asyncio.wait_for(abandoned_status(web), 1)
                    self.assertIn('Press Stop', current['message'])
                    writer.write(ol.chunk(ol.frame('olGameScoreInfo', info('FINISHED'))))
                    grant = struct.pack('<IIQ', 1, 2, 1000) + bytes(6 + 16)
                    writer.write(ol.chunk(ol.frame('olUniversalProfileXPGrantMultipleEvent', grant)))
                    await writer.drain()
                    while True:
                        _, data = await asyncio.wait_for(ol.read_chunk(reader), 1)
                        if struct.unpack_from('<I', data, 4)[0] == ol.IDS['olUniversalProfileXPGrantEventResponse']:
                            break
                    self.assertEqual(state['profile'].get('pending_xp', 0), 0)
                    self.assertIsNone(cfg.game_control.matches[GAME].get('score'))
                finally:
                    writer.close()
                    await writer.wait_closed()
                    await asyncio.wait_for(handled.wait(), 1)
                    if ol._h2h_tasks:
                        await asyncio.gather(*tuple(ol._h2h_tasks))
        self.assertIsNone(matcher.settling)
        self.assertEqual(state.get('h2h', {}), {})
