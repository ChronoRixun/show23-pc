# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""The pairing API over HTTPS, with a throw-away self-signed certificate.

The standard library cannot create certificates, so these tests need the
``openssl`` command and are skipped where that is not installed.
"""

from __future__ import annotations

import asyncio
import http.client
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
import unittest
from contextlib import suppress
from unittest import mock

from support import IDENTITY, LOOPBACK, loop_factory, make_config, temp_path

from pvp_service import http_api
from pvp_service.api_client import ApiClient
from pvp_service.background import BackgroundService
from pvp_service.config import ConfigError
from pvp_service.relay_client import RelayClient, RelayClosed
from pvp_service.service import PairingService

OPENSSL = shutil.which("openssl")
SOURCE_B = "127.0.0.2"
SOURCE_C = "127.0.0.3"


def assert_rejected_start(test, config, error: str) -> None:
    async def check():
        service = PairingService(config)
        loop = asyncio.get_running_loop()
        with mock.patch.object(service.relay, "start") as udp, mock.patch.object(loop, "create_server") as tcp:
            with test.assertRaisesRegex(ConfigError, error):
                await service.start()
            udp.assert_not_called()
            tcp.assert_not_called()

    asyncio.run(check())


class TransportPolicyTests(unittest.TestCase):
    def test_non_loopback_binds_require_tls_before_either_listener(self) -> None:
        for address in ("0.0.0.0", "192.0.2.1", "::", "2001:db8::1", "::ffff:192.0.2.1", "example.invalid"):
            with self.subTest(address=address):
                assert_rejected_start(self, make_config(bind_address=address), "tls_cert and tls_key are required")

    def test_plain_http_pairing_on_loopback(self) -> None:
        with BackgroundService(make_config()) as running:
            api = ApiClient(LOOPBACK, running.http_port)
            status, created = api.create_game(IDENTITY, "friend")
            self.assertEqual(status, 201)
            self.assertEqual(api.join_game(IDENTITY, code=created["code"])[0], 200)

    def test_plain_http_on_ipv6_loopback(self) -> None:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        with BackgroundService(make_config(bind_address="::1")) as running:
            self.assertEqual(ApiClient("::1", running.http_port).health()[0], 200)

    def test_https_client_rejects_contexts_without_both_verification_checks(self) -> None:
        context = ssl.create_default_context()
        api = ApiClient(LOOPBACK, 0, tls=context)
        with mock.patch.object(http.client, "HTTPSConnection") as connection:
            context.check_hostname = False
            with self.assertRaisesRegex(ValueError, "certificate and hostname verification"):
                api.health()
            context.verify_mode = ssl.CERT_NONE
            with self.assertRaisesRegex(ValueError, "certificate and hostname verification"):
                api.health()
            connection.assert_not_called()


@unittest.skipUnless(OPENSSL, "the openssl command is not available")
class CertificateTestCase(unittest.TestCase):
    """Creates one self-signed certificate for all tests of a class."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cert = str(temp_path(cls.addClassCleanup, ".pem"))
        cls.key = str(temp_path(cls.addClassCleanup, ".pem"))
        settings = str(temp_path(cls.addClassCleanup, ".cnf"))
        with open(settings, "w", encoding="ascii") as handle:
            handle.write("\n".join([
                "[req]",
                "distinguished_name = dn",
                "x509_extensions = ext",
                "prompt = no",
                "[dn]",
                "CN = pairing-test",
                "[ext]",
                f"subjectAltName = IP:{LOOPBACK}",
                "",
            ]))
        try:
            subprocess.run(
                [
                    OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", cls.key, "-out", cls.cert, "-days", "2",
                    "-config", settings,
                ],
                check=True, capture_output=True, timeout=30,
                env={**os.environ, "OPENSSL_CONF": settings},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise unittest.SkipTest(f"openssl could not create a certificate: {exc}")

    def start(self, **overrides: object) -> BackgroundService:
        running = BackgroundService(make_config(tls_cert=self.cert, tls_key=self.key, **overrides),
                                    loop_factory=loop_factory())
        running.start()
        self.addCleanup(running.stop)
        return running

    def https(self, running: BackgroundService, source: str = LOOPBACK) -> ApiClient:
        trusting = ssl.create_default_context(cafile=self.cert)
        return ApiClient(LOOPBACK, running.http_port, tls=trusting, source=source, timeout=3)

    def stall(self, running: BackgroundService, source: str = LOOPBACK) -> socket.socket:
        """A TCP connection that never starts its TLS handshake."""
        sock = socket.create_connection(
            (LOOPBACK, running.http_port), timeout=5, source_address=(source, 0)
        )
        self.addCleanup(sock.close)
        return sock

    @staticmethod
    def open_connections(running: BackgroundService) -> int:
        return running.call(lambda: running.service.api.open_connections)

    def wait_for_open(self, running: BackgroundService, count: int, within: float = 3) -> None:
        deadline = time.monotonic() + within
        while self.open_connections(running) != count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.open_connections(running), count)


