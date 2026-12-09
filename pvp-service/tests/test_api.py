# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Tests of the pairing API over real HTTP on loopback."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import socket
import threading
import time
import unittest
from unittest import mock

from support import IDENTITY, LOOPBACK, ServiceTestCase, temp_path

from pvp_service.api_client import ApiClient
from pvp_service.http_api import MAX_HEADER_BYTES
from pvp_service.registry import ACCUSATION_INACTIVITY_WAIT
from pvp_service.validation import CODE_ALPHABET, DD_SQUAD_TITLE, DD_SQUAD_TITLES

#: Further loopback addresses, so tests can act as independent sources.
SOURCE_B = "127.0.0.2"
SOURCE_C = "127.0.0.3"
SOURCE_D = "127.0.0.4"


def raw_request(port: int, data: bytes, source: str = LOOPBACK) -> tuple[int, dict]:
    """Send literal bytes and return ``(status, body)`` of the answer."""
    with socket.create_connection((LOOPBACK, port), timeout=5,
                                  source_address=(source, 0)) as sock:
        sock.sendall(data)
        received = b""
        while chunk := sock.recv(65536):
            received += chunk
    head, _, body = received.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body)


class CreateAndJoinTests(ServiceTestCase):
    def test_bracketed_host_must_be_a_valid_ipv6_literal(self) -> None:
        for host, expected in ((b"[1::2::3]", 400), (b"[12345::]:80", 400),
                               (b"[::ffff:127.0.0.1]:80", 200)):
            with self.subTest(host=host):
                status, _ = raw_request(self.running.http_port,
                                        b"GET /v1/health HTTP/1.1\r\nHost: " + host + b"\r\n\r\n")
                self.assertEqual(status, expected)

    def test_rendezvous_remaining_time_and_completion(self) -> None:
        created, joined = self.pair()
        self.assertEqual(joined.get("rendezvous_timeout"), self.running.service.config.rendezvous_timeout)
        self.clock.advance(7)
        heartbeat = lambda: self.api.heartbeat(created["game_id"], created["host_token"])[1]
        self.assertEqual(heartbeat()["rendezvous_expires_in"], joined["rendezvous_timeout"] - 7)
        self.tunnel(created["relay_credential"])
        self.tunnel(joined["relay_credential"])
        self.assertIsNone(heartbeat()["rendezvous_expires_in"])
        self.assertTrue(heartbeat()["rendezvous_done"])

    def test_create_then_join_by_code(self) -> None:
        settings = {"home": "T01", "away": "T02", "stadium": 7}
        created = self.create(settings=settings, name="Host Player")
        self.assertRegex(created["game_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(len(created["code"]), 6)
        self.assertTrue(set(created["code"]) <= set(CODE_ALPHABET))
        self.assertEqual(created["relay"]["port"], self.running.relay_port)
        self.assertEqual(created["expires_in"], 600)

        # The code is accepted the way people type it.
        typed = created["code"][:3].lower() + "-" + created["code"][3:].lower()
        joined = self.join(code=typed, name="Guest")
        self.assertEqual(joined["game_id"], created["game_id"])
        self.assertEqual(joined["settings"], settings)
        self.assertEqual(joined["host_name"], "Host Player")
        self.assertEqual(joined["relay"]["port"], self.running.relay_port)
        self.assertNotEqual(joined["join_token"], created["host_token"])

        # Both sides see the match through their heartbeat.
        status, host_view = self.api.heartbeat(created["game_id"], created["host_token"])
        self.assertEqual(status, 200)
        self.assertEqual(
            (host_view["state"], host_view["role"], host_view["peer_name"]),
            ("matched", "host", "Guest"),
        )
        status, guest_view = self.api.heartbeat(created["game_id"], joined["join_token"])
        self.assertEqual((guest_view["role"], guest_view["peer_name"]), ("join", "Host Player"))
        self.assertEqual(self.health()["matches"], 1)

    def test_joiner_settings_reach_the_host_only(self) -> None:
        host_settings = {"team": 8, "record": ["0b0c"]}
        guest_settings = {"team": 7, "pitcher": 15795, "record": ["0b0d"]}
        created = self.create("open", settings=host_settings, name="Host")
        status, before = self.api.heartbeat(created["game_id"], created["host_token"])
        self.assertEqual((status, before["peer_settings"]), (200, None))

        joined = self.join(quick=True, name="Guest", settings=guest_settings)
        self.assertEqual(joined["settings"], host_settings)
        host_view = self.api.heartbeat(created["game_id"], created["host_token"])[1]
        self.assertEqual(host_view["peer_settings"], guest_settings)
        guest_view = self.api.heartbeat(created["game_id"], joined["join_token"])[1]
        self.assertIsNone(guest_view["peer_settings"])
        # The host's own settings are not changed by the join.
        self.assertEqual(self.api.list_games(self.identity())[1]["games"], [])

    def test_join_without_settings_shows_none_to_the_host(self) -> None:
        created, joined = self.pair()
        host_view = self.api.heartbeat(created["game_id"], created["host_token"])[1]
        self.assertEqual(host_view["state"], "matched")
        self.assertIsNone(host_view["peer_settings"])

    def test_invalid_joiner_settings_leave_the_game_open(self) -> None:
        created = self.create("open")
        for settings, code in (("none", "invalid_field"), ({"k": "v" * 2000}, "invalid_field"),
                               ({"k": ["v" * 100] * 20}, "settings_too_large")):
            self.assertError(
                self.api.join_game(self.identity(), quick=True, settings=settings), 400, code
            )
        self.assertEqual(self.health()["waiting_games"], 1)
        self.assertEqual(self.join(quick=True)["game_id"], created["game_id"])

    def test_quick_join_takes_the_oldest_compatible_open_game(self) -> None:
        other_title = self.api.create_game(self.identity(title="CUSA99999"), "open")[1]
        self.clock.advance(1)
        friend_only = self.create("friend")
        self.clock.advance(1)
        oldest = self.create("open", name="First")
        self.clock.advance(1)
        newest = self.create("open", name="Second")

        self.assertEqual(self.join(quick=True)["game_id"], oldest["game_id"])
        self.assertEqual(self.join(quick=True)["game_id"], newest["game_id"])
        # Neither the other title's game nor the friend game is ever picked.
        self.assertError(self.api.join_game(self.identity(), quick=True), 404, "no_open_game")
        self.assertNotIn(
            other_title["game_id"], (oldest["game_id"], newest["game_id"], friend_only["game_id"])
        )

    def test_join_a_listed_open_game_by_id(self) -> None:
        opened = self.create("open")
        self.assertEqual(self.join(game_id=opened["game_id"])["game_id"], opened["game_id"])
        # A friend game cannot be joined by id, only with its code.
        friend = self.create("friend")
        self.assertError(
            self.api.join_game(self.identity(), game_id=friend["game_id"]), 404, "game_not_found"
        )

    def test_identity_mismatch_names_the_field(self) -> None:
        created = self.create()
        for field, value in (
            ("title", "CUSA11111"),
            ("version", "1.24"),
            ("build", "runtime-2026.12"),
            ("data_hash", "f" * 32),
        ):
            reply = self.api.join_game(self.identity(**{field: value}), code=created["code"])
            error = self.assertError(reply, 409, "identity_mismatch")
            self.assertEqual(error["field"], field)
            self.assertEqual(error["fields"], [field])
            self.assertNotIn(LOOPBACK, json.dumps(reply[1]))
            # The host's own value is not disclosed either.
            self.assertNotIn(IDENTITY[field], json.dumps(reply[1]))
        # The refusals did not use up the game.
        self.assertEqual(self.join(code=created["code"])["game_id"], created["game_id"])

    def test_data_hash_comparison_ignores_letter_case(self) -> None:
        created = self.create()
        upper = self.identity(data_hash=IDENTITY["data_hash"].upper())
        self.assertEqual(self.api.join_game(upper, code=created["code"])[0], 200)

    def test_unknown_code(self) -> None:
        self.create()
        self.assertError(self.api.join_game(self.identity(), code="ZZZZZZ"), 404, "code_not_found")

    def test_full_game_refuses_a_third_player(self) -> None:
        created, _ = self.pair()
        self.assertError(
            self.api.join_game(self.identity(), code=created["code"]), 409, "game_full"
        )
        opened = self.create("open")
        self.join(game_id=opened["game_id"])
        self.assertError(
            self.api.join_game(self.identity(), game_id=opened["game_id"]), 409, "game_full"
        )

    def test_join_needs_exactly_one_selector(self) -> None:
        created = self.create()
        self.assertError(self.api.join_game(self.identity()), 400, "invalid_request")
        self.assertError(
            self.api.join_game(self.identity(), code=created["code"], quick=True),
            400, "invalid_request",
        )


class ExpiryTests(ServiceTestCase):
    def test_unjoined_game_expires(self) -> None:
        created = self.create("open")
        friend = self.create("friend")
        # Heartbeats keep the games from idling out but not from expiring.
        for _ in range(11):
            self.clock.advance(50)
            self.api.heartbeat(created["game_id"], created["host_token"])
            self.api.heartbeat(friend["game_id"], friend["host_token"])
        # 550 seconds old: still there.  600 seconds old: gone.
        self.assertEqual(len(self.api.list_games(self.identity())[1]["games"]), 1)
        self.clock.advance(50)
        self.assertEqual(self.api.list_games(self.identity())[1]["games"], [])
        self.assertError(
            self.api.heartbeat(created["game_id"], created["host_token"]), 404, "game_not_found"
        )
        self.assertError(self.api.join_game(self.identity(), quick=True), 404, "no_open_game")
        # An expired code says so, instead of looking like a typing mistake.
        self.assertError(
            self.api.join_game(self.identity(), code=friend["code"]), 410, "code_expired"
        )
        self.sweep()
        self.assertEqual(self.health()["waiting_games"], 0)

    def test_game_is_listed_until_just_before_it_expires(self) -> None:
        created = self.create("open")
        for _ in range(11):
            self.clock.advance(54)
            self.assertEqual(
                self.api.heartbeat(created["game_id"], created["host_token"])[0], 200
            )
        listed = self.api.list_games(self.identity())[1]["games"]
        self.assertEqual([game["game_id"] for game in listed], [created["game_id"]])
        self.assertEqual(listed[0]["age"], 594)

    def test_abandoned_game_disappears_without_heartbeats(self) -> None:
        created = self.create("open")
        self.clock.advance(61)
        self.sweep()
        self.assertEqual(self.health()["waiting_games"], 0)
        self.assertError(
            self.api.heartbeat(created["game_id"], created["host_token"]), 404, "game_not_found"
        )

    def test_delete_removes_the_game_for_both_sides(self) -> None:
        created, joined = self.pair()
        self.assertEqual(self.api.delete_game(created["game_id"], joined["join_token"])[0], 200)
        self.assertError(
            self.api.heartbeat(created["game_id"], created["host_token"]), 404, "game_not_found"
        )
        self.assertEqual(self.health()["matches"], 0)


class MatchLifetimeTests(ServiceTestCase):
    CONFIG = {"match_ttl": 100}

    def test_match_has_a_hard_lifetime(self) -> None:
        created, joined = self.pair()
        # Heartbeats keep the match from idling out, not from ending.
        for seconds in (50, 49):
            self.clock.advance(seconds)
            self.assertEqual(
                self.api.heartbeat(created["game_id"], joined["join_token"])[0], 200
            )
        self.clock.advance(1)
        self.assertError(
            self.api.heartbeat(created["game_id"], joined["join_token"]), 404, "game_not_found"
        )
        self.assertEqual(self.health()["matches"], 0)


class TokenTests(ServiceTestCase):
    def test_missing_malformed_and_altered_tokens(self) -> None:
        created = self.create()
        game_id, token = created["game_id"], created["host_token"]
        self.assertError(
            self.api.request("POST", f"/v1/games/{game_id}/heartbeat"), 401, "token_required"
        )
        self.assertError(self.api.heartbeat(game_id, "not-a-token"), 401, "token_invalid")
        altered = token[:-1] + ("A" if token[-1] != "A" else "B")
        self.assertError(self.api.heartbeat(game_id, altered), 401, "token_invalid")
        self.assertError(self.api.delete_game(game_id, altered), 401, "token_invalid")
        self.assertEqual(self.api.heartbeat(game_id, token)[0], 200)

    def test_token_of_one_game_does_not_work_on_another(self) -> None:
        first, second = self.create(), self.create()
        for call in (self.api.heartbeat, self.api.delete_game):
            self.assertError(
                call(second["game_id"], first["host_token"]), 403, "token_wrong_game"
            )
        # Nor does it reveal whether some other game id exists.
        self.assertError(
            self.api.heartbeat("0" * 32, first["host_token"]), 403, "token_wrong_game"
        )
        self.assertEqual(self.health()["waiting_games"], 2)

    def test_token_is_useless_after_the_game_is_deleted(self) -> None:
        created, joined = self.pair()
        self.assertEqual(self.api.delete_game(created["game_id"], created["host_token"])[0], 200)
        for token in (created["host_token"], joined["join_token"]):
            self.assertError(self.api.heartbeat(created["game_id"], token), 404, "game_not_found")
            self.assertError(self.api.delete_game(created["game_id"], token), 404, "game_not_found")
            self.assertError(
                self.api.report_result(created["game_id"], token, 1, 0, 9, "completed"),
                404, "game_not_found",
            )

    def test_tokens_from_another_service_instance_are_refused(self) -> None:
        created = self.create()
        from pvp_service.tokens import ROLE_HOST, TokenSigner
        forged = TokenSigner(b"guess" * 8).issue(created["game_id"], ROLE_HOST)
        self.assertError(self.api.heartbeat(created["game_id"], forged), 401, "token_invalid")


class ListTests(ServiceTestCase):
    def test_list_shows_open_waiting_games_and_never_an_address(self) -> None:
        self.create("friend", name="Hidden")
        self.create("open", name="Alpha", settings={"home": "T01"})
        self.clock.advance(5)
        second = self.create("open", name="Beta")
        self.api.create_game(self.identity(build="other-build"), "open", name="Elsewhere")
        matched = self.create("open", name="Taken")
        self.join(game_id=matched["game_id"])

        status, body = self.api.list_games(self.identity())
        self.assertEqual(status, 200)
        games = body["games"]
        self.assertEqual([game["name"] for game in games], ["Alpha", "Beta"])
        self.assertEqual(games[0]["settings"], {"home": "T01"})
        self.assertEqual((games[0]["age"], games[1]["age"]), (5, 0))
        self.assertEqual(games[1]["game_id"], second["game_id"])
        for game in games:
            self.assertEqual(set(game), {"game_id", "name", "settings", "age"})

        # Nothing in any answer of the API carries an address or a token.
        text = json.dumps(body)
        for forbidden in (LOOPBACK, "localhost", "token", "addr", "code"):
            self.assertNotIn(forbidden, text)

    def test_list_requires_the_whole_identity(self) -> None:
        self.assertError(self.api.request("GET", "/v1/games"), 400, "missing_field")
        self.assertError(
            self.api.request("GET", "/v1/games?title=CUSA00000&version=1&build=b"),
            400, "missing_field",
        )
        self.assertError(
            self.api.request(
                "GET", "/v1/games?title=CUSA00000&version=1&build=b&data_hash=abcdef12&x=1"
            ),
            400, "unknown_field",
        )

    def test_no_api_answer_or_log_line_contains_an_address(self) -> None:
        host_api = ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_B)
        guest_api = ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_C)
        other_api = ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_D)
        with self.assertLogs("pvp_service", level="DEBUG") as logs:
            logging.getLogger("pvp_service").debug("capture starts")
            created = host_api.create_game(self.identity(), "friend", name="Host")[1]
            waiting = other_api.create_game(self.identity(), "open", name="Waiting")[1]
            joined = guest_api.join_game(self.identity(), code=created["code"])[1]
            host = self.tunnel(created["relay_credential"])
            guest = self.tunnel(joined["relay_credential"])
            host.wait_for_peer(2.0)
            answers = [
                created,
                waiting,
                joined,
                host_api.heartbeat(created["game_id"], created["host_token"])[1],
                guest_api.heartbeat(created["game_id"], joined["join_token"])[1],
                other_api.list_games(self.identity())[1],
                guest_api.join_game(self.identity(build="other"), code=waiting["code"] or "AAAAAA")[1],
                guest_api.join_game(self.identity(), game_id=created["game_id"])[1],
                other_api.heartbeat(created["game_id"], waiting["host_token"])[1],
                self.health(),
            ]
            self.api.delete_game(created["game_id"], created["host_token"])
        self.assertEqual(len(answers[5]["games"]), 1)          # a populated listing
        self.assertTrue(answers[3]["peer_relay_registered"])
        log_text = "\n".join(logs.output)
        text = json.dumps(answers) + log_text
        for forbidden in (LOOPBACK, SOURCE_B, SOURCE_C, SOURCE_D, "localhost"):
            self.assertNotIn(forbidden, text)
        # A port number could appear by chance inside an id or a token, so
        # ports are looked for in the log only.
        for port in (host.local_port, guest.local_port):
            self.assertNotIn(str(port), log_text)
        for answer in answers:
            self.assertIsNone(answer.get("relay", {}).get("host"))


