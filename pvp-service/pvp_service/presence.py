# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Who is around, and a way to knock on someone's door.

A *presence* says "this player is in the menus and can be invited". It is not
a game: it holds no relay credential, never matches and never appears in the
open-games list. A player who wants to invite another creates a friend game
(which has a code) and *knocks*: the service hands the game id and code to
the invited presence on its next heartbeat. Everything after that (the
invitation's content, accepting, refusing) travels as notes on the game.

All state is in memory. A presence that stops sending heartbeats disappears
after the idle timeout.

A presence has a status: ``available`` (the default) or ``in_game`` (its player is searching or
playing). A player who starts a game keeps its presence with heartbeats that say ``in_game``
instead of deleting it, so friends can see it is busy, like a chat app's presence. A busy presence
takes no knocks (409 ``presence_busy``) and its pending knocks are dropped; it is listed only to a
caller that asks for statuses (``statuses=1``), so a client that does not know them sees what it
always saw: busy players are not listed.
"""

from __future__ import annotations

import os
from collections import Counter
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .config import Config
from .errors import ApiError
from .ratelimit import CapNotice, TokenBucket, block_key
from .validation import Identity

if TYPE_CHECKING:
    from .registry import Game

log = logging.getLogger(__name__)

#: Caps. Fixed here; candidates for settings if the defaults prove wrong.
MAX_PRESENCES = 500
MAX_PRESENCES_PER_ADDRESS = 4
# Presences one IPv6 /48 may hold (its /64s together) are Config.block48_cap (PVP_BLOCK48_CAP);
# IPv4 addresses have only the cap above.
MAX_KNOCKS = 5              # the game keeps at most five pending challenges
MAX_KNOCKS_PER_SOURCE = 2   # pending knocks one source address can hold at one recipient
KNOCKS_PER_TARGET_PER_MIN = 6   # knocks one source address may send one recipient per minute
KNOCKS_PER_RECIPIENT_PER_MIN = 20   # knocks one recipient takes per minute from all sources together
MAX_DISMISS = 8             # knocks a recipient can dismiss in one heartbeat
KNOCK_BLOCK = 120.0         # seconds a dismissed knock's source may not knock that recipient again
MAX_RECENT = 16             # recent knocks a recipient can still dismiss (game id -> source)
MAX_BLOCKED = 32            # blocked sources kept per recipient (oldest dropped first)
MAX_LISTED = 50
#: Seconds a knock waits to be taken. A recipient that is free takes a knock on its next
#: heartbeat (a few seconds) and then waits for the challenge in the game itself, so a knock
#: only needs to outlive one or two heartbeats; a short life keeps junk from holding slots.
KNOCK_TTL = 30.0
#: Presence statuses. A heartbeat without a status leaves it unchanged; a new presence is available.
STATUS_AVAILABLE = "available"
STATUS_IN_GAME = "in_game"
STATUSES = (STATUS_AVAILABLE, STATUS_IN_GAME)


class Presence:
    __slots__ = ("presence_id", "identity", "name", "tag", "mark", "owner", "created_at", "last_seen", "knocks",
                 "recent", "blocked", "knock_budget", "status")

    def __init__(self, presence_id: str, identity: Identity, name: str, tag: str, owner: str, now: float,
                 mark: str = "") -> None:
        self.presence_id = presence_id
        self.identity = identity
        self.name = name
        #: The fingerprint of a key the player holds (see validation.parse_tag_key), or "".
        self.tag = tag
        #: The tag's mark under the service secret (TokenSigner.presence_mark), or "".
        self.mark = mark
        self.owner = owner
        self.created_at = now
        self.last_seen = now
        #: Pending knocks, oldest first: dicts of from, name, tag, mark, block, game_id, code, at, source.
        self.knocks: list[dict[str, Any]] = []
        #: Source address of each recent knock by game id, so a dismissal reaches the source
        #: even after the knock was taken (its game joined) or a new key sent it.
        self.recent: dict[str, str] = {}
        #: Source block (block_key) -> time until which its knocks to this player are refused.
        self.blocked: dict[str, float] = {}
        #: Knocks this player still takes this minute, from all sources together.
        self.knock_budget = TokenBucket(KNOCKS_PER_RECIPIENT_PER_MIN / 60.0, KNOCKS_PER_RECIPIENT_PER_MIN, now)
        #: STATUS_AVAILABLE or STATUS_IN_GAME (set by the player's heartbeats).
        self.status = STATUS_AVAILABLE


class PresenceBoard:
    """Owns every presence."""

    def __init__(self, config: Config, clock: Callable[[], float]) -> None:
        self._config = config
        self._clock = clock
        self._entries: dict[str, Presence] = {}
        self._by_source: Counter[str] = Counter()
        #: Presences per IPv6 /48 (block_key); an IPv4 owner is its own block and not counted here.
        self._by_block: Counter[str] = Counter()
        self._cap_notice = CapNotice(log)

    def __len__(self) -> int:
        return len(self._entries)

    def titles(self) -> list[str]:
        """The identity title of every listed player (counts for /v1/stats; nothing else)."""
        return [presence.identity.title for presence in self._entries.values()]

    def sweep(self, now: float | None = None) -> int:
        now = self._clock() if now is None else now
        due = [p for p in self._entries.values() if now - p.last_seen >= self._config.idle_timeout]
        for presence in due:
            self.remove(presence)
        return len(due)

    def remove(self, presence: Presence) -> None:
        if self._entries.pop(presence.presence_id, None) is not None:
            self._by_source[presence.owner] -= 1
            if self._by_source[presence.owner] <= 0:
                del self._by_source[presence.owner]
            block = block_key(presence.owner)
            if block != presence.owner:
                self._by_block[block] -= 1
                if self._by_block[block] <= 0:
                    del self._by_block[block]

    def get(self, presence_id: str) -> Presence | None:
        self.sweep()
        return self._entries.get(presence_id)

    def create(self, identity: Identity, name: str, tag: str, owner: str, mark: str = "") -> Presence:
        now = self._clock()
        self.sweep(now)
        if tag:
            # Only the holder of the tag's key can send it, so a newer presence with the same
            # tag is the same player coming back (a restart): it replaces the older one.
            for older in [p for p in self._entries.values() if p.tag == tag]:
                self.remove(older)
        if len(self._entries) >= MAX_PRESENCES:
            raise ApiError(503, "presence_full", "too many players are listed right now")
        block = block_key(owner)
        if self._by_source[owner] >= MAX_PRESENCES_PER_ADDRESS:
            raise ApiError(429, "too_many_presences", "too many players are listed from this address")
        if block != owner and self._by_block[block] >= self._config.block48_cap:
            self._cap_notice.hit("presences", self._config.block48_cap, now)
            raise ApiError(429, "too_many_presences",
                           "too many players are listed from your network right now; try again later")
        presence_id = os.urandom(16).hex()
        while presence_id in self._entries:  # pragma: no cover - 128 random bits
            presence_id = os.urandom(16).hex()
        presence = Presence(presence_id, identity, name, tag, owner, now, mark)
        self._entries[presence_id] = presence
        self._by_source[owner] += 1
        if block != owner:
            self._by_block[block] += 1
        return presence

    def listed(self, identity: Identity, *, busy: bool = False) -> list[Presence]:
        """The presences of one identity, oldest first; busy ones only when ``busy`` (the caller
        asked for statuses)."""
        self.sweep()
        return [p for p in self._entries.values()
                if p.identity == identity and (busy or p.status == STATUS_AVAILABLE)][:MAX_LISTED]

    def set_status(self, presence: Presence, status: str) -> None:
        """The player's own heartbeat says whether it is free. Going busy drops its pending knocks
        (it cannot take them); the age, the knock blocks and the idle expiry are unchanged."""
        presence.status = status
        if status != STATUS_AVAILABLE:
            presence.knocks = []

    def touch(self, presence: Presence, waiting_game: Callable[[str, str], Game | None]) -> list[dict[str, Any]]:
        """A heartbeat: refresh the presence and return its live knocks.

        A knock stays until its game is joined or gone, or it is too old.
        """
        now = self._clock()
        presence.last_seen = now
        presence.knocks = [
            knock for knock in presence.knocks
            if now - knock["at"] < KNOCK_TTL and waiting_game(knock["game_id"], knock["code"]) is not None
        ]
        return [
            {**{key: knock[key] for key in ("from", "name", "tag", "mark", "block", "game_id", "code")},
             "age": int(now - knock["at"])}
            for knock in presence.knocks
        ]

    def dismiss(self, presence: Presence, game_ids: list[str],
                game_source: Callable[[str], str | None] | None = None) -> None:
        """The recipient declines knocks (by game id): a pending one leaves its slots, and the
        source that sent it (its block_key) may not knock this player again for KNOCK_BLOCK
        seconds, whatever key or presence it uses next. The recipient dismisses a knock whose
        game brought no valid invitation in time and one it refused, never one it simply missed.
        A knock that already left ``recent`` (a flood of other knocks pushes it out) is traced
        through ``game_source``: the source that created its friend game, while the game lives."""
        if not game_ids:
            return
        now = self._clock()
        presence.knocks = [knock for knock in presence.knocks if knock["game_id"] not in game_ids]
        for game_id in game_ids:
            source = presence.recent.pop(game_id, None)
            if source is None and game_source is not None:
                source = game_source(game_id)
            if source is not None:
                key = block_key(source)
                presence.blocked.pop(key, None)
                presence.blocked[key] = now + KNOCK_BLOCK
        presence.blocked = {source: until for source, until in presence.blocked.items() if until > now}
        while len(presence.blocked) > MAX_BLOCKED:
            del presence.blocked[next(iter(presence.blocked))]

    def knock(self, target: Presence, sender: Presence, game_id: str, code: str, source: str = "",
              block_id: str = "") -> None:
        """Deliver a knock. ``block_id`` is the opaque id of the sender's network for this recipient
        (TokenSigner.knock_block), sent with the knock so the recipient can count junk per network."""
        if target is sender:
            raise ApiError(409, "knock_self", "a player cannot invite itself")
        if target.identity != sender.identity:
            raise ApiError(409, "identity_mismatch", "the two players are not compatible")
        if target.status != STATUS_AVAILABLE:
            raise ApiError(409, "presence_busy", "this player is in a game right now")
        now = self._clock()
        block = block_key(source)
        if target.blocked.get(block, 0.0) > now:
            raise ApiError(429, "knock_declined", "this player declined recent invitations from your network")
        if any(knock["game_id"] == game_id for knock in target.knocks):
            return
        if not target.knock_budget.take(now):
            raise ApiError(429, "knocks_busy", "this player is receiving too many invitations; try again shortly")
        # One pending knock per sender: a newer invitation replaces the sender's older one, so
        # one player cannot fill the recipient's slots.
        target.knocks = [knock for knock in target.knocks
                         if now - knock["at"] < KNOCK_TTL and knock["from"] != sender.presence_id]
        # A source address holds at most MAX_KNOCKS_PER_SOURCE of them whatever keys or
        # presences it uses (its oldest goes first), and a full set drops its oldest knock, so
        # a flood can delay an invitation but never lock a player's slots.
        own = [knock for knock in target.knocks if block_key(knock.get("source", "")) == block]
        while len(own) >= MAX_KNOCKS_PER_SOURCE:
            target.knocks.remove(own.pop(0))
        while len(target.knocks) >= MAX_KNOCKS:
            target.knocks.pop(0)
        target.knocks.append({"from": sender.presence_id, "name": sender.name, "tag": sender.tag,
                              "mark": sender.mark, "block": block_id, "game_id": game_id, "code": code,
                              "at": now, "source": source})
        target.recent.pop(game_id, None)
        target.recent[game_id] = source
        while len(target.recent) > MAX_RECENT:
            del target.recent[next(iter(target.recent))]
