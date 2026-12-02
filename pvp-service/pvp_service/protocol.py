# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Wire format of the relay datagram protocol, version 3.

Every datagram starts with one type byte.  Integers are big-endian.

Handshake (carries a version byte)::

    client -> relay  0x00 HELLO      version | game_id(16) | role(1) | attempt(8) | tag(16)  43 bytes
    relay -> client  0x14 CHALLENGE  version | cookie(24) | tag(16)                     42 bytes
    client -> relay  0x04 PROVE      version | game_id(16) | role(1) | cookie(24)
                                     | nonce(8) | proof(16)                               67 bytes
    relay -> client  0x13 REJECTED   version                                               2 bytes

Session (after a successful PROVE; authenticated by a tag)::

    either direction 0x01 DATA       seq(4) | payload(0..max_payload) | tag(8)
    client -> relay  0x02 KEEPALIVE  seq(4) | tag(8)
    client -> relay  0x03 BYE        seq(4) | tag(8)
    relay -> client  0x10 WAITING    seq(4) | tag(8)
    relay -> client  0x11 READY      seq(4) | tag(8)
    relay -> client  0x12 CLOSED     seq(4) | tag(8)

``role`` is 1 for the host and 2 for the joiner.  The ``cookie`` is the
eight-byte generation followed by a 16-byte address authenticator. Its HMAC is
under a key only the relay knows, over the generation, claim, candidate
address and the current time period.  ``proof`` shows that the sender holds
the relay key without sending it.  Each session has one key per direction
and a sequence number per direction; ``tag`` is a truncated HMAC over the
type byte, the sequence number and the payload.

The handshake datagrams carry the version so a later protocol can be told
apart; the session datagrams do not, because the version is fixed by the
handshake that opened the session.
"""

from __future__ import annotations

import hashlib
import hmac

PROTOCOL_VERSION = 3

ROLE_CODES = {"host": 1, "join": 2}
ROLE_NAMES = {code: name for name, code in ROLE_CODES.items()}

# Client to relay.
MSG_HELLO = 0x00
MSG_DATA = 0x01
MSG_KEEPALIVE = 0x02
MSG_BYE = 0x03
MSG_PROVE = 0x04

# Relay to client.
STATUS_WAITING = 0x10
STATUS_READY = 0x11
STATUS_CLOSED = 0x12
STATUS_REJECTED = 0x13
MSG_CHALLENGE = 0x14

#: Largest game payload carried in one DATA datagram, in bytes.
MAX_PAYLOAD = 1400

GAME_ID_BYTES = 16
GENERATION_BYTES = 8
COOKIE_BYTES = GENERATION_BYTES + 16
HANDSHAKE_TAG_BYTES = 16
NONCE_BYTES = 8
PROOF_BYTES = 16
SEQ_BYTES = 4
TAG_BYTES = 8

CLAIM_BYTES = 1 + GAME_ID_BYTES + 1
HELLO_SIZE = 1 + CLAIM_BYTES + NONCE_BYTES + HANDSHAKE_TAG_BYTES
CHALLENGE_SIZE = 1 + 1 + COOKIE_BYTES + HANDSHAKE_TAG_BYTES
PROVE_SIZE = 1 + CLAIM_BYTES + COOKIE_BYTES + NONCE_BYTES + PROOF_BYTES
REJECTED_SIZE = 2
#: Bytes a session datagram adds to its payload: type, sequence, tag.
SESSION_OVERHEAD = 1 + SEQ_BYTES + TAG_BYTES

#: Highest sequence number; a session that reaches it must be renewed.
MAX_SEQ = (1 << (8 * SEQ_BYTES)) - 1
#: How far behind the newest one a sequence number may arrive.
REPLAY_WINDOW = 64

#: Length of the relay key in a relay credential, in bytes.
RELAY_KEY_BYTES = 30

_CHALLENGE_LABEL = b"pvp-relay/v3/challenge\x00"
_HELLO_LABEL = b"pvp-relay/v3/hello\x00"
_PROVE_LABEL = b"pvp-relay/v3/prove\x00"
_C2R_LABEL = b"pvp-relay/v3/client-to-relay\x00"
_R2C_LABEL = b"pvp-relay/v3/relay-to-client\x00"


def hello_tag(relay_key: bytes, offer: bytes) -> bytes:
    return hmac.digest(relay_key, _HELLO_LABEL + offer, hashlib.sha256)[:HANDSHAKE_TAG_BYTES]


def challenge_tag(relay_key: bytes, offer: bytes, cookie: bytes) -> bytes:
    return hmac.digest(relay_key, _CHALLENGE_LABEL + offer + cookie, hashlib.sha256)[:HANDSHAKE_TAG_BYTES]


def proof(relay_key: bytes, game_raw: bytes, role_code: int, cookie: bytes, nonce: bytes) -> bytes:
    """What a PROVE must carry to show possession of ``relay_key``."""
    message = _PROVE_LABEL + game_raw + bytes((role_code,)) + cookie + nonce
    return hmac.digest(relay_key, message, hashlib.sha256)[:PROOF_BYTES]


def session_keys(relay_key: bytes, cookie: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    """The two keys of a session: client-to-relay and relay-to-client."""
    return (
        hmac.digest(relay_key, _C2R_LABEL + cookie + nonce, hashlib.sha256),
        hmac.digest(relay_key, _R2C_LABEL + cookie + nonce, hashlib.sha256),
    )


def tag(key: bytes, message: bytes) -> bytes:
    """The tag of a session datagram: ``message`` is everything before it."""
    return hmac.digest(key, message, hashlib.sha256)[:TAG_BYTES]


class ReplayWindow:
    """Accepts each sequence number at most once, tolerating some reordering.

    Bit ``n`` of ``mask`` records whether ``highest - n`` has been seen.
    Sequence number 0 is never valid, so a fresh window accepts 1 onwards.
    """

    __slots__ = ("highest", "mask")

    _FULL = (1 << REPLAY_WINDOW) - 1

    def __init__(self) -> None:
        self.highest = 0
        self.mask = 0

    def fresh(self, seq: int) -> bool:
        """Whether ``seq`` would be accepted.  Does not record it."""
        if seq == 0:
            return False
        if seq > self.highest:
            return True
        offset = self.highest - seq
        return offset < REPLAY_WINDOW and not (self.mask >> offset) & 1

    def record(self, seq: int) -> None:
        """Mark ``seq`` as seen.  Call only after ``fresh`` and a valid tag."""
        if seq > self.highest:
            shift = seq - self.highest
            self.mask = ((self.mask << shift) | 1) & self._FULL if shift < REPLAY_WINDOW else 1
            self.highest = seq
        else:
            self.mask |= 1 << (self.highest - seq)