class ResultTests(ServiceTestCase):
    def test_matching_reports_agree(self) -> None:
        created, joined = self.pair()
        game_id = created["game_id"]
        status, body = self.api.report_result(game_id, created["host_token"], 5, 3, 9, "completed")
        self.assertEqual((status, body["result"]), (200, {"reports": 1, "agreed": None}))
        status, body = self.api.report_result(game_id, joined["join_token"], 5, 3, 9, "completed")
        self.assertEqual((status, body["result"]), (200, {"reports": 2, "agreed": True}))
        # The first reporter learns the outcome from its next heartbeat.
        view = self.api.heartbeat(game_id, created["host_token"])[1]
        self.assertEqual(view["result"], {"reports": 2, "agreed": True})
        self.assertNotIn("home_score", json.dumps(view))

    def test_differing_reports_disagree(self) -> None:
        created, joined = self.pair()
        game_id = created["game_id"]
        self.api.report_result(game_id, created["host_token"], 5, 3, 9, "completed")
        status, body = self.api.report_result(game_id, joined["join_token"], 3, 5, 9, "completed")
        self.assertEqual((status, body["result"]), (200, {"reports": 2, "agreed": False}))

    def test_one_report_per_side_and_only_for_matches(self) -> None:
        waiting = self.create()
        self.assertError(
            self.api.report_result(waiting["game_id"], waiting["host_token"], 1, 0, 9, "completed"),
            409, "not_matched",
        )
        created, _ = self.pair()
        self.api.report_result(created["game_id"], created["host_token"], 1, 0, 9, "completed")
        self.assertError(
            self.api.report_result(created["game_id"], created["host_token"], 9, 0, 9, "completed"),
            409, "already_reported",
        )

    def test_reports_are_validated(self) -> None:
        created, _ = self.pair()
        path = f"/v1/games/{created['game_id']}/result"
        good = {"home_score": 1, "away_score": 0, "innings": 9, "reason": "completed"}
        for change in (
            {"home_score": -1}, {"home_score": 1.5}, {"away_score": True},
            {"innings": 500}, {"reason": "Bad Reason!"}, {"reason": 7}, {"extra": 1},
        ):
            reply = self.api.request("POST", path, {**good, **change}, created["host_token"])
            self.assertEqual(reply[0], 400, change)
        missing = dict(good)
        del missing["innings"]
        self.assertError(
            self.api.request("POST", path, missing, created["host_token"]), 400, "missing_field"
        )


