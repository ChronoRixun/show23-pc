# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""In-memory registry of games: creation, pairing, expiry and results.

A *game* starts as a host waiting for an opponent and becomes a *match*
when someone joins.  Everything lives in plain dictionaries owned by the
event loop thread, so there are no locks.  The registry knows nothing about
sockets; the relay stores its per-side state on the ``Game`` objects and is
told through ``on_removed`` when a game goes away.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from collections import Counter
from collections.abc import Callable
from typing import Any

from .config import Config
from .errors import ApiError
from .protocol import ReplayWindow
from .ratelimit import CapNotice, TokenBucket, block_key
from .tokens import ROLE_HOST, ROLE_JOIN, ROLES, other_role
from .settlement import LEFT_ON_REASONS, SidedReport, settle
from .validation import CODE_ALPHABET, CODE_LENGTH, DD_SQUAD_TITLES, Identity, ResultReport

log = logging.getLogger(__name__)

#: Most entries returned by one list request.
LIST_LIMIT = 50

#: Most retired friend codes remembered (to answer "expired" not "unknown").
_RETIRED_CODES_LIMIT = 5000

SINGLE_REPORT_WAIT = 20.0
# Show 23 sends heartbeats at most 20 seconds apart during normal gameplay.
# Allow two missed heartbeats plus jitter, and observe the full window after the claim.
ACCUSATION_INACTIVITY_WAIT = 45.0
# Every squad-enabled title, including Show 24 DD Casual and DD Friend, uses guarded results,
# as do the Online Rated titles of Show 23 and Show 24.
GUARDED_RESULT_TITLES = DD_SQUAD_TITLES | {"CUSA35521", "CUSA35521.online_rated", "CUSA43942.online_rated"}

# Reasons a game is removed; they appear in the log only.
REMOVED_DELETED = "deleted"
REMOVED_EXPIRED = "expired"      # nobody joined in time
REMOVED_LIFETIME = "lifetime"    # the match hit its hard lifetime
REMOVED_IDLE = "idle"            # no heartbeat and no relay traffic
#: Notes one side may leave on one game (an invitation, its answer, a few status lines).
MAX_NOTES_PER_SIDE = 32
REMOVED_NO_RENDEZVOUS = "no_rendezvous"  # the tunnels never both arrived
REMOVED_SHUTDOWN = "shutdown"


class Side:
    """Relay state of one role in a game.

    ``addr`` is the verified UDP address of the role's tunnel, or ``None``
    while that side is not registered with the relay.  It is never returned
    by the API or written to a log.  ``recv_key`` / ``send_key`` and the
    sequence state belong to the current session and change with every
    successful PROVE.
    """

    __slots__ = (
        "addr", "last_seen", "last_heartbeat", "last_relay_data",
        "packets", "bytes", "generation", "accepted_proof", "challenges",
        "proof_retries", "recv_key", "send_key", "window", "send_seq",
    )

    def __init__(self, config: Config, now: float) -> None:
        self.addr: Any = None
        self.last_seen = now
        self.last_heartbeat = self.last_relay_data = now
        self.generation = 0  # survives unbind until the game ends
        self.accepted_proof = b""
        self.challenges = TokenBucket(16, 16, now)
        # A duplicate of the current proof is answered on this allowance alone,
        # so it cannot keep a quiet side alive or contend with the session's
        # own traffic caps.
        self.proof_retries = TokenBucket(8, 8, now)
        self.recv_key = b""
        self.send_key = b""
        self.window = ReplayWindow()
        self.send_seq = 0
        # Buckets hold one second of traffic, so short bursts pass.
        self.packets = TokenBucket(
            config.relay_packets_per_sec, config.relay_packets_per_sec, now
        )
        self.bytes = TokenBucket(
            config.relay_bytes_per_sec, config.relay_bytes_per_sec, now
        )

    def start_session(
        self, addr: Any, generation: int, accepted_proof: bytes, recv_key: bytes, send_key: bytes
    ) -> None:
        self.addr = addr
        self.generation = generation
        self.accepted_proof = accepted_proof
        self.recv_key, self.send_key = recv_key, send_key
        self.window = ReplayWindow()
        self.send_seq = 0

    def end_session(self) -> None:
        self.addr = None
        self.accepted_proof = self.recv_key = self.send_key = b""