class TlsTests(CertificateTestCase):
    def test_api_is_served_over_https_when_a_certificate_is_configured(self) -> None:
        running = self.start()
        api = self.https(running)
        status, created = api.create_game(IDENTITY, "friend")
        self.assertEqual(status, 201)
        status, joined = api.join_game(IDENTITY, code=created["code"])
        self.assertEqual(status, 200)
        self.assertEqual(api.health()[1]["matches"], 1)

        # A client that does not trust the certificate refuses to talk,
        # and plain HTTP gets no answer from the HTTPS port.
        with self.assertRaises(ssl.SSLError):
            ApiClient(LOOPBACK, running.http_port, tls=ssl.create_default_context()).health()
        with self.assertRaises(Exception):
            ApiClient(LOOPBACK, running.http_port, timeout=2).health()
        # The service is still healthy afterwards.
        self.assertEqual(api.health()[0], 200)

    def test_immediate_plaintext_never_reaches_http_reader(self) -> None:
        running = self.start()
        api = running.service.api
        with mock.patch.object(api, "_read_request", wraps=api._read_request) as read:
            with self.stall(running) as raw:
                raw.sendall(b"GET /v1/health HTTP/1.1\r\nHost: t\r\n\r\n")
                try:
                    reply = raw.recv(4096)
                except ConnectionError:
                    reply = b""
                self.assertNotIn(b"HTTP/", reply)
            self.wait_for_open(running, 0)
            read.assert_not_called()
            self.assertEqual(self.https(running).health()[0], 200)
            self.assertEqual(read.await_count, 1)

    def test_early_tls_loss_can_dispose_without_a_writer(self) -> None:
        running = self.start()
        api = running.service.api
        with mock.patch.object(running._loop, "start_tls", new_callable=mock.AsyncMock,
                               return_value=None) as upgrade:
            with self.stall(running) as raw:
                try:
                    self.assertEqual(raw.recv(1), b"")
                except ConnectionError:
                    pass
            self.wait_for_open(running, 0)
            upgrade.assert_awaited_once()
            self.assertEqual(running.call(lambda: (len(api._tasks), len(api._transports))), (0, 0))

    def test_non_loopback_binds_require_a_secret_file_before_either_listener(self) -> None:
        """v8 review N4: like TLS, a reachable service refuses to start on a per-run random secret
        (every token, relay key and presence mark would change at each restart)."""
        for address in ("0.0.0.0", "192.0.2.1", "::"):
            with self.subTest(address=address):
                config = make_config(bind_address=address, tls_cert=self.cert, tls_key=self.key)
                with self.assertLogs("pvp_service.config", "WARNING"):
                    assert_rejected_start(self, config, "PVP_SECRET_FILE")
        secret = temp_path(self.addCleanup, ".key")
        secret.write_bytes(b"s" * 40)
        config = make_config(bind_address="0.0.0.0", tls_cert=self.cert, tls_key=self.key,
                             secret_file=str(secret))

        async def starts():
            service = PairingService(config)
            loop = asyncio.get_running_loop()
            with mock.patch.object(service.relay, "start", return_value=0) as udp,                     mock.patch.object(loop, "create_server", side_effect=OSError("no LAN socket in tests")):
                with self.assertRaisesRegex(OSError, "no LAN socket"):
                    await service.start()       # past both checks: it tried to listen
                udp.assert_called_once()
        asyncio.run(starts())

    def test_unreadable_certificate_stops_the_start(self) -> None:
        for cert, key in ((self.cert + ".missing", self.key), (self.cert, self.cert)):
            with self.subTest(cert=cert, key=key):
                config = make_config(bind_address="0.0.0.0", tls_cert=cert, tls_key=key)
                assert_rejected_start(self, config, "cannot load the TLS certificate or key")

    def test_wildcard_policy_serves_credentials_only_over_verified_https(self) -> None:
        async def check():
            service = PairingService(make_config(
                bind_address="0.0.0.0", tls_cert=self.cert, tls_key=self.key
            ), secret=b"s" * 32)
            loop = asyncio.get_running_loop()
            relay_start = service.relay.start
            create_server = loop.create_server

            # Exercise wildcard policy without opening test sockets on the LAN.
            async def udp_on_loopback(host, port):
                self.assertEqual(host, "0.0.0.0")
                return await relay_start(LOOPBACK, port)

            async def tcp_on_loopback(factory, *, host, port):
                self.assertEqual(host, "0.0.0.0")
                return await create_server(factory, host=LOOPBACK, port=port)

            try:
                with mock.patch.object(service.relay, "start", udp_on_loopback), mock.patch.object(
                    loop, "create_server", tcp_on_loopback
                ):
                    await service.start()
                await asyncio.to_thread(check_pairing, service.http_port)
            finally:
                await service.stop()

        def check_pairing(port):
            plaintext = ApiClient(LOOPBACK, port, timeout=2)
            with self.assertRaises(ConnectionError):
                plaintext.create_game(IDENTITY, "friend")

            untrusted = ApiClient(LOOPBACK, port, tls=ssl.create_default_context())
            with self.assertRaises(ssl.SSLCertVerificationError):
                untrusted.create_game(IDENTITY, "friend")

            trusted = ApiClient(LOOPBACK, port, tls=ssl.create_default_context(cafile=self.cert))
            self.assertEqual(trusted.health()[1]["waiting_games"], 0)
            status, created = trusted.create_game(IDENTITY, "friend")
            self.assertEqual(status, 201, created)
            with self.assertRaises(ConnectionError):
                plaintext.join_game(IDENTITY, code=created["code"])
            status, joined = trusted.join_game(IDENTITY, code=created["code"])
            self.assertEqual(status, 200, joined)
            self.assertIn("host_token", created)
            self.assertIn("join_token", joined)
            self.assertIn("relay_credential", created)
            self.assertIn("relay_credential", joined)

        with asyncio.Runner(loop_factory=loop_factory()) as runner:
            runner.run(check())

    def test_trusted_certificate_with_wrong_address_is_rejected(self) -> None:
        running = self.start(bind_address=SOURCE_B)
        api = ApiClient(SOURCE_B, running.http_port, tls=ssl.create_default_context(cafile=self.cert))
        with self.assertRaises(ssl.SSLCertVerificationError):
            api.create_game(IDENTITY, "friend")

    def test_tls_terminating_proxy_can_pair_through_loopback_http(self) -> None:
        async def copy(reader, writer):
            while chunk := await reader.read(4096):
                writer.write(chunk)
                await writer.drain()

        async def check():
            backend = PairingService(make_config(
                relay_public_host=LOOPBACK, relay_public_port=34501
            ))
            await backend.start()

            async def forward(reader, writer):
                response, upstream = await asyncio.open_connection(LOOPBACK, backend.http_port)
                request = asyncio.create_task(copy(reader, upstream))
                try:
                    await copy(response, writer)
                finally:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                    upstream.close()
                    writer.close()
                    await upstream.wait_closed()
                    with suppress(ConnectionResetError):
                        await writer.wait_closed()

            try:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.cert, self.key)
                proxy = await asyncio.start_server(forward, LOOPBACK, 0, ssl=context)
                async with proxy:
                    port = proxy.sockets[0].getsockname()[1]
                    await asyncio.to_thread(check_pairing, port)
            finally:
                await backend.stop()

        def check_pairing(port):
            api = ApiClient(LOOPBACK, port, tls=ssl.create_default_context(cafile=self.cert))
            status, created = api.create_game(IDENTITY, "friend")
            self.assertEqual(status, 201, created)
            status, joined = api.join_game(IDENTITY, code=created["code"])
            self.assertEqual(status, 200, joined)
            self.assertEqual(joined["relay"]["host"], LOOPBACK)
            self.assertEqual(joined["relay"]["port"], 34501)

        with asyncio.Runner(loop_factory=loop_factory()) as runner:
            runner.run(check())


