import unittest

from test_pvp_slow_link import GAME, MATCHED, OLDER, TIMEOUT, PairingFixture


RATED = {'mode': 'online_rated'}
WAITING = (200, {'state': 'waiting'})


class SearchCadence(PairingFixture, unittest.IsolatedAsyncioTestCase):
    async def test_waiting_host_heartbeats_and_lists_twice_per_five_second_round(self):
        matcher = self.matcher({'heartbeat': [WAITING] * 12 + [(404, {})],
                                'list_games': [(200, {'games': [{'game_id': GAME, 'age': 3}]})]})
        await matcher.wait_as_host(RATED, matcher.cfg.identity)
        self.assertEqual(self.calls, ['heartbeat', 'list_games'] * 12 + ['heartbeat'])
        self.assertEqual(self.pauses, [5.0] * 13)

    async def test_waiting_host_backs_off_and_still_sees_a_join_on_the_next_answer(self):
        matcher = self.matcher({'heartbeat': [WAITING, TIMEOUT, TIMEOUT, TIMEOUT, MATCHED],
                                'list_games': [(200, {'games': []})]})
        found_at = []

        async def found(*args, **kwargs):
            found_at.append(self.now)

        async def keep_alive(interval):
            pass

        matcher.found, matcher.keep_alive = found, keep_alive
        await matcher.wait_as_host({**RATED, 'record': b''}, matcher.cfg.identity)
        self.assertEqual(self.pauses, [5.0, 5.0, 5.0, 5.0, 8.0])
        self.assertEqual(found_at, [1028.0])

    async def test_waiting_host_checks_for_an_older_game_on_its_first_heartbeat(self):
        games = [{'game_id': GAME, 'age': 1}, {'game_id': OLDER, 'age': 4}]
        matcher = self.matcher({'heartbeat': [WAITING], 'list_games': [(200, {'games': games})],
                                'delete': [(200, {})]})
        self.assertEqual(await matcher.wait_as_host(RATED, matcher.cfg.identity), OLDER)
        self.assertEqual(self.calls, ['heartbeat', 'list_games', 'delete'])
        self.assertEqual(self.pauses, [5.0])
