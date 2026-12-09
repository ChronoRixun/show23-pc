# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Wires the registry, the pairing API and the relay into one service."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import ssl
import time
from collections.abc import Callable

from .config import Config, ConfigError, load_invite_codes, load_secret
from .http_api import AdmissionProtocol, HttpApi
from .registry import Registry
from .relay import Relay
from .tokens import TokenSigner

log = logging.getLogger(__name__)

#: Seconds that stopping may spend on open API connections before it
#: abandons them.
SHUTDOWN_BUDGET = 2.0


class PairingService:
    """The whole service: one TCP listener, one UDP socket, one sweeper.

    ``clock`` supplies monotonic seconds.  Tests pass a clock they can move
    by hand, which makes every expiry and rate limit instant to exercise.
    """

    def __init__(
        self,
        config: Config,
        *,
        clock: Callable[[], float] = time.monotonic,
        secret: bytes | None = None,
    ) -> None:
        self._stopped = False
        self.config = config
        self._clock = clock
        #: A secret handed in by the caller (tests, embedding) counts as a configured one.
        self._secret_configured = secret is not None or bool(config.secret_file)
        signer = TokenSigner(secret if secret is not None else load_secret(config.secret_file))
        self.registry = Registry(config, clock)
        self.relay = Relay(config, self.registry, signer, clock)
        self.api = HttpApi(config, self.registry, self.relay, signer, clock)
        self.api.invite_codes = self._invite_codes()
        self.registry.on_removed = self.relay.on_game_removed
        self._server: asyncio.Server | None = None
        self._sweeper: asyncio.Task[None] | None = None
        #: Ports actually bound; they differ from the configuration only
        #: when that asked for port 0 ("any free port").
        self.http_port = 0
        self.relay_port = 0

    def _invite_codes(self) -> frozenset[bytes] | None:
        """Invite codes for the pilot, or ``None`` when the option is off.

        A configured file that cannot be read raises ``ConfigError`` naming
        the setting, so a broken file stops the start instead of quietly
        letting everyone in.
        """
        path = self.config.invite_codes_file
        if not path:
            return None
        return frozenset(code.encode("utf-8") for code in load_invite_codes(path))

    def reload_invite_codes(self) -> None:
        """Re-read the invite codes file; used when the process is told to.

        The codes in place are kept if the file cannot be read now, so a
        reload can never open the gate by accident.
        """
        try:
            codes = self._invite_codes()
        except ConfigError as exc:
            log.warning("invite codes were not reloaded: %s", exc)
            return
        self.api.invite_codes = codes
        log.info("invite codes reloaded (%d codes)", 0 if codes is None else len(codes))

    def _loopback_bind(self) -> bool:
        try:
            address = ipaddress.ip_address(self.config.bind_address)
        except ValueError:
            return False  # Require a numeric address to prove a bind is loopback.
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return address.is_loopback

    def _tls_context(self) -> ssl.SSLContext | None:
        if not self.config.tls_enabled:
            if self._loopback_bind():
                return None
            raise ConfigError("tls_cert and tls_key are required unless bind_address is a loopback IP")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(self.config.tls_cert, self.config.tls_key)
        except (OSError, ssl.SSLError) as exc:
            raise ConfigError(f"cannot load the TLS certificate or key: {exc}") from None
        return context

    async def start(self) -> None:
        """Bind both listeners and start the periodic sweep."""
        if self._stopped or self._server is not None:
            raise RuntimeError("a PairingService can be started only once")
        config = self.config
        context = self._tls_context()
        if not self._secret_configured and not self._loopback_bind():
            # v8 review N4: a random per-run secret changes every token, relay key, presence mark
            # and knock block id at each restart; a reachable service must keep one secret.
            raise ConfigError("secret_file (PVP_SECRET_FILE) is required unless bind_address is a loopback IP")
        self.relay_port = await self.relay.start(config.bind_address, config.relay_port)
        self.api.relay_port = config.relay_public_port or self.relay_port
        # The listener accepts plain TCP; the API admits each connection
        # against its caps and only then starts TLS on it, so a handshake
        # that never completes still counts against the caps.
        self.api.tls = context
        try:
            self._server = await asyncio.get_running_loop().create_server(
                lambda: AdmissionProtocol(self.api),
                host=config.bind_address,
                port=config.http_port,
            )
        except BaseException:
            await self.relay.stop()
            raise
        self.http_port = self._server.sockets[0].getsockname()[1]
        self._sweeper = asyncio.get_running_loop().create_task(self._sweep_forever())
        log.info(
            "pairing API on %s port %d (%s), relay on UDP port %d",
            config.bind_address, self.http_port,
            "HTTPS" if context else "plain HTTP", self.relay_port,
        )

    async def stop(self) -> None:
        """Stop accepting work, tell registered players, release the ports.

        Players hear CLOSED before anything waits on the network, and open
        API connections get at most ``SHUTDOWN_BUDGET`` seconds.
        """
        self._stopped = True
        self.api.begin_shutdown()
        if self._server is not None:
            self._server.close()
        self.registry.clear()
        if self._sweeper is not None:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except asyncio.CancelledError:
                pass
            self._sweeper = None
        await self.relay.stop()
        await self.api.shutdown(SHUTDOWN_BUDGET)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), SHUTDOWN_BUDGET)
            except TimeoutError:
                log.warning("API connections were still open at shutdown")
            self._server = None

    def sweep(self) -> None:
        """Run one round of expiry.  Normally called by the timer."""
        now = self._clock()
        # Games first: both sides of a removed game are told CLOSED while
        # their addresses are still known.
        self.registry.sweep(now)
        self.relay.sweep(now)
        self.api.prune(now)

    async def _sweep_forever(self) -> None:
        while True:
            await asyncio.sleep(self.config.sweep_interval)
            try:
                self.sweep()
            except Exception:  # keep sweeping whatever happens
                log.exception("sweep failed")
