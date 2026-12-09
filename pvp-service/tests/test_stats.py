"""GET /v1/stats: counts per game and mode for a public status board."""

from __future__ import annotations

import json
import unittest

from support import IDENTITY, ServiceTestCase


class StatsTests(ServiceTestCase):
    def stats_body(self) -> dict:
        status, body = self.api.stats()
        self.assertEqual(status, 200, body)
        return body

    def open_game(self, title: str, **kwargs: object) -> dict:
        status, body = self.api.create_game(self.identity(title=title), "open", **kwargs)
        self.assertEqual(status, 201, body)
        return body

    def test_empty_service_reports_no_games(self) -> None:
        self.assertEqual(self.stats_body(), {"status": "ok", "games": {}, "test_games_hidden": 0})

    def test_counts_split_by_game_and_mode(self) -> None:
        self.open_game("CUSA35521.online_rated")
        self.open_game("CUSA35521.dd_casual")
        self.open_game("CUSA43942.online_rated")
        friend = self.api.create_game(self.identity(title="CUSA35521.online_rated"), "friend")[1]
        joined = self.api.join_game(self.identity(title="CUSA35521.online_rated"), code=friend["code"])
        self.assertEqual(joined[0], 200, joined[1])
        games = self.stats_body()["games"]
        self.assertEqual(list(games), ["CUSA35521", "CUSA43942"])
        show23 = games["CUSA35521"]
        self.assertEqual((show23["waiting"], show23["in_match"], show23["listed"]), (2, 1, 0))
        self.assertEqual(show23["modes"], {
            "dd_casual": {"waiting": 1, "in_match": 0, "listed": 0},
            "online_rated": {"waiting": 1, "in_match": 1, "listed": 0},
        })
        self.assertEqual(games["CUSA43942"]["modes"],
                         {"online_rated": {"waiting": 1, "in_match": 0, "listed": 0}})

    def test_title_without_a_mode_counts_as_default(self) -> None:
        self.open_game(IDENTITY["title"])
        modes = self.stats_body()["games"][IDENTITY["title"]]["modes"]
        self.assertEqual(modes, {"default": {"waiting": 1, "in_match": 0, "listed": 0}})

    def test_listed_players_are_counted(self) -> None:
        status, body = self.api.create_presence(self.identity(title="CUSA43942.dd_casual"), "Lister")
        self.assertEqual(status, 201, body)
        entry = self.stats_body()["games"]["CUSA43942"]
        self.assertEqual((entry["waiting"], entry["in_match"], entry["listed"]), (0, 0, 1))
        self.assertEqual(entry["modes"]["dd_casual"]["listed"], 1)

    def test_test_games_are_hidden_from_stats_but_not_from_health(self) -> None:
        self.open_game("CUSA35521.online_rated", test=True)
        self.open_game("CUSA35521.online_rated")
        body = self.stats_body()
        self.assertEqual(body["test_games_hidden"], 1)
        self.assertEqual(body["games"]["CUSA35521"]["waiting"], 1)
        self.assertEqual(self.health()["waiting_games"], 2)

    def test_a_joined_test_game_stays_hidden(self) -> None:
        created = self.create(test=True)
        self.join(code=created["code"])
        body = self.stats_body()
        self.assertEqual(body["games"], {})
        self.assertEqual(body["test_games_hidden"], 1)
        self.assertEqual(self.health()["matches"], 1)

    def test_test_flag_must_be_a_boolean(self) -> None:
        for value in ("yes", 1, None, {}):
            with self.subTest(value=value):
                reply = self.api.request("POST", "/v1/games",
                                         {**self.identity(), "mode": "open", "test": value})
                self.assertError(reply, 400, "invalid_field")

    def test_test_false_is_accepted_and_counted(self) -> None:
        reply = self.api.request("POST", "/v1/games", {**self.identity(), "mode": "open", "test": False})
        self.assertEqual(reply[0], 201, reply[1])
        self.assertEqual(self.stats_body()["test_games_hidden"], 0)

    def test_old_clients_without_the_field_are_unchanged(self) -> None:
        self.create()
        self.assertEqual(self.stats_body()["games"][IDENTITY["title"]]["waiting"], 1)

    def test_stats_never_reveal_names_codes_or_ids(self) -> None:
        created = self.open_game("CUSA35521.online_rated", name="SecretName")
        presence = self.api.create_presence(self.identity(title="CUSA35521.online_rated"), "OtherName")[1]
        text = json.dumps(self.stats_body())
        for secret in ("SecretName", "OtherName", created["game_id"], presence["presence_id"], "127.0.0.1"):
            self.assertNotIn(secret, text)
        if created.get("code"):
            self.assertNotIn(created["code"], text)

    def test_only_get_without_a_body_is_allowed(self) -> None:
        self.assertError(self.api.request("POST", "/v1/stats", {}), 405, "method_not_allowed")

    def test_health_keeps_its_fields(self) -> None:
        self.assertEqual(set(self.health()),
                         {"status", "waiting_games", "matches", "listed_players", "relay_bound_sides"})


if __name__ == "__main__":
    unittest.main()
