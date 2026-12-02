# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""The UDP relay.

One socket serves every match.  A tunnel registers in two steps:

1. ``HELLO`` authenticates the game, role and attempt.  The relay answers with a
   ``CHALLENGE`` cookie sent to the source address.  The cookie is an HMAC
   under a key only the relay holds, so nothing is stored per HELLO.
2. ``PROVE`` returns the cookie together with an HMAC under the relay key
   that the pairing API issued for that game and role.  A valid PROVE shows
   that the sender can receive at the address and holds the key, without
   the key ever crossing the network.  Only then does the address become a
   forwarding destination; until then an earlier verified address of the
   same side stays in place.

From then on every datagram in either direction carries a sequence number
and a short tag under per-session keys, so a forged or replayed datagram,
even from the registered address, is dropped.  DATA is forwarded to the
verified address of the *other* side of the same game, and nowhere else.

Answers to unverified senders (CHALLENGE, REJECTED) are never larger than
the datagram that caused them and use separate global reply budgets.

The relay never inspects, stores or logs a payload.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import secrets
import socket
from collections import Counter, OrderedDict
from collections.abc import Callable
from typing import Any

from .config import Config
from .protocol import (
    CHALLENGE_SIZE,
    CLAIM_BYTES,
    HANDSHAKE_TAG_BYTES,
    GENERATION_BYTES,
    COOKIE_BYTES,
    GAME_ID_BYTES,
    HELLO_SIZE,
    MAX_SEQ,
    MSG_BYE,
    MSG_CHALLENGE,
    MSG_DATA,
    MSG_HELLO,
    MSG_KEEPALIVE,
    MSG_PROVE,
    NONCE_BYTES,
    PROTOCOL_VERSION,
    PROVE_SIZE,
    ROLE_CODES,
    ROLE_NAMES,
    SEQ_BYTES,
    SESSION_OVERHEAD,
    STATUS_CLOSED,
    STATUS_READY,
    STATUS_REJECTED,
    STATUS_WAITING,
    TAG_BYTES,
    challenge_tag,
    hello_tag,
    proof,
    session_keys,
    tag,
)
from .ratelimit import TokenBucket
from .registry import Game, Registry, Side
from .tokens import ROLE_HOST, TokenSigner, other_role

log = logging.getLogger(__name__)

# Read with room for the largest possible UDP datagram.  Oversized ones are
# then recognised by length and dropped, instead of being truncated (POSIX)
# or raising an error (Windows).
_RECV_BYTES = 65535

# After one awaited read, this many more datagrams are taken straight from
# the socket.  Then the loop always yields to the event loop, so the API,
# the sweep and shutdown make progress however busy the socket is.
_DRAIN_LIMIT = 64

# Requested size of the socket's receive and send buffers.
_SOCKET_BUFFER_BYTES = 1 << 20

#: Combined cap on replies to endpoints that have yet to prove reachability.
UNVERIFIED_REPLIES_PER_SEC = 200

#: One admission source gets enough burst capacity for two roles to retry.
SOURCE_CHALLENGES_PER_SEC = 32

#: A challenge cookie is valid for at least this long and at most twice it.
CHALLENGE_PERIOD = 5.0

_COOKIE_LABEL = b"pvp-relay/v3/cookie\x00"
_REJECTED = bytes((STATUS_REJECTED, PROTOCOL_VERSION))


def _address_bytes(addr: Any) -> bytes:
    """Canonical network address, UDP port and IPv6 interface scope."""
    ip = ipaddress.ip_address(addr[0])
    scope = addr[3] if len(addr) == 4 else 0
    return bytes([ip.version]) + ip.packed + addr[1].to_bytes(2, "big") + scope.to_bytes(4, "big")


