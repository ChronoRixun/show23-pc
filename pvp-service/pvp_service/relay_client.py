# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""A small blocking client for the relay (protocol version 3).

This module is the reference for a tunnel on the game side: it shows every
datagram a client sends and how each answer is handled.  It depends on
nothing but the standard library and on no other module of this package, so
it can be copied as a single file or re-implemented in another language
line by line.

Typical use::

    with RelayClient(host, relay_port) as tunnel:
        tunnel.hello(relay_credential)     # from the pairing API answer
        tunnel.wait_for_peer(timeout=120)
        tunnel.send(b"...game datagram...")
        payload = tunnel.receive(timeout=0.5)

Registration is HELLO -> CHALLENGE -> PROVE -> status.  The relay key in
the credential never leaves this process: PROVE carries an HMAC made with
it.  Every later datagram in either direction carries a sequence number and
an 8-byte tag under keys of this session; anything that fails the check is
ignored.

A client object is meant to be driven by one thread.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import os
import re
import socket
import time

# Kept in step with ``protocol.py``; a test compares the two.
PROTOCOL_VERSION = 3
MSG_HELLO = 0x00
MSG_DATA = 0x01
MSG_KEEPALIVE = 0x02
MSG_BYE = 0x03
MSG_PROVE = 0x04
STATUS_WAITING = 0x10    # registered, the peer is not
STATUS_READY = 0x11      # registered, and so is the peer
STATUS_CLOSED = 0x12     # the game is over
STATUS_REJECTED = 0x13   # the HELLO or PROVE was refused
MSG_CHALLENGE = 0x14

MAX_PAYLOAD = 1400
GENERATION_BYTES = 8
COOKIE_BYTES = GENERATION_BYTES + 16
HANDSHAKE_TAG_BYTES = 16
NONCE_BYTES = 8
SEQ_BYTES = 4
TAG_BYTES = 8
SESSION_OVERHEAD = 1 + SEQ_BYTES + TAG_BYTES
MAX_SEQ = (1 << (8 * SEQ_BYTES)) - 1
REPLAY_WINDOW = 64

_CHALLENGE_LABEL = b"pvp-relay/v3/challenge\x00"
_HELLO_LABEL = b"pvp-relay/v3/hello\x00"
_PROVE_LABEL = b"pvp-relay/v3/prove\x00"
_C2R_LABEL = b"pvp-relay/v3/client-to-relay\x00"
_R2C_LABEL = b"pvp-relay/v3/relay-to-client\x00"
_CREDENTIAL = re.compile(r"[A-Za-z0-9_-]{64}")

_RECV_BYTES = 2048
#: PROVE is sent this many times for one cookie before starting over.
_PROVE_TRIES = 3
#: Winsock reports a datagram larger than the read buffer with this code.
_WSAEMSGSIZE = 10040


class RelayError(Exception):
    """Base class of the errors raised by ``RelayClient``."""


class RelayRejected(RelayError):
    """The relay refused the credential: it is wrong, or the game is gone."""


class RelayClosed(RelayError):
    """The relay announced that the game is over."""


def _tag(key: bytes, message: bytes) -> bytes:
    return hmac.digest(key, message, hashlib.sha256)[:TAG_BYTES]


def _too_big_for_buffer(exc: OSError) -> bool:
    """Whether ``exc`` is a read that did not fit the receive buffer.

    Winsock reports such a datagram as ``WSAEMSGSIZE`` and discards it;
    elsewhere the datagram is truncated and then dropped by the tag check.
    """
    return getattr(exc, "winerror", None) == _WSAEMSGSIZE or exc.errno == _WSAEMSGSIZE


