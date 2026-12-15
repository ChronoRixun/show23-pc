# In-game head-to-head for the local server: stage S2 of reports/online/pvp-desk/in-game-match-plan.md.
#
# When the game searches for an opponent (Play Now -> Online Rated sends olChallengeRequestMatchH2H),
# the local server holds the search screen with one olChallengeMatchingStatus, asks the pairing
# service (tools/pvp-service) for an opponent and, once paired, sends the game a reader-complete
# olChallengeMatchResult ("Opponent Found!"). A cancel (olChallengeCancelRequest) or a closed
# connection deletes the pairing game.
#
# Stage S3 (reports/online/pvp-desk/in-game-s3.md): before the MatchResult goes out, the match is
# published as a fixture on GET /__pvp/fixture (the server's loopback web port; FixtureBoard below).
# A runtime started with --show23-pvp polls it and takes the match over. The server waits up to
# the role's fixture wait for the runtime to take it, then sends the MatchResult either way.
#
# Stage S5 (c2-s5.md): the fixture is {match_id, role, control, relay {host, port, credential},
# expires_in}. The pairing service hands each side a relay credential; the runtime's tunnel carries
# the game's head-to-head datagrams through the service's relay (protocol 3). Nobody learns the
# other copy's address: the game is told the peer is VIRTUAL_PEER, which the runtime maps to its
# own tunnel. (Until S5 the peer's loopback address travelled in the pairing settings, a test-only
# stopgap; it is gone.)
#
# olserver.py loads this file for the installed runtime configuration or a development pairing service;
# it is standard library only. Layouts (image offsets in the prepared CUSA35521 1.00 ELF):
#   H2H request, writer 0x16b1170 after the ticket (base writer 0x16b1ff0): 90 bytes of fixed fields
#     (team id at +46 and +82, starting pitcher at +86), the packed settings record (writer 0xb05fa0,
#     170 bytes) and a tail (0xa6f0f0).
#   MatchResult, reader 0x16b7120: success u8, u64, five u32, id16, vec(opponent row), descriptor.
#   Opponent row, reader 0x16b73b0: u64, u32, u32, str, settings record (reader 0xb062d0).
#   Descriptor, reader 0x16b4910 / 0x16adeb0: endpoint (18 bytes, 0x16ea2c0), id16, u64, u32, id16,
#     vec(pair of str), id16, ticket-shaped subrecord (0x16a8000), 64 raw bytes.
# Consumer 0xb79400 copies the first row's u64 low word and both u32s into the match context; with
# no row it uses 0 / 0xffffffff / 0xffffffff.
import asyncio
import base64
import copy
import hashlib
import hmac
import http.client
import io
import json
import os
import random
import re
import secrets
import socket
import ssl
import struct
import tempfile
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import urlencode
from uuid import UUID

RECORD_SIZE = 170
H2H_FIXED = 90                   # fixed fields between the ticket and the settings record
TEAM_AT, TEAM2_AT, PITCHER_AT, RATING_AT = 46, 82, 86, 33   # offsets in the fixed fields
MODE_FLAGS_AT = 41
COOP_CONTEXT_AT = 66
DEFAULT_MODES = ('online_rated', 'dd_casual')
FRIEND_MODE = 'dd_friend'
RANKED_MODE = 'ranked_seasons'
EVENT_MODE = 'events'
BR_MODE = 'battle_royale'
DD_MODES = ('dd_casual', FRIEND_MODE, RANKED_MODE, EVENT_MODE, BR_MODE)
UNKNOWN_ID = 0xffffffff          # what 0xb79400 uses when the result has no opponent row
LOCAL_ACCOUNT_ID = 0x0123456789abcdef
TITLE, VERSION = 'CUSA35521', '01.00'
H2H_PORT = 3450                  # the game's head-to-head UDP port in both roles
VIRTUAL_PEER = '127.77.77.77'    # the peer as the game knows it (show23_versus_rule.h VirtualPeer)
SEARCH_HEARTBEAT, SEARCH_LIST = 5.0, 5.0
# The joiner needs the host's next search heartbeat plus time for the relay setup.
FIXTURE_WAIT_JOIN = SEARCH_HEARTBEAT + 5.0
FIXTURE_WAIT_HOST = 8.0
FIXTURE_LIFETIME = 300           # seconds a fixture stays valid for the runtime
DD_EXCHANGE_WAIT = 45.0          # seconds the two local servers have to exchange their frozen squads
DD_EXCHANGE_POLL, DD_EXCHANGE_POLL_MISSED = 2.0, 4.0
DD_EXCHANGE_RETRY, DD_EXCHANGE_RETRY_MAX = 1.0, 4.0
# Squad calls don't refresh the pairing game's idle timer.
DD_EXCHANGE_HEARTBEAT = 15.0
DD_CONFIRM_WAIT = 20.0
PVP_ABANDON_SECONDS = 600
PVP_ABANDON_CHECK_SECONDS = 10.0
PVP_ABANDONED_MESSAGE = 'Your online game stopped responding. Press Stop to leave; nothing is recorded.'
MODE_LABELS = {'online_rated': 'Online Rated', 'dd_casual': 'DD Casual', RANKED_MODE: 'DD Ranked',
               EVENT_MODE: 'DD Events', BR_MODE: 'Battle Royale', FRIEND_MODE: 'DD Friend'}


# ---------------------------------------------------------------- wire helpers (little-endian)
def u8(v):
    return struct.pack('<B', v & 0xff)


def u16(v):
    return struct.pack('<H', v & 0xffff)


def u32(v):
    return struct.pack('<I', v & 0xffffffff)


def u64(v):
    return struct.pack('<Q', v & 0xffffffffffffffff)


def string(text):
    """u32 length and, if not empty, the length again as a base-128 varint, then the bytes."""
    data = text.encode('utf-8') if isinstance(text, str) else bytes(text)
    out = bytearray(u32(len(data)))
    if data:
        n = len(data)
        while n > 0x7f:
            out.append((n & 0x7f) | 0x80)
            n >>= 7
        out.append(n)
        out += data
    return bytes(out)


def blob(data):
    return u32(len(data)) + bytes(data)


class _Reader:
    def __init__(self, data):
        self.d, self.p = data, 0

    def take(self, n):
        if len(self.d) - self.p < n:
            raise ValueError(f'short read at {self.p}: want {n}, have {len(self.d) - self.p}')
        out = self.d[self.p:self.p + n]
        self.p += n
        return out

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def u64(self):
        return struct.unpack('<Q', self.take(8))[0]

    def string(self):
        n = self.u32()
        if n == 0:
            return ''
        m, shift = 0, 0
        while True:
            c = self.take(1)[0]
            m |= (c & 0x7f) << shift
            shift += 7
            if not c & 0x80:
                break
            if shift >= 35:
                raise ValueError('unterminated string length')
        if m != n:
            raise ValueError('mismatched string lengths')
        return self.take(m).decode('utf-8', 'replace')

    def blob(self):
        return self.take(self.u32())

    def raw_string(self):
        start = self.p
        self.string()
        return self.d[start:self.p]


# ---------------------------------------------------------------- the search request
def record_ok(record):
    """The packed settings record as 0xb05fa0 writes it: count bytes 20, 20, 5, 7, a u32, 5, 7, a u32."""
    if len(record) != RECORD_SIZE:
        return False
    return (record[0] == 20 and record[41] == 20 and record[62] == 5 and record[83] == 7
            and record[116] == 5 and record[137] == 7)


def h2h_mode_key(fixed, tail, menu_mode=None):
    """Use corroborated mode markers and give other shapes a stable signature."""
    flags = fixed[MODE_FLAGS_AT:MODE_FLAGS_AT + 2]
    rated = bool(fixed[RATING_AT])
    marker = tail[0] if tail else None
    if menu_mode == 'coop' or any(fixed[COOP_CONTEXT_AT:TEAM2_AT]):
        return 'coop'
    # The selector includes the 32-bit argument after the flag byte.
    selector = fixed[MODE_FLAGS_AT:TEAM_AT]
    if selector == bytes(5) and rated and marker == 0:
        return 'online_rated'
    if selector == b'\x06\0\0\0\0' and marker == 3 and menu_mode == RANKED_MODE:
        return RANKED_MODE
    # Native Events supplies Arena submode 9 and the same trailer marker as the other Arena paths.
    # The rating is a separate input. It must not make a legitimate Event with a zero low byte fail.
    if selector == b'\x06\x09\0\0\0' and marker == 3 and menu_mode == EVENT_MODE:
        return EVENT_MODE
    if selector == b'\x06\x07\0\0\0' and marker == 3 and menu_mode == BR_MODE:
        return BR_MODE
    if menu_mode == 'unknown':
        return 'unknown'
    if selector == b'\x06\x01\0\0\0' and not rated and marker == 3 and menu_mode == 'dd_casual':
        return 'dd_casual'
    # The signature uses only flags, rating presence (not its value), and the first byte
    # after the settings record. Team, pitcher, stadium, difficulty and settings vary per player.
    marker_text = 'xx' if marker is None else f'{marker:02x}'
    return f'unknown-{flags.hex()}-{int(rated)}-{marker_text}'


def is_pairing_mode_key(mode):
    return isinstance(mode, str) and mode in ('online_rated', *DD_MODES)


def parse_h2h(body, menu_mode=None, *, invite=False):
    """olChallengeRequestMatchH2H: ticket, fixed fields, settings record, tail."""
    if invite and len(body) > 16384:
        raise ValueError('friend search exceeds the size limit')
    r = _Reader(body)
    ticket = {'ids': (r.u64(), r.u64()), 'name': r.string(), 'expiry': r.string()}
    r.take(16)
    r.blob()
    r.blob()
    start = r.p
    if len(body) < start + H2H_FIXED + RECORD_SIZE:
        raise ValueError(f'{len(body)} bytes: too short for the fixed fields and the settings record')
    fixed = body[start:start + H2H_FIXED]
    record = body[start + H2H_FIXED:start + H2H_FIXED + RECORD_SIZE]
    if not record_ok(record):
        raise ValueError('settings record not where expected: ' + record[:8].hex(' '))
    # Online Rated writes the team id at both places. DD modes use the first field differently.
    team, = struct.unpack_from('<I', fixed, TEAM2_AT)
    team2, = struct.unpack_from('<I', fixed, TEAM_AT)
    pitcher, = struct.unpack_from('<I', fixed, PITCHER_AT)
    tail = body[start + H2H_FIXED + RECORD_SIZE:]
    result = {'ticket': ticket, 'ticket_size': start, 'fixed': fixed, 'team': team, 'team2': team2,
              'pitcher': pitcher, 'rating': fixed[RATING_AT], 'record': record,
              'tail': tail, 'mode': h2h_mode_key(fixed, tail, menu_mode)}
    if invite:
        # The Invite writer appends two IDs and UUID text after the common 49-byte trailer.
        trailer = _Reader(tail)
        common = trailer.take(49)
        ids = trailer.u64(), trailer.u64()
        text = trailer.string()
        if len(text) > 48 or trailer.p != len(tail):
            raise ValueError('invalid friend search trailer')
        key = UUID(text).hex
        friend = fixed[MODE_FLAGS_AT] == 6 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT])
        result.update(tail=common, mode=FRIEND_MODE if friend else 'unknown', ids=ids, key=key)
    return result


class ArenaMenuContext:
    """Per-connection evidence for the Arena 1v1 menu paths."""
    WINDOW = 120
    SEQUENCE = ('arena_team.view', 'arena_buy_stadiums.unlocked_stadiums2',
                'player.set_player_settings',
                'olUniversalProfileChallengeOptionEvent', 'playnow_settings.view', 'player.get_block_list')
    HUB_RETURN = ('textures.screen', 'arena_home.panels')

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.step = 0
        self.deadline = 0.0
        self.blocker = None
        self.ranked_check_until = 0.0
        self.hub_return = ()  # remaining hub requests needed to clear a cancelled mode

    def observe(self, name, params=''):
        blocker = None
        if name.startswith('arena_events.') or name == 'arena_squad.delete_event':
            blocker = EVENT_MODE
        elif name.startswith('arena_gauntlet.') or name in ('arena_squad.view_picks', 'arena_squad.pick_card',
                                                            'arena_squad.view_rewards', 'arena_squad.delete_gauntlet'):
            blocker = BR_MODE
        elif name.startswith('arena_season.') or name == 'arena_squad.content_season_check':
            blocker = self.blocker if self.blocker in ('ranked_seasons', 'coop') else 'unknown'
        elif name.startswith(('arena_coop.', 'olMatchSessionCoOp')) or name == 'olChallengeRequestMatchCoop':
            blocker = 'coop'

        if name in ('arena_team.view', 'textures.screen', 'playnow_settings.view', 'arena_season.view',
                    'arena_squad.view_lineup'):
            try:
                args = json.loads(params)
            except (ValueError, RecursionError):
                args = None
            if name == 'arena_season.view':
                # Only the explicit solo selector can arm Ranked admission.
                flag = args.get('is_coop') if isinstance(args, dict) else None
                if type(flag) in (bool, int, str) and flag in (0, 1, '0', '1'):
                    blocker = 'coop' if int(flag) else RANKED_MODE
                else:
                    blocker = 'unknown'
            elif name == 'arena_squad.view_lineup':
                if isinstance(args, dict) and str(args.get('squad_type')) == '1':
                    blocker = BR_MODE
            elif not isinstance(args, dict):
                self.step = 0
                self.hub_return = ()
                return
            elif name == 'textures.screen' and args.get('screen') == 'CoOpLobby':
                blocker = 'coop'
            elif (name == 'textures.screen' and args.get('screen') == 'dd_NavDiamondDynasty'
                  and self.blocker in (EVENT_MODE, BR_MODE) and self.step <= 1):
                self.hub_return = ('arena_home.panels',)
                self.deadline = self.clock() + self.WINDOW
                return
            elif ((name == 'textures.screen' and args.get('screen') != 'dd_NavDiamondDynasty')
                  or (name == 'arena_team.view' and (type(args.get('squad_type')) is not int
                                                    or args['squad_type'] != 0))
                  or (name == 'playnow_settings.view' and args.get('type') != 'GLOBAL')):
                self.step = 0
                self.hub_return = ()
                return
        if blocker is not None:
            self.ranked_check_until = (self.clock() + self.WINDOW
                                       if name == 'arena_squad.content_season_check' and blocker == RANKED_MODE
                                       else 0.0)
            self.blocker = blocker
            self.step = 0
            self.hub_return = ()
            return
        if name not in self.SEQUENCE and name not in self.HUB_RETURN:
            return

        now = self.clock()
        if now >= self.deadline:
            self.step = 0
            self.hub_return = ()
        if self.hub_return:
            if name == self.hub_return[0]:
                self.hub_return = self.hub_return[1:]
                if not self.hub_return:
                    self.blocker = None
                return
            self.hub_return = ()
        # DD hub refreshes may arrive while the broadcast options are open,
        # or be absent entirely if the player advances quickly.
        if name in self.HUB_RETURN:
            return
        if name == self.SEQUENCE[0]:
            self.step = 1
            self.deadline = now + self.WINDOW
        elif 0 < self.step < len(self.SEQUENCE) and name == self.SEQUENCE[self.step]:
            self.step += 1
        elif name != 'player.get_block_list':
            self.step = 0

    def take(self):
        mode = self.blocker
        if mode is None and self.step == len(self.SEQUENCE) and self.clock() < self.deadline:
            mode = 'dd_casual'
        self.step = 0
        self.hub_return = ()
        return mode

    def cancel(self):
        self.step = 0
        self.ranked_check_until = 0.0
        if self.blocker is not None:
            self.deadline = self.clock() + self.WINDOW
            self.hub_return = self.HUB_RETURN


# ---------------------------------------------------------------- the match result
def endpoint(address, port):
    """18 bytes: IPv4 in socket order, ff ff, ten zero bytes (two u64 words), port in network order."""
    octets = bytes(int(part) for part in address.split('.'))
    if len(octets) != 4:
        raise ValueError(f'not an IPv4 address: {address}')
    return octets + b'\xff\xff' + bytes(10) + struct.pack('>H', port)


def descriptor(end_point, session_id, ticket, value64=0, value32=0, second_id=bytes(16),
               pairs=(), third_id=bytes(16), raw=bytes(64)):
    """The session descriptor; ``ticket`` is a ticket-shaped subrecord as the server writes one."""
    assert len(end_point) == 18 and len(session_id) == 16 and len(second_id) == 16
    assert len(third_id) == 16 and len(raw) == 64
    out = bytearray(end_point + session_id + u64(value64) + u32(value32) + second_id + u32(len(pairs)))
    for key, value in pairs:
        out += string(key) + string(value)
    return bytes(out + third_id + ticket + raw)


def opponent_row(player_id, first, second, name, record):
    if not record_ok(record):
        raise ValueError('opponent row needs a 170-byte settings record')
    return u64(player_id) + u32(first) + u32(second) + string(name) + bytes(record)


def match_result(success, match_id, values, result_id, rows, session):
    """olChallengeMatchResult body (reader 0x16b7120)."""
    assert len(values) == 5 and len(result_id) == 16
    out = bytearray(u8(1 if success else 0) + u64(match_id))
    for v in values:
        out += u32(v)
    out += result_id + u32(len(rows))
    for row in rows:
        out += row
    return bytes(out + session)


def pseudonym(game_id, role):
    """A stable opponent id for the row, derived from the pairing game: never the shared local id."""
    value = int.from_bytes(hashlib.sha256(f'{game_id}:{role}'.encode()).digest()[:8], 'little')
    value &= 0x7fffffffffffffff
    return value ^ 1 if value in (0, LOCAL_ACCOUNT_ID) else value