class SettlementTests(ServiceTestCase):
    """POST /v1/games/{id}/result and the heartbeat carry ``settlement`` (settlement.py)."""

    CONFIG = {"match_ttl": 75}

    def report(self, game, token, home, away, reason, side=None):
        status, body = self.api.report_result(game, token, home, away, 9, reason, side)
        self.assertEqual(status, 200, body)
        return body["settlement"]

    def protected_pair(self, title=DD_SQUAD_TITLE):
        identity = self.identity(title=title)
        status, created = self.api.create_game(identity, "friend")
        self.assertEqual(status, 201, created)
        status, joined = self.api.join_game(identity, code=created["code"])
        self.assertEqual(status, 200, joined)
        return created, joined

    def pair_casual(self, title=DD_SQUAD_TITLE):
        created, joined = self.protected_pair(title)
        return created["game_id"], created["host_token"], joined["join_token"]

    def read_settlement(self, game, token):
        status, body = self.api.request("GET", f"/v1/games/{game}/result", token=token)
        self.assertEqual(status, 200, body)
        return body["settlement"]

    def test_casual_score_quit_and_forfeit_are_final_on_both_tokens(self):
        for home_score, away_score, reasons, winner, method in (
            (2, 1, ("finished", "finished"), "home", "score"),
            (1, 2, ("finished", "finished"), "away", "score"),
            (0, 0, ("quit", "quit_on"), "away", "quit"),
            (0, 0, ("forfeit_on", "forfeit"), "home", "forfeit"),
        ):
            with self.subTest(reasons=reasons, winner=winner):
                game, host, join = self.pair_casual()
                first = self.report(game, host, home_score, away_score, reasons[0], "home")
                self.assertFalse(first["final"])
                second = self.report(game, join, home_score, away_score, reasons[1], "away")
                self.assertEqual(second, {"status": "agreed", "winner": winner, "decided_by": method, "final": True})
                self.assertEqual(self.api.heartbeat(game, host)[1]["settlement"], second)
                self.api.delete_game(game, host)

    def test_active_peer_can_dispute_a_disconnect_after_the_old_deadline(self):
        for title in sorted(DD_SQUAD_TITLES | {"CUSA35521", "CUSA35521.online_rated"}):
            with self.subTest(title=title):
                game, host, join = self.pair_casual(title)
                bad = self.api.report_result(game, host, 0, 0, 9, "disconnected_on", "away")
                self.assertError(bad, 400, "invalid_result_side")
                pending = {"status": "pending", "winner": None, "decided_by": None, "final": False}
                self.assertEqual(self.report(game, host, 0, 0, "disconnected_on", "home"), pending)
                for seconds in (19, 19, 9):
                    self.clock.advance(seconds)
                    self.assertEqual(self.api.heartbeat(game, join)[1]["settlement"], pending)
                    self.assertEqual(self.read_settlement(game, host), pending)
                second = self.report(game, join, 0, 2, "finished", "away")
                self.assertEqual(second, {"status": "disputed", "winner": None, "decided_by": None, "final": True})
                self.assertEqual(self.read_settlement(game, host), second)
                self.api.delete_game(game, host)

    def test_relay_data_keeps_the_accusation_pending_without_heartbeats(self):
        created, joined = self.protected_pair()
        game, host = created["game_id"], created["host_token"]
        home = self.tunnel(created["relay_credential"])
        away = self.tunnel(joined["relay_credential"])
        self.assertTrue(home.wait_for_peer(2))
        self.assertTrue(away.wait_for_peer(2))
        self.report(game, host, 0, 0, "quit_on", "home")
        self.clock.advance(ACCUSATION_INACTIVITY_WAIT - 1)
        self.assertTrue(away.send(b"still playing"))
        self.assertEqual(home.receive(), b"still playing")
        self.clock.advance(2)
        status = self.read_settlement(game, host)
        self.assertEqual((status["final"], status["winner"]), (False, None))
        result = self.report(game, joined["join_token"], 0, 0, "quit", "away")
        self.assertEqual(result, {"status": "agreed", "winner": "home", "decided_by": "quit", "final": True})

    def test_inactive_peer_settles_once_and_status_polling_is_not_activity(self):
        game, host, join = self.pair_casual()
        self.report(game, host, 0, 0, "disconnected_on", "home")
        self.clock.advance(ACCUSATION_INACTIVITY_WAIT - 1)
        self.assertFalse(self.read_settlement(game, join)["final"])
        self.assertEqual(self.api.request("GET", f"/v1/games/{game}/result")[0], 401)
        self.clock.advance(1)
        result = {"status": "single", "winner": "home", "decided_by": "disconnected_on",
                  "final": True, "peer_inactive": True}
        self.assertEqual(self.read_settlement(game, host), result)
        self.assertEqual(self.api.heartbeat(game, join)[1]["settlement"], result)
        self.assertError(self.api.report_result(game, join, 0, 1, 9, "finished", "away"),
                         409, "result_closed")
        self.assertError(self.api.report_result(game, host, 0, 0, 9, "disconnected_on", "home"),
                         409, "already_reported")
        self.assertEqual(self.read_settlement(game, host), result)

    def test_active_peer_at_expiry_yields_no_winner(self):
        game, host, join = self.pair_casual()
        self.report(game, host, 0, 0, "quit_on", "home")
        for seconds in (19, 19, 19, 17):
            self.clock.advance(seconds)
            self.assertEqual(self.api.heartbeat(game, join)[0], 200)
            self.assertIsNone(self.read_settlement(game, host)["winner"])
        self.clock.advance(1)
        self.assertError(self.api.request("GET", f"/v1/games/{game}/result", token=host),
                         404, "game_not_found")

    def test_admitted_quit_can_settle_with_an_active_peer(self):
        game, host, join = self.pair_casual()
        first = self.report(game, host, 0, 0, "quit", "home")
        self.assertFalse(first["final"])
        self.clock.advance(20)
        self.assertEqual(self.api.heartbeat(game, join)[1]["settlement"], {**first, "final": True})
        self.assertError(self.api.report_result(game, host, 0, 0, 9, "quit", "home"),
                         409, "already_reported")

    def test_finished_reports_that_agree_settle_by_the_score(self) -> None:
        created, joined = self.pair()
        game_id = created["game_id"]
        self.assertEqual(self.api.heartbeat(game_id, created["host_token"])[1]["settlement"],
                         {"status": "pending", "winner": None, "decided_by": None})
        first = self.report(game_id, created["host_token"], 0, 2, "finished")
        self.assertEqual(first, {"status": "pending", "winner": None, "decided_by": None})
        second = self.report(game_id, joined["join_token"], 0, 2, "finished")
        self.assertEqual(second, {"status": "agreed", "winner": "away", "decided_by": "score"})
        view = self.api.heartbeat(game_id, created["host_token"])[1]
        self.assertEqual(view["settlement"], second)
        self.assertEqual(view["result"], {"reports": 2, "agreed": True})

    def test_finished_reports_that_differ_are_disputed(self) -> None:
        created, joined = self.pair()
        game_id = created["game_id"]
        self.report(game_id, created["host_token"], 0, 2, "finished")
        self.assertEqual(self.report(game_id, joined["join_token"], 1, 2, "finished"),
                         {"status": "disputed", "winner": None, "decided_by": None})

    def test_a_quit_is_a_loss_for_the_leaver(self) -> None:
        created, joined = self.pair()
        game_id = created["game_id"]
        # The host quits: its own report settles the match alone ...
        self.assertEqual(self.report(game_id, created["host_token"], 0, 0, "quit"),
                         {"status": "single", "winner": "away", "decided_by": "quit"})
        # ... and the joiner's "quit_on" agrees.
        self.assertEqual(self.report(game_id, joined["join_token"], 0, 0, "quit_on"),
                         {"status": "agreed", "winner": "away", "decided_by": "quit"})

    def test_a_disconnect_is_settled_by_the_side_that_stayed(self) -> None:
        created, joined = self.pair()
        self.assertEqual(self.report(created["game_id"], created["host_token"], 1, 0, "disconnected_on"),
                         {"status": "single", "winner": "home", "decided_by": "disconnected_on"})

    def test_a_forfeit_on_reported_by_the_joiner(self) -> None:
        created, joined = self.pair()
        self.assertEqual(self.report(created["game_id"], joined["join_token"], 0, 0, "forfeit_on"),
                         {"status": "single", "winner": "away", "decided_by": "forfeit_on"})
        self.assertEqual(self.report(created["game_id"], created["host_token"], 0, 0, "forfeit"),
                         {"status": "agreed", "winner": "away", "decided_by": "forfeit"})

    def test_stories_that_do_not_fit_are_disputed(self) -> None:
        for host_reason, join_reason in (("quit", "quit"), ("quit_on", "quit_on"),
                                         ("disconnected_on", "disconnected_on"),
                                         ("quit", "forfeit_on"), ("finished", "quit_on")):
            created, joined = self.pair()
            game_id = created["game_id"]
            self.report(game_id, created["host_token"], 0, 0, host_reason)
            self.assertEqual(self.report(game_id, joined["join_token"], 0, 0, join_reason)["status"],
                             "disputed", (host_reason, join_reason))
            self.api.delete_game(game_id, created["host_token"])  # one match per address at a time

    def test_the_side_can_be_named(self) -> None:
        # A host that played away: its leaving makes home the winner.
        created, joined = self.pair()
        self.assertEqual(self.report(created["game_id"], created["host_token"], 0, 0, "quit", "away"),
                         {"status": "single", "winner": "home", "decided_by": "quit"})
        # Both claiming the same side cannot agree.
        created, joined = self.pair()
        self.report(created["game_id"], created["host_token"], 3, 1, "finished", "home")
        self.assertEqual(self.report(created["game_id"], joined["join_token"], 3, 1, "finished", "home")["status"],
                         "disputed")
        reply = self.api.request("POST", f"/v1/games/{created['game_id']}/result",
                                 {"home_score": 1, "away_score": 0, "innings": 9, "reason": "finished",
                                  "side": "left"}, created["host_token"])
        self.assertEqual(reply[0], 400)

    def test_ties_no_contest_and_unknown_reasons(self) -> None:
        created, joined = self.pair()
        self.report(created["game_id"], created["host_token"], 2, 2, "finished")
        self.assertEqual(self.report(created["game_id"], joined["join_token"], 2, 2, "finished"),
                         {"status": "agreed", "winner": "tie", "decided_by": "score"})
        created, joined = self.pair()
        self.assertEqual(self.report(created["game_id"], created["host_token"], 0, 0, "friendly_quit"),
                         {"status": "single", "winner": "none", "decided_by": "friendly_quit"})
        self.assertEqual(self.report(created["game_id"], joined["join_token"], 0, 0, "friendly_quit_on"),
                         {"status": "agreed", "winner": "none", "decided_by": "friendly_quit"})
        created, joined = self.pair()
        self.assertEqual(self.report(created["game_id"], created["host_token"], 5, 3, "completed"),
                         {"status": "pending", "winner": None, "decided_by": None})
        self.assertEqual(self.report(created["game_id"], joined["join_token"], 5, 3, "completed")["status"],
                         "disputed")