class TlsAdmissionTests(CertificateTestCase):
    """The connection caps apply before the handshake and until teardown."""

    def test_caps_apply_to_connections_still_in_the_handshake(self) -> None:
        running = self.start(max_connections=4, max_connections_per_address=2)
        mine = [self.stall(running) for _ in range(2)]
        self.wait_for_open(running, 2)
        # This address is at its cap: a third connection is cut at once,
        # without a handshake.
        started = time.monotonic()
        with self.assertRaises(OSError):
            self.https(running).health()
        self.assertLess(time.monotonic() - started, 2)
        # Another address is served...
        self.assertEqual(self.https(running, SOURCE_B).health()[0], 200)
        self.wait_for_open(running, 2)
        # ...until the service as a whole is full.
        for _ in range(2):
            self.stall(running, SOURCE_B)
        self.wait_for_open(running, 4)
        with self.assertRaises(OSError):
            self.https(running, SOURCE_C).health()
        self.assertGreaterEqual(running.call(lambda: running.service.api.stats["connections_refused"]), 2)
        for sock in mine:
            sock.close()
        self.wait_for_open(running, 2)
        self.assertEqual(self.https(running).health()[0], 200)

    def test_a_stalled_handshake_is_cut_at_its_deadline(self) -> None:
        with mock.patch.object(http_api, "HANDSHAKE_TIMEOUT", 0.3):
            running = self.start()
            sock = self.stall(running)
            self.wait_for_open(running, 1, within=1)
            self.wait_for_open(running, 0, within=3)
        sock.settimeout(1)
        try:
            self.assertEqual(sock.recv(1), b"")
        except ConnectionError:
            pass  # an abort may arrive as a reset

    def test_exhausted_source_never_starts_tls(self) -> None:
        running = self.start(rate_requests_per_min=1)
        self.assertEqual(self.https(running).health()[0], 200)
        self.wait_for_open(running, 0)
        with mock.patch.object(running._loop, "start_tls", wraps=running._loop.start_tls) as start:
            with self.assertRaises(OSError):
                self.https(running).health()
            self.wait_for_open(running, 0)
            start.assert_not_called()
            self.assertEqual(self.https(running, SOURCE_B).health()[0], 200)
            self.assertEqual(start.await_count, 1)

    def test_cancel_during_orderly_close_releases_socket_and_slot(self) -> None:
        running = self.start()
        api = running.service.api
        closing = threading.Event()
        waiter_finished = threading.Event()

        async def stalled_close(writer):
            closing.set()
            try:
                await asyncio.Future()
            finally:
                waiter_finished.set()

        with mock.patch.object(asyncio.StreamWriter, "wait_closed", stalled_close):
            raw = self.stall(running)
            with ssl.create_default_context(cafile=self.cert).wrap_socket(
                raw, server_hostname=LOOPBACK
            ) as client:
                client.sendall(b"GET /v1/health HTTP/1.1\r\nHost: t\r\n\r\n")
                self.assertTrue(closing.wait(2))

                def cancel():
                    sock = next(iter(api._transports)).get_extra_info("socket")
                    next(iter(api._tasks)).cancel()
                    return sock

                sock = running.call(cancel)
                self.wait_for_open(running, 0, within=1)
                self.assertEqual(sock.fileno(), -1)
                self.assertTrue(waiter_finished.wait(1))
                self.assertEqual(running.call(lambda: (len(api._tasks), len(api._transports),
                                                       len(api._per_source))), (0, 0, 0))

    def test_slot_waits_for_observed_descriptor_close(self) -> None:
        running = self.start()
        api = running.service.api
        tcp = mock.Mock()
        descriptor = mock.Mock()
        descriptor.fileno.return_value = 7
        tcp.get_extra_info.side_effect = {"socket": descriptor, "peername": (LOOPBACK, 0)}.get
        with mock.patch.object(api, "_handle", new_callable=mock.AsyncMock):
            running.call(lambda: api.accept(tcp))
            try:
                # The handler finished and requested an abort. The synthetic
                # descriptor independently controls when the socket is gone.
                self.assertTrue(running.call(lambda: not api._tasks))
                tcp.abort.assert_called_once()
                self.assertEqual(self.open_connections(running), 1)
            finally:
                running.call(lambda: setattr(descriptor.fileno, "return_value", -1))
            self.wait_for_open(running, 0)

    def test_a_connection_counts_until_its_transport_is_gone(self) -> None:
        with mock.patch.object(http_api, "CLOSE_TIMEOUT", 0.6):
            running = self.start()
            context = ssl.create_default_context(cafile=self.cert)
            raw = socket.create_connection((LOOPBACK, running.http_port), timeout=5)
            self.addCleanup(raw.close)
            tls = context.wrap_socket(raw, server_hostname=LOOPBACK)
            self.addCleanup(tls.close)
            tls.sendall(b"GET /v1/health HTTP/1.1\r\nHost: t\r\n\r\n")
            answer = b""
            while not answer.endswith(b"}"):
                chunk = tls.recv(4096)
                self.assertTrue(chunk, "TLS connection ended before the complete response")
                answer += chunk
            self.assertTrue(answer.startswith(b"HTTP/1.1 200 "))
            # The client neither reads on nor closes, so the server's TLS
            # close cannot finish: the slot stays taken...
            time.sleep(0.2)
            self.assertEqual(self.open_connections(running), 1)
            server_socket = running.call(
                lambda: next(iter(running.service.api._transports)).get_extra_info("socket")
            )
            self.assertGreaterEqual(server_socket.fileno(), 0)
            # ...until the close deadline aborts the transport.
            self.wait_for_open(running, 0, within=3)
            self.assertEqual(server_socket.fileno(), -1)


