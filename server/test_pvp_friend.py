"""Synthetic studio clients and the pairing service on loopback."""

import asyncio
import json
from pathlib import Path
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as ol
import pvp_match as pm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pvp-service'))
from pvp_service.config import Config as ServiceConfig
from pvp_service.service import PairingService


FRIEND_MODE = 'dd_friend'
FRIEND_REQUEST = 'player.mlbts_get_friend_list'


class StudioClient:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.notifications = []
        self.request_id = 0

    async def send(self, name, body):
        self.writer.write(ol.chunk(ol.frame(name, body)))
        await self.writer.drain()

    async def receive(self, name):
        return await asyncio.wait_for(self._receive(name), 5)

    async def _receive(self, name):
        while True:
            _flags, data = await ol.read_chunk(self.reader)
            length, type_id = struct.unpack_from('<II', data)
            if length != len(data):
                raise AssertionError('expected one studio frame per chunk')
            if type_id == ol.IDS[name]:
                return data[8:]
            if type_id != ol.IDS['olPushNotificationMessage']:
                raise AssertionError(f'expected {name}, got {ol.NAMES.get(type_id, type_id)}')
            self.notifications.append(data[8:])

    async def request(self, name, params):
        self.request_id += 1
        await self.send('olServiceRequest', ol.Writer().u32(self.request_id).string(name).string(json.dumps(params)))
        reply = ol.Reader(await self.receive('olServiceResponse'))
        if (reply.u32(), reply.string()) != (self.request_id, name):
            raise AssertionError('unrelated studio response')
        return ET.fromstring(reply.string())

    async def close(self):
        self.writer.close()
        await self.writer.wait_closed()


class FriendPresence(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.pairing = PairingService(ServiceConfig(bind_address='127.0.0.1', http_port=0, relay_port=0,
                                                    max_games_per_address=8), secret=b'F' * 32)
        await self.pairing.start()
        self.addAsyncCleanup(self.pairing.stop)

    async def copy(self, player, *, enabled=True):
        root = self.root / player
        server_dir = root / 'server'
        server_dir.mkdir(parents=True)
        (root / 'emulator').mkdir()
        (root / 'emulator' / 'bb-probe.exe').write_bytes(b'synthetic engine')
        (server_dir / 'pin.txt').write_text('a' * 64, encoding='ascii')
        path = server_dir / 'pvp.json'
        path.write_text(json.dumps(dict(enabled=True, service_host='127.0.0.1',
                                        service_port=self.pairing.http_port, certificate_pin_file='pin.txt',
                                        **({'modes': [FRIEND_MODE]} if enabled else {}))), encoding='utf-8')
        code_files = [ol.__file__, pm.__file__]
        with patch.object(pm, 'runtime_data_hash', return_value='b' * 64):
            cfg = pm.Config.from_runtime(path, '127.0.0.1', b'', player, code_files, 10000,
                                         SimpleNamespace(work=root / 'work'))
        cfg.tls = None                        # the loopback fixture serves plain HTTP
        cfg.board, cfg.game_control = pm.FixtureBoard(), pm.GameControlBoard()
        cfg.friend_poll = cfg.friend_roster_poll = cfg.friend_heartbeat = 0.05
        server = ol.load_adjacent('olserver')
        server._pvp.update(module=pm, config=cfg)
        logs = []
        handlers = set()

        async def handle(reader, writer):
            handlers.add(asyncio.current_task())
            await server.handle(reader, writer, logs.append, {'ping': 0, 'reply': 'empty'})

        listener = await asyncio.start_server(handle, '127.0.0.1', 0)

        async def stop():
            listener.close()
            await listener.wait_closed()
            if handlers:
                await asyncio.wait_for(asyncio.gather(*handlers), 5)

        self.addAsyncCleanup(stop)
        client = StudioClient(*await asyncio.open_connection(*listener.sockets[0].getsockname()))
        self.addAsyncCleanup(client.close)
        return client, cfg, logs

    async def friends(self, client, names):
        async def read():
            while True:
                rows = (await client.request(FRIEND_REQUEST, {'include_friends': True})).findall(
                    './response/Friends/FriendEntry')
                if [row.get('Username') for row in rows] == names:
                    return rows
                await asyncio.sleep(0.05)

        return await asyncio.wait_for(read(), 5)

    async def test_default_modes_leave_friend_requests_empty(self):
        client, cfg, _ = await self.copy('Solo', enabled=False)
        self.assertNotIn(FRIEND_MODE, cfg.modes)
        self.assertIsNone(cfg.friend)
        await client.request('player.get_friend_list', {})
        self.assertIsNone((await client.request(FRIEND_REQUEST, {'include_friends': True})).find('./response/Friends'))

    async def test_sign_in_roster_pushes_busy_and_removal(self):
        home, cfg_home, _ = await self.copy('HomeCopy')
        self.assertIsNone((await home.request('player.get_friend_list', {})).find('./response/Friends'))
        await self.friends(home, [])
        away, cfg_away, _ = await self.copy('AwayCopy')
        self.assertIsNone((await away.request('player.get_friend_list', {})).find('./response/Friends'))
        pushed = ol.Reader(await home.receive('olPushNotificationMessage'))
        self.assertEqual((pushed.u32(), pushed.u32(), pushed.u32(), pushed.u8(), pushed.string()),
                         (1, 0, 0xffffffff, 0, ''))
        self.assertEqual(json.loads(pushed.string()), {'ClientInternalType': 1})
        self.assertEqual(pushed.string(), '')
        self.assertGreater(pushed.u32(), time.time())
        self.assertEqual(pushed.left(), 0)
        entry, = await self.friends(home, ['AwayCopy'])
        self.assertEqual(entry.get('AreFriends'), 'true')
        self.assertEqual(entry.get('Presence'), '1')
        self.assertEqual(int(entry.get('AcctId')), cfg_away.friend.account)
        platform = entry.find('./Platforms/PlatformInfo')
        self.assertEqual(platform.attrib, {'Platform': 'NSW', 'PlatformId': entry.get('AcctId'),
                                           'PlatformUsername': 'AwayCopy'})
        self.assertEqual((await home.request(FRIEND_REQUEST, {'include_blocked': True})).findall(
            './response/Friends/FriendEntry'), [])
        self.assertEqual(cfg_home.identity_for_mode(FRIEND_MODE)['title'], 'CUSA35521.dd_friend')

        cfg_away.friend.owner.task = asyncio.create_task(asyncio.sleep(60))
        await home.receive('olPushNotificationMessage')
        busy, = await self.friends(home, ['AwayCopy'])
        self.assertEqual(busy.get('DisplayString'), 'In a game')
        await away.close()
        await home.receive('olPushNotificationMessage')
        await self.friends(home, [])
