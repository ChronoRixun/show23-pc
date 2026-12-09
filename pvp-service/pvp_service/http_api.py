# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""The pairing API: a deliberately small HTTP/1.1 + JSON server.

Only what the API needs is implemented: one request per connection, a
``Content-Length`` body, JSON in and JSON out.  Everything else is refused
with a clear status.  Each connection is bounded in size and time, so a slow
or oversized request cannot hold resources for long.

Connections are admitted against the global and per-address caps as soon
as they are accepted - before any TLS handshake - and stay counted until
their transport is gone.  A refused connection is aborted at once.

No response ever contains a player's network address, and nothing a client
sends is copied into the log.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import re
import ssl
from collections import Counter
from collections.abc import Callable
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs

from .config import Config
from .errors import ApiError
from .protocol import PROTOCOL_VERSION
from .ratelimit import KeyedRateLimiter, address_key
from .presence import KNOCKS_PER_TARGET_PER_MIN, MAX_DISMISS, STATUSES, Presence, PresenceBoard, block_key
from .registry import REMOVED_DELETED, Game, Registry
from .relay import Relay
from .tokens import ROLE_HOST, ROLE_JOIN, ROLE_PRESENCE, TokenSigner, other_role
from .validation import (
    DD_SQUAD_MAX_BYTES,
    DD_SQUAD_TITLES,
    IDENTITY_FIELDS,
    Identity,
    check_fields,
    parse_after,
    parse_code,
    parse_game_id,
    parse_identity,
    parse_json_object,
    parse_mode,
    parse_name,
    parse_test,
    parse_note,
    parse_presence_name,
    parse_result,
    parse_result_side,
    parse_settings,
    parse_squad,
    parse_tag_key,
)

log = logging.getLogger(__name__)

#: Largest request head (request line, headers and the blank line), in bytes.
MAX_HEADER_BYTES = 8192
#: Time allowed to receive one complete request, in seconds.
READ_TIMEOUT = 10.0
#: Time allowed for a TLS handshake, in seconds.
HANDSHAKE_TIMEOUT = READ_TIMEOUT
#: Time allowed to send the response, in seconds.
WRITE_TIMEOUT = 10.0
#: Time allowed for an orderly close (TLS close included) before an abort.
CLOSE_TIMEOUT = 2.0
# After refusing a request that was not read in full, at most this much of
# the rest is swallowed, for at most this long, before the connection closes.
_LINGER_BYTES = 65536
_LINGER_SECONDS = 1.0

# Headers the server acts on; a request may carry each at most once.
_SINGLE_HEADERS = frozenset({
    "content-length", "transfer-encoding", "authorization", "host", "origin",
    "content-type",
})

# RFC 9110 / 9112 syntax, on raw bytes.
_TCHAR = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]"
_PCHAR = rb"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@]|%[0-9A-Fa-f]{2})"
_REQUEST_LINE = re.compile(
    rb"(" + _TCHAR + rb"+) "
    rb"(/(?:" + _PCHAR + rb"|/)*)(?:\?((?:" + _PCHAR + rb"|[/?])*))? "
    rb"HTTP/1\.([01])"
)
_FIELD_NAME = re.compile(_TCHAR + rb"+")
_FIELD_VALUE = re.compile(rb"[\x09\x20-\x7e\x80-\xff]*")
_HOST = re.compile(
    rb"(?:\[[0-9A-Fa-f:.]+\]|(?:[A-Za-z0-9\-._~!$&'()*+,;=]|%[0-9A-Fa-f]{2})*)(?::[0-9]*)?"
)

_GAME_ROUTE = re.compile(r"/v1/games/([0-9a-f]{32})(?:/(heartbeat|result|notes|squad(?:/ready)?))?")
_PRESENCE_ROUTE = re.compile(r"/v1/presence/([0-9a-f]{32})(?:/(heartbeat|knock))?")


class Request:
    """One parsed HTTP request."""

    __slots__ = ("method", "path", "query", "headers", "body", "peer")

    def __init__(
        self, method: str, path: str, query: str, headers: dict[str, str], body: bytes,
        peer: str,
    ) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.headers = headers
        self.body = body
        self.peer = peer


Response = tuple[int, dict[str, Any], dict[str, str]]