class Game:
    """One game, from "waiting for an opponent" to the end of the match."""

    __slots__ = (
        "game_id", "identity", "mode", "code", "settings", "host_name",
        "join_name", "join_settings", "owner", "joiner", "created_at", "joined_at",
        "last_activity", "rendezvous_done", "results", "result_sides", "sides", "squads", "squad_ready",
        "first_result_at", "final_settlement", "notes", "test",
    )

    def __init__(
        self,
        game_id: str,
        identity: Identity,
        mode: str,
        code: str | None,
        settings: dict[str, Any],
        host_name: str,
        owner: str,
        config: Config,
        now: float,
        test: bool = False,
    ) -> None:
        self.game_id = game_id
        #: Created by a test run (the optional ``test`` field); left out of /v1/stats only.
        self.test = test
        self.identity = identity
        self.mode = mode
        self.code = code
        self.settings = settings
        self.host_name = host_name
        self.join_name: str | None = None
        #: The joiner's own settings (optional), shown to the host only.
        self.join_settings: dict[str, Any] | None = None
        #: Rate-limit keys of the creator and the joiner, shared by API and relay.
        self.owner = owner
        self.joiner: str | None = None
        self.created_at = now
        self.joined_at: float | None = None
        self.last_activity = now
        #: Whether both tunnels have been verified at the relay together.
        self.rendezvous_done = False
        self.results: dict[str, ResultReport] = {}
        self.first_result_at: float | None = None
        self.final_settlement: dict[str, Any] | None = None
        #: One immutable DD snapshot per role, kept in memory for the match.
        self.squads: dict[str, dict[str, Any]] = {}
        self.squad_ready: set[str] = set()
        #: Opaque notes each role left for the other, in order; see add_note.
        self.notes: dict[str, list[str]] = {role: [] for role in ROLES}
        #: The side (home/away) each reporting role played; see settlement.py.
        self.result_sides: dict[str, str] = {}
        self.sides = {role: Side(config, now) for role in ROLES}

    @property
    def matched(self) -> bool:
        return self.joined_at is not None

    @property
    def state(self) -> str:
        return "matched" if self.matched else "waiting"


