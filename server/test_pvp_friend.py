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
CHAT_BASE = 0x75396bd4
STOCK_OPTIONS = {90: 1, 83: 9, 81: 2, 82: 2, 84: 1, 104: 0, 85: 1, 86: 1, 91: 0, 9: 2, 10: 0,
                 87: 0, 88: 0, 89: 1}


def challenge(account, peer, key, **options):
    """A synthetic class 1, game kind 9 challenge in the native wire layout."""
    values = {**STOCK_OPTIONS, **{int(option): value for option, value in options.items()}}
    tail = bytes(18) + struct.pack('<I', len(values))
    tail += b''.join(struct.pack('<II', value, option) for option, value in values.items())
    tail += bytes((25 - len(values)) * 8 + 4) + b'\x10' + bytes(16)
    return bytes(ol.Writer().string('GameName').u64(account).string('PS4').u8(1).u64(peer).u32(0)
                 .u64(account).u32(0).u8(9).u8(0).u64(peer).string('Friend').string('NSW').string('')
                 .raw(key).raw(tail).b)


def chat_body(sender, peer, case, payload=None):
    payload = struct.pack('<I', case) if payload is None else payload
    return struct.pack('<BQBQQII', 0, sender, 0, peer, 0, case, len(payload)) + payload


class FriendCodecs(unittest.TestCase):
    def test_class_one_challenge_is_rebuilt_with_the_selected_accounts(self):
        key = bytes(range(16))
        original = challenge(ol.ACCOUNT_ID, 51, key, **{'83': 3, '86': 2, '9': 1, '10': 1})
        delivered, rebuilt = pm.deliver_challenge(original, 'HomeCopy#abcdefgh', 61, 51, 'NSW',
                                                  local_account=ol.ACCOUNT_ID, local_name='AwayCopy')
        self.assertEqual((rebuilt['sender'], rebuilt['peer'], rebuilt['uuid']), (61, ol.ACCOUNT_ID, key))
        self.assertEqual((rebuilt['id_a'], rebuilt['id_b']), (ol.ACCOUNT_ID, 61))
        self.assertEqual(rebuilt['word_a'], bytes(4))
        self.assertIn((2, 86), pm.challenge_options(rebuilt['rest']))
        self.assertEqual(pm.decode_friend_note(pm.encode_friend_note(0, delivered)), (0, delivered))
        self.assertIsNone(pm.decode_friend_note('invalid!'))
        with self.assertRaises(ValueError):
            pm.deliver_challenge(original[:-1], 'HomeCopy', 61, 51, 'NSW')
        with self.assertRaises(pm.ChallengeRefused):
            pm.deliver_challenge(challenge(ol.ACCOUNT_ID, 51, key, **{'90': 2}), 'HomeCopy', 61, 51, 'NSW')

    def test_reused_name_shows_both_marks_and_met_players_are_scoped_to_service(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pvp-friend-met.json'
            desk = pm.FriendDesk('f' * 32, 'localhost', met_path=path)
            path.write_bytes(b'[' * 3000)
            desk.remember_met('Prior Player', '1' * 16)
            self.assertEqual(pm.load_friend_met(path, 'localhost'), {'prior player': '1' * 16})
            self.assertEqual(pm.load_friend_met(path, '127.0.0.1'), {})
            players = [dict(name=name, tag=tag * 16, presence_id=tag * 32, mark=mark * 16)
                       for name, tag, mark in (('Copy', '2', 'a'), ('copy', '3', 'b'), ('Prior Player', '4', 'c'))]
            rows = pm.presence_rows(players, desk.friend_id, known=desk.met)
            self.assertEqual({row['name'] for row in rows.values()}, {'Copy#aaaaaaaa', 'copy#bbbbbbbb',
                                                                     'Prior Player#cccccccc'})

    def test_strikes_distinguish_player_refusals_from_game_less_network_knocks(self):
        cfg = pm.Config(('127.0.0.1', 1), {}, 'Local', '127.0.0.1', b'', '127.0.0.1', 10000)
        desk = pm.FriendDesk('f' * 32, 'localhost')
        matcher = pm.Matcher(cfg, None, lambda _line: None)
        for index in range(1, 4):
            engaged = dict(role='invitee', accepted=False, friend_id=f'{index}' * 16,
                           presence_id=f'{index}' * 32, knock=f'{index + 3}' * 32, block='block:test')
            matcher.friend_strike(desk, engaged, 'refused by this player', network=False)
        self.assertEqual(desk.snubbed, {})
        self.assertNotIn('block:test', desk.strikes)
        for index in range(4, 7):
            engaged = dict(role='invitee', accepted=False, friend_id=f'{index}' * 16,
                           presence_id=f'{index}' * 32, knock=f'{index + 3}' * 32, block='block:test')
            matcher.friend_strike(desk, engaged, 'its game ended')
        self.assertEqual(set(desk.snubbed), {'6' * 16, '6' * 32, 'block:test'})
        self.assertEqual(desk.dismiss, ['9' * 32])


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

    async def challenge_copies(self):
        home, cfg_home, _ = await self.copy('HomeCopy')
        away, cfg_away, _ = await self.copy('AwayCopy')
        await home.request('player.get_friend_list', {})
        await away.request('player.get_friend_list', {})
        home_row, = await self.friends(home, ['AwayCopy'])
        away_row, = await self.friends(away, ['HomeCopy'])
        account_a, account_b = int(away_row.get('AcctId')), int(home_row.get('AcctId'))
        return (home, cfg_home, account_a), (away, cfg_away, account_b)

    async def begin_challenge(self, home, account_b, index, **values):
        key = bytes([index]) * 16
        await home.send('olChatMessage', chat_body(ol.ACCOUNT_ID, account_b, 0,
                                                   challenge(ol.ACCOUNT_ID, account_b, key, **values)))
        return key

    async def expect_chat(self, client, sender, case):
        body = await client.receive('olChatMessage')
        _, from_id, _, to_id, _, category, size = struct.unpack_from('<BQBQQII', body)
        self.assertEqual((from_id, to_id, category, size),
                         (sender, ol.ACCOUNT_ID, CHAT_BASE + case, len(body) - 34))
        if case:
            self.assertEqual(body[34:], struct.pack('<I', case))
        return body[34:]

    async def test_challenge_decline_and_withdraw(self):
        (home, _, account_a), (away, _, account_b) = await self.challenge_copies()
        key = await self.begin_challenge(home, account_b, 1, **{'84': 2})
        delivered = await self.expect_chat(away, account_a, 0)
        self.assertIn(key, delivered)
        self.assertEqual(ol.Reader(delivered).string(), 'HomeCopy')
        await away.send('olChatMessage', chat_body(ol.ACCOUNT_ID, account_a, 3))
        await self.expect_chat(home, account_b, 3)

        await self.begin_challenge(home, account_b, 2)
        await self.expect_chat(away, account_a, 0)
        await home.send('olChatMessage', chat_body(ol.ACCOUNT_ID, account_b, 1))
        await self.expect_chat(away, account_a, 1)

    async def test_unavailable_settings_and_expiry(self):
        (home, cfg_home, account_a), (away, cfg_away, account_b) = await self.challenge_copies()
        await self.begin_challenge(home, account_b, 3, **{'90': 2})
        await self.expect_chat(home, account_b, 8)
        self.assertEqual(cfg_away.friend.snubbed, {})

        await self.begin_challenge(home, account_b, 4)
        await self.expect_chat(away, account_a, 0)
        cfg_home.friend.engaged['until'] = 0
        await self.expect_chat(home, account_b, 8)
        await self.expect_chat(away, account_a, 1)
        self.assertIsNone(cfg_home.friend.engaged)
        self.assertIsNone(cfg_away.friend.engaged)