class TlsShutdownTests(CertificateTestCase):
    def test_shutdown_tells_players_first_and_does_not_wait_for_stalled_clients(self) -> None:
        running = self.start()
        api = self.https(running)
        created = api.create_game(IDENTITY, "friend")[1]
        joined = api.join_game(IDENTITY, code=created["code"])[1]
        host = RelayClient(LOOPBACK, running.relay_port)
        self.addCleanup(host.close)
        host.hello(created["relay_credential"])
        guest = RelayClient(LOOPBACK, running.relay_port)
        self.addCleanup(guest.close)
        guest.hello(joined["relay_credential"])
        self.stall(running)                      # a handshake that never starts
        self.wait_for_open(running, 1)

        started = time.monotonic()
        drain_entered = threading.Event()
        gate = running.call(asyncio.Event)
        shutdown = running.service.api.shutdown

        async def gated_shutdown(budget):
            drain_entered.set()
            await gate.wait()
            await shutdown(budget)

        with mock.patch.object(running.service.api, "shutdown", gated_shutdown):
            running._loop.call_soon_threadsafe(running._stop.set)
            try:
                self.assertTrue(drain_entered.wait(2))
                for client in (host, guest):
                    with self.assertRaises(RelayClosed):
                        client.receive(1.0)
            finally:
                running._loop.call_soon_threadsafe(gate.set)
                running.stop()
        self.assertLess(time.monotonic() - started, http_api.HANDSHAKE_TIMEOUT / 2)


if __name__ == "__main__":
    unittest.main()
