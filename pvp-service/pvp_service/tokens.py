# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Opaque tokens bound to one game and one role.

A token is ``base64url(version | role | game id | mac)`` where ``mac`` is a
truncated HMAC-SHA256 over the first three parts.  Because the tag depends
on a secret only the service holds, a token cannot be guessed or altered,
and one issued for a game or role cannot be passed off as another.

Tokens are API credentials only; they never travel over UDP.  The relay
gets a separate *relay key* per game and role (``relay_key``), derived from
the same secret under a different label, so neither credential can be
computed from the other.  Launchers receive both over the API and pass the
relay credential (``relay_credential``) to the tunnel.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re

from .protocol import PROTOCOL_VERSION, RELAY_KEY_BYTES

ROLE_HOST = "host"
ROLE_JOIN = "join"
ROLES = (ROLE_HOST, ROLE_JOIN)

_VERSION = 1
_ROLE_CODES = {ROLE_HOST: 1, ROLE_JOIN: 2}
_ROLE_NAMES = {code: name for name, code in _ROLE_CODES.items()}

_GAME_ID_BYTES = 16
_MAC_BYTES = 18  # 144 bits; keeps the token a whole number of base64 groups
_PAYLOAD_BYTES = 2 + _GAME_ID_BYTES
_TOKEN_CHARS = (_PAYLOAD_BYTES + _MAC_BYTES) * 4 // 3  # 48, no padding
_DOMAIN = b"pvp-service/token/v1\x00"
_RELAY_DOMAIN = b"pvp-service/relay-key/v3\x00"
# Exactly the URL-safe alphabet: the decoder alone would also accept "+"
# and "/", giving one token several spellings.
_CANONICAL = re.compile(rb"[A-Za-z0-9_-]{%d}" % _TOKEN_CHARS)


def other_role(role: str) -> str:
    """Return the opposite role."""
    return ROLE_JOIN if role == ROLE_HOST else ROLE_HOST


class TokenSigner:
    """Issues and verifies tokens with one secret key."""

    def __init__(self, secret: bytes) -> None:
        if len(secret) < 16:
            raise ValueError("the signing secret is too short")
        self._secret = bytes(secret)

    def _mac(self, payload: bytes) -> bytes:
        digest = hmac.new(self._secret, _DOMAIN + payload, hashlib.sha256).digest()
        return digest[:_MAC_BYTES]

    def relay_key(self, game_id: str, role: str) -> bytes:
        """The secret a tunnel proves to the relay for ``role`` in ``game_id``."""
        message = _RELAY_DOMAIN + bytes.fromhex(game_id) + bytes((_ROLE_CODES[role],))
        return hmac.new(self._secret, message, hashlib.sha256).digest()[:RELAY_KEY_BYTES]

    def relay_credential(self, game_id: str, role: str) -> str:
        """What the launcher hands to the tunnel: version, role, game, key.

        ``base64url(version | role | game id | relay key)``, 64 characters.
        """
        raw = (
            bytes((PROTOCOL_VERSION, _ROLE_CODES[role]))
            + bytes.fromhex(game_id)
            + self.relay_key(game_id, role)
        )
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def issue(self, game_id: str, role: str) -> str:
        """Return a token for ``role`` in the game ``game_id`` (32 hex digits)."""
        raw_id = bytes.fromhex(game_id)
        if len(raw_id) != _GAME_ID_BYTES:
            raise ValueError("game_id must be 32 hexadecimal digits")
        payload = bytes((_VERSION, _ROLE_CODES[role])) + raw_id
        return base64.urlsafe_b64encode(payload + self._mac(payload)).decode("ascii")

    def verify(self, token: str | bytes) -> tuple[str, str] | None:
        """Return ``(game_id, role)`` for a genuine token, otherwise ``None``.

        The tag comparison takes the same time whatever the input, and all
        failures look alike to the caller.
        """
        if isinstance(token, str):
            try:
                token = token.encode("ascii")
            except UnicodeEncodeError:
                return None
        if _CANONICAL.fullmatch(token) is None:
            return None
        try:
            raw = base64.b64decode(token, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            return None
        payload, mac = raw[:_PAYLOAD_BYTES], raw[_PAYLOAD_BYTES:]
        if not hmac.compare_digest(mac, self._mac(payload)):
            return None
        role = _ROLE_NAMES.get(payload[1])
        if payload[0] != _VERSION or role is None:
            return None
        return payload[2:].hex(), role
