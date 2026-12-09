# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Presence, knocks and notes: inviting a listed player to a friend game."""

from __future__ import annotations

import hashlib
import unittest
from unittest.mock import patch

from support import IDENTITY, ServiceTestCase

from pvp_service import presence, registry
from pvp_service.ratelimit import KeyedRateLimiter
from pvp_service.validation import presence_tag

KEY_A, KEY_B = "a1" * 16, "b2" * 16


class PresenceAndNotesTests(ServiceTestCase):
    def listed(self, name: str, key: str | None = None) -> tuple[str, str]:
        status, answer = self.api.create_presence(IDENTITY, name, key)
        self.assertEqual(status, 201, answer)
        self.assertEqual(answer["tag"], presence_tag(key) if key else "")
        return answer["presence_id"], answer["token"]

    def test_knock_requires_host_proof_even_from_the_same_address(self) -> None:
        home, own = self.listed("Home")
        away, _ = self.listed("Away")
        _, game = self.api.create_game(IDENTITY, "friend")
        _, other = self.api.create_game(IDENTITY, "friend")
        _, joined = self.api.join_game(IDENTITY, code=other["code"])
        path = f"/v1/presence/{away}/knock"
        body = {"from": home, "game_id": game["game_id"], "code": game["code"]}
        self.assertEqual(self.api.request("POST", path, body, own)[0], 400)
        for wrong in (own, other["host_token"], joined["join_token"]):
            self.assertEqual(self.api.request("POST", path, {**body, "host_token": wrong}, own)[0], 403)
        bound = {**body, "host_token": game["host_token"]}
        self.assertEqual(self.api.request("POST", path, bound, own)[0], 200)
        self.assertEqual(self.api.request("POST", path, bound, joined["join_token"])[0], 403)
        _, joined = self.api.join_game(IDENTITY, code=game["code"])
        self.assertEqual(self.api.request("POST", path, {**body, "host_token": joined["join_token"]}, own)[0], 403)
        self.assertEqual(self.api.request("POST", path, bound, own)[0], 409)

    def test_knock_rejects_each_incompatible_game_identity_field(self) -> None:
        home, own = self.listed("Home")
        away, target = self.listed("Away")
        for key, value in (("title", "other"), ("version", "other"), ("build", "other"), ("data_hash", "f" * 64)):
            with self.subTest(key=key):
                _, game = self.api.create_game({**IDENTITY, key: value}, "friend")
                path = f"/v1/presence/{away}/knock"
                body = {"from": home, "game_id": game["game_id"], "code": game["code"],
                        "host_token": game["host_token"]}
                status, error = self.api.request("POST", path, body, own)
                self.assertEqual((status, error.get("error", {}).get("code")), (409, "identity_mismatch"))
        self.assertEqual(self.api.presence_heartbeat(away, target)[1]["knocks"], [])

    def test_expired_game_cannot_be_advertised(self) -> None:
        _, game = self.api.create_game(IDENTITY, "friend")
        self.clock.advance(181)
        home, token = self.listed("Home")
        away, target = self.listed("Away")
        status, _ = self.api.request("POST", f"/v1/presence/{away}/knock", {
            "from": home, "game_id": game["game_id"], "code": game["code"], "host_token": game["host_token"],
        }, token)
        self.assertEqual(status, 409)
        self.assertEqual(self.api.presence_heartbeat(away, target)[1]["knocks"], [])

    def test_presence_name_accepts_spaces_and_refuses_markup(self) -> None:
        self.listed("Away Player_2")
        for name in ("<b>Guest</b>", "A&B", "A\nB", " "):
            self.assertEqual(self.api.create_presence(IDENTITY, name)[0], 400)
        self.assertEqual([row["name"] for row in self.api.list_presence(IDENTITY)[1]["players"]], ["Away Player_2"])

    def test_periodic_sweep_updates_health_and_reclaims_presence_slots(self) -> None:
        for index in range(presence.MAX_PRESENCES_PER_ADDRESS):
            self.listed(f"Player {index}")
        self.clock.advance(61)
        self.sweep()
        self.assertEqual(self.api.health()[1]["listed_players"], 0)
        for index in range(presence.MAX_PRESENCES_PER_ADDRESS):
            self.listed(f"Return {index}")

    def test_notes_reject_malformed_base64url(self) -> None:
        _, game = self.api.create_game(IDENTITY, "friend")
        self.api.join_game(IDENTITY, code=game["code"])
        for note in ("=", "A", "AA=", "AA=AA", "aGVsbG8=", "aGVsbG9"):
            self.assertEqual(self.api.leave_note(game["game_id"], game["host_token"], note)[0], 400, note)
        self.assertEqual(self.api.leave_note(game["game_id"], game["host_token"], "aGVsbG8"), (200, {"seq": 1}))

    def test_invitation_from_listing_to_answer(self) -> None:
        home, home_token = self.listed("Home", KEY_A)
        away, away_token = self.listed("Away", KEY_B)
        tag_a, tag_b = presence_tag(KEY_A), presence_tag(KEY_B)
        status, answer = self.api.list_presence(IDENTITY)
        self.assertEqual((status, [(p["name"], p["tag"]) for p in answer["players"]]),
                         (200, [("Home", tag_a), ("Away", tag_b)]))
        self.assertEqual(self.api.list_presence({**IDENTITY, "build": "other"})[1]["players"], [])
        self.assertEqual(self.api.health()[1]["listed_players"], 2)
        # A listed player is not an open game.
        self.assertEqual(self.api.list_games(IDENTITY)[1]["games"], [])

        _, game = self.api.create_game(IDENTITY, "friend", name="Home")
        game_id, code = game["game_id"], game["code"]
        self.assertEqual(self.api.knock(away, home, home_token, game_id, code, game["host_token"]), (200, {"delivered": True}))
        self.assertEqual(self.api.knock(away, home, home_token, game_id, code, game["host_token"])[0], 200)   # repeat: no second knock
        status, beat = self.api.presence_heartbeat(away, away_token)
        self.assertEqual(status, 200)
        (knock,) = beat["knocks"]
        self.assertEqual((knock["from"], knock["name"], knock["tag"], knock["game_id"], knock["code"]),
                         (home, "Home", tag_a, game_id, code))
        self.assertEqual(self.api.presence_heartbeat(home, home_token)[1]["knocks"], [])

        # Notes need a second player.
        self.assertEqual(self.api.leave_note(game_id, game["host_token"], "aGVsbG8")[0], 409)
        _, joined = self.api.join_game(IDENTITY, code=code, name="Away")
        join_token = joined["join_token"]
        # The knock is gone once its game has its guest.
        self.assertEqual(self.api.presence_heartbeat(away, away_token)[1]["knocks"], [])

        self.assertEqual(self.api.leave_note(game_id, game["host_token"], "Y2hhbGxlbmdl"), (200, {"seq": 1}))
        self.assertEqual(self.api.leave_note(game_id, game["host_token"], "c2Vjb25k"), (200, {"seq": 2}))
        self.assertEqual(self.api.heartbeat(game_id, join_token)[1]["peer_notes"], 2)
        self.assertEqual(self.api.heartbeat(game_id, game["host_token"])[1]["peer_notes"], 0)
        self.assertEqual(self.api.read_notes(game_id, join_token)[1],
                         {"notes": [{"seq": 1, "note": "Y2hhbGxlbmdl"}, {"seq": 2, "note": "c2Vjb25k"}], "last": 2})
        self.assertEqual(self.api.read_notes(game_id, join_token, after=1)[1]["notes"],
                         [{"seq": 2, "note": "c2Vjb25k"}])
        # A side never reads its own notes back, and the answer goes the other way.
        self.assertEqual(self.api.read_notes(game_id, game["host_token"])[1], {"notes": [], "last": 0})
        self.assertEqual(self.api.leave_note(game_id, join_token, "YWNjZXB0"), (200, {"seq": 1}))
        self.assertEqual(self.api.read_notes(game_id, game["host_token"])[1]["notes"], [{"seq": 1, "note": "YWNjZXB0"}])

        self.assertEqual(self.api.delete_presence(home, home_token), (200, {"deleted": True}))
        self.assertEqual(self.api.presence_heartbeat(home, home_token)[0], 404)
        self.assertEqual([p["name"] for p in self.api.list_presence(IDENTITY)[1]["players"]], ["Away"])

    def test_notes_are_validated_and_capped(self) -> None:
        _, game = self.api.create_game(IDENTITY, "friend")
        _, joined = self.api.join_game(IDENTITY, code=game["code"])
        game_id, token = game["game_id"], game["host_token"]
        for bad in ("", "has space", "x" * 1401, "<b>", 5, None):
            self.assertEqual(self.api.request("POST", f"/v1/games/{game_id}/notes", {"note": bad}, token)[0], 400, bad)
        self.assertEqual(self.api.request("POST", f"/v1/games/{game_id}/notes", {"note": "ok", "x": 1}, token)[0], 400)
        self.assertEqual(self.api.leave_note(game_id, "bogus", "ok")[0], 401)
        self.assertEqual(self.api.request("GET", f"/v1/games/{game_id}/notes?after=x", token=token)[0], 400)
        self.assertEqual(self.api.request("GET", f"/v1/games/{game_id}/notes?before=1", token=token)[0], 400)
        for index in range(registry.MAX_NOTES_PER_SIDE):
            self.assertEqual(self.api.leave_note(game_id, token, "bm90ZQ")[1], {"seq": index + 1})
        status, answer = self.api.leave_note(game_id, token, "bm90ZQ")
        self.assertEqual((status, answer["error"]["code"]), (409, "notes_full"))
        self.assertEqual(self.api.leave_note(game_id, joined["join_token"], "bm90ZQ")[0], 200)   # the other side is separate
        self.assertEqual(len(self.api.read_notes(game_id, joined["join_token"], after=30)[1]["notes"]), 2)

    def test_tokens_do_not_cross_between_games_and_presences(self) -> None:
        home, home_token = self.listed("Home")
        away, away_token = self.listed("Away")
        _, game = self.api.create_game(IDENTITY, "friend")
        game_id, code = game["game_id"], game["code"]
        # A game token is not a presence token and the reverse.
        self.assertEqual(self.api.presence_heartbeat(home, game["host_token"])[0], 403)
        self.assertEqual(self.api.heartbeat(game_id, home_token)[0], 403)
        self.assertEqual(self.api.delete_game(game_id, home_token)[0], 403)
        self.assertEqual(self.api.presence_heartbeat(home, away_token)[0], 403)
        self.assertEqual(self.api.presence_heartbeat(home, "bogus")[0], 401)
        # Knocking needs the caller's own presence token.
        self.assertEqual(self.api.knock(away, home, away_token, game_id, code, game["host_token"])[0], 403)
        self.assertEqual(self.api.knock(away, home, game["host_token"], game_id, code, game["host_token"])[0], 403)
        self.assertEqual(self.api.knock(home, home, home_token, game_id, code, game["host_token"])[1]["error"]["code"], "knock_self")
        self.assertEqual(self.api.knock("0" * 32, home, home_token, game_id, code, game["host_token"])[0], 404)
        # The game must be a waiting friend game with that code.
        wrong = "".join("A" if c != "A" else "B" for c in code)
        self.assertEqual(self.api.knock(away, home, home_token, game_id, wrong, game["host_token"])[1]["error"]["code"], "game_not_waiting")
        _, open_game = self.api.create_game(IDENTITY, "open")
        self.assertEqual(self.api.request("POST", f"/v1/presence/{away}/knock",
                                          {"from": home, "game_id": open_game["game_id"], "code": code,
                                           "host_token": open_game["host_token"]}, home_token)[0], 409)
        # Players with different game data cannot invite each other.
        other = self.api.create_presence({**IDENTITY, "build": "other"}, "Other")[1]["presence_id"]
        self.assertEqual(self.api.knock(other, home, home_token, game_id, code, game["host_token"])[1]["error"]["code"],
                         "identity_mismatch")
        self.assertEqual(self.api.presence_heartbeat(away, away_token)[1]["knocks"], [])

    def many_sources(self) -> None:
        """Every test request comes from one address; let it act as many for the knock caps."""
        for item in (patch.object(presence, "MAX_PRESENCES_PER_ADDRESS", presence.MAX_KNOCKS + 3),
                     patch.object(presence, "MAX_KNOCKS_PER_SOURCE", presence.MAX_KNOCKS + 3)):
            item.start()
            self.addCleanup(item.stop)
        self.running.service.api._limit_knock = KeyedRateLimiter(1000)

    def test_knocks_are_capped_expire_and_follow_their_game(self) -> None:
        self.many_sources()
        target, target_token = self.listed("Target")
        senders = []
        for index in range(presence.MAX_KNOCKS + 1):
            sender, token = self.listed(f"Sender{index}")
            _, game = self.api.create_game(IDENTITY, "friend")
            senders.append((sender, token, game))
            status, answer = self.api.knock(target, sender, token, game["game_id"], game["code"], game["host_token"])
            self.assertEqual(status, 200, answer)
        # A full set drops its oldest knock instead of refusing newer ones.
        knocks = self.api.presence_heartbeat(target, target_token)[1]["knocks"]
        self.assertEqual([k["from"] for k in knocks], [sender for sender, _, _ in senders[1:]])
        self.assertTrue(all("source" not in k for k in knocks))
        # Deleting an invitation's game withdraws the knock.
        _, _, second = senders[1]
        self.api.delete_game(second["game_id"], second["host_token"])
        self.assertEqual(len(self.api.presence_heartbeat(target, target_token)[1]["knocks"]), presence.MAX_KNOCKS - 1)
        # Old knocks lapse after KNOCK_TTL (30 s); heartbeats keep the presence itself alive.
        self.assertEqual(presence.KNOCK_TTL, 30.0)
        self.clock.advance(presence.KNOCK_TTL - 1)
        self.assertEqual(len(self.api.presence_heartbeat(target, target_token)[1]["knocks"]), presence.MAX_KNOCKS - 1)
        self.clock.advance(1)
        self.assertEqual(self.api.presence_heartbeat(target, target_token)[1]["knocks"], [])

    def test_recipient_dismisses_knocks_in_its_heartbeat(self) -> None:
        target, target_token = self.listed("Target")
        sender, token = self.listed("Sender", KEY_A)
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(target, sender, token, game["game_id"], game["code"], game["host_token"])[0], 200)
        path = f"/v1/presence/{target}/heartbeat"
        for bad in ({"dismiss": "x"}, {"dismiss": ["0" * 31]}, {"dismiss": ["0" * 32] * (presence.MAX_DISMISS + 1)},
                    {"other": []}, []):
            self.assertEqual(self.api.request("POST", path, bad, target_token)[0], 400, bad)
        self.assertEqual(len(self.api.presence_heartbeat(target, target_token)[1]["knocks"]), 1)
        status, answer = self.api.request("POST", path, {"dismiss": ["0" * 32, game["game_id"]]}, target_token)
        self.assertEqual((status, answer["knocks"]), (200, []), answer)
        self.assertEqual(self.api.presence_heartbeat(target, target_token)[1]["knocks"], [])
        # The dismissed knock's source may not knock this player again for a while, even with a
        # new key and presence; other recipients are not affected.
        fresh, fresh_token = self.listed("Fresh", KEY_B)
        _, game = self.api.create_game(IDENTITY, "friend")
        refused = self.api.knock(target, fresh, fresh_token, game["game_id"], game["code"], game["host_token"])
        self.assertError(refused, 429, "knock_declined")
        third, _ = self.listed("Third")
        self.assertEqual(self.api.knock(third, fresh, fresh_token, game["game_id"], game["code"],
                                        game["host_token"])[0], 200)
        for _ in range(int(presence.KNOCK_BLOCK // 30)):
            self.clock.advance(30)
            self.assertEqual(self.api.presence_heartbeat(target, target_token)[0], 200)
            self.assertEqual(self.api.presence_heartbeat(fresh, fresh_token)[0], 200)
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(target, fresh, fresh_token, game["game_id"], game["code"],
                                        game["host_token"])[0], 200)
        # Deleting a presence still takes no body.
        self.assertEqual(self.api.request("DELETE", f"/v1/presence/{target}", {"dismiss": []}, target_token)[0], 400)

    def test_one_source_holds_two_knocks_and_is_rate_limited_per_recipient(self) -> None:
        cap = patch.object(presence, "MAX_PRESENCES_PER_ADDRESS", 8)
        cap.start()
        self.addCleanup(cap.stop)
        target, target_token = self.listed("Target")
        other_target, _ = self.listed("OtherTarget")
        # New keys and presences from one address share its two slots at the recipient.
        senders = [self.listed(f"Sender{index}", f"{index:02x}" * 16) for index in range(3)]
        games = []
        for sender, token in senders:
            _, game = self.api.create_game(IDENTITY, "friend")
            games.append(game)
            self.assertEqual(self.api.knock(target, sender, token, game["game_id"], game["code"],
                                            game["host_token"])[0], 200)
        knocks = self.api.presence_heartbeat(target, target_token)[1]["knocks"]
        self.assertEqual([k["from"] for k in knocks], [senders[1][0], senders[2][0]])
        # Knocks per source and recipient are rate limited; another recipient is not affected.
        sender, token = senders[0]
        status = 200
        for _ in range(presence.KNOCKS_PER_TARGET_PER_MIN):
            _, game = self.api.create_game(IDENTITY, "friend")
            status, answer = self.api.knock(target, sender, token, game["game_id"], game["code"], game["host_token"])
            if status != 200:
                break
        self.assertEqual((status, answer["error"]["code"]), (429, "rate_limited"))
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(other_target, sender, token, game["game_id"], game["code"],
                                        game["host_token"])[0], 200)

    def test_a_taken_knock_can_still_be_dismissed(self) -> None:
        clock = [0.0]
        board = presence.PresenceBoard(self.running.service.api._config, lambda: clock[0])
        from pvp_service.validation import Identity
        identity = Identity(**IDENTITY)
        target = board.create(identity, "Target", "", "192.0.2.1")
        sender = board.create(identity, "Sender", "", "198.51.100.9")
        board.knock(target, sender, "1" * 32, "ABCDEF", sender.owner)
        target.knocks.clear()                       # taken: its game was joined
        board.dismiss(target, ["1" * 32])
        other = board.create(identity, "Other", "", "198.51.100.9")
        with self.assertRaises(presence.ApiError):
            board.knock(target, other, "2" * 32, "ABCDEF", other.owner)
        clock[0] += presence.KNOCK_BLOCK
        board.knock(target, other, "2" * 32, "ABCDEF", other.owner)
        self.assertEqual(len(target.recent), 1)

    def test_board_keeps_sources_apart(self) -> None:
        clock = [0.0]
        board = presence.PresenceBoard(self.running.service.api._config, lambda: clock[0])
        from pvp_service.validation import Identity
        identity = Identity(**IDENTITY)
        target = board.create(identity, "Target", "", "192.0.2.1")
        senders = [board.create(identity, f"S{index}", "", f"10.0.0.{2 + index // 2}") for index in range(6)]
        for index, sender in enumerate(senders):
            board.knock(target, sender, f"{index:032x}", "ABCDEF", sender.owner)
        # Three sources with two knocks each: the full set of five dropped the oldest one.
        self.assertEqual([k["from"] for k in target.knocks], [s.presence_id for s in senders[1:]])
        board.dismiss(target, [f"{2:032x}"])
        self.assertEqual([k["from"] for k in target.knocks], [s.presence_id for s in senders[1:] if s is not senders[2]])

    def board(self) -> tuple[presence.PresenceBoard, list[float], object]:
        clock = [0.0]
        board = presence.PresenceBoard(self.running.service.api._config, lambda: clock[0])
        from pvp_service.validation import Identity
        return board, clock, Identity(**IDENTITY)

    def test_knocks_name_the_sender_network_opaquely_per_recipient(self) -> None:
        """v7 review F1: each knock carries ``block``, an HMAC of the service secret over the
        recipient's presence id and the sender's block (IPv4 address or IPv6 /48), so the recipient
        counts junk per network however many presences or keys it uses; the id names no address and
        differs per recipient and per secret."""
        from pvp_service.tokens import TokenSigner
        signer = self.running.service.api._signer
        target, target_token = self.listed("Target", KEY_A)
        other, other_token = self.listed("Other", "c3" * 16)
        blocks = []
        for name, key in (("Junk1", KEY_B), ("Junk2", None)):        # two presences, two keys, one network
            sender, sender_token = self.listed(name, key)
            for recipient in (target, other):
                _, game = self.api.create_game(IDENTITY, "friend")
                status, _ = self.api.knock(recipient, sender, sender_token, game["game_id"], game["code"],
                                           game["host_token"])
                self.assertEqual(status, 200)
            self.api.delete_presence(sender, sender_token)
        for recipient, token in ((target, target_token), (other, other_token)):
            _, beat = self.api.presence_heartbeat(recipient, token)
            blocks.append({knock["block"] for knock in beat["knocks"]})
            self.assertEqual(len(beat["knocks"]), 2)
        (to_target,), (to_other,) = blocks
        self.assertEqual(to_target, signer.knock_block(target, "127.0.0.1"))
        self.assertRegex(to_target, "^[0-9a-f]{16}$")
        self.assertNotEqual(to_target, to_other)                    # recipients cannot match their ids
        self.assertNotIn("127", to_target)
        # The block is the /48 for IPv6: /64s of one /48 share it, another /48 does not.
        self.assertEqual(signer.knock_block(target, presence.block_key("2001:db8:1:2::/64")),
                         signer.knock_block(target, presence.block_key("2001:db8:1:ff::/64")))
        self.assertNotEqual(signer.knock_block(target, "2001:db8:1::/48"), signer.knock_block(target, "2001:db8:2::/48"))
        self.assertNotEqual(TokenSigner(b"another secret, 32 bytes long..").knock_block(target, "127.0.0.1"), to_target)

    def test_ipv6_knock_sources_are_blocked_and_capped_by_their_48(self) -> None:
        """v5 re-review #3: rotating /64s (or /56s) inside one /48 neither escapes a dismissal nor
        the per-source pending cap; another /48 and IPv4 sources are unaffected."""
        self.assertEqual(presence.block_key("2001:db8:1:2::/64"), "2001:db8:1::/48")
        self.assertEqual(presence.block_key("203.0.113.9"), "203.0.113.9")
        self.assertEqual(presence.block_key("not-an-address/64"), "not-an-address/64")
        board, clock, identity = self.board()
        target = board.create(identity, "Target", "", "192.0.2.1")
        first = board.create(identity, "First", "", "2001:db8:1:1::/64")
        board.knock(target, first, "1" * 32, "ABCDEF", first.owner)
        board.dismiss(target, ["1" * 32])
        self.assertEqual(set(target.blocked), {"2001:db8:1::/48"})
        for source in ("2001:db8:1:2::/64", "2001:db8:1:ff00::/64"):
            rotated = board.create(identity, "Rotated", "", source)
            with self.assertRaises(presence.ApiError) as refused:
                board.knock(target, rotated, "2" * 32, "ABCDEF", rotated.owner)
            self.assertEqual(refused.exception.code, "knock_declined")
        elsewhere = board.create(identity, "Elsewhere", "", "2001:db8:2:1::/64")
        board.knock(target, elsewhere, "3" * 32, "ABCDEF", elsewhere.owner)
        # Pending knocks per source count the /48: three /64s of one /48 hold two slots.
        other = board.create(identity, "Other", "", "198.51.100.2")
        for index, source in enumerate(("2001:db8:5:1::/64", "2001:db8:5:2::/64", "2001:db8:5:3::/64")):
            sender = board.create(identity, f"S{index}", "", source)
            board.knock(other, sender, f"{index + 4:032x}", "ABCDEF", sender.owner)
        self.assertEqual([k["game_id"] for k in other.knocks], [f"{5:032x}", f"{6:032x}"])

    def test_listed_players_carry_a_mark_only_the_service_can_make(self) -> None:
        """v6 combined review N3: the mark shown after a repeated name is an HMAC of the service
        secret over the tag, not a hash anyone can grind offline; the same key keeps its mark, the
        create answer, the list and a knock all carry it, and a presence without a key has none."""
        from pvp_service.tokens import TokenSigner
        signer = self.running.service.api._signer
        home, home_token = self.listed("Home", KEY_A)
        status, answer = self.api.create_presence(IDENTITY, "Away", KEY_B)
        away, away_token, away_mark = answer["presence_id"], answer["token"], answer["mark"]
        self.assertEqual(away_mark, signer.presence_mark(presence_tag(KEY_B)))
        self.assertRegex(away_mark, "^[0-9a-f]{16}$")
        self.assertNotEqual(away_mark, presence_tag(KEY_B))
        self.assertNotEqual(away_mark, TokenSigner(b"another secret, 32 bytes long..").presence_mark(presence_tag(KEY_B)))
        _, plain = self.api.create_presence(IDENTITY, "Plain")
        self.assertEqual(plain["mark"], "")
        _, listing = self.api.list_presence(IDENTITY)
        marks = {row["name"]: row["mark"] for row in listing["players"]}
        self.assertEqual(marks, {"Home": signer.presence_mark(presence_tag(KEY_A)), "Away": away_mark, "Plain": ""})
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(home, away, away_token, game["game_id"], game["code"], game["host_token"])[0], 200)
        _, beat = self.api.presence_heartbeat(home, home_token)
        (knock,) = beat["knocks"]
        self.assertEqual((knock["tag"], knock["mark"]), (presence_tag(KEY_B), away_mark))
        # The key holder coming back keeps its mark.
        _, again = self.api.create_presence(IDENTITY, "Away", KEY_B)
        self.assertEqual(again["mark"], away_mark)

    def test_ipv6_presences_are_also_counted_per_48(self) -> None:
        """v6 combined review N1: one IPv6 subscriber (a /48) cannot fill the 500 presences by
        rotating /64s: four per /64 and PVP_BLOCK48_CAP (16 by default, v7 review F2) per /48;
        another /48 and IPv4 are unaffected, and a removed presence frees its /48 slot. The 429
        names the network, not "this address", and the cap is logged without the block."""
        board, clock, identity = self.board()
        cap = self.running.service.api._config.block48_cap
        self.assertEqual(cap, 16)
        listed = []
        for index in range(cap):
            listed.append(board.create(identity, f"P{index}", "", f"2001:db8:7:{index // 4 + 1}::/64"))
        with self.assertLogs("pvp_service.presence", "WARNING") as logs:
            with self.assertRaises(presence.ApiError) as refused:
                board.create(identity, "Ninth", "", "2001:db8:7:ff::/64")       # a fresh /64 of the same /48
        self.assertEqual(refused.exception.code, "too_many_presences")
        self.assertIn("your network", refused.exception.message)
        self.assertNotIn("this address", refused.exception.message)
        self.assertIn("cap of 16 presences (PVP_BLOCK48_CAP)", logs.output[0])
        self.assertNotIn("2001:db8", "".join(logs.output))
        with self.assertRaises(presence.ApiError) as own:                   # the per-/64 cap still says address
            board.create(identity, "Fifth", "", "2001:db8:7:1::/64")
        self.assertIn("this address", own.exception.message)
        board.create(identity, "Other48", "", "2001:db8:8:1::/64")
        for index in range(presence.MAX_PRESENCES_PER_ADDRESS):
            board.create(identity, f"V4{index}", "", "198.51.100.7")
        board.remove(listed[0])
        board.create(identity, "Back", "", "2001:db8:7:ff::/64")
        with self.assertRaises(presence.ApiError):
            board.create(identity, "Again", "", "2001:db8:7:fe::/64")

    def test_a_dismissal_finds_its_source_through_the_registry(self) -> None:
        """v5 re-review #3: a knock pushed out of the recipient's recent list (16 entries) is still
        traced to the source that created its friend game, while that game lives."""
        board, clock, identity = self.board()
        target = board.create(identity, "Target", "", "192.0.2.1")
        sender = board.create(identity, "Sender", "", "198.51.100.9")
        board.knock(target, sender, "1" * 32, "ABCDEF", sender.owner)
        target.recent.clear()                       # a flood of other knocks pushed it out
        board.dismiss(target, ["1" * 32], lambda game_id: "198.51.100.9" if game_id == "1" * 32 else None)
        self.assertIn("198.51.100.9", target.blocked)
        board.dismiss(target, ["2" * 32], lambda game_id: None)      # an unknown game blocks nothing
        self.assertEqual(set(target.blocked), {"198.51.100.9"})
        # Through the API: the heartbeat's dismissal reaches the game's creator.
        home, home_token = self.listed("Home")
        away, away_token = self.listed("Away", KEY_A)
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(home, away, away_token, game["game_id"], game["code"], game["host_token"])[0], 200)
        api = self.running.service.api
        api._presence.get(home).recent.clear()
        path = f"/v1/presence/{home}/heartbeat"
        self.assertEqual(self.api.request("POST", path, {"dismiss": [game["game_id"]]}, home_token)[0], 200)
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertError(self.api.knock(home, away, away_token, game["game_id"], game["code"], game["host_token"]),
                         429, "knock_declined")

    def test_a_recipient_takes_a_bounded_number_of_knocks_per_minute(self) -> None:
        """v5 re-review #3: however many sources knock, one recipient takes at most
        KNOCKS_PER_RECIPIENT_PER_MIN knocks a minute; the budget refills over the minute."""
        board, clock, identity = self.board()
        target = board.create(identity, "Target", "", "192.0.2.1")
        limit = presence.KNOCKS_PER_RECIPIENT_PER_MIN
        senders = [board.create(identity, f"S{index}", "", f"10.0.{index}.9") for index in range(limit + 1)]
        for index, sender in enumerate(senders[:limit]):
            board.knock(target, sender, f"{index:032x}", "ABCDEF", sender.owner)
        with self.assertRaises(presence.ApiError) as refused:
            board.knock(target, senders[-1], "f" * 32, "ABCDEF", senders[-1].owner)
        self.assertEqual((refused.exception.status, refused.exception.code), (429, "knocks_busy"))
        # Repeating a pending knock costs nothing; the budget refills (one knock per 60/limit s).
        board.knock(target, senders[limit - 1], f"{limit - 1:032x}", "ABCDEF", senders[limit - 1].owner)
        clock[0] += 60.0 / limit
        board.knock(target, senders[-1], "f" * 32, "ABCDEF", senders[-1].owner)
        other = board.create(identity, "Other", "", "198.51.100.2")
        board.knock(other, senders[0], "e" * 32, "ABCDEF", senders[0].owner)    # other recipients unaffected

    def test_silent_presence_expires_and_per_address_cap(self) -> None:
        first, token = self.listed("First")
        for index in range(presence.MAX_PRESENCES_PER_ADDRESS - 1):
            self.listed(f"More{index}")
        status, answer = self.api.create_presence(IDENTITY, "TooMany")
        self.assertEqual((status, answer["error"]["code"]), (429, "too_many_presences"))
        self.clock.advance(61)
        self.assertEqual(self.api.list_presence(IDENTITY)[1]["players"], [])
        self.assertEqual(self.api.presence_heartbeat(first, token)[0], 404)
        self.listed("Again")
        for bad in ({"tag": "a" * 16}, {"tag_key": "has space"}, {"tag_key": "a" * 31}, {"tag_key": "a" * 65},
                    {"tag_key": "A" * 32}, {"tag_key": 5}, {"extra": 1}):
            self.assertEqual(self.api.request("POST", "/v1/presence", {**IDENTITY, **bad})[0], 400, bad)
        self.assertEqual(self.api.request("PUT", "/v1/presence", {})[0], 405)

    def test_tag_is_the_fingerprint_of_a_key_and_cannot_be_copied(self) -> None:
        self.assertEqual(presence_tag(KEY_A), hashlib.sha256(b"pvp-presence-tag:" + KEY_A.encode()).hexdigest()[:16])
        first, first_token = self.listed("Home", KEY_A)
        # Another player who copies the public tag cannot send it: only a key is accepted.
        copied = {**IDENTITY, "name": "Home", "tag": presence_tag(KEY_A)}
        self.assertEqual(self.api.request("POST", "/v1/presence", copied)[0], 400)
        self.listed("Home", KEY_B)
        tags = [row["tag"] for row in self.api.list_presence(IDENTITY)[1]["players"]]
        self.assertEqual(sorted(tags), sorted([presence_tag(KEY_A), presence_tag(KEY_B)]))
        # The key holder coming back replaces its older presence instead of being listed twice.
        again, _ = self.listed("Home", KEY_A)
        players = self.api.list_presence(IDENTITY)[1]["players"]
        self.assertEqual(sorted((p["presence_id"], p["tag"]) for p in players if p["tag"] == presence_tag(KEY_A)),
                         [(again, presence_tag(KEY_A))])
        self.assertEqual(self.api.presence_heartbeat(first, first_token)[0], 404)

    def test_one_pending_knock_per_sender(self) -> None:
        self.many_sources()
        target, target_token = self.listed("Target")
        sender, token = self.listed("Sender", KEY_A)
        other, other_token = self.listed("Other", KEY_B)
        games = [self.api.create_game(IDENTITY, "friend")[1] for _ in range(presence.MAX_KNOCKS + 1)]
        for game in games:
            status, answer = self.api.knock(target, sender, token, game["game_id"], game["code"], game["host_token"])
            self.assertEqual(status, 200, answer)
        (knock,) = self.api.presence_heartbeat(target, target_token)[1]["knocks"]
        self.assertEqual((knock["from"], knock["game_id"]), (sender, games[-1]["game_id"]))
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(target, other, other_token, game["game_id"], game["code"],
                                        game["host_token"])[0], 200)
        knocks = self.api.presence_heartbeat(target, target_token)[1]["knocks"]
        self.assertEqual([k["from"] for k in knocks], [sender, other])

    def test_a_busy_presence_stays_listed_for_status_aware_callers_and_takes_no_knocks(self) -> None:
        """v10 (owner decision: a busy friend is shown "In a game"): a player who searches or plays
        keeps its presence with heartbeats that say in_game. It is listed with its status to a
        caller that asks (statuses=1), hidden from one that does not (what a v9 client always saw),
        refuses knocks (409 presence_busy), loses its pending knocks, and comes back on available.
        Its age keeps counting from creation; the idle expiry is unchanged."""
        busy, busy_token = self.listed("Busy", KEY_A)
        sender, token = self.listed("Sender", KEY_B)
        status, created = self.api.create_presence(IDENTITY, "Third")
        self.assertEqual((status, created["status"]), (201, "available"))     # the capability marker
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(busy, sender, token, game["game_id"], game["code"], game["host_token"])[0], 200)
        rows = self.api.list_presence(IDENTITY, statuses=True)[1]["players"]
        self.assertEqual([(row["name"], row["status"]) for row in rows],
                         [("Busy", "available"), ("Sender", "available"), ("Third", "available")])
        self.assertNotIn("status", self.api.list_presence(IDENTITY)[1]["players"][0])     # unchanged answer
        self.clock.advance(5)
        status, beat = self.api.presence_heartbeat(busy, busy_token, status="in_game")
        self.assertEqual((status, beat["knocks"]), (200, []))                # its pending knock is gone
        self.assertEqual([row["name"] for row in self.api.list_presence(IDENTITY)[1]["players"]], ["Sender", "Third"])
        rows = {row["name"]: row for row in self.api.list_presence(IDENTITY, statuses=True)[1]["players"]}
        self.assertEqual((rows["Busy"]["status"], rows["Busy"]["age"], rows["Busy"]["tag"]),
                         ("in_game", 5, presence_tag(KEY_A)))
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertError(self.api.knock(busy, sender, token, game["game_id"], game["code"], game["host_token"]),
                         409, "presence_busy")
        # A busy player may still knock (a challenger searches right after it sends its challenge).
        self.assertEqual(self.api.knock(sender, busy, busy_token, game["game_id"], game["code"],
                                        game["host_token"])[0], 200)
        # A heartbeat without a status keeps it; a dismissal alone keeps it too.
        self.assertEqual(self.api.presence_heartbeat(busy, busy_token)[0], 200)
        self.assertEqual(self.api.presence_heartbeat(busy, busy_token, dismiss=["0" * 32])[0], 200)
        self.assertEqual(self.api.list_presence(IDENTITY, statuses=True)[1]["players"][0]["status"], "in_game")
        self.clock.advance(50)
        for who, secret in ((sender, token), (created["presence_id"], created["token"])):
            self.assertEqual(self.api.presence_heartbeat(who, secret)[0], 200)
        self.assertEqual(self.api.presence_heartbeat(busy, busy_token, status="available")[0], 200)
        _, game = self.api.create_game(IDENTITY, "friend")
        self.assertEqual(self.api.knock(busy, sender, token, game["game_id"], game["code"], game["host_token"])[0], 200)
        self.assertEqual(len(self.api.presence_heartbeat(busy, busy_token)[1]["knocks"]), 1)
        self.assertEqual([row["name"] for row in self.api.list_presence(IDENTITY)[1]["players"]],
                         ["Busy", "Sender", "Third"])
        # Still idle-expired like any presence.
        self.assertEqual(self.api.presence_heartbeat(busy, busy_token, status="in_game")[0], 200)
        self.clock.advance(61)
        self.sweep()
        self.assertEqual(self.api.presence_heartbeat(busy, busy_token)[0], 404)

    def test_presence_status_and_statuses_flag_are_validated(self) -> None:
        target, token = self.listed("Target")
        path = f"/v1/presence/{target}/heartbeat"
        for bad in ({"status": "away"}, {"status": 1}, {"status": None}, {"status": "IN_GAME"},
                    {"status": "in_game", "dismiss": "x"}, {"status": "in_game", "other": 1}):
            self.assertEqual(self.api.request("POST", path, bad, token)[0], 400, bad)
        # A refused body changes nothing (the status is checked before anything takes effect).
        self.assertEqual(self.api.list_presence(IDENTITY, statuses=True)[1]["players"][0]["status"], "available")
        self.assertEqual(self.api.request("POST", path, {}, token)[0], 200)
        self.assertEqual(self.api.request("POST", path, {"status": "in_game", "dismiss": []}, token)[0], 200)
        query = "&".join(f"{key}={value}" for key, value in IDENTITY.items())
        for flag in ("statuses=0", "statuses=", "statuses=1&statuses=1", "busy=1"):
            self.assertEqual(self.api.request("GET", f"/v1/presence?{query}&{flag}")[0], 400, flag)
        self.assertEqual(self.api.request("GET", f"/v1/games?{query}&statuses=1")[0], 400)   # presence only


if __name__ == "__main__":
    unittest.main()