class RateLimitTests(ServiceTestCase):
    CONFIG = {"rate_create_per_min": 3, "rate_join_per_min": 4}

    def test_game_creation_is_rate_limited_per_address(self) -> None:
        for _ in range(3):
            self.create("open")
        reply = self.api.create_game(self.identity(), "open")
        error = self.assertError(reply, 429, "rate_limited")
        self.assertGreaterEqual(error["retry_after"], 1)
        # Other endpoints are unaffected, and the limit lifts with time.
        self.assertEqual(self.api.list_games(self.identity())[0], 200)
        self.clock.advance(20)
        self.create("open")

    def test_join_attempts_are_rate_limited_per_address(self) -> None:
        for _ in range(4):
            self.assertError(
                self.api.join_game(self.identity(), code="ZZZZZZ"), 404, "code_not_found"
            )
        reply = self.api.join_game(self.identity(), code="ZZZZZZ")
        self.assertError(reply, 429, "rate_limited")

    def test_retry_after_header_is_sent(self) -> None:
        for _ in range(3):
            self.create("open")
        body = json.dumps({**IDENTITY, "mode": "open"}).encode()
        request = (
            b"POST /v1/games HTTP/1.1\r\nHost: test\r\n"
            b"Content-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        with socket.create_connection((LOOPBACK, self.running.http_port), timeout=5) as sock:
            sock.sendall(request)
            answer = sock.makefile("rb").read()
        self.assertTrue(answer.startswith(b"HTTP/1.1 429 "))
        self.assertIn(b"\r\nRetry-After: ", answer)


class SourceIsolationTests(ServiceTestCase):
    CONFIG = {"rate_create_per_min": 2}

    def test_limits_follow_the_address_not_the_port(self) -> None:
        # Every request below comes from a new source port.
        for _ in range(2):
            self.create("open")
        self.assertError(self.api.create_game(self.identity(), "open"), 429, "rate_limited")
        # Another address has its own allowance.
        other = ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_B)
        self.assertEqual(other.create_game(self.identity(), "open")[0], 201)