# ---------------------------------------------------------------- game control (option C2)
# reports/online/pvp-desk/c2-round1.md. With OLSERVER_H2H_CONTROL=stock the match descriptor points
# at this server's own TLS port, so the game's stock JoinMatch opens its game-control stream here
# and sends olGameRequestSession (the descriptor). The answer is what JoinMatch needs to finish by
# itself:
#   olGameSession (reader 0x16ae530): endpoint (18 bytes), u32 passed to the RDP connect, four
#     blobs. The game clears its 15 s control timer, makes its RDP manager and (as joiner) connects
#     the UDP leg to the endpoint; the runtime (--show23-pvp) turns that leg into the direct one.
#   olGameSessionPlayerAnnounce x2 (reader 0x16afda0, writer 0x16afc90): id16 (must equal the
#     descriptor's session id, netmgr +0xa8), slot u32, player u64, three strings, operation u8
#     (0 add). The first string is the platform ("PS4", "PS5", "NSW", "MLBWEB", ...) and the third
#     the display name: 0xb08080 builds the player's shown identity with 0x16eb570(third, first),
#     the name followed by the platform's icon markup (" ^b53^" ...) (c2-round2.md). The JoinMatch callback 0xb76950 adds one 0x38-byte participant per player id;
#     JoinMatch is done when their count equals the expected count (two) and the leg is connected.
#     Start begin (0xb756e0) puts the participant whose id equals the context's u32 at +0xc (the
#     MatchResult u64's low word: the pairing host) in the first online slot, the other in the
#     second, so the announced ids are the low words of the pseudonyms.
CONTROL_BYPASS, CONTROL_STOCK = 'bypass', 'stock'
HOST_SLOT, JOIN_SLOT = 0, 1


def player_word(game_id, role):
    """The announced player id: the low 32 bits of the role's pseudonym (Start compares the
    participants with the MatchResult u64's low word), never 0."""
    return (pseudonym(game_id, role) & 0xffffffff) or 1


def game_session(end_point, value32=0, blobs=(b'', b'', b'', b'')):
    """olGameSession body (reader 0x16ae530)."""
    assert len(end_point) == 18 and len(blobs) == 4
    return bytes(end_point + u32(value32) + b''.join(blob(b) for b in blobs))


ANNOUNCE_PLATFORM = 'PS4'      # the 1.00 client is the PS4 title (CUSA35521)


def player_announce(session_id, slot, player, first='', second='', third='', operation=0):
    """olGameSessionPlayerAnnounce body (reader 0x16afda0, writer 0x16afc90)."""
    assert len(session_id) == 16
    return bytes(session_id + u32(slot) + u64(player) + string(first) + string(second)
                 + string(third) + u8(operation))


def parse_game_request(body):
    """olGameRequestSession (and its three siblings): the descriptor the game was given. Returns
    {'endpoint': (address, port), 'session_id': 16 bytes}; the rest is not needed."""
    if len(body) < 34:
        raise ValueError(f'{len(body)} bytes: too short for a descriptor')
    word0, word1 = struct.unpack_from('<QQ', body, 0)
    if (word0 >> 32) != 0xffff or word1 != 0:
        raise ValueError('descriptor endpoint is not IPv4')
    address = '.'.join(str(b) for b in body[0:4])
    port, = struct.unpack_from('>H', body, 16)
    return {'endpoint': (address, port), 'session_id': bytes(body[18:34])}


class GameControlBoard:
    """The matches this server paired with OLSERVER_H2H_CONTROL=stock, by pairing game id, so that
    the game-control connection (a separate TLS connection from the same game) can answer them."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.matches = {}
        self.casual_xp_match = None
        self.active_match_id = None
        self.abandoned = None
        self.abandoned_xp_match = None

    def register(self, game_id, role, own_name, peer_name, lifetime=FIXTURE_LIFETIME * 4, owner=None,
                 casual=None, participants=None):
        if role not in ('host', 'join'):
            raise ValueError('a match needs role host or join')
        now = self.clock()
        self.matches = {k: v for k, v in self.matches.items() if v['until'] > now}
        host_name, join_name = (own_name, peer_name) if role == 'host' else (peer_name, own_name)
        self.matches[game_id] = {'role': role, 'peer': VIRTUAL_PEER, 'port': H2H_PORT,
                                 'until': now + lifetime,
                                 'owner': owner, 'casual': casual, 'game': getattr(owner, 'game', None),
                                 'started': False, 'control_ended': False, 'closed': False,
                                 'release_handle': None, 'last_progress': None, 'abandoned': False,
                                 'names': {'host': host_name, 'join': join_name},
                                 'participants': participants}

    def answers(self, name, body):
        """(list of (message, payload, what), note) for one olGameRequest*Session."""
        if name != 'olGameRequestSession':
            return [], f'{name} is not the 1v1 request; no answer'
        try:
            request = parse_game_request(body)
        except ValueError as error:
            return [('olGameSessionDenied', string('local server: request not understood'),
                     'olGameSessionDenied (request not understood)')], f'request not understood ({error})'
        sid = request['session_id']
        match = self.matches.get(sid.hex())
        if match is None or match['until'] <= self.clock() or match['control_ended'] or match['abandoned']:
            return [('olGameSessionDenied', string('local server: no such match'),
                     'olGameSessionDenied (unknown match)')], f'no match {sid.hex()[:8]} on this server'
        game_id = sid.hex()
        fixture = match['casual']
        if (getattr(fixture, 'mode', None) == EVENT_MODE and not match['started']
                and not match['owner'].cfg.event_current(fixture.event_id, fixture.event_week)):
            return [('olGameSessionDenied', string('The Event week has ended'),
                     'olGameSessionDenied (Event week ended)')], 'Event week ended'
        br_run = getattr(match['casual'], 'br_run', None)
        if br_run is not None and not match['started'] and not match['owner'].cfg.br_run_open(br_run):
            return [('olGameSessionDenied', string('Battle Royale entry closed'),
                     'olGameSessionDenied (Battle Royale entry closed)')], 'Battle Royale entry closed'
        if not match['started']:
            match['started'] = True
            match['last_progress'] = self.clock()
            self.active_match_id = game_id
            self.abandoned = self.abandoned_xp_match = None
        if match['casual'] is not None:
            self.casual_xp_match = (game_id, None)
            if getattr(match['casual'], 'mode', None) == EVENT_MODE:
                match['owner'].event_post_game_match = game_id
        else:
            self.casual_xp_match = None
        # The joiner's leg goes to VIRTUAL_PEER, which its runtime's head-to-head socket rule sends
        # into the relay tunnel; a host does not connect (its runtime installs the listener).
        session = game_session(endpoint(match['peer'], match['port']))
        out = [('olGameSession', session,
                f'olGameSession (role {match["role"]}, endpoint {match["peer"]}:{match["port"]}, '
                f'{len(session)} bytes)')]
        ids = match.get('participants')
        for role, slot in (('host', HOST_SLOT), ('join', JOIN_SLOT)):
            player = ids[role] & 0xffffffff if ids is not None else player_word(game_id, role)
            body_out = player_announce(sid, slot, player, ANNOUNCE_PLATFORM, '', match['names'][role])
            out.append(('olGameSessionPlayerAnnounce', body_out,
                        f'olGameSessionPlayerAnnounce ({role}, slot {slot}, player {player:#010x}, '
                        f'{match["names"][role]}, {len(body_out)} bytes)'))
        return out, f'match {game_id[:8]} as {match["role"]}'


    def match_status(self):
        return dict(self.abandoned) if self.abandoned else {'state': 'none'}

    def xp_abandoned(self, match_id=None):
        if match_id is not None:
            return self.matches.get(match_id, {}).get('abandoned', False)
        return self.abandoned_xp_match is not None

    def score_progress(self, match_id, body):
        match = self.matches.get(match_id)
        if match is None or len(body) <= 16 or body[:16].hex() != match_id:
            return False
        self.check_progress(match_id)
        if match['abandoned'] or match['control_ended']:
            return False
        match['last_progress'] = self.clock()
        return True

    def check_progress(self, match_id):
        match = self.matches.get(match_id)
        if (match is None or match['control_ended'] or match['abandoned'] or match['last_progress'] is None
                or self.clock() - match['last_progress'] < PVP_ABANDON_SECONDS
                or (match.get('score') or {}).get('outcome') in END_REASONS):
            return False
        match['abandoned'] = True
        owner = match['owner']
        if owner is not None and not owner.cfg.shutting_down:
            mode = getattr(match['casual'], 'mode', 'online_rated')
            label = MODE_LABELS[mode]
            if match_id == self.active_match_id:
                self.abandoned = {'state': 'abandoned', 'mode': mode, 'label': label,
                                  'match': match_id[:8], 'since': int(time.time()), 'message': PVP_ABANDONED_MESSAGE}
                self.abandoned_xp_match = match_id
            owner.log(f'{label} match {match_id[:8]} abandoned: no game result for '
                      f'{PVP_ABANDON_SECONDS / 60:g} min; nothing recorded')
        return True

    async def game_over(self, match_id, record):
        """The game closed the match's game-control stream; ``record`` is the last decoded score
        record it sent on it (or None). The pairing Matcher that found the match settles it."""
        match = self.matches.get(match_id or '')
        owner = match.get('owner') if match else None
        if owner is not None and not match['control_ended']:
            self.check_progress(match_id)
            match['control_ended'] = True
            if self.casual_id() == match_id:
                self.casual_xp_match = (match_id, self.clock() + SETTLE_WAIT)
            await owner.game_over(match_id, match['role'], record, casual=match['casual'], game=match['game'])

    def casual_id(self):
        if self.casual_xp_match is None:
            return None
        match_id, deadline = self.casual_xp_match
        if deadline is not None and self.clock() >= deadline:
            self.casual_xp_match = None
            return None
        return match_id

    def friend_summary_winner(self, match_id):
        """Display only. Use the validated local result while the two reports are settling."""
        match = self.matches[match_id]
        if match['abandoned'] or getattr(match['casual'], 'mode', None) != FRIEND_MODE:
            return None
        side = side_of(match['role'])
        # Use the same completion check as the report if a peer leaves after the last out.
        report = result_report(match.get('score'), side)
        if report is None:
            return None
        if report['reason'] == 'quit':
            return 'away' if side == 'home' else 'home'
        if report['reason'] == 'quit_on':
            return side
        if report['reason'] == 'finished' and report['home_score'] != report['away_score']:
            return 'home' if report['home_score'] > report['away_score'] else 'away'
        return None

    def event_pending(self, event_id, run_id):
        return self.entry_pending(event_run=run_id, event_id=event_id)

    def entry_pending(self, **entry):
        now = self.clock()
        for game_id, fixture in self.matches.items():
            match = fixture['casual']
            if (all(getattr(match, key, None) == value for key, value in entry.items())
                    and fixture['started'] and not fixture['abandoned'] and fixture['until'] > now
                    and game_id not in fixture['owner'].settled):
                return True
        return False


GAME_CONTROL = GameControlBoard()


# ---------------------------------------------------------------- settlement (S4)
# reports/online/pvp-desk/c2-s4.md. The game's final olGameScoreInfo record (decoded by olserver's
# decode_summary_record: the upload codec 0xb33620 after the 16-byte session id) says how the match
# ended from this copy's point of view ("outcome": the end-reason names at 0x2416118) and the score.
# Each server reports it to the pairing service, which settles the match (tools/pvp-service,
# settlement.py); the server then keeps the settled result once per match id in its own records.
END_REASONS = {
    'FINISHED': 'finished', 'QUIT_ON': 'quit_on', 'QUIT': 'quit', 'DISCONNECTED_ON': 'disconnected_on',
    'DIVERGENCE': 'divergence', 'FORFEIT_ON': 'forfeit_on', 'FORFEIT': 'forfeit',
    'FRIENDLY_QUIT': 'friendly_quit', 'FRIENDLY_QUIT_ON': 'friendly_quit_on', 'CONCEDE': 'concede',
    'CONCEDE_ON': 'concede_on', 'SURRENDERED': 'surrendered',
}
SETTLE_WAIT = 60.0        # seconds a reporter waits for the other side's report
SETTLE_SINGLE_WAIT = 20.0  # ... when its own report already settles the match (a leaver)
SETTLE_POLL = 2.0
SETTLE_LINGER = 6.0       # seconds before deleting a settled pairing game (the peer's next poll)
POSTGAME_LINGER = 45.0
PEER_DEPARTURE_REASONS = ('quit_on', 'forfeit_on', 'concede_on', 'disconnected_on')


def side_of(role):
    """The pairing host plays home (side 0), the joiner away (in-game-s3.md)."""
    return 'home' if role == 'host' else 'away'


def completed_score(record):
    """Require exact outs on both sides before treating a departure as a played result."""
    scheduled = record.get('scheduled')
    outs = record.get('pitching_outs', {})
    top, bottom = outs.get('home'), outs.get('away')
    if (type(scheduled) is not int or not 1 <= scheduled <= 99
            or type(top) is not int or type(bottom) is not int):
        return False
    if top < scheduled * 3 or top % 3 or not top - 3 <= bottom <= top:
        return False
    home, away = (record['totals'][side]['runs'] for side in ('home', 'away'))
    # Equal outs with an away lead could also mean a lead taken before the first out in extras.
    return home > away or (away > home and bottom == top
                           and record.get('full_line_score_innings') == top // 3)


def result_report(record, side):
    """The pairing service's result body for a decoded final record, or None when the record does
    not say how the match ended (an earlier record of a copy that vanished)."""
    if not record:
        return None
    reason = END_REASONS.get(record.get('outcome', ''))
    if reason is None:
        return None
    if reason in PEER_DEPARTURE_REASONS and completed_score(record):
        reason = 'finished'
    totals = record.get('totals', {})
    runs = {s: max(0, min(999, int(totals.get(s, {}).get('runs', 0)))) for s in ('home', 'away')}
    # Both peers report the scheduled length for settlement, including games that went to extras.
    return {'home_score': runs['home'], 'away_score': runs['away'],
            'innings': max(0, min(99, int(record.get('scheduled', 0)))), 'reason': reason, 'side': side}


def single_result_ready(settlement, *, allow_legacy=False):
    """Whether a single report can affect local progression."""
    if settlement.get('decided_by') in PEER_DEPARTURE_REASONS:
        return settlement.get('final') is True and settlement.get('peer_inactive') is True
    return settlement.get('final') is True or (allow_legacy and 'final' not in settlement)


def own_outcome(settlement, side):
    """win / loss / tie / no_contest for this side from a settled status, else the status."""
    status = settlement.get('status')
    if status in ('agreed', 'single'):
        winner = settlement.get('winner')
        if winner == 'tie':
            return 'tie'
        if winner == 'none':
            return 'no_contest'
        if winner in ('home', 'away'):
            return 'win' if winner == side else 'loss'
    return 'disputed' if status == 'disputed' else 'unconfirmed'


# ---------------------------------------------------------------- pairing settings
def search_settings(req):
    """What this player tells the pairing service; strings are cut to the service's 128 characters.
    No address: the game's traffic goes through the service's relay (S5)."""
    record = req['record'].hex()
    settings = {'v': 1, 'mode': 'h2h', 'kind': req['fixed'][:8].hex(), 'team': req['team'],
                'pitcher': req['pitcher'], 'record': [record[i:i + 128] for i in range(0, len(record), 128)]}
    # Native Casual puts the selected park at +46. The team stays in its own +82 lane.
    stadium_id = req.get('team2')
    if req.get('mode') == 'dd_casual' and type(stadium_id) is int and 0 <= stadium_id <= 255:
        settings['stadium_id'] = stadium_id
    elif req.get('mode') == FRIEND_MODE:
        settings.update(mode=FRIEND_MODE, account=str(req['participants'][req['friend_role']]),
                        stadium_id=stadium_id if type(stadium_id) is int and 0 <= stadium_id <= 255 else 0)
    return settings


def loopback_host(text):
    parts = text.split('.') if isinstance(text, str) else []
    if len(parts) != 4 or not all(p.isdigit() and len(p) <= 3 and (p == '0' or p[0] != '0') for p in parts):
        return False
    octets = [int(p) for p in parts]
    return octets[0] == 127 and all(o <= 255 for o in octets) and octets[3] not in (0, 255)


def ipv4_literal(text):
    """The four octets of a strict dotted quad (no signs, spaces or leading zeros), or None."""
    parts = text.split('.') if isinstance(text, str) else []
    if len(parts) != 4 or not all(p.isdigit() and p.isascii() and len(p) <= 3 and (p == '0' or p[0] != '0')
                                  for p in parts):
        return None
    octets = [int(p) for p in parts]
    return octets if all(o <= 255 for o in octets) else None


def relay_host_ok(text):
    """A relay the runtime's tunnel can use (S6): a single unicast IPv4 literal (not 0.x, multicast
    or reserved) other than the virtual peer. 127.x is a relay on this PC; any other address is
    reached from the tunnel's own relay leg (show23_relay.cpp)."""
    octets = ipv4_literal(text)
    return octets is not None and 0 < octets[0] < 224 and text != VIRTUAL_PEER


def resolve_relay_host(host, resolve=socket.getaddrinfo):
    """The relay as an IPv4 literal for the fixture: a literal as it is, a host name resolved here
    (the runtime only takes literals), or None."""
    if not isinstance(host, str) or not host or len(host) > 253:
        return None
    if ipv4_literal(host) is not None:
        return host if relay_host_ok(host) else None
    if not all(part and len(part) <= 63 and all(c.isascii() and (c.isalnum() or c == '-') for c in part)
               for part in host.split('.')):
        return None
    try:
        answers = resolve(host, None, socket.AF_INET, socket.SOCK_DGRAM)
    except (OSError, UnicodeError):
        return None
    for answer in answers:
        address = answer[4][0]
        if relay_host_ok(address):
            return address
    return None


