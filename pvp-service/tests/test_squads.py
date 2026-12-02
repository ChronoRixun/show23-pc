# SPDX-License-Identifier: MIT
"""DD squad exchange over the actual pairing API."""

from support import ServiceTestCase


def snapshot(first):
    return {
        "version": 1,
        "roster": {
            "lineup": [[first + i, i + 1] for i in range(9)],
            "bench": list(range(first + 9, first + 13)),
            "starters": list(range(first + 13, first + 18)),
            "relief": list(range(first + 18, first + 26)),
        },
        "team": {"name": "Home"},
        "captains": [0, 0],
        "levels": [0] * 26,
        "view_sha256": "a" * 64,
    }


class SquadExchangeTests(ServiceTestCase):
    CONFIG = {"max_body_bytes": 8192}

    def open_dd(self):
        identity = self.identity(title="CUSA35521.dd_casual")
        status, game = self.api.create_game(identity, "open")
        self.assertEqual(status, 201, game)
        return identity, game, f"/v1/games/{game['game_id']}/squad"

    def join_dd(self, identity):
        status, answer = self.api.join_game(identity, quick=True)
        self.assertEqual(status, 200, answer)
        return answer["join_token"]

    def test_immutable_exchange_between_matched_roles(self):
        identity, game, path = self.open_dd()
        host = game["host_token"]
        a, b = snapshot(100), snapshot(200)
        self.assertError(self.api.request("GET", path), 401, "token_required")
        self.assertError(self.api.request("POST", path, a, host), 409, "not_matched")
        join = self.join_dd(identity)
        self.assertEqual(self.api.request("POST", path, a, host)[0], 200)
        self.assertEqual(self.api.request("GET", path, token=host), (200, {"peer_squad": None}))
        ready = path + "/ready"
        self.assertError(self.api.request("POST", ready, token=host), 409, "squads_incomplete")
        self.assertEqual(self.api.request("POST", path, b, join)[0], 200)
        self.assertEqual(self.api.request("POST", ready, token=host), (200, {"peer_ready": False}))
        self.assertEqual(self.api.request("POST", ready, token=join), (200, {"peer_ready": True}))
        self.assertEqual(self.api.request("POST", ready, token=host), (200, {"peer_ready": True}))
        self.assertEqual(self.api.request("POST", path, a, host)[0], 200)
        self.assertError(self.api.request("POST", path, b, host), 409, "squad_already_uploaded")
        self.assertEqual(self.api.request("GET", path, token=host), (200, {"peer_squad": b}))
        self.assertEqual(self.api.request("GET", path, token=join), (200, {"peer_squad": a}))
        self.assertNotIn("peer_squad", self.api.heartbeat(game["game_id"], host)[1])
        self.assertEqual(self.api.request("DELETE", path.removesuffix("/squad"), token=host)[0], 200)
        self.assertError(self.api.request("GET", path, token=join), 404, "game_not_found")

    def test_rejects_other_queues_and_wrong_game_token(self):
        identity, dd, path = self.open_dd()
        self.join_dd(identity)
        rated, _ = self.pair()
        self.assertError(self.api.request("POST", path, snapshot(100), rated["host_token"]),
                         403, "token_wrong_game")
        rated_path = f"/v1/games/{rated['game_id']}/squad"
        self.assertError(self.api.request("POST", rated_path, snapshot(100), rated["host_token"]),
                         409, "squad_mode")
        self.assertEqual(self.api.request("GET", path, token=dd["host_token"]), (200, {"peer_squad": None}))

    def test_ranked_queue_and_season_isolation(self):
        casual, _, _ = self.open_dd()
        ranked = {**casual, "title": "CUSA35521.ranked_seasons", "build": "test.season2037"}
        status, game = self.api.create_game(ranked, "open")
        self.assertEqual(status, 201, game)
        for identity in ({**ranked, "title": "CUSA35521.online_rated"},
                         {**ranked, "build": "test.season2038"}):
            self.assertError(self.api.join_game(identity, quick=True), 404, "no_open_game")
        status, result = self.api.join_game(casual, quick=True)
        self.assertEqual(status, 200, result)
        self.assertNotEqual(result["game_id"], game["game_id"])
        status, result = self.api.join_game(ranked, quick=True)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["game_id"], game["game_id"])
        path = f"/v1/games/{game['game_id']}/squad"
        self.assertEqual(self.api.request("POST", path, snapshot(200), game["host_token"])[0], 200)
        self.assertEqual(self.api.request("GET", path, token=result["join_token"]),
                         (200, {"peer_squad": snapshot(200)}))

    def test_event_queue_and_id_isolation(self):
        casual, _, _ = self.open_dd()
        moonshot = {**casual, "title": "CUSA35521.events", "build": "test.event-moonshot-forever.w0"}
        status, game = self.api.create_game(moonshot, "open")
        self.assertEqual(status, 201, game)
        for other in ({**moonshot, "title": "CUSA35521.ranked_seasons"},
                      {**moonshot, "title": "CUSA35521.online_rated"},
                      {**moonshot, "build": "test.event-april-monthly-awards.w1"},
                      {**moonshot, "build": "test.event-moonshot-forever.w4"},
                      {**moonshot, "build": "test.event-moonshot-forever"}):
            self.assertError(self.api.join_game(other, quick=True), 404, "no_open_game")
        status, answer = self.api.join_game(moonshot, quick=True)
        self.assertEqual((status, answer["game_id"]), (200, game["game_id"]))
        path = f"/v1/games/{game['game_id']}/squad"
        self.assertEqual(self.api.request("POST", path, snapshot(100), game["host_token"])[0], 200)
        self.assertEqual(self.api.request("GET", path, token=answer["join_token"]),
                         (200, {"peer_squad": snapshot(100)}))

    def test_battle_royale_queue_ignores_waiting_casual_and_exchanges_squads(self):
        casual, casual_game, _ = self.open_dd()
        br = {**casual, "title": "CUSA35521.battle_royale"}
        self.assertError(self.api.join_game(br, quick=True), 404, "no_open_game")
        status, game = self.api.create_game(br, "open")
        self.assertEqual(status, 201, game)
        status, answer = self.api.join_game(br, quick=True)
        self.assertEqual((status, answer["game_id"]), (200, game["game_id"]))
        self.assertNotEqual(game["game_id"], casual_game["game_id"])
        path = f"/v1/games/{game['game_id']}/squad"
        self.assertEqual(self.api.request("POST", path, snapshot(200), game["host_token"])[0], 200)
        self.assertEqual(self.api.request("GET", path, token=answer["join_token"]),
                         (200, {"peer_squad": snapshot(200)}))
        status, answer = self.api.join_game(casual, quick=True)
        self.assertEqual((status, answer["game_id"]), (200, casual_game["game_id"]))

    def test_rejects_malformed_or_large_snapshots(self):
        identity, game, path = self.open_dd()
        self.join_dd(identity)
        host = game["host_token"]
        original = snapshot(100)
        for delta in ({"version": True}, {"version": 2}, {"view_sha256": "short"},
                      {"parallels": []}, {"roster": []}, {"levels": [0] * 25},
                      {"team": {"unexpected": "field"}}, {"team": {"name": "x" * 41}},
                      {"team": {"uniform_cap_home": "999,"}},
                       {"equipment": [-1] * 14}, {"equipment": [True] + [-1] * 14},
                       {"equipment": [2147483648] + [-1] * 14},
                      {"captains": [0, "invalid"]}, {"roster": {**original["roster"], "bench": [1]}}):
            with self.subTest(delta=delta):
                self.assertEqual(self.api.request("POST", path, {**original, **delta}, host)[0], 400)
        oversized = {**original, "team": {"uniform_favorite_colors": "0," * 2100}}
        self.assertError(self.api.request("POST", path, oversized, host), 413, "body_too_large")
        self.assertEqual(self.api.request("GET", path, token=host), (200, {"peer_squad": None}))

    def test_packed_uniform_crosses_the_service_with_precision(self):
        identity, game, path = self.open_dd()
        join = self.join_dd(identity)
        body = snapshot(100)
        body["team"]["away_uniform_id"] = "281479271743495"
        self.assertEqual(self.api.request("POST", path, body, game["host_token"])[0], 200)
        self.assertEqual(self.api.request("GET", path, token=join), (200, {"peer_squad": body}))

    def test_equipment_ids_cross_the_service_in_slot_order(self):
        identity, game, path = self.open_dd()
        join = self.join_dd(identity)
        body = {**snapshot(100), "equipment": [4032] + [-1] * 13 + [4043]}
        self.assertEqual(self.api.request("POST", path, body, game["host_token"])[0], 200)
        self.assertEqual(self.api.request("GET", path, token=join), (200, {"peer_squad": body}))