class _Session:
    """Keys and sequence state of one registration."""

    __slots__ = ("send_key", "recv_key", "send_seq", "highest", "mask", "status_seq")

    def __init__(self, send_key: bytes, recv_key: bytes) -> None:
        self.send_key = send_key
        self.recv_key = recv_key
        self.send_seq = 0
        self.highest = 0     # newest sequence number received
        self.status_seq = 0
        self.mask = 0        # bit n: highest - n has been received

    def accept(self, data: bytes) -> bool:
        """Check the tag and the sequence number of a received datagram."""
        seq = int.from_bytes(data[1:1 + SEQ_BYTES], "big")
        if seq == 0:
            return False
        if seq <= self.highest:
            offset = self.highest - seq
            if offset >= REPLAY_WINDOW or (self.mask >> offset) & 1:
                return False
        if not hmac.compare_digest(data[-TAG_BYTES:], _tag(self.recv_key, data[:-TAG_BYTES])):
            return False
        if seq > self.highest:
            shift = seq - self.highest
            self.mask = ((self.mask << shift) | 1) & ((1 << REPLAY_WINDOW) - 1) \
                if shift < REPLAY_WINDOW else 1
            self.highest = seq
        else:
            self.mask |= 1 << (self.highest - seq)
        return True

    def seal(self, kind: int, payload: bytes = b"") -> bytes | None:
        """Build an authenticated datagram, or None when the session is used up."""
        if self.send_seq >= MAX_SEQ:
            return None
        self.send_seq += 1
        message = bytes((kind,)) + self.send_seq.to_bytes(SEQ_BYTES, "big") + payload
        return message + _tag(self.send_key, message)


class _ReadBudget:
    """Raw socket reads remaining across all phases of one public call."""

    def __init__(self, remaining: int = 256) -> None:
        self.remaining = remaining


