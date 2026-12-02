# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Tests of the UDP relay, end to end on loopback."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import time
import unittest
from unittest import mock

from support import IDENTITY, LOOPBACK, QUIET, FakeClock, ServiceTestCase, make_config

from pvp_service import protocol
from pvp_service.api_client import ApiClient
from pvp_service.background import BackgroundService
from pvp_service.protocol import (
    CHALLENGE_SIZE,
    HELLO_SIZE,
    MSG_BYE,
    MSG_CHALLENGE,
    MSG_DATA,
    MSG_HELLO,
    MSG_KEEPALIVE,
    MSG_PROVE,
    PROTOCOL_VERSION,
    SESSION_OVERHEAD,
    STATUS_CLOSED,
    STATUS_READY,
    STATUS_REJECTED,
    STATUS_WAITING,
)
from pvp_service.relay import CHALLENGE_PERIOD, SOURCE_CHALLENGES_PER_SEC, UNVERIFIED_REPLIES_PER_SEC
from pvp_service.relay_client import RelayClosed, RelayRejected
from pvp_service.tokens import ROLE_HOST, ROLE_JOIN, TokenSigner
from pvp_service.validation import Identity

REJECTED = bytes((STATUS_REJECTED, PROTOCOL_VERSION))


def drain(client, quiet: float = QUIET) -> list[bytes]:
    """Collect payloads until none has arrived for ``quiet`` seconds."""
    received = []
    while (payload := client.receive(quiet)) is not None:
        received.append(payload)
    return received


def record_sent(client) -> list[bytes]:
    """Make ``client`` keep a copy of every datagram it sends."""
    sent: list[bytes] = []
    transmit = client._transmit

    def recording(datagram: bytes) -> None:
        sent.append(datagram)
        transmit(datagram)

    client._transmit = recording
    return sent


