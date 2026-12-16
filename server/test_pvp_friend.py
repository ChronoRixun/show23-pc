"""Synthetic studio clients and the pairing service on loopback."""

import asyncio
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID
import xml.etree.ElementTree as ET

import olserver as ol
import pvp_match as pm
from test_line_score import half, inning
from test_pvp_postgame import score, score_bytes
from test_pvp_slow_link import settings_record

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pvp-service'))
from pvp_service.config import Config as ServiceConfig
from pvp_service.service import PairingService


FRIEND_MODE = 'dd_friend'
FRIEND_REQUEST = 'player.mlbts_get_friend_list'
CHAT_BASE = 0x75396bd4
STOCK_OPTIONS = {93: 1, 86: 9, 84: 2, 85: 2, 87: 1, 107: 0, 88: 1, 89: 1, 94: 0, 9: 2, 10: 0,
                 90: 0, 91: 0, 92: 1}


def challenge(account, peer, key, **options):
    """A synthetic class 1, game kind 9 challenge in the native wire layout."""
    values = {**STOCK_OPTIONS, **{int(option): value for option, value in options.items()}}
    tail = bytes(18) + struct.pack('<I', len(values))
    tail += b''.join(struct.pack('<II', value, option) for option, value in values.items())
    tail += bytes((25 - len(values)) * 8 + 4)
    return bytes(ol.Writer().string('GameName').u64(account).string('PS4').u8(1).u64(peer).u32(0)
                 .u64(account).u32(0).u8(9).u8(0).u64(peer).string('Friend').string('NSW').string('')
                 .raw(key).raw(tail).b)


def chat_body(sender, peer, case, payload=None):
    payload = struct.pack('<I', case) if payload is None else payload
    return struct.pack('<BQBQQII', 0, sender, 0, peer, 0, case, len(payload)) + payload


def invite_search(client, peer, key, *, park=7, little_endian=False):
    fixed = bytearray(90)
    fixed[41:46] = b'\x06\x02\x00\x00\x00'
    struct.pack_into('<I', fixed, 46, park)
    struct.pack_into('<II', fixed, 82, ol.DD_TEAM_ID, 0xffffffff)
    text = str(UUID(bytes_le=key) if little_endian else UUID(bytes=key))
    ticket = client.ticket
    return (ticket + fixed + settings_record() + b'\x03' + bytes(48)
            + struct.pack('<QQ', client.account_id, peer) + pm.string(text))


