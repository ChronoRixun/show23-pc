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

    def test_show24_friend_squads_and_finished_result_are_guarded(self):
        self.assert_friend_squads_and_finished_result("CUSA43942.dd_friend")

    def test_show23_friend_squads_and_finished_result_are_guarded(self):
        self.assert_friend_squads_and_finished_result("CUSA35521.dd_friend")

    def assert_friend_squads_and_finished_result(self, title):
        identity = self.identity(title=title, version="01.00")
        status, host = self.api.create_game(identity, "friend")
        self.assertEqual(status, 201, host)
        status, guest = self.api.join_game(identity, code=host["code"])
        self.assertEqual(status, 200, guest)
        match_id = host["game_id"]
        home, away = host["host_token"], guest["join_token"]
        squad_path = f"/v1/games/{match_id}/squad"
        for token, roster in ((home, snapshot(100)), (away, snapshot(200))):
            status, reply = self.api.request("POST", squad_path, roster, token)
            self.assertEqual(status, 200, reply)
        for token in (home, away):
            status, reply = self.api.request("POST", squad_path + "/ready", token=token)
            self.assertEqual(status, 200, reply)
        status, report = self.api.report_result(match_id, home, 2, 1, 9, "finished", "home")
        self.assertEqual(status, 200, report)
        self.assertEqual(report["settlement"], {
            "status": "pending", "winner": None, "decided_by": None, "final": False,
        })
        status, report = self.api.report_result(match_id, away, 2, 1, 9, "finished", "away")
        self.assertEqual(status, 200, report)
        expected = {"status": "agreed", "winner": "home", "decided_by": "score", "final": True}
        self.assertEqual(report["settlement"], expected)
        for token in (home, away):
            status, reply = self.api.request("GET", f"/v1/games/{match_id}/result", token=token)
            self.assertEqual(status, 200, reply)
            self.assertEqual(reply["settlement"], expected)

    def test_show24_events_and_battle_royale_list_exchange_and_settle(self):
        """Show 24 DD Events and Battle Royale: open games are listed with their settings (the
        open-games list), a player joins a listed game by id, squads are exchanged, and the result
        settles as a guarded result."""
        from pvp_service import registry, validation
        expected = {"status": "agreed", "winner": "home", "decided_by": "score", "final": True}
        for title in ("CUSA43942.events", "CUSA43942.battle_royale"):
            with self.subTest(title=title):
                self.assertIn(title, validation.DD_SQUAD_TITLES)
                self.assertIn(title, registry.GUARDED_RESULT_TITLES)
                identity = self.identity(title=title, version="01.00")
                settings = {"v": 1, "mode": title.partition(".")[2], "event": "local-live-82", "stadium_id": 3}
                status, host = self.api.create_game(identity, "open", settings, "HostPlayer")
                self.assertEqual(status, 201, host)
                status, listed = self.api.list_games(identity)
                self.assertEqual(status, 200, listed)
                self.assertEqual([(g["game_id"], g["name"], g["settings"]) for g in listed["games"]],
                                 [(host["game_id"], "HostPlayer", settings)])
                other = self.identity(title=title, version="01.00", data_hash="b" * 64)
                self.assertEqual(self.api.list_games(other)[1]["games"], [])
                status, guest = self.api.join_game(identity, game_id=host["game_id"], name="GuestPlayer")
                self.assertEqual((status, guest.get("game_id")), (200, host["game_id"]), guest)
                self.assertEqual(self.api.list_games(identity)[1]["games"], [])
                match_id, home, away = host["game_id"], host["host_token"], guest["join_token"]
                squad_path = f"/v1/games/{match_id}/squad"
                for token, roster in ((home, snapshot(100)), (away, snapshot(200))):
                    self.assertEqual(self.api.request("POST", squad_path, roster, token)[0], 200)
                for token in (home, away):
                    self.assertEqual(self.api.request("POST", squad_path + "/ready", token=token)[0], 200)
                self.assertEqual(self.api.request("GET", squad_path, token=away), (200, {"peer_squad": snapshot(100)}))
                status, report = self.api.report_result(match_id, home, 3, 1, 3, "finished", "home")
                self.assertEqual((status, report["settlement"]["final"]), (200, False), report)
                status, report = self.api.report_result(match_id, away, 3, 1, 3, "finished", "away")
                self.assertEqual((status, report["settlement"]), (200, expected), report)
                self.api.delete_game(match_id, home)

    def test_show24_casual_squads_and_rated_results_use_the_real_policy(self):
        """Show 24 DD Casual exchanges squads and both its queues settle as guarded results, with
        no policy added at run time (the Show 24 server tests run against this policy)."""
        from pvp_service import registry, validation
        self.assertIn("CUSA43942.dd_casual", validation.DD_SQUAD_TITLES)
        self.assertNotIn("CUSA43942.online_rated", validation.DD_SQUAD_TITLES)
        for title in ("CUSA43942.dd_casual", "CUSA43942.dd_friend", "CUSA43942.online_rated"):
            self.assertIn(title, registry.GUARDED_RESULT_TITLES)
        expected = {"status": "agreed", "winner": "away", "decided_by": "score", "final": True}
        for title, squads in (("CUSA43942.dd_casual", True), ("CUSA43942.online_rated", False)):
            with self.subTest(title=title):
                identity = self.identity(title=title, version="01.00")
                status, host = self.api.create_game(identity, "open")
                self.assertEqual(status, 201, host)
                status, guest = self.api.join_game(identity, quick=True)
                self.assertEqual((status, guest.get("game_id")), (200, host["game_id"]), guest)
                match_id, home, away = host["game_id"], host["host_token"], guest["join_token"]
                squad_path = f"/v1/games/{match_id}/squad"
                if squads:
                    for token, roster in ((home, snapshot(100)), (away, snapshot(200))):
                        self.assertEqual(self.api.request("POST", squad_path, roster, token)[0], 200)
                    for token in (home, away):
                        self.assertEqual(self.api.request("POST", squad_path + "/ready", token=token)[0], 200)
                else:
                    self.assertError(self.api.request("POST", squad_path, snapshot(100), home), 409, "squad_mode")
                status, report = self.api.report_result(match_id, home, 1, 3, 9, "finished", "home")
                self.assertEqual((status, report["settlement"]["final"]), (200, False), report)
                status, report = self.api.report_result(match_id, away, 1, 3, 9, "finished", "away")
                self.assertEqual((status, report["settlement"]), (200, expected), report)
                self.api.delete_game(match_id, home)

    def test_show24_ranked_seasons_exchanges_squads_and_guards_results(self):
        """Show 24 DD Ranked Seasons (title CUSA43942.ranked_seasons): quick pairing inside one
        season build, squad exchange, and a guarded result like DD Casual. Another season's build
        and a waiting DD Casual game are never paired with it."""
        from pvp_service import registry, validation
        title = "CUSA43942.ranked_seasons"
        self.assertIn(title, validation.DD_SQUAD_TITLES)
        self.assertIn(title, registry.GUARDED_RESULT_TITLES)
        ranked = self.identity(title=title, version="01.00", build="test.season2026")
        casual = self.identity(title="CUSA43942.dd_casual", version="01.00", build="test")
        status, waiting = self.api.create_game(casual, "open")
        self.assertEqual(status, 201, waiting)
        status, other = self.api.create_game(self.identity(title=title, version="01.00",
                                                           build="test.season2027"), "open")
        self.assertEqual(status, 201, other)
        self.assertError(self.api.join_game(ranked, quick=True), 404, "no_open_game")
        status, host = self.api.create_game(ranked, "open")
        self.assertEqual(status, 201, host)
        status, guest = self.api.join_game(ranked, quick=True)
        self.assertEqual((status, guest.get("game_id")), (200, host["game_id"]), guest)
        match_id, home, away = host["game_id"], host["host_token"], guest["join_token"]
        squad_path = f"/v1/games/{match_id}/squad"
        a, b = snapshot(100), snapshot(200)
        for token, roster in ((home, a), (away, b)):
            self.assertEqual(self.api.request("POST", squad_path, roster, token)[0], 200)
        self.assertEqual(self.api.request("GET", squad_path, token=home), (200, {"peer_squad": b}))
        self.assertEqual(self.api.request("GET", squad_path, token=away), (200, {"peer_squad": a}))
        for token in (home, away):
            self.assertEqual(self.api.request("POST", squad_path + "/ready", token=token)[0], 200)
        status, report = self.api.report_result(match_id, home, 4, 2, 9, "finished", "home")
        self.assertEqual((status, report["settlement"]["final"]), (200, False), report)
        status, report = self.api.report_result(match_id, away, 4, 2, 9, "finished", "away")
        self.assertEqual((status, report["settlement"]), (200, {
            "status": "agreed", "winner": "home", "decided_by": "score", "final": True}), report)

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
