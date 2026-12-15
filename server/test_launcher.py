"""Launcher arguments with disposable profiles and synthetic loopback traffic."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import olserver as ol
import pvp_match as pm
from test_pvp_abandon import request
from test_pvp_postgame import score, score_bytes
from test_pvp_slow_link import GAME, config


class Launcher(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stop = self.root / 'stop = requested'
        self.logs = []
        server = self.server = ol.load_adjacent('olserver')
        server.WORK = server.LOGDIR = str(self.root)
        server.STATE_FILE = str(self.root / 'state.json')
        server.PORT = server.WEB_PORT = 0
        server.gen_certs = Mock()
        server.server_context = lambda: None
        server.active_title_content = ol.active_title_content
        server.effective_season_path = lambda: server.SeasonPath('', (), ())
        server.build_content = server.prepare_disc_roster = lambda log: None
        server.cards = lambda: []
        server.Log = lambda path: self.logs.append
        server.STOP_FILE_POLL = 0.01
        server.SETTLE_STOP_WAIT = 0.3
        self.cfg = config(control=pm.CONTROL_STOCK)
        server._pvp.update(module=pm, config=self.cfg)

    def launch(self, ready, *options):
        # Run main with both real listeners on ephemeral ports. A missed stop must fail fast.
        original_run, serve = asyncio.run, self.server.serve

        async def start(*args):
            listener = await serve(*args)
            self.listener = listener
            self.address = listener.sockets[0].getsockname()
            self.listening.set()
            return listener

        async def session(coro):
            self.listening = asyncio.Event()

            async def client():
                await self.listening.wait()
                await ready()

            await asyncio.gather(coro, client())

        self.server.serve = start
        with (patch.object(sys, 'argv', ['olserver.py', 'run', *options]),
              patch.object(asyncio, 'run', lambda coro: original_run(asyncio.wait_for(session(coro), 2))),
              patch.object(pm, 'SETTLE_POLL', 0.01)):
            self.server.main()

    def test_leftover_removed_before_listening(self):
        if os.name == 'nt':
            self.stop = Path('\\\\?\\' + str(self.root)) / ('x' * 160) / ('y' * 100) / self.stop.name
            self.stop.parent.mkdir(parents=True)
        self.stop.write_bytes(b'old')

        async def ready():
            self.assertFalse(self.stop.exists())
            await asyncio.sleep(0.03)
            self.assertFalse(self.cfg.shutting_down)
            self.stop.touch()

        self.launch(ready, f'--stop-file={self.stop}')

    def test_idle_stop_exits_promptly(self):
        async def ready():
            await asyncio.sleep(0.03)
            self.start = time.monotonic()
            self.stop.write_bytes(b'\xff')

        self.launch(ready, f'--stop-file={self.stop}')
        self.assertLess(time.monotonic() - self.start, 1)

    def test_stop_requires_one_absolute_path_on_run_only(self):
        option = f'--stop-file={self.stop}'
        self.stop.touch()
        for args in (['gen-certs', option], ['run', '--stop-file=relative'], ['run', '--stop-file='],
                     ['run', '--stop-file', str(self.stop)], ['run', option, option]):
            with self.subTest(args=args), patch.object(sys, 'argv', ['olserver.py', *args]):
                with patch.object(self.server, 'Log', side_effect=AssertionError('accepted invalid arguments')):
                    with self.assertRaisesRegex(SystemExit, 'stop-file'):
                        self.server.main()
                self.assertTrue(self.stop.exists())

    def finished(self, mode, *, pending=False, open_control=False):
        server, cfg = self.server, self.cfg
        matcher = pm.Matcher(cfg, AsyncMock(), self.logs.append)
        matcher.game = (GAME, 'token', 'host')
        matcher.result_sent = True
        casual = None if mode == 'online_rated' else SimpleNamespace(mode=mode, own_card_ids=(), teams=None)
        board = cfg.game_control
        board.register(GAME, 'host', 'Home', 'Away', owner=matcher, casual=casual)
        server.save_state({'h2h': {'casual_pending_xp': {GAME: 50}}})
        cfg.on_settled = Mock(wraps=server.h2h_record_result)
        polls = []

        async def call(what, *args):
            if what == 'settlement_status' and cfg.shutting_down:
                polls.append(what)
                if len(polls) == 4 and not pending:
                    return 200, {'settlement': dict(status='agreed', final=True, winner='home', decided_by='score')}
            return 200, {'settlement': {'status': 'pending'}}

        matcher.call = AsyncMock(side_effect=call)

        async def ready():
            if open_control:
                reader, writer = await asyncio.open_connection(*self.address)
                writer.write(ol.chunk(ol.frame('olGameRequestSession', request())))
                await ol.read_chunk(reader)
                body = bytes.fromhex(GAME) + score_bytes(score('FINISHED'))
                writer.write(ol.chunk(ol.frame('olGameScoreInfo', body)))
                while 'score' not in board.matches[GAME]:
                    await asyncio.sleep(0.001)
            else:
                record = dict(score('FINISHED'), log='', game_type='ARENA', players={'home': 1, 'away': 2},
                              sub_mode=ol.DD_FRIEND_SUBMODE if mode == pm.FRIEND_MODE else ol.DD_CASUAL_SUBMODE)
                await board.game_over(GAME, record)
            self.stop.touch()
            if open_control:
                await reader.read()
                writer.close()
                await writer.wait_closed()

        self.launch(ready, f'--stop-file={self.stop}')
        self.assertGreaterEqual(len(polls), 4)
        self.assertEqual([c.args[0] for c in matcher.call.await_args_list].count('report_result'), 1)
        if pending:
            return
        cfg.on_settled.assert_called_once()
        state = server.load_state(migrate_team=False)
        receipt = state['h2h']['matches'][GAME]
        self.assertEqual((receipt['mode'], receipt['outcome']), (mode, 'win'))
        if casual:
            self.assertEqual(state['profile']['xp'], 50)
            self.assertEqual(state['profile'].get('stubs', 0), 200 if mode == 'dd_casual' else 0)
        self.assertFalse(server.h2h_record_result(cfg.on_settled.call_args.args[0]))
        self.assertEqual(server.load_state(migrate_team=False), state)

    def test_finished_friend_waits_for_final_verdict(self):
        self.finished(pm.FRIEND_MODE)

    def test_finished_casual_pays_once(self):
        self.finished('dd_casual')

    def test_open_rated_control_reports_and_drains_its_watcher(self):
        self.finished('online_rated', open_control=True)

    def test_pending_friend_times_out_once_without_credit(self):
        self.finished(pm.FRIEND_MODE, pending=True)
        state = self.server.load_state(migrate_team=False)
        self.assertNotIn(GAME, state['h2h'].get('matches', {}))
        lines = [line for line in self.logs if GAME in line and 'unsettled' in line]
        self.assertEqual(len(lines), 1)
        self.assertIn(pm.FRIEND_MODE, lines[0])
        self.assertIn('timeout', lines[0])

    def test_stop_refuses_search_and_invite(self):
        async def ready():
            self.stop.touch()
            while not self.cfg.shutting_down:
                await asyncio.sleep(0)
            matcher = pm.Matcher(self.cfg, AsyncMock(), self.logs.append)
            await matcher.on_request(b'')
            await matcher.on_invite(b'')
            self.assertEqual(matcher.searches, 0)
            matcher.send.assert_not_awaited()
            self.assertFalse(self.listener.is_serving())

        self.launch(ready, f'--stop-file={self.stop}')