class Registry:
    """Owns every live game."""

    def __init__(self, config: Config, clock: Callable[[], float]) -> None:
        self._config = config
        self._clock = clock
        # Insertion order is creation order, which "quick join" relies on.
        self._games: dict[str, Game] = {}
        self._codes: dict[str, Game] = {}
        self._retired_codes: dict[str, float] = {}
        self._matches = 0
        #: Matches in progress per source key (creator or joiner).
        self._matches_by_source: Counter[str] = Counter()
        #: Matches in progress per IPv6 /48 (block_key) that differs from its source key.
        self._matches_by_block: Counter[str] = Counter()
        #: Called as ``on_removed(game, reason)`` after a game is dropped.
        self.on_removed: Callable[[Game, str], None] | None = None
        self._cap_notice = CapNotice(log)

    # ------------------------------------------------------------------
    # Counts
    # ------------------------------------------------------------------
    @property
    def match_count(self) -> int:
        return self._matches

    @property
    def waiting_count(self) -> int:
        return len(self._games) - self._matches

    def stats_counts(self) -> tuple[list[tuple[str, bool]], int]:
        """(title, matched) for every game not marked as a test, and the number of test games
        left out. Counts only: no names, codes, addresses or game ids."""
        counted: list[tuple[str, bool]] = []
        hidden = 0
        for game in self._games.values():
            if game.test:
                hidden += 1
            else:
                counted.append((game.identity.title, game.matched))
        return counted, hidden

    # ------------------------------------------------------------------
    # Expiry
    # ------------------------------------------------------------------
    def _expiry_reason(self, game: Game, now: float) -> str | None:
        if game.joined_at is None:
            if now - game.created_at >= self._config.unjoined_ttl:
                return REMOVED_EXPIRED
        elif now - game.joined_at >= self._config.match_ttl:
            return REMOVED_LIFETIME
        elif (
            not game.rendezvous_done
            and now - game.joined_at >= self._config.rendezvous_timeout
        ):
            return REMOVED_NO_RENDEZVOUS
        if now - game.last_activity >= self._config.idle_timeout:
            return REMOVED_IDLE
        return None

    def expires_in(self, game: Game, now: float) -> float:
        """Seconds until the game's hard limit (ignoring the idle timeout)."""
        if game.joined_at is None:
            return max(0.0, game.created_at + self._config.unjoined_ttl - now)
        return max(0.0, game.joined_at + self._config.match_ttl - now)

    def _alive(self, game: Game | None, now: float) -> Game | None:
        """Return ``game`` unless it is due; a due game is removed on the spot.

        Checking on access means an expired game is never served even if
        the periodic sweep has not run yet.
        """
        if game is None:
            return None
        reason = self._expiry_reason(game, now)
        if reason is not None:
            self.remove(game, reason)
            return None
        return game

    def alive(self, game: Game, now: float) -> bool:
        """Whether ``game`` is still live at ``now``; removes it if it is due.

        The relay calls this for every registered datagram, so a game past a
        deadline never forwards or refreshes anything between two sweeps.
        """
        return self._games.get(game.game_id) is game and self._alive(game, now) is not None

    def mark_rendezvous(self, game: Game) -> None:
        """Both tunnels are verified: the rendezvous deadline no longer applies."""
        game.rendezvous_done = True

    def sweep(self, now: float | None = None) -> int:
        """Remove every game that is due.  Returns how many were removed."""
        now = self._clock() if now is None else now
        due = [
            (game, reason)
            for game in self._games.values()
            if (reason := self._expiry_reason(game, now)) is not None
        ]
        for game, reason in due:
            self.remove(game, reason)
        for code in [c for c, until in self._retired_codes.items() if until <= now]:
            del self._retired_codes[code]
        return len(due)

    def remove(self, game: Game, reason: str) -> None:
        """Drop a game and tell the relay about it."""
        if self._games.pop(game.game_id, None) is None:
            return
        if game.matched:
            self._matches -= 1
            for source in self._match_sources(game):
                self._matches_by_source[source] -= 1
                if self._matches_by_source[source] <= 0:
                    del self._matches_by_source[source]
            for block in self._match_blocks(game):
                self._matches_by_block[block] -= 1
                if self._matches_by_block[block] <= 0:
                    del self._matches_by_block[block]
        if game.code is not None:
            self._codes.pop(game.code, None)
            if len(self._retired_codes) < _RETIRED_CODES_LIMIT:
                self._retired_codes[game.code] = self._clock() + self._config.unjoined_ttl
        log.info("game %s removed (%s)", game.game_id[:8], reason)
        if self.on_removed is not None:
            self.on_removed(game, reason)

    def clear(self) -> None:
        """Remove everything; used on shutdown."""
        for game in list(self._games.values()):
            self.remove(game, REMOVED_SHUTDOWN)

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------
    @staticmethod
    def _match_sources(game: Game) -> set[str]:
        """The source keys a match counts against (one if both are equal)."""
        return {source for source in (game.owner, game.joiner) if source is not None}

    @staticmethod
    def _match_blocks(game: Game) -> set[str]:
        """The IPv6 /48 blocks a match counts against (only blocks wider than their source key)."""
        return {block for source in (game.owner, game.joiner)
                if source is not None and (block := block_key(source)) != source}

    def _matches_cap(self, source: str) -> str | None:
        """Whether ``source`` (or its IPv6 /48) already takes part in as many matches as allowed:
        ``max_matches_per_address`` per source key ("address"), ``block48_cap`` per /48 ("network";
        v6 combined review N1, a setting since v7 review F2); ``None`` when it may take part."""
        if self._matches_by_source[source] >= self._config.max_matches_per_address:
            return "address"
        block = block_key(source)
        if block != source and self._matches_by_block[block] >= self._config.block48_cap:
            return "network"
        return None

    def matches_of(self, source: str) -> int:
        """Matches in progress that ``source`` takes part in."""
        return self._matches_by_source[source]

    def _host_busy(self, game: Game) -> str | None:
        return self._matches_cap(game.owner)

    def get(self, game_id: str) -> Game | None:
        return self._alive(self._games.get(game_id), self._clock())

    def peek_live(self, game_id: str, now: float) -> Game | None:
        """Handshake lookup without triggering removal or notifications."""
        game = self._games.get(game_id)
        if game is not None and self._expiry_reason(game, now) is None:
            return game
        return None

    def registered(self, game: Game, role: str, now: float) -> bool:
        side = game.sides[role]
        return side.addr is not None and now - side.last_seen < self._config.idle_timeout

    def heartbeat(self, game: Game, role: str) -> None:
        """Note that this authenticated participant is still there."""
        now = self._clock()
        game.sides[role].last_heartbeat = now
        game.last_activity = now

    def list_open(self, identity: Identity) -> list[Game]:
        """Open games waiting for an opponent with this identity, oldest first."""
        now = self._clock()
        found = []
        # A plain scan: the registry holds a few hundred games at most.
        for game in list(self._games.values()):
            if game.mode != "open" or game.matched or game.identity != identity:
                continue
            if self._host_busy(game):
                continue  # it could not be joined anyway
            if self._alive(game, now) is not None:
                found.append(game)
                if len(found) >= LIST_LIMIT:
                    break
        return found

    # ------------------------------------------------------------------
    # Create and join
    # ------------------------------------------------------------------
    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            if code not in self._codes and code not in self._retired_codes:
                return code

    def create(
        self,
        identity: Identity,
        mode: str,
        settings: dict[str, Any],
        name: str,
        owner: str,
        test: bool = False,
    ) -> Game:
        now = self._clock()
        if self.waiting_count >= self._config.max_waiting_games:
            self.sweep(now)  # make room if anything is due
        if self.waiting_count >= self._config.max_waiting_games:
            raise ApiError(503, "service_full", "too many games are waiting; try later")
        block = block_key(owner)
        waiting = [
            game for game in self._games.values()
            if not game.matched and block_key(game.owner) == block
            and self._expiry_reason(game, now) is None
        ]
        owned = sum(1 for game in waiting if game.owner == owner)
        if owned >= self._config.max_games_per_address:
            raise ApiError(
                429, "too_many_games",
                "this address already has too many games waiting for an opponent",
            )
        # An IPv6 /48 holds at most block48_cap waiting games across its /64s (v6 combined review N1).
        if block != owner and len(waiting) >= self._config.block48_cap:
            self._cap_notice.hit("waiting games", self._config.block48_cap, now)
            raise ApiError(
                429, "too_many_games",
                "your network has too many games waiting for an opponent right now; try again later",
            )
        game = Game(
            game_id=secrets.token_hex(16),
            identity=identity,
            mode=mode,
            code=self._new_code() if mode == "friend" else None,
            settings=settings,
            host_name=name,
            owner=owner,
            config=self._config,
            now=now,
            test=test,
        )
        self._games[game.game_id] = game
        if game.code is not None:
            self._codes[game.code] = game
        log.info("game %s created (%s)", game.game_id[:8], mode)
        return game

    def join(
        self,
        identity: Identity,
        name: str,
        *,
        code: str | None = None,
        game_id: str | None = None,
        source: str = "",
        settings: dict[str, Any] | None = None,
    ) -> Game:
        """Join by friend code, by the id of a listed open game, or - with
        neither - the oldest compatible open game ("quick join").

        ``source`` is the joiner's rate-limit key; one source may take part
        in at most ``max_matches_per_address`` matches at once.
        """
        now = self._clock()
        busy = self._matches_cap(source)
        if busy == "network":
            self._cap_notice.hit("matches", self._config.block48_cap, now)
            raise ApiError(
                429, "too_many_matches",
                "your network already takes part in too many matches; try again later",
            )
        if busy:
            raise ApiError(
                429, "too_many_matches",
                "this address already takes part in too many matches",
            )
        if code is not None:
            game = self._alive(self._codes.get(code), now)
            if game is None:
                if self._retired_codes.get(code, 0.0) > now:
                    raise ApiError(410, "code_expired", "this code is no longer valid")
                raise ApiError(404, "code_not_found", "no game has this code")
        elif game_id is not None:
            game = self._alive(self._games.get(game_id), now)
            # Friend games can only be joined with their code.
            if game is None or game.mode != "open":
                raise ApiError(404, "game_not_found", "no open game has this id")
        else:
            waiting = self.list_open(identity)
            if not waiting:
                raise ApiError(404, "no_open_game", "no compatible open game is waiting")
            game = waiting[0]

        if game.matched:
            raise ApiError(409, "game_full", "this game already has two players")
        differing = identity.differing(game.identity)
        if differing:
            # Name the fields, never the other player's values or address.
            raise ApiError(
                409, "identity_mismatch",
                f"your {differing[0]} differs from the host's",
                field=differing[0], fields=differing,
            )
        if self._matches >= self._config.max_matches:
            raise ApiError(503, "service_full", "the relay is at capacity; try later")
        busy = self._host_busy(game)
        if busy == "network":
            self._cap_notice.hit("matches", self._config.block48_cap, now)
        if busy:
            raise ApiError(
                429, "too_many_matches",
                f"the host's {busy} already takes part in too many matches",
            )

        game.join_name = name
        game.join_settings = settings
        game.joiner = source
        game.joined_at = now
        game.last_activity = now
        self._matches += 1
        for match_source in self._match_sources(game):
            self._matches_by_source[match_source] += 1
        for block in self._match_blocks(game):
            self._matches_by_block[block] += 1
        log.info("game %s matched", game.game_id[:8])
        return game

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------
    def add_note(self, game: Game, role: str, note: str) -> int:
        """Leave a note for the other player; returns its sequence number (from 1).

        Notes exist only between two matched players and only for the life of
        the game; the count per side is capped so a game cannot grow without bound.
        """
        if not game.matched:
            raise ApiError(409, "not_matched", "this game has no second player yet")
        notes = game.notes[role]
        if len(notes) >= MAX_NOTES_PER_SIDE:
            raise ApiError(409, "notes_full", "this side has left its maximum number of notes")
        notes.append(note)
        game.last_activity = self._clock()
        return len(notes)

    def waiting_friend_game(self, game_id: str, code: str) -> Game | None:
        """Return the live friend game with this code while it is waiting for its guest."""
        game = self.get(game_id)
        if (game is not None and not game.matched and game.code is not None
                and hmac.compare_digest(game.code, code)):
            return game
        return None

    def report_result(
        self, game: Game, role: str, report: ResultReport, side: str | None = None
    ) -> None:
        """Store one side's report.  ``side`` is the side it played; without it
        the host is taken as home and the joiner as away."""
        if not game.matched:
            raise ApiError(409, "not_matched", "this game never had two players")
        if role in game.results:
            raise ApiError(409, "already_reported", "this side has already reported")
        now = self._clock()
        if game.identity.title in GUARDED_RESULT_TITLES:
            expected = "home" if role == ROLE_HOST else "away"
            if side is not None and side != expected:
                raise ApiError(400, "invalid_result_side", "the result side must match the PvP role")
            # Give a fresh report a say until a final verdict has been issued.
            if game.final_settlement is not None:
                raise ApiError(409, "result_closed", "the PvP result is already final")
        game.results[role] = report
        game.result_sides[role] = side or ("home" if role == ROLE_HOST else "away")
        if game.first_result_at is None:
            game.first_result_at = now
        game.last_activity = now

    @staticmethod
    def result_summary(game: Game) -> dict[str, Any]:
        """How many sides reported and whether they agree - nothing more."""
        agreed: bool | None = None
        if len(game.results) == 2:
            agreed = game.results[ROLE_HOST] == game.results[ROLE_JOIN]
        return {"reports": len(game.results), "agreed": agreed}

    def settlement(self, game: Game) -> dict[str, Any]:
        """The match's settlement from the reports so far (settlement.py)."""
        if game.final_settlement is not None:
            return game.final_settlement
        result = settle([
            SidedReport(report, game.result_sides[role]) for role, report in game.results.items()
        ])
        if game.identity.title not in GUARDED_RESULT_TITLES:
            return result
        status = result["status"]
        final = status in ("agreed", "disputed")
        if status == "single":
            assert game.first_result_at is not None
            now = self._clock()
            if result["decided_by"] in LEFT_ON_REASONS:
                peer = game.sides[other_role(next(iter(game.results)))]
                quiet_since = max(game.first_result_at, peer.last_heartbeat, peer.last_relay_data)
                if now - quiet_since < ACCUSATION_INACTIVITY_WAIT:
                    # Even older clients must see a pending result until the
                    # service can corroborate it. Expiry then yields no winner.
                    return {"status": "pending", "winner": None, "decided_by": None, "final": False}
                result["peer_inactive"] = True
                final = True
            else:
                final = now - game.first_result_at >= SINGLE_REPORT_WAIT
        result["final"] = final
        if final:
            game.final_settlement = result
        return result