class FriendCodecs(unittest.TestCase):
    def test_show23_each_selectable_value_and_first_outside(self):
        for option, first, last in ((86, 1, 9), (84, 0, 4), (85, 0, 4), (87, 0, 4), (107, 0, 1),
                                    (88, 0, 1), (89, 0, 2), (94, 0, 1), (9, 0, 2), (10, 0, 1),
                                    (90, 0, 1), (91, 0, 1)):
            for value in range(last + 2):
                with self.subTest(option=option, value=value):
                    payload = challenge(ol.ACCOUNT_ID, 51, bytes(range(16)), **{str(option): value})
                    if first <= value <= last:
                        self.assertIn((value, option), pm.challenge_options(payload[-226:]))
                    else:
                        with self.assertRaises(pm.ChallengeRefused):
                            pm.challenge_options(payload[-226:])

    def test_show23_locked_rows_name_the_refused_setting(self):
        for option, name in ((93, 'Game Mode'), (92, 'Presentation Mode')):
            for value in (0, 2):
                with self.subTest(option=option, value=value):
                    payload = challenge(ol.ACCOUNT_ID, 51, bytes(range(16)), **{str(option): value})
                    with self.assertRaisesRegex(pm.ChallengeRefused, name):
                        pm.challenge_options(payload[-226:])

    def test_show23_malformed_tail_reasons(self):
        tail = challenge(ol.ACCOUNT_ID, 51, bytes(range(16)))[-226:]
        for offset, word, reason in ((18, 13, 'count 13'), (26, 999, 'unknown option 999'),
                                     (34, 93, 'duplicate option 93'), (22, 256, 'value 256'),
                                     (134, 1, 'unused slot 14'), (222, 1, 'final word')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                pm.challenge_options(tail[:offset] + struct.pack('<I', word) + tail[offset + 4:])
        with self.assertRaisesRegex(ValueError, '243 bytes'):
            pm.challenge_options(tail + b'\x10' + bytes(16))

    def test_show23_delivery_restores_widget_order(self):
        original = challenge(ol.ACCOUNT_ID, 51, bytes(range(16)))
        tail = original[-226:]
        # Swap the first two complete pairs. The review screen reads these values by position.
        shuffled = original[:-226] + tail[:22] + tail[30:38] + tail[22:30] + tail[38:]
        _, rebuilt = pm.deliver_challenge(shuffled, 'HomeCopy', 61, 51, 'NSW')
        self.assertEqual(rebuilt['rest'], tail)

    def test_class_one_challenge_is_rebuilt_with_the_selected_accounts(self):
        key = bytes(range(16))
        original = challenge(ol.ACCOUNT_ID, 51, key, **{'86': 3, '89': 2, '9': 1, '10': 1})
        delivered, rebuilt = pm.deliver_challenge(original, 'HomeCopy#abcdefgh', 61, 51, 'NSW',
                                                  local_account=ol.ACCOUNT_ID, local_name='AwayCopy')
        self.assertEqual((rebuilt['sender'], rebuilt['peer'], rebuilt['uuid']), (61, ol.ACCOUNT_ID, key))
        self.assertEqual((rebuilt['id_a'], rebuilt['id_b']), (ol.ACCOUNT_ID, 61))
        self.assertEqual(rebuilt['word_a'], bytes(4))
        self.assertIn((2, 89), pm.challenge_options(rebuilt['rest']))
        self.assertEqual(pm.decode_friend_note(pm.encode_friend_note(0, delivered)), (0, delivered))
        self.assertIsNone(pm.decode_friend_note('invalid!'))
        with self.assertRaises(ValueError):
            pm.deliver_challenge(original[:-1], 'HomeCopy', 61, 51, 'NSW')
        with self.assertRaises(pm.ChallengeRefused):
            pm.deliver_challenge(challenge(ol.ACCOUNT_ID, 51, key, **{'93': 2}), 'HomeCopy', 61, 51, 'NSW')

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

    def test_casual_menu_stays_ready_during_friend_refresh(self):
        menu = pm.ArenaMenuContext()
        for name in menu.SEQUENCE:
            params = {'arena_team.view': {'squad_type': 0}, 'playnow_settings.view': {'type': 'GLOBAL'}}
            menu.observe(name, json.dumps(params.get(name, {})))
            menu.observe(FRIEND_REQUEST, '{"include_friends":true}')
            if name != 'arena_team.view':
                menu.observe('player.get_block_list', '{}')
        self.assertEqual(menu.take(), 'dd_casual')


class FriendPresenceRetry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = pm.Config(('127.0.0.1', 1), {}, 'Local', '127.0.0.1', b'', '127.0.0.1', 10000)
        self.desk = self.cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
        self.matcher = pm.Matcher(self.cfg, AsyncMock(), lambda _line: None)
        clock = patch.object(pm, 'time', SimpleNamespace(monotonic=lambda: self.now, time=time.time))
        clock.start()
        self.addCleanup(clock.stop)

    async def step(self, now):
        self.now = now
        await self.matcher.friend_presence_step(self.desk, {})

    async def test_registration_retries_before_the_roster_interval(self):
        attempts, lists = [], []

        async def call(name, *_args):
            if name == 'list_presence':
                lists.append(self.now)
                return 200, {'players': []}
            attempts.append(self.now)
            if len(attempts) < 3:
                return 503, {}
            return 201, {'presence_id': 'a' * 32, 'token': 'token', 'tag': self.desk.friend_id,
                         'status': pm.PRESENCE_AVAILABLE}

        self.matcher.call = call
        for now in range(7):
            await self.step(now)
        self.assertEqual(attempts, [0, 2, 6])
        self.assertEqual(lists, [0])
        self.assertIsNotNone(self.desk.presence)

    async def test_heartbeat_retries_early_and_paces_pending_dismissals(self):
        attempts = []
        self.desk.presence = ('a' * 32, 'token')
        self.desk.statuses = True
        self.desk.beat_status = pm.PRESENCE_AVAILABLE
        self.desk.beat_at = 0

        async def call(name, *_args):
            if name == 'list_presence':
                return 200, {'players': []}
            attempts.append((self.now, list(_args[2])))
            if len(attempts) < 3:
                return (0 if len(attempts) == 1 else 503), {}
            return 200, {}

        self.matcher.call = call
        await self.step(20)
        await self.step(21)
        await self.step(22)
        self.desk.dismiss.append('b' * 32)
        for now in range(23, 27):
            await self.step(now)
        self.assertEqual(attempts, [(20, []), (22, []), (26, ['b' * 32])])
        self.assertEqual(self.desk.dismiss, [])

    async def test_busy_presence_uses_its_own_heartbeat_interval(self):
        self.cfg.friend_heartbeat = 3
        self.desk.presence = ('a' * 32, 'token')
        self.desk.statuses = True
        self.desk.beat_status = pm.PRESENCE_IN_GAME
        self.desk.beat_at = 0
        self.matcher.game = ('b' * 32, 'game', 'host')
        self.matcher.call = AsyncMock(return_value=(200, {}))
        await self.step(3)
        self.matcher.call.assert_not_called()
        await self.step(20)
        self.matcher.call.assert_awaited_once_with('heartbeat_presence', 'a' * 32, 'token', [], pm.PRESENCE_IN_GAME)

    async def test_registration_rejects_oversized_presence_tokens(self):
        self.now = 0
        self.matcher.call = AsyncMock(return_value=(201, {
            'presence_id': 'a' * 32, 'token': 't' * 2049, 'tag': self.desk.friend_id,
        }))
        await self.matcher.friend_register(self.desk, {})
        self.assertFalse(self.desk.presence is not None, 'retained an oversized presence token')

    async def test_missing_challenged_peer_remains_listed_until_the_invite_ends(self):
        peer, = pm.presence_rows([{'tag': '1' * 16, 'presence_id': '2' * 32, 'name': 'Peer'}],
                                  self.desk.friend_id).values()
        account = peer['account']
        self.desk.rows = {account: peer}
        self.desk.engaged = {'peer': account}
        self.matcher.call = AsyncMock(return_value=(200, {'players': []}))
        await self.matcher.friend_update_list(self.desk, {}, 0)
        self.assertEqual(self.desk.rows, {account: peer})
        self.matcher.send.assert_not_called()

        self.desk.engaged = None
        await self.matcher.friend_update_list(self.desk, {}, 1, force=True)
        self.assertEqual(self.desk.rows, {})
        self.matcher.send.assert_awaited_once()

    def test_friend_names_use_caseless_matching(self):
        self.assertEqual(pm.name_key(' Straße '), pm.name_key('STRASSE'))


class FriendSettings(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg = pm.Config(('127.0.0.1', 1), {'title': pm.TITLE}, 'GameName', '127.0.0.1', b'', '127.0.0.1', 10000)
        self.desk = cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
        self.logs = []
        self.matcher = self.desk.owner = pm.Matcher(cfg, AsyncMock(), self.logs.append)
        self.desk.presence = ('a' * 32, 'token')
        self.desk.rows = pm.presence_rows([{'tag': '1' * 16, 'presence_id': '2' * 32, 'name': 'Peer'}],
                                          self.desk.friend_id)
        self.peer, = self.desk.rows
        self.key = bytes(range(16))
        self.matcher.call = AsyncMock(side_effect=[
            (201, {'game_id': 'c' * 32, 'host_token': 'host', 'code': 'ABCDEF'}), (200, {'delivered': True})])

    async def send_challenge(self, payload):
        await self.matcher.on_chat(chat_body(self.desk.account, self.peer, 0, payload))

    async def test_stock_knock_and_delivery_preserve_nine_innings(self):
        payload = challenge(self.desk.account, self.peer, self.key)
        await self.send_challenge(payload)
        self.assertEqual(self.desk.engaged['innings'], 9)
        case, note = pm.decode_friend_note(self.desk.engaged['outgoing'])
        self.assertEqual(case, 0)
        delivered, _ = pm.deliver_challenge(note, 'Home', self.desk.account, self.peer, 'NSW',
                                            local_account=self.peer)
        tail = pm.parse_challenge(delivered)['rest']
        self.assertEqual(tail, payload[-226:])
        self.assertEqual(pm.challenge_innings(tail), 9)
        self.assertIn('DD Friend: own challenge settings: stock', self.logs)

    async def test_own_settings_log_only_changed_rows(self):
        await self.send_challenge(challenge(self.desk.account, self.peer, self.key, **{'86': 3, '89': 2}))
        self.assertIn('DD Friend: own challenge settings: Innings (86) = 3, Hot Zones (89) = 2', self.logs)
        self.assertEqual(self.desk.engaged['innings'], 3)

    async def test_bad_settings_return_unavailable_before_pairing(self):
        stock = challenge(self.desk.account, self.peer, self.key)
        for payload, reason in ((challenge(self.desk.account, self.peer, self.key, **{'93': 0}), 'Game Mode (93)'),
                                (stock[:-1], '225 bytes')):
            with self.subTest(reason=reason):
                self.matcher.call = AsyncMock(return_value=(503, {}))
                self.matcher.send.reset_mock()
                self.logs.clear()
                await self.send_challenge(payload)
                self.matcher.call.assert_not_called()
                self.assertIsNone(self.desk.engaged)
                self.matcher.send.assert_awaited_once()
                self.assertEqual(pm.parse_chat(self.matcher.send.await_args.args[1])['case'], pm.CHAT_UNAVAILABLE)
                line, = self.logs
                self.assertTrue(line.startswith('DD Friend: own challenge settings: '))
                self.assertIn(reason, line)
                self.assertTrue(line.endswith('tail=' + payload[len(stock) - 226:].hex()))
                self.assertNotIn('GameName', line)
                self.assertNotIn(str(self.desk.account), line)

    async def test_invitee_logs_only_the_bad_tail(self):
        game = 'c' * 32
        engaged = self.desk.engaged = dict(role='invitee', game=(game, 'signal'), knock=game, peer=self.peer, uuid=None,
                                          peer_name='Peer', friend_id='1' * 16, presence_id='2' * 32, block=None)
        payload = challenge(self.peer, self.desk.account, self.key)[:-1]
        await self.matcher.friend_receive_note(self.desk, engaged, pm.CHAT_CHALLENGE, payload)
        self.assertIsNone(self.desk.engaged)
        self.matcher.send.assert_not_called()
        line, = self.logs
        self.assertIn('225 bytes', line)
        self.assertIn('tail=' + payload[-225:].hex(), line)
        self.assertNotIn(self.key.hex(), line)

    async def test_delivered_chat_sender_survives_signed_list_selection(self):
        desk = self.desk
        sender_account = pm.FriendDesk('a' * 32, 'localhost').login_account
        engaged = desk.engaged = dict(role='invitee', peer=sender_account, peer_name='Peer', uuid=None)
        original = pm.parse_challenge(challenge(sender_account, desk.account, self.key))
        original['third'] = pm.string(str(desk.account))
        await self.matcher.friend_receive_note(desk, engaged, 0, pm.build_challenge(original))
        self.matcher.send.assert_awaited_once()
        message, body, _ = self.matcher.send.await_args.args
        self.assertEqual(message, 'olChatMessage')
        sender, = struct.unpack_from('<Q', body, 1)
        # The list stores unsigned decimal text, then sign-extends the low word on selection.
        selected, = struct.unpack('<i', struct.pack('<I', int(str(sender)) & 0xffffffff))
        self.assertEqual(selected, sender)
        self.assertEqual(sender, sender_account)
        delivered = pm.parse_challenge(body[34:])
        self.assertEqual((delivered['sender'], delivered['peer']), (sender, desk.login_account))
        self.assertEqual((delivered['id_a'], delivered['id_b']), (desk.login_account, sender))
        self.assertEqual(delivered['third'], pm.string(str(desk.login_account)))
        self.assertEqual(delivered['uuid'], self.key)

    async def test_invitee_summary_omits_identifiers(self):
        engaged = self.desk.engaged = dict(role='invitee', peer=self.peer, peer_name='Peer', uuid=None)
        payload = challenge(self.peer, self.desk.account, self.key)
        await self.matcher.friend_receive_note(self.desk, engaged, 0, payload)
        self.assertEqual(len(self.logs), 1)
        line, = self.logs
        self.assertIn('DD Friend: delivered challenge', line)
        self.assertIn('sender_i32=True', line)
        self.assertIn('class=1 kind=9', line)
        self.assertIn('third=empty', line)
        self.assertIn('innings=9', line)
        for private in ('Peer', 'GameName', str(self.peer), str(self.desk.account), self.key.hex()):
            self.assertNotIn(private, line)


class FriendSearchLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_private_host_checks_invite_under_lock_before_and_after_heartbeat(self):
        for after_heartbeat in (False, True):
            with self.subTest(after_heartbeat=after_heartbeat):
                cfg = pm.Config(('127.0.0.1', 1), {}, 'Local', '127.0.0.1', b'', '127.0.0.1', 10000)
                desk = cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
                matcher = pm.Matcher(cfg, AsyncMock(), lambda _line: None)
                desk.owner = matcher
                matcher.game = ('a' * 32, 'private', 'host')
                peer = 71
                engaged = {'until': time.monotonic() + 60, 'peer_name': 'Peer', 'paired': False}
                desk.engaged = engaged
                req = dict(mode=FRIEND_MODE, friend_challenge=engaged, participants={'join': peer},
                           record=settings_record())
                settings = dict(mode=FRIEND_MODE, account=str(peer), record=[settings_record().hex()],
                                team=10001, pitcher=0)
                pause_reached, heartbeat_started = asyncio.Event(), asyncio.Event()
                response = asyncio.get_running_loop().create_future()

                async def pause(_delay):
                    pause_reached.set()
                    return False

                async def heartbeat(*_args):
                    heartbeat_started.set()
                    return await response

                matcher.pause_friend_search = pause
                matcher.call = heartbeat
                matcher.found = AsyncMock()
                matcher.keep_alive = AsyncMock()
                task = None
                try:
                    if after_heartbeat:
                        task = asyncio.create_task(matcher.wait_as_host(req, {}))
                        await asyncio.wait_for(heartbeat_started.wait(), 2)
                    await asyncio.wait_for(desk.lock.acquire(), 2)
                    try:
                        if after_heartbeat:
                            response.set_result((200, {'state': 'matched', 'peer_settings': settings}))
                        else:
                            task = asyncio.create_task(matcher.wait_as_host(req, {}))
                            await asyncio.wait_for(pause_reached.wait(), 2)
                        await asyncio.sleep(0)
                        if not after_heartbeat:
                            self.assertFalse(heartbeat_started.is_set())
                        matcher.found.assert_not_called()
                        desk.engaged = None
                    finally:
                        desk.lock.release()
                    self.assertIsNone(await asyncio.wait_for(task, 2))
                    self.assertFalse(engaged['paired'])
                    matcher.found.assert_not_called()
                finally:
                    if task is not None:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_private_search_retries_an_unanswered_socket_call(self):
        for role, success in (('host', 201), ('join', 200)):
            with self.subTest(role=role):
                cfg = pm.Config(('127.0.0.1', 1), {'title': pm.TITLE, 'data_hash': 'a' * 64}, 'Local',
                                '127.0.0.1', b'', '127.0.0.1', 10000,
                                board=pm.FixtureBoard(), game_control=pm.GameControlBoard())
                desk = cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
                matcher = pm.Matcher(cfg, AsyncMock(), lambda _line: None)
                key = 'b' * 32
                engaged = {'game': ('c' * 32, 'signal'), 'until': time.monotonic() + 60}
                desk.engaged = matcher.friend_search = engaged
                req = dict(mode=FRIEND_MODE, friend_role=role, friend_innings=3, participants={role: desk.account},
                           fixed=bytes(90), record=settings_record(), team=10001, pitcher=0)
                matcher.open_friend_match = AsyncMock(side_effect=[
                    (0, {'error': {'code': 'unreachable (TimeoutError)'}}),
                    (success, {'game_id': 'd' * 32, f'{role}_token': 'private'}),
                ])
                matcher.pause_friend_search = AsyncMock(return_value=False)
                matcher.wait_as_host = AsyncMock()
                matcher.joined = AsyncMock()
                matcher.call = AsyncMock(return_value=(200, {}))

                await matcher.search_friend(req, desk, engaged, key)
                self.assertEqual(matcher.open_friend_match.await_count, 2)
                matcher.pause_friend_search.assert_awaited_once_with(max(cfg.poll, 2.0))
                continuation = matcher.wait_as_host if role == 'host' else matcher.joined
                continuation.assert_awaited_once()
                matcher.send.assert_not_called()

    async def test_oversized_rebuilt_challenge_releases_the_slot(self):
        cfg = pm.Config(('127.0.0.1', 1), {}, 'Local', '127.0.0.1', b'', '127.0.0.1', 10000)
        desk = cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
        matcher = pm.Matcher(cfg, AsyncMock(), lambda _line: None)
        matcher.call = AsyncMock(return_value=(200, {}))
        peer, game = 71, 'c' * 32
        engaged = dict(role='invitee', game=(game, 'signal'), peer=peer, uuid=None, peer_name='P' * pm.CHAT_LIMIT,
                       friend_id='1' * 16, presence_id='2' * 32, block=None, knock=game)
        desk.engaged = engaged
        payload = challenge(peer, desk.account, bytes(range(16)))
        await matcher.friend_receive_note(desk, engaged, pm.CHAT_CHALLENGE, payload)
        matcher.send.assert_not_called()
        self.assertIsNone(desk.engaged)
        matcher.call.assert_awaited_once_with('delete', game, 'signal')

    async def test_older_peer_settings_refusal_reports_unavailable(self):
        cfg = pm.Config(('127.0.0.1', 1), {}, 'Local', '127.0.0.1', b'', '127.0.0.1', 10000)
        desk = cfg.friend = pm.FriendDesk('f' * 32, 'localhost')
        matcher = pm.Matcher(cfg, AsyncMock(), lambda _line: None)
        matcher.call = AsyncMock(return_value=(200, {}))
        engaged = dict(role='challenger', peer=71, accepted=False, game=('c' * 32, 'signal'))
        desk.engaged = engaged
        refusal = pm.u32(pm.CHAT_REFUSE)
        await matcher.friend_receive_note(desk, engaged, pm.CHAT_REFUSE, refusal + pm.u8(pm.REFUSE_REASON_SETTINGS))
        matcher.send.assert_not_called()
        await matcher.friend_receive_note(desk, engaged, pm.CHAT_REFUSE, refusal)
        reply = pm.parse_chat(matcher.send.await_args.args[1])
        self.assertEqual((reply['case'], reply['payload']), (pm.CHAT_UNAVAILABLE, pm.u32(pm.CHAT_UNAVAILABLE)))

    async def test_terminal_challenge_replies_wake_the_private_search(self):
        for end, role, accepted, frame in (
            ('decline', 'challenger', False, pm.CHAT_REFUSE),
            ('settings refused', 'challenger', False, pm.CHAT_UNAVAILABLE),
            ('withdraw', 'invitee', True, pm.CHAT_WITHDRAW),
            ('accepted expiry', 'challenger', True, None),
        ):
            with self.subTest(end=end):
                cfg = pm.Config(('127.0.0.1', 1), {'title': pm.TITLE, 'data_hash': 'a' * 64}, 'Local',
                                '127.0.0.1', b'', '127.0.0.1', 10000, poll=60,
                                board=pm.FixtureBoard(), game_control=pm.GameControlBoard())
                cfg.friend = desk = pm.FriendDesk('f' * 32, 'localhost')
                send = AsyncMock()
                matcher = pm.Matcher(cfg, send, lambda _line: None)
                matcher.call = AsyncMock(return_value=(200, {}))
                desk.owner = matcher
                key, peer = 'b' * 32, 71
                engaged = dict(role=role, game=('c' * 32, 'signal'), peer=peer, uuid=key,
                               accepted=accepted, until=time.monotonic() + 60, paired=False)
                desk.engaged = matcher.friend_search = engaged
                pairing_role = 'host' if role == 'challenger' else 'join'
                req = dict(mode=FRIEND_MODE, friend_role=pairing_role, friend_challenge=engaged, friend_innings=3,
                           participants={pairing_role: desk.account}, fixed=bytes(90), record=settings_record(),
                           team=10001, pitcher=0)
                waiting = asyncio.Event()
                original_wait = matcher.wait_as_host

                async def wait_as_host(*args):
                    waiting.set()
                    return await original_wait(*args)

                async def open_match(*_args):
                    if role == 'invitee':
                        waiting.set()
                        return 404, {}
                    return 201, {'game_id': 'd' * 32, 'host_token': 'pending'}

                matcher.wait_as_host = wait_as_host
                matcher.open_friend_match = open_match
                matcher.task = asyncio.create_task(matcher.search_friend(req, desk, engaged, key))
                try:
                    await asyncio.wait_for(waiting.wait(), 2)
                    if frame is None:
                        engaged['until'] = 0
                        await matcher.friend_notes_step(desk, engaged)
                    else:
                        await matcher.friend_receive_note(desk, engaged, frame, pm.u32(frame))
                    await asyncio.wait_for(matcher.task, 1)
                    self.assertIsNone(desk.engaged)
                    self.assertIsNone(matcher.game)
                    if pairing_role == 'host':
                        matcher.call.assert_any_await('delete', 'd' * 32, 'pending')
                    sent_name, body, _ = send.await_args.args
                    if frame is None:
                        self.assertEqual((sent_name, body[0]), ('olChallengeMatchResult', 0))
                    else:
                        self.assertEqual((sent_name, pm.parse_chat(body)['case']), ('olChatMessage', frame))
                finally:
                    if not matcher.task.done():
                        matcher.task.cancel()
                        await asyncio.gather(matcher.task, return_exceptions=True)


class FriendSettlement(unittest.TestCase):
    def test_summary_uses_completed_score_over_quit_on_and_respects_disputes(self):
        match_id = 'b' * 32
        game_id = str(UUID(hex=match_id))
        teams = {side: dict(id=ol.DD_TEAM_ID, name=side, location='', owner_name=side,
                            owner_id=owner, primary_hue=0, primary_saturation=0, primary_brightness=0)
                 for side, owner in (('home', 42), ('away', ol.ACCOUNT_ID))}
        fixture = ol.DDMatch(42, '', '', '', 'join', (), teams, FRIEND_MODE, friend_innings=1, friend_peer=42)
        board = pm.GameControlBoard()
        board.register(match_id, 'join', 'away', 'home', casual=fixture)
        record = dict(score('QUIT_ON', home=1, away=0, home_outs=3, away_outs=2),
                      uuid=game_id, sub_mode=2, players={'home': 42, 'away': ol.ACCOUNT_ID},
                      log=inning(1, half('away'), half('home', 1, 1)))
        board.matches[match_id]['score'] = record
        self.assertEqual(pm.result_report(record, 'away')['reason'], 'finished')
        self.assertIsNone(ol.casual_game_summary(str(UUID(int=42)), {}, control=board))
        dispute = {match_id: {'settlement': {'status': 'disputed', 'winner': None}}}
        for matches, winner in (({}, 'home'), (dispute, '')):
            with self.subTest(winner=winner):
                xml = ol.casual_game_summary(game_id, {'h2h': {'matches': matches}}, control=board)
                self.assertEqual(ET.fromstring(xml).find('arena_game_summary').get('winning_team'), winner)

    def test_settlement_saves_without_teams_and_leaves_the_prior_box_intact(self):
        match_id = 'b' * 32
        view = dict(mode=FRIEND_MODE, match_id=match_id, outcome='win', side='home', role='host',
                    settlement={'status': 'agreed', 'final': True, 'decided_by': 'quit'},
                    record={'outcome': 'QUIT_ON'}, teams=None)
        for has_prior_box in (False, True):
            with self.subTest(has_prior_box=has_prior_box):
                prior_box = {'match_id': 'a' * 32}
                h2h = {'latest_friend_box': prior_box.copy()} if has_prior_box else {}
                state = {'h2h': h2h}
                with patch.object(ol, 'load_state', return_value=state), patch.object(ol, 'save_state') as save:
                    self.assertTrue(ol.h2h_record_result(view))
                save.assert_called_once_with(state)
                self.assertEqual(h2h[FRIEND_MODE], {'wins': 1})
                self.assertEqual(h2h['matches'][match_id]['outcome'], 'win')
                self.assertEqual(h2h.get('latest_friend_box'), prior_box if has_prior_box else None)


class StudioClient:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.notifications = []
        self.request_id = 0

    async def login(self):
        await self.send('olAccountLoginRequest', b'')
        reply = await self.receive('olAccountLoginResponse')
        if reply[0] != 0:
            raise AssertionError('studio login refused')
        self.ticket = reply[1:]
        ticket = ol.Reader(self.ticket)
        self.account_id, self.flags, self.player_name = ticket.u64(), ticket.u64(), ticket.string()
        return self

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
        (server_dir / 'pvp_match.py').write_bytes(Path(pm.__file__).read_bytes())
        server = ol.load_adjacent('olserver')
        server.HERE, server.WORK = str(server_dir), str(root / 'work')
        server.STATE_FILE = str(root / 'work/state.json')
        server.USER_NAME = player
        server.LAYOUT = server.LAYOUT._replace(install=str(root), work=server.WORK, state=server.STATE_FILE)
        Path(server.WORK).mkdir()
        seed = 'a1' if player == 'HomeCopy' else 'b2'
        if enabled:
            (Path(server.WORK) / 'pvp-friend-key').write_text(seed * 16 + '\n', encoding='ascii')
        server._IS_RELOAD = True
        with (patch.object(server, 'load_adjacent', return_value=pm),
              patch.object(pm, 'runtime_data_hash', return_value='b' * 64),
              patch.dict(os.environ, {'BB_USER_NAME': player})):
            _, cfg = server.pvp_setup()
        cfg.tls = None                        # the loopback fixture serves plain HTTP
        cfg.board, cfg.game_control = pm.FixtureBoard(), pm.GameControlBoard()
        cfg.friend_poll = cfg.friend_roster_poll = cfg.friend_heartbeat = 0.05
        cfg.poll = 0.05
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

        async def connect():
            client = StudioClient(*await asyncio.open_connection(*listener.sockets[0].getsockname()))
            self.addAsyncCleanup(client.close)
            return client

        self.addAsyncCleanup(stop)
        client = await (await connect()).login()
        client.connect, client.server, client.logs = connect, server, logs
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

    async def test_uds_info_logs_size_without_reply(self):
        client, _, logs = await self.copy('HomeCopy')
        await client.send('olChallengeUdsInfo', bytes(12))
        await client.send('olQueryService', b'')
        await client.receive('olServiceAnswer')
        self.assertTrue(any(line.endswith('<- olChallengeUdsInfo: 12 bytes') for line in logs))

    async def test_default_modes_leave_friend_requests_empty(self):
        client, cfg, _ = await self.copy('Solo', enabled=False)
        self.assertEqual((client.account_id, client.flags), (0x0123456789abcdef,) * 2)
        self.assertNotIn(FRIEND_MODE, cfg.modes)
        self.assertIsNone(cfg.friend)
        self.assertFalse((Path(client.server.WORK) / 'pvp-friend-key').exists())
        self.assertIsNone((await client.request('player.get_friend_list', {})).find('./response/Friends'))
        self.assertIsNone((await client.request(FRIEND_REQUEST, {'include_friends': True})).find('./response/Friends'))

    async def test_sign_in_roster_pushes_busy_and_removal(self):
        home, cfg_home, _ = await self.copy('HomeCopy')
        self.assertIsNotNone((await home.request('player.get_friend_list', {})).find('./response/Friends'))

        async def wait_for_presence():
            while cfg_home.friend.presence is None:
                await asyncio.sleep(0.02)

        await asyncio.wait_for(wait_for_presence(), 5)
        away, cfg_away, _ = await self.copy('AwayCopy')
        initial, = (await away.request('player.get_friend_list', {})).findall('./response/Friends/FriendEntry')
        self.assertEqual((initial.get('Username'), int(initial.get('AcctId'))), ('HomeCopy', home.account_id))
        pushed = ol.Reader(await home.receive('olPushNotificationMessage'))
        self.assertEqual((pushed.u32(), pushed.u32(), pushed.u32(), pushed.u8(), pushed.string()),
                         (1, 0, 0xffffffff, 0, ''))
        self.assertEqual(json.loads(pushed.string()), {'ClientInternalType': 1})
        self.assertEqual(pushed.string(), '')
        self.assertGreater(pushed.u32(), time.time())
        self.assertEqual(pushed.left(), 0)
        entry, = await self.friends(home, ['AwayCopy'])
        refreshed, = (await home.request('player.get_friend_list', {})).findall('./response/Friends/FriendEntry')
        self.assertEqual(refreshed.attrib, entry.attrib)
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
        key = bytes(range(index, index + 16))
        await home.send('olChatMessage', chat_body(home.account_id, account_b, 0,
                                                   challenge(home.account_id, account_b, key, **values)))
        return key

    async def expect_chat(self, client, sender, case):
        body = await client.receive('olChatMessage')
        _, from_id, _, to_id, _, category, size = struct.unpack_from('<BQBQQII', body)
        self.assertEqual((from_id, to_id, category, size),
                         (sender, client.account_id, CHAT_BASE + case, len(body) - 34))
        if case:
            self.assertEqual(body[34:], struct.pack('<I', case))
        return body[34:]

    async def test_challenge_decline_and_withdraw(self):
        (home, _, account_a), (away, _, account_b) = await self.challenge_copies()
        key = await self.begin_challenge(home, account_b, 1, **{'87': 2})
        delivered = await self.expect_chat(away, account_a, 0)
        self.assertIn(key, delivered)
        self.assertEqual(ol.Reader(delivered).string(), 'HomeCopy')
        await away.send('olChatMessage', chat_body(away.account_id, account_a, 3))
        await self.expect_chat(home, account_b, 3)

        await self.begin_challenge(home, account_b, 2)
        await self.expect_chat(away, account_a, 0)
        await home.send('olChatMessage', chat_body(home.account_id, account_b, 1))
        await self.expect_chat(away, account_a, 1)

    async def test_unavailable_settings_and_expiry(self):
        (home, cfg_home, account_a), (away, cfg_away, account_b) = await self.challenge_copies()
        key = await self.begin_challenge(home, account_b, 3, **{'93': 2})
        await home.send('olChallengeRequestMatchInvite', invite_search(home, account_b, key))
        await self.expect_chat(home, account_b, 8)
        self.assertEqual((await home.receive('olChallengeMatchResult'))[0], 0)
        self.assertEqual(cfg_away.friend.snubbed, {})

        await self.begin_challenge(home, account_b, 4)
        await self.expect_chat(away, account_a, 0)
        cfg_home.friend.engaged['until'] = 0
        await self.expect_chat(home, account_b, 8)
        await self.expect_chat(away, account_a, 1)
        self.assertIsNone(cfg_home.friend.engaged)
        self.assertIsNone(cfg_away.friend.engaged)

    async def test_friend_login_keeps_crossplay_flags_for_both_launcher_id_forms(self):
        accounts = set()
        for name, seed, base in (('HomeCopy', 'a1', 0x0123456700000000), ('AwayCopy', 'b2', 0)):
            tag = pm.presence_tag(pm.presence_key(seed * 16, '127.0.0.1'))
            word = pm.friend_account(tag)
            with self.subTest(name=name), patch.dict(os.environ, {'BB_LOCAL_ACCOUNT_ID': str(base | word)}):
                client, cfg, _ = await self.copy(name)
                accounts.add(client.account_id)
                self.assertTrue(0 < word < 2 ** 31)
                self.assertEqual((client.account_id, cfg.friend.account, cfg.friend.login_account), (word,) * 3)
                self.assertEqual((client.flags, client.player_name), (0x0123456789abcdef, name))
                self.assertTrue(client.flags & 0x20)
        self.assertEqual(len(accounts), 2)

    async def wait_for_game(self, config):
        async def wait():
            while config.friend.owner.game is None:
                await asyncio.sleep(0.02)
            return config.friend.owner.game[0]
        return await asyncio.wait_for(wait(), 5)

    async def test_challenger_cancel_closes_the_private_wait(self):
        (home, cfg_home, account_a), (away, _, account_b) = await self.challenge_copies()
        key = await self.begin_challenge(home, account_b, 5)
        await self.expect_chat(away, account_a, 0)
        await home.send('olChallengeRequestMatchInvite', invite_search(home, account_b, key))
        await home.receive('olChallengeMatchingStatus')
        game_id = await self.wait_for_game(cfg_home)
        self.assertIn(game_id, self.pairing.registry._games)
        await home.send('olChallengeCancelRequest', b'\x50')
        await self.expect_chat(away, account_a, 1)
        self.assertNotIn(game_id, self.pairing.registry._games)

    async def connected_friend_game(self):
        (home, cfg_home, account_a), (away, cfg_away, account_b) = await self.challenge_copies()
        for client, cfg, first in ((home, cfg_home, 100), (away, cfg_away, 200)):
            self.install_squad(client.server, cfg, first)
        key = await self.begin_challenge(home, account_b, 6, **{'86': 3})
        await self.expect_chat(away, account_a, 0)

        # A stale invite never enters a queue or replaces the current challenge.
        await away.send('olChallengeRequestMatchInvite', invite_search(away, account_a, bytes(range(16))))
        self.assertEqual((await away.receive('olChallengeMatchResult'))[0], 0)
        await home.send('olChallengeRequestMatchInvite', invite_search(home, account_b, key))
        self.assertEqual(await home.receive('olChallengeMatchingStatus'), bytes(12))
        waiting_id = await self.wait_for_game(cfg_home)
        self.assertEqual(self.pairing.registry._games[waiting_id].identity.title, 'CUSA35521.dd_friend')
        service = pm.PairingClient('127.0.0.1', self.pairing.http_port)
        status, the_lobby = await asyncio.to_thread(service.list_games, cfg_home.identity_for_mode(FRIEND_MODE))
        self.assertEqual((status, the_lobby['games']), (200, []))
        await away.send('olChallengeRequestMatchInvite', invite_search(away, account_a, key, little_endian=True))
        self.assertEqual(await away.receive('olChallengeMatchingStatus'), bytes(12))

        async def fixture(cfg):
            while cfg.board.current is None:
                await asyncio.sleep(0.02)
            current = cfg.board.current
            cfg.board.answer('have=' + current['match_id'])
            return current

        first, second = await asyncio.wait_for(asyncio.gather(fixture(cfg_home), fixture(cfg_away)), 8)
        match_id = first['match_id']
        self.assertEqual(match_id, waiting_id)
        self.assertEqual((first['role'], second['role'], second['match_id']), ('host', 'join', match_id))
        self.assertEqual(self.pairing.registry._games[match_id].squad_ready, {'host', 'join'})
        await self.expect_chat(home, account_b, 6)
        controls = []
        for client, config, peer, expected_squad in ((home, cfg_home, account_b, 200), (away, cfg_away, account_a, 100)):
            result = ol.Reader(await client.receive('olChallengeMatchResult'))
            self.assertEqual((result.u8(), result.u64()), (1, account_a))
            result.take(20)
            self.assertEqual((result.take(16).hex(), result.u32(), result.u64()), (match_id, 1, peer))
            result.take(8)
            result.string()
            result.take(170)
            control = await client.connect()
            await control.send('olGameRequestSession', result.take(result.left()))
            await control.receive('olGameSession')
            ids = [(await control.receive('olGameSessionPlayerAnnounce'))[20:28] for _ in range(2)]
            self.assertEqual([int.from_bytes(word, 'little') for word in ids],
                             [account_a & 0xffffffff, account_b & 0xffffffff])
            params = {'squad_type': 0, 'is_cpu_game': False, 'player_id': peer & 0xffffffff}
            squad = (await client.request('arena_team.view', params)).find('./response/arena_team')
            self.assertIsNotNone(squad)
            self.assertEqual(squad.get('name'), f'Club {expected_squad}')
            self.assertEqual(config.game_control.matches[match_id]['casual'].mode, FRIEND_MODE)
            options = await client.request('game_option.view', {'game_type': 'ARENA'})
            self.assertEqual(options.find('./response/game_options').get('innings'), '3')
            self.assertEqual(options.find('./response/game_options').get('stadium_id'), '7')
            await client.send('olChallengeCancelRequest', b'\x50')
            await client.request(FRIEND_REQUEST, {'include_friends': True})
            controls.append((control, config))

        self.assertIn(match_id, self.pairing.registry._games)
        return home, away, match_id, controls

    async def settled_history(self, client, match_id):
        async def wait():
            while True:
                state = client.server.load_state(migrate_team=False)
                if match_id in state.get('h2h', {}).get('matches', {}):
                    return state['h2h']
                await asyncio.sleep(0.05)

        return await asyncio.wait_for(wait(), 8)

    async def test_invite_search_hands_off_two_squads_and_settles_outside_rating(self):
        home, away, match_id, controls = await self.connected_friend_game()
        account_a, account_b = home.account_id, away.account_id
        for control, config in controls:
            for innings in (9, 3):
                await control.send('olGameScoreInfo', bytes.fromhex(match_id) + score_bytes(
                    score('FINISHED', scheduled=innings, home_outs=9, away_outs=6),
                    game_type='ARENA', game_id=str(UUID(hex=match_id)),
                    sub_mode=2, players=(account_a, account_b), teams=(ol.DD_TEAM_ID, ol.DD_TEAM_ID)))
                await control.request('player.get_friend_list', {})
                record = config.game_control.matches[match_id].get('score')
                self.assertEqual(None if record is None else record['scheduled'], 3 if innings == 3 else None)
            await control.close()

        for client, counter in ((home, 'wins'), (away, 'losses')):
            h2h = await self.settled_history(client, match_id)
            self.assertEqual(h2h[FRIEND_MODE], {counter: 1})
            self.assertEqual(h2h['matches'][match_id]['report']['innings'], 3)
            self.assertNotIn('rated', h2h)
            self.assertNotIn('dd_casual', h2h)

    async def test_quit_summary_before_agreement(self):
        await self.check_friend_summary(('QUIT', 'QUIT_ON'), 'away')

    async def test_finished_summary_before_agreement(self):
        await self.check_friend_summary(('FINISHED', 'FINISHED'), 'home')

    async def test_friendly_quit_is_one_unpaid_no_contest(self):
        await self.check_friend_summary(('FRIENDLY_QUIT', 'FRIENDLY_QUIT_ON'), None)

    async def check_friend_summary(self, outcomes, winner):
        home, away, match_id, controls = await self.connected_friend_game()
        # The guest's game UUID can differ from the pairing match ID.
        game_uuid = str(UUID(int=123))
        finished = outcomes[0] == 'FINISHED'
        innings = 3 if finished else 1
        runs = int(finished)
        winning_team = {'home': 'Club 100', 'away': 'Club 200', None: ''}[winner]

        async def summary(client):
            reply = await client.request('arena_game.summary', {'uuid': game_uuid})
            return reply.find('./response/arena_game_summary')

        async def grant(client, stamp):
            body = struct.pack('<IIQ', 1, 2, stamp) + bytes(22)
            await client.send('olUniversalProfileXPGrantMultipleEvent', body)
            await client.receive('olUniversalProfileXPGrantEventResponse')

        early = []
        for client, (control, cfg), outcome in zip((home, away), controls, outcomes):
            record = score(outcome, home=runs, scheduled=3, home_outs=9 if finished else 0,
                           away_outs=9 if finished else 0)
            record['log'] = ''.join(inning(i, half('Club 200'), half('Club 100', int(i == 3), int(i == 3)))
                                    for i in range(1, innings + 1))
            body = score_bytes(record, game_type='ARENA', game_id=game_uuid, sub_mode=2,
                               players=(home.account_id, away.account_id), teams=(ol.DD_TEAM_ID,) * 2)
            await control.send('olGameScoreInfo', bytes.fromhex(match_id) + body)
            await control.request('player.get_friend_list', {})
            self.assertEqual(cfg.game_control.matches[match_id]['score']['outcome'], outcome)
            if winner is None:
                await grant(client, 1000)
            early.append(await summary(client))
            state = client.server.load_state(migrate_team=False)
            self.assertNotIn(match_id, state.get('h2h', {}).get('matches', {}))
        for control, _ in controls:
            await control.close()

        for client, side, before, outcome in zip((home, away), ('home', 'away'), early, outcomes):
            h2h = await self.settled_history(client, match_id)
            receipt = h2h['matches'][match_id]
            self.assertEqual(receipt['report']['reason'], outcome.lower())
            self.assertEqual(receipt['settlement']['status'], 'agreed')
            self.assertEqual(receipt['settlement']['winner'], winner or 'none')
            for phase, box in (('before', before), ('after', await summary(client))):
                with self.subTest(side=side, phase=phase):
                    game = box.find('game')
                    self.assertEqual(box.get('game_type'), 'DD Friend')
                    self.assertEqual(game.get('innings'), str(innings))
                    self.assertEqual(game.get('home_runs'), str(runs))
                    for team, club, owner in (('home', 'Club 100', 'HomeCopy'), ('away', 'Club 200', 'AwayCopy')):
                        row = box.find(team + '_team')
                        self.assertEqual((row.get('name'), row.get('owner_name'), row.get('id')),
                                         (club, owner, str(ol.DD_TEAM_ID)))
                        self.assertEqual(game.get(team + '_full_id'), owner)
                        self.assertEqual(row.get('rating_change'), '0')
                    self.assertEqual(box.get('winning_team'), winning_team)
                    self.assertEqual(box.get('home_won'), str(int(winner == 'home')))
                    self.assertEqual(box.get('is_winning_team'), str(side == winner).lower())
                    self.assertEqual(box.get('wins'), str(int(side == winner)))
                    self.assertEqual(box.get('losses'), str(int(winner is not None and side != winner)))
            if winner is None:
                self.assertEqual(h2h[FRIEND_MODE], {'no_contest': 1})
                self.assertFalse(receipt['friend_game_credit'])
                self.assertNotIn(match_id, h2h.get('casual_pending_xp', {}))
                self.assertFalse(client.server.h2h_record_result({'match_id': match_id}))
                await grant(client, 1001)
                await grant(client, 1001)
                state = client.server.load_state(migrate_team=False)
                self.assertEqual(state['h2h'][FRIEND_MODE], {'no_contest': 1})
                self.assertNotIn('rated', state['h2h'])
                self.assertEqual(state['profile'].get('xp', 0), 0)
                self.assertNotIn('gameplay_tickets', state['h2h']['matches'][match_id])
                with self.subTest(side=side, phase='log'):
                    self.assertTrue(any('friendly quit' in line and 'no rewards' in line for line in client.logs))

    def install_squad(self, server, cfg, first):
        def snapshot(value):
            ids = list(range(value, value + 26))
            return dict(version=1, roster={'lineup': [[item, slot] for slot, item in enumerate(ids[:9], 1)],
                                          'bench': ids[9:13], 'starters': ids[13:18], 'relief': ids[18:]},
                        team={'name': f'Club {value}'}, captains=[0, 0], levels=[0] * 26, view_sha256='a' * 64)

        def bind(own, peer, role, peer_id, mode, stadium):
            def view(name):
                return f'<response><arena_team name="{name}"/></response>'

            own_name, peer_name = own['team']['name'], peer['team']['name']
            home_name, away_name = (own_name, peer_name) if role == 'host' else (peer_name, own_name)
            teams = {}
            for side, name in (('home', home_name), ('away', away_name)):
                local = side == pm.side_of(role)
                teams[side] = dict(name=name, location='', id=ol.DD_TEAM_ID, primary_hue=0,
                                   primary_saturation=0, primary_brightness=0,
                                   owner_id=server.ACCOUNT_ID if local else peer_id,
                                   owner_name=server.USER_NAME if local else '')
            return server.DDMatch(peer_id, view(own_name), view(peer_name), '<response/>',
                                  role, (), teams, mode, stadium_id=stadium)

        cfg.dd_freeze = lambda: (snapshot(first), snapshot(first))
        cfg.dd_restore = lambda value: value
        cfg.dd_bind = bind
