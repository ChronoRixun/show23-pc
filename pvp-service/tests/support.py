# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Shared fixtures for the test suite."""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import pathlib
import sys
import tempfile
import unittest

# Allow "python -m unittest discover -s tests" from the service folder as
# well as running a single test file directly.
_ROOT = str(pathlib.Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from pvp_service.api_client import ApiClient  # noqa: E402
from pvp_service.background import BackgroundService  # noqa: E402
from pvp_service.config import Config  # noqa: E402
from pvp_service.relay_client import RelayClient  # noqa: E402

# Test services run without PVP_SECRET_FILE on purpose: keep its start-up warning out of the
# test output (test_tokens_and_config checks the warning itself).
logging.getLogger("pvp_service.config").addHandler(logging.NullHandler())

LOOPBACK = "127.0.0.1"

#: How long to wait for a datagram that must NOT arrive, in seconds.
QUIET = 0.15

IDENTITY = {
    "title": "CUSA00000",
    "version": "1.23",
    "build": "runtime-2026.11",
    "data_hash": "0123456789abcdef0123456789abcdef",
}


class FakeClock:
    """A clock that only moves when a test says so."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def loop_factory():
    """Honour PVP_TEST_EVENT_LOOP=selector, to exercise the selector event
    loop (the one POSIX systems use) on Windows too."""
    if os.environ.get("PVP_TEST_EVENT_LOOP", "").lower() == "selector":
        return asyncio.SelectorEventLoop
    return None


def temp_path(add_cleanup, suffix: str) -> pathlib.Path:
    """Reserve an individual fixture file and remove it when the test finishes."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        path = pathlib.Path(handle.name)
    add_cleanup(path.unlink, missing_ok=True)
    return path


def make_config(**overrides: object) -> Config:
    """A loopback configuration with free ports and limits out of the way."""
    values: dict[str, object] = dict(
        bind_address=LOOPBACK,
        http_port=0,
        relay_port=0,
        sweep_interval=0.02,
        max_games_per_address=1000,
        rate_create_per_min=100_000,
        rate_join_per_min=100_000,
        rate_requests_per_min=100_000,
    )
    values.update(overrides)
    return Config(**values)  # type: ignore[arg-type]


class ServiceTestCase(unittest.TestCase):
    """Starts a private service on loopback for every test.

    Subclasses set ``CONFIG`` to override settings.  The service runs on a
    hand-driven clock: ``self.clock.advance(seconds)`` followed by
    ``self.sweep()`` makes time pass instantly.
    """

    CONFIG: dict[str, object] = {}

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.running = BackgroundService(
            make_config(**self.CONFIG), clock=self.clock, loop_factory=loop_factory()
        )
        self.running.start()
        self.addCleanup(self.running.stop)
        self.api = ApiClient(LOOPBACK, self.running.http_port)

    # ------------------------------------------------------------------
    def sweep(self) -> None:
        self.running.call(self.running.service.sweep)

    def stats(self) -> collections.Counter[str]:
        """A copy of the relay's event counters (missing ones read as 0)."""
        return self.running.call(
            lambda: collections.Counter(self.running.service.relay.stats)
        )

    def health(self) -> dict[str, object]:
        status, body = self.api.health()
        self.assertEqual(status, 200)
        return body

    def identity(self, **changes: str) -> dict[str, str]:
        return {**IDENTITY, **changes}

    def create(self, mode: str = "friend", **kwargs: object) -> dict:
        status, body = self.api.create_game(self.identity(), mode, **kwargs)
        self.assertEqual(status, 201, body)
        return body

    def join(self, **kwargs: object) -> dict:
        status, body = self.api.join_game(self.identity(), **kwargs)
        self.assertEqual(status, 200, body)
        return body

    def pair(self) -> tuple[dict, dict]:
        """Create a friend game and join it; return both API answers."""
        created = self.create()
        return created, self.join(code=created["code"])

    def assertError(self, reply: tuple[int, dict], status: int, code: str) -> dict:
        """Check an error reply and return its error object."""
        self.assertEqual(reply[0], status, reply[1])
        self.assertEqual(reply[1]["error"]["code"], code, reply[1])
        return reply[1]["error"]

    def tunnel(self, credential: str | None = None, **options: object) -> RelayClient:
        """A relay client that is closed when the test ends."""
        client = RelayClient(LOOPBACK, self.running.relay_port, **options)
        self.addCleanup(client.close)
        if credential is not None:
            client.hello(credential)
        return client

    def connected_pair(self) -> tuple[RelayClient, RelayClient, dict, dict]:
        """Two tunnels registered for the two sides of a fresh match."""
        created, joined = self.pair()
        host = self.tunnel(created["relay_credential"])
        guest = self.tunnel(joined["relay_credential"])
        self.assertTrue(host.wait_for_peer(2.0))
        self.assertTrue(guest.wait_for_peer(2.0))
        return host, guest, created, joined