class MatchCapTests(ServiceTestCase):
    CONFIG = {"max_matches_per_address": 2}

    def api_from(self, source: str) -> ApiClient:
        return ApiClient(LOOPBACK, self.running.http_port, source=source)

    def test_one_address_cannot_hold_every_match(self) -> None:
        greedy = self.api_from(SOURCE_B)
        # One address hosts and joins its own games, up to its allowance.
        for _ in range(2):
            code = greedy.create_game(self.identity(), "friend")[1]["code"]
            self.assertEqual(greedy.join_game(self.identity(), code=code)[0], 200)
        code = greedy.create_game(self.identity(), "friend")[1]["code"]
        self.assertError(greedy.join_game(self.identity(), code=code), 429, "too_many_matches")
        # Its waiting open game can no longer be joined, so it is not listed
        # and quick join passes over it.
        greedy.create_game(self.identity(), "open", name="Greedy")
        self.assertEqual(self.api_from(SOURCE_D).list_games(self.identity())[1]["games"], [])
        # Independent players still pair up.
        host, guest = self.api_from(SOURCE_C), self.api_from(SOURCE_D)
        opened = host.create_game(self.identity(), "open")[1]
        self.assertEqual(guest.join_game(self.identity(), quick=True)[1]["game_id"],
                         opened["game_id"])
        self.assertEqual(self.health()["matches"], 3)

    def test_the_allowance_returns_when_a_match_ends(self) -> None:
        busy = self.api_from(SOURCE_B)
        games = []
        for _ in range(2):
            created = busy.create_game(self.identity(), "friend")[1]
            busy.join_game(self.identity(), code=created["code"])
            games.append(created)
        busy.delete_game(games[0]["game_id"], games[0]["host_token"])
        code = busy.create_game(self.identity(), "friend")[1]["code"]
        self.assertEqual(busy.join_game(self.identity(), code=code)[0], 200)