def _bad_request(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


class AdmissionProtocol(asyncio.Protocol):
    """Pause the accepted TCP socket before constructing any HTTP stream."""

    def __init__(self, api: HttpApi) -> None:
        self.api = api

    def connection_made(self, transport: asyncio.Transport) -> None:
        transport.pause_reading()
        self.api.accept(transport)


class HttpApi:
    """Admits connections, parses requests and routes them to the registry."""

    def __init__(
        self,
        config: Config,
        registry: Registry,
        relay: Relay,
        signer: TokenSigner,
        clock: Callable[[], float],
    ) -> None:
        self._config = config
        self._registry = registry
        self._relay = relay
        self._signer = signer
        self._clock = clock
        self._presence = PresenceBoard(config, clock)
        self._origins = config.origins
        #: Invite codes required to create or join a game, or ``None`` when
        #: the option is off.  The service fills it from
        #: ``PVP_INVITE_CODES_FILE`` and refreshes it on request.
        self.invite_codes: frozenset[bytes] | None = None
        self._limit_all = KeyedRateLimiter(config.rate_requests_per_min)
        self._limit_create = KeyedRateLimiter(config.rate_create_per_min)
        self._limit_join = KeyedRateLimiter(config.rate_join_per_min)
        #: Knocks per (source address, recipient): a new key or presence does not reset it.
        self._limit_knock = KeyedRateLimiter(KNOCKS_PER_TARGET_PER_MIN)
        self._open = 0
        self._per_source: Counter[str] = Counter()
        self._transports: set[asyncio.BaseTransport] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._drained = asyncio.Event()
        self._drained.set()
        #: TLS context for the connections, or ``None`` for plain HTTP.
        self.tls: ssl.SSLContext | None = None
        #: The relay port launchers are told to use; set once it is bound.
        self.relay_port = config.relay_public_port or config.relay_port
        #: Event counters, for tests and operators.  Counts only.
        self.stats: Counter[str] = Counter()

    @property
    def open_connections(self) -> int:
        """Connections admitted whose transport is not yet gone."""
        return self._open

    def prune(self, now: float) -> None:
        """Drop expired presences and rate-limit entries."""
        self._presence.sweep(now)
        for limiter in (self._limit_all, self._limit_create, self._limit_join, self._limit_knock):
            limiter.prune(now)

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------
    def accept(self, tcp: asyncio.Transport) -> None:
        peername = tcp.get_extra_info("peername")
        peer = str(peername[0]) if peername else "unknown"
        source = address_key(peer)
        if (self._closing or self._open >= self._config.max_connections
                or self._per_source[source] >= self._config.max_connections_per_address):
            self.stats["connections_refused"] += 1
            tcp.abort()
            return
        wait = self._limit_all.check(source, self._clock())
        if self.tls is not None and wait > 0:
            self.stats["connections_refused"] += 1
            tcp.abort()
            return

        self._open += 1
        self._per_source[source] += 1
        self._transports.add(tcp)
        self._drained.clear()
        sock = tcp.get_extra_info("socket")
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._handle(tcp, peer, source, wait))
        self._tasks.add(task)

        def finished(task: asyncio.Task) -> None:
            # This callback also runs if cancellation precedes the first
            # instruction of the handler or interrupts orderly TLS teardown.
            tcp.abort()
            self._tasks.discard(task)
            self._release_when_closed(tcp, sock, source)
            if not task.cancelled() and (error := task.exception()) is not None:
                log.error("%s while serving a connection", type(error).__name__)

        task.add_done_callback(finished)

    def _release_when_closed(self, tcp: asyncio.Transport, sock: Any, source: str) -> None:
        # asyncio schedules physical close after abort. Keep the slot until
        # the original socket confirms closure, independently of the handler.
        if sock.fileno() != -1:
            asyncio.get_running_loop().call_later(0.005, self._release_when_closed,
                                                  tcp, sock, source)
            return
        self._transports.remove(tcp)
        self._per_source[source] -= 1
        if not self._per_source[source]:
            del self._per_source[source]
        self._open -= 1
        if not self._open:
            self._drained.set()

    async def _handle(self, tcp: asyncio.Transport, peer: str, source: str, wait: float) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=MAX_HEADER_BYTES)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport = tcp
        writer = None
        try:
            if self.tls is not None:
                # The raw admission protocol never feeds the HTTP reader.
                transport = await loop.start_tls(
                    tcp, protocol, self.tls, server_side=True,
                    ssl_handshake_timeout=HANDSHAKE_TIMEOUT,
                )
                if transport is None:
                    return
            else:
                tcp.set_protocol(protocol)
            protocol.connection_made(transport)
            writer = asyncio.StreamWriter(transport, protocol, reader, loop)
            if self.tls is None:
                tcp.resume_reading()
            await self._serve(reader, writer, peer, source, wait)
            writer.close()
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await writer.wait_closed()
        except (ConnectionError, TimeoutError, OSError):
            self.stats["connections_failed"] += 1
        finally:
            if writer is not None:
                writer.close()

    def begin_shutdown(self) -> None:
        self._closing = True

    async def shutdown(self, budget: float) -> None:
        """Abort sockets and wait for physical close, including cancelled tasks."""
        self.begin_shutdown()
        for tcp in tuple(self._transports):
            tcp.abort()
        for task in tuple(self._tasks):
            task.cancel()
        try:
            async with asyncio.timeout(budget):
                await self._drained.wait()
        except TimeoutError:
            log.warning("API sockets still closing at shutdown")

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peer: str,
        source: str, wait: float,
    ) -> None:
        request: Request | None = None
        try:
            if wait > 0:
                raise self._rate_limited(wait)
            request = await asyncio.wait_for(self._read_request(reader, peer), READ_TIMEOUT)
            if request is None or self._closing:
                return
            response = self._dispatch(request, source)
        except ApiError as error:
            response = error.status, error.body(), error.headers
        except TimeoutError:
            error = ApiError(408, "request_timeout", "the request took too long to arrive")
            response = error.status, error.body(), {}
        except (ConnectionError, OSError):
            raise
        except Exception as exc:  # a bug: report it without leaking details
            # The type only: a message or traceback could quote the request.
            log.error("unhandled %s while serving a request", type(exc).__name__)
            error = ApiError(500, "internal_error", "internal error")
            response = error.status, error.body(), {}
        await asyncio.wait_for(self._respond(writer, *response), WRITE_TIMEOUT)
        if request is None:
            # The request was refused before all of it was read.
            await self._linger(reader, writer)

    async def _read_request(self, reader: asyncio.StreamReader, peer: str) -> Request | None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            raise ApiError(431, "headers_too_large", "the request headers are too large") from None
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                return None  # connected and left without sending anything
            raise _bad_request("incomplete request") from None
        if len(head) > MAX_HEADER_BYTES:
            # The reader's limit does not count the final blank line.
            raise ApiError(431, "headers_too_large", "the request headers are too large")
        method, path, query, version, headers = self._parse_head(head[:-4])

        if version == 1 and "host" not in headers:
            raise _bad_request("HTTP/1.1 requires a Host header")
        if "transfer-encoding" in headers:
            if "content-length" in headers:
                raise _bad_request("Content-Length and Transfer-Encoding together")
            raise ApiError(501, "not_implemented", "send a Content-Length body instead")
        raw_length = headers.get("content-length", "0")
        if not (raw_length.isascii() and raw_length.isdigit()) or len(raw_length) > 12:
            raise _bad_request("malformed Content-Length")
        length = int(raw_length)
        max_body = self._config.max_body_bytes
        if path.endswith("/squad") and _GAME_ROUTE.fullmatch(path):
            max_body = min(max_body, DD_SQUAD_MAX_BYTES)
        if length > max_body:
            raise ApiError(
                413, "body_too_large",
                f"the body may be at most {max_body} bytes",
            )
        try:
            body = await reader.readexactly(length) if length else b""
        except asyncio.IncompleteReadError:
            raise _bad_request("the body is shorter than Content-Length") from None
        return Request(method, path, query, headers, body, peer)

    @staticmethod
    def _parse_head(head: bytes) -> tuple[str, str, str, int, dict[str, str]]:
        """Parse the request line and the header fields, strictly.

        Accepts ``HTTP/1.0`` and ``HTTP/1.1`` with an origin-form target
        only.  Error messages never repeat what the client sent.
        """
        lines = head.split(b"\r\n")
        line = _REQUEST_LINE.fullmatch(lines[0])
        if line is None:
            raise _bad_request("malformed request line")
        method, path, query, minor = line.groups()

        headers: dict[str, str] = {}
        for field in lines[1:]:
            name, separator, value = field.partition(b":")
            if not separator or _FIELD_NAME.fullmatch(name) is None:
                raise _bad_request("malformed header")
            value = value.strip(b" \t")
            if _FIELD_VALUE.fullmatch(value) is None:
                raise _bad_request("malformed header value")
            key = name.decode("ascii").lower()
            if key in headers and key in _SINGLE_HEADERS:
                # Two values for one of these would be ambiguous.
                raise _bad_request("a header that may appear once is repeated")
            headers[key] = value.decode("latin-1")
        host = headers.get("host")
        if host is not None and _HOST.fullmatch(host.encode("latin-1")) is None:
            raise _bad_request("malformed Host header")
        if host and host.startswith("["):
            try:
                ipaddress.IPv6Address(host[1:host.index("]")])
            except ValueError:
                raise _bad_request("malformed Host header") from None
        return (
            method.decode("ascii"), path.decode("ascii"), (query or b"").decode("ascii"),
            int(minor), headers,
        )

    @staticmethod
    async def _linger(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Close gently after answering a request that was not read in full.

        Closing a socket that still has unread input makes the system reset
        the connection, and a reset can destroy the answer before the client
        has read it.  So: signal the end of the answer, then swallow a
        bounded amount of whatever the client is still sending.
        """
        try:
            if writer.can_write_eof():
                writer.write_eof()
            remaining = _LINGER_BYTES
            async with asyncio.timeout(_LINGER_SECONDS):
                while remaining > 0:
                    chunk = await reader.read(4096)
                    if not chunk:
                        return
                    remaining -= len(chunk)
        except (TimeoutError, ConnectionError, OSError):
            pass

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, payload: dict[str, Any],
        headers: dict[str, str],
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        lines = [
            f"HTTP/1.1 {status} {HTTPStatus(status).phrase}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        lines.extend(f"{name}: {value}" for name, value in headers.items())
        writer.write("\r\n".join(lines).encode("latin-1") + b"\r\n\r\n" + body)
        await writer.drain()

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------
    def _dispatch(self, request: Request, source: str) -> Response:
        now = self._clock()
        origin = request.headers.get("origin")
        if origin is not None and origin not in self._origins:
            # Browsers send Origin on cross-site requests; the API is meant
            # for launchers, not for web pages.
            raise ApiError(403, "origin_not_allowed", "requests from web pages are not accepted")

        path = request.path
        if path == "/v1/health":
            self._allow(request, "GET")
            self._no_body(request)
            return 200, self._health(), {}
        if path == "/v1/stats":
            self._allow(request, "GET")
            self._no_body(request)
            return 200, self._stats(), {}
        if path == "/v1/games":
            self._allow(request, "GET", "POST")
            if request.method == "GET":
                self._no_body(request)
                return 200, self._list(request.query), {}
            body = self._json_body(request)
            self._rate_limit(self._limit_create, source, now)
            return 201, self._create(parse_json_object(body), source), {}
        if path == "/v1/games/join":
            self._allow(request, "POST")
            body = self._json_body(request)
            self._rate_limit(self._limit_join, source, now)
            return 200, self._join(parse_json_object(body), source), {}
        if path == "/v1/presence" or _PRESENCE_ROUTE.fullmatch(path) is not None:
            return self._presence_route(request, source, now)
        match = _GAME_ROUTE.fullmatch(path)
        if match is None:
            raise ApiError(404, "not_found", "no such resource")
        game_id, action = match.groups()
        if action == "notes":
            return 200, self._notes(request, game_id), {}
        if action is None:
            self._allow(request, "DELETE")
            self._no_body(request)
            game, _role = self._authenticate(request, game_id)
            self._registry.remove(game, REMOVED_DELETED)
            return 200, {"deleted": True}, {}
        if action in ("squad", "squad/ready"):
            return 200, self._squad(request, game_id, ready=action.endswith("/ready")), {}
        if action == "heartbeat":
            self._allow(request, "POST")
            self._no_body(request)
            game, role = self._authenticate(request, game_id)
            self._registry.heartbeat(game, role)
            return 200, self._status(game, role, now), {}
        self._allow(request, "GET", "POST")
        if request.method == "GET":
            self._no_body(request)
            game, _role = self._authenticate(request, game_id)
        else:
            body = self._json_body(request)
            game, role = self._authenticate(request, game_id)
            fields = parse_json_object(body)
            self._registry.report_result(game, role, parse_result(fields), parse_result_side(fields))
        return 200, {
            "result": self._registry.result_summary(game),
            "settlement": self._registry.settlement(game),
        }, {}

    @staticmethod
    def _allow(request: Request, *methods: str) -> None:
        if request.method not in methods:
            raise ApiError(
                405, "method_not_allowed", "method not allowed here",
                headers={"Allow": ", ".join(methods)},
            )

    @staticmethod
    def _no_body(request: Request) -> None:
        if request.body:
            raise ApiError(400, "invalid_request", "this request takes no body")

    @staticmethod
    def _json_body(request: Request) -> bytes:
        """The body of a request that must carry JSON."""
        media_type = request.headers.get("content-type", "").partition(";")[0]
        if media_type.strip(" \t").lower() != "application/json":
            raise ApiError(
                415, "unsupported_media_type", "send the body as application/json"
            )
        return request.body

    @staticmethod
    def _rate_limited(wait: float, message: str = "too many requests from this address") -> ApiError:
        seconds = max(1, int(wait + 0.999))
        return ApiError(
            429, "rate_limited", message,
            headers={"Retry-After": str(seconds)}, retry_after=seconds,
        )

    def _rate_limit(self, limiter: KeyedRateLimiter, source: str, now: float, message: str | None = None) -> None:
        wait = limiter.check(source, now)
        if wait > 0:
            raise self._rate_limited(wait, *(() if message is None else (message,)))

    def _authenticate(self, request: Request, game_id: str) -> tuple[Game, str]:
        """Return the game and the caller's role, or refuse.

        The order matters: a caller without a genuine token for *this* game
        learns nothing about whether the game exists.
        """
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip(" \t")
        if scheme.lower() != "bearer" or not token:
            raise ApiError(
                401, "token_required", "send the token as 'Authorization: Bearer <token>'",
                headers={"WWW-Authenticate": "Bearer"},
            )
        verified = self._signer.verify(token)
        if verified is None:
            raise ApiError(
                401, "token_invalid", "the token is not valid",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token_game, role = verified
        if role == ROLE_PRESENCE:
            raise ApiError(403, "token_wrong_game", "the token belongs to another game")
        if not hmac.compare_digest(token_game, game_id):
            raise ApiError(403, "token_wrong_game", "the token belongs to another game")
        game = self._registry.get(game_id)
        if game is None:
            raise ApiError(404, "game_not_found", "this game no longer exists")
        return game, role

    def _notes(self, request: Request, game_id: str) -> dict[str, Any]:
        """POST leaves a note for the other player; GET reads the other player's notes."""
        self._allow(request, "GET", "POST")
        if request.method == "POST":
            body = self._json_body(request)
            game, role = self._authenticate(request, game_id)
            return {"seq": self._registry.add_note(game, role, parse_note(parse_json_object(body)))}
        self._no_body(request)
        game, role = self._authenticate(request, game_id)
        after = parse_after(request.query)
        notes = game.notes[other_role(role)]
        return {
            "notes": [{"seq": index, "note": note}
                      for index, note in enumerate(notes[after:], after + 1)],
            "last": len(notes),
        }

    def _presence_token(self, request: Request, presence_id: str) -> Presence:
        """The presence a request speaks for, or a refusal (same order as _authenticate)."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        verified = self._signer.verify(token.strip(" \t")) if scheme.lower() == "bearer" else None
        if verified is None:
            raise ApiError(
                401, "token_invalid", "send a valid token as 'Authorization: Bearer <token>'",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token_id, role = verified
        if role != ROLE_PRESENCE or not hmac.compare_digest(token_id, presence_id):
            raise ApiError(403, "token_wrong_presence", "the token belongs to something else")
        presence = self._presence.get(presence_id)
        if presence is None:
            raise ApiError(404, "presence_not_found", "this player is no longer listed")
        return presence

    def _presence_route(self, request: Request, source: str, now: float) -> Response:
        if request.path == "/v1/presence":
            self._allow(request, "GET", "POST")
            if request.method == "GET":
                self._no_body(request)
                # statuses=1 (optional): also list busy players, each row with its status. Without it
                # the answer is what it always was: busy players are not listed, no status field.
                identity, flags = self._query_identity_flags(request.query, ("statuses",))
                statuses = flags.get("statuses") is not None
                return 200, {"players": [
                    {"presence_id": p.presence_id, "name": p.name, "tag": p.tag, "mark": p.mark,
                     "age": int(now - p.created_at), **({"status": p.status} if statuses else {})}
                    for p in self._presence.listed(identity, busy=statuses)
                ]}, {}
            body = parse_json_object(self._json_body(request))
            self._rate_limit(self._limit_create, source, now)
            optional = ("name", "tag_key") + (("invite",) if self.invite_codes is not None else ())
            check_fields(body, IDENTITY_FIELDS, optional)
            self._check_invite(body)
            tag = parse_tag_key(body.get("tag_key"))
            presence = self._presence.create(parse_identity(body), parse_presence_name(body.get("name")),
                                             tag, source, self._signer.presence_mark(tag))
            return 201, {
                "presence_id": presence.presence_id,
                "tag": presence.tag,
                "mark": presence.mark,
                # Tells a client that this service keeps presence statuses (heartbeat "status").
                "status": presence.status,
                "token": self._signer.issue(presence.presence_id, ROLE_PRESENCE),
                "expires_in": int(self._config.idle_timeout),
                "heartbeat_interval": self._config.heartbeat_interval,
            }, {}
        presence_id, action = _PRESENCE_ROUTE.fullmatch(request.path).groups()
        if action == "knock":
            # The caller proves its presence and its authority over the waiting game.
            self._allow(request, "POST")
            body = parse_json_object(self._json_body(request))
            check_fields(body, ("from", "game_id", "code", "host_token"), ())
            sender = self._presence_token(request, parse_game_id(body["from"]))
            self._rate_limit(self._limit_join, source, now)
            game_id, code = parse_game_id(body["game_id"]), parse_code(body["code"])
            host_token = body["host_token"]
            proof = self._signer.verify(host_token) if isinstance(host_token, str) else None
            if proof is None or proof[1] != ROLE_HOST or not hmac.compare_digest(proof[0], game_id):
                raise ApiError(403, "host_token_required", "send this game's host token")
            target = self._presence.get(presence_id)
            if target is None:
                raise ApiError(404, "presence_not_found", "this player is no longer listed")
            # Keyed by the source's block (an IPv6 /48), so the answer names the network (v7 review F2).
            self._rate_limit(self._limit_knock, f"{block_key(source)}>{presence_id}", now,
                             "too many invitations to this player from your network; try again shortly")
            game = self._registry.waiting_friend_game(game_id, code)
            if game is None:
                raise ApiError(409, "game_not_waiting", "the invitation's game is not waiting for a guest")
            if game.identity != sender.identity or game.identity != target.identity:
                raise ApiError(409, "identity_mismatch", "the game and both players must be compatible")
            self._presence.knock(target, sender, game_id, code, source,
                                 self._signer.knock_block(target.presence_id, block_key(source)))
            return 200, {"delivered": True}, {}
        presence = self._presence_token(request, presence_id)
        if action is None:
            self._no_body(request)
            self._allow(request, "DELETE")
            self._presence.remove(presence)
            return 200, {"deleted": True}, {}
        self._allow(request, "POST")
        if request.body:
            # Optional {"dismiss": [game ids]}: knocks the recipient declines leave its slots.
            # Optional {"status": "available" | "in_game"}: whether its player is free (unchanged
            # when absent). Both are checked before either takes effect.
            body = parse_json_object(self._json_body(request))
            check_fields(body, (), ("dismiss", "status"))
            dismiss = body.get("dismiss", [])
            if not isinstance(dismiss, list) or len(dismiss) > MAX_DISMISS:
                raise ApiError(400, "invalid_dismiss", f"dismiss must list up to {MAX_DISMISS} game ids",
                               field="dismiss")
            dismiss = [parse_game_id(game_id) for game_id in dismiss]
            status = body.get("status")
            if "status" in body and (not isinstance(status, str) or status not in STATUSES):
                raise ApiError(400, "invalid_status", "status must be " + " or ".join(STATUSES), field="status")
            self._presence.dismiss(presence, dismiss, self._friend_game_source)
            if status is not None:
                self._presence.set_status(presence, status)
        return 200, {
            "expires_in": int(self._config.idle_timeout),
            "knocks": self._presence.touch(presence, self._registry.waiting_friend_game),
        }, {}

    def _friend_game_source(self, game_id: str) -> str | None:
        """The source that created a live friend game (a dismissed knock's sender), or None."""
        game = self._registry.get(game_id)
        return game.owner if game is not None and game.code is not None else None

    def _squad(self, request: Request, game_id: str, *, ready: bool) -> dict[str, Any]:
        methods = ("POST",) if ready else ("GET", "POST")
        self._allow(request, *methods)
        if ready or request.method == "GET":
            self._no_body(request)
        game, role = self._authenticate(request, game_id)
        if game.identity.title not in DD_SQUAD_TITLES:
            raise ApiError(409, "squad_mode", "squad exchange requires a supported DD PvP mode")
        if not game.matched:
            raise ApiError(409, "not_matched", "this game never had two players")
        if ready:
            if len(game.squads) != 2:
                raise ApiError(409, "squads_incomplete", "both sides must upload first")
            game.squad_ready.add(role)
            return {"peer_ready": other_role(role) in game.squad_ready}
        if request.method == "GET":
            return {"peer_squad": game.squads.get(other_role(role))}
        squad = parse_squad(parse_json_object(self._json_body(request)))
        if role in game.squads and game.squads[role] != squad:
            raise ApiError(409, "squad_already_uploaded", "this side already froze a squad")
        game.squads.setdefault(role, squad)
        return {"stored": True}

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------
    def _relay_info(self) -> dict[str, Any]:
        """Where and how the tunnel reaches the relay."""
        return {
            # null means "the host you reached this API on".
            "host": self._config.relay_public_host or None,
            "port": self.relay_port,
            "protocol": PROTOCOL_VERSION,
            "max_payload": self._config.max_payload,
            "keepalive_interval": self._config.keepalive_interval,
            "idle_timeout": self._config.idle_timeout,
        }

    def _health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "waiting_games": self._registry.waiting_count,
            "matches": self._registry.match_count,
            "listed_players": len(self._presence),
            "relay_bound_sides": self._relay.bound_sides,
        }

    def _stats(self) -> dict[str, Any]:
        """Counts per game and per mode, for a public status board. A pairing title is
        "<game>" or "<game>.<mode>" (for example CUSA35521.online_rated); a title without a
        mode counts under "default". Games created with "test": true are left out. Counts only:
        no names, codes, addresses or game ids."""
        games: dict[str, dict[str, Any]] = {}

        def bucket(title: str) -> tuple[dict[str, int], dict[str, int]]:
            game, _, mode = title.partition(".")
            entry = games.setdefault(game, {"waiting": 0, "in_match": 0, "listed": 0, "modes": {}})
            counts = entry["modes"].setdefault(mode or "default", {"waiting": 0, "in_match": 0, "listed": 0})
            return entry, counts

        counted, hidden = self._registry.stats_counts()
        for title, matched in counted:
            for target in bucket(title):
                target["in_match" if matched else "waiting"] += 1
        for title in self._presence.titles():
            for target in bucket(title):
                target["listed"] += 1
        ordered = {}
        for game in sorted(games):
            entry = games[game]
            entry["modes"] = {mode: entry["modes"][mode] for mode in sorted(entry["modes"])}
            ordered[game] = entry
        return {"status": "ok", "games": ordered, "test_games_hidden": hidden}

    def _create(self, body: dict[str, Any], source: str) -> dict[str, Any]:
        optional = ("settings", "name", "test") + (("invite",) if self.invite_codes is not None else ())
        check_fields(body, IDENTITY_FIELDS + ("mode",), optional)
        self._check_invite(body)
        game = self._registry.create(
            identity=parse_identity(body),
            mode=parse_mode(body["mode"]),
            settings=parse_settings(body.get("settings"), self._config.max_settings_bytes),
            name=parse_name(body.get("name")),
            owner=source,
            test=parse_test(body.get("test", False)),
        )
        return {
            "game_id": game.game_id,
            "mode": game.mode,
            "code": game.code,
            "host_token": self._signer.issue(game.game_id, ROLE_HOST),
            "relay_credential": self._signer.relay_credential(game.game_id, ROLE_HOST),
            "relay": self._relay_info(),
            "expires_in": int(self._config.unjoined_ttl),
            "heartbeat_interval": self._config.heartbeat_interval,
        }

    def _join(self, body: dict[str, Any], source: str) -> dict[str, Any]:
        optional = ("code", "quick", "game_id", "name", "settings")
        if self.invite_codes is not None:
            optional = optional + ("invite",)
        check_fields(body, IDENTITY_FIELDS, optional)
        self._check_invite(body)
        selectors = [key for key in ("code", "quick", "game_id") if key in body]
        if len(selectors) != 1:
            raise ApiError(
                400, "invalid_request", "send exactly one of code, quick or game_id"
            )
        identity = parse_identity(body)
        name = parse_name(body.get("name"))
        # The joiner's own settings are optional and reach the host only (heartbeat
        # peer_settings); the same limits as the host's settings apply.
        settings = (parse_settings(body["settings"], self._config.max_settings_bytes)
                    if "settings" in body else None)
        if "code" in body:
            game = self._registry.join(
                identity, name, code=parse_code(body["code"]), source=source, settings=settings
            )
        elif "game_id" in body:
            game = self._registry.join(
                identity, name, game_id=parse_game_id(body["game_id"]), source=source,
                settings=settings,
            )
        else:
            if body["quick"] is not True:
                raise ApiError(400, "invalid_field", "quick: must be true", field="quick")
            game = self._registry.join(identity, name, source=source, settings=settings)
        return {
            "game_id": game.game_id,
            "join_token": self._signer.issue(game.game_id, ROLE_JOIN),
            "relay_credential": self._signer.relay_credential(game.game_id, ROLE_JOIN),
            "settings": game.settings,
            "host_name": game.host_name,
            "relay": self._relay_info(),
            "expires_in": int(self._config.match_ttl),
            "rendezvous_timeout": self._config.rendezvous_timeout,
            "heartbeat_interval": self._config.heartbeat_interval,
        }

    def _check_invite(self, body: dict[str, Any]) -> None:
        """Refuse a request whose invite code is missing or wrong.

        Does nothing when the pilot does not require invite codes.  A missing
        field is refused the same way as a wrong one, so the answer never
        shows whether a code was supplied.
        """
        codes = self.invite_codes
        if codes is None:
            return
        invite = body.get("invite")
        if not isinstance(invite, str) or not self._invite_matches(codes, invite):
            raise ApiError(403, "invite_required", "a valid invite code is required")

    @staticmethod
    def _invite_matches(codes: frozenset[bytes], invite: str) -> bool:
        """Whether ``invite`` equals one code, compared in constant time.

        Every code is compared, so the answer does not reveal which one, if
        any, matched.  The codes themselves are never logged.
        """
        candidate = invite.encode("utf-8")
        matched = False
        for code in codes:
            matched |= hmac.compare_digest(candidate, code)
        return matched

    def _list(self, query: str) -> dict[str, Any]:
        now = self._clock()
        games = self._registry.list_open(self._query_identity(query))
        return {
            "games": [
                {
                    "game_id": game.game_id,
                    "name": game.host_name,
                    "settings": game.settings,
                    "age": int(now - game.created_at),
                }
                for game in games
            ]
        }

    @staticmethod
    def _query_identity(query: str) -> Identity:
        return HttpApi._query_identity_flags(query, ())[0]

    @staticmethod
    def _query_identity_flags(query: str, flags: tuple[str, ...]) -> tuple[Identity, dict[str, str]]:
        """The identity in a query string, and the optional on-switches ``flags`` it names (each
        given at most once, with the value 1)."""
        try:
            parsed = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                              max_num_fields=2 * (len(IDENTITY_FIELDS) + len(flags)))
        except ValueError:
            parsed = {}
            if query:
                raise ApiError(400, "invalid_request", "malformed query string") from None
        fields: dict[str, Any] = {}
        switches: dict[str, str] = {}
        for name, values in parsed.items():
            if name not in IDENTITY_FIELDS and name not in flags:
                raise ApiError(400, "unknown_field", f"{name} is not accepted here", field=name)
            if len(values) != 1:
                raise ApiError(400, "invalid_field", f"{name}: given more than once", field=name)
            if name in flags:
                if values[0] != "1":
                    raise ApiError(400, "invalid_field", f"{name} must be 1", field=name)
                switches[name] = values[0]
            else:
                fields[name] = values[0]
        return parse_identity(fields), switches

    def _status(self, game: Game, role: str, now: float) -> dict[str, Any]:
        """The heartbeat answer: what the caller's launcher needs to know."""
        peer_role = other_role(role)
        peer_name = game.join_name if peer_role == ROLE_JOIN else game.host_name
        return {
            "state": game.state,
            "role": role,
            "peer_joined": game.matched,
            "peer_name": peer_name if game.matched else None,
            # The host sees the joiner's own settings (null when it sent none); the
            # joiner already got the host's settings in its join answer.
            "peer_settings": game.join_settings if role == ROLE_HOST and game.matched else None,
            # How many notes the other player has left (GET .../notes?after=N reads them).
            "peer_notes": len(game.notes[peer_role]),
            # Whether each tunnel is verified at the relay right now.
            "relay_registered": self._registry.registered(game, role, now),
            "peer_relay_registered": self._registry.registered(game, peer_role, now),
            "rendezvous_done": game.rendezvous_done,
            "rendezvous_expires_in": (
                max(0.0, game.joined_at + self._config.rendezvous_timeout - now)
                if game.joined_at is not None and not game.rendezvous_done else None
            ),
            "expires_in": int(self._registry.expires_in(game, now)),
            "result": self._registry.result_summary(game),
            "settlement": self._registry.settlement(game),
        }
