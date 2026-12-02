# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Run a ``PairingService`` on a background thread.

Used by the tests and the demo, which talk to the service with ordinary
blocking sockets from the main thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any, TypeVar

from .config import Config
from .service import PairingService

T = TypeVar("T")


class BackgroundService:
    """Owns an event loop thread that runs one service.

    Usable as a context manager::

        with BackgroundService(Config(http_port=0, relay_port=0)) as running:
            print(running.http_port, running.relay_port)
    """

    def __init__(
        self,
        config: Config,
        *,
        loop_factory: Callable[[], asyncio.AbstractEventLoop] | None = None,
        **service_arguments: Any,
    ) -> None:
        self._config = config
        self._service_arguments = service_arguments
        self._loop_factory = loop_factory or asyncio.new_event_loop
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self.service: PairingService | None = None

    # ------------------------------------------------------------------
    def start(self) -> "BackgroundService":
        self._thread.start()
        self._ready.wait()
        if self._error is not None:
            raise self._error
        return self

    def stop(self) -> None:
        if self._loop is not None and self._stop is not None and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=10)

    def __enter__(self) -> "BackgroundService":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    @property
    def http_port(self) -> int:
        assert self.service is not None
        return self.service.http_port

    @property
    def relay_port(self) -> int:
        assert self.service is not None
        return self.service.relay_port

    def call(self, function: Callable[[], T]) -> T:
        """Run ``function`` on the service's thread and return its result.

        The service is single-threaded by design, so anything that touches
        its state from outside must go through here.
        """
        assert self._loop is not None

        async def runner() -> T:
            return function()

        return asyncio.run_coroutine_threadsafe(runner(), self._loop).result(timeout=10)

    # ------------------------------------------------------------------
    def _thread_main(self) -> None:
        loop = self._loop_factory()
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # reported to the starting thread
            self._error = exc
        finally:
            self._ready.set()
            loop.close()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        self.service = PairingService(self._config, **self._service_arguments)
        await self.service.start()
        self._ready.set()
        try:
            await self._stop.wait()
        finally:
            await self.service.stop()
