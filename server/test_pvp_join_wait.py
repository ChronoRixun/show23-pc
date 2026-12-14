import unittest

import pvp_match as pm
from test_pvp_slow_link import GAME, MATCHED, PairingFixture, config, settings_record


RELAY = {'host': '127.0.0.1', 'port': 34500, 'credential': 'local-test'}


class JoinedFixtureWait(PairingFixture, unittest.IsolatedAsyncioTestCase):
    def prepare(self, role, taken_after=None):
        matcher = self.matcher({'heartbeat': [MATCHED]})
        matcher.game = (GAME, 'token', role)
        matcher.cfg.fixtures = True
        board = matcher.cfg.board
        started = self.now
        board.clock = lambda: self.now
        if taken_after is not None:
            taken = board.taken

            def engine_takes_fixture(game_id):
                if self.now >= started + taken_after:
                    board.answer(f'have={game_id}')
                return taken(game_id)

            board.taken = engine_takes_fixture
        return matcher

    async def test_rated_join_waits_for_a_host_heartbeat_at_4_9_seconds(self):
        matcher = self.prepare('join', taken_after=4.9)
        self.assertTrue(await matcher.found({'mode': 'online_rated'}, GAME, 'host', 'Home',
                                            (1, 2, settings_record()), RELAY))
        self.assertTrue(matcher.cfg.board.taken(GAME))
        self.assertEqual(len(self.sent), 1)

    async def test_casual_join_waits_for_the_engine_before_confirming_the_fixture(self):
        matcher = self.prepare('join', taken_after=4.9)

        async def exchanged(*args):
            pass

        matcher.exchange_dd_squads = exchanged
        self.assertTrue(await matcher.found({'mode': 'dd_casual'}, GAME, 'host', 'Home',
                                            (1, 2, settings_record()), RELAY))
        self.assertTrue(matcher.cfg.board.taken(GAME))
        self.assertEqual(self.calls, ['heartbeat'])
        self.assertEqual(len(self.sent), 1)

    async def test_waits_are_role_specific_and_keep_the_show23_fallback(self):
        for role, peer, wait in (('host', 'join', 8.0), ('join', 'host', 10.0)):
            with self.subTest(role=role):
                matcher = self.prepare(role)
                started = self.now
                self.assertTrue(await matcher.found({'mode': 'online_rated'}, GAME, peer, 'Peer',
                                                    (1, 2, settings_record()), RELAY))
                self.assertAlmostEqual(self.now - started, wait, delta=0.051)
                self.assertIn(f'not taken within {wait:g} s', self.lines[-1])

    def test_a_configuration_can_override_both_waits(self):
        cfg = config(fixture_wait=0.05)
        self.assertEqual((cfg.fixture_wait_for('join'), cfg.fixture_wait_for('host')), (0.05, 0.05))