class RawTunnel:
    """A bare UDP socket that speaks the handshake by hand.

    It lets a test send what no proper client would, and see every byte the
    relay answers.
    """

    def __init__(self, test: ServiceTestCase, credential: str | None = None) -> None:
        self._relay = (LOOPBACK, test.running.relay_port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((LOOPBACK, 0))
        test.addCleanup(self._sock.close)
        self.claim = b""
        self.key = b""
        if credential is not None:
            self.use(credential)
        self.send_key = self.recv_key = b""
        self.seq = 0

    @property
    def addr(self) -> tuple[str, int]:
        return self._sock.getsockname()

    def use(self, credential: str) -> None:
        raw = base64.urlsafe_b64decode(credential)
        self.claim = bytes((raw[0],)) + raw[2:18] + bytes((raw[1],))
        self.key = raw[18:]

    def hello(self) -> bytes:
        offer = self.claim + os.urandom(protocol.NONCE_BYTES)
        return bytes((MSG_HELLO,)) + offer + protocol.hello_tag(self.key, offer)

    def prove(self, cookie: bytes, nonce: bytes | None = None, key: bytes | None = None) -> bytes:
        nonce = os.urandom(8) if nonce is None else nonce
        key = self.key if key is None else key
        game_raw, role = self.claim[1:17], self.claim[17]
        self.send_key, self.recv_key = protocol.session_keys(key, cookie, nonce)
        self.seq = 0
        return (
            bytes((MSG_PROVE,)) + self.claim + cookie + nonce
            + protocol.proof(key, game_raw, role, cookie, nonce)
        )

    def seal(self, kind: int, payload: bytes = b"", seq: int | None = None) -> bytes:
        if seq is None:
            self.seq += 1
            seq = self.seq
        message = bytes((kind,)) + seq.to_bytes(4, "big") + payload
        return message + protocol.tag(self.send_key, message)

    def send(self, datagram: bytes) -> None:
        self._sock.sendto(datagram, self._relay)

    def receive(self, timeout: float = QUIET) -> bytes | None:
        self._sock.settimeout(timeout)
        try:
            return self._sock.recvfrom(4096)[0]
        except (TimeoutError, ConnectionError):
            return None

    def opened(self, datagram: bytes | None) -> tuple[int, bytes] | None:
        """Check a session datagram from the relay; return (type, payload)."""
        if datagram is None or len(datagram) < SESSION_OVERHEAD:
            return None
        if protocol.tag(self.recv_key, datagram[:-8]) != datagram[-8:]:
            return None
        return datagram[0], datagram[5:-8]

    def register(self) -> int:
        """Run the whole handshake; return the status type."""
        self.send(self.hello())
        challenge = self.receive(1.0)
        assert challenge is not None and challenge[0] == MSG_CHALLENGE, challenge
        self.send(self.prove(challenge[2:2 + protocol.COOKIE_BYTES]))
        answer = self.opened(self.receive(1.0))
        assert answer is not None
        return answer[0]


class RelayEndToEndTests(ServiceTestCase):
    def test_two_players_exchange_datagrams_both_ways(self) -> None:
        created, joined = self.pair()
        host = self.tunnel()
        guest = self.tunnel()

        # The host registers first and is told it is alone...
        self.assertEqual(host.hello(created["relay_credential"]), STATUS_WAITING)
        self.assertFalse(host.peer_present)
        # ...the guest registers and both learn the other is there.
        self.assertEqual(guest.hello(joined["relay_credential"]), STATUS_READY)
        self.assertTrue(host.wait_for_peer(2.0))
        self.assertTrue(guest.peer_present)

        host.send(b"pitch 1")
        self.assertEqual(guest.receive(), b"pitch 1")
        guest.send(b"swing 1")
        self.assertEqual(host.receive(), b"swing 1")

        # Order and content survive a burst in each direction, including
        # empty, binary and full-size payloads.
        outbound = [bytes([n]) * n for n in range(0, 40)] + [b"\x00\xff" * 700]
        for payload in outbound:
            host.send(payload)
        self.assertEqual(drain(guest), outbound)
        for payload in reversed(outbound):
            guest.send(payload)
        self.assertEqual(drain(host), outbound[::-1])

        stats = self.stats()
        self.assertEqual(stats["forwarded"], 2 + 2 * len(outbound))
        self.assertEqual(self.health()["relay_bound_sides"], 2)

    def test_host_may_register_before_anyone_joined(self) -> None:
        created = self.create()
        host = self.tunnel()
        self.assertEqual(host.hello(created["relay_credential"]), STATUS_WAITING)
        joined = self.join(code=created["code"])
        guest = self.tunnel(joined["relay_credential"])
        self.assertTrue(host.wait_for_peer(2.0))
        guest.send(b"hi")
        self.assertEqual(host.receive(), b"hi")

    def test_handshake_may_be_repeated(self) -> None:
        host, guest, created, _ = self.connected_pair()
        for _ in range(3):
            self.assertEqual(host.hello(created["relay_credential"]), STATUS_READY)
        self.assertEqual(self.health()["relay_bound_sides"], 2)
        host.send(b"still here")
        self.assertEqual(guest.receive(), b"still here")

    def test_keepalive_is_answered_with_the_current_status(self) -> None:
        created, joined = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        self.assertEqual(raw.register(), STATUS_WAITING)
        raw.send(raw.seal(MSG_KEEPALIVE))
        self.assertEqual(raw.opened(raw.receive(1.0)), (STATUS_WAITING, b""))
        self.tunnel(joined["relay_credential"])
        self.assertEqual(raw.opened(raw.receive(1.0)), (STATUS_READY, b""))  # unprompted
        raw.send(raw.seal(MSG_KEEPALIVE))
        self.assertEqual(raw.opened(raw.receive(1.0)), (STATUS_READY, b""))

    def test_session_overhead_is_thirteen_bytes(self) -> None:
        host, guest, _, _ = self.connected_pair()
        sent = record_sent(host)
        host.send(b"x" * 100)
        self.assertEqual(guest.receive(), b"x" * 100)
        self.assertEqual(SESSION_OVERHEAD, 13)
        self.assertEqual(len(sent[-1]), 100 + SESSION_OVERHEAD)


class RelayDropTests(ServiceTestCase):
    def test_data_before_both_sides_are_bound_is_dropped(self) -> None:
        created, joined = self.pair()
        host = self.tunnel(created["relay_credential"])
        for n in range(5):
            host.send(b"too early %d" % n)
        host.poll(QUIET)
        self.assertEqual(self.stats()["dropped_no_peer"], 5)

        # Nothing was kept back for the guest: it only sees what is sent
        # once it has registered.
        guest = self.tunnel(joined["relay_credential"])
        self.assertEqual(drain(guest), [])
        host.send(b"now")
        self.assertEqual(drain(guest), [b"now"])
        self.assertEqual(self.stats()["forwarded"], 1)

    def test_data_from_the_guest_before_the_host_is_bound_is_dropped(self) -> None:
        created, joined = self.pair()
        guest = self.tunnel(joined["relay_credential"])
        guest.send(b"anyone?")
        host = self.tunnel(created["relay_credential"])
        self.assertEqual(drain(host), [])

    def test_stranger_without_a_credential_cannot_inject_or_receive(self) -> None:
        host, guest, _, _ = self.connected_pair()
        stranger = RawTunnel(self)
        for datagram in (
            bytes([MSG_DATA]) + b"injected" * 3,
            bytes([MSG_KEEPALIVE]) + bytes(12),
            bytes([MSG_BYE]) + bytes(12),
            bytes([MSG_HELLO]),
            bytes([MSG_PROVE]),
            b"\x7f garbage",
            b"",
        ):
            stranger.send(datagram)
        host.send(b"for the guest only")
        guest.send(b"for the host only")

        self.assertEqual(drain(guest), [b"for the guest only"])
        self.assertEqual(drain(host), [b"for the host only"])
        # One-byte handshakes are too small to be answered at all.
        self.assertIsNone(stranger.receive())
        self.assertTrue(host.peer_present and guest.peer_present)
        self.assertEqual(self.health()["relay_bound_sides"], 2)

    def test_bad_credentials_are_rejected(self) -> None:
        host, guest, created, _ = self.connected_pair()
        credential = created["relay_credential"]
        forged = TokenSigner(b"not the secret" * 4).relay_credential(created["game_id"], ROLE_JOIN)
        unknown = TokenSigner(b"not the secret" * 4).relay_credential("0" * 32, ROLE_JOIN)
        flipped = credential[:-1] + ("A" if credential[-1] != "A" else "B")
        for bad in (forged, unknown, flipped):
            stranger = self.tunnel()
            with self.assertRaises(RelayRejected):
                stranger.hello(bad, timeout=1.0)
            self.assertFalse(stranger.registered)
            self.assertFalse(stranger.send(b"injected"))
        for malformed in ("A" * 63, credential + "A", "x" * 5000, created["host_token"]):
            with self.assertRaises(ValueError):
                self.tunnel().hello(malformed, timeout=1.0)

        host.send(b"real")
        self.assertEqual(drain(guest), [b"real"])
        self.assertEqual(drain(host), [])
        self.assertEqual(self.health()["relay_bound_sides"], 2)
        stats = self.stats()
        self.assertEqual(stats["prove_rejected"], 0)
        self.assertGreaterEqual(stats["hello_rejected"], 3)

    def test_valid_credential_of_another_game_reaches_only_its_own_game(self) -> None:
        host, guest, _, _ = self.connected_pair()
        other_host, other_guest, _, _ = self.connected_pair()
        other_host.send(b"other game")
        host.send(b"this game")
        self.assertEqual(drain(other_guest), [b"other game"])
        self.assertEqual(drain(guest), [b"this game"])
        self.assertEqual(drain(host), [])
        self.assertEqual(drain(other_host), [])

    def test_credential_of_a_deleted_game_is_rejected(self) -> None:
        created, joined = self.pair()
        self.api.delete_game(created["game_id"], created["host_token"])
        with self.assertRaises(RelayRejected):
            self.tunnel().hello(joined["relay_credential"], timeout=1.0)

    def test_oversized_and_malformed_datagrams_are_dropped(self) -> None:
        created, joined = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        self.assertEqual(raw.register(), STATUS_WAITING)
        guest = self.tunnel(joined["relay_credential"])
        self.assertEqual(raw.opened(raw.receive(1.0)), (STATUS_READY, b""))

        raw.send(raw.seal(MSG_DATA, b"x" * 1401))          # one byte too long
        raw.send(raw.seal(MSG_DATA, b"x" * 9000))
        raw.send(raw.seal(MSG_KEEPALIVE, b"extra"))
        raw.send(b"\x09unknown type")
        raw.send(raw.seal(MSG_DATA, b"y" * 1400))          # exactly the limit
        self.assertEqual(drain(guest), [b"y" * 1400])
        stats = self.stats()
        self.assertEqual(stats["dropped_oversize"], 2)
        self.assertEqual(stats["dropped_malformed"], 2)
        with self.assertRaises(ValueError):
            guest.send(b"z" * 1401)

    def test_relay_survives_a_player_whose_socket_is_gone(self) -> None:
        host, guest, _, _ = self.connected_pair()
        guest.close(send_bye=False)   # vanishes without a word
        for n in range(20):
            host.send(b"into the void %d" % n)
        host.poll(QUIET)
        # The relay is still serving: a new pair works at once.
        new_host, new_guest, _, _ = self.connected_pair()
        new_host.send(b"alive")
        self.assertEqual(new_guest.receive(), b"alive")

    def test_relay_survives_an_internal_error(self) -> None:
        host, guest, _, _ = self.connected_pair()
        relay = self.running.service.relay
        original = relay._forward

        def broken(*args: object) -> None:
            raise RuntimeError("simulated bug with secret detail")

        self.running.call(lambda: setattr(relay, "_forward", broken))
        with self.assertLogs("pvp_service.relay", level="ERROR") as logs:
            host.send(b"lost to the bug")
            host.poll(QUIET)
        self.running.call(lambda: setattr(relay, "_forward", original))
        host.send(b"after the bug")
        self.assertEqual(drain(guest), [b"after the bug"])
        self.assertEqual(self.stats()["internal_errors"], 1)
        # Only the exception type is logged: no message, no traceback.
        self.assertEqual([r.exc_info for r in logs.records], [None])
        self.assertNotIn("secret detail", "\n".join(logs.output))


class RelayReachabilityTests(ServiceTestCase):
    """A new address must show it can receive before it gets any DATA."""

    def relay_call(self, datagram: bytes, addr: tuple[str, int]) -> None:
        """Make the relay handle ``datagram`` as if it came from ``addr``.

        This is how the tests forge a source address without raw sockets.
        """
        relay = self.running.service.relay
        self.running.call(lambda: relay.handle_datagram(datagram, addr))

    def test_hello_alone_binds_nothing(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        challenge = raw.receive(1.0)
        self.assertEqual(challenge[:2], bytes((MSG_CHALLENGE, PROTOCOL_VERSION)))
        self.assertEqual(len(challenge), CHALLENGE_SIZE)
        self.assertEqual(self.health()["relay_bound_sides"], 0)
        view = self.api.heartbeat(created["game_id"], created["host_token"])[1]
        self.assertFalse(view["relay_registered"])

    def test_forged_source_cannot_become_a_destination(self) -> None:
        host, guest, created, joined = self.connected_pair()
        attacker = RawTunnel(self, joined["relay_credential"])
        victim = RawTunnel(self)   # an address that never asked for anything
        # The attacker holds the guest's credential and gets a cookie for
        # its own address...
        attacker.send(attacker.hello())
        cookie = attacker.receive(1.0)[2:2 + protocol.COOKIE_BYTES]
        # ...but the cookie is bound to that address: presented "from" the
        # victim it is worthless.
        self.relay_call(attacker.prove(cookie), victim.addr)
        self.assertEqual(victim.receive(1.0), REJECTED)   # bounded refusal
        # A HELLO "from" the victim sends the cookie to the victim only, so
        # the attacker cannot complete the handshake for that address.
        self.relay_call(attacker.hello(), victim.addr)
        self.assertEqual(victim.receive(1.0)[0], MSG_CHALLENGE)
        self.assertIsNone(attacker.receive())
        self.relay_call(attacker.prove(bytes(protocol.COOKIE_BYTES)), victim.addr)
        self.assertEqual(victim.receive(1.0), REJECTED)

        host.send(b"for the real guest")
        self.assertEqual(drain(guest), [b"for the real guest"])
        self.assertIsNone(victim.receive())
        self.assertEqual(self.health()["relay_bound_sides"], 2)
        self.assertEqual(self.stats()["prove_rejected"], 2)

    def test_previous_binding_stays_until_the_new_address_proves_itself(self) -> None:
        host, guest, created, joined = self.connected_pair()
        relay = self.running.service.relay
        guest_retry = RawTunnel(self, joined["relay_credential"])
        # Both players share an admission key. The guest can use its
        # remaining role allowance while the host is still able to move.
        def use_guest_allowance():
            game = self.running.service.registry.get(created["game_id"])
            self.assertEqual(game.owner, game.joiner)
            remaining = int(game.sides[ROLE_JOIN].challenges.tokens)
            with mock.patch.object(relay, "_send", return_value=True) as send:
                for _ in range(remaining):
                    relay.handle_datagram(guest_retry.hello(), guest_retry.addr)
                self.assertEqual(send.call_count, remaining)

        self.running.call(use_guest_allowance)
        mover = RawTunnel(self, created["relay_credential"])
        mover.send(mover.hello())
        cookie = mover.receive(1.0)[2:2 + protocol.COOKIE_BYTES]
        mover.send(mover.prove(cookie, key=b"\x00" * 30))   # wrong key
        self.assertEqual(mover.receive(1.0), REJECTED)
        # Neither the HELLO nor the failed PROVE moved anything.
        guest.send(b"still to the old address")
        self.assertEqual(drain(host), [b"still to the old address"])
        self.assertEqual(self.stats()["rebound"], 0)

        mover.send(mover.prove(cookie))
        self.assertEqual(mover.opened(mover.receive(1.0)), (STATUS_READY, b""))
        guest.send(b"now to the new one")
        self.assertEqual(mover.opened(mover.receive(1.0)), (MSG_DATA, b"now to the new one"))
        self.assertEqual(drain(host), [])
        self.assertEqual(self.stats()["rebound"], 1)

    def test_challenge_expires(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        cookie = raw.receive(1.0)[2:2 + protocol.COOKIE_BYTES]
        self.clock.advance(2 * CHALLENGE_PERIOD)
        raw.send(raw.prove(cookie))
        self.assertEqual(raw.receive(1.0), REJECTED)
        # A fresh cookie works.
        raw.send(raw.hello())
        raw.send(raw.prove(raw.receive(1.0)[2:2 + protocol.COOKIE_BYTES]))
        self.assertEqual(raw.opened(raw.receive(1.0)), (STATUS_WAITING, b""))

    def test_replayed_prove_does_not_reset_the_session(self) -> None:
        created, joined = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        cookie = raw.receive(1.0)[2:2 + protocol.COOKIE_BYTES]
        first = raw.prove(cookie)
        first_keys = raw.send_key, raw.recv_key
        raw.send(first)
        self.assertEqual(raw.opened(raw.receive(1.0))[0], STATUS_WAITING)
        raw.send(raw.hello())
        raw.send(raw.prove(raw.receive(1)[2:2 + protocol.COOKIE_BYTES]))  # next generation
        self.assertEqual(raw.opened(raw.receive(1.0))[0], STATUS_WAITING)
        raw.send(first)                    # the first PROVE again: ignored
        self.assertIsNone(raw.receive())
        raw.send(raw.seal(MSG_KEEPALIVE))  # the second session is still the one
        self.assertEqual(raw.opened(raw.receive(1.0))[0], STATUS_WAITING)
        self.assertNotEqual(first_keys, (raw.send_key, raw.recv_key))
        self.assertEqual(self.stats()["prove_replayed"], 1)

    def test_unverified_answers_are_never_larger_than_the_request(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        requests = [
            raw.hello(),                                          # authenticated challenge
            bytes((MSG_HELLO, 9)) + raw.claim[1:],                # wrong version
            bytes((MSG_HELLO,)),                                  # too small to answer
            bytes((MSG_HELLO, PROTOCOL_VERSION)),                 # short
            bytes((MSG_PROVE, PROTOCOL_VERSION)),                 # short
            raw.prove(bytes(protocol.COOKIE_BYTES)),                                 # bad cookie
            bytes((MSG_HELLO,)) + created["host_token"].encode(),  # protocol 1 style
        ]
        answered = 0
        for request in requests:
            raw.send(request)
            answer = raw.receive()
            if answer is not None:
                answered += 1
                self.assertLessEqual(len(answer), len(request), request)
        self.assertEqual(answered, 6)
        self.assertLessEqual(CHALLENGE_SIZE, HELLO_SIZE)
        self.assertLessEqual(len(REJECTED), 2)

    def test_rejections_are_capped_for_the_whole_relay(self) -> None:
        raw = RawTunnel(self)
        relay = self.running.service.relay
        bogus = bytes((MSG_HELLO, PROTOCOL_VERSION)) + bytes(17)
        # A thousand refusals at one instant, as if from many forged sources
        # that all point at one victim.
        self.running.call(lambda: [relay.handle_datagram(bogus, raw.addr) for _ in range(1000)])
        answers = 0
        while raw.receive() is not None:
            answers += 1
        self.assertLessEqual(answers, UNVERIFIED_REPLIES_PER_SEC)
        self.assertGreaterEqual(self.stats()["unverified_reply_capped"], 1000 - UNVERIFIED_REPLIES_PER_SEC)


class RelayChallengeAdmissionTests(ServiceTestCase):
    def test_roles_share_the_admission_key_across_games_and_udp_addresses(self) -> None:
        created, joined = self.pair()
        another = self.create()
        other_api = ApiClient(LOOPBACK, self.running.http_port, source="127.0.0.2")
        status, other_joined = other_api.join_game(self.identity(), code=another["code"])
        self.assertEqual(status, 200, other_joined)
        first, second, third, independent = (
            RawTunnel(self, answer["relay_credential"])
            for answer in (created, joined, another, other_joined)
        )
        relay = self.running.service.relay

        def check():
            with mock.patch.object(relay, "_send", return_value=True) as send:
                for _ in range(SOURCE_CHALLENGES_PER_SEC // 2):
                    relay.handle_datagram(first.hello(), first.addr)
                    relay.handle_datagram(second.hello(), second.addr)
                self.assertEqual(send.call_count, SOURCE_CHALLENGES_PER_SEC)
                global_before = relay._challenges.tokens
                # A third role at a new UDP port still uses the same key.
                relay.handle_datagram(third.hello(), third.addr)
                self.assertEqual(send.call_count, SOURCE_CHALLENGES_PER_SEC)
                self.assertEqual(relay._challenges.tokens, global_before)
                # The joiner in that same game has its own admission key,
                # even when the packet arrives at the same UDP address.
                relay.handle_datagram(independent.hello(), third.addr)
                self.assertEqual(send.call_count, SOURCE_CHALLENGES_PER_SEC + 1)
                self.assertEqual(send.call_args.args[0][0], MSG_CHALLENGE)

                self.clock.advance(1)
                relay.sweep()
                self.assertFalse(relay._source_challenges)
                relay.handle_datagram(third.hello(), third.addr)
                self.assertEqual(send.call_count, SOURCE_CHALLENGES_PER_SEC + 2)

        self.running.call(check)

    def test_global_challenge_and_rejection_caps_and_reply_sizes(self) -> None:
        service = self.running.service
        relay = service.relay
        raw = RawTunnel(self)
        challenge_limit = UNVERIFIED_REPLIES_PER_SEC // 2
        rejection_limit = UNVERIFIED_REPLIES_PER_SEC - challenge_limit
        short = bytes((MSG_HELLO,))
        invalid = bytes((MSG_HELLO, PROTOCOL_VERSION))

        def check():
            with mock.patch.object(relay, "_send", return_value=True) as send:
                relay.handle_datagram(short, raw.addr)
                send.assert_not_called()
                for _ in range(rejection_limit + 1):
                    relay.handle_datagram(invalid, raw.addr)
                self.assertEqual(send.call_count, rejection_limit)
                for call in send.call_args_list:
                    self.assertEqual(call.args[0], REJECTED)
                    self.assertLessEqual(len(call.args[0]), len(invalid))
                send.reset_mock()

                # Enough distinct admitted roles to reach the global cap
                # even with the per-role and per-source limits in place.
                for index in range(challenge_limit // 16 + 2):
                    game = service.registry.create(
                        Identity(**IDENTITY), "friend", {}, "", f"source-{index}"
                    )
                    raw.use(relay._signer.relay_credential(game.game_id, ROLE_HOST))
                    request = raw.hello()
                    for _ in range(16):
                        relay.handle_datagram(request, raw.addr)
                self.assertEqual(send.call_count, challenge_limit)
                self.assertGreater(relay.stats["challenge_capped"], 0)
                for call in send.call_args_list:
                    self.assertEqual(call.args[0][0], MSG_CHALLENGE)
                    self.assertLessEqual(len(call.args[0]), len(request))
                self.assertEqual(len(relay._source_challenges), (challenge_limit + 15) // 16)

        self.running.call(check)


class RelayAuthenticationTests(ServiceTestCase):
    """Session datagrams are tagged; the relay key never crosses UDP."""

    def test_api_token_and_relay_credential_are_separate(self) -> None:
        created, joined = self.pair()
        # The relay credential is no API token...
        self.assertError(
            self.api.heartbeat(created["game_id"], created["relay_credential"]),
            401, "token_invalid",
        )
        self.assertError(
            self.api.delete_game(created["game_id"], joined["relay_credential"]),
            401, "token_invalid",
        )
        # ...and the API token opens nothing at the relay.
        raw = RawTunnel(self)
        raw.send(bytes((MSG_HELLO,)) + created["host_token"].encode())
        self.assertEqual(raw.receive(1.0), REJECTED)
        self.assertEqual(self.health()["matches"], 1)

    def test_no_credential_crosses_udp_in_either_direction(self) -> None:
        created, joined = self.pair()
        host, guest = self.tunnel(), self.tunnel()
        sent = record_sent(host)
        sent_by_guest = record_sent(guest)
        relay = self.running.service.relay
        with mock.patch.object(relay, "_send", wraps=relay._send) as outgoing:
            host.hello(created["relay_credential"])
            guest.hello(joined["relay_credential"])
            host.wait_for_peer(2.0)
            host.send(b"pitch")
            self.assertEqual(guest.receive(), b"pitch")
            guest.close()
            host.poll(QUIET)
        replies = [call.args[0] for call in outgoing.call_args_list]
        self.assertTrue({MSG_CHALLENGE, STATUS_READY, STATUS_WAITING, MSG_DATA}
                        <= {packet[0] for packet in replies})
        for answer in (created, joined):
            key = base64.urlsafe_b64decode(answer["relay_credential"])[18:]
            for wire in (*sent, *sent_by_guest, *replies):
                for secret in (key, answer["relay_credential"].encode(),
                               answer.get("host_token", answer.get("join_token")).encode()):
                    self.assertNotIn(secret, wire)

    def test_forged_datagrams_from_a_registered_address_are_dropped(self) -> None:
        host, guest, created, _ = self.connected_pair()
        relay = self.running.service.relay
        host_addr = (LOOPBACK, host.local_port)
        side = self.running.call(
            lambda: relay._bound[host_addr][0].sides[relay._bound[host_addr][1]]
        )
        seen_before = self.running.call(lambda: side.last_seen)
        self.clock.advance(5)
        for datagram in (
            bytes((MSG_DATA,)) + (999).to_bytes(4, "big") + b"injected" + bytes(8),
            bytes((MSG_KEEPALIVE,)) + (1000).to_bytes(4, "big") + bytes(8),
            bytes((MSG_BYE,)) + (1001).to_bytes(4, "big") + bytes(8),
        ):
            self.running.call(lambda d=datagram: relay.handle_datagram(d, host_addr))
        self.assertEqual(drain(guest), [])
        self.assertEqual(self.health()["relay_bound_sides"], 2)   # BYE ignored
        self.assertEqual(self.running.call(lambda: side.last_seen), seen_before)
        self.assertEqual(self.stats()["dropped_bad_tag"], 3)
        host.send(b"genuine")
        self.assertEqual(drain(guest), [b"genuine"])

    def test_replayed_datagrams_are_dropped(self) -> None:
        host, guest, _, _ = self.connected_pair()
        sent = record_sent(host)
        host.send(b"once")
        self.assertEqual(guest.receive(), b"once")
        host.keepalive()
        host.poll(QUIET)
        for datagram in sent:   # the very same bytes from the very same socket
            host._sock.sendto(datagram, host._relay)
        self.assertEqual(drain(guest), [])
        self.assertEqual(self.stats()["dropped_replay"], 2)

    def test_reordering_within_the_window_is_accepted(self) -> None:
        host, guest, _, _ = self.connected_pair()
        session = host._session
        first, second, third = (session.seal(MSG_DATA, b"%d" % n) for n in (1, 2, 3))
        for datagram in (third, first, second):
            host._sock.sendto(datagram, host._relay)
        self.assertEqual(drain(guest), [b"3", b"1", b"2"])
        # Too far behind the newest one: dropped.
        stale = session.seal(MSG_DATA, b"stale")
        for _ in range(protocol.REPLAY_WINDOW + 1):
            host.send(b"newer")
        host._sock.sendto(stale, host._relay)
        self.assertNotIn(b"stale", drain(guest))

    def test_both_directions_stop_at_maximum_sequence(self) -> None:
        host, guest, _, _ = self.connected_pair()
        session = host._session
        session.send_seq = protocol.MAX_SEQ - 1
        self.assertTrue(host.send(b"last"))
        self.assertFalse(host.send(b"wrapped"))
        self.assertEqual(guest.receive(), b"last")
        relay = self.running.service.relay
        def last_reply():
            game, role = relay._bound[(LOOPBACK, guest.local_port)]
            side = game.sides[role]
            side.send_seq = protocol.MAX_SEQ - 1
            relay._send_session(side, MSG_DATA, b"last reply")
            relay._send_session(side, MSG_DATA, b"wrapped")
            return side.send_seq
        self.assertEqual(self.running.call(last_reply), protocol.MAX_SEQ)
        self.assertEqual(drain(guest), [b"last reply"])

    def test_reordered_packets_at_offsets_63_and_64_in_both_receivers(self) -> None:
        from pvp_service.relay_client import _Session
        key = os.urandom(32)
        sender, receiver = _Session(key, key), _Session(key, key)
        packets = [sender.seal(MSG_DATA) for _ in range(65)]
        window = protocol.ReplayWindow()
        for seq, expected in ((65, True), (1, False), (2, True), (2, False)):
            self.assertEqual(receiver.accept(packets[seq - 1]), expected)
            self.assertEqual(window.fresh(seq), expected)
            if expected:
                window.record(seq)

    def test_client_ignores_datagrams_the_relay_did_not_tag(self) -> None:
        host, guest, _, _ = self.connected_pair()
        relay = self.running.service.relay
        guest_addr = (LOOPBACK, guest.local_port)
        forged = bytes((MSG_DATA,)) + (77).to_bytes(4, "big") + b"forged" + bytes(8)
        closed = bytes((STATUS_CLOSED,)) + (78).to_bytes(4, "big") + bytes(8)
        # Sent from the relay's own socket, so only the tag can tell.
        for datagram in (forged, closed):
            self.running.call(lambda d=datagram: relay._sock.sendto(d, guest_addr))
        self.assertEqual(drain(guest), [])
        self.assertFalse(guest.closed_by_relay)
        host.send(b"real")
        self.assertEqual(drain(guest), [b"real"])


class RelayLifecycleTests(ServiceTestCase):
    def test_idle_timeout_removes_a_match(self) -> None:
        host, guest, created, joined = self.connected_pair()
        host.send(b"before")
        self.assertEqual(guest.receive(), b"before")
        self.assertEqual(self.health()["matches"], 1)

        self.clock.advance(59)
        self.sweep()
        self.assertEqual(self.health()["matches"], 1)

        self.clock.advance(2)   # 61 s without a datagram or a heartbeat
        self.sweep()
        health = self.health()
        self.assertEqual((health["matches"], health["relay_bound_sides"]), (0, 0))

        # Both tunnels were told, and have nothing left to send with.
        with self.assertRaises(RelayClosed):
            host.receive(1.0)
        with self.assertRaises(RelayClosed):
            guest.receive(1.0)
        self.assertFalse(host.send(b"after"))
        self.assertError(
            self.api.heartbeat(created["game_id"], joined["join_token"]), 404, "game_not_found"
        )
        with self.assertRaises(RelayRejected):
            host.hello(created["relay_credential"], timeout=1.0)

    def test_traffic_keeps_a_match_alive(self) -> None:
        host, guest, _, _ = self.connected_pair()
        for n in range(6):   # 150 s in all, far beyond the idle timeout
            self.clock.advance(25)
            host.send(b"tick %d" % n)
            guest.keepalive()
            self.assertEqual(guest.receive(), b"tick %d" % n)
            guest.poll(QUIET)   # the keepalive's answer: the relay has handled it
            self.sweep()
        self.assertEqual(self.health()["matches"], 1)
        self.assertEqual(self.health()["relay_bound_sides"], 2)

    def test_silent_side_is_unregistered_and_its_peer_told(self) -> None:
        host, guest, created, joined = self.connected_pair()
        for _ in range(2):
            self.clock.advance(40)
            host.keepalive()
            host.poll(QUIET)
        self.sweep()   # the guest has been silent for 80 s, the host has not
        host.poll(QUIET)
        self.assertFalse(host.peer_present)
        health = self.health()
        self.assertEqual((health["matches"], health["relay_bound_sides"]), (1, 1))
        # The guest comes back with the same credential.
        self.assertEqual(guest.hello(joined["relay_credential"]), STATUS_READY)
        self.assertTrue(host.wait_for_peer(2.0))

    def test_bye_unregisters_one_side_and_tells_the_other(self) -> None:
        host, guest, created, _ = self.connected_pair()
        guest.close()
        host.poll(QUIET)
        self.assertFalse(host.peer_present)
        self.assertEqual(self.health()["relay_bound_sides"], 1)
        host.send(b"gone?")
        host.poll(QUIET)
        self.assertEqual(self.stats()["dropped_no_peer"], 1)
        # The match itself is still there until deleted or idle.
        self.assertEqual(self.api.heartbeat(created["game_id"], created["host_token"])[0], 200)

    def test_deleting_the_game_closes_both_tunnels(self) -> None:
        host, guest, created, _ = self.connected_pair()
        self.assertEqual(self.api.delete_game(created["game_id"], created["host_token"])[0], 200)
        for client in (host, guest):
            with self.assertRaises(RelayClosed):
                client.receive(1.0)
            self.assertFalse(client.registered)
        self.assertEqual(self.health()["relay_bound_sides"], 0)

    def test_handshake_from_a_new_port_moves_the_binding(self) -> None:
        host, guest, created, _ = self.connected_pair()
        moved = self.tunnel()
        self.assertNotEqual(moved.local_port, host.local_port)
        self.assertEqual(moved.hello(created["relay_credential"]), STATUS_READY)
        self.assertEqual(self.stats()["rebound"], 1)
        self.assertEqual(self.health()["relay_bound_sides"], 2)

        # The guest's traffic now goes to the new port only...
        guest.send(b"where are you")
        self.assertEqual(moved.receive(), b"where are you")
        self.assertEqual(drain(host), [])
        # ...the new port can send, and the old one no longer can.
        moved.send(b"here")
        host.send(b"stale")
        self.assertEqual(drain(guest), [b"here"])

    def test_one_socket_cannot_hold_both_roles(self) -> None:
        created, joined = self.pair()
        both = self.tunnel(created["relay_credential"])
        self.assertEqual(both.hello(joined["relay_credential"]), STATUS_WAITING)
        self.assertEqual(self.health()["relay_bound_sides"], 1)
        both.send(b"to myself")
        self.assertEqual(drain(both), [])


class RelayExpiryBoundaryTests(ServiceTestCase):
    """Registered datagrams check every deadline themselves, sweep or not."""

    CONFIG = {"sweep_interval": 60, "match_ttl": 100}

    def test_data_at_the_idle_deadline_is_not_forwarded(self) -> None:
        host, guest, _, _ = self.connected_pair()
        self.clock.advance(60)         # exactly the idle timeout, no sweep
        host.send(b"too late")
        with self.assertRaises(RelayClosed):
            guest.receive(1.0)
        self.assertEqual(self.health()["matches"], 0)
        self.assertEqual(self.stats()["forwarded"], 0)

    def test_keepalive_at_the_idle_deadline_does_not_revive_the_game(self) -> None:
        host, guest, created, _ = self.connected_pair()
        self.clock.advance(60)
        host.keepalive()
        with self.assertRaises(RelayClosed):
            host.receive(1.0)
        self.assertError(
            self.api.heartbeat(created["game_id"], created["host_token"]), 404, "game_not_found"
        )

    def test_data_for_a_lapsed_peer_is_not_forwarded(self) -> None:
        host, guest, _, _ = self.connected_pair()
        for _ in range(2):
            self.clock.advance(30)     # the host stays alive, the guest is silent
            host.keepalive()
            host.poll(QUIET)
        host.send(b"for a guest who left 60 s ago")
        host.poll(QUIET)
        self.assertFalse(host.peer_present)
        self.assertEqual(guest.poll(QUIET), 0)
        self.assertEqual(self.stats()["forwarded"], 0)
        self.assertEqual(self.health()["relay_bound_sides"], 1)

    def test_data_at_the_match_lifetime_is_not_forwarded(self) -> None:
        host, guest, _, _ = self.connected_pair()
        for _ in range(3):
            self.clock.advance(25)
            host.send(b"in time")
            guest.keepalive()
            self.assertEqual(guest.receive(), b"in time")
            guest.poll(QUIET)
        self.clock.advance(25)         # 100 s after the join
        host.send(b"too late")
        with self.assertRaises(RelayClosed):
            guest.receive(1.0)
        self.assertEqual(self.stats()["forwarded"], 3)


class RendezvousTests(ServiceTestCase):
    CONFIG = {"rendezvous_timeout": 120}

    def test_match_whose_tunnels_never_arrive_is_dropped(self) -> None:
        created, joined = self.pair()
        self.tunnel(created["relay_credential"])     # only one side shows up
        for _ in range(2):
            self.clock.advance(50)
            self.api.heartbeat(created["game_id"], joined["join_token"])
        self.assertEqual(self.health()["matches"], 1)
        self.clock.advance(20)                       # 120 s after the join
        self.assertError(
            self.api.heartbeat(created["game_id"], joined["join_token"]), 404, "game_not_found"
        )
        self.assertEqual(self.health()["matches"], 0)

    def test_match_whose_tunnels_met_outlives_the_deadline(self) -> None:
        host, guest, created, _ = self.connected_pair()
        for _ in range(9):   # 180 s, well past the 120 s rendezvous deadline
            self.clock.advance(20)
            host.send(b"tick")
            guest.keepalive()
            self.assertEqual(guest.receive(), b"tick")
            # Wait for the keepalive's answer, so the relay has handled it
            # before the clock moves on.
            guest.poll(QUIET)
        self.assertEqual(self.api.heartbeat(created["game_id"], created["host_token"])[0], 200)


class RegistrationBoundaryTests(ServiceTestCase):
    CONFIG = {"idle_timeout": 4, "sweep_interval": 60}

    def test_lapsed_peer_cannot_complete_rendezvous(self) -> None:
        created, joined = self.pair()
        self.tunnel(created["relay_credential"])
        self.clock.advance(3)
        self.api.heartbeat(created["game_id"], created["host_token"])
        self.clock.advance(1)
        view = self.api.heartbeat(created["game_id"], joined["join_token"])[1]
        self.assertFalse(view["peer_relay_registered"])
        guest = self.tunnel()
        self.assertEqual(guest.hello(joined["relay_credential"]), STATUS_WAITING)
        self.assertFalse(self.api.heartbeat(created["game_id"], joined["join_token"])[1]["rendezvous_done"])

    def test_keepalive_status_excludes_peer_at_idle_deadline(self) -> None:
        created, joined = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        self.assertEqual(raw.register(), STATUS_WAITING)
        self.tunnel(joined["relay_credential"])
        self.assertEqual(raw.opened(raw.receive(1)), (STATUS_READY, b""))
        self.clock.advance(3)
        raw.send(raw.seal(MSG_KEEPALIVE))
        self.assertEqual(raw.opened(raw.receive(1)), (STATUS_READY, b""))
        self.clock.advance(1)
        raw.send(raw.seal(MSG_KEEPALIVE))
        self.assertEqual(raw.opened(raw.receive(1)), (STATUS_WAITING, b""))

    def test_current_proof_retry_cannot_extend_lapsed_binding(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        prove = raw.prove(raw.receive(1)[2:2 + protocol.COOKIE_BYTES])
        raw.send(prove)
        self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)
        self.clock.advance(3)
        self.api.heartbeat(created["game_id"], created["host_token"])
        self.clock.advance(1)
        relay = self.running.service.relay
        self.running.call(lambda: relay.handle_datagram(prove, raw.addr))
        self.assertEqual(self.health()["relay_bound_sides"], 0)
        self.assertIsNone(raw.opened(raw.receive()))
        self.assertEqual(raw.register(), STATUS_WAITING)

    def test_expired_hello_leaves_notifications_to_sweep(self) -> None:
        host, guest, created, _ = self.connected_pair()
        raw = RawTunnel(self, created["relay_credential"])
        host.poll(QUIET)
        guest.poll(QUIET)
        self.clock.advance(4)
        raw.send(raw.hello())
        self.assertEqual(raw.receive(1), REJECTED)
        self.assertEqual(host.poll(QUIET) + guest.poll(QUIET), 0)
        self.sweep()
        for client in (host, guest):
            with self.assertRaises(RelayClosed):
                client.receive(1)

    def test_challenge_budget_is_independent_of_rejection_budget(self) -> None:
        created, _ = self.pair()
        relay = self.running.service.relay
        raw = RawTunnel(self, created["relay_credential"])
        def check():
            # Model exhausted rejection capacity directly, without generating traffic.
            relay._unverified.tokens = 0
            invalid = bytearray(raw.hello())
            invalid[-1] ^= 1
            relay.handle_datagram(bytes(invalid), raw.addr)
            relay.handle_datagram(raw.hello(), raw.addr)
        self.running.call(check)
        self.assertEqual((raw.receive() or b"")[:1], bytes([MSG_CHALLENGE]))
        self.assertEqual(self.stats()["challenge_sent"], 1)

    def test_live_proof_retry_preserves_replay_state_and_unbind_retires_it(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        cookie = raw.receive(1)[2:2 + protocol.COOKIE_BYTES]
        accepted = raw.prove(cookie)
        raw.send(accepted)
        self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)
        raw.send(raw.seal(MSG_KEEPALIVE))
        self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)
        relay = self.running.service.relay
        def retry():
            game, role = relay._bound[raw.addr]
            side = game.sides[role]
            window, sent = side.window, side.send_seq
            relay.handle_datagram(accepted, raw.addr)
            self.assertIs(side.window, window)
            self.assertFalse(side.window.fresh(1))
            self.assertEqual(side.send_seq, sent + 1)
            relay.handle_datagram(raw.seal(MSG_BYE), raw.addr)
            relay.handle_datagram(accepted, raw.addr)
            self.assertIsNone(side.addr)
        self.running.call(retry)

    def test_challenge_counter_and_budget_charge_only_admitted_replies(self) -> None:
        created, joined = self.pair()
        raw, other = (RawTunnel(self, answer["relay_credential"]) for answer in (created, joined))
        relay = self.running.service.relay
        def check():
            game = self.running.service.registry.get(created["game_id"])
            host_side, join_side = game.sides["host"], game.sides["join"]
            # The role's own budget is empty: no reply, and the aggregate
            # budget is not charged for a datagram that never left.
            host_side.challenges.tokens = 0
            global_before = relay._challenges.tokens
            relay.handle_datagram(raw.hello(), raw.addr)
            self.assertEqual(relay.stats["challenge_sent"], 0)
            self.assertEqual(relay._challenges.tokens, global_before)
            relay.handle_datagram(other.hello(), other.addr)
            self.assertEqual(relay.stats["challenge_sent"], 1)
            # The aggregate budget is empty: the denied reply must not spend
            # the role's own allowance, or a later attempt would be delayed.
            relay._challenges.tokens = 0
            role_before = join_side.challenges.tokens
            relay.handle_datagram(other.hello(), other.addr)
            self.assertEqual(relay.stats["challenge_sent"], 1)
            self.assertEqual(join_side.challenges.tokens, role_before)
            self.assertEqual(relay._challenges.tokens, 0)
        self.running.call(check)
        self.assertEqual((other.receive() or b"")[:1], bytes([MSG_CHALLENGE]))

    def test_scope_and_canonical_address_are_part_of_cookie(self) -> None:
        port = self.running.relay_port
        relay = self.running.service.relay
        def cookie(host, scope):
            return relay._cookie(1, (1).to_bytes(8, "big"), bytes(protocol.CLAIM_BYTES),
                                 (host, port, 0, scope))
        self.assertEqual(cookie("fe80::1", 1), cookie("fe80:0:0:0:0:0:0:1", 1))
        self.assertNotEqual(cookie("fe80::1", 1), cookie("fe80::1", 2))

    def test_generation_advances_across_rebind_and_many_sessions(self) -> None:
        created, _ = self.pair()
        original, moved = (RawTunnel(self, created["relay_credential"]) for _ in range(2))
        tickets = []
        for raw in [original] + [moved] * 10:
            raw.send(raw.hello())
            ticket = raw.receive(1)[2:2 + protocol.COOKIE_BYTES]
            tickets.append(ticket)
            request = raw.prove(ticket)
            raw.send(request)
            self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)
            if raw is original:
                first = request
        self.assertEqual([int.from_bytes(t[:8], "big") for t in tickets], list(range(1, 12)))
        relay = self.running.service.relay
        def check_binding():
            game, role = relay._bound[moved.addr]
            side = game.sides[role]
            window, keys = side.window, (side.recv_key, side.send_key)
            relay.handle_datagram(moved.seal(MSG_KEEPALIVE), moved.addr)
            self.assertFalse(window.fresh(1))
            relay.handle_datagram(first, original.addr)
            self.assertIs(side.window, window)
            self.assertEqual((side.addr, side.recv_key, side.send_key), (moved.addr, *keys))
            self.assertFalse(side.window.fresh(1))
        self.running.call(check_binding)


class RelayRateCapTests(ServiceTestCase):
    CONFIG = {"relay_packets_per_sec": 20, "relay_bytes_per_sec": 5000}

    def refill(self, *clients) -> None:
        """Give every side its full allowance back.

        Registering used some of it.  Datagrams from that phase may still
        be on their way, so wait for them before moving the clock.
        """
        for client in clients:
            client.poll(QUIET)
        self.clock.advance(10)

    def test_packet_rate_cap_is_enforced_per_side(self) -> None:
        host, guest, _, _ = self.connected_pair()
        self.refill(host, guest)
        for n in range(100):
            host.send(b"%d" % n)
        received = drain(guest)
        # The clock stands still, so exactly one second's allowance passes.
        self.assertEqual(received, [b"%d" % n for n in range(20)])
        self.assertEqual(self.stats()["dropped_rate"], 80)

        # The cap is per side: the guest's allowance is untouched.
        for n in range(20):
            guest.send(b"g%d" % n)
        self.assertEqual(len(drain(host)), 20)

        # Half a second later half the allowance is back.
        self.clock.advance(0.5)
        for n in range(30):
            host.send(b"again %d" % n)
        self.assertEqual(len(drain(guest)), 10)

    def test_byte_rate_cap_is_enforced(self) -> None:
        host, guest, _, _ = self.connected_pair()
        self.refill(host, guest)
        for _ in range(10):
            host.send(b"x" * (1000 - SESSION_OVERHEAD))   # 1000 bytes on the wire each
        self.assertEqual(len(drain(guest)), 5)
        self.assertEqual(self.stats()["dropped_rate"], 5)


class RelayCapacityTests(ServiceTestCase):
    CONFIG = {"max_payload": 100}

    def test_configured_payload_limit_is_advertised_and_enforced(self) -> None:
        host, guest, created, _ = self.connected_pair()
        self.assertEqual(created["relay"]["max_payload"], 100)
        self.assertEqual(created["relay"]["protocol"], PROTOCOL_VERSION)
        host.send(b"a" * 100)
        host._max_payload = 101          # bypass the client's own check
        host.send(b"b" * 101)
        self.assertEqual(drain(guest), [b"a" * 100])
        self.assertEqual(self.stats()["dropped_oversize"], 1)


class ClientBoundsTests(ServiceTestCase):
    def test_status_order_is_independent_of_data_order(self) -> None:
        client = self.tunnel()
        from pvp_service.relay_client import _Session
        key = os.urandom(32)
        for old, new in ((STATUS_READY, STATUS_WAITING), (STATUS_WAITING, STATUS_READY)):
            sender, client._session = _Session(key, key), _Session(key, key)
            stale = sender.seal(old)
            payload = sender.seal(MSG_DATA, b"late")
            client._handle(sender.seal(new))
            client._handle(stale)
            self.assertEqual(client.peer_present, new == STATUS_READY)
            client._handle(payload)
            self.assertEqual(client.receive(0), b"late")

    def test_positive_deadline_limits_reads_in_poll_and_receive(self) -> None:
        client = self.tunnel()
        clock = FakeClock()
        def read(_size):
            clock.advance(1)
            if inp.recvfrom.call_count > 8:
                raise BlockingIOError
            return b"s", client._relay
        with mock.patch.object(client, "_sock") as inp, \
                mock.patch.object(client, "_handle", return_value=True), \
                mock.patch("pvp_service.relay_client.time", monotonic=clock):
            inp.recvfrom.side_effect = read
            for method in (client.poll, client.receive):
                inp.recvfrom.reset_mock()
                method(2)
                self.assertEqual(inp.recvfrom.call_count, 2)

    def test_wrong_source_reads_count_against_poll_budget(self) -> None:
        client = self.tunnel()
        def read(_size):
            if inp.recvfrom.call_count > 300:
                raise TimeoutError
            return b"x", ("", 0)
        with mock.patch.object(client, "_sock") as inp:
            inp.recvfrom.side_effect = read
            self.assertEqual(client.poll(0.1, 3), 0)
            self.assertEqual(inp.recvfrom.call_count, 3)

    def test_handshake_shares_one_read_budget_across_retries(self) -> None:
        created, _ = self.pair()
        client = self.tunnel()
        def read(_size):
            if inp.recvfrom.call_count % 10 == 0:
                raise TimeoutError
            return b"x", ("", 0)
        with mock.patch.object(client, "_sock") as inp:
            inp.recvfrom.side_effect = read
            with self.assertRaises(TimeoutError):
                client.hello(created["relay_credential"], timeout=2)
            self.assertEqual(inp.recvfrom.call_count, 256)
            self.assertGreater(inp.sendto.call_count, 1)

    def test_negotiation_ignores_delayed_rejection_and_unsolicited_challenge(self) -> None:
        created, _ = self.pair()
        client = self.tunnel()
        transmit, handle = client._transmit, client._handle
        challenges = []
        def observe(packet):
            if packet[0] == MSG_CHALLENGE:
                challenges.append(packet)
            return handle(packet)
        def send(packet):
            handle(bytes([STATUS_REJECTED, PROTOCOL_VERSION + 1]))
            handle(REJECTED)
            if packet[0] == MSG_HELLO:
                forged = bytes([MSG_CHALLENGE, PROTOCOL_VERSION]) + bytes(CHALLENGE_SIZE - 2)
                self.assertFalse(handle(forged))
                if challenges:  # valid for a previous HELLO attempt
                    self.assertFalse(handle(challenges[-1]))
            else:
                self.assertFalse(handle(challenges[-1]))  # already awaiting PROVE's status
            transmit(packet)
        with mock.patch.object(client, "_transmit", send), mock.patch.object(client, "_handle", observe):
            for _ in range(2):
                self.assertEqual(client.hello(created["relay_credential"]), STATUS_WAITING)
                self.assertFalse(handle(challenges[-1]))  # genuine, after registration


    def test_inbox_is_bounded_and_keeps_the_newest(self) -> None:
        created, joined = self.pair()
        host = self.tunnel(created["relay_credential"])
        guest = self.tunnel(joined["relay_credential"], max_inbox=10)
        host.wait_for_peer(2.0)
        for n in range(50):
            host.send(b"%d" % n)
        while guest.poll(QUIET):
            pass
        self.assertEqual(guest.dropped, 40)
        self.assertEqual(drain(guest), [b"%d" % n for n in range(40, 50)])

    def test_poll_handles_at_most_its_budget(self) -> None:
        host, guest, _, _ = self.connected_pair()
        for n in range(30):
            host.send(b"%d" % n)
        time.sleep(QUIET)
        self.assertEqual(guest.poll(0.0, max_datagrams=5), 5)
        self.assertLessEqual(len(guest._inbox), 5)


class FloodSocket:
    """Stands in for the relay socket: always readable, never empty."""

    def __init__(self) -> None:
        self.reads = 0

    def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
        self.reads += 1
        return b"\x7f", (LOOPBACK, 9)   # malformed, so cheap to drop

    def gettimeout(self) -> float:
        return 0.0

    def sendto(self, data: bytes, addr: object) -> int:
        return len(data)

    def close(self) -> None:
        pass


class RelayFairnessTests(unittest.TestCase):
    """A socket that never runs dry must not starve the rest of the service.

    On the selector event loop (the one POSIX systems use) an awaited read
    on a readable socket returns without suspending, so a loop that does
    not yield by itself never gives the event loop back.
    """

    def test_selector_scheduler_advances_api_sweep_and_shutdown(self) -> None:
        clock = FakeClock()
        running = BackgroundService(
            make_config(), clock=clock, loop_factory=asyncio.SelectorEventLoop
        )
        running.start()
        relay = running.service.relay
        flood = FloodSocket()
        api = ApiClient(LOOPBACK, running.http_port, timeout=3)
        try:
            status, created = api.create_game(
                {"title": "T", "version": "1", "build": "b", "data_hash": "abcdef12"}, "open"
            )
            self.assertEqual(status, 201)

            async def start_flood() -> None:
                relay._task.cancel()
                try:
                    await relay._task
                except asyncio.CancelledError:
                    pass
                relay._sock.close()
                relay._sock = flood
                relay._task = asyncio.get_running_loop().create_task(relay._receive_loop())

            asyncio.run_coroutine_threadsafe(start_flood(), running._loop).result(timeout=5)
            time.sleep(0.2)
            self.assertGreater(flood.reads, 1000)        # the flood is running
            # The API still answers...
            self.assertEqual(api.health()[0], 200)
            # ...and the periodic sweep still runs: the game expires.
            clock.advance(3600)
            deadline = time.monotonic() + 3
            while api.health()[1]["waiting_games"] and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(api.health()[1]["waiting_games"], 0)
        finally:
            started = time.monotonic()
            running.stop()
            # ...and shutdown finishes promptly.
            self.assertLess(time.monotonic() - started, 5)
            self.assertFalse(running._thread.is_alive())


class ProofRetryActivityTests(ServiceTestCase):
    """A duplicate of the current proof is answered but is not activity."""

    def test_current_proof_duplicate_is_not_client_activity(self) -> None:
        created, _ = self.pair()
        raw = RawTunnel(self, created["relay_credential"])
        raw.send(raw.hello())
        prove = raw.prove(raw.receive(1)[2:2 + protocol.COOKIE_BYTES])
        raw.send(prove)
        self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)
        relay = self.running.service.relay
        self.clock.advance(5)
        def retry():
            game, role = relay._bound[raw.addr]
            side = game.sides[role]
            now = self.clock.now
            seen, activity, sent = side.last_seen, game.last_activity, side.send_seq
            relay.handle_datagram(prove, raw.addr)
            # The retransmission is answered on its own allowance...
            self.assertEqual(side.send_seq, sent + 1)
            # ...but it does not refresh the side or the game, and does not
            # spend the established traffic allowance.
            self.assertEqual(side.last_seen, seen)
            self.assertEqual(game.last_activity, activity)
            self.assertTrue(side.packets.is_full(now))
            self.assertTrue(side.bytes.is_full(now))
        self.running.call(retry)
        self.assertEqual(raw.opened(raw.receive(1))[0], STATUS_WAITING)


class ClientOversizedReadTests(ServiceTestCase):
    """A datagram larger than the read buffer is a lost packet, not an error."""

    def test_windows_socket_error_is_dropped_and_reads_continue(self) -> None:
        from pvp_service.relay_client import _Session
        client = self.tunnel()
        key = os.urandom(32)
        client._session = _Session(key, key)
        good = _Session(key, key).seal(MSG_DATA, b"payload")
        calls = {"n": 0}
        def read(_size):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(10040, "a datagram did not fit the buffer")
            return good, client._relay
        with mock.patch.object(client, "_sock") as fake:
            fake.recvfrom.side_effect = read
            self.assertEqual(client.poll(0.25, max_datagrams=2), 1)
        self.assertEqual(client.dropped, 1)
        self.assertEqual(client.receive(0), b"payload")

    def test_oversized_datagram_to_the_socket_does_not_raise(self) -> None:
        client = self.tunnel()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        sender.sendto(b"x" * 4000, (LOOPBACK, client.local_port))
        self.assertEqual(client.poll(0.25), 0)
        self.assertIsNone(client.receive(0.25))

    def test_data_longer_than_max_payload_is_not_buffered(self) -> None:
        from pvp_service.relay_client import _Session
        client = self.tunnel(max_payload=8)
        key = os.urandom(32)
        client._session = _Session(key, key)
        sender = _Session(key, key)
        self.assertFalse(client._handle(sender.seal(MSG_DATA, b"x" * 9)))
        self.assertTrue(client._handle(sender.seal(MSG_DATA, b"x" * 8)))
        self.assertEqual(client.receive(0), b"x" * 8)


if __name__ == "__main__":
    unittest.main()
