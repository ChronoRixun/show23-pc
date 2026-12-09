# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""A minimal blocking client for the pairing API.

It is what a launcher would do, reduced to the essentials: one request per
connection, JSON in, ``(status, body)`` out.  Nothing is raised for HTTP
error statuses - the caller looks at the status and at ``error.code``.
"""

from __future__ import annotations

import http.client
import json
import ssl
from typing import Any
from urllib.parse import urlencode

Identity = dict[str, str]
Reply = tuple[int, dict[str, Any]]


class ApiClient:
    """Calls the pairing API of one service."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        tls: ssl.SSLContext | None = None,
        timeout: float = 5.0,
        source: str | None = None,
    ) -> None:
        """Pass a verifying SSL context for HTTPS and a local address as ``source``."""
        self._host = host
        self._port = port
        self._tls = tls
        self._timeout = timeout
        self._source = (source, 0) if source else None

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> Reply:
        """Send one request and return ``(status, decoded JSON body)``."""
        if self._tls is not None:
            if self._tls.verify_mode != ssl.CERT_REQUIRED or not self._tls.check_hostname:
                raise ValueError("HTTPS requires certificate and hostname verification")
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout, context=self._tls,
                source_address=self._source,
            )
        else:
            connection = http.client.HTTPConnection(
                self._host, self._port, timeout=self._timeout, source_address=self._source
            )
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw else {})
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # One method per endpoint
    # ------------------------------------------------------------------
    def create_game(
        self,
        identity: Identity,
        mode: str,
        settings: dict[str, Any] | None = None,
        name: str | None = None,
        test: bool = False,
    ) -> Reply:
        body: dict[str, Any] = {**identity, "mode": mode}
        if settings is not None:
            body["settings"] = settings
        if name is not None:
            body["name"] = name
        if test:
            body["test"] = True
        return self.request("POST", "/v1/games", body)

    def join_game(
        self,
        identity: Identity,
        *,
        code: str | None = None,
        game_id: str | None = None,
        quick: bool = False,
        name: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> Reply:
        body: dict[str, Any] = dict(identity)
        if code is not None:
            body["code"] = code
        if game_id is not None:
            body["game_id"] = game_id
        if quick:
            body["quick"] = True
        if name is not None:
            body["name"] = name
        if settings is not None:
            body["settings"] = settings
        return self.request("POST", "/v1/games/join", body)

    def list_games(self, identity: Identity) -> Reply:
        return self.request("GET", "/v1/games?" + urlencode(identity))

    def heartbeat(self, game_id: str, token: str) -> Reply:
        return self.request("POST", f"/v1/games/{game_id}/heartbeat", token=token)

    def delete_game(self, game_id: str, token: str) -> Reply:
        return self.request("DELETE", f"/v1/games/{game_id}", token=token)

    def report_result(
        self,
        game_id: str,
        token: str,
        home_score: int,
        away_score: int,
        innings: int,
        reason: str,
        side: str | None = None,
    ) -> Reply:
        body: dict[str, Any] = {
            "home_score": home_score,
            "away_score": away_score,
            "innings": innings,
            "reason": reason,
        }
        if side is not None:
            body["side"] = side
        return self.request("POST", f"/v1/games/{game_id}/result", body, token)

    def leave_note(self, game_id: str, token: str, note: str) -> Reply:
        return self.request("POST", f"/v1/games/{game_id}/notes", {"note": note}, token)

    def read_notes(self, game_id: str, token: str, after: int = 0) -> Reply:
        return self.request("GET", f"/v1/games/{game_id}/notes?after={after}", token=token)

    def create_presence(self, identity: Identity, name: str | None = None, tag_key: str | None = None) -> Reply:
        body: dict[str, Any] = dict(identity)
        if name is not None:
            body["name"] = name
        if tag_key is not None:
            body["tag_key"] = tag_key
        return self.request("POST", "/v1/presence", body)

    def list_presence(self, identity: Identity, statuses: bool = False) -> Reply:
        """The listed players; with ``statuses`` busy players too, each row with its status."""
        query = {**identity, **({"statuses": "1"} if statuses else {})}
        return self.request("GET", "/v1/presence?" + urlencode(query))

    def presence_heartbeat(self, presence_id: str, token: str, dismiss: list[str] | None = None,
                           status: str | None = None) -> Reply:
        """Keep a presence listed; ``dismiss`` declines knocks by game id; ``status`` says whether
        the player is ``available`` or ``in_game``."""
        body: dict[str, Any] = {}
        if dismiss:
            body["dismiss"] = dismiss
        if status is not None:
            body["status"] = status
        return self.request("POST", f"/v1/presence/{presence_id}/heartbeat", body or None, token=token)

    def delete_presence(self, presence_id: str, token: str) -> Reply:
        return self.request("DELETE", f"/v1/presence/{presence_id}", token=token)

    def knock(self, target_id: str, own_id: str, own_token: str, game_id: str, code: str, host_token: str) -> Reply:
        body = {"from": own_id, "game_id": game_id, "code": code, "host_token": host_token}
        return self.request("POST", f"/v1/presence/{target_id}/knock", body, own_token)

    def health(self) -> Reply:
        return self.request("GET", "/v1/health")

    def stats(self) -> Reply:
        return self.request("GET", "/v1/stats")