def tls_context(ca=None, pin=None):
    """Client TLS for a pairing service off this PC: the certificate in ``ca`` is the only trust
    anchor (a self-signed test certificate works; X.509 strict mode is off for it), and ``pin``
    (SHA-256 of the service certificate, 64 hex digits) must match the certificate presented."""
    if not ca and not pin:
        return None
    if pin is not None and (len(pin) != 64 or any(c not in '0123456789abcdef' for c in pin)):
        raise ValueError('OLSERVER_PVP_TLS_PIN must be 64 lower-case hex digits (SHA-256 of the certificate)')
    if ca:
        context = ssl.create_default_context(cafile=ca)
        context.verify_flags &= ~getattr(ssl, 'VERIFY_X509_STRICT', 0)
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE   # the pin below is then the whole check
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.pvp_pin = pin
    return context


def relay_of(answer, service_host):
    """{host, port, credential} for the runtime's tunnel from a create or join answer, or None.
    The service names its relay host, or none ("the host you reached the API on")."""
    relay = answer.get('relay') if isinstance(answer, dict) else None
    credential = answer.get('relay_credential') if isinstance(answer, dict) else None
    if not isinstance(relay, dict) or not isinstance(credential, str) or len(credential) != 64:
        return None
    host = relay.get('host') or service_host
    port = relay.get('port')
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 \
            or relay.get('protocol', 3) != 3:
        return None
    return {'host': host, 'port': port, 'credential': credential}


def peer_from_settings(settings):
    """(team, pitcher, record) from a peer's settings, or None when they are unusable."""
    try:
        record = bytes.fromhex(''.join(settings['record']))
        team, pitcher = int(settings['team']), int(settings['pitcher'])
    except (KeyError, TypeError, ValueError):
        return None
    if not record_ok(record) or not 0 <= team <= 0xffffffff or not 0 <= pitcher <= 0xffffffff:
        return None
    return team, pitcher, record


# ---------------------------------------------------------------- pairing service client
# /v1/games lists up to 50 rows. A row has up to 1 KiB of settings at the service's
# default, which can expand to 3 KiB when the response escapes Unicode.
MAX_PAIRING_JSON = 192 * 1024
MAX_PAIRING_WIRE = MAX_PAIRING_JSON + 16 * 1024
_dns_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='pairing-dns')
_dns_slots = BoundedSemaphore(2)


# ---------------------------------------------------------------- DD Friends List
FRIEND_ID = re.compile('[a-f0-9]{16}')
FRIEND_KEY = re.compile('[a-f0-9]{32}')
PAIRING_ID = re.compile('[a-f0-9]{32}')
PRESENCE_NAME = re.compile('[A-Za-z0-9_ -]{1,24}')
PRESENCE_AVAILABLE, PRESENCE_IN_GAME = 'available', 'in_game'
FRIEND_HEARTBEAT, FRIEND_ROSTER_POLL = 20.0, 14.0
FRIEND_BUSY_HEARTBEAT = 20.0
FRIEND_LIST_LIMIT = 50
FRIEND_NAME_TAG = 8
FRIEND_MET_LIMIT = 256
FRIEND_MET_MAX_BYTES = 256 * 1024


def friend_account(friend_id):
    """List selection sign-extends a 32-bit row ID before comparing the full chat sender (0xe25062)."""
    word = int.from_bytes(hashlib.sha256(f'friend:{friend_id}'.encode()).digest()[:4], 'little')
    return word & 0x7fffffff or 1


def presence_tag(tag_key):
    return hashlib.sha256(b'pvp-presence-tag:' + tag_key.encode('ascii')).hexdigest()[:16]


def presence_key(key, service_host):
    """Give each pairing host a different key and keep the installation key local."""
    return hmac.new(key.encode('ascii'), b'pvp-presence:' + service_host.lower().encode('ascii'),
                    hashlib.sha256).hexdigest()