class CapacityTests(ServiceTestCase):
    CONFIG = {"max_games_per_address": 2, "max_waiting_games": 3, "max_matches": 1}

    def test_waiting_games_per_address_are_capped(self) -> None:
        self.create("open")
        self.create("open")
        self.assertError(self.api.create_game(self.identity(), "open"), 429, "too_many_games")

    def test_matches_are_capped(self) -> None:
        first, second = self.create(), self.create()
        self.join(code=first["code"])
        self.assertError(
            self.api.join_game(self.identity(), code=second["code"]), 503, "service_full"
        )
        # Finishing the first match frees the slot.
        self.api.delete_game(first["game_id"], first["host_token"])
        self.join(code=second["code"])


class ConnectionCapTests(ServiceTestCase):
    CONFIG = {"max_connections": 6, "max_connections_per_address": 3}

    def stall(self, count: int, source: str) -> list[socket.socket]:
        sockets = []
        for _ in range(count):
            sock = socket.create_connection(
                (LOOPBACK, self.running.http_port), timeout=5, source_address=(source, 0)
            )
            sock.sendall(b"POST /v1/games HTTP/1.1\r\nContent-Le")
            self.addCleanup(sock.close)
            sockets.append(sock)
        return sockets

    def open_connections(self) -> int:
        return self.running.call(lambda: self.running.service.api.open_connections)

    def wait_for_open(self, count: int) -> None:
        deadline = time.monotonic() + 3
        while self.open_connections() != count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.open_connections(), count)

    def test_caps_per_address_and_in_total(self) -> None:
        mine = self.stall(3, LOOPBACK)
        self.wait_for_open(3)
        # This address is at its cap: a further connection is cut at once...
        with self.assertRaises(OSError):
            self.api.health()
        # ...while another address is served.
        self.assertEqual(ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_B).health()[0],
                         200)
        self.stall(3, SOURCE_B)
        self.wait_for_open(6)
        # Now the service as a whole is full.
        with self.assertRaises(OSError):
            ApiClient(LOOPBACK, self.running.http_port, source=SOURCE_C).health()
        # As soon as the stalled connections are gone the API answers again.
        for sock in mine:
            sock.close()
        self.wait_for_open(3)
        self.assertEqual(self.api.health()[0], 200)


class StrictHttpTests(ServiceTestCase):
    """Malformed requests get a plain 400, change nothing and log nothing."""

    BODY = json.dumps({**IDENTITY, "mode": "open"}).encode()

    def post(self, extra: bytes) -> bytes:
        return (
            b"POST /v1/games HTTP/1.1\r\nHost: t\r\nContent-Type: application/json\r\n"
            + extra + b"Content-Length: " + str(len(self.BODY)).encode() + b"\r\n\r\n"
            + self.BODY
        )

    def test_malformed_framing_is_refused(self) -> None:
        port = self.running.http_port
        cases = [
            b"GET //[::1/ HTTP/1.1\r\nHost: t\r\n\r\n",               # not a valid target
            b"GET http://t/v1/health HTTP/1.1\r\nHost: t\r\n\r\n",     # absolute form
            b"GET /v1/health#part HTTP/1.1\r\nHost: t\r\n\r\n",
            b"GET /v1/he alth HTTP/1.1\r\nHost: t\r\n\r\n",
            b"GET /v1/health\x00 HTTP/1.1\r\nHost: t\r\n\r\n",
            b"GET /v1/health HTTP/1.7\r\nHost: t\r\n\r\n",
            b"GET /v1/health HTTP/2.0\r\nHost: t\r\n\r\n",
            b"G@T /v1/health HTTP/1.1\r\nHost: t\r\n\r\n",
            b"GET /v1/health HTTP/1.1\r\n\r\n",                           # no Host
            b"GET /v1/health HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n",
            b"GET /v1/health HTTP/1.1\r\nHost: a b\r\n\r\n",
            self.post(b"Bad Name: x\r\n"),
            self.post(b"X-Test: a\x01b\r\n"),
            self.post(b"X-Test: a\r\n folded\r\n"),
            self.post(b"X-Test: a\nX-Other: b\r\n"),
            self.post(b"Transfer-Encoding: chunked\r\n"),
            self.post(b"Content-Length:\xa0" + str(len(self.BODY)).encode() + b"\r\n"),
            self.post(b"Content-Length: +1\r\n"),
        ]
        with self.assertNoLogs("pvp_service", level="WARNING"):
            for request in cases:
                status, body = raw_request(port, request)
                self.assertEqual((status, body["error"]["code"]), (400, "bad_request"), request)
        self.assertEqual(self.health()["waiting_games"], 0)
        # The same request, well formed, is accepted; so is HTTP/1.0 without Host.
        self.assertEqual(raw_request(port, self.post(b""))[0], 201)
        self.assertEqual(raw_request(port, b"GET /v1/health HTTP/1.0\r\n\r\n")[0], 200)

    def test_head_limit_counts_the_blank_line(self) -> None:
        def request_of(size: int) -> bytes:
            start = b"GET /v1/health HTTP/1.1\r\nHost: t\r\nX-Pad: "
            return start + b"a" * (size - len(start) - 4) + b"\r\n\r\n"

        port = self.running.http_port
        self.assertEqual(len(request_of(MAX_HEADER_BYTES)), MAX_HEADER_BYTES)
        self.assertEqual(raw_request(port, request_of(MAX_HEADER_BYTES))[0], 200)
        for size in (MAX_HEADER_BYTES + 1, MAX_HEADER_BYTES + 4):
            status, body = raw_request(port, request_of(size))
            self.assertEqual((status, body["error"]["code"]), (431, "headers_too_large"))

    def test_requests_without_a_body_refuse_one(self) -> None:
        created = self.create()
        path = f"/v1/games/{created['game_id']}"
        for method, target in (
            ("GET", "/v1/health"),
            ("GET", "/v1/games?" + "&".join(f"{k}={v}" for k, v in IDENTITY.items())),
            ("POST", path + "/heartbeat"),
            ("DELETE", path),
        ):
            reply = self.api.request(method, target, {}, created["host_token"])
            self.assertError(reply, 400, "invalid_request")
        self.assertEqual(self.health()["waiting_games"], 1)