class RelayClient:
    """Talks to the relay through one UDP socket.

    After ``hello`` succeeds the attributes ``registered`` and
    ``peer_present`` follow the status datagrams the relay sends; they are
    refreshed whenever ``receive``, ``wait_for_peer`` or ``poll`` runs.
    ``closed_by_relay`` becomes true when the relay reports the game over.

    At most ``max_inbox`` received payloads wait for ``receive``; beyond
    that the oldest are dropped, as the network could have dropped them,
    and counted in ``dropped``.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        local_port: int = 0,
        max_payload: int = MAX_PAYLOAD,
        max_inbox: int = 256,
    ) -> None:
        family, _, _, _, self._relay = socket.getaddrinfo(
            host, port, type=socket.SOCK_DGRAM
        )[0]
        self._sock = socket.socket(family, socket.SOCK_DGRAM)
        # Binding up front fixes the local port, which is what the relay
        # will know this client by.
        self._sock.bind(("", local_port))
        self._max_payload = max_payload
        self._claim = b""
        self._relay_key = b""
        self._offer = b""
        self._cookie: bytes | None = None
        self._session: _Session | None = None
        self._pending: _Session | None = None
        self._handshaking = False
        self._inbox: collections.deque[bytes] = collections.deque(maxlen=max_inbox)
        self.dropped = 0
        self.registered = False
        self.peer_present = False
        self.closed_by_relay = False
        self.rejected = False
        self.unverified_version = None

    # ------------------------------------------------------------------
    @property
    def local_port(self) -> int:
        return self._sock.getsockname()[1]

    def __enter__(self) -> "RelayClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    def _transmit(self, datagram: bytes) -> None:
        try:
            self._sock.sendto(datagram, self._relay)
        except (BlockingIOError, ConnectionError):
            pass  # as good as lost on the wire; the caller's retries cover it

    def _set_credential(self, credential: str | bytes) -> None:
        text = credential.decode("ascii") if isinstance(credential, bytes) else credential
        if _CREDENTIAL.fullmatch(text) is None:
            raise ValueError("not a relay credential")
        raw = base64.urlsafe_b64decode(text)
        version, role, game_raw, key = raw[0], raw[1], raw[2:18], raw[18:]
        if version != PROTOCOL_VERSION:
            raise ValueError(f"relay credential for protocol {version}, not {PROTOCOL_VERSION}")
        self._claim = bytes((PROTOCOL_VERSION,)) + game_raw + bytes((role,))
        self._relay_key = key

    def _prove(self, cookie: bytes) -> bytes:
        """Build a PROVE for ``cookie`` and get ready for the session it opens."""
        nonce = os.urandom(NONCE_BYTES)
        game_and_role = self._claim[1:]
        proof = hmac.digest(
            self._relay_key, _PROVE_LABEL + game_and_role + cookie + nonce, hashlib.sha256
        )[:16]
        self._pending = _Session(
            hmac.digest(self._relay_key, _C2R_LABEL + cookie + nonce, hashlib.sha256),
            hmac.digest(self._relay_key, _R2C_LABEL + cookie + nonce, hashlib.sha256),
        )
        return bytes((MSG_PROVE,)) + self._claim + cookie + nonce + proof

    def hello(
        self, credential: str | bytes, timeout: float = 5.0, retry_every: float = 0.25
    ) -> int:
        """Register with the relay and return the status it answered.

        Runs the whole handshake, repeating each step until an answer
        arrives, because any datagram may be lost.  Calling ``hello`` again
        later is always safe; it is also how a client re-registers after its
        public address changed.  The previous registration keeps working
        until the new one is confirmed.

        Raises ``RelayRejected`` if retries expire with a matching unverified hint and
        ``TimeoutError`` if it does not answer at all.
        """
        if retry_every <= 0:
            raise ValueError("retry_every must be positive")
        self._set_credential(credential)
        self.rejected = False
        self.unverified_version = None
        self.closed_by_relay = False
        self._handshaking = True
        try:
            return self._handshake(time.monotonic() + timeout, retry_every)
        finally:
            self._handshaking = False
            self._pending = None

    def _handshake(self, deadline: float, retry_every: float) -> int:
        budget = _ReadBudget()
        while budget.remaining and time.monotonic() < deadline:
            self._cookie = None
            self._offer = self._claim + os.urandom(NONCE_BYTES)
            auth = hmac.digest(self._relay_key, _HELLO_LABEL + self._offer, hashlib.sha256)
            self._transmit(bytes([MSG_HELLO]) + self._offer + auth[:HANDSHAKE_TAG_BYTES])
            self._wait(lambda: self._cookie is not None, deadline, retry_every, budget)
            if self._cookie is None:
                continue
            prove = self._prove(self._cookie)
            for _ in range(_PROVE_TRIES):
                if not budget.remaining or time.monotonic() >= deadline:
                    break
                self._transmit(prove)
                self._wait(lambda: self._pending is None, deadline, retry_every, budget)
                if self._pending is None:
                    self.rejected = False
                    if self.closed_by_relay:
                        raise RelayClosed("the relay closed the game")
                    return STATUS_READY if self.peer_present else STATUS_WAITING
            self._pending = None
        if self.rejected:
            raise RelayRejected("registration timed out after an unverified rejection")
        if self.unverified_version is not None:
            raise TimeoutError(f"unverified relay version hint: {self.unverified_version}")
        raise TimeoutError("no authenticated registration within the time and packet limits")

    def _wait(self, done, deadline: float, step: float, budget: _ReadBudget) -> None:
        until = min(deadline, time.monotonic() + step)
        while not done() and self._pump(until, budget):
            pass

    def _send_session(self, kind: int, payload: bytes = b"") -> bool:
        if self._session is None:
            return False
        datagram = self._session.seal(kind, payload)
        if datagram is None:
            return False  # sequence numbers used up: call hello() again
        self._transmit(datagram)
        return True

    def send(self, payload: bytes) -> bool:
        """Send one game datagram to the peer.

        Returns False without sending when there is no registration.
        """
        if len(payload) > self._max_payload:
            raise ValueError(f"payload exceeds {self._max_payload} bytes")
        return self._send_session(MSG_DATA, payload)

    def keepalive(self) -> None:
        """Tell the relay this side is alive; it answers with a status.

        Send one every few seconds while there is no DATA to send.  It keeps
        the registration and any NAT mapping on the path open, and the
        answer refreshes ``peer_present``.
        """
        self._send_session(MSG_KEEPALIVE)

    # ------------------------------------------------------------------
    # Receiving
    # ------------------------------------------------------------------
    def _pump(self, deadline: float, budget: _ReadBudget, nonblocking: bool = False) -> bool:
        """Read until one handled packet, timeout, or raw-read budget exhaustion."""
        while budget.remaining > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 and not nonblocking:
                break
            self._sock.settimeout(0 if nonblocking else remaining)
            budget.remaining -= 1
            try:
                data, addr = self._sock.recvfrom(_RECV_BYTES)
            except (TimeoutError, BlockingIOError):
                break
            except ConnectionError:
                continue
            except OSError as exc:
                if _too_big_for_buffer(exc):
                    # A datagram that did not fit the buffer is a lost packet,
                    # not a reason to stop reading.
                    self.dropped += 1
                    continue
                raise
            if addr == self._relay and data and self._handle(data):
                return True
        return False

    def _handle(self, data: bytes) -> bool:
        """Process one datagram; return whether it was genuine."""
        kind = data[0]
        if kind == MSG_CHALLENGE:
            if (not self._handshaking or self._pending is not None or self._cookie is not None
                    or len(data) != 2 + COOKIE_BYTES + HANDSHAKE_TAG_BYTES
                    or data[1] != PROTOCOL_VERSION):
                return False
            cookie = data[2:-HANDSHAKE_TAG_BYTES]
            auth = hmac.digest(self._relay_key, _CHALLENGE_LABEL + self._offer + cookie,
                               hashlib.sha256)
            if not hmac.compare_digest(auth[:HANDSHAKE_TAG_BYTES], data[-HANDSHAKE_TAG_BYTES:]):
                return False
            self._cookie = cookie
            return True
        if kind == STATUS_REJECTED:
            # Unauthenticated by nature, so it only counts during hello().
            if len(data) == 2 and self._handshaking:
                self.unverified_version = data[1]
                if data[1] == PROTOCOL_VERSION:
                    self.rejected = True
                return False
            return False
        if kind not in (MSG_DATA, STATUS_WAITING, STATUS_READY, STATUS_CLOSED):
            return False
        if kind != MSG_DATA and len(data) != SESSION_OVERHEAD:
            return False
        if len(data) < SESSION_OVERHEAD:
            return False
        if kind == MSG_DATA and len(data) > SESSION_OVERHEAD + self._max_payload:
            # Never buffer a payload longer than the negotiated maximum.
            return False
        if self._pending is not None and self._pending.accept(data):
            # The first datagram of the new session confirms the PROVE.
            self._session, self._pending = self._pending, None
            self.registered = True
            self.closed_by_relay = False
            self.peer_present = kind == MSG_DATA
        elif self._session is None or not self._session.accept(data):
            return False
        if kind == MSG_DATA:
            if len(self._inbox) == self._inbox.maxlen:
                self.dropped += 1
            self._inbox.append(data[1 + SEQ_BYTES:-TAG_BYTES])
            return True
        seq = int.from_bytes(data[1:1 + SEQ_BYTES], "big")
        if seq <= self._session.status_seq:
            return False
        self._session.status_seq = seq
        if kind == STATUS_WAITING:
            self.registered, self.peer_present = True, False
        elif kind == STATUS_READY:
            self.registered, self.peer_present = True, True
        elif kind == STATUS_CLOSED:
            self.registered, self.peer_present = False, False
            self.closed_by_relay = True
            self._session = None
        return True

    def receive(self, timeout: float | None = 1.0) -> bytes | None:
        """Return the next game datagram from the peer.

        Returns ``None`` if nothing arrives within ``timeout`` seconds
        (``timeout=0`` takes only what has already arrived).  Raises
        ``RelayClosed`` once the relay has reported the game over and no
        datagram is left to hand out.
        """
        deadline = time.monotonic() + (timeout if timeout is not None else 1e9)
        budget = _ReadBudget()
        while not self._inbox:
            if self.closed_by_relay:
                raise RelayClosed("the relay closed the game")
            if not self._pump(deadline, budget, timeout == 0):
                break
        return self._inbox.popleft() if self._inbox else None

    def poll(self, timeout: float = 0.0, max_datagrams: int = 256) -> int:
        """Process datagrams for up to ``timeout`` seconds without returning any.

        Attempts at most ``max_datagrams`` raw reads and returns the number handled.
        Payloads stay queued for ``receive``; statuses update the attributes.
        """
        deadline = time.monotonic() + timeout
        handled = 0
        budget = _ReadBudget(max_datagrams)
        while self._pump(deadline, budget, timeout == 0):
            handled += 1
        return handled

    def wait_for_peer(self, timeout: float = 30.0, probe_every: float = 0.5) -> bool:
        """Wait until the relay reports the peer registered.

        The relay announces the peer once, unprompted; that datagram can be
        lost, so this method also probes with KEEPALIVE.  Returns whether
        the peer is present.
        """
        if probe_every <= 0:
            raise ValueError("probe_every must be positive")
        deadline = time.monotonic() + timeout
        next_probe = time.monotonic()
        budget = _ReadBudget()
        while budget.remaining and not self.peer_present and not self.closed_by_relay:
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_probe:
                self.keepalive()
                next_probe = now + probe_every
            self._pump(min(deadline, next_probe), budget)
        return self.peer_present

    # ------------------------------------------------------------------
    def close(self, send_bye: bool = True) -> None:
        """Leave the relay (best effort) and close the socket."""
        if self._sock.fileno() == -1:
            return
        if send_bye and self.registered:
            self._send_session(MSG_BYE)
        self._sock.close()
        self.registered = False