def persistent_friend_key(path):
    """Publish a complete identity once, including when two processes start together."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            candidate = Path(directory) / path.name
            descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w', encoding='ascii') as handle:
                handle.write(secrets.token_hex(16) + '\n')
            try:
                if os.name == 'nt':
                    candidate.rename(path)
                else:
                    path.hardlink_to(candidate)
            except FileExistsError:
                pass
    if os.name != 'nt' and path.stat().st_mode & 0o077:
        path.chmod(0o600)
    with path.open(encoding='ascii') as handle:
        key = handle.read(64).strip()
        if handle.read(1) or not FRIEND_KEY.fullmatch(key):
            raise ValueError(f'invalid saved friend key in {path}')
    return key


def push_notification(internal_type):
    return (u32(1) + u32(0) + u32(0xffffffff) + u8(0) + string('')
            + string(json.dumps({'ClientInternalType': internal_type})) + string('')
            + u32(int(time.time()) + 300))


def name_key(name):
    return name.strip().casefold()


def friend_mark(row):
    mark = row.get('mark')
    return (mark if isinstance(mark, str) and FRIEND_ID.fullmatch(mark) else row['friend_id'])[:FRIEND_NAME_TAG]


def presence_rows(players, own_id, *, known=None):
    known = known or {}
    candidates = []
    for row in players if isinstance(players, list) else ():
        if not isinstance(row, dict):
            continue
        tag, name, presence_id = (row.get(key) for key in ('tag', 'name', 'presence_id'))
        if (not isinstance(tag, str) or not FRIEND_ID.fullmatch(tag) or tag == own_id
                or not isinstance(name, str) or not PRESENCE_NAME.fullmatch(name) or not name.strip()
                or not isinstance(presence_id, str) or not PAIRING_ID.fullmatch(presence_id)):
            continue
        age = row.get('age')
        candidates.append(dict(name=name, listed_name=name, friend_id=tag, presence_id=presence_id, mark=row.get('mark'),
                               age=age if type(age) is int and 0 <= age < 2 ** 31 else 0,
                               busy=row.get('status') == PRESENCE_IN_GAME))
    rows = {}
    own_account = friend_account(own_id)
    for row in sorted(candidates, key=lambda row: (-row['age'], row['friend_id'])):
        account = friend_account(row['friend_id'])
        if account != own_account and len(rows) < FRIEND_LIST_LIMIT:
            rows.setdefault(account, dict(row, account=account))
    names = Counter(name_key(row['listed_name']) for row in rows.values())
    for row in rows.values():
        name = row['listed_name']
        key = name_key(name)
        row['new_tag'] = known.get(key) not in (None, row['friend_id'])
        if names[key] > 1 or row['new_tag']:
            row['name'] = f'{name}#{friend_mark(row)}'
    return rows


def friend_list_shown(rows):
    return {account: (row['name'], row['busy']) for account, row in rows.items()}


def read_friend_met(path):
    try:
        with path.open('rb') as handle:
            raw = handle.read(FRIEND_MET_MAX_BYTES + 1)
        data = json.loads(raw)['services'] if len(raw) <= FRIEND_MET_MAX_BYTES else {}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {host: {name: tag for name, tag in list(players.items())[-FRIEND_MET_LIMIT:]
                   if 0 < len(name) <= 24 and isinstance(tag, str) and FRIEND_ID.fullmatch(tag)}
            for host, players in data.items() if isinstance(players, dict)}


def load_friend_met(path, service_host):
    return read_friend_met(path).get(service_host, {})


class FriendDesk:
    """Installation identity and the roster owned by one studio connection."""

    def __init__(self, key, service_host, *, met_path=None):
        self.platform = 'NSW'    # The guest uses the studio path for cross-platform challenges.
        self.tag_key = presence_key(key, service_host)
        self.friend_id = presence_tag(self.tag_key)
        self.account = friend_account(self.friend_id)
        self.login_account = self.account
        self.owner = None
        self.presence = None
        self.statuses = False
        self.rows = {}
        self.listed_at = self.beat_at = float('-inf')
        self.beat_status = None
        self.lock = asyncio.Lock()
        self.engaged = None
        self.retiring = {}
        self.snubbed, self.strikes = {}, {}
        self.dismiss = []
        self.service_host, self.met_path = service_host.lower(), met_path
        self.met = load_friend_met(met_path, self.service_host) if met_path is not None else {}
        self.seen, self.met_warned = {}, set()
        self.warned_name = False

    def remember_met(self, name, tag):
        key = name_key(name)
        if self.met.get(key) == tag:
            return
        self.met.pop(key, None)
        self.met[key] = tag
        while len(self.met) > FRIEND_MET_LIMIT:
            self.met.pop(next(iter(self.met)))
        if self.met_path is not None:
            try:
                services = read_friend_met(self.met_path)
                services.pop(self.service_host, None)
                services[self.service_host] = self.met
                services = dict(list(services.items())[-16:])
                with tempfile.TemporaryDirectory(dir=self.met_path.parent) as directory:
                    candidate = Path(directory) / self.met_path.name
                    candidate.write_text(json.dumps({'version': 1, 'services': services}), encoding='utf-8')
                    candidate.replace(self.met_path)
            except OSError:
                pass   # Keep the in-memory name binding for this session.


# ---------------------------------------------------------------- DD challenge messages
CHAT_BASE = 0x75396bd4
CHAT_CHALLENGE, CHAT_WITHDRAW, CHAT_REVIEW, CHAT_REFUSE, CHAT_OTHER, CHAT_FULL, CHAT_ACCEPT = range(7)
CHAT_UNAVAILABLE = 8
CHAT_INVITEE_END = (CHAT_REFUSE, CHAT_OTHER, CHAT_FULL, 7, CHAT_UNAVAILABLE, 9)
CHAT_LIMIT = 2048
FRIEND_GAME_KIND = 9
FRIEND_CODE = re.compile('[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6}')
FRIEND_NOTE_LIMIT = 1400
FRIEND_KNOCK_LIFETIME, FRIEND_KNOCK_ANSWER = 180, 45
FRIEND_JOIN_CONFIRM, FRIEND_FIRST_NOTE_WAIT = 30, 20
FRIEND_REPLY_GRACE, FRIEND_SNUB = 15, 120
FRIEND_SNUB_LIMIT, FRIEND_DISMISS_LIMIT = 64, 8
FRIEND_STRIKES, FRIEND_STRIKE_WINDOW = 3, 600
REFUSE_REASON_SETTINGS = 2


def chat_message(sender, target, case, payload):
    if len(payload) > CHAT_LIMIT:
        raise ValueError('chat payload exceeds the message limit')
    return struct.pack('<BQBQQII', 0, sender, 0, target, 0, CHAT_BASE + case, len(payload)) + payload


def parse_chat(body):
    if not 34 <= len(body) <= 34 + CHAT_LIMIT:
        raise ValueError('chat message length is outside the limit')
    from_channel, sender, to_channel, target, _word, category, size = struct.unpack_from('<BQBQQII', body)
    if size != len(body) - 34:
        raise ValueError('chat payload length differs from the message')
    case = category - CHAT_BASE if category >= CHAT_BASE else category
    return dict(from_channel=from_channel, to_channel=to_channel, sender=sender, target=target,
                case=case, payload=body[34:])


def encode_friend_note(case, payload):
    if not 0 <= case <= 9 or len(payload) > CHAT_LIMIT:
        return None
    text = base64.urlsafe_b64encode(zlib.compress(bytes([case]) + payload, 9)).decode('ascii').rstrip('=')
    return text if len(text) <= FRIEND_NOTE_LIMIT else None


def decode_friend_note(note):
    if not isinstance(note, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,1400}', note):
        return None
    try:
        compressed = base64.b64decode(note + '=' * (-len(note) % 4), altchars=b'-_', validate=True)
        if base64.urlsafe_b64encode(compressed).decode('ascii').rstrip('=') != note:
            return None
        inflater = zlib.decompressobj()
        data = inflater.decompress(compressed, CHAT_LIMIT + 2)
    except (ValueError, zlib.error):
        return None
    if data and len(data) <= CHAT_LIMIT + 1 and inflater.eof and not inflater.unused_data and data[0] <= 9:
        return data[0], data[1:]
    return None


def parse_challenge(payload):
    reader = _Reader(payload)
    challenge = dict(name=reader.raw_string(), sender=reader.u64(), platform=reader.raw_string(),
                     kind_class=reader.take(1)[0], id_a=reader.u64(), word_a=reader.take(4),
                     id_b=reader.u64(), word_b=reader.take(4), game_kind=reader.take(1)[0],
                     flag=reader.take(1)[0], peer=reader.u64(), peer_name=reader.raw_string(),
                     peer_platform=reader.raw_string(), third=reader.raw_string(), uuid=reader.take(16))
    challenge['rest'] = payload[reader.p:]
    return challenge


def build_challenge(c):
    return (c['name'] + u64(c['sender']) + c['platform'] + u8(c['kind_class']) + u64(c['id_a'])
            + c['word_a'] + u64(c['id_b']) + c['word_b'] + u8(c['game_kind']) + u8(c['flag'])
            + u64(c['peer']) + c['peer_name'] + c['peer_platform'] + c['third'] + c['uuid'] + c['rest'])


# Show 23 1.00 class 1 writer 0xb90bc0 ends after the word following the fixed array.
# The setup at 0xb8f940 uses group 20 and maps its rows to IDs in the table at 0x2dd3790.
CHALLENGE_CLASS = 1
CHALLENGE_ADDRESS, CHALLENGE_SLOTS = 18, 25
CHALLENGE_REST = CHALLENGE_ADDRESS + 4 + CHALLENGE_SLOTS * 8 + 4
CHALLENGE_INNINGS = 86
CHALLENGE_ROWS = {  # ID: (name, stock, allowed values) in screen order
    93: ('Game Mode', 1, {1}),
    CHALLENGE_INNINGS: ('Innings', 9, range(1, 10)),
    84: ('Hitting Difficulty', 2, range(5)),
    85: ('Pitching Difficulty', 2, range(5)),
    87: ('Guess Pitch', 1, range(5)),
    107: ('Quick Counts', 0, range(2)),
    88: ('Strike Zone', 1, range(2)),
    89: ('Hot Zones', 1, range(3)),
    94: ('Balks', 0, range(2)),
    9: ('Umpire Accuracy', 2, range(3)),
    10: ('Umpire Close Plays', 0, range(2)),
    90: ('Ejections', 0, range(2)),
    91: ('Injuries', 0, range(2)),
    92: ('Presentation Mode', 1, {1}),
}


class ChallengeSettingsError(ValueError):
    """Include only the bytes after the UUID in local diagnostics on either side."""

    def __init__(self, reason, rest):
        super().__init__(f'{reason}, tail={rest.hex()}')


class ChallengeRefused(ChallengeSettingsError):
    """The challenge is readable and carries an unsupported setting."""


def challenge_options(rest):
    if len(rest) != CHALLENGE_REST:
        raise ChallengeSettingsError(f'challenge tail has {len(rest)} bytes, expected {CHALLENGE_REST}', rest)
    count, = struct.unpack_from('<I', rest, CHALLENGE_ADDRESS)
    if count != len(CHALLENGE_ROWS):
        raise ChallengeSettingsError(f'option count {count}, expected {len(CHALLENGE_ROWS)}', rest)
    first = CHALLENGE_ADDRESS + 4
    last = first + 8 * CHALLENGE_SLOTS
    pairs = tuple(struct.iter_unpack('<II', rest[first:last]))
    used = pairs[:count]
    for index, pair in enumerate(pairs[count:], count):
        if pair != (0, 0):
            raise ChallengeSettingsError(f'nonzero unused slot {index}', rest)
    if any(rest[last:]):
        raise ChallengeSettingsError('nonzero final word', rest)
    # Check the complete structure before treating a bad setting as a readable refusal.
    values = {}
    for value, option in used:
        if option not in CHALLENGE_ROWS:
            raise ChallengeSettingsError(f'unknown option {option}', rest)
        if option in values:
            raise ChallengeSettingsError(f'duplicate option {option}', rest)
        if value > 0xff:
            raise ChallengeSettingsError(f'option {option} has oversized value {value}', rest)
        values[option] = value
    for value, option in used:
        name, _, allowed = CHALLENGE_ROWS[option]
        if value not in allowed:
            raise ChallengeRefused(f'{name} ({option}) has value {value}', rest)
    # Review reads values by slot at 0xb8fb86. Restore screen order even if the peer shuffled pairs.
    return tuple((values[option], option) for option in CHALLENGE_ROWS)


def challenge_settings_text(options):
    changes = []
    for value, option in options:
        name, stock, _ = CHALLENGE_ROWS[option]
        if value != stock:
            changes.append(f'{name} ({option}) = {value}')
    return ', '.join(changes) or 'stock'


def challenge_tail(options):
    packed = b''.join(struct.pack('<II', value, option) for value, option in options)
    return bytes(CHALLENGE_ADDRESS) + u32(len(options)) + packed + bytes(8 * (CHALLENGE_SLOTS - len(options)) + 4)


def _option_innings(options):
    return next(value for value, option in options if option == CHALLENGE_INNINGS)


def challenge_innings(rest):
    return _option_innings(challenge_options(rest))


def deliver_challenge(payload, sender_name, sender_account, own_account_seen_by_sender, platform, *,
                      local_account=LOCAL_ACCOUNT_ID, local_name=''):
    """Rebuild the invitation from validated options and the two known participant identities."""
    c = parse_challenge(payload)
    if c['kind_class'] != CHALLENGE_CLASS or c['game_kind'] != FRIEND_GAME_KIND:
        raise ValueError('expected a DD Friend challenge')
    if c['flag'] not in (0, 1) or c['uuid'] == bytes(16):
        raise ValueError('invalid challenge flag or UUID')
    sender_seen = local_account if own_account_seen_by_sender != local_account else sender_account
    if (sender_account == local_account or c['sender'] != sender_seen or c['peer'] != own_account_seen_by_sender
            or {c['id_a'], c['id_b']} != {sender_seen, own_account_seen_by_sender}):
        raise ValueError('challenge accounts differ from its participants')
    account_text = string(str(own_account_seen_by_sender))
    if c['third'] not in (string(''), account_text):
        raise ValueError('unknown challenge account text')
    options = challenge_options(c['rest'])
    swap = {sender_seen: sender_account, own_account_seen_by_sender: local_account}
    rebuilt = dict(name=string(sender_name), sender=sender_account, platform=string(platform),
                   kind_class=CHALLENGE_CLASS, id_a=swap[c['id_a']], word_a=bytes(4),
                   id_b=swap[c['id_b']], word_b=bytes(4), game_kind=FRIEND_GAME_KIND, flag=c['flag'],
                   peer=local_account, peer_name=string(local_name), peer_platform=string(platform),
                   third=c['third'], uuid=c['uuid'], rest=challenge_tail(options))
    out = build_challenge(rebuilt)
    if len(out) > CHAT_LIMIT:
        raise ValueError('rebuilt challenge exceeds the chat limit')
    return out, rebuilt


def reply_payload(case, payload):
    if 1 <= case <= 9:
        expected = u32(8 if case == 9 else case)
        if payload == expected:
            return expected
    return None


class PairingResponseError(http.client.HTTPException):
    """The service returned a reply outside the client protocol limits."""


class EventRotationEnded(ValueError):
    """The Event search or an unstarted fixture crossed the rotation boundary."""


def _time_left(deadline, stage='request'):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f'pairing {stage} deadline exceeded')
    return remaining


def _pairing_addresses(host, port, deadline):
    try:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass
    # System DNS calls cannot be interrupted. Bound both the caller and the number
    # of lookups that can still be running after a caller has timed out.
    if not _dns_slots.acquire(timeout=_time_left(deadline, 'DNS')):
        raise TimeoutError('pairing DNS deadline exceeded')
    try:
        lookup = _dns_pool.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except BaseException:
        _dns_slots.release()
        raise
    lookup.add_done_callback(lambda _: _dns_slots.release())
    return lookup.result(timeout=_time_left(deadline, 'DNS'))


class _PairingSocket(io.RawIOBase):
    """Give HTTPResponse bounded reads even while it buffers a header or chunk."""
    def __init__(self, sock, deadline):
        super().__init__()
        self.sock, self.deadline = sock, deadline
        self.budget = MAX_PAIRING_WIRE

    def readable(self):
        return True

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readinto(self, buffer):
        if self.budget == 0:
            raise PairingResponseError('pairing response exceeds the wire byte budget')
        self.sock.settimeout(_time_left(self.deadline))
        count = self.sock.recv_into(memoryview(buffer)[:self.budget])
        self.budget -= count
        return count

    def sendall(self, data):
        self.sock.settimeout(_time_left(self.deadline))
        self.sock.sendall(data)

    def close(self):
        if not self.closed:
            self.sock.close()
        super().close()


PAIRING_CONNECT_TIMEOUT = 10.0
PAIRING_READ_TIMEOUT = 5.0
PAIRING_SHUTDOWN_TIMEOUT = 4.0
PAIRING_COUNT_WINDOW = 60.0


class PairingLinks:
    """TLS tickets and connection counts shared by a client and its shortened copies."""

    def __init__(self):
        self.lock = Lock()
        self.context = self.session = None
        self.reuse = True
        self.start, self.opened, self.resumed, self.counted = None, 0, 0, []

    def take_session(self, context):
        with self.lock:
            session, self.session = self.session, None
            return session if self.reuse and self.context is context else None

    def keep_session(self, context, session):
        if session is None:
            return
        with self.lock:
            if self.reuse:
                self.context, self.session = context, session

    def stop_reuse(self):
        with self.lock:
            self.reuse, self.session = False, None

    def _roll(self, now):
        if self.start is not None and now - self.start >= PAIRING_COUNT_WINDOW:
            self.counted.append((self.opened, self.resumed))
            self.start, self.opened, self.resumed = None, 0, 0

    def count(self, *, resumed=False):
        with self.lock:
            if resumed:
                self.resumed += 1
                return
            now = time.monotonic()
            self._roll(now)
            if self.start is None:
                self.start = now
            self.opened += 1

    def counts(self):
        with self.lock:
            self._roll(time.monotonic())
            counted, self.counted = self.counted, []
            return counted


class PairingClient:
    """Blocking client for the pairing API (one request per connection, JSON in and out)."""

    def __init__(self, host, port, source=None, timeout=None, tls=None, *,
                 connect_timeout=PAIRING_CONNECT_TIMEOUT, read_timeout=PAIRING_READ_TIMEOUT):
        self.host, self.port, self.timeout = host, port, timeout
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self.source = (source, 0) if source else None
        self.tls = tls                   # an ssl context from tls_context(), or None (loopback HTTP)
        self.links = PairingLinks()

    @property
    def longest(self):
        return self.timeout if self.timeout is not None else self.connect_timeout + self.read_timeout

    def shortened(self, timeout):
        short = copy.copy(self)
        short.timeout = min(timeout, self.longest)
        return short

    def connect(self, deadline):
        last_error = OSError('no address for the pairing service')
        for family, kind, protocol, _, address in _pairing_addresses(self.host, self.port, deadline):
            sock = None
            try:
                sock = socket.socket(family, kind, protocol)
                sock.settimeout(_time_left(deadline, 'connect'))
                if self.source is not None:
                    sock.bind(self.source)
                self.links.count()
                sock.connect(address)
            except OSError as error:
                if sock is not None:
                    sock.close()
                last_error = error
                _time_left(deadline, 'connect')
                continue
            try:
                if self.tls is None:
                    connection = http.client.HTTPConnection(self.host, self.port)
                else:
                    sock.settimeout(_time_left(deadline, 'connect'))
                    sock = self.tls.wrap_socket(sock, server_hostname=self.host,
                                                session=self.links.take_session(self.tls))
                    if sock.session_reused:
                        self.links.count(resumed=True)
                    pin = getattr(self.tls, 'pvp_pin', None)
                    if pin:
                        certificate = sock.getpeercert(binary_form=True)
                        if not certificate and sock.session_reused:
                            self.links.stop_reuse()
                            raise ssl.SSLError('a resumed pairing TLS session shows no certificate to pin; '
                                               'session reuse is off for this service')
                        if hashlib.sha256(certificate or b'').hexdigest() != pin:
                            raise ssl.SSLError('the pairing service certificate does not match OLSERVER_PVP_TLS_PIN')
                    connection = http.client.HTTPSConnection(self.host, self.port, context=self.tls)
                connection.sock = sock
                return connection
            except BaseException:
                sock.close()
                raise
        raise last_error

    def request(self, method, path, body=None, token=None):
        deadline = time.monotonic() + (self.connect_timeout if self.timeout is None else self.timeout)
        headers = {'Accept': 'application/json', 'Connection': 'close'}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['Authorization'] = f'Bearer {token}'
        connection = self.connect(deadline)
        tls_sock = connection.sock if self.tls is not None else None
        try:
            _time_left(deadline, 'connect')
            if self.timeout is None:
                deadline = time.monotonic() + self.read_timeout
            connection.sock = _PairingSocket(connection.sock, deadline)
            connection.request(method, path, body=payload, headers=headers)
            # Retain ownership of the socket for the one reply, including its body.
            with http.client.HTTPResponse(connection.sock, method=method) as response:
                response.begin()
                # TLS 1.3 delivers its session ticket after the handshake.
                session = tls_sock.session if tls_sock is not None else None
                if response.length is not None and response.length > MAX_PAIRING_JSON:
                    raise PairingResponseError('pairing response exceeds the JSON byte budget')
                raw = response.read(MAX_PAIRING_JSON + 1)
                if len(raw) > MAX_PAIRING_JSON:
                    raise PairingResponseError('pairing response exceeds the JSON byte budget')
                if response.length not in (None, 0):
                    raise PairingResponseError('pairing response ended before Content-Length')
                status = response.status
            _time_left(deadline)
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError) as error:
                raise PairingResponseError('pairing response is not valid JSON') from error
            if not isinstance(data, dict):
                raise PairingResponseError('pairing response must be a JSON object')
            _time_left(deadline)
            self.links.keep_session(self.tls, session)
            return status, data
        finally:
            connection.close()

    def create(self, identity, settings, name):
        return self.request('POST', '/v1/games', {**identity, 'mode': 'open', 'settings': settings, 'name': name})

    def join_quick(self, identity, name, settings=None):
        body = {**identity, 'quick': True, 'name': name}
        if settings is not None:
            body['settings'] = settings
        return self.request('POST', '/v1/games/join', body)

    def join_game(self, identity, game_id, name, settings=None):
        body = {**identity, 'game_id': game_id, 'name': name}
        if settings is not None:
            body['settings'] = settings
        return self.request('POST', '/v1/games/join', body)

    def list_games(self, identity):
        return self.request('GET', '/v1/games?' + urlencode(identity))

    def list_presence(self, identity, statuses=False):
        query = dict(identity, statuses='1') if statuses else identity
        return self.request('GET', '/v1/presence?' + urlencode(query))

    def create_presence(self, identity, name, key):
        return self.request('POST', '/v1/presence', dict(identity, name=name, tag_key=key))

    def heartbeat_presence(self, presence_id, token, dismiss=(), status=None):
        body = {'dismiss': list(dismiss)} if dismiss else {}
        if status is not None:
            body['status'] = status
        return self.request('POST', f'/v1/presence/{presence_id}/heartbeat', body or None, token=token)

    def delete_presence(self, presence_id, token):
        return self.request('DELETE', f'/v1/presence/{presence_id}', token=token)

    def create_friend_game(self, identity, name):
        return self.request('POST', '/v1/games', dict(identity, mode='friend', name=name))

    def join_friend_game(self, identity, code, name):
        return self.request('POST', '/v1/games/join', dict(identity, code=code, name=name))

    def knock(self, target_id, presence, game, code):
        presence_id, presence_token = presence
        game_id, host_token = game
        return self.request('POST', f'/v1/presence/{target_id}/knock',
                            {'from': presence_id, 'game_id': game_id, 'code': code, 'host_token': host_token},
                            token=presence_token)

    def post_note(self, game_id, token, note):
        return self.request('POST', f'/v1/games/{game_id}/notes', {'note': note}, token=token)

    def get_notes(self, game_id, token, after):
        return self.request('GET', f'/v1/games/{game_id}/notes?after={after}', token=token)

    def heartbeat(self, game_id, token):
        return self.request('POST', f'/v1/games/{game_id}/heartbeat', token=token)

    def report_result(self, game_id, token, report):
        return self.request('POST', f'/v1/games/{game_id}/result', report, token=token)

    def settlement_status(self, game_id, token):
        status, answer = self.request('GET', f'/v1/games/{game_id}/result', token=token)
        if status == 405:
            return self.heartbeat(game_id, token)  # Pair with older services during rollout.
        return status, answer

    def put_squad(self, game_id, token, snapshot):
        return self.request('POST', f'/v1/games/{game_id}/squad', snapshot, token=token)

    def peer_squad(self, game_id, token):
        return self.request('GET', f'/v1/games/{game_id}/squad', token=token)

    def ready_squad(self, game_id, token):
        return self.request('POST', f'/v1/games/{game_id}/squad/ready', token=token)

    def delete(self, game_id, token):
        return self.request('DELETE', f'/v1/games/{game_id}', token=token)

    def health(self):
        return self.request('GET', '/v1/health')


def error_code(answer):
    error = answer.get('error') if isinstance(answer, dict) else None
    return error.get('code', '?') if isinstance(error, dict) else '?'


def retryable(status, answer):
    return (status in (0, 429) or status >= 500) and error_code(answer) != 'invalid_response'


class SearchBackoff:
    """Space search calls while the pairing service is unanswered."""

    def __init__(self, log, activity='search'):
        self.log = log
        self.activity = activity
        self.wait = 0.0
        self.misses = 0

    def delay(self, status, answer, normal):
        if retryable(status, answer):
            self.misses += 1
            if self.misses == 1:
                self.log(f'pairing: {self.activity} got no usable answer ({status} {error_code(answer)}); '
                         'polling less often')
            self.wait = min(8.0, self.wait * 2) if self.wait else 2.0
        else:
            if self.misses > 1:
                self.log(f'pairing: {self.activity} answered again after {self.misses} unanswered calls')
            self.wait = 0.0
            self.misses = 0
        return max(normal, self.wait)


# ---------------------------------------------------------------- the fixture for the runtime
class FixtureBoard:
    """The match the runtime should turn into a direct head-to-head game (GET /__pvp/fixture).

    One board per server process, so one game copy. The runtime polls with ?have=<match id it
    holds>; ``taken`` tells the Matcher that the runtime has the fixture before the game hears of
    the match. A withdrawn or replaced fixture is gone for good."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.current = None          # dict while a fixture is published
        self.deadline = 0.0
        self.have = ''               # the match id the runtime last said it holds

    def publish(self, match_id, role, relay, lifetime=FIXTURE_LIFETIME, control=CONTROL_BYPASS):
        """``relay``: {host, port, credential} for the runtime's tunnel (S5). The host is an IPv4
        literal (relay_host_ok): 127.x on this PC, or another PC's address (S6)."""
        if role not in ('host', 'join'):
            raise ValueError('a fixture needs role host or join')
        if not isinstance(relay, dict) or not relay_host_ok(relay.get('host')) \
                or not isinstance(relay.get('port'), int) or not isinstance(relay.get('credential'), str):
            raise ValueError('a fixture needs a relay with an IPv4 address, a port and a credential')
        if control not in (CONTROL_BYPASS, CONTROL_STOCK):
            raise ValueError('control must be bypass or stock')
        # control: bypass, the runtime skips the game's match modules (S3); stock, they run
        # unmodified and this server answers their game-control stream (C2).
        self.current = {'match_id': match_id, 'role': role, 'control': control,
                        'relay': {'host': relay['host'], 'port': int(relay['port']),
                                  'credential': relay['credential']}}
        self.deadline = self.clock() + lifetime
        return dict(self.current)

    def withdraw(self, match_id=None):
        """Remove the fixture (only this match's, when match_id is given). True when one went."""
        if self.current is not None and (match_id is None or self.current['match_id'] == match_id):
            self.current = None
            return True
        return False

    def answer(self, query=''):
        """(status, object) for GET /__pvp/fixture?<query>."""
        for part in query.split('&'):
            if part.startswith('have='):
                self.have = part[5:][:64]
        if self.current is not None and self.clock() >= self.deadline:
            self.current = None
        if self.current is None:
            return 200, {'fixture': None}
        return 200, {'fixture': {**self.current, 'relay': dict(self.current['relay']),
                                 'expires_in': max(1, int(self.deadline - self.clock()))}}

    def taken(self, match_id):
        return self.current is not None and self.current['match_id'] == match_id and self.have == match_id

    async def wait_taken(self, match_id, timeout, step=0.05):
        end = self.clock() + timeout
        while not self.taken(match_id):
            if self.clock() >= end:
                return False
            await asyncio.sleep(step)
        return True


BOARD = FixtureBoard()


# ---------------------------------------------------------------- configuration
def runtime_data_hash(layout):
    """Match the launcher-verified game editions and allow only stock content packs."""
    mods = Path(layout.install) / 'data' / 'mods'
    if mods.exists():
        try:
            order = (mods / 'load-order.txt').read_text(encoding='utf-8-sig')
        except FileNotFoundError:
            order = ''
        enabled = {line[1:].casefold(): line[0] == '+' for raw in order.splitlines()
                   if len(line := raw.rstrip()) > 1 and line[0] in '+-'}
        if any(not pack.name.startswith('.') and (pack / 'pack.json').is_file()
               and enabled.get(pack.name.casefold(), True) for pack in mods.iterdir()):
            raise ValueError('disable content packs to use Online Rated in this beta')
    executables = [json.loads(value) for value in layout.executables]
    for executable in executables if layout.update else executables[:1]:
        if (not isinstance(executable, dict)
                or not re.fullmatch('[a-f0-9]{64}', str(executable.get('sha256', '')))
                or type(executable.get('size')) is not int or executable['size'] <= 0):
            raise ValueError('verify the game in the launcher to use Online Rated')
    if not executables or (layout.update and len(executables) != 2):
        raise ValueError('verify the game in the launcher to use Online Rated')
    return hashlib.sha256(json.dumps(executables, sort_keys=True).encode('ascii')).hexdigest()