class BrowserRequestTests(ServiceTestCase):
    """A web page must not be able to create or join games."""

    def test_json_routes_require_the_json_media_type(self) -> None:
        body = json.dumps({**IDENTITY, "mode": "open"}).encode()
        for content_type in (b"text/plain", b"application/x-www-form-urlencoded", None):
            header = b"Content-Type: " + content_type + b"\r\n" if content_type else b""
            status, reply = raw_request(
                self.running.http_port,
                b"POST /v1/games HTTP/1.1\r\nHost: t\r\n" + header
                + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body,
            )
            self.assertEqual((status, reply["error"]["code"]), (415, "unsupported_media_type"))
        self.assertEqual(self.health()["waiting_games"], 0)
        status, _ = raw_request(
            self.running.http_port,
            b"POST /v1/games HTTP/1.1\r\nHost: t\r\n"
            b"Content-Type: Application/JSON; charset=utf-8\r\n"
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body,
        )
        self.assertEqual(status, 201)

    def test_requests_from_web_pages_are_refused(self) -> None:
        created = self.create()
        body = json.dumps({**IDENTITY, "code": created["code"]}).encode()
        for origin in (b"https://example.com", b"null"):
            status, reply = raw_request(
                self.running.http_port,
                b"POST /v1/games/join HTTP/1.1\r\nHost: t\r\nOrigin: " + origin + b"\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body,
            )
            self.assertEqual((status, reply["error"]["code"]), (403, "origin_not_allowed"))
        self.assertEqual(self.health()["matches"], 0)
        self.join(code=created["code"])


class AllowedOriginTests(ServiceTestCase):
    CONFIG = {"allowed_origins": "https://launcher.example, https://other.example"}

    def test_raw_http_origin_filter_accepts_only_configured_origins(self) -> None:
        for origin, expected in ((b"https://other.example", 200), (b"https://evil.example", 403)):
            status, _ = raw_request(
                self.running.http_port,
                b"GET /v1/health HTTP/1.1\r\nHost: t\r\nOrigin: " + origin + b"\r\n\r\n",
            )
            self.assertEqual(status, expected)


class AdmissionChargeTests(ServiceTestCase):
    CONFIG = {"rate_requests_per_min": 3}

    def test_connections_that_send_nothing_still_count(self) -> None:
        for _ in range(3):
            with socket.create_connection((LOOPBACK, self.running.http_port), timeout=2):
                pass
        self.assertError(self.api.health(), 429, "rate_limited")

    def test_partial_requests_still_count(self) -> None:
        for _ in range(3):
            with socket.create_connection((LOOPBACK, self.running.http_port), timeout=5) as sock:
                sock.sendall(b"GET /v1/hea")   # never finished
        time.sleep(0.2)
        self.assertError(self.api.health(), 429, "rate_limited")


class ShutdownTests(ServiceTestCase):
    def test_service_rejects_restart_before_binding_ports(self) -> None:
        service = self.running.service
        self.running.stop()
        with self.assertRaisesRegex(RuntimeError, "started only once"):
            asyncio.run(service.start())

    def test_admitted_create_cannot_cross_registry_clear(self) -> None:
        service = self.running.service
        reading, cleared = threading.Event(), threading.Event()
        gate = self.running.call(asyncio.Event)
        allow_request = self.running.call(asyncio.Event)
        completed = threading.Event()
        read_request, relay_stop = service.api._read_request, service.relay.stop

        async def delayed_read(*args):
            request = await read_request(*args)
            reading.set()
            await allow_request.wait()
            return request

        async def delayed_stop():
            cleared.set()
            await gate.wait()
            await relay_stop()

        def create():
            try:
                self.api.create_game(IDENTITY, "open")
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                completed.set()

        with mock.patch.object(service.api, "_read_request", delayed_read), \
                mock.patch.object(service.relay, "stop", delayed_stop):
            requester = threading.Thread(target=create)
            requester.start()
            try:
                self.assertTrue(reading.wait(2))
                self.running._loop.call_soon_threadsafe(self.running._stop.set)
                self.assertTrue(cleared.wait(2))
                self.running._loop.call_soon_threadsafe(allow_request.set)
                self.assertTrue(completed.wait(2))
                self.assertEqual(self.running.call(lambda: service.registry.waiting_count), 0)
            finally:
                self.running._loop.call_soon_threadsafe(gate.set)
                self.running.stop()
                requester.join(2)