class Relay:
    """Forwards datagrams between the two verified sides of each match."""

    def __init__(
        self,
        config: Config,
        registry: Registry,
        signer: TokenSigner,
        clock: Callable[[], float],
    ) -> None:
        self._config = config
        self._registry = registry
        self._signer = signer
        self._clock = clock
        self._max_session = SESSION_OVERHEAD + config.max_payload
        # Cookies only need to outlive one round trip, so their key is
        # fresh for every process and never leaves it.
        self._cookie_secret = secrets.token_bytes(32)
        # verified source address -> (game, role).  The only way into this
        # table is a valid PROVE from that address.
        self._bound: dict[Any, tuple[Game, str]] = {}
        # Preserve the aggregate cap while reserving half for keyed challenges.
        reserved = UNVERIFIED_REPLIES_PER_SEC // 2
        rejections = UNVERIFIED_REPLIES_PER_SEC - reserved
        self._challenges = TokenBucket(reserved, reserved, clock())
        self._unverified = TokenBucket(rejections, rejections, clock())
        # Ordered by last charge, so expiry needs no scan of active sources.
        self._source_challenges: OrderedDict[str, tuple[float, TokenBucket]] = OrderedDict()
        self._sock: Any = None
        self._task: asyncio.Task[None] | None = None
        #: Event counters, for tests and operators.  Counts only.
        self.stats: Counter[str] = Counter()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self, host: str, port: int) -> int:
        """Bind the socket and start receiving.  Returns the bound port."""
        info = socket.getaddrinfo(
            host, port, type=socket.SOCK_DGRAM, flags=socket.AI_PASSIVE
        )[0]
        sock = socket.socket(info[0], socket.SOCK_DGRAM)
        try:
            sock.bind(info[4])
            sock.setblocking(False)
        except BaseException:
            sock.close()
            raise
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:  # room for bursts; the system may grant less, which is fine
                sock.setsockopt(socket.SOL_SOCKET, option, _SOCKET_BUFFER_BYTES)
            except OSError:
                pass
        self._sock = sock
        self._task = asyncio.get_running_loop().create_task(self._receive_loop())
        return sock.getsockname()[1]

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    @property
    def bound_sides(self) -> int:
        """Number of sides currently registered with the relay."""
        return len(self._bound)

    async def _receive_loop(self) -> None:
        """Read datagrams until cancelled.

        The loop owns the socket instead of using a datagram transport so
        that a receive error can never stop the relay.  That matters on
        Windows, where forwarding to a player who has just closed their
        socket makes the *next read* fail with "connection reset".

        When the socket already holds data, the awaited read completes
        without ever suspending, so the loop yields explicitly after every
        batch; otherwise a steady flood would starve everything else.
        """
        loop = asyncio.get_running_loop()
        sock = self._sock
        assert sock is not None
        errors_in_a_row = 0
        while True:
            try:
                data, addr = await loop.sock_recvfrom(sock, _RECV_BYTES)
            except asyncio.CancelledError:
                raise
            except OSError:
                self.stats["socket_errors"] += 1
                errors_in_a_row += 1
                # Yield, and slow down if the socket keeps failing.
                await asyncio.sleep(0.05 if errors_in_a_row > 16 else 0)
                continue
            errors_in_a_row = 0
            if data and addr is not None:
                self._handle_safely(data, addr)
            # Take whatever else is already queued without a round trip
            # through the event loop for each datagram.
            for _ in range(_DRAIN_LIMIT):
                try:
                    data, addr = sock.recvfrom(_RECV_BYTES)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    self.stats["socket_errors"] += 1
                    continue
                if data:
                    self._handle_safely(data, addr)
            await asyncio.sleep(0)

    def _handle_safely(self, data: bytes, addr: Any) -> None:
        """Handle one datagram; a bug in the handling must not stop the relay."""
        try:
            self.handle_datagram(data, addr)
        except Exception as exc:
            self.stats["internal_errors"] += 1
            if self.stats["internal_errors"] <= 10:  # do not flood the log
                # The type only: a message or traceback could quote data.
                log.error("%s while handling a datagram", type(exc).__name__)

    def _send(self, datagram: bytes, addr: Any) -> bool:
        if self._sock is None:
            return False
        try:
            self._sock.sendto(datagram, addr)
            return True
        except OSError:
            # A full send buffer or an unreachable peer: UDP may lose it.
            self.stats["send_errors"] += 1
            return False

    def _send_unverified(self, datagram: bytes, addr: Any, trigger: int, now: float) -> None:
        """Answer a sender whose address is not verified.

        Never larger than the datagram that caused the answer, and capped
        for the whole relay, so a forged source gains nothing.
        """
        if len(datagram) > trigger:
            return
        if not self._unverified.take(now):
            self.stats["unverified_reply_capped"] += 1
            return
        self._send(datagram, addr)

    def _send_session(self, side: Side, kind: int, payload: bytes = b"") -> None:
        """Send one authenticated datagram to a verified side."""
        if side.addr is None:
            return
        if side.send_seq >= MAX_SEQ:
            return  # the tunnel has to open a new session first
        side.send_seq += 1
        message = bytes((kind,)) + side.send_seq.to_bytes(SEQ_BYTES, "big") + payload
        self._send(message + tag(side.send_key, message), side.addr)

    def _send_status(self, side: Side, now: float) -> None:
        """Tell a verified side whether its peer is there."""
        game, role = self._bound[side.addr]
        present = self._registry.registered(game, other_role(role), now)
        self._send_session(side, STATUS_READY if present else STATUS_WAITING)

    # ------------------------------------------------------------------
    # Datagram handling
    # ------------------------------------------------------------------
    def handle_datagram(self, data: bytes, addr: Any) -> None:
        """Process one datagram received from ``addr``."""
        kind = data[0]
        if kind in (MSG_DATA, MSG_KEEPALIVE, MSG_BYE):
            self._on_session(kind, data, addr)
        elif kind == MSG_HELLO:
            self._on_hello(data, addr)
        elif kind == MSG_PROVE:
            self._on_prove(data, addr)
        else:
            self.stats["dropped_malformed"] += 1

    def _admit(self, game: Game, role: str, size: int, now: float) -> bool:
        """Count a datagram from a side against its rate caps."""
        side = game.sides[role]
        # Even a datagram that is then refused shows the sender is alive.
        side.last_seen = now
        game.last_activity = now
        if side.packets.take(now) and side.bytes.take(now, size):
            return True
        self.stats["dropped_rate"] += 1
        return False

    def _side_lapsed(self, game: Game, role: str, now: float) -> bool:
        """Unregister a side whose idle deadline passed; say whether it did."""
        side = game.sides[role]
        if side.addr is not None and not self._registry.registered(game, role, now):
            self.stats["side_idle"] += 1
            self._unbind(game, role)
            return True
        return False

    def _on_session(self, kind: int, data: bytes, addr: Any) -> None:
        binding = self._bound.get(addr)
        if binding is None:
            self.stats["dropped_unknown_sender"] += 1
            return
        size = len(data)
        if size < SESSION_OVERHEAD or (kind != MSG_DATA and size != SESSION_OVERHEAD):
            self.stats["dropped_malformed"] += 1
            return
        if size > self._max_session:
            self.stats["dropped_oversize"] += 1
            return
        game, role = binding
        side = game.sides[role]
        seq = int.from_bytes(data[1:1 + SEQ_BYTES], "big")
        if not side.window.fresh(seq):
            self.stats["dropped_replay"] += 1
            return
        if not hmac.compare_digest(data[-TAG_BYTES:], tag(side.recv_key, data[:-TAG_BYTES])):
            self.stats["dropped_bad_tag"] += 1
            return
        # Deadlines are checked with the same clock reading before the
        # datagram may refresh anything, so nothing crosses an expiry
        # between two sweeps.
        now = self._clock()
        if not self._registry.alive(game, now):
            self.stats["dropped_expired"] += 1
            return
        if self._side_lapsed(game, role, now):
            self.stats["dropped_expired"] += 1
            return
        side.window.record(seq)
        if kind == MSG_DATA:
            side.last_relay_data = now
        if not self._admit(game, role, size, now):
            return
        if kind == MSG_DATA:
            self._forward(game, role, data[1 + SEQ_BYTES:-TAG_BYTES], now)
        elif kind == MSG_KEEPALIVE:
            # Answer with the current state, so a client that missed the
            # unprompted READY (UDP may lose it) still learns it.
            self._send_status(side, now)
        else:
            self._unbind(game, role)

    def _forward(self, game: Game, role: str, payload: bytes, now: float) -> None:
        peer_role = other_role(role)
        peer = game.sides[peer_role]
        if peer.addr is None or self._side_lapsed(game, peer_role, now):
            self.stats["dropped_no_peer"] += 1
            return
        self._send_session(peer, MSG_DATA, payload)
        self.stats["forwarded"] += 1

    # ------------------------------------------------------------------
    # Handshake
    # ------------------------------------------------------------------
    def _cookie(self, epoch: int, generation: bytes, claim: bytes, addr: Any) -> bytes:
        message = (
            _COOKIE_LABEL + epoch.to_bytes(8, "big", signed=True) + generation + claim + _address_bytes(addr)
        )
        return generation + hmac.digest(self._cookie_secret, message, hashlib.sha256)[:16]

    def _cookie_valid(self, cookie: bytes, claim: bytes, addr: Any, now: float) -> bool:
        epoch = int(now // CHALLENGE_PERIOD)
        generation = cookie[:GENERATION_BYTES]
        return any(hmac.compare_digest(cookie, self._cookie(e, generation, claim, addr))
                   for e in (epoch, epoch - 1))

    @staticmethod
    def _parse_claim(data: bytes, size: int) -> tuple[bytes, str, str] | None:
        """Check a handshake datagram's size and version; return its claim.

        The claim is ``version | game_id | role`` as sent, plus the decoded
        game id and role.
        """
        if len(data) != size or data[1] != PROTOCOL_VERSION:
            return None
        role = ROLE_NAMES.get(data[2 + GAME_ID_BYTES])
        if role is None:
            return None
        claim = data[1:1 + CLAIM_BYTES]
        return claim, data[2:2 + GAME_ID_BYTES].hex(), role

    def _prune_source_challenges(self, now: float) -> None:
        # After a second without a charge, a source has its full burst back.
        while self._source_challenges:
            last_charge, _ = next(iter(self._source_challenges.values()))
            if now - last_charge < 1.0:
                break
            self._source_challenges.popitem(last=False)

    def _take_source_challenge(self, source: str, now: float) -> bool:
        entry = self._source_challenges.get(source)
        if entry is None:
            # A new entry requires a global token, so the table can only
            # grow to the number of global charges in a one-second window.
            self._prune_source_challenges(now)
            bucket = TokenBucket(SOURCE_CHALLENGES_PER_SEC, SOURCE_CHALLENGES_PER_SEC, now)
        else:
            _, bucket = entry
        if not bucket.take(now):
            return False
        self._source_challenges[source] = (now, bucket)
        self._source_challenges.move_to_end(source)
        return True

    def _on_hello(self, data: bytes, addr: Any) -> None:
        now = self._clock()
        parsed = self._parse_claim(data, HELLO_SIZE)
        game = self._registry.peek_live(parsed[1], now) if parsed else None
        if parsed is None or game is None:
            self._reject_hello(data, addr, now)
            return
        claim, game_id, role = parsed
        source = game.owner if role == ROLE_HOST else game.joiner
        if source is None:
            self._reject_hello(data, addr, now)
            return
        key = self._signer.relay_key(game_id, role)
        offer = data[1:-HANDSHAKE_TAG_BYTES]
        if not hmac.compare_digest(hello_tag(key, offer), data[-HANDSHAKE_TAG_BYTES:]):
            self._reject_hello(data, addr, now)
            return
        side = game.sides[role]
        if side.generation == (1 << (8 * GENERATION_BYTES)) - 1:
            return
        # Charge all three allowances only when there is room in each.
        if (side.challenges.wait_time(now) > 0 or self._challenges.wait_time(now) > 0
                or not self._take_source_challenge(source, now)):
            self.stats["challenge_capped"] += 1
            return
        side.challenges.take(now)
        self._challenges.take(now)
        generation = (side.generation + 1).to_bytes(GENERATION_BYTES, "big")
        cookie = self._cookie(int(now // CHALLENGE_PERIOD), generation, claim, addr)
        challenge = bytes((MSG_CHALLENGE, PROTOCOL_VERSION)) + cookie + challenge_tag(key, offer, cookie)
        assert len(challenge) == CHALLENGE_SIZE <= len(data)
        if self._send(challenge, addr):
            self.stats["challenge_sent"] += 1

    def _reject_hello(self, data: bytes, addr: Any, now: float) -> None:
        self.stats["hello_rejected"] += 1
        self._send_unverified(_REJECTED, addr, len(data), now)

    def _on_prove(self, data: bytes, addr: Any) -> None:
        now = self._clock()
        parsed = self._parse_claim(data, PROVE_SIZE)
        if parsed is None:
            self.stats["prove_rejected"] += 1
            self._send_unverified(_REJECTED, addr, len(data), now)
            return
        claim, game_id, role = parsed
        start = 1 + CLAIM_BYTES
        cookie = data[start:start + COOKIE_BYTES]
        nonce = data[start + COOKIE_BYTES:start + COOKIE_BYTES + NONCE_BYTES]
        offered = data[start + COOKIE_BYTES + NONCE_BYTES:]
        game = None
        key = b""
        if self._cookie_valid(cookie, claim, addr, now):
            key = self._signer.relay_key(game_id, role)
            expected = proof(key, bytes.fromhex(game_id), ROLE_CODES[role], cookie, nonce)
            if hmac.compare_digest(offered, expected):
                game = self._registry.peek_live(game_id, now)
        if game is None:
            self.stats["prove_rejected"] += 1
            self._send_unverified(_REJECTED, addr, len(data), now)
            return

        side = game.sides[role]
        generation = int.from_bytes(cookie[:GENERATION_BYTES], "big")
        self._side_lapsed(game, role, now)
        if side.addr == addr and side.accepted_proof == offered:
            # A retransmission: the answer to the first copy was lost.  It is
            # answered on a small allowance of its own; it must not refresh the
            # session's activity or spend its traffic allowance.
            if side.proof_retries.take(now):
                self._send_status(side, now)
            return
        if generation != side.generation + 1:
            self.stats["prove_replayed"] += 1
            return
        if not self._admit(game, role, len(data), now):
            return

        previous = self._bound.get(addr)
        if previous is not None and previous != (game, role):
            # This socket was registered for something else; that ends now.
            self._unbind(previous[0], previous[1])
        moved = side.addr != addr
        if moved and side.addr is not None:
            # A proven new address (for example after a NAT rebinding)
            # replaces the old one only now.
            del self._bound[side.addr]
            self.stats["rebound"] += 1
        recv_key, send_key = session_keys(key, cookie, nonce)
        side.start_session(addr, generation, offered, recv_key, send_key)
        self._bound[addr] = (game, role)
        self.stats["prove_accepted"] += 1

        peer = game.sides[other_role(role)]
        peer_live = self._registry.registered(game, other_role(role), now)
        if peer_live:
            self._registry.mark_rendezvous(game)
        self._send_status(side, now)
        if moved and peer_live:
            self._send_session(peer, STATUS_READY)

    def _unbind(self, game: Game, role: str) -> None:
        """Forget one side's session and tell its peer it is alone again."""
        side = game.sides[role]
        if side.addr is None:
            return
        self._bound.pop(side.addr, None)
        side.end_session()
        peer = game.sides[other_role(role)]
        if peer.addr is not None:
            self._send_session(peer, STATUS_WAITING)

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------
    def on_game_removed(self, game: Game, reason: str) -> None:
        """Registry callback: the game is gone, so are its registrations."""
        for side in game.sides.values():
            if side.addr is not None:
                self._send_session(side, STATUS_CLOSED)
                self._bound.pop(side.addr, None)
                side.end_session()
        # Running totals for operators (counts only, never an address or a payload).
        log.info(
            "relay totals after game %s: %d forwarded, %d accepted proofs, dropped %d without peer, "
            "%d bad tag, %d replayed, %d unknown sender",
            game.game_id[:8], self.stats["forwarded"], self.stats["prove_accepted"],
            self.stats["dropped_no_peer"], self.stats["dropped_bad_tag"],
            self.stats["dropped_replay"], self.stats["dropped_unknown_sender"],
        )

    def sweep(self, now: float | None = None) -> None:
        """Expire idle registrations and fully refilled source allowances."""
        now = self._clock() if now is None else now
        self._prune_source_challenges(now)
        for game, role in list(self._bound.values()):
            self._side_lapsed(game, role, now)