class Config:
    def __init__(self, service, identity, name, bind, ticket, descriptor_address, descriptor_port,
                 poll=SEARCH_HEARTBEAT, list_every=SEARCH_LIST, fixtures=True, board=None, fixture_wait=None,
                 control=CONTROL_BYPASS, game_control=None, test_join_delay=0.0, tls=None):
        self.service, self.identity, self.name, self.bind = service, identity, name, bind
        self.name_file = None
        self.modes = frozenset(DEFAULT_MODES)
        self.friend = None
        self.friend_poll = 1.0
        self.friend_roster_poll = FRIEND_ROSTER_POLL
        self.friend_heartbeat = FRIEND_HEARTBEAT
        # S6: TLS to a pairing service off this PC (OLSERVER_PVP_TLS_CA / OLSERVER_PVP_TLS_PIN).
        self.tls = tls
        self.shutting_down = False
        self.settling = set()  # All connections, including watchers detached by a later search.
        self.ticket = ticket                    # ticket-shaped subrecord bytes for the descriptor
        self.descriptor_address, self.descriptor_port = descriptor_address, descriptor_port
        self.poll, self.list_every = poll, list_every
        # Stage S3: publish fixtures and (TEST-ONLY STOPGAP) the head-to-head address in settings.
        self.fixtures, self.board, self.fixture_wait = fixtures, board or BOARD, fixture_wait
        # C2: OLSERVER_H2H_CONTROL=stock; the game's match modules run unmodified.
        self.control, self.game_control = control, game_control or GAME_CONTROL
        # TEST ONLY (OLSERVER_H2H_TEST_JOIN_DELAY=<s>): the copy that joins the head-to-head leg
        # hears of the match this much later, so the host sets its leg up first (c2-round2.md).
        self.test_join_delay = test_join_delay
        # Called with the settled result of each stock match (olserver keeps it in its records).
        self.on_settled = None
        self.dd_freeze = None
        self.dd_restore = None
        self.dd_bind = None
        self.ranked_prepare = None
        self.event_prepare = None
        self.event_current = lambda _event, _week: False
        self.event_validate_peer = None
        self.br_prepare = None
        self.br_run_open = lambda _run: False
        self.br_validate_peer = None

    def fixture_wait_for(self, role):
        if self.fixture_wait is not None:
            return self.fixture_wait
        return FIXTURE_WAIT_HOST if role == 'host' else FIXTURE_WAIT_JOIN

    def identity_for_mode(self, mode, key=None, *, innings=None):
        if not is_pairing_mode_key(mode):
            raise ValueError('unusable head-to-head mode key')
        identity = {**self.identity, 'title': f'{self.identity["title"]}.{mode}'}
        if mode == FRIEND_MODE:
            if self.friend is None:
                raise ValueError('DD Friend is disabled')
            if key is not None:
                if not PAIRING_ID.fullmatch(key) or type(innings) is not int or not 1 <= innings <= 9:
                    raise ValueError('friend queue needs a challenge UUID and innings')
                data = f'{identity["data_hash"]}:{key}:innings{innings}:match'
                identity['data_hash'] = hashlib.sha256(data.encode('ascii')).hexdigest()
        return identity

    def player_name(self):
        """Read the name published by the engine after the local server started."""
        if self.name_file is not None:
            try:
                with self.name_file.open('rb') as source:
                    match = re.fullmatch(rb'([A-Za-z0-9_-]{3,16})(?:\r?\n)?', source.read(19))
                if match:
                    return match[1].decode('ascii')
            except OSError:
                pass
        return self.name

    @staticmethod
    def from_runtime(path, bind, ticket, user_name, code_files, server_port, layout):
        """Read the installed runtime's opt-in. The pairing API always uses a pinned certificate."""
        try:
            values = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        if not isinstance(values, dict) or type(values.get('enabled', False)) is not bool:
            raise ValueError('pvp.json requires a boolean enabled setting')
        if not values.get('enabled', False):
            return None
        modes = values.get('modes', list(DEFAULT_MODES))
        if not isinstance(modes, list) or not all(is_pairing_mode_key(mode) for mode in modes):
            raise ValueError('pvp.json modes must list only supported 1v1 modes')
        host = values.get('service_host')
        label = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
        if not isinstance(host, str) or len(host) > 253 or not re.fullmatch(rf'{label}(?:\.{label})*', host):
            raise ValueError('pvp.json requires a valid service_host')
        port = values.get('service_port')
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError('pvp.json service_port must be an integer from 1 to 65535')
        pin_file = values.get('certificate_pin_file')
        if not isinstance(pin_file, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.txt', pin_file):
            raise ValueError('pvp.json certificate_pin_file must name a text file beside pvp.json')
        pin = path.with_name(pin_file).read_text(encoding='ascii').strip().lower()
        if not re.fullmatch('[a-f0-9]{64}', pin):
            raise ValueError(f'{pin_file}: enter the pairing service certificate SHA-256 (64 hex digits)')
        data_hash = runtime_data_hash(layout)
        with (path.parent.parent / 'emulator' / 'bb-probe.exe').open('rb') as engine:
            engine_hash = hashlib.file_digest(engine, 'sha256').hexdigest()
        config = Config.from_environment({
            'OLSERVER_PVP_SERVICE': f'{host}:{port}',
            'OLSERVER_PVP_TLS_PIN': pin,
            'OLSERVER_PVP_DATA_HASH': data_hash,
            'OLSERVER_PVP_ENGINE': engine_hash,
            'OLSERVER_H2H_CONTROL': CONTROL_STOCK,
        }, bind, ticket, user_name, code_files, server_port)
        config.name_file = Path(layout.work).with_name('engine') / 'player-name.txt'
        config.modes = frozenset(modes)
        if FRIEND_MODE in config.modes:
            work = Path(layout.work)
            name = os.environ.get('BB_USER_NAME') or config.player_name()
            if not re.fullmatch(r'[A-Za-z0-9_-]{3,16}', name):
                raise ValueError('BB_USER_NAME must be 3–16 letters, digits, underscores or hyphens')
            config.name, config.name_file = name, None
            config.friend = FriendDesk(persistent_friend_key(work / 'pvp-friend-key'), host,
                                       met_path=work / 'pvp-friend-met.json')
        return config

    @staticmethod
    def from_environment(env, bind, ticket, user_name, code_files, server_port=10000):
        """None unless OLSERVER_PVP_SERVICE=host:port is set."""
        service = env.get('OLSERVER_PVP_SERVICE', '').strip()
        if not service:
            return None
        host, _, port = service.rpartition(':')
        # A pairing service on this PC is plain HTTP on loopback; anywhere else it must be TLS (the
        # service refuses plain HTTP off loopback), with its certificate as the trust anchor and/or
        # its SHA-256 pinned.
        tls = tls_context(env.get('OLSERVER_PVP_TLS_CA', '').strip() or None,
                          env.get('OLSERVER_PVP_TLS_PIN', '').strip().lower() or None)
        if tls is None and not loopback_host(host):
            raise ValueError('a pairing service off this PC needs OLSERVER_PVP_TLS_CA and/or OLSERVER_PVP_TLS_PIN')
        data_hash = env.get('OLSERVER_PVP_DATA_HASH', '').strip()
        hash_file = env.get('OLSERVER_PVP_DATA_HASH_FILE', '').strip()
        if hash_file:
            with open(hash_file, encoding='utf-8') as f:
                data_hash = f.read().strip()
        digest = hashlib.sha256()
        for path in code_files:
            with open(path, 'rb') as f:
                digest.update(f.read())
        engine = ''.join(c for c in env.get('OLSERVER_PVP_ENGINE', 'unknown') if c.isalnum())[:20] or 'unknown'
        identity = {'title': TITLE, 'version': VERSION, 'build': f'e{engine}+s{digest.hexdigest()[:10]}',
                    'data_hash': data_hash}
        # OLSERVER_H2H_CONTROL=stock (C2): the descriptor points at this server's own TLS port and
        # the game-control stream is answered here; bypass (default, S3): port 10001, where nothing
        # listens, and the runtime keeps the modules off the network.
        control = env.get('OLSERVER_H2H_CONTROL', CONTROL_BYPASS).strip() or CONTROL_BYPASS
        if control not in (CONTROL_BYPASS, CONTROL_STOCK):
            raise ValueError('OLSERVER_H2H_CONTROL must be bypass or stock')
        default_port = server_port if control == CONTROL_STOCK else 10001
        desc = env.get('OLSERVER_H2H_DESCRIPTOR', f'{bind}:{default_port}')
        d_host, _, d_port = desc.rpartition(':')
        # OLSERVER_PVP_FIXTURE=0: stage S2 behaviour (no fixture, no address in the settings).
        fixtures = env.get('OLSERVER_PVP_FIXTURE', '1').strip() != '0'
        delay = float(env.get('OLSERVER_H2H_TEST_JOIN_DELAY', '0') or 0)
        if not 0 <= delay <= 20:
            raise ValueError('OLSERVER_H2H_TEST_JOIN_DELAY must be 0 to 20 seconds')
        return Config((host, int(port)), identity, env.get('OLSERVER_PVP_NAME', user_name) or user_name,
                      bind, ticket, d_host, int(d_port), fixtures=fixtures, control=control,
                      test_join_delay=delay, tls=tls)


# ---------------------------------------------------------------- one game connection's search
class Matcher:
    """The head-to-head search of one game connection.

    ``send(name, body, what)`` is a coroutine that frames and sends one message to the game.
    """

    def __init__(self, config, send, log):
        self.cfg, self.send, self.log = config, send, log
        self.name = config.name
        self.arena_menu = ArenaMenuContext()
        # The copy's own loopback address is the source only for a service on loopback (S1); a
        # service on another address is reached from whatever address routes to it.
        self.client = PairingClient(*config.service,
                                    source=config.bind if loopback_host(config.service[0]) else None,
                                    tls=config.tls)
        self.task = None
        self.game = None                 # (game_id, token, role) while a pairing game exists
        self.searches = 0
        self.settings = None             # what this player told the pairing service
        self.fixture_id = None           # the match id this connection published as a fixture
        self.result_sent = False         # the MatchResult of the current search went out
        self.settled = set()             # match ids whose result this connection has kept
        self.relay = None                # {host, port, credential} of the current pairing game
        self.settling = None             # the settlement task of the match that just ended
        self.dd_match = None             # both rendered squad views for this service connection
        self.event_post_game_match = None  # latest native Event session on this connection
        self.casual_watches = {}         # independent from a subsequent search on this connection
        self.friend_task = None
        self.friend_stop = asyncio.Event()
        self.friend_search = None
        self.friend_search_stop = asyncio.Event()
        self.presence_backoff = SearchBackoff(log, 'friend presence')
        self.presence_retry_at = float('-inf')

    async def call(self, what, *args):
        client = self.client.shortened(PAIRING_SHUTDOWN_TIMEOUT) if self.cfg.shutting_down else self.client
        try:
            return await asyncio.to_thread(getattr(client, what), *args)
        except PairingResponseError:
            return 0, {'error': {'code': 'invalid_response'}}
        except (OSError, http.client.HTTPException) as error:
            return 0, {'error': {'code': f'unreachable ({type(error).__name__})'}}
        finally:
            self.log_connections()

    def log_connections(self):
        if isinstance(self.client, PairingClient):
            for opened, resumed in self.client.links.counts():
                self.log(f'pairing service: {opened} new connection{"s" if opened != 1 else ""} in the last minute'
                         + (f' ({resumed} resumed a TLS session)' if self.client.tls is not None else ''))

    def friend_desk(self):
        desk = self.cfg.friend
        return desk if desk is not None and desk.owner is self else None

    def friend_seen(self):
        desk = self.cfg.friend
        if desk is not None and desk.owner is None:
            desk.owner = self
            self.friend_task = asyncio.create_task(self.friend_presence(desk))

    def friend_busy(self):
        return bool(self.task and not self.task.done() or self.game is not None)

    async def friend_refresh(self):
        self.friend_seen()
        desk = self.friend_desk()
        if desk is not None and desk.listed_at == float('-inf'):
            async with desk.lock:
                await self.friend_update_list(desk, self.cfg.identity_for_mode(FRIEND_MODE),
                                              time.monotonic(), notify=False)
        return desk

    async def friend_presence(self, desk):
        identity = self.cfg.identity_for_mode(FRIEND_MODE)
        try:
            while not self.friend_stop.is_set():
                async with desk.lock:
                    await self.friend_presence_step(desk, identity)
                try:
                    await asyncio.wait_for(self.friend_stop.wait(), self.cfg.friend_poll)
                except asyncio.TimeoutError:
                    pass
        except OSError:
            pass   # The studio connection closed during a push.
        finally:
            try:
                await self.friend_release(desk)
                for game in desk.retiring:
                    await self.call('delete', *game)
                if desk.presence is not None:
                    await self.call('delete_presence', *desk.presence)
            finally:
                desk.presence, desk.owner, desk.rows = None, None, {}
                desk.listed_at = desk.beat_at = float('-inf')
                desk.beat_status = None
                desk.retiring.clear()
                desk.dismiss.clear()

    def record_presence_attempt(self, desk, status, answer):
        delay = self.presence_backoff.delay(status, answer, self.cfg.friend_poll)
        now = time.monotonic()
        if retryable(status, answer):
            self.presence_retry_at = now + delay
            desk.beat_at = float('-inf')
        else:
            self.presence_retry_at = float('-inf')
            desk.beat_at = now

    async def friend_register(self, desk, identity):
        now = time.monotonic()
        if now < self.presence_retry_at or now - desk.beat_at < self.cfg.friend_roster_poll:
            return
        status, answer = await self.call('create_presence', identity, self.cfg.player_name(), desk.tag_key)
        self.record_presence_attempt(desk, status, answer)
        if status != 201:
            return
        presence, token = answer.get('presence_id'), answer.get('token')
        if (not isinstance(presence, str) or not PAIRING_ID.fullmatch(presence)
                or not isinstance(token, str) or not 0 < len(token) <= 2048):
            self.log('DD Friend: invalid presence response')
            return
        if answer.get('tag') != desk.friend_id:
            await self.call('delete_presence', presence, token)
            self.log('DD Friend: the pairing service did not confirm this player\'s tag')
            return
        desk.presence = presence, token
        desk.beat_status = answer.get('status')
        desk.statuses = desk.beat_status in (PRESENCE_AVAILABLE, PRESENCE_IN_GAME)

    async def friend_update_list(self, desk, identity, now, *, force=False, notify=True):
        if not force and now - desk.listed_at < self.cfg.friend_roster_poll:
            return
        desk.listed_at = now
        status, answer = await self.call('list_presence', identity, desk.statuses)
        if status == 200:
            rows = presence_rows(answer.get('players'), desk.friend_id, known=desk.met)
            names = Counter(name_key(row['listed_name']) for row in rows.values())
            for row in rows.values():
                key, tag = name_key(row['listed_name']), row['friend_id']
                desk.seen.pop(key, None)
                if row['new_tag'] and (key, tag) not in desk.met_warned:
                    if len(desk.met_warned) >= FRIEND_MET_LIMIT:
                        desk.met_warned.clear()
                    desk.met_warned.add((key, tag))
                    self.log(f'DD Friend: {row["listed_name"]} has a new tag, shown as {row["name"]}')
                elif names[key] == 1 and not row['new_tag']:
                    desk.seen[key] = tag
            while len(desk.seen) > FRIEND_MET_LIMIT:
                desk.seen.pop(next(iter(desk.seen)))
            if desk.engaged is not None and (peer := desk.engaged['peer']) in desk.rows:
                rows.setdefault(peer, desk.rows[peer])
            changed = friend_list_shown(rows) != friend_list_shown(desk.rows)
            desk.rows = rows
            if notify and changed:
                await self.send('olPushNotificationMessage', push_notification(1),
                                f'DD Friend: {len(rows)} listed, list changed')

    async def friend_presence_step(self, desk, identity):
        now = time.monotonic()
        for game, until in tuple(desk.retiring.items()):
            if now >= until:
                del desk.retiring[game]
                await self.call('delete', *game)
        if desk.engaged is not None and not desk.engaged.get('paired'):
            await self.friend_notes_step(desk, desk.engaged)
        if self.friend_stop.is_set():
            return
        busy = self.friend_busy()
        if busy and not desk.statuses:
            if desk.presence is not None:
                presence, desk.presence = desk.presence, None
                await self.call('delete_presence', *presence)
            return
        now = time.monotonic()
        if desk.presence is None and not busy:
            await self.friend_register(desk, identity)
            now = time.monotonic()
        status_now = (PRESENCE_IN_GAME if busy else PRESENCE_AVAILABLE) if desk.statuses else None
        interval = FRIEND_BUSY_HEARTBEAT if busy else self.cfg.friend_heartbeat
        due = status_now != desk.beat_status or now - desk.beat_at >= interval or (desk.dismiss and not busy)
        if desk.presence is not None and due and now >= self.presence_retry_at:
            dismiss = desk.dismiss[:FRIEND_DISMISS_LIMIT]
            status, answer = await self.call('heartbeat_presence', *desk.presence, dismiss, status_now)
            self.record_presence_attempt(desk, status, answer)
            if status == 200:
                desk.beat_status = status_now
                del desk.dismiss[:len(dismiss)]
                knocks = answer.get('knocks')
                if desk.engaged is None and not self.friend_busy() and isinstance(knocks, list):
                    for knock in knocks[:5]:
                        if await self.friend_take_knock(desk, identity, knock):
                            break
            elif status in (401, 403, 404):
                desk.presence = None
                desk.dismiss.clear()
            elif status == 400 and desk.statuses:
                desk.statuses = False
        if not busy:
            await self.friend_update_list(desk, identity, now)

    @staticmethod
    def friend_game(answer, role):
        game_id, token = answer.get('game_id'), answer.get(f'{role}_token')
        if (isinstance(game_id, str) and PAIRING_ID.fullmatch(game_id)
                and isinstance(token, str) and 0 < len(token) <= 2048):
            return game_id, token
        return None

    @staticmethod
    def friend_decline(desk, game_id):
        if game_id not in desk.dismiss:
            desk.dismiss = (desk.dismiss + [game_id])[-FRIEND_SNUB_LIMIT:]
        return False

    def friend_snub(self, desk, engaged, *, network=True):
        until = time.monotonic() + FRIEND_SNUB
        for who in (engaged['friend_id'], engaged['presence_id'], engaged['block'] if network else None):
            if who is not None:
                desk.snubbed.pop(who, None)
                desk.snubbed[who] = until
        while len(desk.snubbed) > FRIEND_SNUB_LIMIT:
            desk.snubbed.pop(next(iter(desk.snubbed)))
        self.friend_decline(desk, engaged['knock'])

    def friend_strike(self, desk, engaged, why, *, network=True):
        if engaged['role'] != 'invitee' or engaged['accepted']:
            return
        now = time.monotonic()

        def count(key):
            times = [at for at in desk.strikes.pop(key, ()) if now - at < FRIEND_STRIKE_WINDOW]
            desk.strikes[key] = [*times[-(FRIEND_STRIKES - 1):], now]
            return len(desk.strikes[key])

        own = count(engaged['friend_id'])
        block = engaged['block'] if network else None
        shared = count(block) if block else 0
        while len(desk.strikes) > FRIEND_SNUB_LIMIT:
            desk.strikes.pop(next(iter(desk.strikes)))
        if own >= FRIEND_STRIKES or shared >= FRIEND_STRIKES:
            self.friend_snub(desk, engaged, network=shared >= FRIEND_STRIKES)
            self.log(f'DD Friend: repeated knocks ended without a game (last: {why})')

    async def friend_take_knock(self, desk, identity, knock):
        if not isinstance(knock, dict):
            return False
        tag, sender, code, game_id = (knock.get(field) for field in ('tag', 'from', 'code', 'game_id'))
        if not isinstance(game_id, str) or not PAIRING_ID.fullmatch(game_id):
            return False
        if (not isinstance(tag, str) or not FRIEND_ID.fullmatch(tag)
                or not isinstance(sender, str) or not PAIRING_ID.fullmatch(sender)
                or not isinstance(code, str) or not FRIEND_CODE.fullmatch(code)):
            return self.friend_decline(desk, game_id)
        block = knock.get('block')
        block = f'block:{block}' if isinstance(block, str) and FRIEND_ID.fullmatch(block) else None
        now = time.monotonic()
        desk.snubbed = {who: until for who, until in desk.snubbed.items() if until > now}
        own_strikes = any(now - at < FRIEND_STRIKE_WINDOW for at in desk.strikes.get(tag, ()))
        if tag in desk.snubbed or sender in desk.snubbed or (block in desk.snubbed and own_strikes):
            return self.friend_decline(desk, game_id)
        account = friend_account(tag)
        if account in (desk.account, desk.login_account):
            return self.friend_decline(desk, game_id)
        row = desk.rows.get(account)
        if row is None:
            name = knock.get('name')
            if (not isinstance(name, str) or not PRESENCE_NAME.fullmatch(name) or not name.strip()
                    or any(name_key(name) == name_key(peer['listed_name']) for peer in desk.rows.values())):
                return self.friend_decline(desk, game_id)
            key = name_key(name)
            row = dict(listed_name=name, name=name, friend_id=tag, mark=knock.get('mark'))
            if tag not in (desk.met.get(key), desk.seen.get(key)):
                row['name'] = f'{name}#{friend_mark(row)}'
        elif row['friend_id'] != tag:
            return self.friend_decline(desk, game_id)
        status, answer = await self.call('join_friend_game', identity, code, self.cfg.player_name())
        game = self.friend_game(answer, 'join') if status == 200 else None
        if game is None:
            return False
        if game[0] != game_id:
            await self.call('delete', *game)
            return self.friend_decline(desk, game_id)
        desk.engaged = dict(role='invitee', game=game, peer=account, peer_name=row['name'],
                            listed_name=row['listed_name'], friend_id=tag, presence_id=sender, block=block,
                            knock=game_id, uuid=None, accepted=False, cursor=0, matched=False,
                            until=time.monotonic() + FRIEND_JOIN_CONFIRM)
        return True

    async def friend_note(self, desk, peer, case, what, payload=None):
        await self.send('olChatMessage', chat_message(peer, desk.login_account, case,
                                                     u32(case) if payload is None else payload), what)

    async def friend_post_note(self, engaged, case, payload):
        note = encode_friend_note(case, payload)
        if note is None:
            return False
        status, _ = await self.call('post_note', *engaged['game'], note)
        return status == 200

    def stop_friend_wait(self, engaged):
        if engaged is not None and self.friend_search is engaged and not self.result_sent:
            self.friend_search_stop.set()
            return True
        return False

    async def friend_release(self, desk, *, snub=False):
        engaged, desk.engaged = desk.engaged, None
        if engaged is not None:
            self.stop_friend_wait(engaged)
            if snub and engaged['role'] == 'invitee' and engaged['uuid'] is None:
                self.friend_snub(desk, engaged)
            await self.call('delete', *engaged['game'])

    async def friend_end_note(self, desk, engaged, case, payload):
        self.stop_friend_wait(engaged)
        if await self.friend_post_note(engaged, case, payload):
            desk.engaged = None
            desk.retiring[engaged['game']] = time.monotonic() + FRIEND_REPLY_GRACE
        else:
            await self.friend_release(desk)

    async def friend_notes_step(self, desk, engaged):
        status, answer = await self.call('heartbeat', *engaged['game'])
        if engaged.get('paired'):
            return
        gone = status in (401, 403, 404)
        now = time.monotonic()
        if now >= engaged['until'] or gone:
            if gone:
                self.friend_strike(desk, engaged, 'its game ended')
            waiting = self.stop_friend_wait(engaged)
            await self.friend_release(desk, snub=not gone)
            if engaged['accepted'] and waiting:
                await self.refuse_friend_search('the accepted invitation ended before matchmaking')
            elif not engaged['accepted']:
                if engaged['role'] == 'challenger':
                    await self.friend_note(desk, engaged['peer'], CHAT_UNAVAILABLE, 'DD Friend: invitation ended')
                elif engaged['uuid'] is not None:
                    await self.friend_note(desk, engaged['peer'], CHAT_WITHDRAW, 'DD Friend: invitation ended')
            return
        if status != 200 or answer.get('state') != 'matched':
            return
        if not engaged['matched']:
            engaged['matched'] = True
            engaged['until'] = now + (FRIEND_FIRST_NOTE_WAIT if engaged['role'] == 'invitee' else FRIEND_KNOCK_LIFETIME)
        if (note := engaged.get('outgoing')) is not None:
            posted, _ = await self.call('post_note', *engaged['game'], note)
            if posted == 200:
                engaged['outgoing'] = None
        count = answer.get('peer_notes')
        if type(count) is int and count > engaged['cursor']:
            await self.friend_read_notes(desk, engaged)

    async def friend_read_notes(self, desk, engaged):
        status, answer = await self.call('get_notes', *engaged['game'], engaged['cursor'])
        notes = answer.get('notes')
        if status != 200 or not isinstance(notes, list):
            return
        for row in notes[:32]:
            if desk.engaged is not engaged:
                return
            seq = row.get('seq') if isinstance(row, dict) else None
            if type(seq) is int and engaged['cursor'] < seq <= 32:
                engaged['cursor'] = seq
                if (note := decode_friend_note(row.get('note'))) is not None:
                    await self.friend_receive_note(desk, engaged, *note)

    async def friend_receive_note(self, desk, engaged, case, payload):
        peer = engaged['peer']
        reply = reply_payload(case, payload)
        if engaged['role'] == 'invitee':
            if case == CHAT_CHALLENGE and engaged['uuid'] is None:
                try:
                    out, challenge = deliver_challenge(payload, engaged['peer_name'], peer, desk.account, desk.platform,
                                                       local_account=desk.login_account, local_name=self.cfg.player_name())
                except ChallengeRefused as error:
                    self.log(f'DD Friend: challenge refused for {error}')
                    self.friend_strike(desk, engaged, 'refused for its settings')
                    await self.friend_post_note(engaged, CHAT_REFUSE, u32(CHAT_REFUSE) + u8(REFUSE_REASON_SETTINGS))
                    await self.friend_end_note(desk, engaged, CHAT_UNAVAILABLE, u32(CHAT_UNAVAILABLE))
                    return
                except ValueError as error:
                    self.log(f'DD Friend: unreadable challenge ({error})')
                    await self.friend_release(desk, snub=True)
                    return
                engaged['uuid'] = challenge['uuid'].hex()
                engaged['innings'] = challenge_innings(challenge['rest'])
                engaged['until'] = time.monotonic() + FRIEND_KNOCK_LIFETIME
                await self.friend_note(desk, peer, case, 'DD Friend: challenge received', out)
                order = 'sender-first' if challenge['id_a'] == peer else 'receiver-first'
                third = 'empty' if challenge['third'] == string('') else 'account'
                self.log(f"DD Friend: delivered challenge payload={len(out)} class={challenge['kind_class']} "
                         f"kind={challenge['game_kind']} flag={challenge['flag']} order={order} third={third} "
                         f"sender_i32={0 < peer < 2**31} receiver_i32={0 < desk.login_account < 2**31} "
                         f"tail={len(challenge['rest'])} innings={engaged['innings']}")
            elif case == CHAT_WITHDRAW and reply is not None:
                self.friend_strike(desk, engaged, 'withdrawn')
                if engaged['uuid'] is not None:
                    await self.friend_note(desk, peer, case, 'DD Friend: challenge withdrawn', reply)
                await self.friend_release(desk)
            return
        if case == CHAT_REFUSE and payload == u32(CHAT_REFUSE) + u8(REFUSE_REASON_SETTINGS):
            engaged['server_refused'] = True
            self.log('DD Friend: the peer server refused a game setting')
            return
        if reply is None or case not in (CHAT_REVIEW, CHAT_ACCEPT, *CHAT_INVITEE_END):
            return
        if engaged['accepted'] and case in (CHAT_REVIEW, CHAT_ACCEPT):
            return
        if case == CHAT_REFUSE and engaged.get('server_refused'):
            case, reply = CHAT_UNAVAILABLE, u32(CHAT_UNAVAILABLE)
        if case == CHAT_ACCEPT:
            engaged['accepted'] = True
            desk.remember_met(engaged['listed_name'], engaged['friend_id'])
        await self.friend_note(desk, peer, case, f'DD Friend: challenge reply {case}', reply)
        if case in CHAT_INVITEE_END:
            await self.friend_release(desk)

    async def on_chat(self, body):
        desk = self.friend_desk()
        if desk is None:
            return
        try:
            chat = parse_chat(body)
        except ValueError as error:
            self.log(f'olChatMessage could not be read ({error})')
            return
        if chat['sender'] != desk.login_account or chat['from_channel'] or chat['to_channel']:
            return
        case, target, payload = chat['case'], chat['target'], chat['payload']
        async with desk.lock:
            engaged = desk.engaged
            if case == CHAT_CHALLENGE:
                await self.friend_challenge(desk, target, payload)
            elif engaged is not None and target == engaged['peer'] and reply_payload(case, payload) is not None:
                if engaged['role'] == 'challenger' and case == CHAT_WITHDRAW:
                    await self.friend_end_note(desk, engaged, case, payload)
                elif engaged['role'] == 'invitee' and engaged['uuid'] is not None and not engaged['accepted']:
                    if case == CHAT_ACCEPT:
                        engaged['accepted'] = True
                        desk.remember_met(engaged['listed_name'], engaged['friend_id'])
                        await self.friend_post_note(engaged, case, payload)
                    elif case == CHAT_REVIEW:
                        await self.friend_post_note(engaged, case, payload)
                    elif case in CHAT_INVITEE_END:
                        if case == CHAT_REFUSE:
                            self.friend_strike(desk, engaged, 'refused by this player', network=False)
                        await self.friend_end_note(desk, engaged, case, payload)

    async def friend_challenge(self, desk, target, payload):
        if not self.friend_busy():
            await self.friend_release(desk)
            row = desk.rows.get(target)
            identity = self.cfg.identity_for_mode(FRIEND_MODE)
            if row is None or row['busy']:
                await self.friend_update_list(desk, identity, time.monotonic(), force=True)
                row = desk.rows.get(target)
            if row is not None and not row['busy'] and await self.friend_knock(desk, identity, row, payload):
                return
        await self.friend_note(desk, target, CHAT_UNAVAILABLE, 'DD Friend: player unavailable')

    async def friend_knock(self, desk, identity, row, payload):
        try:
            challenge = parse_challenge(payload)
        except ValueError as error:
            self.log(f'DD Friend: own challenge settings: unreadable header ({error})')
            return False
        if (challenge['kind_class'] != CHALLENGE_CLASS or challenge['game_kind'] != FRIEND_GAME_KIND
                or challenge['sender'] != desk.login_account or challenge['peer'] != row['account']
                or challenge['uuid'] == bytes(16)):
            return False
        try:
            options = challenge_options(challenge['rest'])
        except ChallengeSettingsError as error:
            self.log(f'DD Friend: own challenge settings: {error}')
            return False
        self.log(f'DD Friend: own challenge settings: {challenge_settings_text(options)}')
        innings = _option_innings(options)
        if not desk.warned_name and (name := _Reader(challenge['name']).string()) != self.cfg.name:
            self.log(f'DD Friend: the game uses {name!r}, pairing uses {self.cfg.name!r}. '
                     f'Set BB_USER_NAME={self.cfg.name} for both processes.')
            desk.warned_name = True
        note = encode_friend_note(CHAT_CHALLENGE, payload)
        if note is None:
            return False
        if desk.presence is None:
            await self.friend_register(desk, identity)
            if desk.presence is None:
                return False
        status, answer = await self.call('create_friend_game', identity, self.cfg.player_name())
        game = self.friend_game(answer, 'host') if status == 201 else None
        if game is None:
            return False
        code = answer.get('code')
        if isinstance(code, str) and FRIEND_CODE.fullmatch(code):
            status, answer = await self.call('knock', row['presence_id'], desk.presence, game, code)
            if status == 200 and answer.get('delivered') is True:
                desk.engaged = dict(role='challenger', game=game, peer=row['account'], peer_name=row['name'],
                                    listed_name=row['listed_name'], friend_id=row['friend_id'],
                                    uuid=challenge['uuid'].hex(), innings=innings,
                                    accepted=False, cursor=0, outgoing=note,
                                    matched=False, until=time.monotonic() + FRIEND_KNOCK_ANSWER)
                return True
        await self.call('delete', *game)
        return False

    async def refuse_friend_search(self, reason):
        self.log(f'DD Friend: {reason}')
        empty = bytes(16)
        session = descriptor(endpoint(self.cfg.descriptor_address, self.cfg.descriptor_port), empty, self.cfg.ticket)
        await self.send('olChallengeMatchResult', match_result(False, 0, (0,) * 5, empty, (), session), reason)

    async def on_invite(self, body):
        """The challenger waits in the private queue. The invitee's search accepts it."""
        if self.cfg.shutting_down:
            return
        desk = self.friend_desk()
        if desk is None or self.cfg.control != CONTROL_STOCK:
            await self.refuse_friend_search('friend play is unavailable on this connection')
            return
        try:
            req = parse_h2h(body, invite=True)
        except ValueError as error:
            await self.refuse_friend_search(f'could not read the invite search ({error})')
            return
        async with desk.lock:
            engaged = desk.engaged
            key = engaged['uuid'] if engaged is not None else None
            if (req['mode'] != FRIEND_MODE or req['ticket']['ids'][0] != desk.login_account or key is None
                    or req['key'] not in (key, UUID(bytes_le=bytes.fromhex(key)).hex)
                    or time.monotonic() >= engaged['until']):
                await self.refuse_friend_search('no current DD friend challenge matches this search')
                return
            if self.friend_busy():
                if self.friend_search is engaged and not self.result_sent:
                    await self.send('olChallengeMatchingStatus', bytes(12), 'DD Friend: still searching')
                else:
                    await self.refuse_friend_search('a match or search is already active')
                return
            innings = engaged['innings']
            host = engaged['role'] == 'challenger'
            own, peer = desk.login_account, engaged['peer']
            req.update(friend_role='host' if host else 'join', friend_innings=innings, friend_challenge=engaged,
                       participants={'host': own if host else peer, 'join': peer if host else own})
            if not host and not engaged['accepted']:
                engaged['accepted'] = True
                desk.remember_met(engaged['listed_name'], engaged['friend_id'])
                await self.friend_post_note(engaged, CHAT_ACCEPT, u32(CHAT_ACCEPT))
            self.friend_search = engaged
            self.friend_search_stop.clear()
            self.result_sent = False
            await self.send('olChallengeMatchingStatus', bytes(12), 'DD Friend: searching')
            if not self.cfg.shutting_down:
                self.task = asyncio.create_task(self.search_friend(req, desk, engaged, key))

    async def open_friend_match(self, identity, role, settings):
        """Keep the token long enough to release a private game if the search is cancelled."""
        if role == 'host':
            call = self.call('create', identity, settings, self.name)
        else:
            call = self.call('join_quick', identity, self.name, settings)
        request = asyncio.create_task(call)
        try:
            return await asyncio.shield(request)
        except asyncio.CancelledError:
            status, answer = await request
            if status == (201 if role == 'host' else 200) and (game := self.friend_game(answer, role)):
                await self.call('delete', *game)
            raise

    async def pause_friend_search(self, delay):
        try:
            return await asyncio.wait_for(self.friend_search_stop.wait(), delay)
        except asyncio.TimeoutError:
            return False

    async def search_friend(self, req, desk, engaged, key):
        identity = self.cfg.identity_for_mode(FRIEND_MODE, key, innings=req['friend_innings'])
        role = req['friend_role']
        self.name = self.cfg.player_name()
        settings = search_settings(req)
        backoff = SearchBackoff(self.log)
        cancelled = False
        try:
            while (not self.friend_search_stop.is_set() and desk.engaged is engaged
                   and time.monotonic() < engaged['until']):
                status, answer = await self.open_friend_match(identity, role, settings)
                if status == (201 if role == 'host' else 200):
                    game = self.friend_game(answer, role)
                    if game is None:
                        raise ValueError('invalid private pairing session')
                    self.game = (*game, role)
                    if self.friend_search_stop.is_set() or desk.engaged is not engaged:
                        return
                    self.relay = relay_of(answer, self.cfg.service[0])
                    if role == 'host':
                        await self.wait_as_host(req, identity)
                    else:
                        await self.joined(req, answer, 'friend invite')
                    return
                if (role == 'join' and status == 404) or retryable(status, answer):
                    if await self.pause_friend_search(backoff.delay(status, answer, self.cfg.poll)):
                        return
                    continue
                raise ValueError(f'private pairing request returned {status} {error_code(answer)}')
            if not self.friend_search_stop.is_set() and desk.engaged is engaged:
                await self.refuse_friend_search('the private wait expired')
        except asyncio.CancelledError:
            cancelled = True
            raise
        except (ValueError, OSError, KeyError, TypeError) as error:
            if not self.result_sent and not self.friend_search_stop.is_set() and desk.engaged is engaged:
                await self.refuse_friend_search(f'private search ended ({error})')
        finally:
            self.friend_search = None
            if not cancelled and not self.result_sent:
                game, self.game = self.game, None
                if game is not None:
                    self.cfg.game_control.matches.pop(game[0], None)
                    self.cfg.board.withdraw(game[0])
                    await self.call('delete', game[0], game[1])
                self.fixture_id = self.dd_match = None
                async with desk.lock:
                    if desk.engaged is engaged:
                        await self.friend_release(desk)

    @staticmethod
    def friend_peer_settings(req, settings, peer_role, values):
        if (values is None or settings.get('mode') != FRIEND_MODE
                or settings.get('account') != str(req['participants'][peer_role])):
            raise ValueError('the private queue returned different participant or team settings')

    async def finish_friend_challenge(self, req):
        desk, engaged = self.friend_desk(), req['friend_challenge']
        if desk is None:
            return
        async with desk.lock:
            if desk.engaged is engaged:
                desk.remember_met(engaged['listed_name'], engaged['friend_id'])
                if engaged['role'] == 'challenger' and not engaged['accepted']:
                    engaged['accepted'] = True
                    await self.friend_note(desk, engaged['peer'], CHAT_ACCEPT, 'DD Friend: invitation accepted')
                desk.engaged = None
                desk.retiring[engaged['game']] = time.monotonic() + FRIEND_REPLY_GRACE

    async def on_request(self, body):
        if self.cfg.shutting_down:
            return
        self.searches += 1
        ranked_checked = self.arena_menu.clock() < self.arena_menu.ranked_check_until
        self.arena_menu.ranked_check_until = 0.0
        menu_mode = self.arena_menu.take()
        try:
            req = parse_h2h(body, menu_mode)
        except ValueError:
            req = None
        mode = req['mode'] if req is not None else (
            menu_mode if menu_mode == 'coop' else 'unknown')
        if not is_pairing_mode_key(mode) or mode not in self.cfg.modes:
            self.log(f'H2H search {self.searches}: {mode} is not available in the head-to-head beta yet')
            await self.stop('a new search')
            self.result_sent = False
            return
        self.log(f'H2H search {self.searches}: {mode}, team {req["team"]} (also {req["team2"]} at +46), pitcher '
                 f'{req["pitcher"]:#x}, rating byte {req["rating"]}, record {hashlib.sha256(req["record"]).hexdigest()[:12]}, '
                 f'fixed {req["fixed"].hex(" ")}, tail {req["tail"].hex(" ")}')
        if mode in (RANKED_MODE, EVENT_MODE, BR_MODE):
            entry_pending = False
            try:
                if mode == EVENT_MODE:
                    if not self.cfg.event_prepare or self.cfg.control != CONTROL_STOCK:
                        raise ValueError('Event matchmaking requires stock game control')
                    req['event_id'], req['event_week'], req['event_run'], req['frozen_squad'] = self.cfg.event_prepare()
                    self.require_current_event(req)
                    entry_pending = self.cfg.game_control.event_pending(req['event_id'], req['event_run'])
                    if entry_pending:
                        raise ValueError('Wait for the previous Event result before searching again')
                elif mode == BR_MODE:
                    if not self.cfg.br_prepare or self.cfg.control != CONTROL_STOCK:
                        raise ValueError('Battle Royale matchmaking requires stock game control')
                    req['br_run'], req['frozen_squad'] = self.cfg.br_prepare()
                    entry_pending = self.cfg.game_control.entry_pending(br_run=req['br_run'])
                    if entry_pending:
                        raise ValueError('Wait for the previous Battle Royale result before searching again')
                else:
                    if not ranked_checked or not self.cfg.ranked_prepare or self.cfg.control != CONTROL_STOCK:
                        raise ValueError('a fresh solo Ranked squad check and stock game control are required')
                    req['season'], req['frozen_squad'] = self.cfg.ranked_prepare()
            except ValueError as error:
                if not entry_pending:
                    await self.stop('a new search')
                    self.result_sent = False
                self.log(f'{mode} search refused: {error}')
                empty = bytes(16)
                session = descriptor(endpoint(self.cfg.descriptor_address, self.cfg.descriptor_port), empty,
                                     self.cfg.ticket)
                await self.send('olChallengeMatchResult', match_result(False, 0, (0,) * 5, empty, (), session),
                                f'olChallengeMatchResult ({mode} admission refused)')
                return
        await self.send('olChallengeMatchingStatus', bytes(12), 'olChallengeMatchingStatus (zeros: searching)')
        await self.stop('a new search')
        desk = self.friend_desk()
        if desk is not None:
            async with desk.lock:
                await self.friend_release(desk)
        self.result_sent = False
        if not self.cfg.shutting_down:
            self.task = asyncio.create_task(self.search(req))

    async def on_cancel(self, body):
        self.log(f'H2H cancel ({body.hex(" ")})')
        self.arena_menu.cancel()
        if self.result_sent:
            # The game sends this right after it accepted a MatchResult (its search is over,
            # in-game-s3.md), often before the peer's server has seen the match on its heartbeat.
            # Deleting the pairing game here would take the match away from the peer, so the game,
            # its heartbeats and the fixture stay; a new search or the end of the game connection
            # ends them.
            self.log('H2H cancel after the MatchResult: the search is over; the match, the pairing '
                     'game and the fixture stay')
            return
        friend_search = self.friend_search
        await self.stop('cancelled by the player')
        desk = self.friend_desk()
        if desk is not None:
            async with desk.lock:
                engaged = desk.engaged
                if engaged is not None and (friend_search is None or engaged is friend_search):
                    case = CHAT_WITHDRAW if engaged['role'] == 'challenger' else CHAT_REFUSE
                    await self.friend_end_note(desk, engaged, case, u32(case))

    async def close(self):
        if self.cfg.shutting_down and self.task is not None:
            self.task.cancel()
        if self.friend_task is not None:
            self.friend_stop.set()
            await self.friend_task
        game = self.game
        if self.cfg.shutting_down and self.result_sent and self.cfg.control == CONTROL_STOCK:
            # Leave the pairing game for the peer. The control stream owns the final
            # report and a passive watch here could race its POST with no record.
            return
        if (game is not None and self.result_sent and game[0] not in self.settled
                and self.cfg.control == CONTROL_STOCK):
            self.cfg.game_control.check_progress(game[0])
            match = self.cfg.game_control.matches.get(game[0], {})
            if match.get('abandoned'):
                await self.stop('abandoned')
                return
            report = result_report(match.get('score'), side_of(game[2]))
            if (match.get('release_handle') is not None
                    or report and report['reason'] == 'finished' and not match.get('control_ended')):
                return  # The independent control stream or settlement still owns the match.
            self.dd_match = None
            # The match may still be on, or just over: the other side's server settles it with its
            # own report (a copy that vanished never reports), so the pairing game is left to it
            # and expires by itself. This side still learns the settlement if it can.
            self.game = None
            task, self.task = self.task, None
            if task is not None and not task.done():
                task.cancel()
            self.log(f'pairing: game {game[0][:8]} left for the other side to settle (game connection closed)')
            if not self.watch_casual_end(game) and (self.settling is None or self.settling.done()):
                self.settling = self.start_watch(game, None)
            return
        await self.stop('game connection closed')

    async def stop(self, why):
        task, self.task = self.task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        game, self.game = self.game, None
        self.dd_match = None
        # The game sends olChallengeCancelRequest right after it accepted a MatchResult too (its
        # search is over: in-game-s3.md). Once the result went out the match is on and the
        # fixture stays until it expires or a new search replaces it.
        ends = not self.result_sent or why == 'a new search'
        if self.fixture_id is not None and ends and self.cfg.board.withdraw(self.fixture_id):
            self.log(f'fixture {self.fixture_id[:8]} withdrawn ({why})')
        if ends:
            self.fixture_id = None
        if game is not None:
            match = self.cfg.game_control.matches.get(game[0], {})
            if ends and not self.result_sent and getattr(match.get('casual'), 'mode', None) == FRIEND_MODE:
                self.cfg.game_control.matches.pop(game[0], None)
            if self.cfg.game_control.matches.get(game[0], {}).get('abandoned'):
                self.release_control(game[0])
                return
            if why == 'a new search':
                if (self.cfg.game_control.matches.get(game[0], {}).get('release_handle') is not None
                        or self.watch_casual_end(game)):
                    return  # Let the old fixture settle while the new search proceeds.
            status, answer = await self.call('delete', game[0], game[1])
            self.log(f'pairing: DELETE game {game[0][:8]} ({why}) -> {status}'
                     + ('' if status == 200 else f' {error_code(answer)}'))

    async def search(self, req):
        try:
            self.name = self.cfg.player_name()
            identity = self.cfg.identity_for_mode(req['mode'])
            if req['mode'] == RANKED_MODE:
                identity['build'] += f'.season{req["season"]}'
            elif req['mode'] == EVENT_MODE:
                identity['build'] += f'.event-{req["event_id"]}'
                if req['event_week'] is not None:
                    identity['build'] += f'.w{req["event_week"]}'
            await self._search(req, identity)
        except EventRotationEnded as error:
            await self.refuse_event_search(error)
        except asyncio.CancelledError:
            raise
        except Exception as error:      # a pairing failure must not end the game connection
            self.log(f'pairing: search stopped by an error: {error!r}')

    def require_current_event(self, req):
        if req['mode'] == EVENT_MODE and not self.cfg.event_current(req['event_id'], req['event_week']):
            raise EventRotationEnded('The Event week has ended.')

    async def refuse_event_search(self, error):
        self.log(f'events search refused: {error}')
        game, self.game = self.game, None
        self.dd_match = None
        if self.fixture_id is not None:
            self.cfg.board.withdraw(self.fixture_id)
            self.fixture_id = None
        if game is not None:
            await self.call('delete', game[0], game[1])
        empty = bytes(16)
        session = descriptor(endpoint(self.cfg.descriptor_address, self.cfg.descriptor_port), empty, self.cfg.ticket)
        await self.send('olChallengeMatchResult', match_result(False, 0, (0,) * 5, empty, (), session),
                        'olChallengeMatchResult (Event week ended)')

    async def _search(self, req, identity):
        settings = search_settings(req)
        self.settings = settings
        backoff = SearchBackoff(self.log)
        unanswered_join = False
        while True:
            self.require_current_event(req)
            status, answer = await self.call('join_quick', identity, self.name, settings)
            if status == 200:
                await self.joined(req, answer, 'quick')
                return
            if retryable(status, answer):
                if status == 0 and not unanswered_join:
                    self.log('pairing: a quick join got no answer; it may have taken a game this copy cannot see')
                    unanswered_join = True
                await asyncio.sleep(backoff.delay(status, answer, self.cfg.poll))
                continue
            if status != 404:
                self.log(f'pairing: join quick -> {status} {error_code(answer)}; the search stays open')
                return
            self.log('pairing: join quick -> 404 no_open_game; creating an open game')
            self.require_current_event(req)
            status, answer = await self.call('create', identity, settings, self.name)
            if retryable(status, answer):
                await asyncio.sleep(backoff.delay(status, answer, self.cfg.poll))
                continue
            if status != 201:
                self.log(f'pairing: create -> {status} {error_code(answer)}; the search stays open')
                return
            self.game = (answer['game_id'], answer['host_token'], 'host')
            self.relay = relay_of(answer, self.cfg.service[0])
            self.log(f'pairing: created open game {answer["game_id"][:8]} (host); waiting for an opponent')
            if not await self.wait_as_host_then_join(req, identity):
                return

    async def join_older(self, identity, game_id, req=None):
        status, answer = await self.call('join_game', identity, game_id, self.name, self.settings)
        if status != 0 or not retryable(status, answer):
            return status, answer
        listed, listing = await self.call('list_games', identity)
        games = listing.get('games')
        if listed != 200 or not isinstance(games, list) or not any(
                isinstance(game, dict) and game.get('game_id') == game_id for game in games):
            self.log(f'pairing: join of {game_id[:8]} got no answer and the game could not be verified open')
            return status, answer
        if req is not None:
            self.require_current_event(req)
        return await self.call('join_game', identity, game_id, self.name, self.settings)

    async def wait_as_host_then_join(self, req, identity):
        """After creating a game: wait as its host. When an older open game turned up, ours is given
        up and that one joined. True: start the search over (that join failed)."""
        moved = await self.wait_as_host(req, identity)
        if moved is None:
            return False
        self.require_current_event(req)
        status, answer = await self.join_older(identity, moved, req)
        if status == 200:
            await self.joined(req, answer, f'older game {moved[:8]}')
            return False
        self.log(f'pairing: join {moved[:8]} -> {status} {error_code(answer)}; starting over')
        await asyncio.sleep(max(self.cfg.poll, random.uniform(0.2, 2.0)))
        return True

    async def wait_as_host(self, req, identity):
        """Heartbeats until matched (then the result is sent and heartbeats go on). Returns the
        game id of an older open game when this one was given up for it."""
        game_id, token, _ = self.game
        next_list = time.monotonic() + self.cfg.list_every
        backoff = SearchBackoff(self.log)
        delay = self.cfg.poll
        friend = req.get('friend_challenge')
        desk = self.friend_desk() if friend is not None else None
        if friend is not None and desk is None:
            return None
        while True:
            if desk is None:
                await asyncio.sleep(delay)
            else:
                if await self.pause_friend_search(delay):
                    return None
                async with desk.lock:
                    if desk.engaged is not friend or self.friend_search_stop.is_set():
                        return None
                    if time.monotonic() >= friend['until']:
                        raise ValueError('the private wait expired')
            self.require_current_event(req)
            status, answer = await self.call('heartbeat', game_id, token)
            delay = backoff.delay(status, answer, self.cfg.poll)
            if retryable(status, answer):
                continue
            if status != 200:
                self.log(f'pairing: heartbeat -> {status} {error_code(answer)}; game {game_id[:8]} is gone')
                self.game = None
                if friend is not None:
                    raise ValueError('the private queue expired')
                return None
            if answer.get('state') == 'matched':
                peer = answer.get('peer_name') or 'Player'
                peer_settings = answer.get('peer_settings') or {}
                values = peer_from_settings(peer_settings)
                if desk is not None:
                    async with desk.lock:
                        if desk.engaged is not friend or self.friend_search_stop.is_set():
                            return None
                        if time.monotonic() >= friend['until']:
                            raise ValueError('the private wait expired')
                        self.friend_peer_settings(req, peer_settings, 'join', values)
                        friend['paired'] = True
                        peer = friend['peer_name']
                self.log(f'pairing: matched with {peer} (host of {game_id[:8]}), joiner settings '
                         + (f'team {values[0]} pitcher {values[1]:#x}' if values else 'none or unusable'))
                await self.found(req, game_id, 'join', peer, values or (UNKNOWN_ID, UNKNOWN_ID, req['record']),
                                 self.relay)
                await self.keep_alive(answer.get('heartbeat_interval') or 20)
                return None
            if friend is None and time.monotonic() >= next_list:
                next_list = time.monotonic() + self.cfg.list_every
                older = await self.older_game(game_id, identity)
                if older is not None:
                    self.log(f'pairing: open game {older[:8]} is older than ours; giving ours up')
                    status, _ = await self.call('delete', game_id, token)
                    self.game = None
                    return older

    async def older_game(self, mine, identity):
        """Two servers that both created a game at once: the oldest open game survives (ties: the
        smaller id), so exactly one of them moves."""
        status, answer = await self.call('list_games', identity)
        if status != 200:
            return None
        games = [(g.get('age', 0), g.get('game_id', '')) for g in answer.get('games', [])]
        if not any(gid == mine for _, gid in games) or len(games) < 2:
            return None
        survivor = sorted(games, key=lambda g: (-g[0], g[1]))[0][1]
        return survivor if survivor != mine else None

    async def joined(self, req, answer, how):
        game_id = answer['game_id']
        self.game = (game_id, answer['join_token'], 'join')
        peer = answer.get('host_name') or 'Player'
        settings = answer.get('settings') or {}
        values = peer_from_settings(settings)
        friend = req.get('friend_challenge')
        if friend is not None:
            self.friend_peer_settings(req, settings, 'host', values)
            friend['paired'] = True
            peer = friend['peer_name']
        self.log(f'pairing: joined {game_id[:8]} ({how}); matched with {peer}, host settings '
                 + (f'team {values[0]} pitcher {values[1]:#x}' if values else 'unusable'))
        self.relay = relay_of(answer, self.cfg.service[0])
        await self.found(req, game_id, 'host', peer, values or (UNKNOWN_ID, UNKNOWN_ID, req['record']),
                         self.relay, host_stadium_id=settings.get('stadium_id') if values else None)
        await self.keep_alive(answer.get('heartbeat_interval') or 20)

    async def offer_fixture(self, game_id, peer_role, relay, peer_name='Player', participants=None):
        """Publish the match for the runtime and wait briefly until it holds it."""
        if self.cfg.shutting_down:
            raise asyncio.CancelledError
        if not self.cfg.fixtures:
            return None
        host = resolve_relay_host(relay.get('host')) if isinstance(relay, dict) else None
        if host is None:
            self.log('fixture: the pairing service named no usable relay (an IPv4 address or a name '
                     'that resolves to one); none published')
            return None
        relay = {**relay, 'host': host}
        role = 'host' if peer_role == 'join' else 'join'
        fixture = self.cfg.board.publish(game_id, role, relay, control=self.cfg.control)
        self.fixture_id = game_id
        if self.cfg.control == CONTROL_STOCK:
            if self.dd_match is not None:
                self.dd_match.teams['away' if role == 'host' else 'home']['owner_name'] = peer_name
            self.cfg.game_control.register(game_id, role, self.name, peer_name, owner=self, casual=self.dd_match,
                                           participants=participants)
        self.log(f'fixture {game_id[:8]} published: role {role}, relay {relay["host"]}:{relay["port"]}, '
                 f'control {self.cfg.control}')
        wait = self.cfg.fixture_wait_for(role)
        if await self.cfg.board.wait_taken(game_id, wait):
            self.log(f'fixture {game_id[:8]} taken by the runtime')
        else:
            self.log(f'fixture {game_id[:8]} not taken within {wait:g} s '
                     '(runtime without --show23-pvp?); the MatchResult goes out anyway')
        return fixture

    async def exchange_dd_squads(self, game_id, peer_role, req=None, host_stadium_id=None):
        if self.game is None or self.game[0] != game_id or not self.cfg.dd_freeze:
            raise ValueError('DD squad handler or pairing game is missing')
        _, token, role = self.game
        req = req or {}
        ids = req.get('participants')
        peer_word = (ids[peer_role] if ids is not None else pseudonym(game_id, peer_role)) & 0xffffffff
        own_word = (ids[role] if ids is not None else pseudonym(game_id, role)) & 0xffffffff
        if not peer_word or not own_word or peer_word == own_word:
            raise ValueError('DD participant keys are unusable')
        mode = req.get('mode', 'dd_casual')
        stadium_id = None
        if mode == 'dd_casual':
            stadium_id = req.get('team2') if role == 'host' else host_stadium_id
        elif mode == FRIEND_MODE:
            stadium_id = search_settings(req)['stadium_id'] if role == 'host' else host_stadium_id
        snapshot, own = req.get('frozen_squad') or self.cfg.dd_freeze()
        now = time.monotonic()
        deadline, beat = now + DD_EXCHANGE_WAIT, now + DD_EXCHANGE_HEARTBEAT
        stored, match, misses = False, None, 0

        async def ask(what, failure, valid, *args):
            nonlocal misses
            code, answer = await self.call(what, game_id, token, *args)
            if retryable(code, answer):
                if not misses:
                    self.log(f'DD squad exchange: {what} got no usable answer ({code} {error_code(answer)}); '
                             'asking again')
                misses += 1
                return None
            if code != 200 or not valid(answer):
                raise ValueError(f'DD snapshot {failure} failed ({code} {error_code(answer)})')
            misses = 0
            return answer

        while time.monotonic() < deadline:
            self.require_current_event(req)
            if time.monotonic() >= beat:
                code, _ = await self.call('heartbeat', game_id, token)
                if code in (401, 403, 404):
                    raise ValueError(f'DD peer left during the squad exchange ({code})')
                beat = time.monotonic() + DD_EXCHANGE_HEARTBEAT
            if not stored:
                stored = await ask('put_squad', 'upload', lambda a: a.get('stored') is True, snapshot) is not None
            if stored and match is None:
                answer = await ask('peer_squad', 'download', lambda a: 'peer_squad' in a)
                if answer is not None and answer['peer_squad'] is not None:
                    peer = self.cfg.dd_restore(answer['peer_squad'])
                    if mode == EVENT_MODE:
                        if not self.cfg.event_validate_peer:
                            raise ValueError('Event squad validation is unavailable')
                        self.cfg.event_validate_peer(req['event_id'], answer['peer_squad'])
                    elif mode == BR_MODE:
                        if not self.cfg.br_validate_peer:
                            raise ValueError('Battle Royale squad validation is unavailable')
                        self.cfg.br_validate_peer(answer['peer_squad'])
                    match = self.cfg.dd_bind(own, peer, role, peer_word, mode, stadium_id)
                    if mode == RANKED_MODE:
                        match = match._replace(mode=mode, season=req['season'])
                    elif mode == EVENT_MODE:
                        match = match._replace(mode=mode, event_id=req['event_id'], event_run=req['event_run'],
                                               event_week=req['event_week'])
                    elif mode == BR_MODE:
                        match = match._replace(mode=mode, br_run=req['br_run'])
                    elif mode == FRIEND_MODE:
                        match = match._replace(friend_innings=req['friend_innings'], friend_peer=req['participants'][peer_role])
            if match is not None:
                answer = await ask('ready_squad', 'readiness', lambda a: type(a.get('peer_ready')) is bool)
                if answer is not None and answer['peer_ready']:
                    self.dd_match = match
                    label = MODE_LABELS[mode]
                    self.log(f'{label} {game_id[:8]}: both servers validated the squads (peer {peer_word:#010x})')
                    return
            if not stored:
                wait = min(DD_EXCHANGE_RETRY_MAX, DD_EXCHANGE_RETRY * 2 ** (misses - 1))
            else:
                wait = DD_EXCHANGE_POLL_MISSED if misses else DD_EXCHANGE_POLL
            await asyncio.sleep(wait)
        raise ValueError('timed out waiting for the peer to validate the DD squads')

    async def confirm_dd_peer(self, game_id, token):
        until = time.monotonic() + DD_CONFIRM_WAIT
        wait = DD_EXCHANGE_RETRY
        while True:
            status, answer = await self.call('heartbeat', game_id, token)
            if not retryable(status, answer) or time.monotonic() + wait >= until:
                return status == 200 and answer.get('state') == 'matched'
            await asyncio.sleep(wait)
            wait = min(DD_EXCHANGE_RETRY_MAX, wait * 2)

    async def found(self, req, game_id, peer_role, peer_name, peer, relay=None, *, host_stadium_id=None):
        team, pitcher, record = peer
        if peer_role == 'host' and self.cfg.test_join_delay > 0:
            self.log(f'TEST: the joiner hears of match {game_id[:8]} {self.cfg.test_join_delay:g} s later '
                     '(OLSERVER_H2H_TEST_JOIN_DELAY)')
            await asyncio.sleep(self.cfg.test_join_delay)
        gid = bytes.fromhex(game_id)
        session = descriptor(endpoint(self.cfg.descriptor_address, self.cfg.descriptor_port), gid,
                             self.cfg.ticket)
        if req['mode'] in DD_MODES:
            try:
                self.require_current_event(req)
                await self.exchange_dd_squads(game_id, peer_role, req, host_stadium_id)
                self.require_current_event(req)
                if req['mode'] == BR_MODE and not self.cfg.br_run_open(req['br_run']):
                    raise ValueError('Battle Royale entry closed while searching')
            except EventRotationEnded:
                raise
            except (ValueError, OSError) as error:
                self.log(f'{req["mode"]} {game_id[:8]}: squad exchange refused ({error})')
                game, self.game = self.game, None
                if game is not None:
                    await self.call('delete', game[0], game[1])
                body = match_result(False, 0, (0,) * 5, gid, (), session)
                await self.send('olChallengeMatchResult', body, 'olChallengeMatchResult (DD squads unavailable)')
                return False
        ids = req.get('participants')
        if ids is not None:
            fixture = await self.offer_fixture(game_id, peer_role, relay, peer_name, participants=ids)
            if fixture is None or not self.cfg.board.taken(game_id):
                raise ValueError('the runtime did not take the DD friend fixture')
        else:
            fixture = await self.offer_fixture(game_id, peer_role, relay, peer_name)
        if req['mode'] in DD_MODES and fixture is not None:
            _, token, _ = self.game
            if not await self.confirm_dd_peer(game_id, token):
                self.log(f'{req["mode"]} {game_id[:8]}: peer could not be confirmed after the fixture')
                self.cfg.game_control.matches.pop(game_id, None)
                self.cfg.board.withdraw(game_id)
                self.fixture_id = self.dd_match = self.game = None
                await self.call('delete', game_id, token)
                body = match_result(False, 0, (0,) * 5, gid, (), session)
                await self.send('olChallengeMatchResult', body, 'olChallengeMatchResult (DD peer unavailable)')
                return False
        self.require_current_event(req)
        opponent = ids[peer_role] if ids is not None else pseudonym(game_id, peer_role)
        row = opponent_row(opponent, team, pitcher, peer_name, record)
        # The result's u64 is the pairing host's id: the game copies it to challenge +0x270 and
        # Start / SyncUp compare it with the row's id (context +0xc vs +0x10): equal means "the
        # opponent hosts", so the joiner takes side 2 (away) and the host side 0 (home), as the
        # direct mode's host and joiner do.
        host_id = ids['host'] if ids is not None else pseudonym(game_id, 'host')
        body = match_result(True, host_id, (0, 0, 0, 0, 0), gid, [row], session)
        if ids is not None:
            await self.finish_friend_challenge(req)
        if self.cfg.shutting_down:
            return False
        self.result_sent = True
        await self.send('olChallengeMatchResult', body,
                        f'olChallengeMatchResult (opponent {peer_name}, id {opponent:#018x}, team {team:#x}, '
                        f'pitcher {pitcher:#x}, descriptor {self.cfg.descriptor_address}:{self.cfg.descriptor_port}, '
                        f'{len(body)} bytes)')
        return True

    def watch_casual_end(self, game):
        fixture = self.cfg.game_control.matches.get(game[0], {})
        if (fixture.get('started') and fixture.get('casual') and not fixture.get('abandoned')
                and game[0] not in self.settled):
            self.start_casual_watch(game, fixture['casual'], record=fixture.get('score'))
            return True
        return False

    def start_watch(self, game, report, settlement=None, record=None, casual=None):
        task = asyncio.create_task(self.watch_settlement(game, report, settlement, record, casual))
        self.cfg.settling.add(task)
        task.add_done_callback(self.cfg.settling.discard)
        return task

    def start_casual_watch(self, game, casual, report=None, settlement=None, record=None):
        game_id = game[0]
        task = self.casual_watches.get(game_id)
        if task is not None and not task.done():
            if report is None:
                return
            task.cancel()  # Replace a passive watch with the final local report.
        task = self.start_watch(game, report, settlement, record, casual)
        self.casual_watches[game_id] = task

        def forget(done):
            if self.casual_watches.get(game_id) is done:
                self.casual_watches.pop(game_id, None)
        task.add_done_callback(forget)

    def release_control(self, match_id):
        match = self.cfg.game_control.matches.get(match_id)
        if match is None or match['closed']:
            return
        match['closed'] = True
        if match['release_handle'] is not None:
            match['release_handle'].cancel()
            match['release_handle'] = None
        if self.fixture_id == match_id:
            self.cfg.board.withdraw(match_id)
            self.fixture_id = self.dd_match = None

    async def game_over(self, match_id, role, record, *, casual=None, game=None):
        """The game closed the match's game-control stream with ``record`` as its last word."""
        match = self.cfg.game_control.matches.get(match_id)
        if match is not None and match['abandoned']:
            self.release_control(match_id)
            self.log(f'result {match_id[:8]}: match abandoned, nothing recorded')
            return
        game = game if game is not None else self.game
        if game is None or game[0] != match_id or match_id in self.settled:
            self.release_control(match_id)
            self.log(f'result {match_id[:8]}: the pairing game is no longer held here; not reported')
            return
        report = result_report(record, side_of(role))
        if match is not None and not match['closed']:
            if report and report['reason'] == 'finished' and not self.cfg.shutting_down:
                match['release_handle'] = asyncio.get_running_loop().call_later(
                    POSTGAME_LINGER, self.release_control, match_id)
            else:
                self.release_control(match_id)
        if report is None:
            self.log(f'result {match_id[:8]}: the last score record has no final outcome '
                     f'({(record or {}).get("outcome", "none")!r}); nothing reported')
            if casual is not None and not self.cfg.shutting_down:
                self.start_casual_watch(game, casual, record=record)
            elif match is not None and self.cfg.shutting_down:
                match['settlement_issue'] = 'no local final result'
            return
        attempts = 3 if casual is not None or report['reason'] == 'finished' else 1
        for attempt in range(attempts):
            status, answer = await self.call('report_result', game[0], game[1], report)
            if status not in (0, 429) and status < 500:
                break
            if attempt + 1 < attempts:
                await asyncio.sleep(SETTLE_POLL)
        if status != 200:
            self.log(f'result {match_id[:8]}: report -> {status} {error_code(answer)}')
            settlement = None
        else:
            settlement = answer.get('settlement') or {}
            self.log(f'result {match_id[:8]}: reported {report["reason"]} home {report["home_score"]} '
                     f'away {report["away_score"]} ({report["side"]}); settlement {settlement.get("status")}')
        if casual is not None:
            self.start_casual_watch(game, casual, report, settlement, record)
        elif self.settling is None or self.settling.done():
            self.settling = self.start_watch(game, report, settlement, record, casual)

    async def watch_settlement(self, game, report, settlement=None, record=None, casual=None):
        """Wait for the match's settlement, keep it once, then (as a reporter) delete the game."""
        game_id, token, role = game
        side = side_of(role)
        start = time.monotonic()
        settlement = settlement or {}
        while True:
            if self.cfg.game_control.matches.get(game_id, {}).get('abandoned'):
                return
            status = settlement.get('status')
            waited = time.monotonic() - start
            single_ready = status == 'single' and single_result_ready(
                settlement, allow_legacy=casual is None and waited >= SETTLE_SINGLE_WAIT)
            if status in ('disputed', 'agreed') or single_ready or waited >= SETTLE_WAIT:
                break
            await asyncio.sleep(SETTLE_POLL)
            if self.cfg.game_control.matches.get(game_id, {}).get('abandoned'):
                return
            code, answer = await self.call('settlement_status', game_id, token)
            if code == 200:
                settlement = answer.get('settlement') or settlement
            elif code in (401, 403, 404) or (casual is None and not retryable(code, answer)):
                break       # deleted by the other side (it saw the final word) or expired
        if status == 'single' and not single_ready:
            settlement = {}
        outcome = own_outcome(settlement, side)
        summary = ({k: record.get(k) for k in ('game_type', 'sub_mode', 'outcome', 'uuid', 'ids', 'scheduled', 'totals')}
                   if record else None)
        view = {'match_id': game_id, 'role': role, 'side': side, 'outcome': outcome,
                'settlement': settlement, 'report': report, 'summary': summary,
                'mode': getattr(casual, 'mode', 'dd_casual') if casual is not None else 'online_rated'}
        if casual is not None:
            view.update(record=record, card_ids=casual.own_card_ids, teams=casual.teams)
            if view['mode'] == RANKED_MODE:
                view['season'] = casual.season
            elif view['mode'] == EVENT_MODE:
                view.update(event_id=casual.event_id, event_run=casual.event_run)
            elif view['mode'] == BR_MODE:
                view['br_run'] = casual.br_run
        self.log(f'result {game_id[:8]}: {outcome} ({settlement.get("status", "no answer")}, '
                 f'winner {settlement.get("winner")}, by {settlement.get("decided_by")})')
        if (view['mode'] == FRIEND_MODE and outcome == 'no_contest' and settlement.get('final') is True
                and settlement.get('decided_by') in ('friendly_quit', 'friendly_quit_on')):
            self.log('DD Friend: friendly quit, no rewards or rating change')
        match = self.cfg.game_control.matches.get(game_id, {})
        if outcome == 'unconfirmed' or (view['mode'] == FRIEND_MODE and settlement.get('final') is not True):
            match['settlement_issue'] = 'no final verdict'
        if self.cfg.on_settled is not None:
            attempts = 3 if view['mode'] == BR_MODE else 1
            for attempt in range(attempts):
                try:
                    self.cfg.on_settled(view)
                    break
                except Exception as error:  # The local record must not end the connection.
                    self.log(f'result {game_id[:8]}: not kept: {error!r}')
                    if attempt + 1 < attempts:
                        await asyncio.sleep(0.25)
            else:
                match['settlement_issue'] = 'local save failed'
                if view['mode'] == BR_MODE:
                    return view  # Hold the fixture after a failed local save.
        self.settled.add(game_id)
        # The delay before DELETE is for the peer. It must not hold up a local stop.
        self.cfg.settling.discard(asyncio.current_task())
        if self.cfg.game_control.matches.get(game_id, {}).get('control_ended'):
            self.release_control(game_id)
        if (not self.cfg.shutting_down and report is not None and outcome != 'unconfirmed'
                and self.game is not None and self.game[0] == game_id):
            await asyncio.sleep(SETTLE_LINGER)
            if self.game is not None and self.game[0] == game_id:
                await self.stop('settled')
        return view

    async def keep_alive(self, interval):
        """Heartbeats after the match until the game connection ends or the service drops the game
        (in S2 nothing registers with the relay, so the service drops it after its rendezvous time)."""
        while self.game is not None:
            await asyncio.sleep(min(float(interval), 20.0))
            if self.game is None:
                return
            game_id, token, role = self.game
            if self.cfg.game_control.matches.get(game_id, {}).get('closed'):
                return
            status, answer = await self.call('heartbeat', game_id, token)
            if status != 200:
                self.log(f'pairing: heartbeat ({role}) -> {status} {error_code(answer)}; game {game_id[:8]} ended')
                self.game = None
                self.dd_match = None