class HttpTests(ServiceTestCase):
    def test_oversized_body_is_refused(self) -> None:
        big = {**IDENTITY, "mode": "open", "name": "x" * 10_000}
        self.assertError(self.api.request("POST", "/v1/games", big), 413, "body_too_large")
        # Also when the size is only announced and the body never arrives.
        status, body = raw_request(
            self.running.http_port,
            b"POST /v1/games HTTP/1.1\r\nHost: test\r\nContent-Length: 99999999\r\n\r\n",
        )
        self.assertEqual((status, body["error"]["code"]), (413, "body_too_large"))
        self.assertEqual(self.health()["waiting_games"], 0)

    def test_oversized_headers_are_refused(self) -> None:
        status, body = raw_request(
            self.running.http_port,
            b"GET /v1/health HTTP/1.1\r\nX-Padding: " + b"a" * 20_000 + b"\r\n\r\n",
        )
        self.assertEqual((status, body["error"]["code"]), (431, "headers_too_large"))

    def test_json_is_validated_strictly(self) -> None:
        port = self.running.http_port

        def post(payload: bytes) -> tuple[int, dict]:
            return raw_request(
                port,
                b"POST /v1/games HTTP/1.1\r\nHost: test\r\n"
                b"Content-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode() + b"\r\n\r\n" + payload,
            )

        valid = json.dumps({**IDENTITY, "mode": "open"})
        for payload in (
            b"",
            b"not json",
            b"[1, 2]",
            b'"text"',
            valid[:-1].encode(),
            valid.replace('"mode"', '"title": "X", "mode"').encode(),  # repeated key
            valid.replace('"open"', '"open", "settings": {"n": NaN}').encode(),
            b"\xff\xfe" + valid.encode(),
            b"[" * 3000,
        ):
            status, body = post(payload)
            self.assertEqual((status, body["error"]["code"]), (400, "invalid_json"), payload[:40])
        self.assertEqual(post(valid.encode())[0], 201)

    def test_fields_are_validated(self) -> None:
        good = {**IDENTITY, "mode": "open"}
        cases = [
            ({"mode": "ranked"}, "invalid_field", "mode"),
            ({"title": "bad title!"}, "invalid_field", "title"),
            ({"version": ""}, "invalid_field", "version"),
            ({"build": 7}, "invalid_field", "build"),
            ({"data_hash": "xyz"}, "invalid_field", "data_hash"),
            ({"name": ["a"]}, "invalid_field", "name"),
            ({"settings": "none"}, "invalid_field", "settings"),
            ({"settings": {"k": "v" * 2000}}, "invalid_field", "settings"),
            ({"rank": 1}, "unknown_field", "rank"),
        ]
        for change, code, field in cases:
            error = self.assertError(
                self.api.request("POST", "/v1/games", {**good, **change}), 400, code
            )
            self.assertEqual(error["field"], field)
        missing = dict(good)
        del missing["build"]
        error = self.assertError(
            self.api.request("POST", "/v1/games", missing), 400, "missing_field"
        )
        self.assertEqual(error["field"], "build")
        self.assertEqual(self.health()["waiting_games"], 0)

    def test_display_name_is_sanitised(self) -> None:
        self.create("open", name="  Slugger\u0000\n\N{RIGHT-TO-LEFT OVERRIDE}<b>  ")
        listed = self.api.list_games(self.identity())[1]["games"]
        self.assertEqual(listed[0]["name"], "Slugger <b>")

    def test_unknown_paths_and_methods(self) -> None:
        self.assertError(self.api.request("GET", "/"), 404, "not_found")
        self.assertError(self.api.request("GET", "/v1/games/nothex"), 404, "not_found")
        self.assertError(self.api.request("GET", "/v2/health"), 404, "not_found")
        self.assertError(self.api.request("POST", "/v1/health"), 405, "method_not_allowed")
        self.assertError(self.api.request("PUT", "/v1/games"), 405, "method_not_allowed")
        self.assertError(
            self.api.request("GET", "/v1/games/" + "0" * 32), 405, "method_not_allowed"
        )

    def test_malformed_requests_get_an_answer(self) -> None:
        port = self.running.http_port
        for request in (
            b"NONSENSE\r\n\r\n",
            b"GET /v1/health\r\n\r\n",
            b"GET /v1/health HTTP/1.1\r\nBroken header\r\n\r\n",
            b"POST /v1/games HTTP/1.1\r\nContent-Length: abc\r\n\r\n",
            b"POST /v1/games HTTP/1.1\r\nContent-Length: 5\r\nContent-Length: 5\r\n\r\nhello",
        ):
            status, body = raw_request(port, request)
            self.assertEqual((status, body["error"]["code"]), (400, "bad_request"), request)
        status, body = raw_request(
            port,
            b"POST /v1/games HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        )
        self.assertEqual((status, body["error"]["code"]), (501, "not_implemented"))
        # Repeating a header the server does not act on is harmless.
        status, body = raw_request(
            port, b"GET /v1/health HTTP/1.1\r\nHost: t\r\nAccept: a/b\r\nAccept: c/d\r\n\r\n"
        )
        self.assertEqual((status, body["status"]), (200, "ok"))

    def test_health_reports_counts_only(self) -> None:
        self.create("open")
        self.pair()
        body = self.health()
        self.assertEqual(
            body,
            {"status": "ok", "waiting_games": 1, "matches": 1, "listed_players": 0,
             "relay_bound_sides": 0},
        )


class InviteCodeTests(ServiceTestCase):
    """The optional pilot gate: a valid invite is required when configured."""

    CODE = "PILOT-2026"

    def setUp(self) -> None:
        path = temp_path(self.addCleanup, ".txt")
        path.write_text(
            "# invited players\n\n  " + self.CODE + "  \nOTHERCODE\n", encoding="utf-8"
        )
        self.CONFIG = {"invite_codes_file": str(path)}
        super().setUp()

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        return self.api.request("POST", path, body)

    def test_file_with_comments_and_blank_lines(self) -> None:
        self.assertEqual(
            self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": self.CODE})[0], 201
        )
        # A code that only appears inside a comment is not a code.
        self.assertError(
            self.post("/v1/games", {**IDENTITY, "mode": "open", "invite": "# invited players"}),
            403, "invite_required",
        )
        # Nor is surrounding whitespace part of a code.
        self.assertError(
            self.post("/v1/games", {**IDENTITY, "mode": "open", "invite": " " + self.CODE}),
            403, "invite_required",
        )
        self.assertEqual(
            self.post("/v1/games", {**IDENTITY, "mode": "open", "invite": "OTHERCODE"})[0], 201
        )

    def test_missing_invite_is_refused_for_create_and_join(self) -> None:
        for path, body in (
            ("/v1/games", {**IDENTITY, "mode": "friend"}),
            ("/v1/games/join", {**IDENTITY, "quick": True}),
        ):
            self.assertError(self.post(path, body), 403, "invite_required")
        self.assertEqual(self.health()["waiting_games"], 0)
        self.assertEqual(self.health()["matches"], 0)

    def test_wrong_invite_is_refused(self) -> None:
        for invite in ("nope", self.CODE.lower(), "", 12, None):
            self.assertError(
                self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": invite}),
                403, "invite_required",
            )
        self.assertEqual(self.health()["waiting_games"], 0)

    def test_a_valid_invite_creates_and_joins(self) -> None:
        created = self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": self.CODE})
        self.assertEqual(created[0], 201, created[1])
        game = created[1]
        self.assertError(
            self.post("/v1/games/join", {**IDENTITY, "code": game["code"], "invite": "wrong"}),
            403, "invite_required",
        )
        joined = self.post(
            "/v1/games/join", {**IDENTITY, "code": game["code"], "invite": self.CODE}
        )
        self.assertEqual(joined[0], 200, joined[1])
        self.assertEqual(joined[1]["game_id"], game["game_id"])
        self.assertEqual(self.health()["matches"], 1)

    def test_codes_are_never_logged(self) -> None:
        with self.assertLogs("pvp_service", level="DEBUG") as logs:
            self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": self.CODE})
            self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": "wrong-code"})
        text = "\n".join(logs.output)
        self.assertNotIn(self.CODE, text)
        self.assertNotIn("OTHERCODE", text)

    def test_codes_are_reloaded_from_the_file_when_told(self) -> None:
        path = self.running.service.config.invite_codes_file
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# rotated\nNEWCODE\n")
        self.running.call(self.running.service.reload_invite_codes)
        self.assertEqual(
            self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": "NEWCODE"})[0], 201
        )
        self.assertError(
            self.post("/v1/games", {**IDENTITY, "mode": "friend", "invite": self.CODE}),
            403, "invite_required",
        )


class NoInviteCodeTests(ServiceTestCase):
    """With no file configured, the invite field does not exist."""

    def test_invite_field_is_unknown_and_creation_is_unchanged(self) -> None:
        self.assertError(
            self.api.request("POST", "/v1/games", {**IDENTITY, "mode": "friend", "invite": "x"}),
            400, "unknown_field",
        )
        self.assertError(
            self.api.request(
                "POST", "/v1/games/join", {**IDENTITY, "quick": True, "invite": "x"}
            ),
            400, "unknown_field",
        )
        self.assertEqual(self.create()["mode"], "friend")


if __name__ == "__main__":
    unittest.main()
