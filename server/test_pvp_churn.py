"""Squad poll cadence, connection count and TLS session reuse."""

import datetime
import hashlib
import socket
import ssl
import tempfile
import threading
import unittest

from pathlib import Path

import olserver as ol
import pvp_match as pm
from test_pvp_slow_link import GAME, MATCHED, PEER, READY, STORED, TIMEOUT, PairingFixture, config


class ExchangePolling(PairingFixture, unittest.IsolatedAsyncioTestCase):
    async def test_answered_and_unanswered_peer_polls_use_different_intervals(self):
        absent = (200, {'peer_squad': None})
        not_ready = (200, {'peer_ready': False})
        matcher = self.matcher({
            'put_squad': [STORED],
            'peer_squad': [absent, TIMEOUT, (503, {}), absent, PEER],
            'ready_squad': [TIMEOUT, not_ready, READY],
            'heartbeat': [MATCHED],
        })
        await matcher.exchange_dd_squads(GAME, 'join', {'mode': 'dd_casual'})
        self.assertIsNotNone(matcher.dd_match)
        self.assertEqual(self.calls.count('put_squad'), 1)
        self.assertEqual(self.pauses, [2.0, 4.0, 4.0, 2.0, 4.0, 2.0])


class ConnectionLog(PairingFixture, unittest.IsolatedAsyncioTestCase):
    async def test_only_minutes_with_connection_attempts_are_logged(self):
        matcher = pm.Matcher(config(), None, self.lines.append)
        matcher.client.links.count()
        matcher.client.links.count()
        matcher.client.links.count(resumed=True)
        matcher.log_connections()
        self.assertEqual(self.lines, [])
        self.now += 60
        matcher.log_connections()
        self.now += 120
        matcher.log_connections()
        self.assertEqual(self.lines, ['pairing service: 2 new connections in the last minute'])


class TlsService:
    """A loopback HTTPS server answering {} with Connection: close, ending each connection with a
    close_notify (as the pairing service's asyncio server does). Records whether each connection
    resumed a session."""

    def __init__(self, folder):
        ca_key, key = ol.rsa_key(), ol.rsa_key()
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        start = now - datetime.timedelta(days=1)
        issuer = ol.certificate_name('test authority')
        ca = ol.certificate(issuer, issuer, ca_key, ca_key, start, ol.certificate_expiry(now, 1), ca=True)
        cert = ol.certificate(ol.certificate_name('pairing.test'), issuer, key, ca_key, start,
                              ol.certificate_expiry(now, 1), ca=False)
        self.ca = str(Path(folder) / 'ca.pem')
        Path(self.ca).write_bytes(ol.pem(b'CERTIFICATE', ca))
        (Path(folder) / 'server.pem').write_bytes(ol.pem(b'CERTIFICATE', cert))
        (Path(folder) / 'server.key').write_bytes(ol.pem(b'RSA PRIVATE KEY', key.private_der()))
        self.pin = hashlib.sha256(cert).hexdigest()
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(Path(folder) / 'server.pem'), str(Path(folder) / 'server.key'))
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.port = self.listener.getsockname()[1]
        self.reused = []
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.answer, args=(raw,), daemon=True).start()

    def answer(self, raw):
        try:
            raw.settimeout(10)
            with self.context.wrap_socket(raw, server_side=True) as tls:
                request = b''
                while b'\r\n\r\n' not in request:
                    chunk = tls.recv(4096)
                    if not chunk:
                        return
                    request += chunk
                self.reused.append(tls.session_reused)
                tls.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n'
                            b'Content-Length: 2\r\n\r\n{}')
                try:
                    tls.unwrap()
                except OSError:
                    pass
        except OSError:
            pass

    def close(self):
        self.listener.close()


class NoCertificateOnResume(ssl.SSLSocket):
    """A TLS socket whose resumed sessions show no peer certificate."""

    def getpeercert(self, binary_form=False):
        return None if self.session_reused else super().getpeercert(binary_form)


class SessionReuse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.service = TlsService(cls.folder.name)

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        cls.folder.cleanup()

    def setUp(self):
        self.service.reused.clear()

    def client(self, **context):
        return pm.PairingClient('127.0.0.1', self.service.port, tls=pm.tls_context(**context))

    def resumed(self, client):
        with client.links.lock:
            return client.links.resumed

    def test_later_connections_resume_and_each_still_checks_the_pin(self):
        for context in ({'pin': self.service.pin}, {'ca': self.service.ca, 'pin': self.service.pin}):
            with self.subTest(context=sorted(context)):
                self.service.reused.clear()
                client = self.client(**context)
                for _ in range(3):
                    self.assertEqual(client.health(), (200, {}))
                self.assertEqual(self.service.reused, [False, True, True])
                self.assertEqual(self.resumed(client), 2)
                # A changed pin is refused on a resumed connection too: the pin runs on every connection.
                client.tls.pvp_pin = 'f' * 64
                with self.assertRaisesRegex(ssl.SSLError, 'does not match OLSERVER_PVP_TLS_PIN'):
                    client.health()
                self.assertEqual(self.service.reused[-1:], [True])

    def test_a_wrong_pin_is_refused_on_the_first_connection(self):
        client = self.client(pin='0' * 64)
        with self.assertRaisesRegex(ssl.SSLError, 'does not match OLSERVER_PVP_TLS_PIN'):
            client.health()
        with self.assertRaisesRegex(ssl.SSLError, 'does not match OLSERVER_PVP_TLS_PIN'):
            client.health()                         # nothing from a refused connection is reused

    def test_a_resumed_session_without_a_certificate_ends_the_call_and_reuse(self):
        client = self.client(pin=self.service.pin)
        client.tls.sslsocket_class = NoCertificateOnResume
        self.assertEqual(client.health(), (200, {}))
        with self.assertRaisesRegex(ssl.SSLError, 'shows no certificate to pin'):
            client.health()
        self.assertEqual(client.health(), (200, {}))             # a full handshake again
        self.assertEqual(client.health(), (200, {}))
        # The resumed connection ended before its request (the service never saw it); the later ones
        # made full handshakes.
        self.assertEqual(self.service.reused, [False, False, False])
        self.assertEqual(self.resumed(client), 1)
        self.assertFalse(client.links.reuse)

    def test_a_shortened_copy_shares_the_session_and_calls_from_threads_take_each_once(self):
        client = self.client(pin=self.service.pin)
        client.health()
        self.assertEqual(client.shortened(4.0).health(), (200, {}))
        self.assertEqual(self.service.reused, [False, True])
        offered, real_take = [], client.links.take_session

        def take(context):
            session = real_take(context)
            if session is not None:
                offered.append(session)
            return session
        client.links.take_session = take
        results, errors = [], []

        def worker():
            try:
                for _ in range(3):
                    results.append(client.health())
            except BaseException as error:      # reported below
                errors.append(error)
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(results, [(200, {})] * 18)
        self.assertTrue(offered)
        self.assertEqual(len({session.id for session in offered}), len(offered))    # each offered once

    def test_plain_http_keeps_no_session(self):
        client = pm.PairingClient('127.0.0.1', 1)
        self.assertIsNone(client.tls)
        self.assertIsNone(client.links.take_session(None))
