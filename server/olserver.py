# A local stand-in for the online servers of MLB The Show 23, first stage: it accepts the game's
# connections, answers the sign-in exchange and the keep-alive, logs every message, and answers
# every "x.y" service request with a canned XML body (replies\<name>.xml next to this file if it
# exists, otherwise an empty document). The running game service uses only the local machine.
#
#   python tools\olserver\olserver.py gen-certs     make our own authority and server certificate
#   python tools\olserver\olserver.py selftest      codec and TLS round trip against itself
#   python tools\olserver\olserver.py run           listen on 127.0.0.1:10000 (auth and session)
#
# Protocol facts: a frame is
# [u32 total length incl. these 8 bytes][u32 type id][body], little-endian. A string is a u32
# length and, if not empty, the length again as a base-128 varint and then the bytes. A block of
# bytes is a u32 length and the bytes. Type IDs come from the packaged message table or the research table.
#
# Installed run: python server\olserver.py run --install <folder>
# Optional public catalogue: python server\olserver.py import-cards --install <folder> [--pictures]
# The install launcher passes --show23-local-ca with the ca.pem from data\profiles\default\server.
# Development runs keep their own working folder outside the install layout.
import asyncio, base64, copy, csv, datetime, glob, hashlib, io, json, math, os, random, re, secrets, ssl, stat, struct, sys, tempfile, time, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import ChainMap, Counter
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

if os.name == 'nt':
    from ctypes import WinDLL, WinError, c_uint32, c_wchar_p

    _overlay_attributes = WinDLL('kernel32', use_last_error=True).GetFileAttributesW
    _overlay_attributes.argtypes = [c_wchar_p]
    _overlay_attributes.restype = c_uint32


class ServerLayout(NamedTuple):
    install: str | None
    base: str
    update: str | None
    work: str
    state: str
    logs: str
    replies: str
    messages: str
    catalogue: str
    executables: tuple = ()


def install_option(args):
    install = None
    command = []
    it = iter(args)
    for arg in it:
        if arg == '--install' or arg.startswith('--install='):
            value = next(it, '') if arg == '--install' else arg.split('=', 1)[1]
            if not value or value.startswith('--') or install is not None:
                sys.exit('install layout: give one folder with --install')
            install = os.path.abspath(value)
        else:
            command.append(arg)
    return install, command


def resolve_layout(here, root, install):
    packaged_table = os.path.join(here, 'tables', 'ol-messages.csv')
    if install is None:
        work = os.path.join(root, 'probes', 'olserver')
        local_state = os.path.dirname(here) == os.path.join(root, 'probes') and (
            os.path.basename(here).startswith('conquest-') or os.path.basename(here) in {
            'equip-faces', 'equip-work', 'exchange-work', 'exchange-repeatable',
            'exchange-carousel', 'shop-work', 'shop-polish', 'programs-work',
            'affinity-work', 'affinity-divisions', 'affinity-repeatable', 'affinity-open',
            'affinity-open2', 'showdown-work', 'showdown-stage3',
        })
        return ServerLayout(None, os.path.join(root, 'Extracted', 'CUSA35521'),
                            os.path.join(root, 'Extracted', 'patch-0121', 'CUSA35521-patch'),
                            work, os.path.join(here if local_state else work, 'state.json'),
                            os.path.join(root, 'logs', 'olserver'), os.path.join(root, 'tools', 'olserver', 'replies'),
                            packaged_table if os.path.isfile(packaged_table) else
                            os.path.join(root, 'reports', 'online', 'ol-messages.csv'),
                            os.path.join(root, 'snapshots', 'theshow23-site'))

    data = os.path.join(install, 'data')
    record_path = os.path.join(data, 'games', 'CUSA35521', 'game.json')
    try:
        with open(record_path, encoding='utf-8') as f:
            record = json.load(f)
    except FileNotFoundError:
        sys.exit('install layout: game.json not found under data/games/CUSA35521')
    except (OSError, ValueError):
        sys.exit('install layout: cannot read a valid game.json')
    if not isinstance(record, dict) or type(record.get('schema')) is not int or record['schema'] != 1:
        sys.exit('install layout: game.json schema must be 1')
    if record.get('title_id') != 'CUSA35521':
        sys.exit('install layout: game.json title_id must be CUSA35521')

    def game_folder(kind):
        entry = record.get(kind)
        path = entry.get('path') if isinstance(entry, dict) else None
        if not isinstance(path, str) or not os.path.isabs(path):
            sys.exit(f'install layout: game.json {kind}.path must be an absolute folder')
        if not isinstance(entry.get('version'), str) or not entry['version'].strip():
            sys.exit(f'install layout: game.json {kind}.version must be a string')
        if not os.path.isdir(path):
            sys.exit(f'install layout: game.json {kind} folder does not exist')
        return os.path.abspath(path)

    base = game_folder('base')
    update = game_folder('update') if 'update' in record else None
    replies = os.path.join(here, 'replies')
    if not os.path.isdir(replies):
        sys.exit('install layout: packaged replies folder is missing beside olserver.py')
    if not os.path.isfile(packaged_table):
        sys.exit('install layout: packaged tables/ol-messages.csv is missing beside olserver.py')
    work = os.path.join(data, 'profiles', 'default', 'server')
    return ServerLayout(install, base, update, work, os.path.join(work, 'state.json'),
                        os.path.join(data, 'logs'), replies, packaged_table,
                        os.path.join(data, 'import-cache'),
                        tuple(json.dumps(record.get(kind, {}).get('executable'), sort_keys=True)
                              for kind in ('base', 'update')))


def load_adjacent(module_name):
    import importlib.util
    path = os.path.join(HERE, module_name + '.py')
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    # The release program folder can be read-only.
    with open(path, 'rb') as file:
        exec(compile(file.read(), path, 'exec'), module.__dict__)
    return module


def use_vendor(vendor):
    # The portable archive ships a Windows wheel. Other interpreters can
    # still use Pillow from their own environment.
    if sys.platform != 'win32' or not os.path.isdir(vendor):
        return
    from importlib.machinery import EXTENSION_SUFFIXES
    if any(os.path.isfile(os.path.join(vendor, 'PIL', '_imaging' + suffix)) for suffix in EXTENSION_SUFFIXES):
        if vendor in sys.path:
            sys.path.remove(vendor)
        sys.path.insert(0, vendor)
        sys.dont_write_bytecode = True


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
_install, _command_args = install_option(sys.argv[1:] if __name__ == '__main__' else [])
if _command_args[:1] == ['setup']:
    sys.exit(load_adjacent('manual_mode').setup_cli(_install, _command_args[1:]))
use_vendor(os.path.join(HERE, 'vendor'))
LAYOUT = globals().get('_INHERITED_LAYOUT') or resolve_layout(HERE, ROOT, _install)
WORK = LAYOUT.work
REPLIES_DIR = LAYOUT.replies
LOGDIR = LAYOUT.logs
CATALOGUE_DIR = LAYOUT.catalogue
HOSTS = ['production.mlb.mlbtheshow.net', 'production.mlb23.mlbtheshow.net']
PORT = 10000
# The loopback address both listeners use (run --bind=127.x.y.z). Two copies of the game on one PC
# each get their own server: copy B (BB_SHOW23_BIND=127.0.0.2) talks to the server on 127.0.0.2.
BIND = '127.0.0.1'
LOCAL_SESSION_FLAGS = 0x0123456789abcdef
ACCOUNT_ID = LOCAL_SESSION_FLAGS  # the shared local account before PvP configuration
USER_NAME = 'ScoutLocal'

NAMES = {}
IDS = {}
with open(LAYOUT.messages) as f:
    for row in csv.DictReader(f):
        if row['type_id']:
            NAMES[int(row['type_id'], 16)] = row['name']
            IDS[row['name']] = int(row['type_id'], 16)


# ---------------------------------------------------------------- codec
class Writer:
    def __init__(self):
        self.b = bytearray()

    def u8(self, v):
        self.b += struct.pack('<B', v & 0xff)
        return self

    def u16(self, v):
        self.b += struct.pack('<H', v & 0xffff)
        return self

    def u32(self, v):
        self.b += struct.pack('<I', v & 0xffffffff)
        return self

    def u64(self, v):
        self.b += struct.pack('<Q', v & 0xffffffffffffffff)
        return self

    def raw(self, data):
        self.b += data
        return self

    def string(self, s):
        data = s.encode('utf-8') if isinstance(s, str) else bytes(s)
        self.u32(len(data))
        if data:
            n = len(data)
            while n > 0x7f:
                self.b.append((n & 0x7f) | 0x80)
                n >>= 7
            self.b.append(n)
            self.b += data
        return self

    def blob(self, data):
        self.u32(len(data))
        self.b += data
        return self


class Reader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def left(self):
        return len(self.d) - self.p

    def take(self, n):
        if self.left() < n:
            raise ValueError(f'short read: want {n}, have {self.left()}')
        out = self.d[self.p:self.p + n]
        self.p += n
        return out

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack('<H', self.take(2))[0]

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def u64(self):
        return struct.unpack('<Q', self.take(8))[0]

    def string(self, check_length=False):
        n = self.u32()
        if n == 0:
            return ''
        m, shift = 0, 0
        while True:
            c = self.u8()
            m |= (c & 0x7f) << shift
            shift += 7
            if not c & 0x80:
                break
            if check_length and shift >= 35:    # repeated length must fit the preceding u32
                raise ValueError('unterminated string length')
        if check_length and m != n:
            raise ValueError('mismatched string lengths')
        return self.take(m).decode('utf-8', 'replace')

    def blob(self):
        return self.take(self.u32())


def frame(name, body):
    body = bytes(body.b if isinstance(body, Writer) else body)
    return struct.pack('<II', len(body) + 8, IDS[name]) + body


# Below the frames there is a chunk layer (connection update routine at image offset 0x16ce9d0):
# the byte stream of frames is cut into pieces of at most 0x7fc0 bytes, each sent as
# [0xa5][flags: 2, plus 4 if the piece is LZ4-compressed][u32 length][bytes]. The receiver drops
# the connection on any other first byte or a length above 0x8000.
CHUNK_MAX = 0x7fc0


def chunk(data):
    out = bytearray()
    for i in range(0, len(data), CHUNK_MAX):
        piece = data[i:i + CHUNK_MAX]
        out += b'\xa5\x02' + struct.pack('<I', len(piece)) + piece
    return bytes(out)


def lz4_block_decode(src, limit=0x8000):
    out = bytearray()
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        out += src[i:i + lit]
        i += lit
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        length = token & 15
        if length == 15:
            while True:
                b = src[i]
                i += 1
                length += b
                if b != 255:
                    break
        length += 4
        if offset == 0 or offset > len(out):
            raise ValueError('bad LZ4 offset')
        for _ in range(length):
            out.append(out[-offset])
        if len(out) > limit:
            raise ValueError('LZ4 output too long')
    return bytes(out)


async def read_chunk(reader):
    """One chunk from the wire: (flags, plain bytes)."""
    head = await reader.readexactly(6)
    length = struct.unpack_from('<I', head, 2)[0]
    if head[0] != 0xa5 or length > 0x8000:
        rest = b''
        try:
            rest = await asyncio.wait_for(reader.read(64), 0.5)
        except Exception:
            pass
        raise ValueError('not a chunk header: ' + (head + rest).hex(' '))
    data = await reader.readexactly(length)
    return head[1], (lz4_block_decode(data) if head[1] & 4 else data)


def expiry(hours=24):
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)
    return t.strftime('%Y-%m-%dT%H:%M:%S.00Z')


def auth_ticket(w):
    # expiry, 16 bytes, two blocks (they look like a token and its signature)
    return w.string(expiry()).raw(b'SCOUT-AUTH-TKT01').blob(b'scout-token').blob(b'scout-signature')


def session_ticket(w):
    # Account, capabilities (including cross-platform play), name, expiry, and authentication fields.
    return (w.u64(ACCOUNT_ID).u64(LOCAL_SESSION_FLAGS).string(USER_NAME).string(expiry())
            .raw(b'SCOUT-SESS-TKT01').blob(b'scout-session').blob(b'scout-signature'))


def build_auth_result():
    w = Writer().u8(1)
    auth_ticket(w)
    return frame('olAuthLoginResultV3', w.u32(0).string('').u64(0))


def build_account_response():
    w = Writer().u8(0)
    return frame('olAccountLoginResponse', session_ticket(w))


def bind_octets():
    return bytes(int(part) for part in BIND.split('.'))


def loopback_bind(text):
    """A 127.x.y.z address for --bind; anything else (wildcard, LAN, names) is refused."""
    import ipaddress
    try:
        address = ipaddress.IPv4Address(text)
    except ValueError:
        return None
    if not address.is_loopback or str(address) != text or text.endswith('.0') or text.endswith('.255'):
        return None
    return text


def build_service_answer():
    # Reply to olQueryService ("which server do I use"): a flag byte; an address as the game
    # stores one (IPv4 bytes in network order, ff ff, ten zero bytes) and a port; 16 bytes (the
    # node id the game echoes in olServiceRegisterClient) and a 64-bit number the game's callback
    # ignores (reader 0x16c5340, handler 0xa5b410, callback 0xa0b710).
    # The flag byte must NOT be 0: the handler passes (byte == 0) to the callback, which then
    # throws the sign-in ticket away (0xb13e00) before it takes the node. Runs 72 to 76 sent 0;
    # that is why the game signed in a second time and registered with an all-zero ticket.
    w = Writer().u8(1)
    # The port goes out in network byte order: run 73 sent it little-endian and the game
    # connected to 4135 (0x1027) instead of 10000 (0x2710).
    w.raw(bind_octets() + b'\xff\xff' + bytes(10)).raw(struct.pack('>H', PORT))
    w.raw(b'SCOUT-NODE-ID-01').u64(1)
    return frame('olServiceAnswer', w)


def parse_service_request(body):
    r = Reader(body)
    out = {'id': r.u32(), 'name': r.string(), 'params': r.string(), 'attachments': {}, 'blobs': {}}
    if r.left():
        names = [r.string() for _ in range(r.u32())]
        # Writer 0x16c4130: a separate blob count follows the list of names. If the bytes do not fit that
        # reading, keep the request anyway (a request that cannot be read is never answered and the game
        # would wait): the old reading counted sizes only.
        try:
            if (names or r.left()) and r.u32() != len(names):
                raise ValueError('attachment name and blob counts differ')
            for n in names:
                data = r.blob()
                out['attachments'][n] = len(data)
                out['blobs'][n] = data
        except Exception as e:
            out['attachments'] = {n: -1 for n in names}
            out['blobs'] = {}
            out['attachment_error'] = repr(e)
    return out


def build_service_response(req_id, name, body):
    return frame('olServiceResponse', Writer().u32(req_id).string(name).string(body))


# The reply to a service request is an XML document with any root element and two children:
#   <status><id>0</id><message>text</message></status>   id 0 = good (validator 0xa79db0; without
#                                                         it the game shows "Response Error. Code 2.")
#   <response ...>...</response>                          what the request's handler reads; missing
#                                                         gives "Response Error. Code 1."
# Inside <response> the handlers read values from ATTRIBUTES (accessors 0xacd5a0 text, 0xacdc10
# and 0xacda50 numbers); child elements are sub-records. Run 77 sent a bare <response/> and got
# code 2.
def envelope(inner='<response/>', status=0, message='OK'):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<result><status><id>%d</id><message>%s</message></status>'
            '%s</result>\n' % (status, message, inner))


EMPTY_XML = envelope()
POST_GAME_FALLBACK = envelope('<response><post_game/></response>')  # required by 0xbfbd30 / 0xbfc05c


# ---------------------------------------------------------------- content updates (rosters)
# The game asks content_update.latest {"content_update_type": T} for each type and expects
#   <response><content_update uuid= created_at= content_url= md5= description= id= name= size=/></response>
# (parser 0xaebf10; all eight attributes are required). If md5 and size differ from the zip it
# has cached, it downloads content_url (plain HTTP GET, which the emulator's sink sends to our web
# listener) and reads one named file out of the zip (0xa08610). Without the element the game
# reports "Failed to Download Live Roster." and Diamond Dynasty refuses to open (run 78).
# We hand the game the roster files of its own disc. The zips are made from the user's dump and
# stay in probes\olserver\content (local only, never in a repo).
CONTENT_DIR = os.path.join(WORK, 'content')
CONTENT_URL = 'https://s3.amazonaws.com/mlb23-production-2023/scout-content/'
# Where the roster files come from: "base" is the v1.00 disc (launch-day rosters), "patch" the
# v1.21 update unpacked into Extracted\\patch-0121 (rosters of October 2023; same size, same
# format version 59). The default stays "base" until the patch rosters have been tried in the
# v1.00 game.
ROSTER_DIRS = {'base': os.path.join(LAYOUT.base, 'FRONTEND', 'STATS')}
if LAYOUT.update is not None:
    ROSTER_DIRS['patch'] = os.path.join(LAYOUT.update, 'FRONTEND', 'STATS')
ROSTER_SOURCE = 'base'
CONTENT = {  # type: (file name inside the zip, file on the disc)
    'LIVE_ROSTERS': ('roster_LIVE.dat', 'ROSTER_LIVE.DAT'),
    'DEFAULT_ROSTERS': ('roster.dat', 'ROSTER.DAT'),
    'MTO_ROSTERS': ('roster_MTO.dat', 'ROSTER_MTO.DAT'),
}
_content_info = {}


class RosterRule(NamedTuple):
    guest: bytes
    root: Path
    source: bytes
    directory: bool


def overlay_components(path):
    """Validate BBMODS1 components before passing any of them to the host filesystem."""
    components = path.split(b'/')
    for part in components:
        if (not part or len(part) > 255 or part.endswith((b'.', b' ')) or
                any(c < 32 or c == 127 or c in b'\\:<>"|?*' for c in part)):
            raise ValueError('invalid relative path')
        stem = part.split(b'.', 1)[0].rstrip(b' ').upper()
        if (stem in (b'CON', b'AUX', b'PRN', b'NUL', b'CONIN$', b'CONOUT$') or
                stem[:3] in (b'COM', b'LPT') and
                stem[3:] in (b'0', b'1', b'2', b'3', b'4', b'5', b'6', b'7', b'8', b'9',
                             b'\xc2\xb9', b'\xc2\xb2', b'\xc2\xb3')):
            raise ValueError('reserved device name')
    return [part.decode('utf-8') for part in components]


def overlay_directory(path):
    if os.name == 'nt':
        # Inspect the reparse entry itself, including tags that lstat may follow.
        attributes = _overlay_attributes(str(path))
        if attributes == 0xffffffff:
            raise WinError()
        if attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE):
            raise ValueError('reparse point or device')
        return bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError('link or special file')
    return stat.S_ISDIR(info.st_mode)


def overlay_source(root, relative):
    if len(os.fsencode(root)) + 1 + len(relative) >= 1024:
        raise ValueError('host path too long')
    parts = overlay_components(relative)
    path = root
    directory = overlay_directory(path)
    for part in parts:
        if not directory:
            raise NotADirectoryError(str(path))
        child = path / part
        try:
            directory = overlay_directory(child)
        except FileNotFoundError:
            if os.name == 'nt':
                raise
            # The engine checks exact names first and folds ASCII case only on a miss.
            match = next((name for name in os.listdir(path)
                          if os.fsencode(name).lower() == part.encode('utf-8').lower()), None)
            if match is None:
                raise
            child = path / match
            directory = overlay_directory(child)
        path = child
    return path, directory


def load_roster_overlay(manifest, app0, log):
    """Read the same startup snapshot and limits as runtime_file.c's configure_mods."""
    if not manifest:
        return []
    manifest = Path(manifest)
    rules = []
    line_number = 1
    try:
        if overlay_directory(manifest):
            raise ValueError('manifest is a directory')
        with manifest.open('rb') as file:
            if file.readline(965).removesuffix(b'\n').removesuffix(b'\r') != b'BBMODS1':
                raise ValueError('invalid header')
            while line := file.readline(965):
                line_number += 1
                line = line.removesuffix(b'\n')
                if len(line) > 964 or len(rules) == 4096:
                    raise ValueError('overlay limit exceeded')
                kind, guest, source = line.removesuffix(b'\r').split(b'\t')
                if kind not in (b'F', b'R') or len(guest) > 480 or len(source) > 480:
                    raise ValueError('invalid overlay entry')
                overlay_components(guest)
                if kind == b'F' and (b'/' not in source or source.startswith(b'.')):
                    raise ValueError('pack source must start with its installed pack folder')
                root = manifest.parent if kind == b'F' else Path(app0)
                _, directory = overlay_source(root, source)
                if kind == b'F' and directory:
                    raise ValueError('pack source is a directory')
                rules.append(RosterRule(guest.lower(), root, source, directory))
    except (OSError, ValueError) as error:
        log(f'content: rejected roster overlay at line {line_number} ({error}); using stock')
        return []
    return rules


def read_effective_roster(stock, disc_name, rules, log):
    """Resolve one guest file. Directory redirects merge stock files on a miss."""
    requested = b'FRONTEND/STATS/' + disc_name.encode('ascii')
    guest = requested.lower()
    child = None
    for rule in reversed(rules):
        if guest == rule.guest or guest.startswith(rule.guest + b'/'):
            suffix = requested[len(rule.guest):]
            relative = rule.source + suffix
            try:
                if suffix and not rule.directory:
                    raise NotADirectoryError('overlay file masks a roster parent')
                source, directory = overlay_source(rule.root, relative)
                if directory or child:
                    raise ValueError('overlay directory masks the roster file')
                return source, source.read_bytes()
            except (OSError, ValueError) as error:
                log(f'content {disc_name}: {rule.root.as_posix()}/{os.fsdecode(relative)} ({error}); using stock')
            break
        if rule.guest.startswith(guest + b'/'):
            child = rule
    else:
        if child:
            log(f'content {disc_name}: {child.root.as_posix()}/{os.fsdecode(child.source)} '
                '(overlay directory masks the roster file); using stock')
    return stock, stock.read_bytes()


def roster_zip(path, inner, roster, log):
    """Reuse the byte-keyed archive when intact, or atomically replace it."""
    try:
        data = path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() == [inner] and archive.getinfo(inner).file_size == len(roster):
                if archive.read(inner) == roster:
                    return data
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error):
        pass
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(zipfile.ZipInfo(inner), roster, zipfile.ZIP_DEFLATED, compresslevel=6)
    data = buffer.getvalue()
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.part', delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        os.replace(temporary, path)
    except OSError as error:
        log(f'content: could not cache {path.name} ({error})')
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                log(f'content: could not remove {temporary.name} ({error})')
    return data


def build_content(log=print):
    """Snapshot effective rosters once, so their metadata and HTTP bytes agree."""
    folder = Path(CONTENT_DIR) / ROSTER_SOURCE / 'roster-v1'
    rules = load_roster_overlay(os.environ.get('BB_MODS_MANIFEST'), LAYOUT.base, log)
    log(f'content: rosters from "{ROSTER_SOURCE}" ({ROSTER_DIRS[ROSTER_SOURCE]})')
    updates = {}
    for slot, (kind, (inner, disc_name)) in enumerate(CONTENT.items(), 1):
        stock = Path(ROSTER_DIRS[ROSTER_SOURCE]) / disc_name
        try:
            source, roster = read_effective_roster(stock, disc_name, rules, log)
        except OSError as error:
            log(f'content {kind}: cannot read {stock} ({error}); no update available')
            continue
        digest = hashlib.sha256(roster).hexdigest()
        name = f'{kind}-{digest}.zip'
        data = roster_zip(folder / name, inner, roster, log)
        md5 = hashlib.md5(data).hexdigest()
        # The client reads a positive signed integer. Reserve two low bits for the roster type.
        update_id = ((int(digest[:8], 16) & 0x1fffffff) << 2) | slot
        update_uuid = UUID(bytes=hashlib.sha256(name.encode('ascii')).digest()[:16], version=4)
        updates[kind] = {'name': name, 'data': data, 'md5': md5, 'id': update_id, 'uuid': update_uuid}
        log(f'content {kind}: {source} -> {name}, {len(data)} bytes, md5 {md5}')
    _content_info.clear()
    _content_info.update(updates)


def content_update_reply(params):
    try:
        kind = json.loads(params or '{}').get('content_update_type', '')
    except ValueError:
        kind = ''
    info = _content_info.get(kind)
    if not info:
        return None
    return ('<response><content_update uuid="%s" created_at="2023-03-28T00:00:00Z" '
            'content_url="%s%s" md5="%s" description="Local roster" id="%d" name="%s" size="%d"/></response>'
            % (info['uuid'], CONTENT_URL, info['name'], info['md5'], info['id'], kind, len(info['data'])))


# ---------------------------------------------------------------- what the server remembers
# One JSON file for the local player (probes\\olserver\\state.json, local only). So far: the
# Diamond Dynasty team made with arena_team.create.
STATE_FILE = LAYOUT.state
DD_TEAM_ID = 10001       # custom logo and uniform branches (0x9e7885, 0x199723a)
LEGACY_DD_TEAM_ID = 1


def migrate_local_team(state):
    team = state.get('arena_team')
    old_ids = (LEGACY_DD_TEAM_ID, str(LEGACY_DD_TEAM_ID))
    if not isinstance(team, dict) or team.get('id') not in old_ids:
        return False
    team['id'] = DD_TEAM_ID
    if team.get('arena_team_id') in old_ids:
        team['arena_team_id'] = DD_TEAM_ID
    for side in ('home', 'away'):
        key = f'{side}_uniform_id'
        # An absent selector inherited the custom ID. An explicit 1 can also mean Boston
        # home (0xdb8a18). GUESS for old saves with no selection history: saved parts on
        # this side indicate a custom save, as in run 85.
        if key not in team or (team[key] in old_ids and any(
                name.startswith('uniform_') and name.endswith(f'_{side}') for name in team)):
            team[key] = DD_TEAM_ID
    return True


# A progress file that exists but cannot be read is never treated as "no progress": the next save
# would replace the player's collection with an almost empty file. Another program (a virus scanner,
# a backup) can hold the file for a moment, so the read is retried briefly first.
STATE_READ_TRIES = 5
STATE_READ_PAUSE = 0.05


# Reloaded reply code uses the running server's module, because that one may hold an unsaved change.
progress_file = globals().get('_INHERITED_PROGRESS') or load_adjacent('progress_file')
dd_squads = load_adjacent('dd_squads')
weekly_challenge = load_adjacent('weekly_challenge')
StateUnreadable = progress_file.StateUnreadable
UNSAVED_RETRY = 5.0         # seconds between tries to write a change that could not be saved
UNSAVED_LAST_WAIT = 3.0     # the same when the server ends; stop_service has this much time left


def load_state(*, migrate_team=True):
    state = progress_file.progress(STATE_FILE).read(STATE_READ_TRIES, STATE_READ_PAUSE)
    if migrate_team:
        changed = migrate_local_team(state)
        if 'bullpen_slots' not in state:
            changed = migrate_bullpens(state) or changed
            state['bullpen_slots'] = 1
        if changed:
            save_state(state)
    return state


def save_state(state):
    """Never raises for a file problem: a change that cannot be written yet is kept and tried again.

    False while the change is only in memory, for example on a full disk, or if another program changed the
    file while an earlier save was waiting: then that file is used, and load_state() returns it."""
    return progress_file.progress(STATE_FILE).write(state)


def confirm_saved():
    """Raises OSError while the newest change is only in memory and would be lost if the server ended."""
    progress = progress_file.progress(STATE_FILE)
    if not progress.kept():
        progress.flush()
    if not progress.kept():
        raise OSError('the progress is only in memory')


def refuse_start(log, error):
    log(f'progress: the server does not start. {error}')    # Players send this file, not the console text.
    sys.exit(str(error))


async def retry_unsaved():
    while True:
        await asyncio.sleep(UNSAVED_RETRY)
        progress_file.flush_all()


# ---------------------------------------------------------------- profile XP and rewards
# Grant amounts by index (0xa92550). Which of the six extra bytes holds the difficulty bucket is unknown.
XP_GRANT = [50, 25, 40, 100, 150, 8, 15, -30, 75, -25, -20, -10, -30, 30, 15, 75, 15, 60, 60, -50,
            5, 75, -25, -25, 0]
UP_XP_PER_LEVEL = 10000                   # invented level curve
PATH_LEVELS = 40                          # invented reward path, including level 1 at 0 tickets
PATH_STEP = 2500                          # invented tickets per tier
PATH_TOTAL = (PATH_LEVELS - 1) * PATH_STEP
BONUS_STEP = 25000                        # shown by the game's Unlimited Bonus Rewards text
STUBS_PER_GAME = 200                      # invented flat amount until win/loss is known
STARTING_STUBS = 5000                     # a new install's opening balance, enough for a few packs
PROGRAM_ID = 1                            # local reward path
PROGRAM_NAME = 'Season 1 XP Reward Path'
# Local programs never end, but the Programs menu writes "Ends In: EXPIRED" without a time. Every reply sends this
# one, so it always reads "365 days 00 hours"; the half hour keeps it there while the menu is open.
PERMANENT_PROGRAM_TIME = 365 * 86400 + 1800
PROGRAM_DESCRIPTION = 'Earn XP by playing games.'
STUBS_EXTRA_TYPE = 0                       # GUESS: currency icon index in the extra-reward widgets


class PathTier(NamedTuple):
    level: int
    threshold: int
    stubs: int
    pack_id: int
    card: dict | None = None
    claim: str = 'reward'
    xp: int = 0
    inventory_item: ET.Element | None = None


LEGACY_PATH_TIERS = tuple(
    PathTier(level, (level - 1) * PATH_STEP, 0 if level % 5 == 0 else 200,
             510003 if level == PATH_LEVELS else 510001 if level % 5 == 0 else 0)
    for level in range(1, PATH_LEVELS + 1)
)


class SeasonPath(NamedTuple):
    revision: str
    tiers: tuple
    bonus: tuple


def effective_season_path():
    """Resolve exact editions and usable packs before presenting or paying a tier."""
    path = active_title_content().season_path
    if path is None:
        return SeasonPath('', LEGACY_PATH_TIERS, ())
    cards_by_id = {card['item_id']: card for card in all_cards()}
    art = player_art()['override'] if cards_by_id else {}
    imported = imported_pack_cards()
    usable_packs = {}

    def resolve(reward, level, threshold):
        kind = reward['kind']
        if kind == 'stubs':
            return PathTier(level, threshold, reward['amount'], 0)
        if kind == 'card':
            item_id = reward['item_id']
            card = cards_by_id.get(item_id)
            handle, art_id = art.get(item_id, ('', 0))
            if (card and card['uuid'] == reward['uuid'] and art_id == item_id
                    and handle and handle != 'ACTIONGENERIC'):
                return PathTier(level, threshold, 0, 0, card)
        else:
            pack_id = reward['product_id']
            if pack_id not in usable_packs:
                pack = SHOP_PACKS[pack_id]
                usable_packs[pack_id] = (shop_picture_available(pack)
                                         and shop_reward_pools(pack, imported) is not None)
            if usable_packs[pack_id]:
                return PathTier(level, threshold, 0, pack_id)
        return PathTier(level, threshold, reward['fallback']['amount'], 0, claim='substitute')

    tiers = tuple(resolve(tier['reward'], tier['level'], tier['threshold']) for tier in path.tiers)
    bonus = tuple(resolve(reward, index, BONUS_STEP) for index, reward in enumerate(path.bonus, 1))
    return SeasonPath(path.revision, tiers, bonus)


def program_tickets(profile):
    return max(0, profile.get('program_tickets', 0))


def grant_card_copies(state, card, amount):
    gains = state.setdefault('pack_shop', {}).setdefault('gained_cards', {})
    gains[card['uuid']] = gains.get(card['uuid'], 0) + amount


def grant_path_reward(state, profile, tier):
    if tier.card is not None:
        grant_card_copies(state, tier.card, 1)
    elif tier.pack_id:
        grant_owned_pack(state.setdefault('pack_shop', {}), tier.pack_id)
    else:
        profile['stubs'] = profile.get('stubs', 0) + tier.stubs


def path_claims(profile, season):
    return set(profile.get('program_reward_claims', {}).get(season.revision, ()))


def path_tier_claimed(tier, claims):
    return f'{tier.level}:reward' in claims or f'{tier.level}:{tier.claim}' in claims


def grant_program_tiers(state, tickets, season=None):
    """Grant eligible tiers before persisting rewards and their claim IDs together."""
    if season is None:
        season = effective_season_path()
    profile = state.setdefault('profile', {})
    claimed = set(profile.get('program_tier_claims', ()))
    claims = path_claims(profile, season)
    changed = False
    for tier in season.tiers:
        paid = path_tier_claimed(tier, claims) if season.revision else tier.level in claimed
        if tier.threshold > tickets or paid:
            continue
        grant_path_reward(state, profile, tier)
        claims.add(f'{tier.level}:{tier.claim}')
        claimed.add(tier.level)
        changed = True
    if changed:
        profile['program_tier_claims'] = sorted(claimed)
        if season.revision:
            profile.setdefault('program_reward_claims', {})[season.revision] = sorted(claims)
    if season.bonus:
        earned = max(0, (tickets - PATH_TOTAL) // BONUS_STEP)
        paid = profile.get('program_bonus_claims', {}).get(season.revision, 0)
        for index in range(paid, earned):
            grant_path_reward(state, profile, season.bonus[index % len(season.bonus)])
        if earned > paid:
            profile.setdefault('program_bonus_claims', {})[season.revision] = earned
            changed = True
    return changed


def program_fields(profile, *, available=True):
    earned = program_tickets(profile)
    capped = min(earned, PATH_TOTAL)
    level = capped // PATH_STEP + 1
    next_level = min(level + 1, PATH_LEVELS)
    name = PROGRAM_NAME if available else 'Program unavailable'
    desc = PROGRAM_DESCRIPTION if available else 'This program is unavailable on the local server.'
    return dict(id=PROGRAM_ID if available else 0, name=name, name_short=name, subtitle=desc, description=desc,
                tickets_earned=capped, total_program_tickets=PATH_TOTAL, xp_earned=earned,
                current_level=level, next_level=next_level, xp_to_next_level=(next_level - 1) * PATH_STEP - capped,
                percent_complete=100 * capped // PATH_TOTAL, is_complete=int(capped == PATH_TOTAL),
                current_stage=0, remaining_time=0, ui_type=0,
                unlimited_tickets_earned=max(0, earned - PATH_TOTAL) % BONUS_STEP,
                texture_name='', texture_name_bkg='',
                xp_earned_apao34n_=earned,  # script 0xe344726d, amount paired with progress_subtitle
                bonus_xp_aaaaaaavtey_=max(0, earned - PATH_TOTAL) % BONUS_STEP,  # script 0xc4737c06
                program_banner_aepd1z99='',  # script 0x861a496e, optional header binding
                reward_unlocks_aaaa0aaa_yvx=level if available else 0)  # script 0xf97c6860, P_DATA count


def program_goal(program, tickets, *, available=True, maximum=PATH_TOTAL, goal_name='Earn XP',
                 show_xp_tier=True):
    # Use one unlocked stage and one non-moment goal. 0xf0b888 selects stage index zero.
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    name = goal_name if available else 'Unavailable'
    maximum = maximum if available else 1
    description = program.attrib['description']
    if available and show_xp_tier:
        level = int(program.attrib['current_level'])
        remaining = int(program.attrib['xp_to_next_level'])
        description = (f'Tier {level} of {PATH_LEVELS}. {remaining} XP to the next tier.'
                       if remaining else f'Tier {PATH_LEVELS} of {PATH_LEVELS}. Reward path complete.')
    common = dict(id=1, name=name, description=description, type=10,
                  type_tab=0, is_complete=int(tickets >= maximum), tickets=0)
    goals = mini_node(stage, 'goals', is_group=0, mode_name='', **common)
    goal = mini_node(goals, 'goal', progress_current=tickets, progress_max=maximum,
                     mission_criteria_id=0, preview_count=0, stat='', **common)
    ET.SubElement(goal, 'items')
    return stage


def program_pack_fields(pack_id):
    pack = SHOP_PACKS.get(pack_id)
    bundle = SHOP_BUNDLES.get(pack_id)
    if bundle is not None:
        name, texture = bundle.name, f'BOX{bundle.count:02d}_THESHOW'
        description = f'Contains {bundle.count} The Show Packs and a bonus pack.'
        item_type, rarity = 4, 0
    elif pack is None:
        choice = choice_pack_products()[pack_id]
        name, description, texture = (choice[key] for key in ('name', 'description', 'texture'))
        item_type, rarity = 6, RARITY_ID['Diamond']
    else:
        name, description, texture = pack.name, shop_description(pack, None), pack.texture
        item_type, rarity = 4, max(RARITY_ID.get(draw.rarity, 0) for draw in pack.draws)
        if pack_id == SHOW_PACK:
            name, description = SHOW_PACK_PROGRAM_NAME, '4 Live Series players.'
    return dict(id=pack_id, item_id=pack_id, type_id=item_type, name=name, description=description,
                texture_name=texture, quantity=1, rank=0, rarity_id=rarity,
                no_sell=1, odds_valid=0, item_draft_pack_id=0, anim_index=0,
                is_live_set=0, captain=0, captained=0, set_name='',
                item_label_aaadeb49z9__=name)  # script 0xf1697e59


def program_card_item(card, quantity, *, tag='item'):
    item = ET.fromstring(shop_revealed_card(card, quantity, is_new=False))
    item.tag = tag
    item.set('item_label_aaadeb49z9__', card['name'])
    ET.SubElement(item, 'item_exclusives')
    return item


def program_item(parent, tier, *, tag='item'):
    if tier.card is not None:
        parent.append(program_card_item(tier.card, 1, tag=tag))
        return
    if tier.inventory_item is not None:
        parent.append(ET.Element(tag, tier.inventory_item.attrib))
        ET.SubElement(parent[-1], 'item_exclusives')
        return
    currency = 'XP' if tier.xp and not tier.stubs else 'Stubs'
    fields = program_pack_fields(tier.pack_id) if tier.pack_id else dict(
        id=0, item_id=0, type_id=-1, name=currency,
        description='XP credited to your profile.' if currency == 'XP' else 'Stubs credited to your wallet.',
        quantity=0, rank=0, rarity_id=0, texture_name='', item_label_aaadeb49z9__=currency)
    item = mini_node(parent, tag, **fields)
    ET.SubElement(item, 'item_exclusives')


def program_extra(parent, tag, amount):
    mini_node(parent, tag, amount=amount, type_index=STUBS_EXTRA_TYPE, label='Stubs')


def program_choice_preview(pack_id):
    pack = choice_pack_products().get(int(pack_id))
    if pack is None:
        return ()
    try:
        rounds, catalogue = choice_pack_offer(pack)
    except ShopRefusal:
        return ()
    if 'inventory_rounds' not in pack and not pack.get('skip_missing_rounds'):
        rounds = rounds[:1]
    return [catalogue[item] for row in rounds for item in row['options'] if item in catalogue]


def program_tier_row(parent, tier, tickets, claimed, *, preview_limit=None):
    if tier.card is not None:
        item_id, name, type_id = tier.card['item_id'], tier.card['name'], 0
    elif tier.inventory_item is not None:
        item_id, name, type_id = (tier.inventory_item.get(key) for key in ('id', 'name', 'type_id'))
        type_id = int(type_id)
    elif tier.pack_id:
        fields = program_pack_fields(tier.pack_id)
        item_id, name, type_id = fields['id'], fields['name'], fields['type_id']
    else:
        item_id, name, type_id = 0, 'XP' if tier.xp and not tier.stubs else 'Stubs', -1
    has_item = type_id >= 0
    row = mini_node(parent, 'reward', id=item_id, level=tier.level, name=name,
                    type_id=type_id, tickets_required=tier.threshold, cur_val=tickets,
                    start_of_stage=0, no_sell=1, is_featured=0,
                    # The track widget picks its tile by display_index: 0 = the fixed 'unknownitem'
                    # texture (the '?'), 1 = the shared Card (player or pack art), 2 = extras only
                    # (Stubs/XP), 3 = Card plus extras.
                    display_index=1 if has_item else 2, label_index=1 if has_item else 2,
                    is_claimed=int(claimed), status_index=int(claimed),
                    stage_level_9irt____=tier.level,  # script 0x86784c76
                    reward_status_aafaaa9agx_5=tier.threshold)  # script 0xbb1f070a
    program_item(row, tier)
    if type_id == 6:
        exclusives = row.find('item/item_exclusives')
        for card in program_choice_preview(item_id)[:preview_limit]:
            if card.get('inventory_kind'):
                face = affinity_inventory_face(card)
                face.tag = 'item_exclusive'
                exclusives.append(face)
            else:
                exclusives.append(program_card_item(card, 1, tag='item_exclusive'))
    elif os.environ.get('OLSERVER_PREVIEW_INDEX_PROBE') == '1':
        # Count Live Series Bryce Harpers and subtract 1 to read the zero-based reward index modulo 5.
        marker = next((card for card in all_cards() if card.get('roster_player_id') == 14580
                       and card.get('series') in ('Live', 'Live Series')), None)
        if marker is not None:
            exclusives = row.find('item/item_exclusives')
            marker_count = (len(parent) - 1) % 5 + 1
            exclusives.extend(program_card_item(marker, 1, tag='item_exclusive') for _ in range(marker_count))
    # The label template binds extra[0].amount even when it picks the card or pack name.
    extras = ET.SubElement(row, 'extras')
    if tier.stubs or not tier.xp:
        program_extra(extras, 'extra', tier.stubs)
    if tier.xp:
        mini_node(extras, 'extra', amount=tier.xp, type_index=1, label='XP')
    return row


def program_view(params):
    PROGRAM_MOMENT_CONTEXT.set(None)
    PROGRAM_MOMENT_LAUNCH.set(None)
    BROWSER_MOMENT_CONTEXT.set(())
    query = params_of(params)
    program_id = query.get('program_id', 0) if isinstance(query, dict) else None
    if str(program_id) == str(RANKED_PROGRAM_ID) and ranked_enabled():
        return ranked_program_view(load_state(migrate_team=False))
    if str(program_id) == str(EVENT_PROGRAM_ID) and events_enabled():
        rotation = event_rotation()
        return event_program_view(load_event_state(rotation, migrate_team=False), rotation[0], rotation[2])
    if str(program_id) == str(BR_PROGRAM_ID) and br_enabled():
        return br_program_view(load_state(migrate_team=False))
    tracks = active_title_content().team_affinity
    track_index = affinity_index(program_id, AFFINITY_PROGRAM_BASE, AFFINITY_PROGRAM_COUNT)
    legacy_club = affinity_index(program_id, AFFINITY_LEGACY_PROGRAM_BASE, len(MLB_TEAMS))
    if tracks and (track_index is not None or legacy_club is not None):
        track_id = AFFINITY_PROGRAM_BASE + (track_index if track_index is not None else legacy_club // 5)
        return seasonal_affinity_view(tracks[track_id])
    division = affinity_index(program_id, AFFINITY_PROGRAM_BASE, len(AFFINITY_DIVISIONS))
    if division is None:
        if legacy_club is not None:
            division = legacy_club // 5
    if division is not None:
        return affinity_view(division)
    programs = active_title_content().programs
    authored = next((record for key, record in programs.items() if str(key) == str(program_id)), None)
    if authored is not None:
        return authored_program_view(authored)
    available = str(program_id) in ('0', str(PROGRAM_ID))
    state = load_state() if available else {}
    profile = state.get('profile', {})
    tickets = program_tickets(profile)
    season = effective_season_path() if available else SeasonPath('', (), ())
    # Reconcile existing saves and never consume the pending delta before view_post_game.
    if available and grant_program_tiers(state, tickets, season):
        save_state(state)
        profile = state['profile']
    response = ET.Element('response')
    # Program_IsComplete (0xf0e522) uses max_program_tickets on detail.
    # total_program_tickets is the separate progress-list field (0x9c3f32).
    # Program_CheckForReward (0xf0e980) takes True as a request to enter the
    # native bonus transition (UI 0x359990). We settle bonus rewards in the save.
    program = mini_node(response, 'program', max_program_tickets=PATH_TOTAL,
                        max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False',
                        just_completed_program='False', **program_fields(profile, available=available))
    stage = program_goal(program, min(tickets, PATH_TOTAL), available=available)
    if available:
        program_daily_goals(stage, profile)
    rewards = ET.SubElement(program, 'rewards')
    if available:
        claims = path_claims(profile, season)
        legacy_claims = set(profile.get('program_tier_claims', ()))
        for tier in season.tiers:
            paid = path_tier_claimed(tier, claims) if season.revision else tier.level in legacy_claims
            program_tier_row(rewards, tier, min(tickets, PATH_TOTAL), paid)
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    if season.bonus:
        paid = profile.get('program_bonus_claims', {}).get(season.revision, 0)
        for offset in range(len(season.bonus)):  # Indexed texture paths 0x360670–0x3608b0.
            reward = season.bonus[(paid + offset) % len(season.bonus)]
            pack = SHOP_PACKS.get(reward.pack_id)
            if pack:
                name = SHOW_PACK_PROGRAM_NAME if reward.pack_id == SHOW_PACK else pack.name
                mini_node(unlimited, 'unlimited_reward', texture_name=pack.texture,
                          name=name, amount=reward.stubs, type_id=4)
            else:
                mini_node(unlimited, 'unlimited_reward', texture_name='', name='Stubs', amount=reward.stubs, type_id=-1)
    else:
        for _ in range(6):
            mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def program_list(params):
    query = params_of(params)
    group = str(query.get('program_group_id', 10000)) if isinstance(query, dict) else ''
    club = affinity_index(group, AFFINITY_CLUB_GROUP_BASE, len(MLB_TEAMS))
    if group == '10002' or club is not None:
        tracks = active_title_content().team_affinity
        if tracks:
            return seasonal_affinity_list(tracks.values() if club is None else
                                          (tracks[AFFINITY_PROGRAM_BASE + club // 5],))
    if group == '10002':
        return affinity_list(range(len(AFFINITY_DIVISIONS)))
    if club is not None:
        return affinity_list((club // 5,))
    authored = [program for program in active_title_content().programs.values()
                if any(str(group_id) == group for group_id in program['list_groups'])]
    if authored:
        return authored_program_list(authored)
    # 10000 is the default catalogue. Unimplemented groups have countable empty lists.
    response = ET.Element('response')
    fields = program_fields(load_state().get('profile', {})) if group == '10000' else None
    mini_node(response, 'active_program', id=fields['id'] if fields else 0,
              name_short=fields['name_short'] if fields else '', texture_name='')
    programs = mini_node(response, 'programs', display_mode='list')
    if fields:
        program = mini_node(programs, 'program', **fields, featured_label_rtay_8i_='Tier Rewards')
        featured = ET.SubElement(program, 'featured_items')
        season = effective_season_path()
        if season.revision:
            items = [tier for tier in season.tiers if tier.card is not None or tier.pack_id]
            for tier in (items[:1] + items[-1:] if len(items) > 1 else items):
                program_item(featured, tier, tag='featured_item')
        else:
            for pack_id in (510001, 510003):
                program_item(featured, PathTier(0, 0, 0, pack_id), tag='featured_item')
    return mini_xml(response)


def add_bonus_xp(params):
    # Both callbacks immediately return (0xbfd550, 0xf0bc50). No delta or claim is read.
    return '<response><bonus_xp amount="0"/></response>'


MISSION_CONTENT_DIR = Path(HERE) / 'content' / 'CUSA35521' / 'r26'
AFFINITY_R20_DIR = Path(HERE) / 'content' / 'CUSA35521' / 'r20'
# Team Affinity claim revision 21 counted paid stops against these tracks (r21-r25).
AFFINITY_R25_DIR = Path(HERE) / 'content' / 'CUSA35521' / 'r25'
DAILY_GOAL_GROUP_ID = 730000
MISSION_REROLL_FLAG = 'reward_flag_ab_dkxi'  # 0x35fa44, hash 0xbc667a79 gates Get New Mission
# Type-0 detail indexes the global slot vector. Keep one small ordered board.
DAILY_SLOT_LIMIT = 10
DD_CASUAL_SUBMODE = 1  # ARENA on both sides of the DD Casual game-control stream.
DD_FRIEND_SUBMODE = 2
DD_RANKED_SUBMODE = 0  # Arena Ranked, checked separately from the menu's matchmaking marker.
DD_EVENT_SUBMODE = 9  # Native Events start at 0xb6c36e.
DD_BR_SUBMODE = 7  # Native Gauntlet builder stores 7 at 0xb6b38e.
DD_PAIRED_SUBMODES = (DD_RANKED_SUBMODE, DD_CASUAL_SUBMODE, DD_FRIEND_SUBMODE, DD_EVENT_SUBMODE, DD_BR_SUBMODE)
FRIEND_MODE = 'dd_friend'
RANKED_MODE = 'ranked_seasons'
EVENT_MODE = 'events'
BR_MODE = 'battle_royale'
DD_CASUAL_MIN_REWARD_INNINGS = 1  # Local policy for the non-leaver in an early ending.
MISSION_MODES = (DD_CASUAL_SUBMODE, 3, 6, 8)  # Casual, Play vs. CPU, Mini Seasons, Conquest
CARD_MISSION_SERIES = ('Live Series', 'Monthly Awards', 'Topps Now', 'World Baseball Classic', 'Awards',
                       'Charisma', 'Kaiju', 'Incognito', 'Snapshot', "Great Race of '98", 'Captain',
                       '2023 All-Star', '2023 Draft', '2023 Home Run Derby', '2023 Postseason', '2023 Finest',
                       'Postseason')
# Each tuple holds the display unit followed by the team/card stats to sum.
STAT_MISSIONS = {
    'hits': ('Hits', 'hits'),
    'on_base': ('OB', 'hits', 'walks'),
    'home_runs': ('HR', 'home_runs'),
    'extra_base_hits': ('XBH', 'doubles', 'triples', 'home_runs'),
    'rbi': ('RBI', 'rbi'),
    'runs': ('Runs', 'runs'),
    'stolen_bases': ('SB', 'stolen_bases'),
    'pitching_strikeouts': ('K', 'pitching_strikeouts'),
    'shutout': ('Games',),
    'win_margin': ('Games',),
    'walks': ('Walks', 'walks'),
    'doubles': ('Doubles', 'doubles'),
    'triples': ('Triples', 'triples'),
    'total_bases': ('TB', 'total_bases'),
    'pitching_outs': ('IP', 'pitching_outs'),
    'saves': ('Saves', 'saves'),
    'parallel_xp': ('PXP', 'parallel_xp'),
}


class MissionContentInvalid(ValueError):
    """An authored Diamond Dynasty revision could not be activated."""


class TitleContent(NamedTuple):
    missions: dict
    programs: dict
    moments: dict
    situations: dict
    conquest: dict
    showdowns: dict
    moment_groups: dict
    season_path: SeasonPath | None = None
    choice_packs: dict | None = None
    team_affinity: dict | None = None
    collections: dict | None = None


# Ordinary Moment stats: batting R (0xae1005), HR (0xae12ab), OUTS (0xae14fd),
# pitching K (0xae10fd) and RUNS (0xae1723).
MOMENT_OBJECTIVES = {
    'walk_off': ('batting', 'WINS', 1),  # Historical r4-r8 wire definition.
    'walk_off_runs': ('batting', 'R', 2),
    'pitching_strikeouts': ('pitching', 'K', 2),
    'home_run': ('batting', 'HR', 1),
}


def content_positive(value):
    return type(value) is int and 0 < value <= 0x7fffffff


def content_text(value):
    return (isinstance(value, str) and bool(value.strip())
            and not re.search(r'[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]', value))


def content_record(value, fields):
    return isinstance(value, dict) and value.keys() == fields


def load_title_content(directory):
    directory = Path(directory)

    def invalid(detail):
        return MissionContentInvalid(f'Cannot load Diamond Dynasty content from {directory}: {detail}.')

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate key {key!r}')
            result[key] = value
        return result

    def read_json(name):
        try:
            return json.loads((directory / name).read_text(encoding='utf-8'),
                              object_pairs_hook=unique_keys)
        except (OSError, ValueError, RecursionError) as error:
            raise invalid(f'{name} could not be read ({error})') from error

    manifest = read_json('manifest.json')
    if not isinstance(manifest, dict) or manifest.keys() != {'schema_version', 'title', 'revision', 'files'}:
        raise invalid('manifest.json must contain schema_version, title, revision and files')
    version = manifest['schema_version']
    if type(version) is not int or not 1 <= version <= 21:
        raise invalid('manifest.json schema_version must be an integer from 1 through 21')
    if manifest['title'] != 'CUSA35521' or manifest['revision'] != directory.name:
        raise invalid(f'manifest.json must identify title CUSA35521 and revision {directory.name}')
    expected_files = {'missions.json'} if version == 1 else {'missions.json', 'programs.json'}
    if version >= 4:
        expected_files.add('moments.json')
    if version >= 5:
        expected_files.add('conquest.json')
    if version >= 6:
        expected_files.add('showdowns.json')
    if version >= 11:
        expected_files.add('season_path.json')
    if version >= 12:
        expected_files.add('choice_packs.json')
    if version >= 14:
        expected_files.add('team_affinity.json')
    if version >= 16:
        expected_files.add('collections.json')
    if version >= 18:
        expected_files.add('exchanges.json')
    files = manifest['files']
    if (not isinstance(files, list) or len(files) != len(expected_files)
            or any(not isinstance(name, str) for name in files) or set(files) != expected_files):
        raise invalid(f'manifest.json files must list {", ".join(sorted(expected_files))} once')
    try:
        present = {path.name for path in directory.iterdir()} - {'manifest.json'}
    except OSError as error:
        raise invalid(f'the revision files could not be listed ({error})') from error
    if present != expected_files:
        differences = ', '.join(sorted(present ^ expected_files))
        raise invalid(f'manifest.json files do not match the revision directory ({differences})')

    missions = read_json('missions.json')
    if not isinstance(missions, list) or not missions:
        raise invalid('missions.json must contain a nonempty list of missions')
    common = {'id', 'name', 'description', 'evaluator', 'target', 'cadence'}
    if version >= 10:
        common.add('xp')
    mission_index = {}
    slots = set()
    for index, mission in enumerate(missions, 1):
        label = f'missions.json mission {index}'
        fields = common | {'slot_id', 'reward'}
        if version >= 2:
            placement = mission.get('shows_in') if isinstance(mission, dict) else None
            if (not isinstance(placement, list) or not placement
                    or any(surface not in ('daily', 'program') for surface in placement)
                    or len(set(placement)) != len(placement)):
                raise invalid(f'{label} shows_in must list daily, program, or both without duplicates')
            fields = common | {'shows_in'}
            if 'daily' in placement:
                fields |= {'slot_id', 'reward'}
        if version >= 3:
            fields |= {'modes'}
            if isinstance(mission, dict):
                fields |= mission.keys() & {'card_filter', 'min_margin'}
                if version >= 15:
                    fields |= mission.keys() & {'single_game'}
                if version >= 18 and mission.get('evaluator') == 'set_exchange':
                    fields.add('set_name')
                if version >= 19:
                    fields |= mission.keys() & {'repeatable', 'voucher_batch'}
        if not content_record(mission, fields):
            raise invalid(f'{label} must contain {", ".join(sorted(fields))}')
        for field in ('id', 'target', 'slot_id') if 'slot_id' in fields else ('id', 'target'):
            if not content_positive(mission[field]):
                raise invalid(f'{label} {field} must be a positive integer within signed 32-bit range')
        no_mission_xp = (version >= 15 and mission.get('shows_in') == ['program']
                         and type(mission.get('xp')) is int and mission['xp'] == 0)
        if 'xp' in fields and not (content_positive(mission['xp']) or no_mission_xp):
            raise invalid(f'{label} xp must be a positive integer within signed 32-bit range')
        mission_id = mission['id']
        if mission_id in mission_index:
            raise invalid(f'{label} has duplicate id {mission_id}')
        if 'slot_id' in fields:
            slot_id = mission['slot_id']
            if slot_id in slots:
                raise invalid(f'{label} has duplicate slot_id {slot_id}')
            slots.add(slot_id)
        for field in ('name', 'description'):
            if not content_text(mission[field]):
                raise invalid(f'{label} {field} must be nonempty text valid in XML')
        evaluator = mission['evaluator']
        if not isinstance(evaluator, str) or (
                evaluator not in ('cpu_game_finished', 'cpu_game_won')
                and (version < 3 or evaluator not in STAT_MISSIONS)
                and not (version >= 18 and evaluator == 'set_exchange')
                and not (version >= 19 and evaluator == 'mini_season_voucher')
                and not (version >= 20 and evaluator == 'showdown_final')):
            raise invalid(f'{label} has an unsupported evaluator')
        if evaluator in ('set_exchange', 'showdown_final'):
            if (mission['shows_in'] != ['program'] or mission['modes'] != [] or mission['xp'] != 0
                    or evaluator == 'set_exchange' and mission['set_name'] not in COLLECTION_SET_NAMES[1:]
                    or mission.keys() & {'card_filter', 'min_margin', 'single_game'}):
                raise invalid(f'{label} needs a program-only {evaluator} with no game modes or XP')
        elif version >= 3:
            validate_mission_options(mission, label, invalid)
            if evaluator == 'pitching_outs' and mission['target'] % 3:
                raise invalid(f'{label} innings targets must be whole innings expressed as outs')
        if 'repeatable' in fields and (mission['repeatable'] is not True or mission['shows_in'] != ['program']
                                       or evaluator not in ('parallel_xp', 'mini_season_voucher') or mission['xp']):
            raise invalid(f'{label} repeatable needs a program-only PXP or voucher task without mission XP')
        if evaluator == 'mini_season_voucher':
            batch = mission.get('voucher_batch')
            if (mission.get('repeatable') is not True or mission['target'] != 1 or mission['modes'] != [6]
                    or not content_record(batch, {'id', 'count'})
                    or not all(content_positive(value) for value in batch.values())
                    or batch['count'] <= 1):
                raise invalid(f'{label} needs a repeatable Mini Seasons voucher and a larger display batch')
        elif 'voucher_batch' in fields:
            raise invalid(f'{label} voucher_batch needs a Mini Seasons voucher')
        if mission['cadence'] != 'permanent':
            raise invalid(f'{label} cadence must be permanent')
        if 'reward' in fields:
            reward = mission['reward']
            if not content_record(reward, {'kind', 'amount'}):
                raise invalid(f'{label} reward must contain kind and amount')
            if reward['kind'] != 'stubs':
                raise invalid(f'{label} has an unsupported reward kind')
            if not content_positive(reward['amount']):
                raise invalid(f'{label} reward.amount must be a positive integer within signed 32-bit range')
        mission_index[mission_id] = mission
    batch_ids = [mission['voucher_batch']['id'] for mission in mission_index.values() if 'voucher_batch' in mission]
    if len(batch_ids) != len(set(batch_ids)) or mission_index.keys() & set(batch_ids):
        raise invalid('missions.json voucher batches need unused, distinct goal IDs')
    if len(slots) > DAILY_SLOT_LIMIT:
        raise invalid(f'missions.json daily board exceeds {DAILY_SLOT_LIMIT} slots')
    moments, situations, groups = (validate_moment_content(read_json('moments.json'), invalid, browser=version >= 7,
                                                           require_run_criteria=version >= 9)
                                   if version >= 4 else ({}, {}, {}))
    browser_moments = {mid for mid, moment in moments.items()
                       if moment['set_id'] in groups.get(moment['group_id'], {}).get('sets', {})}
    exchange_tiers = validate_affinity_exchanges(read_json('exchanges.json'), invalid) if version >= 18 else ()
    affinity, affinity_products = (validate_affinity_content(read_json('team_affinity.json'), invalid,
                                                            revised=affinity_claim_revision(version),
                                                            exchange_tiers=exchange_tiers)
                                   if version >= 14 else (None, []))
    choices = None
    if version >= 12:
        products = read_json('choice_packs.json')
        if isinstance(products, list):
            products.extend(affinity_products)
            if version >= 17:
                legacy = affinity_r20_content()
                products.extend(legacy.choice_packs[item] for track in legacy.team_affinity.values()
                                for item in track.choices.values())
        choices = validate_choice_packs(products, invalid, program_rewards=version >= 13)
    programs = (validate_authored_programs(read_json('programs.json'), mission_index, invalid,
                                           moments if version >= 4 else None, browser_moments=browser_moments,
                                           reward_packs=choices if version >= 13 else None, expanded=version >= 15)
                if version >= 2 else {})
    division_exchange_ids = {task.id for track in (affinity or {}).values()
                             for task in track.groups.get('Exchanges', ())}
    if division_exchange_ids & (mission_index.keys() | moments.keys() | EXCHANGE_RULES.keys()):
        raise invalid('Team Affinity exchange IDs conflict with another mission')
    if moments.keys() & (mission_index.keys() | programs.keys()):
        raise invalid('moments.json moment ids cannot reuse a mission or program id')
    conquest = (validate_conquest_content(read_json('conquest.json'), programs, invalid, multi_club=version >= 8)
                if version >= 5 else {})
    showdowns = (validate_showdown_content(read_json('showdowns.json'), programs, moments, directory.name, invalid,
                                           multiple=version >= 8, full_boards=version >= 20,
                                           missions=mission_index, affinity=affinity, tile_packs=version >= 21)
                 if version >= 6 else {})
    if version >= 20:
        affinity = affinity_with_showdowns(affinity, showdowns)
    season = validate_season_path(read_json('season_path.json'), invalid) if version >= 11 else None
    collections = (validate_collection_content(read_json('collections.json'), SHOP_PACKS.keys() | choices.keys(),
                                               invalid) if version >= 16 else None)
    return TitleContent(mission_index, programs, moments, situations, conquest, showdowns, groups,
                        season, choices, affinity, collections)


def validate_choice_packs(products, invalid, *, program_rewards=False):
    if not isinstance(products, list) or not products:
        raise invalid('choice_packs.json must contain a nonempty list of products')
    index = {}
    textures, sold_textures, divisions = {}, set(), set()
    for number, product in enumerate(products, 1):
        label = f'choice_packs.json product {number}'
        fields = {'id', 'name', 'description', 'cost', 'texture', 'source', 'rounds'}
        if program_rewards and isinstance(product, dict):
            fields |= product.keys() & {'partial_pool', 'affinity_division', 'exact_pool',
                                        'inventory_rounds', 'skip_missing_rounds'}
        if not content_record(product, fields):
            raise invalid(f'{label} has invalid fields')
        product_id = product['id']
        if not content_positive(product_id) or product_id in SHOP_PACKS or product_id in SHOP_BUNDLES or product_id in index:
            raise invalid(f'{label} needs a unique positive product ID')
        if not all(content_text(product[key]) for key in ('name', 'description', 'texture')):
            raise invalid(f'{label} needs valid text')
        texture = product['texture']
        if type(product['cost']) is not int or not 0 <= product['cost'] <= 0x7fffffff:
            raise invalid(f'{label} needs a nonnegative Stubs price')
        if (not re.fullmatch(r'CPACK_[A-Z0-9_]+', texture) or product['source'] not in ('base', 'update')
                or texture in textures and (not program_rewards or textures[texture] != product['source']
                                            or product['cost'] > 0 and texture in sold_textures)):
            raise invalid(f'{label} needs a valid choice-pack texture and art source')
        if 'partial_pool' in product and (product['partial_pool'] is not True or product['cost']):
            raise invalid(f'{label} partial_pool requires a reward-only pack')
        if 'exact_pool' in product and (product['exact_pool'] is not True or not product.get('partial_pool')):
            raise invalid(f'{label} exact_pool requires a partial reward-only pack')
        if 'skip_missing_rounds' in product and (product['skip_missing_rounds'] is not True
                                                 or not product.get('exact_pool')):
            raise invalid(f'{label} skip_missing_rounds requires an exact reward-only pool')
        if 'affinity_division' in product:
            division = product['affinity_division']
            if (type(division) is not int or not 0 <= division < len(AFFINITY_DIVISIONS)
                    or division in divisions or not product.get('partial_pool')):
                raise invalid(f'{label} needs a unique Team Affinity division on a reward-only pack')
            divisions.add(division)
        rounds = product['rounds']
        if 'inventory_rounds' in product:
            if rounds != [] or not product.get('exact_pool') or not valid_affinity_unlockables(product['inventory_rounds']):
                raise invalid(f'{label} has invalid inventory rounds')
        elif not isinstance(rounds, list) or not 1 <= len(rounds) <= 12:
            raise invalid(f'{label} needs 1 to 12 rounds')
        for round_number, row in enumerate(rounds, 1):
            if not content_record(row, {'picks', 'options'}):
                raise invalid(f'{label} round {round_number} must contain picks and options')
            picks, options = row['picks'], row['options']
            if (not isinstance(options, list) or not 1 <= len(options) <= 12
                    or not all(content_positive(item_id) for item_id in options)
                    or len(options) != len(set(options))):
                raise invalid(f'{label} round {round_number} needs distinct positive card IDs')
            if not content_positive(picks) or picks > len(options):
                raise invalid(f'{label} round {round_number} cannot require more picks than options')
        if sum(row['picks'] for row in rounds) > 50:
            raise invalid(f'{label} exceeds 50 total picks')
        index[product_id] = product
        textures[texture] = product['source']
        if product['cost']:
            sold_textures.add(texture)
    return index


def validate_season_path(data, invalid):
    if not content_record(data, {'reward_revision', 'bonus_step', 'tiers', 'bonus'}):
        raise invalid('season_path.json must contain reward_revision, bonus_step, tiers and bonus')
    revision, tiers, bonus = data['reward_revision'], data['tiers'], data['bonus']
    if not isinstance(revision, str) or not re.fullmatch(r'r[1-9][0-9]*', revision):
        raise invalid('season_path.json reward_revision must identify a reward revision')
    if type(data['bonus_step']) is not int or data['bonus_step'] != BONUS_STEP:
        raise invalid(f'season_path.json bonus_step must be {BONUS_STEP}')
    if not isinstance(tiers, list) or len(tiers) != PATH_LEVELS:
        raise invalid(f'season_path.json tiers must contain {PATH_LEVELS} rows')
    if not isinstance(bonus, list) or len(bonus) != 6:
        raise invalid('season_path.json bonus must contain six rewards')

    def valid_stubs(reward):
        return (content_record(reward, {'kind', 'amount'}) and reward['kind'] == 'stubs'
                and content_positive(reward['amount']))

    card_ids = set()

    def validate_reward(reward, label, *, allow_card):
        kind = reward.get('kind') if isinstance(reward, dict) else None
        if valid_stubs(reward):
            return
        if not isinstance(reward, dict) or not valid_stubs(reward.get('fallback')):
            raise invalid(f'season_path.json {label} must have positive Stubs or a valid item with a Stubs fallback')
        if kind == 'pack' and content_record(reward, {'kind', 'product_id', 'fallback'}):
            if content_positive(reward['product_id']) and reward['product_id'] in SHOP_PACKS:
                return
            raise invalid(f'season_path.json {label} references an unknown pack product')
        if allow_card and kind == 'card' and content_record(reward, {'kind', 'item_id', 'uuid', 'fallback'}):
            item_id = reward['item_id']
            if not content_positive(item_id) or reward['uuid'] != hashlib.md5(str(item_id).encode('ascii'),
                                                                              usedforsecurity=False).hexdigest():
                raise invalid(f'season_path.json {label} must identify a card by its item ID and edition UUID')
            if item_id in card_ids:
                raise invalid(f'season_path.json {label} repeats a card edition')
            card_ids.add(item_id)
            return
        raise invalid(f'season_path.json {label} has an unsupported reward')

    for level, tier in enumerate(tiers, 1):
        required = (level - 1) * PATH_STEP
        if (not content_record(tier, {'level', 'threshold', 'reward'})
                or type(tier['level']) is not int or tier['level'] != level
                or type(tier['threshold']) is not int or tier['threshold'] != required):
            raise invalid(f'season_path.json tier {level} must require {required} tickets')
        validate_reward(tier['reward'], f'tier {level}', allow_card=True)
    for index, reward in enumerate(bonus, 1):
        validate_reward(reward, f'bonus {index}', allow_card=False)
    return SeasonPath(revision, tuple(tiers), tuple(bonus))


def validate_mission_options(mission, label, invalid):
    modes = mission['modes']
    if (not isinstance(modes, list) or not modes
            or any(type(mode) is not int or mode not in MISSION_MODES for mode in modes)
            or len(set(modes)) != len(modes)):
        raise invalid(f'{label} modes must contain distinct supported modes (3, 6, 8)')
    evaluator = mission['evaluator']
    if evaluator == 'win_margin':
        if not content_positive(mission.get('min_margin')):
            raise invalid(f'{label} win_margin needs a positive min_margin')
    elif 'min_margin' in mission:
        raise invalid(f'{label} min_margin is only valid for win_margin')
    if 'single_game' in mission and (mission['single_game'] is not True or evaluator not in STAT_MISSIONS
                                     or evaluator == 'parallel_xp' or mission['shows_in'] != ['program']):
        raise invalid(f'{label} single_game requires a program-only game statistic')
    if 'card_filter' in mission:
        filters = mission['card_filter']
        if (len(STAT_MISSIONS.get(evaluator, ())) <= 1 or not isinstance(filters, dict)
                or not filters or filters.keys() - {'series', 'club', 'item_ids', 'bat_hand',
                                                     'min_height', 'max_height', 'power_below', 'birthplace'}):
            raise invalid(f'{label} card_filter needs a card statistic and supported filters')
        if 'series' in filters:
            series = filters['series']
            choices = series if isinstance(series, list) else [series]
            if not choices or any(value not in CARD_MISSION_SERIES for value in choices):
                raise invalid(f'{label} card_filter has an unknown series')
        if 'item_ids' in filters:
            ids = filters['item_ids']
            if (not isinstance(ids, list) or not ids or not all(content_positive(item) for item in ids)
                    or len(set(ids)) != len(ids)):
                raise invalid(f'{label} card_filter needs distinct player item IDs')
        if 'club' in filters:
            club = filters['club']
            clubs = club if isinstance(club, list) else [club]
            if not clubs or any(value not in tuple(team[0] for team in MLB_TEAMS) for value in clubs):
                raise invalid(f'{label} card_filter has an unknown club')
        if 'bat_hand' in filters and filters['bat_hand'] not in ('L', 'R', 'S'):
            raise invalid(f'{label} card_filter has an invalid batting hand')
        if any(not content_positive(filters[key]) for key in ('min_height', 'max_height', 'power_below')
               if key in filters) or filters.get('min_height', 0) > filters.get('max_height', 120):
            raise invalid(f'{label} card_filter has invalid height or power bounds')
        if 'birthplace' in filters:
            birth = filters['birthplace']
            if (not content_record(birth, {'regions', 'codes'})
                    or not isinstance(birth['regions'], list) or not birth['regions']
                    or not all(content_text(region) for region in birth['regions'])
                    or not isinstance(birth['codes'], list) or not birth['codes']
                    or any(type(code) is not int or not 0 <= code <= 127 for code in birth['codes'])):
                raise invalid(f'{label} card_filter has invalid birthplace regions or roster codes')


def validate_moment_content(content, invalid, *, browser=False, require_run_criteria=False):
    keys = {'moments', 'situations', 'groups'} if browser else {'moments', 'situations'}
    if (not content_record(content, keys)
            or any(not isinstance(rows, list) or not rows for rows in content.values())):
        raise invalid(f'moments.json needs nonempty {", ".join(sorted(keys))} lists')
    situations = {}
    bounds = {'inning': (9, 9), 'user_runs': (0, 98), 'cpu_runs': (1, 99),
              'outs': (0, 2), 'balls': (0, 3), 'strikes': (0, 2)}
    for row in content['situations']:
        fields = {'id', 'base_runners', *bounds}
        if browser and isinstance(row, dict) and 'inning_is_top' in row:
            fields.add('inning_is_top')
        if (not content_record(row, fields)
                or not content_positive(row['id']) or row['id'] in situations):
            raise invalid('moments.json situations need unique positive ids and all situation fields')
        if type(row.get('inning_is_top', False)) is not bool:
            raise invalid('moments.json inning_is_top must be a boolean')
        for field, (low, high) in bounds.items():
            if browser and field in ('user_runs', 'cpu_runs'):
                low, high = 0, 99
            value = row[field]
            if type(value) is not int or not low <= value <= high:
                raise invalid(f'moments.json situation {row["id"]} {field} must be between {low} and {high}')
        bases = row['base_runners']
        if (not isinstance(bases, list) or len(bases) != 3
                or any(type(slot) is not int or slot not in (-1, *range(1, 9)) for slot in bases)
                or len({slot for slot in bases if slot != -1}) != sum(slot != -1 for slot in bases)):
            raise invalid('moments.json needs three base runners with distinct batting slots or -1')
        situations[row['id']] = row

    moments, team_ids = {}, set()
    fields = {'id', 'group_id', 'set_id', 'team_id', 'name', 'description', 'texture_name',
              'user_club', 'opponent_club', 'situation_id', 'stubs', 'difficulty'}
    reserved = {row.identifier for row in (*SHOWDOWN_LEGACY_MOMENTS, *showdown_blue_order(0))}
    for row in content['moments']:
        expected = fields | {'objective'} if browser and isinstance(row, dict) and 'objective' in row else fields
        if not content_record(row, expected):
            raise invalid(f'moments.json each moment must contain {", ".join(sorted(fields))}')
        for field in ('id', 'group_id', 'set_id', 'team_id', 'situation_id', 'stubs'):
            if not content_positive(row[field]):
                raise invalid(f'moments.json moment {field} must be a positive integer')
        if row['id'] in moments or row['id'] in reserved:
            raise invalid('moments.json moment ids must be unique and cannot reuse a Showdown id')
        if row['situation_id'] not in situations:
            raise invalid('moments.json moment references an unknown situation')
        situation = situations[row['situation_id']]
        objective = row.get('objective', 'walk_off')
        if not isinstance(objective, str) or objective not in MOMENT_OBJECTIVES:
            raise invalid('moments.json moment objective is unsupported')
        if require_run_criteria and objective == 'walk_off':
            raise invalid('moments.json needs walk_off_runs for a walk-off objective')
        top = situation.get('inning_is_top', False)
        lead = situation['user_runs'] - situation['cpu_runs']
        if ((top, lead) != {'walk_off': (False, -1), 'walk_off_runs': (False, -1),
                           'pitching_strikeouts': (True, 1),
                           'home_run': (False, 0)}[objective]
                or objective == 'pitching_strikeouts' and situation['outs'] > 1):
            raise invalid(f'moments.json situation does not match the {objective} objective')
        if not 10002 <= row['team_id'] <= 65535 or row['team_id'] in team_ids:
            raise invalid('moments.json moment needs a unique custom team id between 10002 and 65535')
        if (any(type(row[club]) is not int or not 0 <= row[club] < len(MLB_TEAMS)
                for club in ('user_club', 'opponent_club')) or row['user_club'] == row['opponent_club']):
            raise invalid('moments.json moment needs distinct MLB user and opponent clubs')
        if not all(content_text(row[field]) for field in ('name', 'description')):
            raise invalid('moments.json moment name and description need nonempty XML text')
        if not isinstance(row['texture_name'], str) or not re.fullmatch(r'[A-Z0-9_]*', row['texture_name']):
            raise invalid('moments.json moment texture_name must be a bare texture key or empty text')
        if row['difficulty'] not in SHOWDOWN_DIFFICULTIES:
            raise invalid('moments.json moment difficulty is unsupported')
        moments[row['id']] = row
        team_ids.add(row['team_id'])
    if set(situations) != {moment['situation_id'] for moment in moments.values()}:
        raise invalid('moments.json contains a situation unreferenced by a Moment')
    groups = validate_moment_groups(content['groups'], moments, invalid) if browser else {}
    return moments, situations, groups


def validate_moment_groups(groups, moments, invalid):
    fields = {'id', 'name', 'description', 'texture_name'}
    index, set_ids = {}, set()

    def valid(row, extra):
        return (content_record(row, fields | extra) and content_positive(row['id'])
                and all(content_text(row[field]) for field in ('name', 'description'))
                and isinstance(row['texture_name'], str) and re.fullmatch(r'[A-Z0-9_]*', row['texture_name']))

    for group in groups:
        if (not valid(group, {'sets'}) or group['id'] in index
                or not isinstance(group['sets'], list) or not group['sets']):
            raise invalid('moments.json browser groups need unique ids, text, texture keys and nonempty sets')
        sets = {}
        for row in group['sets']:
            if not valid(row, set()) or row['id'] in set_ids:
                raise invalid('moments.json browser sets need unique ids, text and texture keys')
            ids = tuple(mid for mid, moment in moments.items()
                        if (moment['group_id'], moment['set_id']) == (group['id'], row['id']))
            if not ids:
                raise invalid('moments.json browser sets need at least one Moment')
            sets[row['id']] = dict(row, moment_ids=ids)
            set_ids.add(row['id'])
        index[group['id']] = dict(group, sets=sets)
    for moment in moments.values():
        group, set_id = moment['group_id'], moment['set_id']
        if (group in index or set_id in set_ids) and set_id not in index.get(group, {}).get('sets', {}):
            raise invalid('moments.json Moment references a mismatched browser group and set')
    return index


def validate_expanded_reward(reward, known_packs, label, invalid):
    if not isinstance(reward, dict):
        raise invalid(f'{label} needs a reward object')
    kind = reward.get('kind')
    common = {'kind', 'stubs', 'xp'}
    if any(not content_positive(reward[key]) for key in ('stubs', 'xp') if key in reward):
        raise invalid(f'{label} XP and Stubs extras must be positive integers')
    if kind == 'currency':
        if not reward.keys() <= common or not (reward.get('stubs') or reward.get('xp')):
            raise invalid(f'{label} currency reward needs XP or Stubs')
    elif kind == 'pack':
        products = reward.get('products')
        quantity = reward.get('quantity', 1)
        if (not reward.keys() <= common | {'products', 'quantity', 'name', 'texture'}
                or not isinstance(products, list) or not 1 <= len(products) <= 50
                or any(not content_positive(pid) or pid not in known_packs for pid in products)
                or len(set(products)) != len(products) or not content_positive(quantity) or quantity > 50
                or 'name' in reward and not content_text(reward['name'])
                or 'texture' in reward and (not isinstance(reward['texture'], str)
                                              or not re.fullmatch(r'[A-Z0-9_]+', reward['texture']))):
            raise invalid(f'{label} pack reward needs known products, a valid quantity and valid preview fields')
    elif kind in ('card', 'Equipment', 'Unlockable'):
        required = {'kind', 'uuid'} | ({'item_id'} if kind == 'card' else set())
        if (not required <= reward.keys() <= required | common
                or not isinstance(reward['uuid'], str) or not re.fullmatch(r'[0-9a-f]{32}', reward['uuid'])
                or kind == 'card' and not content_positive(reward['item_id'])):
            raise invalid(f'{label} item reward needs an exact edition or inventory UUID')
    else:
        raise invalid(f'{label} has an unknown reward kind')


def validate_authored_programs(programs, missions, invalid, moments=None, *, browser_moments=(), reward_packs=None,
                               expanded=False):
    if not isinstance(programs, list) or not programs:
        raise invalid('programs.json must contain a nonempty list of programs')
    index = {}
    referenced = set()
    linked_moments = set()
    fields = {'id', 'list_groups', 'name', 'subtitle', 'texture_name', 'texture_name_bkg',
              'repeat', 'total_points', 'stages', 'tiers'}
    for position, program in enumerate(programs, 1):
        label = f'programs.json program {position}'
        optional = program.keys() & {'parallel_goals', 'legacy_thresholds'} if expanded and isinstance(program, dict) else set()
        if not content_record(program, fields | optional):
            raise invalid(f'{label} must contain {", ".join(sorted(fields))}')
        parallel = program.get('parallel_goals', False)
        legacy = program.get('legacy_thresholds', [])
        if ('parallel_goals' in optional and parallel is not True or not isinstance(legacy, list)
                or any(not content_positive(value) for value in legacy) or sorted(set(legacy)) != legacy
                or legacy and not parallel):
            raise invalid(f'{label} needs parallel goals and increasing legacy claim thresholds')
        program_id = program['id']
        if (not content_positive(program_id) or program_id == PROGRAM_ID or program_id in index
                or affinity_index(program_id, AFFINITY_LEGACY_PROGRAM_BASE, len(MLB_TEAMS)) is not None
                or affinity_index(program_id, AFFINITY_PROGRAM_BASE, AFFINITY_PROGRAM_COUNT) is not None):
            raise invalid(f'{label} has an invalid, reserved or duplicate program id')
        groups = program['list_groups']
        if (not isinstance(groups, list) or not groups
                or any(not content_positive(group) or group in (10000, 10002)
                       or affinity_index(group, AFFINITY_CLUB_GROUP_BASE, len(MLB_TEAMS)) is not None
                       for group in groups) or len(set(groups)) != len(groups)):
            raise invalid(f'{label} list_groups must contain distinct, non-reserved group IDs')
        for field in ('name', 'subtitle'):
            if not content_text(program[field]):
                raise invalid(f'{label} {field} must be nonempty text valid in XML')
        for field in ('texture_name', 'texture_name_bkg'):
            value = program[field]
            if not isinstance(value, str) or not re.fullmatch(r'[A-Z0-9_]*', value):
                raise invalid(f'{label} {field} must be a bare texture key or empty text')
        total = program['total_points']
        if not content_positive(total):
            raise invalid(f'{label} total_points must be a positive integer')
        if program['repeat'] != 'next_game':
            raise invalid(f'{label} repeat must be next_game')
        stages = program['stages']
        if not isinstance(stages, list) or not 1 <= len(stages) <= 255:
            raise invalid(f'{label} must contain 1 to 255 stages')
        stage_ids, goal_ids = set(), set()
        points = 0
        previous_tab = -1
        for position, stage in enumerate(stages):
            stage_fields = {'id', 'name', 'goals'}
            if isinstance(stage, dict) and 'tab' in stage:
                stage_fields.add('tab')
                tab = stage['tab']
                if not parallel or type(tab) is not int or tab < 0 or tab not in (previous_tab, previous_tab + 1):
                    raise invalid(f'{label} tab numbers require parallel goals and must be consecutive from 0')
            else:
                tab = position
                if tab != previous_tab + 1:
                    raise invalid(f'{label} specify tab on every group after sharing a tab')
            if tab >= 6:
                raise invalid(f'{label} exceeds the 6 program tabs. Group parallel goals with the same tab')
            previous_tab = tab
            if moments is not None and isinstance(stage, dict) and 'moment_goal' in stage:
                stage_fields.add('moment_goal')
            if (not content_record(stage, stage_fields) or not content_positive(stage['id'])
                    or stage['id'] in stage_ids or not content_text(stage['name'])
                    or not isinstance(stage['goals'], list) or not stage['goals']):
                raise invalid(f'{label} stages need unique ids, names and a nonempty goal list')
            stage_ids.add(stage['id'])
            for goal in stage['goals']:
                if not content_record(goal, {'mission_id', 'points'}):
                    raise invalid(f'{label} each goal must contain mission_id and points')
                mid = goal['mission_id']
                if not content_positive(mid) or mid not in missions:
                    raise invalid(f'{label} goal references an unknown mission')
                if 'program' not in missions[mid]['shows_in'] or mid in goal_ids:
                    raise invalid(f'{label} goal mission {mid} needs program placement and a unique reference')
                if missions[mid]['evaluator'] == 'set_exchange' and (not parallel or mid in referenced):
                    raise invalid(f'{label} set exchange {mid} needs one parallel program')
                if missions[mid].get('repeatable') and not parallel:
                    raise invalid(f'{label} repeatable mission {mid} needs a parallel program')
                if not content_positive(goal['points']):
                    raise invalid(f'{label} goal points must be a positive integer')
                goal_ids.add(mid)
                points += goal['points']
            if 'moment_goal' in stage_fields:
                link = stage['moment_goal']
                if (not content_record(link, {'group_id', 'moment_id', 'credit_mission_id'})
                        or any(not content_positive(value) for value in link.values())):
                    raise invalid(f'{label} moment_goal needs positive group, moment and credit mission ids')
                mid = link['moment_id']
                if mid not in moments or mid in linked_moments:
                    raise invalid(f'{label} moment_goal references an unknown or already linked Moment')
                credit = link['credit_mission_id']
                if (not any(goal['mission_id'] == credit for goal in stage['goals'])
                        or missions[credit]['target'] != 1
                        or missions[credit]['shows_in'] != ['program']):
                    raise invalid(f'{label} moment_goal needs a one-unit program goal in its stage')
                if link['group_id'] in stage_ids:
                    raise invalid(f'{label} moment_goal group id conflicts with a stage')
                stage_ids.add(link['group_id'])
                linked_moments.add(mid)
        if total > points or not parallel and total != points:
            raise invalid(f'{label} total_points must equal the sum of goal points or cap parallel goals')
        referenced.update(goal_ids)
        tiers = program['tiers']
        if not isinstance(tiers, list) or not tiers:
            raise invalid(f'{label} must contain at least one reward tier')
        previous = 0
        for tier in tiers:
            if (not content_record(tier, {'threshold', 'reward'}) or not content_positive(tier['threshold'])
                    or not previous < tier['threshold'] <= total):
                raise invalid(f'{label} tier thresholds must be positive and strictly increasing up to total_points')
            previous = tier['threshold']
            reward = tier['reward']
            if parallel:
                validate_expanded_reward(reward, SHOP_PACKS.keys() | SHOP_BUNDLES.keys() | (reward_packs or {}).keys(),
                                         label, invalid)
                continue
            kind = reward.get('kind') if isinstance(reward, dict) else None
            if kind == 'stubs' and content_record(reward, {'kind', 'amount'}) and content_positive(reward['amount']):
                continue
            pack_fields = {'kind', 'product_id'}
            if kind == 'pack' and reward_packs is not None and 'replaces' in reward:
                pack_fields.add('replaces')
            if kind == 'pack' and content_record(reward, pack_fields):
                product = reward['product_id']
                known_packs = SHOP_PACKS.keys() | (reward_packs or {}).keys()
                if not content_positive(product) or product not in known_packs:
                    raise invalid(f'{label} tier references an unknown pack product')
                if 'replaces' in reward and (not content_positive(reward['replaces'])
                                             or reward['replaces'] not in known_packs
                                             or reward['replaces'] == product):
                    raise invalid(f'{label} replaces must reference a different known pack')
                continue
            raise invalid(f'{label} tier must award positive Stubs or an owned pack product')
        if previous != total:
            raise invalid(f'{label} last tier threshold must equal total_points')
        if not set(legacy) <= {tier['threshold'] for tier in tiers}:
            raise invalid(f'{label} legacy claim thresholds must exist in the new track')
        index[program_id] = program
    if any('program' in mission['shows_in'] and mid not in referenced for mid, mission in missions.items()):
        raise invalid('missions.json has a mission with program placement and no program goal reference')
    if moments is not None and linked_moments.union(browser_moments) != moments.keys():
        raise invalid('moments.json has an unlinked program Moment')
    return index


def load_mission_content(directory):
    return tuple(load_title_content(directory).missions.values())


@lru_cache(maxsize=1)
def active_title_content():
    return load_title_content(MISSION_CONTENT_DIR)


def active_missions():
    return tuple(mission for mission in active_title_content().missions.values()
                 if 'daily' in mission.get('shows_in', ('daily',)))


def mission_count(counters, key):
    value = counters.get(key, 0) if isinstance(counters, dict) else 0
    return max(0, value) if type(value) is int else 0


def mission_unit(mission):
    if mission['evaluator'] == 'pitching_outs' and mission.get('card_filter'):
        return 'Innings'
    return STAT_MISSIONS.get(mission['evaluator'], ('Games',))[0]


def mission_rows(profile):
    progress = profile.get('mission_progress')
    paid_cycles = profile.get('mission_paid_cycles')
    for mission in active_missions():  # Preserve the shared stage/slot row order.
        key = str(mission['id'])
        target = mission['target']
        remaining = mission_count(progress, key) - mission_count(paid_cycles, key) * target
        current = min(target, max(0, remaining))
        xp = mission.get('xp', 0)
        reward = f'{mission["reward"]["amount"]} Stubs'
        if xp:
            reward += f' and {xp} XP'
        description = f'{mission["description"]} Reward: {reward}.'
        yield mission, dict(id=mission['id'], name=mission['name'], description=description,
                            type_tab=0, is_complete=int(current == target),
                            progress_current=current, progress_max=target, stat=mission_unit(mission))


def program_daily_goals(stage, profile):
    rows = list(mission_rows(profile))
    group = mini_node(stage, 'goals', id=DAILY_GOAL_GROUP_ID, name='Daily Missions',
                      description='Finish games against the CPU in Diamond Dynasty.',
                      type=0, is_group=1, is_complete=int(all(fields['is_complete'] for _, fields in rows)),
                      type_tab=0, tickets=0, mode_name='')
    for _, fields in rows:
        goal = mini_node(group, 'goal', type=0, tickets=0, mission_criteria_id=0,
                         preview_count=0, mode_name='', **fields)
        ET.SubElement(goal, 'items')


def mission_slots(params):
    profile = load_state(migrate_team=False).get('profile', {})
    response = ET.Element('response')
    missions = ET.SubElement(response, 'missions')
    for mission, fields in mission_rows(profile):
        # The type-0 script binds current_progress/max_progress at 0x35fc94/0x35fcc4.
        row = mini_node(missions, 'mission', mission_slot_id=mission['slot_id'],
                        current_progress=fields['progress_current'], max_progress=fields['progress_max'],
                        timed_tab=0, timed_remaining=0, submode=0, **{MISSION_REROLL_FLAG: 0}, **fields)
        # The type-0 detail reads the amount (0x35fa94) with a fixed XP display
        # argument (0x3539a0). The description also advertises the Stubs.
        extras = ET.SubElement(ET.SubElement(row, 'reward'), 'extras')
        mini_node(extras, 'extra', amount=mission.get('xp', 0))
    return mini_xml(response)


def starter_missions(_params):
    """arena_tutorial.get_user_progress: the starter tutorial, sent as done (five tasks, step 5).

    The tutorial counts as done when current_step equals the task count (0x9a6880), and Home shows the team
    summary (name, six squad ratings from arena_home.panels squad_stats) instead of the Starter Missions list
    once the step reaches 5 -- what the real game shows after its first-time tutorial. While the tutorial is
    not done (step below the count) the client locks the tabs and walks the forced first-time flow (live check
    2026-11-27, reports/online/dd-content/starter-panel.md), so the list cannot serve as a mission board.
    The five tasks carry the first Daily Missions for completeness; nothing is paid from here."""
    profile = load_state(migrate_team=False).get('profile', {})
    rows = list(mission_rows(profile))[:5]
    response = ET.Element('response')
    tasks = mini_node(response, 'dd_tutorial_tasks', current_step=5,
                      mission_group=0, moment_group=0, moment_set=0)
    for mission, fields in rows:
        progress = f'{fields["progress_current"]}/{fields["progress_max"]}'
        mini_node(tasks, 'task', id=fields['id'], description=f'{fields["name"]} ({progress})',
                  status=1 + fields['is_complete'], moment_id=0, reward_item_id=0,
                  reward_stubs_amount=mission['reward']['amount'], reward_xp_amount=mission.get('xp', 0),
                  reward_tickets_amount=0)
    for index in range(len(rows), 5):  # Older mission catalogues: keep five tasks so the step still matches.
        mini_node(tasks, 'task', id=index + 1, description='', status=2, moment_id=0, reward_item_id=0,
                  reward_stubs_amount=0, reward_xp_amount=0, reward_tickets_amount=0)
    return mini_xml(response)


def authored_program_state(profile, program):
    return profile.get('authored_programs', {}).get(str(program['id']), {})


def authored_program_status(program, saved, missions):
    """Return points and the first unfinished stage (or the stage count when complete)."""
    units = saved.get('units')
    current_stage = len(program['stages'])
    points = 0
    for index, stage in enumerate(program['stages']):
        for goal in stage['goals']:
            mid = goal['mission_id']
            mission = missions[mid]
            cycles = mission_count(units, str(mid)) // mission['target']
            if cycles:
                points += goal['points'] * (cycles if mission.get('repeatable') else 1)
            else:
                current_stage = min(current_stage, index)
    total = program['total_points']
    return min(total, points), len(program['stages']) if points >= total else current_stage


def authored_reward_products(reward):
    products = reward.get('products') or (reward['product_id'],)
    choices = choice_pack_products()
    available = []
    for product in products:
        if product in choices:
            try:
                choice_pack_offer(choices[product])
            except ShopRefusal:
                continue
        available.append(product)
    return available


def authored_reward_tier(level, definition, *, products=None):
    reward = definition['reward']
    kind = reward['kind']
    stubs = reward.get('stubs', reward.get('amount', 0))
    xp = reward.get('xp', 0)
    threshold = definition['threshold']
    if kind == 'card':
        item_id = reward['item_id']
        card = card_by_id(item_id)
        if card and card['uuid'] == reward['uuid']:
            handle, art_id = player_art()['override'].get(item_id, ('', 0))
            if handle and handle != 'ACTIONGENERIC' and art_id == item_id:
                return PathTier(level, threshold, stubs, 0, card, xp=xp)
        stubs += AFFINITY_CARD_FALLBACK_STUBS
    elif kind in ('Equipment', 'Unlockable'):
        item = next((item for item in inventory_data()['catalogue'].get(kind, ())
                     if item['uuid'] == reward['uuid']), None)
        if item:
            face = equip_face(kind, item, quantity=1, no_sell=1)
            if face is not None:
                texture = face.get('texture_name') or face.get('texture_name_lg') or face.get('texture_name_sm')
                if texture:
                    face.attrib.update(texture_name=texture, item_label_aaadeb49z9__=face.get('name'))
                    return PathTier(level, threshold, stubs, 0, xp=xp, inventory_item=face)
        stubs += AFFINITY_CARD_FALLBACK_STUBS
    elif kind == 'pack':
        if products is None:
            products = authored_reward_products(reward)
        if products:
            return PathTier(level, threshold, stubs, products[0], xp=xp)
        stubs += AFFINITY_CARD_FALLBACK_STUBS
    return PathTier(level, threshold, stubs, 0, xp=xp)


def authored_pack_preview(item, reward):
    item.set('quantity', str(reward.get('quantity', 1)))
    if name := reward.get('name'):
        item.attrib.update(name=name, item_label_aaadeb49z9__=name, description=name)
    if texture := reward.get('texture'):
        item.set('texture_name', texture)


def authored_claim_thresholds(program, saved):
    if 'claimed_thresholds' in saved:
        return set(saved['claimed_thresholds'])
    legacy = program.get('legacy_thresholds', ())
    return {legacy[level - 1] for level in saved.get('claimed_tiers', ())
            if type(level) is int and 1 <= level <= len(legacy)}


def authored_texture(key):
    if key and any(Path(folder, 'CROSS', 'LIVE', key + '.WEBP').is_file()
                   for folder in (LAYOUT.update, LAYOUT.base) if folder):
        return key
    return ''


def authored_current_tab(program, current):
    # Settlement still uses group indices and the past-the-end completion sentinel.
    current = min(current, len(program['stages']) - 1)
    return program['stages'][current].get('tab', current)


def authored_program_fields(program, saved, missions):
    points, current = authored_program_status(program, saved, missions)
    tiers = program['tiers']
    reached = sum(tier['threshold'] <= points for tier in tiers)
    next_level = min(len(tiers), reached + 1)
    total = program['total_points']
    fields = program_fields({})
    fields.update(id=program['id'], name=program['name'], name_short=program['name'],
                  subtitle=program['subtitle'], description=program['subtitle'],
                  program_group_id=program['list_groups'][0],
                  texture_name=authored_texture(program['texture_name']),
                  texture_name_bkg=authored_texture(program['texture_name_bkg']),
                  tickets_earned=points, total_program_tickets=total, max_program_tickets=total,
                  max_tickets=total, percent_complete=points * 100 // total, is_complete=int(points == total),
                  current_stage=authored_current_tab(program, current),
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=tiers[next_level - 1]['threshold'] - points,
                  xp_earned=points, xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached,
                  # The native loop check reads this threshold (0xf0e842).
                  # FRONTEND 0x3617bd still uses a literal /25,000 caption.
                  has_unlimited_reward='False', just_completed_program='False', max_bonus_tickets=total)
    return fields


def authored_goal_xp(mission):
    # A mission on both boards earns its XP through daily cycle settlement.
    return 0 if 'daily' in mission.get('shows_in', ()) else mission.get('xp', 0)


def authored_voucher_batch(group, mission, points, redeemed):
    batch = mission['voucher_batch']
    size = batch['count']
    batch_points = size * points
    row = mini_node(group, 'goal', id=batch['id'], type=2, type_tab=0, mode_name='Mini Seasons',
                    name=f'Exchange {size} Mini Seasons 2023 Postseason Vouchers',
                    description=f'Every {size} automatic redemptions award {batch_points} stars in total.',
                    tickets=batch_points, is_complete=0, progress_current=redeemed % size, progress_max=size,
                    mission_criteria_id=0, preview_count=0, stat='Vouchers')
    ET.SubElement(row, 'items')


def authored_program_goals(parent, program, saved, missions, current_stage, *, include_moments=False):
    stages = ET.SubElement(parent, 'stages')
    units = saved.get('units')
    cpu_mode = 'Play vs. CPU'
    mini_mode = 'Play vs. CPU or Mini Seasons'
    exchange_goals = [goal for stage in program['stages'] for goal in stage['goals']
                      if missions[goal['mission_id']]['evaluator'] == 'set_exchange']
    previous_tab = -1
    for index, definition in enumerate(program['stages']):
        tab = definition.get('tab', index)
        showdown_stage = all(missions[goal['mission_id']]['evaluator'] == 'showdown_final'
                             for goal in definition['goals'])
        mini_goals = {goal['mission_id'] for goal in definition['goals']
                      if 6 in missions[goal['mission_id']].get('modes', ())}
        voucher_stage = all(missions[goal['mission_id']]['evaluator'] == 'mini_season_voucher'
                            for goal in definition['goals'])
        mode = 'Showdown' if showdown_stage else 'Mini Seasons' if voucher_stage else mini_mode if mini_goals else cpu_mode
        where = 'the modes listed on each goal' if 0 < len(mini_goals) < len(definition['goals']) else mode
        if tab != previous_tab:
            stage = mini_node(stages, 'stage', stage=tab,
                              is_unlocked=int(program.get('parallel_goals') or tab <= current_stage))
            previous_tab = tab
        goals = mini_node(stage, 'goals', id=definition['id'], name=definition['name'],
                          description=f'Complete {definition["name"]} goals in {where}.',
                          type=2, is_group=1, is_complete=1, type_tab=0, tickets=0, mode_name=mode)
        # Type 2 uses these goal rows directly, as Team Affinity does. Type 0
        # would index the global daily DATA_M slots and show the wrong goals.
        for goal in definition['goals']:
            mission = missions[goal['mission_id']]
            if mission['evaluator'] == 'set_exchange':
                continue
            target = mission['target']
            units_earned = mission_count(units, str(mission['id']))
            current = units_earned % target if mission.get('repeatable') else min(target, units_earned)
            complete = int(current == target)
            description = mission['description']
            xp = authored_goal_xp(mission)
            if xp:
                description += f' Reward: {xp} XP.'
            display_scale = 3 if mission['evaluator'] == 'pitching_outs' else 1
            showdown = mission['evaluator'] == 'showdown_final'
            voucher = mission['evaluator'] == 'mini_season_voucher'
            row = mini_node(goals, 'goal', id=mission['id'], type=2, type_tab=0,
                            mode_name='Showdown' if showdown else 'Mini Seasons' if voucher
                            else mini_mode if mission['id'] in mini_goals else cpu_mode,
                            name=mission['name'], description=description,
                            is_complete=complete, tickets=goal['points'],
                            progress_current=complete if showdown else current // display_scale,
                            progress_max=1 if showdown else target // display_scale, mission_criteria_id=0, preview_count=0,
                            stat='Vouchers' if voucher else mission_unit(mission))
            ET.SubElement(row, 'items')
            if voucher:
                authored_voucher_batch(goals, mission, goal['points'], units_earned)
            if not complete:
                goals.set('is_complete', '0')
        # The action checks stage == current_stage. Parallel program exchanges
        # are always on that stage's detail, with one canonical postgame row.
        shown_exchanges = (exchange_goals if tab == current_stage else []) if include_moments else [
            goal for goal in definition['goals'] if missions[goal['mission_id']]['evaluator'] == 'set_exchange']
        if shown_exchanges:
            add_set_exchange_goals(stage, program, saved, shown_exchanges, missions)
            if include_moments:
                exchange_goals = []
        if include_moments and 'moment_goal' in definition:
            link = definition['moment_goal']
            moment = active_title_content().moments[link['moment_id']]
            credit = next(goal for goal in definition['goals'] if goal['mission_id'] == link['credit_mission_id'])
            won = int(moment['id'] in saved.get('moment_wins', ()))
            desc = f'Earn the same {credit["points"]} program points through either {definition["name"]} task.'
            group = mini_node(stage, 'goals', id=link['group_id'], name='Moments', description=desc,
                              type=1, is_group=1, is_complete=won, type_tab=0, tickets=0, mode_name='Moments')
            row = mini_node(group, 'goal', id=moment['id'], type=1, type_tab=0, mode_name='Moments',
                            name=moment['name'], description=moment['description'], is_complete=won,
                            tickets=credit['points'], progress_current=won, progress_max=1,
                            mission_criteria_id=0, preview_count=0, stat='Games')
            ET.SubElement(row, 'items')


def authored_program_view(program):
    state = load_state(migrate_team=False)
    profile = state.get('profile', {})
    saved = authored_program_state(profile, program)
    missions = active_title_content().missions
    moment_ids = tuple(stage['moment_goal']['moment_id'] for stage in program['stages'] if 'moment_goal' in stage)
    PROGRAM_MOMENT_CONTEXT.set(moment_ids or None)
    fields = authored_program_fields(program, saved, missions)
    if grant_authored_tiers(state, program, saved, fields['tickets_earned'], upgrades_only=True):
        save_state(state)
    response = ET.Element('response')
    row = mini_node(response, 'program', **fields)
    authored_program_goals(row, program, saved, missions, fields['current_stage'], include_moments=True)
    rewards = ET.SubElement(row, 'rewards')
    parallel = program.get('parallel_goals')
    claimed = authored_claim_thresholds(program, saved) if parallel else set(saved.get('claimed_tiers', ()))
    for level, definition in enumerate(program['tiers'], 1):
        tier = authored_reward_tier(level, definition)
        reward_row = program_tier_row(rewards, tier, fields['tickets_earned'],
                                      (tier.threshold if parallel else level) in claimed)
        if tier.pack_id and parallel:
            item = reward_row.find('item')
            authored_pack_preview(item, definition['reward'])
            reward_row.set('name', item.get('name'))
    unlimited = ET.SubElement(row, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def authored_program_list(programs):
    profile = load_state(migrate_team=False).get('profile', {})
    missions = active_title_content().missions
    response = ET.Element('response')
    first = programs[0]
    mini_node(response, 'active_program', id=first['id'], name_short=first['name'],
              texture_name=authored_texture(first['texture_name']))
    rows = mini_node(response, 'programs', display_mode=0)
    for program in programs:
        fields = authored_program_fields(program, authored_program_state(profile, program), missions)
        row = mini_node(rows, 'program', **fields, featured_label_rtay_8i_='Tier Rewards')
        featured = ET.SubElement(row, 'featured_items')
        tiers = list(enumerate(program['tiers'], 1))
        previews = [(level, tier) for level, tier in tiers if tier['reward']['kind'] == 'pack'] or tiers
        while len(previews) < 2:
            previews.append(previews[0])
        for level, definition in previews[:2]:
            tier = authored_reward_tier(level, definition)
            program_item(featured, tier, tag='featured_item')
            if tier.pack_id and program.get('parallel_goals'):
                authored_pack_preview(featured[-1], definition['reward'])
    return mini_xml(response)


# One Team Affinity track per division. Store club points as the source of truth.
AFFINITY_PROGRAM_BASE = 20100
AFFINITY_LEGACY_PROGRAM_BASE = 20000
AFFINITY_CLUB_GROUP_BASE = 10030
AFFINITY_DIVISIONS = ('AL East', 'AL Central', 'AL West', 'NL East', 'NL Central', 'NL West')
AFFINITY_SEASON = 5
AFFINITY_PROGRAM_COUNT = AFFINITY_SEASON * len(AFFINITY_DIVISIONS)
AFFINITY_ART_BASE = 520100
AFFINITY_GAME_CREDITS = 1
AFFINITY_WIN_BONUS = 1
AFFINITY_TASK_CREDITS = 10
AFFINITY_STOP_TA = 5000
AFFINITY_BONUS_STUBS = 100
AFFINITY_CARD_FALLBACK_STUBS = 300
AFFINITY_LEGACY_CLUB_CAP = 60
AFFINITY_LEGACY_TRACK_TA = 200000  # Fixed migration scale after the old 300-point track.
# Stable claim key, kind, quantity, pack product or card club slot. None selects the division pack.
AFFINITY_TIERS = (
    ('pack', 'pack', 1, None),
    ('stubs', 'stubs', 150, None),
    ('xp', 'xp', 250, None),
    ('pack-04', 'pack', 1, 510001),
    ('stubs-05', 'stubs', 350, None),
    ('card', 'card', 1, 0),
    ('xp-07', 'xp', 500, None),
    ('pack-08', 'pack', 1, 510004),
    ('stubs-09', 'stubs', 500, None),
    ('xp-10', 'xp', 750, None),
    ('pack-11', 'pack', 1, 510002),
    ('stubs-12', 'stubs', 650, None),
    ('card', 'card', 1, 1),
    ('xp-14', 'xp', 1000, None),
    ('pack-15', 'pack', 1, 510005),
    ('stubs-16', 'stubs', 750, None),
    ('xp-17', 'xp', 1250, None),
    ('pack-18', 'pack', 1, 510001),
    ('stubs-19', 'stubs', 1100, None),
    ('card', 'card', 1, 2),
    ('xp-21', 'xp', 1500, None),
    ('pack-22', 'pack', 1, 510006),
    ('stubs-23', 'stubs', 1250, None),
    ('xp-24', 'xp', 1750, None),
    ('pack-25', 'pack', 1, 510002),
    ('stubs-26', 'stubs', 1500, None),
    ('pack-27', 'pack', 1, 510004),
    ('xp-28', 'xp', 2000, None),
    ('stubs-29', 'stubs', 1750, None),
    ('card', 'card', 1, 3),
    ('xp-31', 'xp', 2250, None),
    ('pack-32', 'pack', 1, 510005),
    ('stubs-33', 'stubs', 2000, None),
    ('xp-34', 'xp', 2500, None),
    ('pack-35', 'pack', 1, 510002),
    ('stubs-36', 'stubs', 2250, None),
    ('xp-37', 'xp', 3000, None),
    ('pack-38', 'pack', 1, 510006),
    ('stubs-39', 'stubs', 2500, None),
    ('card', 'card', 1, 4),
)
AFFINITY_DIVISION_CAP = len(AFFINITY_TIERS) * AFFINITY_STOP_TA
_affinity_lineup = None


def affinity_index(value, base, count):
    try:
        index = int(str(value)) - base
    except ValueError:
        return None
    return index if 0 <= index < count else None


def affinity_task_credits(state, club):
    return state.get('team_affinity', {}).get('task_credits', {}).get(str(club), 0)


def affinity_division_clubs(division):
    return range(division * 5, division * 5 + 5)


def affinity_division_points(state, division):
    clubs = affinity_division_clubs(division)
    old = state.get('team_affinity', {}).get('points', {})
    legacy = sum(min(old.get(str(club), 0), AFFINITY_LEGACY_CLUB_CAP) for club in clubs)
    old_cap = 5 * AFFINITY_LEGACY_CLUB_CAP
    # Preserve the fractional old progress, rounded up to the next whole TA point.
    migrated = (legacy * AFFINITY_LEGACY_TRACK_TA + old_cap - 1) // old_cap
    completed = sum(affinity_task_credits(state, club) // AFFINITY_TASK_CREDITS for club in clubs)
    return migrated + completed * AFFINITY_STOP_TA


def affinity_pack_id(division):
    return next((pid for pid, pack in choice_pack_products().items() if pack.get('affinity_division') == division),
                510010 + division)


def affinity_basic_card(club):
    # A deterministic Live Series reward. Prefer a Bronze/Silver-level card when possible.
    pool = [card for card in all_cards() if card['team_id'] == club and card.get('series') == 'Live'
            and card['roster_player_id'] > 0 and card['display_position'] in FIELD_NUMBER]
    return max(pool, key=lambda card: (card['ovr'] < 80, card['ovr'], -card['item_id']), default=None)


def affinity_art_name(division, season):
    division_key = AFFINITY_DIVISIONS[division].replace(' ', '').upper()
    return f'PRO_TA_{division_key}_{season:02d}'


@lru_cache(maxsize=2)
def affinity_tile_art(update_dir):
    """Register the stock division tiles without creating files."""
    registry = {'entries': [], 'files': {}, 'names': set()}
    if update_dir is None:
        return registry
    directory = os.path.join(update_dir, 'CROSS', 'LIVE')
    for index in range(AFFINITY_PROGRAM_COUNT):
        season, division = divmod(index, len(AFFINITY_DIVISIONS))
        name = affinity_art_name(division, AFFINITY_SEASON - season)
        try:
            with open(os.path.join(directory, name + '.WEBP'), 'rb') as source:
                data = source.read(512 * 1024 + 1)
        except OSError:
            continue
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            if register_picture(registry, name, AFFINITY_ART_BASE + index, f'affinity-{index}', data):
                registry['names'].add(name)
    return registry


def affinity_title(division, season):
    return f'{AFFINITY_DIVISIONS[division]} - Season {season}'


def affinity_fields(state, division):
    division_name = AFFINITY_DIVISIONS[division]
    points = affinity_division_points(state, division)
    reached = min(len(AFFINITY_TIERS), points // AFFINITY_STOP_TA)
    next_level = min(len(AFFINITY_TIERS), reached + 1)
    preferred = affinity_art_name(division, AFFINITY_SEASON)
    texture = preferred if preferred in affinity_tile_art(UPDATE_DIR)['names'] else affinity_art_name(division, 1)
    fields = program_fields({})
    fields.update(id=AFFINITY_PROGRAM_BASE + division, name=affinity_title(division, AFFINITY_SEASON),
                  name_short=division_name.upper(), subtitle=f'SEASON {AFFINITY_SEASON}',
                  description=f'Play with {division_name} players to earn Team Affinity points.',
                  program_group_id=10002, texture_name=texture,
                  tickets_earned=points, total_program_tickets=AFFINITY_DIVISION_CAP,
                  max_tickets=AFFINITY_DIVISION_CAP, max_program_tickets=AFFINITY_DIVISION_CAP,
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=max(0, next_level * AFFINITY_STOP_TA - points),
                  percent_complete=min(100, points * 100 // AFFINITY_DIVISION_CAP),
                  is_complete=int(points >= AFFINITY_DIVISION_CAP), ui_type=2,
                  max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False', just_completed_program='False',
                  xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached)
    return fields


def affinity_goals(program, state, division):
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    modes = 'Play vs. CPU, Mini Seasons, Conquest, and Showdown'
    group = mini_node(stage, 'goals', id=division + 1, name='Team Build Missions',
                      description='Repeat club tasks to earn Team Affinity points.',
                      type=2, type_tab=0, is_group=1, is_complete=0, tickets=0, mode_name=modes)
    for club in affinity_division_clubs(division):
        club_name = MLB_TEAMS[club][2]
        credits = affinity_task_credits(state, club) % AFFINITY_TASK_CREDITS
        description = (f'Finish a game with a {club_name} player in the lineup or rotation. '
                       f'A finish gives {AFFINITY_GAME_CREDITS} credit and a win adds {AFFINITY_WIN_BONUS}. '
                       'Only successful Showdown moments count. '
                       f'After the track, every {AFFINITY_STOP_TA} TA pays {AFFINITY_BONUS_STUBS} Stubs.')
        goal = mini_node(group, 'goal', id=club + 1, type=2, type_tab=0, mode_name=modes,
                         name=f'REPEATABLE: {AFFINITY_TASK_CREDITS} game credits with {club_name}',
                         description=description, is_complete=0, tickets=AFFINITY_STOP_TA,
                         progress_current=credits, progress_max=AFFINITY_TASK_CREDITS,
                         mission_criteria_id=0, preview_count=0, stat='GAME CREDITS')
        ET.SubElement(goal, 'items')


def affinity_reward_key(kind, club):
    return f'card:{club}' if kind == 'card' else kind


def affinity_tiers(division):
    for level, (key, kind, amount, target) in enumerate(AFFINITY_TIERS, 1):
        if kind == 'card':
            target = division * 5 + target
            key = affinity_reward_key(kind, target)
        elif kind == 'pack' and target is None:
            target = affinity_pack_id(division)
            if target != 510010 + division:
                key = f'pack:{target}'
        yield level, level * AFFINITY_STOP_TA, key, kind, amount, target


def affinity_claims(affinity, division):
    claims = set(affinity.get('division_claims', {}).get(str(division), ()))
    old_claims = affinity.get('claims', {})
    for club in affinity_division_clubs(division):
        for tier in old_claims.get(str(club), ()):
            # Legacy tiers 1-3 were the same wallet/XP/division pack per club.
            if tier in (1, 2, 3):
                claims.add(('stubs', 'xp', 'pack')[tier - 1])
            elif tier == 4:
                claims.add(affinity_reward_key('card', club))
    return claims


def affinity_view(division):
    state = load_state()
    fields = affinity_fields(state, division)
    points = fields['tickets_earned']
    if affinity_grant_tiers(state, division, points):
        save_state(state)
    claimed = affinity_claims(state.get('team_affinity', {}), division)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    affinity_goals(program, state, division)
    rewards = ET.SubElement(program, 'rewards')
    for level, threshold, key, kind, amount, target in affinity_tiers(division):
        pack_id = target if kind == 'pack' else 0
        card = affinity_basic_card(target) if kind == 'card' else None
        stubs = amount if kind == 'stubs' else 0
        if kind == 'card' and card is None:
            stubs = AFFINITY_CARD_FALLBACK_STUBS
        paid = key in claimed
        row = program_tier_row(rewards, PathTier(level, threshold, stubs, pack_id, card), points, paid)
        # A migrated payout can already be paid even when its new stop is ahead.
        row.set('status_index', str(int(points >= threshold)))
        if kind == 'xp':
            row.set('name', 'XP')
            row.find('item').set('item_label_aaadeb49z9__', 'XP')
            extra = row.find('extras/extra')
            extra.attrib.update(amount=str(amount), type_index='1', label='XP')
        elif kind == 'pack' or card is not None:
            row.find('item').set('quantity', str(amount))
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def affinity_list(divisions):
    state = load_state()
    return affinity_list_reply([(affinity_fields(state, division), affinity_pack_id(division))
                                for division in divisions])


def affinity_list_reply(rows):
    response = ET.Element('response')
    first = rows[0][0]
    mini_node(response, 'active_program', id=first['id'], name_short=first['name_short'],
              texture_name=first['texture_name'])
    # FRONTEND 0x7410a8 BranchValue selects TeamProgramList with decimal mode 0.
    # The literal "list" is a separate argument to the tile selection command.
    programs = mini_node(response, 'programs', display_mode=0)
    # ol_ProgramGroups reads only row identity, the tile labels, art and progress.
    # Keep the Program detail attributes on program.view.
    list_fields = ('id', 'name', 'name_short', 'subtitle', 'texture_name', 'percent_complete',
                   'is_complete', 'tickets_earned', 'max_tickets')
    for fields, featured_pack in rows:
        program = mini_node(programs, 'program', **{name: fields[name] for name in list_fields},
                            featured_label_rtay_8i_='Division Rewards')
        featured = ET.SubElement(program, 'featured_items')
        for pack_id in (featured_pack, 510001):
            item = mini_node(featured, 'featured_item', **program_pack_fields(pack_id))
            ET.SubElement(item, 'item_exclusives')
    return mini_xml(response)


def affinity_home_panel(state):
    panel = ET.Element('TeamAffinity')
    tracks = active_title_content().team_affinity
    for division, name in enumerate(AFFINITY_DIVISIONS):
        if tracks:
            track = tracks[AFFINITY_PROGRAM_BASE + division]
            _, points, _ = seasonal_affinity_position(state, track)
            cap = AFFINITY_LAP_TA
        else:
            points = min(affinity_division_points(state, division), AFFINITY_DIVISION_CAP)
            cap = AFFINITY_DIVISION_CAP
        mini_node(panel, 'program', name_short=name, tickets_earned=points, max_tickets=cap,
                  affinity_percent_aaaaaaahpal_=points * 100 // cap)  # script 0xea787a3a
    return ET.tostring(panel, encoding='unicode')


def affinity_card_clubs(cards):
    return sorted({card['team_id'] for card in cards if card and 0 <= card['team_id'] < len(MLB_TEAMS)})


def affinity_squad_clubs(squad):
    lineup, dh, _, rotation, _ = squad
    return affinity_card_clubs(lineup + dh + rotation)


def affinity_upload_clubs(state, record):
    global _affinity_lineup
    ids = [record['ids'][side] for side in SUMMARY_SIDES]
    setup, _affinity_lineup = _affinity_lineup, None
    if setup and setup[0] == ids:
        return setup[1]
    return affinity_squad_clubs(current_squad(active_saved_squad(state) or default_squad()))


def affinity_grant_tiers(state, division, points, *, replace_legacy_pack=True, rewards=None):
    affinity = state.get('team_affinity', {})
    key = str(division)
    claimed = affinity_claims(affinity, division)
    for _, threshold, reward, kind, amount, target in affinity_tiers(division):
        previously_paid = reward.startswith('pack:') and 'pack' in claimed
        if previously_paid and not replace_legacy_pack:
            continue
        upgraded = previously_paid and replace_legacy_pack
        if reward in claimed or (points < threshold and not upgraded):
            continue
        profile = state.setdefault('profile', {})
        if kind == 'pack':
            shop = state.setdefault('pack_shop', {})
            for _ in range(amount):
                grant_owned_pack(shop, target)
            if not upgraded:
                record_game_reward(rewards, affinity_title(division, AFFINITY_SEASON), pack=target, quantity=amount)
        elif kind == 'xp':
            profile['xp'] = min(0xffffffff, profile.get('xp', 0) + amount)
        elif kind == 'card':
            card = affinity_basic_card(target)
            if card is None:
                profile['stubs'] = profile.get('stubs', 0) + AFFINITY_CARD_FALLBACK_STUBS
            else:
                grant_card_copies(state, card, amount)
                record_game_reward(rewards, affinity_title(division, AFFINITY_SEASON), card=card, quantity=amount)
        else:
            profile['stubs'] = profile.get('stubs', 0) + amount
        claimed.add(reward)
    changed = claimed != set(affinity.get('division_claims', {}).get(key, ()))
    if changed:
        state.setdefault('team_affinity', {}).setdefault('division_claims', {})[key] = sorted(claimed)
    cycles = max(0, (points - AFFINITY_DIVISION_CAP) // AFFINITY_STOP_TA)
    paid_cycles = affinity.get('bonus_cycles', {}).get(key, 0)
    if cycles > paid_cycles:
        profile = state.setdefault('profile', {})
        profile['stubs'] = profile.get('stubs', 0) + (cycles - paid_cycles) * AFFINITY_BONUS_STUBS
        state.setdefault('team_affinity', {}).setdefault('bonus_cycles', {})[key] = cycles
        changed = True
    return changed


def affinity_record_game(state, receipt, clubs, won, *, rewards=None):
    affinity = state.setdefault('team_affinity', {})
    receipts = affinity.setdefault('game_receipts', {})
    if receipt in receipts:
        return
    clubs = sorted(set(clubs))
    receipts[receipt] = clubs
    credits = affinity.setdefault('task_credits', {})
    gained = AFFINITY_GAME_CREDITS + (AFFINITY_WIN_BONUS if won else 0)
    for club in clubs:
        key = str(club)
        credits[key] = credits.get(key, 0) + gained
    for division in sorted({club // 5 for club in clubs}):
        affinity_grant_tiers(state, division, affinity_division_points(state, division), rewards=rewards)


# Seasonal Team Affinity uses the same wire paths as the older six-tile revision.
AFFINITY_LAP_TA = 150000
AFFINITY_CHOICE_BASE = 518000
AFFINITY_R21_CHOICE_BASE = 518100
AFFINITY_UNLOCK_CHOICE_BASE = 518200
AFFINITY_CITY_CONNECT_CHOICE_BASE = 518300
AFFINITY_ROLES = ('boss', 'secondary', 'captain')
AFFINITY_PACK_REWARDS = {'show': 510001, 'unlock': 510043, 'ballin': 510005, 'box': 510001}
AFFINITY_COSMETICS = {
    'icon': ('Unlockable', (10005,)), 'banner': ('Unlockable', (10006,)),
    'stadium_sound': ('Unlockable', (10001,)), 'uniform': ('Unlockable', (10007, 10008)),
    'bat_skin': ('Equipment', ('Bat',)),
}
AFFINITY_COSMETIC_ROUNDS = {
    1: ('icon', 'banner', 'stadium_sound', 'uniform'),
    2: ('icon', 'bat_skin', 'uniform'),
    3: ('uniform',), 4: ('uniform',), 5: ('uniform',),
}
# Season 2 Unlockables stops without a Stubs chip hold the division's City Connect
# icon, banner and bat skin (2026-11-29 NL West and AL West recordings).
AFFINITY_CITY_CONNECT_ROUNDS = ('icon', 'banner', 'bat_skin')
AFFINITY_INVENTORY_ROLES = ('unlock', 'city_connect')
AFFINITY_STAT_FIELDS = {
    'H': ('batting', ('hits',)), 'HR': ('batting', ('home_runs',)),
    'XBH': ('batting', ('doubles', 'triples', 'home_runs')),
    'TB': ('batting', ('hits', 'doubles', 'triples', 'home_runs')),
    'R': ('batting', ('runs',)), 'RBI': ('batting', ('rbi',)), 'SB': ('batting', ('stolen_bases',)),
    'OUTS': ('pitching', ('pitching_outs',)), 'RA': ('pitching', ('runs_allowed',)),
    'K': ('pitching', ('pitching_strikeouts',)), 'SV': ('pitching', ('saves',)),
}
AFFINITY_STAT_NAMES = {
    'H': 'hits', 'HR': 'home runs', 'XBH': 'extra-base hits', 'TB': 'total bases',
    'R': 'runs', 'RBI': 'RBI', 'SB': 'stolen bases', 'OUTS': 'pitching outs', 'K': 'strikeouts',
    'SV': 'saves',
}


class AffinityTask(NamedTuple):
    id: int
    kind: str
    name: str
    description: str
    target: int
    ta: int
    items: tuple = ()
    club: int | None = None
    player: str = ''
    goals: tuple = ()


class AffinityTrack(NamedTuple):
    id: int
    season: int
    division: int
    tiers: tuple
    choices: dict
    groups: dict
    voucher_ta: int
    revised: int  # claim revision: 0 six-tile tracks, 21 seasonal, 26 with the r26 schedules


def affinity_choice_definition(season, division, series, role, product_id, editions, *, revised):
    region = AFFINITY_DIVISIONS[division]
    suffix = region.replace(' ', '').upper()
    labels = {
        'boss': (f'Season {season} {region} Boss Choice Pack', 'BOSS'),
        'captain': (f'Season {season} {region} Captain Choice Pack', 'CAPTAIN'),
        'secondary': (f'{series} {region} Choice Pack', {1: 'HENCHMEN', 2: 'FUTURESTARS', 5: 'RETRO'}.get(season)),
    }
    label, key = labels[role]
    texture = f'CPACK_TA{season}_{key}_{suffix}' if key else 'CPACK_DIAMOND_CLASSICS'
    picks = 2 if season == 1 and role == 'secondary' else 1
    pack = dict(id=product_id, name=label, description=f'Choose {picks} player item(s).',
                cost=0, texture=texture,
                source='base' if role == 'captain' or (season == 1 and role == 'secondary') else 'update',
                partial_pool=True, exact_pool=True,
                rounds=[{'picks': min(picks, len(editions)), 'options': [row['item_id'] for row in editions]}])
    if revised:
        pack['description'] = 'Choose 1 of 5 Diamond player items.'
        if season == 1 and role == 'secondary':
            pack['description'] = 'Choose 1 of 5 Gold player items and 1 of 5 Diamond player items.'
            pack['skip_missing_rounds'] = True
            pack['rounds'] = [
                {'picks': 1, 'options': options} for rarity in ('Gold', 'Diamond')
                if (options := [row['item_id'] for row in editions if row['rarity'] == rarity])
            ]
        if season == 1 and role == 'boss':
            pack['name'] = f'Charisma {region} Choice Pack'
        if season == 2 and role == 'boss':
            pack['name'] = f'Incognito {region} Choice Pack'
    return pack


def affinity_unlock_choice(season, product_id, rounds):
    labels = [kind.replace('_', ' ').title() for kind in rounds]
    if len(labels) == 1:
        description = f'Choose 1 {labels[0]}.'
    else:
        description = 'Choose ' + ', '.join(f'1 {label}' for label in labels[:-1]) + f', and 1 {labels[-1]}.'
    suffix = {1: 'TA_DIAMOND', 2: 'TA_DIAMOND3'}.get(season, 'DIAMOND')
    return dict(id=product_id, name='Unlockables Choice Pack', description=description, cost=0,
                texture=f'CPACK_UNLOCKABLES_{suffix}', source='update' if season == 2 else 'base',
                partial_pool=True, exact_pool=True,
                rounds=[], inventory_rounds=rounds)


def affinity_moment_goal_text(goals):
    return ' and '.join('allow no runs' if stat == 'RA' and count == 0 else
                        f'allow no more than {count} runs' if stat == 'RA' else
                        f'record {count} {AFFINITY_STAT_NAMES[stat]}' for stat, count in goals.items())


AFFINITY_EXCHANGE_BASE = 740000
AFFINITY_EXCHANGE_ROMANS = ('I', 'II', 'III', 'IV', 'V', 'VI', 'VII')


def validate_affinity_exchanges(data, invalid):
    rows = data.get('team_affinity') if content_record(data, {'team_affinity'}) else None
    if (not isinstance(rows, list) or len(rows) != len(AFFINITY_EXCHANGE_ROMANS)
            or any(not content_record(row, {'target', 'ta'})
                   or not all(content_positive(value) for value in row.values()) for row in rows)
            or sorted({row['target'] for row in rows}) != [row['target'] for row in rows]):
        raise invalid('exchanges.json needs seven increasing Team Affinity targets with positive TA rewards')
    return rows


def affinity_exchange_tasks(season, division, tiers):
    track_index = (AFFINITY_SEASON - season) * len(AFFINITY_DIVISIONS) + division
    first_id = AFFINITY_EXCHANGE_BASE + track_index * len(AFFINITY_EXCHANGE_ROMANS)
    clubs = list(affinity_division_clubs(division))
    if division == 0:
        clubs = [2, 1, 0, 3, 4]  # Retail AL East text order.
    names = [MLB_TEAMS[club][2] for club in clubs]
    description = f'Exchange Players from the {", ".join(names[:-1])}, and {names[-1]}'
    return [AffinityTask(first_id + index, 'exchange',
                         f'{AFFINITY_DIVISIONS[division]} Players {AFFINITY_EXCHANGE_ROMANS[index]}',
                         description, row['target'], row['ta'])
            for index, row in enumerate(tiers)]


def affinity_task_groups(season, division, series, team_pxp, pools, voucher_ta, *, revised, exchange_tiers=()):
    region = AFFINITY_DIVISIONS[division]
    moments, captains, secondary, bosses = [], [], [], []
    clubs = [
        AffinityTask(610000 + club, 'PXP', f'REPEATABLE: {team_pxp:,} PXP with {MLB_TEAMS[club][2]}',
                     f'Tally {team_pxp:,} Parallel XP (PXP) with {MLB_TEAMS[club][2]} player items.',
                     team_pxp, 5000, club=club)
        for club in affinity_division_clubs(division)
    ]
    for entry in pools['boss']:
        moment = entry['moment']
        goal_text = affinity_moment_goal_text(moment['goals'])
        description = moment.get('description') or f'In one game with {moment["player"]}, {goal_text}.'
        if 'adaptation' in moment:
            description += ' ' + moment['adaptation']
        moments.append(AffinityTask(620000 + entry['item_id'], 'moment', moment['title'],
                                    description, 1, 1000 if season == 1 else 1500,
                                    items=(entry['item_id'],), club=moment.get('team_id'),
                                    player=_shot_part(moment['player']), goals=tuple(moment['goals'].items())))
    for entry in pools['captain']:
        stat, target = entry['stat'], entry['target']
        captains.append(AffinityTask(entry['item_id'], stat, f'{stat} with Captain {entry["name"]}',
                                     f'Tally {target} {AFFINITY_STAT_NAMES[stat]} with Captain {entry["name"]}.',
                                     target, 3500, items=(entry['item_id'],)))
    for role, tasks in (('secondary', secondary), ('boss', bosses)):
        if revised and season == 2 and role == 'boss':
            continue
        for entry in pools[role]:
            label, target = f'{entry["series"]} {entry["name"]}', entry['target']
            tasks.append(AffinityTask(entry['item_id'], 'PXP', f'{target} PXP with {label}',
                                      f'Tally {target} Parallel XP (PXP) with {label}.',
                                      target, 3500, items=(entry['item_id'],)))
    boss_title = f'{region} Incognito Bosses' if revised and season == 2 else f'{region} Bosses'
    bosses.insert(0, AffinityTask(630000 + division, 'PXP', f'REPEATABLE: PXP with {boss_title}',
                                  f'Tally 1,000 Parallel XP (PXP) with {boss_title}.',
                                  1000, 5000, items=tuple(entry['item_id'] for entry in pools['boss'])))
    voucher_name = 'Team Affinity Voucher' if revised and season == 5 else 'Mini Seasons Voucher'
    voucher = AffinityTask(640000 + division, 'voucher', f'REPEATABLE: Exchange 1 {voucher_name}',
                           'Finish a Mini Seasons game to redeem a voucher in every division program.',
                           1, voucher_ta)
    vouchers = [voucher]
    if revised:
        vouchers.append(AffinityTask(640010 + division, 'voucher_total', f'REPEATABLE: Exchange 5 {voucher_name}s',
                                     'Five automatic voucher redemptions award 20,000 TA in total.',
                                     5, 5 * voucher_ta))
    groups = {f'{region} Moments': moments, 'Team Build PXP Missions': clubs, 'Captain Stat Missions': captains,
              f'{series} PXP Missions': secondary, 'Incognito PXP Missions' if season == 2 else 'Boss PXP Missions': bosses,
              'Voucher Exchange' if revised and season == 5 else 'Mini Seasons Voucher Exchange': vouchers}
    if exchange_tiers:
        groups['Exchanges'] = affinity_exchange_tasks(season, division, exchange_tiers)
    return groups


def valid_affinity_unlockables(rounds):
    return (isinstance(rounds, dict) and bool(rounds) and rounds.keys() <= AFFINITY_COSMETICS.keys()
            and all(isinstance(items, list) and len(items) <= 5
                    and all(isinstance(uuid, str) and re.fullmatch(r'[0-9a-f]{32}', uuid) for uuid in items)
                    and len(set(items)) == len(items) for items in rounds.values()))


def affinity_claim_revision(version):
    return 26 if version >= 21 else 21 if version >= 17 else 0


def validate_affinity_tiers(tiers, label, invalid, *, revised):
    minimum = 30 if revised else 31
    limit = 34 if revised >= 26 else 33 if revised else 31
    quantity_rewards = ('division', 'show', 'ballin') + (('unlock',) if revised >= 26 else ())
    if not isinstance(tiers, list) or not minimum <= len(tiers) <= limit:
        raise invalid(f'{label} needs between {minimum} and {limit} reward stops')
    previous = 0
    for tier in tiers:
        fields = {'ta', 'reward', 'stubs', 'xp'}
        rewards = (*AFFINITY_PACK_REWARDS, *AFFINITY_ROLES, 'division', 'stubs')
        if revised:
            fields |= {'quantity', 'featured', 'cosmetic', 'uuid'}
            rewards += ('item',)
        if (not isinstance(tier, dict) or not {'ta', 'reward'} <= tier.keys() or tier.keys() - fields
                or not content_positive(tier['ta']) or tier['ta'] <= previous
                or tier['reward'] not in rewards
                or any(not content_positive(tier[key]) for key in tier.keys() & {'stubs', 'xp'})
                or (tier['reward'] == 'stubs' and 'stubs' not in tier)
                or ('quantity' in tier and (tier['reward'] not in quantity_rewards
                    or type(tier['quantity']) is not int or not 1 <= tier['quantity'] <= 5))
                or ('featured' in tier and tier['featured'] is not True)):
            raise invalid(f'{label} has an invalid or unordered reward stop')
        item_fields = {'cosmetic', 'uuid'} & tier.keys()
        if tier['reward'] == 'item':
            if (item_fields != {'cosmetic', 'uuid'} or not isinstance(tier['cosmetic'], str)
                    or tier['cosmetic'] not in AFFINITY_COSMETICS or not isinstance(tier['uuid'], str)
                    or not re.fullmatch(r'[0-9a-f]{32}', tier['uuid'])):
                raise invalid(f'{label} has an invalid cosmetic reward')
        elif item_fields:
            raise invalid(f'{label} has cosmetic data outside an item reward')
        previous = tier['ta']
    starts = (2500, 5000) if revised else (5000,)
    if tiers[0]['ta'] not in starts or previous != AFFINITY_LAP_TA:
        raise invalid(f'{label} has an invalid reward-track range')


def validate_affinity_content(seasons, invalid, *, revised=0, exchange_tiers=()):
    if not isinstance(seasons, list) or len(seasons) != AFFINITY_SEASON:
        raise invalid('team_affinity.json needs five seasons')
    tracks, products = {}, []
    for raw in seasons:
        if not content_record(raw, {'season', 'series', 'team_pxp', 'voucher_ta', 'tiers', 'divisions'}):
            raise invalid('team_affinity.json has an invalid season record')
        season, series, team_pxp, voucher_ta, tiers, divisions = (
            raw[key] for key in ('season', 'series', 'team_pxp', 'voucher_ta', 'tiers', 'divisions'))
        if (not content_positive(season) or season > AFFINITY_SEASON or not content_text(series)
                or not content_positive(team_pxp) or not content_positive(voucher_ta)):
            raise invalid('team_affinity.json has invalid season settings')
        validate_affinity_tiers(tiers, f'Team Affinity Season {season}', invalid, revised=revised)
        if not isinstance(divisions, list) or len(divisions) != len(AFFINITY_DIVISIONS):
            raise invalid(f'Team Affinity Season {season} needs six division programs')
        for division, pools in enumerate(divisions):
            label = f'Team Affinity Season {season} {AFFINITY_DIVISIONS[division]}'
            index = (AFFINITY_SEASON - season) * len(AFFINITY_DIVISIONS) + division
            track_id = AFFINITY_PROGRAM_BASE + index
            fields = set(AFFINITY_ROLES)
            if revised and isinstance(pools, dict):
                fields |= {'unlockables'} | (pools.keys() & ({'tiers', 'city_connect'} if revised >= 26 else {'tiers'}))
            if track_id in tracks or not content_record(pools, fields):
                raise invalid(f'{label} has an invalid or duplicate division record')
            division_tiers = pools.get('tiers', tiers)
            if 'tiers' in pools:
                validate_affinity_tiers(division_tiers, label, invalid, revised=revised)
            choices, seen = {}, set()
            for offset, role in enumerate(AFFINITY_ROLES):
                entries = pools[role]
                if not isinstance(entries, list) or not 1 <= len(entries) <= (10 if season == 1 and role == 'secondary' else 5):
                    raise invalid(f'{label} has an invalid {role} pool size')
                for entry in entries:
                    fields = {'item_id', 'name', 'series', 'target'}
                    fields |= {'moment'} if role == 'boss' else {'stat'} if role == 'captain' else set()
                    split_pool = revised and season == 1 and role == 'secondary'
                    if split_pool:
                        fields.add('rarity')
                    if (not content_record(entry, fields) or not content_positive(entry['item_id'])
                            or entry['item_id'] in seen or not content_text(entry['name'])
                            or not content_text(entry['series']) or not content_positive(entry['target'])):
                        raise invalid(f'{label} has an invalid or duplicate {role} edition')
                    if split_pool and entry['rarity'] not in ('Gold', 'Diamond'):
                        raise invalid(f'{label} has an invalid Henchmen rarity')
                    if role == 'captain' and entry['stat'] not in AFFINITY_STAT_NAMES:
                        raise invalid(f'{label} captain mission has an unknown stat')
                    if role == 'boss':
                        moment = entry['moment']
                        if (not isinstance(moment, dict) or not {'title', 'player', 'goals'} <= moment.keys()
                                or moment.keys() - {'title', 'player', 'goals', 'description', 'adaptation', 'team_id'}
                                or not all(content_text(moment[key]) for key in moment.keys() - {'goals', 'team_id'})
                                or ('team_id' in moment and (type(moment['team_id']) is not int
                                    or moment['team_id'] not in affinity_division_clubs(division)))
                                or not isinstance(moment['goals'], dict) or not moment['goals']
                                or set(moment['goals']) == {'RA'}
                                or any(stat not in AFFINITY_STAT_FIELDS or type(amount) is not int
                                       or not (0 if stat == 'RA' else 1) <= amount <= 999
                                       for stat, amount in moment['goals'].items())):
                            raise invalid(f'{label} has an invalid Moment')
                    seen.add(entry['item_id'])
                base = AFFINITY_R21_CHOICE_BASE if revised else AFFINITY_CHOICE_BASE
                product_id = base + index * len(AFFINITY_ROLES) + offset
                products.append(affinity_choice_definition(season, division, series, role, product_id, entries,
                                                           revised=revised))
                choices[role] = product_id
            if revised:
                rounds = pools['unlockables']
                if not valid_affinity_unlockables(rounds) or tuple(rounds) != AFFINITY_COSMETIC_ROUNDS[season]:
                    raise invalid(f'{label} has invalid Unlockables choices')
                choices['unlock'] = AFFINITY_UNLOCK_CHOICE_BASE + index
                products.append(affinity_unlock_choice(season, choices['unlock'], rounds))
                city_stops = revised >= 26 and any(tier['reward'] == 'unlock' and 'stubs' not in tier
                                                   for tier in division_tiers)
                if city_stops or 'city_connect' in pools:
                    rounds = pools.get('city_connect')
                    if (not city_stops or not valid_affinity_unlockables(rounds)
                            or tuple(rounds) != AFFINITY_CITY_CONNECT_ROUNDS):
                        raise invalid(f'{label} needs City Connect choices for its Unlockables stops without Stubs')
                    choices['city_connect'] = AFFINITY_CITY_CONNECT_CHOICE_BASE + index
                    products.append(affinity_unlock_choice(season, choices['city_connect'], rounds))
            groups = affinity_task_groups(season, division, series, team_pxp, pools, voucher_ta,
                                          revised=revised, exchange_tiers=exchange_tiers)
            tracks[track_id] = AffinityTrack(track_id, season, division, tuple(division_tiers), choices,
                                             groups, voucher_ta, revised)
    return dict(sorted(tracks.items())), products


@lru_cache(maxsize=1)
def affinity_r20_content():
    return load_title_content(AFFINITY_R20_DIR)


@lru_cache(maxsize=1)
def affinity_claim21_tiers():
    # Only the schedules are needed, so read the r25 track file without activating r25.
    seasons = json.loads((AFFINITY_R25_DIR / 'team_affinity.json').read_text(encoding='utf-8'))
    schedules = {}
    for season in seasons:
        for division, pools in enumerate(season['divisions']):
            index = (AFFINITY_SEASON - season['season']) * len(AFFINITY_DIVISIONS) + division
            schedules[AFFINITY_PROGRAM_BASE + index] = tuple(pools.get('tiers', season['tiers']))
    return schedules


def affinity_with_showdowns(tracks, showdowns):
    for raid in showdowns.values():
        credit = raid.get('affinity_credit')
        if not credit:
            continue
        task = AffinityTask(raid['id'], 'showdown', raid['name'],
                            'Defeat the Final Showdown boss to earn Team Affinity.', 1, credit['points'])
        for track_id in credit['program_ids']:
            track = tracks[track_id]
            tracks[track_id] = track._replace(groups=track.groups | {raid['name']: [task]})
    return tracks


def migrate_seasonal_affinity(state, tracks):
    affinity = state.get('team_affinity', {})
    legacy_fields = {'points', 'task_credits', 'claims', 'division_claims', 'bonus_cycles'}
    revised = tracks[AFFINITY_PROGRAM_BASE].revised
    if 'tracks' in affinity:
        saved_revision = affinity.get('track_claim_revision')
        if not revised or saved_revision is not None and saved_revision >= revised:
            return False
        # Paid counts follow the schedule they were settled against: the r20
        # tracks before claim revision 21, the r21-r25 tracks before 26.
        old_schedules = (affinity_claim21_tiers() if saved_revision == 21 else
                         {track_id: track.tiers for track_id, track in affinity_r20_content().team_affinity.items()})
        for track in tracks.values():
            saved = affinity['tracks'].get(str(track.id))
            if saved is None:
                continue
            old_tiers = old_schedules[track.id]
            old_paid = mission_count(saved, 'paid')
            laps, levels = divmod(old_paid, len(old_tiers))
            old_thresholds = {row['ta'] for row in old_tiers}
            through = old_tiers[levels - 1]['ta'] if levels else 0
            # The old prefix is inclusive at each paid threshold. Only new thresholds
            # inside that prefix need a backfill. The ordinary settlement pays beyond it.
            gaps = [row for row in track.tiers if row['ta'] not in old_thresholds]
            if gaps:
                affinity_pay_tiers(state, track, gaps * laps + [row for row in gaps if row['ta'] <= through])
            saved['paid'] = laps * len(track.tiers) + sum(row['ta'] <= through for row in track.tiers)
            seasonal_affinity_grant(state, track, saved)
        affinity['track_claim_revision'] = revised
        return True
    if not legacy_fields.intersection(affinity):
        return False
    rows = affinity.setdefault('tracks', {})
    if revised:
        affinity['track_claim_revision'] = revised
    for division in range(len(AFFINITY_DIVISIONS)):
        track = tracks[AFFINITY_PROGRAM_BASE + division]
        points = affinity_division_points(state, division)
        affinity_grant_tiers(state, division, points, replace_legacy_pack=False)
        units = {}
        for task in track.groups['Team Build PXP Missions']:
            remaining = affinity_task_credits(state, task.club) % AFFINITY_TASK_CREDITS
            if remaining:
                units[str(task.id)] = remaining * task.target * 3 // AFFINITY_TASK_CREDITS
        if points or units:
            rows[str(track.id)] = dict(points=points, lap_offset=max(0, points - AFFINITY_LAP_TA),
                                       paid=sum(tier['ta'] <= points for tier in track.tiers), units=units)
    return True


def seasonal_affinity_saved(state, track):
    return state.get('team_affinity', {}).get('tracks', {}).get(str(track.id), {})


def seasonal_affinity_position(state, track):
    saved = seasonal_affinity_saved(state, track)
    total = mission_count(saved, 'points')
    effective = max(0, total - mission_count(saved, 'lap_offset'))
    if track.season == AFFINITY_SEASON and 'tracks' not in state.get('team_affinity', {}):
        total = affinity_division_points(state, track.division)
        effective = min(total, AFFINITY_LAP_TA)
    # At a lap boundary keep the last reward visible as complete until the next credit.
    lap, into = divmod(max(0, effective - 1), AFFINITY_LAP_TA)
    return total, into + 1 if effective else 0, lap


def seasonal_affinity_fields(state, track):
    total, points, lap = seasonal_affinity_position(state, track)
    reached = sum(tier['ta'] <= points for tier in track.tiers)
    next_level = min(len(track.tiers), reached + 1)
    division = AFFINITY_DIVISIONS[track.division]
    preferred = affinity_art_name(track.division, track.season)
    texture = preferred if preferred in affinity_tile_art(UPDATE_DIR)['names'] else affinity_art_name(track.division, 1)
    fields = program_fields({})
    fields.update(id=track.id, name=affinity_title(track.division, track.season), name_short=division.upper(),
                  subtitle=f'SEASON {track.season}', program_group_id=10002, texture_name=texture,
                  description=f'Earn Team Affinity with {division} players. Reward track lap {lap + 1}.',
                  tickets_earned=points, xp_earned=total, total_program_tickets=AFFINITY_LAP_TA,
                  max_tickets=AFFINITY_LAP_TA, max_program_tickets=AFFINITY_LAP_TA,
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=track.tiers[next_level - 1]['ta'] - points,
                  percent_complete=points * 100 // AFFINITY_LAP_TA,
                  is_complete=int(points == AFFINITY_LAP_TA), ui_type=2,
                  max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False', just_completed_program='False',
                  xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached)
    return fields


def affinity_available_choices(track, reward_roles):
    products = choice_pack_products()
    definitions = {role: products[track.choices[role]] for role in reward_roles if role in track.choices}
    pools = {role: choice_pack_options(pack) for role, pack in definitions.items()
             if role not in AFFINITY_INVENTORY_ROLES}
    ids = set().union(*pools.values())
    available = choice_card_catalogue(ids) if ids else {}
    offers = {role: sum(not available.keys().isdisjoint(row['options'])
                        for row in definitions[role]['rounds']) for role in pools}
    for role in AFFINITY_INVENTORY_ROLES:
        if role in definitions:
            rounds, _ = affinity_inventory_offer(definitions[role])
            offers[role] = len(rounds)
    return offers


def affinity_tier_role(track, tier):
    if tier['reward'] == 'unlock' and 'stubs' not in tier and 'city_connect' in track.choices:
        return 'city_connect'
    return tier['reward']


def affinity_inventory_face(item, **fields):
    face = equip_face(item['inventory_kind'], item, no_sell=1, **fields)
    if face is not None:
        texture = face.get('texture_name') or face.get('texture_name_lg') or face.get('texture_name_sm')
        face.attrib.update(texture_name=texture, item_label_aaadeb49z9__=face.get('name'))
    return face


def affinity_inventory_items(cosmetics, uuids):
    kind, values = AFFINITY_COSMETICS[cosmetics]
    field = 'slot' if kind == 'Equipment' else 'sub_category_id'
    return {item['uuid']: row for item in inventory_data()['catalogue'].get(kind, ())
            if item['uuid'] in uuids and item.get(field) in values
            if affinity_inventory_face(row := dict(item, inventory_kind=kind)) is not None}


def affinity_inventory_offer(pack):
    rounds, catalogue = [], {}
    for kind, options in pack['inventory_rounds'].items():
        items = affinity_inventory_items(kind, set(options))
        rows = [items[uuid] for uuid in options if uuid in items]
        if rows:
            rounds.append({'picks': 1, 'options': [row['item_id'] for row in rows]})
            catalogue.update((row['item_id'], row) for row in rows)
    return rounds, catalogue


def affinity_season_reward(track, tier, choices):
    reward = tier['reward']
    stubs = tier.get('stubs', 0)
    pack_id = AFFINITY_PACK_REWARDS.get(reward, 0)
    quantity = 5 if reward == 'box' else tier.get('quantity', 1)
    item, substitute = None, False
    if reward == 'division':
        pack_id = 510010 + track.division
    elif reward in AFFINITY_ROLES:
        if choices.get(reward):
            pack_id = track.choices[reward]
        else:
            pack_id = 510010 + track.division
    elif reward == 'unlock' and choices.get(role := affinity_tier_role(track, tier)):
        pack_id = track.choices[role]
        expected = AFFINITY_CITY_CONNECT_ROUNDS if role == 'city_connect' else AFFINITY_COSMETIC_ROUNDS[track.season]
        substitute = choices[role] < len(expected)
    elif reward == 'item':
        uuid = tier['uuid']
        item = affinity_inventory_items(tier['cosmetic'], {uuid}).get(uuid)
        if item is None:
            pack_id = AFFINITY_PACK_REWARDS['unlock']
    return pack_id, quantity, stubs, tier.get('xp', 0), item, substitute


def seasonal_affinity_goals(program, track, saved):
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    units = saved.get('units', {})
    for index, (name, rows) in enumerate(track.groups.items(), 1):
        if name == 'Exchanges':
            tier, progress, _ = affinity_exchange_position(mission_count(saved, 'exchange_points'), rows)
            group = mini_node(stage, 'goals', id=index, name=name, type=2, type_tab=0, is_group=1,
                              is_complete=0, tickets=0, mode_name='Exchanges',
                              description=f'Exchange players from the {AFFINITY_DIVISIONS[track.division]} to earn '
                                          f'TA in the {AFFINITY_DIVISIONS[track.division]} Season {track.season} Program.')
            for number, task in enumerate(rows):
                current = task.target if number < tier else progress if number == tier else 0
                program_exchange_goal(group, task.id, task.name, task.description, task.target, current, task.ta)
            continue
        modes = ('Showdown' if rows[0].kind == 'showdown' else
                 'Mini Seasons' if rows[0].kind == 'voucher' else 'Play vs. CPU and Mini Seasons')
        group = mini_node(stage, 'goals', id=index, name=name, description='Earn repeatable Team Affinity.',
                          type=2, type_tab=0, is_group=1, is_complete=0, tickets=0, mode_name=modes)
        for task in rows:
            progress = mission_count(units, str(task.id))
            if task.kind == 'PXP':
                progress //= 3
            showdown = task.kind == 'showdown'
            label = 'GAME' if showdown or task.kind in ('moment', 'voucher', 'voucher_total') else task.kind
            goal = mini_node(group, 'goal', id=task.id, type=2, type_tab=0, mode_name=modes,
                             name=task.name, description=task.description, is_complete=int(showdown and progress > 0),
                             tickets=task.ta,
                             progress_current=progress, progress_max=task.target, mission_criteria_id=0,
                             preview_count=0, stat=label)
            ET.SubElement(goal, 'items')


def seasonal_affinity_view(track):
    state = load_state()
    if migrate_seasonal_affinity(state, active_title_content().team_affinity):
        save_state(state)
    saved = seasonal_affinity_saved(state, track)
    fields = seasonal_affinity_fields(state, track)
    _, points, lap = seasonal_affinity_position(state, track)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    seasonal_affinity_goals(program, track, saved)
    rewards = ET.SubElement(program, 'rewards')
    choices = affinity_available_choices(track, track.choices)
    for level, tier in enumerate(track.tiers, 1):
        pack_id, quantity, stubs, xp, inventory, substitute = affinity_season_reward(track, tier, choices)
        paid = lap * len(track.tiers) + level <= mission_count(saved, 'paid')
        face = affinity_inventory_face(inventory) if inventory else None
        path = PathTier(level, tier['ta'], stubs, pack_id, xp=xp, inventory_item=face)
        row = program_tier_row(rewards, path, points, paid)
        row.set('is_featured', str(int(tier.get('featured', False))))
        if (pack_id or face is not None) and (stubs or xp):
            row.set('display_index', '3')
        if pack_id:
            item = row.find('item')
            item.set('quantity', str(quantity))
            if substitute:
                item.set('description', reward_choice_description(choice_pack_products()[pack_id]))
            if tier['reward'] == 'box':
                name = 'The Show 5 Pack Box'
                row.set('name', name)
                item.attrib.update(name=name, texture_name='BOX05_THESHOW',
                                   description='Contains 5 The Show Packs.', item_label_aaadeb49z9__=name)
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def seasonal_affinity_list(tracks):
    state = load_state()
    if migrate_seasonal_affinity(state, active_title_content().team_affinity):
        save_state(state)
    return affinity_list_reply([(seasonal_affinity_fields(state, track), track.choices['boss'])
                                for track in tracks])


def affinity_stat(line, stat):
    side, fields = AFFINITY_STAT_FIELDS[stat]
    stats = line.get(side, {})
    if any(field not in stats for field in fields):
        return None
    if stat == 'TB':
        hits, doubles, triples, home_runs = (stats[field] for field in fields)
        return hits + doubles + 2 * triples + 3 * home_runs
    return sum(stats[field] for field in fields)


def affinity_task_units(task, appearances, voucher):
    if task.kind in ('exchange', 'showdown'):
        return 0
    if task.kind in ('voucher', 'voucher_total'):
        return int(voucher)
    if task.kind == 'PXP':
        return sum(pxp for item, card, _, pxp in appearances
                   if (task.club is not None and card.get('team_id') == task.club) or item in task.items)
    if task.kind != 'moment':
        return sum(affinity_stat(line, task.kind) or 0 for item, _, line, _ in appearances if item in task.items)
    if task.club is not None:
        lines = [line for _, card, line, _ in appearances if card.get('team_id') == task.club]
        return int(bool(lines) and all(sum(affinity_stat(line, stat) or 0 for line in lines) >= amount
                                        for stat, amount in task.goals))
    for item, card, line, _ in appearances:
        if item not in task.items and _shot_part(card.get('name', '')) != task.player:
            continue
        measured = [(stat, affinity_stat(line, stat), amount) for stat, amount in task.goals]
        if all(value is not None and (value <= amount if stat == 'RA' else value >= amount)
               for stat, value, amount in measured):
            return 1
    return 0


def affinity_pay_tiers(state, track, tiers, *, rewards=None):
    choices = affinity_available_choices(track, {affinity_tier_role(track, tier) for tier in tiers})
    source = affinity_title(track.division, track.season)
    for tier in tiers:
        pack_id, quantity, stubs, xp, item, substitute = affinity_season_reward(track, tier, choices)
        if pack_id:
            shop = state.setdefault('pack_shop', {})
            for _ in range(quantity):
                grant_owned_pack(shop, pack_id)
            record_game_reward(rewards, source, pack=pack_id, quantity=quantity)
            if substitute:
                grant_owned_pack(shop, AFFINITY_PACK_REWARDS['unlock'])
                record_game_reward(rewards, source, pack=AFFINITY_PACK_REWARDS['unlock'])
        role = tier['reward']
        if role in AFFINITY_ROLES and not choices.get(role):    # the division pack was paid instead
            owed_rewards(state).append({'affinity': track.id, 'role': role})
        if item:
            grant_affinity_inventory(state, item, 1)
        if stubs or xp:
            profile = state.setdefault('profile', {})
            if stubs:
                profile['stubs'] = profile.get('stubs', 0) + stubs
            if xp:
                queue_profile_xp(profile, min(xp, max(0, 0xffffffff - profile.get('xp', 0))))


def grant_affinity_inventory(state, item, count):
    shop = state.setdefault('pack_shop', {})
    gains = shop.setdefault('gained_items', {}).setdefault(item['inventory_kind'], {})
    uuid = item['uuid']
    gains[uuid] = gains.get(uuid, 0) + count


def seasonal_affinity_grant(state, track, saved, *, rewards=None):
    effective = max(0, mission_count(saved, 'points') - mission_count(saved, 'lap_offset'))
    laps, points = divmod(effective, AFFINITY_LAP_TA)
    settled = mission_count(saved, 'paid')
    count = len(track.tiers)
    reached = laps * count + sum(tier['ta'] <= points for tier in track.tiers)
    if settled >= reached:
        return
    affinity_pay_tiers(state, track, [track.tiers[index % count] for index in range(settled, reached)], rewards=rewards)
    saved['paid'] = reached


def seasonal_affinity_appearances(state, record, awards, *, card_ids=None):
    """The player's cards in this game, with their stat lines and Parallel XP."""
    sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
    stats = (record.get('stats') or {}).get(sides[0]) if len(sides) == 1 else None
    appearances = []
    if stats:
        pxp_by_card = {uuid: thirds for uuid, _, thirds, _ in awards}
        # Count a save only when the decoder accepted the side's saves and the side won,
        # as the stat missions do.
        totals = record.get('totals') or {}
        runs = {side: (totals.get(side) or {}).get('runs') for side in SUMMARY_SIDES}
        other = next(side for side in SUMMARY_SIDES if side != sides[0])
        saves_valid = ('saves' in stats.get('team', {}) and record.get('outcome') == 'FINISHED'
                       and None not in runs.values() and runs[sides[0]] > runs[other])
        for item, card in match_stat_cards(state, record, card_ids).items():
            if card and item in stats['cards']:
                line = stats['cards'][item]
                if not saves_valid and 'saves' in line.get('pitching', {}):
                    line = dict(line, pitching={k: v for k, v in line['pitching'].items() if k != 'saves'})
                appearances.append((item, card, line, pxp_by_card.get(card.get('uuid'), 0)))
    return appearances


def seasonal_affinity_record_game(state, receipt, record, awards, *, card_ids=None, rewards=None):
    seasonal_affinity_settle(state, receipt, record,
                             seasonal_affinity_appearances(state, record, awards, card_ids=card_ids), rewards=rewards)


def seasonal_affinity_settle(state, receipt, record, appearances, *, rewards=None):
    tracks = active_title_content().team_affinity
    affinity = state.setdefault('team_affinity', {})
    receipts = affinity.setdefault('game_receipts', {})
    if receipt in receipts:
        return
    migrate_seasonal_affinity(state, tracks)
    receipts[receipt] = affinity_card_clubs(card for _, card, _, _ in appearances
                                           if type(card.get('team_id')) is int)
    voucher = record['sub_mode'] == 6
    if not appearances and not voucher:
        return
    rows = affinity.setdefault('tracks', {})
    if tracks[AFFINITY_PROGRAM_BASE].revised:
        affinity['track_claim_revision'] = tracks[AFFINITY_PROGRAM_BASE].revised
    for track in tracks.values():
        saved = rows.get(str(track.id), {})
        points = 0
        for tasks in track.groups.values():
            for task in tasks:
                earned = affinity_task_units(task, appearances, voucher)
                if not earned:
                    continue
                key = str(task.id)
                units = saved.setdefault('units', {})
                target = task.target * (3 if task.kind == 'PXP' else 1)
                cycles, remaining = divmod(mission_count(units, key) + earned, target)
                if remaining:
                    units[key] = remaining
                else:
                    units.pop(key, None)
                if task.kind != 'voucher_total':
                    points += cycles * task.ta
        if saved or points:
            saved['points'] = mission_count(saved, 'points') + points
            rows[str(track.id)] = saved
            seasonal_affinity_grant(state, track, saved, rewards=rewards)


def cpu_upload_win(state, record):
    """Return the local result of a decisive, finished Play vs. CPU report."""
    if (not record['uuid'] or len(record['uuid']) > 128
            or record['scheduled'] <= 0 or record['outcome'] != 'FINISHED'):
        return None
    try:
        teams = summary_teams(record, summary_local_team(state))
    except ValueError:
        return None
    local, = (side for side, team in teams.items() if team['owner_id'] == ACCOUNT_ID)
    away, home = (record['totals'][side]['runs'] for side in ('away', 'home'))
    if away == home:
        return None
    return (away > home) == (local == 'away')


def match_stat_cards(state, record, card_ids=None):
    """Resolve only unambiguous items in this side's match squad."""
    if card_ids is None:
        ids = [record['ids'][side] for side in SUMMARY_SIDES]
        setup = _affinity_lineup
        card_ids = setup[2] if setup and len(setup) == 3 and setup[0] == ids else squad_ids(active_saved_squad(state) or {})
    if not card_ids:
        return {}
    selected, cards = set(card_ids), {}
    try:
        for card in all_cards():
            item = card['item_id']
            if item in selected:
                # A second catalogue entry for the same item makes the join ambiguous.
                cards[item] = None if item in cards else card
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return {}
    return cards


def mission_card_matches(card, filters):
    if 'item_ids' in filters and card['item_id'] not in filters['item_ids']:
        return False
    if 'series' in filters:
        series = 'Live Series' if card.get('series') == 'Live' else card.get('series')
        wanted = filters['series']
        if series not in (wanted if isinstance(wanted, list) else (wanted,)):
            return False
    if 'club' in filters:
        club = card.get('team_id')
        wanted = filters['club']
        if (type(club) is not int or not 0 <= club < len(MLB_TEAMS)
                or MLB_TEAMS[club][0] not in (wanted if isinstance(wanted, list) else (wanted,))):
            return False
    if 'bat_hand' in filters and card.get('bat_hand') != filters['bat_hand']:
        return False
    if 'min_height' in filters or 'max_height' in filters:
        height = re.fullmatch(r"""(\d+)'\s*(\d+)"?""", str(card.get('height', '')).strip())
        if not height:
            return False
        inches = int(height[1]) * 12 + int(height[2])
        if not filters.get('min_height', 0) <= inches <= filters.get('max_height', 120):
            return False
    if 'power_below' in filters:
        if any(type(card.get(key)) is not int or not 0 <= card[key] < filters['power_below']
               for key in ('power_left', 'power_right')):
            return False
    if 'birthplace' in filters:
        birth = filters['birthplace']
        if region := card.get('born'):
            return region in birth['regions']
        if not card.get('name'):
            return False
        record = roster_record(card)
        if not record:
            return False
        block = base64.b64decode(record['record'])
        # The roster location index is serialized in the player's packed bio.
        code = (int.from_bytes(block[172:176], 'little') >> 14) & 127
        return code in birth['codes']
    return True


def stat_mission_units(mission, stats, margin, cards):
    evaluator = mission['evaluator']
    if evaluator == 'shutout':
        return int(margin is not None and margin > 0 and stats['team'].get('runs_allowed') == 0)
    if evaluator == 'win_margin':
        return int(margin is not None and margin >= mission['min_margin'])
    fields = STAT_MISSIONS[evaluator][1:]
    if any(field not in stats['team'] for field in fields):
        return 0
    filters = mission.get('card_filter')
    if not filters:
        return sum(stats['team'][field] for field in fields)
    total = 0
    for item, line in stats['cards'].items():
        units = sum(line['batting'].get(field, 0) + line['pitching'].get(field, 0) for field in fields)
        if not units:
            continue
        card = cards.get(item)
        if card and mission_card_matches(card, filters):
            total += units
    return total


def mission_game_credits(state, record, won, *, card_ids=None):
    """Measure an accepted result without changing state or paying anything."""
    if (record['game_type'] != 'ARENA' or record['outcome'] != 'FINISHED'
            or record['sub_mode'] not in MISSION_MODES):
        return {}
    sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
    if len(sides) != 1:
        return {}
    local = sides[0]
    other = 'away' if local == 'home' else 'home'
    sides_stats = record.get('stats') or {}
    stats = sides_stats.get(local)
    scores = [sides_stats.get(side, {}).get('team', {}).get('runs') for side in (local, other)]
    margin = scores[0] - scores[1] if None not in scores else None
    missions = [mission for mission in active_title_content().missions.values()
                if record['sub_mode'] in mission.get('modes', (3,))]
    cards = (match_stat_cards(state, record, card_ids)
             if stats is not None and any(mission.get('card_filter') for mission in missions) else {})
    credits = {}
    for mission in missions:
        evaluator = mission['evaluator']
        if record['sub_mode'] == DD_CASUAL_SUBMODE and evaluator in (
                'cpu_game_finished', 'cpu_game_won', 'mini_season_voucher'):
            continue
        if evaluator == 'cpu_game_finished':
            amount = 1
        elif evaluator == 'mini_season_voucher':
            # This path runs after Mini Seasons validates the fixture and deduplicates its receipt.
            amount = 1
        elif evaluator == 'cpu_game_won':
            amount = int(won)
        elif evaluator == 'parallel_xp' or evaluator == 'saves' and not won:
            continue
        else:
            amount = stat_mission_units(mission, stats, margin, cards) if stats is not None else 0
        if amount and (not mission.get('single_game') or amount >= mission['target']):
            credits[str(mission['id'])] = amount
    return credits


def pxp_mission_credits(mode, earned):
    if not earned:
        return {}
    missions = [mission for mission in active_title_content().missions.values()
                if mission['evaluator'] == 'parallel_xp' and mode in mission['modes']]
    cards = ({card['uuid']: card for card in all_cards() if card['uuid'] in earned}
             if any(mission.get('card_filter') for mission in missions) else {})
    credits = {}
    for mission in missions:
        filters = mission.get('card_filter')
        amount = sum(delta for uuid, delta in earned.items()
                     if not filters or uuid in cards and mission_card_matches(cards[uuid], filters))
        if amount:
            credits[str(mission['id'])] = amount
    return credits


def settle_daily_missions(profile, credits):
    progress = profile.setdefault('mission_progress', {})
    paid_cycles = profile.setdefault('mission_paid_cycles', {})
    for mission in active_missions():
        key = str(mission['id'])
        amount = credits.get(key, 0)
        if not amount:
            continue
        units = mission_count(progress, key) + amount
        progress[key] = units
        cycles = units // mission['target']
        newly_earned = cycles - mission_count(paid_cycles, key)
        if newly_earned > 0:
            profile['stubs'] = profile.get('stubs', 0) + newly_earned * mission['reward']['amount']
            xp = mission.get('xp', 0)
            if xp:
                queue_profile_xp(profile, newly_earned * xp)
            paid_cycles[key] = cycles


# REWARDS THAT ARE STILL OWED. A card or a choice pack that needs the card import pays Stubs while the import is
# missing. The profile keeps a list of these, and a later start pays the real reward; the Stubs stay with the player.
# The list is outside the program's own progress, because every new round clears that.
OWED_KINDS = ('card', 'pack')
# These paid another reward in 0.2.5 or 0.2.6, so an old save does not show whether today's reward is missing.
OWED_UNCLEAR = {(program, threshold) for program in (735002, 735005, 735006, 736008) for threshold in (10, 20, 30)}


def owed_rewards(state):
    return state.setdefault('profile', {}).setdefault('owed_rewards', [])


def note_owed_reward(state, reward, substituted, place):
    if substituted and reward['kind'] in OWED_KINDS:
        owed_rewards(state).append(place)


POST_GAME_REWARD_LIMIT = 8
_game_rewards = None


def begin_game_rewards(receipt=None):
    """Only the latest accepted result owns the window. A quit or another mode clears it."""
    global _game_rewards
    _game_rewards = (receipt, []) if receipt else None
    return _game_rewards[1] if _game_rewards else None


def record_game_reward(rewards, source, *, card=None, pack=None, quantity=1):
    if rewards is None or not content_text(source):
        return
    item = {'card': card['item_id']} if card is not None else {'pack': pack}
    for _ in range(min(quantity, POST_GAME_REWARD_LIMIT - len(rewards))):
        rewards.append(dict(source=source, **item))


def grant_reward_packs(state, products, quantity, *, rewards=None, source=None):
    shop = state.setdefault('pack_shop', {})
    for _ in range(quantity):
        product = products[0] if len(products) == 1 else PACK_RANDOM.choice(products)
        if product in SHOP_BUNDLES:
            grant_shop_bundle(shop, SHOP_BUNDLES[product])
        else:
            grant_owned_pack(shop, product)
        record_game_reward(rewards, source, pack=product)


def pay_owed_reward(state, place):
    """Grant the card or pack of this place without its Stubs and XP, which were paid at the time."""
    content = active_title_content()
    if 'affinity' in place:
        track, role = (content.team_affinity or {}).get(place['affinity']), place['role']
        if track is None or role not in AFFINITY_ROLES or not affinity_available_choices(track, {role}).get(role):
            return False
        grant_owned_pack(state.setdefault('pack_shop', {}), track.choices[role])
        return True
    if 'collection' in place:
        definition = ((content.collections or {}).get('collections') or {}).get(place['collection'])
        if definition is None:
            return False
        count = sum(1 for _ in collection_members(definition['selector']))
        reward = next((row for key, _, row in collection_tiers(definition, count) if key == place['tier']), None)
        if reward is None or reward['kind'] not in OWED_KINDS:
            return False
        tier = collection_reward(reward)
        if tier.kind == 'Player':
            grant_card_copies(state, tier.row, 1)
        elif tier.kind == 'pack':
            grant_reward_packs(state, [tier.product], tier.quantity)
        else:
            return False
        return True
    program = content.programs.get(place['program'])
    level, definition = next(((level, row) for level, row in enumerate(program['tiers'], 1)
                              if row['threshold'] == place['threshold']), (0, None)) if program else (0, None)
    if definition is None or definition['reward']['kind'] not in OWED_KINDS:
        return False
    reward = definition['reward']
    products = authored_reward_products(reward) if reward['kind'] == 'pack' else None
    tier = authored_reward_tier(level, definition, products=products)
    if tier.card is not None:
        grant_card_copies(state, tier.card, 1)
    elif tier.pack_id:
        # Only programs with parallel goals pay a quantity (grant_authored_tiers pays one pack).
        grant_reward_packs(state, products, reward.get('quantity', 1) if program.get('parallel_goals') else 1)
    else:
        return False
    return True


def find_unpaid_rewards(state):
    """Places in a save from before the list that are marked as paid although their card or pack never came in.

    Gained cards are never taken off again (exchanges count apart), and an opened choice pack leaves its picks. A
    reward that could have come in some other way counts as received."""
    content = active_title_content()
    profile, shop = state.get('profile', {}), state.get('pack_shop', {})
    gained, owned, choices = shop.get('gained_cards', {}), shop.get('owned_packs', {}), choice_pack_products()
    holds = Counter(owned.values())
    opened = [{item for receipt in draft.get('receipts', ()) for item in receipt.get('selected', receipt['picks'])}
              for pack, draft in shop.get('choice_drafts', {}).items() if pack not in owned]
    found, packs = [], {}
    for program in content.programs.values():
        saved = authored_program_state(profile, program)
        parallel = program.get('parallel_goals')
        claimed = authored_claim_thresholds(program, saved) if parallel else set(saved.get('claimed_tiers', ()))
        for level, tier in enumerate(program['tiers'], 1):
            reward, place = tier['reward'], {'program': program['id'], 'threshold': tier['threshold']}
            if ((tier['threshold'] if parallel else level) not in claimed
                    or (program['id'], tier['threshold']) in OWED_UNCLEAR):
                continue
            if 'replaces' in reward and (saved.get('claimed_pack_rewards', {}).get(str(level))
                                         != reward.get('product_id')):
                continue        # still the older pack; the program itself pays the replacement
            if reward['kind'] == 'card' and not gained.get(reward['uuid']):
                found.append(place)
            elif reward['kind'] == 'pack':
                products = tuple(reward.get('products') or (reward['product_id'],))
                if all(product in choices for product in products):
                    packs.setdefault(products, []).append(place)
    for products, places in packs.items():
        cards_in = {item for product in products for row in choices[product].get('rounds', ()) for item in row['options']}
        received = sum(holds[product] for product in products) + sum(bool(row) and row <= cards_in for row in opened)
        found.extend(places[received:])
    for number, definition in ((content.collections or {}).get('collections') or {}).items():
        paid = state.get('collections', {}).get(str(number), {}).get('paid')
        if paid:
            count = sum(1 for _ in collection_members(definition['selector']))
            found.extend({'collection': number, 'tier': key} for key, _, reward in collection_tiers(definition, count)
                         if key in paid and reward['kind'] == 'card' and not gained.get(reward['uuid']))
    return found


def settle_owed_rewards(state):
    """Once per start, because imported cards appear only then. Returns (paid, still owed, changed)."""
    profile = state.setdefault('profile', {})
    changed = not profile.get('owed_rewards_checked')
    if changed:
        known = list(owed_rewards(state))
        owed_rewards(state).extend(place for place in find_unpaid_rewards(state) if place not in known)
        profile['owed_rewards_checked'] = 1
    owed = profile.get('owed_rewards', [])
    waiting = [place for place in owed if not pay_owed_reward(state, place)]
    paid = len(owed) - len(waiting)
    if waiting:
        profile['owed_rewards'] = waiting
    else:
        profile.pop('owed_rewards', None)
    return paid, len(waiting), changed or paid > 0


def pay_owed_rewards_at_start(log):
    state = load_state()
    paid, waiting, changed = settle_owed_rewards(state)
    if changed:
        save_state(state)       # the rewards and the shorter list go into the file together
    if paid:
        log(f'rewards: {paid} earned before the card import are paid now')
    if waiting:
        log(f'rewards: {waiting} wait for the card import')


def grant_authored_tiers(state, program, saved, points, *, upgrades_only=False, rewards=None):
    if program.get('parallel_goals'):
        return grant_authored_thresholds(state, program, saved, points, rewards=rewards)
    claimed = set(saved.get('claimed_tiers', ()))
    pack_claims = saved.get('claimed_pack_rewards', {})
    changed = False
    for level, tier in enumerate(program['tiers'], 1):
        reward = tier['reward']
        product_id = reward.get('product_id')
        replacement = 'replaces' in reward
        earned = level in claimed
        if earned:
            if not replacement or pack_claims.get(str(level)) == product_id:
                continue
        elif upgrades_only or points < tier['threshold']:
            continue
        paid = authored_reward_tier(level, tier)
        place = {'program': program['id'], 'threshold': tier['threshold']}
        if earned and place in state.get('profile', {}).get('owed_rewards', ()):
            owed_rewards(state).remove(place)       # the replacement is paid instead
        grant_path_reward(state, state.setdefault('profile', {}), paid)
        if not earned and (paid.card is not None or paid.pack_id):
            record_game_reward(rewards, program.get('name'), card=paid.card, pack=paid.pack_id)
        note_owed_reward(state, reward, paid.card is None and not paid.pack_id, place)
        if replacement:
            pack_claims[str(level)] = product_id
        claimed.add(level)
        changed = True
    if changed:
        saved['claimed_tiers'] = sorted(claimed)
        if pack_claims:
            saved['claimed_pack_rewards'] = pack_claims
    return changed


def grant_authored_thresholds(state, program, saved, points, *, rewards=None):
    claimed = authored_claim_thresholds(program, saved)
    changed = 'claimed_tiers' in saved
    profile = state.setdefault('profile', {})
    for level, definition in enumerate(program['tiers'], 1):
        threshold, reward = definition['threshold'], definition['reward']
        if threshold > points or threshold in claimed:
            continue
        products = authored_reward_products(reward) if reward['kind'] == 'pack' else None
        tier = authored_reward_tier(level, definition, products=products)
        if tier.card is not None:
            grant_card_copies(state, tier.card, 1)
            record_game_reward(rewards, program.get('name'), card=tier.card)
        elif tier.inventory_item is not None:
            items = state.setdefault('pack_shop', {}).setdefault('gained_items', {})
            gains = items.setdefault(reward['kind'], {})
            gains[reward['uuid']] = gains.get(reward['uuid'], 0) + 1
        elif tier.pack_id:
            grant_reward_packs(state, products, reward.get('quantity', 1), rewards=rewards, source=program.get('name'))
        note_owed_reward(state, reward, tier.card is None and not tier.pack_id,
                         {'program': program['id'], 'threshold': threshold})
        if tier.stubs:
            profile['stubs'] = profile.get('stubs', 0) + tier.stubs
        if tier.xp:
            queue_profile_xp(profile, tier.xp)
        claimed.add(threshold)
        changed = True
    if changed:
        saved.pop('claimed_tiers', None)
        saved['claimed_thresholds'] = sorted(claimed)
    return changed


def settle_authored_programs(state, credits, *, program_id=None, keep_parallel_cycle=False, rewards=None):
    content = active_title_content()
    if not content.programs:
        return
    profile = state.setdefault('profile', {})
    programs = content.programs.values() if program_id is None else (content.programs[program_id],)
    for program in programs:
        key = str(program['id'])
        saved = authored_program_state(profile, program)
        points, current = authored_program_status(program, saved, content.missions)
        # Apply replacements in the saved cycle before advancing into the next one.
        grant_authored_tiers(state, program, saved, points, upgrades_only=True)
        completed = current == len(program['stages'])
        parallel = program.get('parallel_goals')
        if completed and parallel and program_id is not None:
            if not keep_parallel_cycle:
                continue
            completed = False
        stages = program['stages'] if parallel else (program['stages'][0 if completed else current],)
        goals = [goal for stage in stages for goal in stage['goals'] if credits.get(str(goal['mission_id']))]
        if not goals:
            continue
        if completed or not saved:
            # Keep the completed stage and paid tiers visible until the next
            # game that advances the first stage. The cycle number is the prior paid watermark.
            claim_key = 'claimed_thresholds' if parallel else 'claimed_tiers'
            saved = {'cycle': saved.get('cycle', 0) + 1, 'units': {}, claim_key: []}
            profile.setdefault('authored_programs', {})[key] = saved
        units = saved['units']
        for goal in goals:
            mission = content.missions[goal['mission_id']]
            mid = str(mission['id'])
            target = mission['target']
            before = mission_count(units, mid)
            after = before + credits[mid]
            if not mission.get('repeatable'):
                after = min(target, after)
            units[mid] = after
            xp = authored_goal_xp(mission)
            if xp and before < target == after:
                queue_profile_xp(profile, xp)
        points, _ = authored_program_status(program, saved, content.missions)
        grant_authored_tiers(state, program, saved, points, rewards=rewards)


def settle_game_missions(state, credits, *, rewards=None):
    if credits:
        settle_daily_missions(state.setdefault('profile', {}), credits)
        settle_authored_programs(state, credits, rewards=rewards)


PXP_THRESHOLDS = (0, 500, 1250, 3000, 5000, 10000)
# Retail 23 hitting panel. A single is the remainder after removing XBH.
PXP_BATTING_RATES = (
    ('plate_appearances', 10, 'PA', 'PA', 'pa'),
    ('singles', 5, 'single', 'singles', '1b'),
    ('doubles', 10, 'double', 'doubles', '2b'),
    ('triples', 20, 'triple', 'triples', '3b'),
    ('home_runs', 20, 'home run', 'home runs', 'hr'),
    ('runs', 5, 'run', 'runs', 'run'),
    ('rbi', 5, 'RBI', 'RBI', 'rbi'),
    ('stolen_bases', 5, 'stolen base', 'stolen bases', 'sb'),
    ('walks', 5, 'walk', 'walks', 'bb'),
)
PXP_CARD_FIELDS = tuple('hits' if field == 'singles' else field for field, *_ in PXP_BATTING_RATES)
PXP_MODIFIER_FIELDS = tuple('itemseq_skill_mod_' + skill for skill in ('rookie', 'veteran', 'allstar', 'hof', 'legend')) + (
    'itemseq_online_mod', 'itemseq_offline_mod')
PXP_PITCHING_RATES = dict(ip=40, w=20, so=10, qs=10, s=20, h=20, cg=25, sho=25)


def parallel_editions(state):
    progress = state.get('parallel_xp')
    editions = progress.get('cards') if isinstance(progress, dict) else None
    return editions if isinstance(editions, dict) else {}


def parallel_level(xp):
    return sum(xp >= threshold for threshold in PXP_THRESHOLDS[1:])


def owned_parallel_levels(state, owned=None):
    editions = parallel_editions(state)
    if not editions:
        return {}
    if owned is None:
        owned = playable_cards(state)
    levels = {}
    for card in owned:
        uuid = card['uuid']
        if card['quantity'] > 0 and (level := parallel_level(mission_count(editions.get(uuid), 'xp'))):
            levels[uuid] = level
    return levels


def parallel_item_seq(xp, level):
    # 0xb22a50 binds this sibling as SEQ_STATS. The tab selectors are zero-based
    # and the six discovery pairs are one-based (Base is the first pair).
    fields = {'xp': xp, 'mylevel': level}
    for index in range(1, len(PXP_THRESHOLDS) + 1):
        fields[f'myseq{index}'] = fields[f'allseq{index}'] = int(index <= level + 1)
    for index, threshold in enumerate(PXP_THRESHOLDS[1:], 1):
        # The compiled paths hash these aliases to 0x972e3231 through 0x972e3235.
        fields[f'pxp_threshold_a_a_addrmz88{index}'] = threshold
    for _, amount, _, _, suffix in PXP_BATTING_RATES:
        fields[f'itemseq_xpmod_{suffix}'] = amount
    for suffix, amount in PXP_PITCHING_RATES.items():
        fields[f'itemseq_xpmod_{suffix}'] = amount
    return mini_xml(ET.Element('item_seq', {key: str(value) for key, value in fields.items()}))


def batting_pxp(line):
    events = {field: line.get(field) for field in PXP_CARD_FIELDS}
    if any(type(count) is not int or count < 0 for count in events.values()):
        return 0, ''
    events['singles'] = events['hits'] - events['doubles'] - events['triples'] - events['home_runs']
    if events['singles'] < 0 or events['hits'] + events['walks'] > events['plate_appearances']:
        return 0, ''
    earned = sum(events[field] * rate for field, rate, *_ in PXP_BATTING_RATES)
    description = ', '.join(f'{count} {single if count == 1 else plural}'
                            for field, _, single, plural, _ in PXP_BATTING_RATES
                            if (count := events[field]))
    return earned, description


def clear_parallel_xp_result(state):
    state.get('parallel_xp', {}).pop('latest', None)


def pitching_pxp(line, won):
    """Return thirds of a PXP point from the validated compact lanes."""
    outs = mission_count(line, 'pitching_outs')
    strikeouts = mission_count(line, 'pitching_strikeouts')
    if not (outs or strikeouts or line.get('pitching_appearances') == 1):
        return 0, ''
    thirds = outs * PXP_PITCHING_RATES['ip'] + 3 * strikeouts * PXP_PITCHING_RATES['so']
    labels = []
    if outs:
        innings, remainder = divmod(outs, 3)
        labels.append(f'{innings}.{remainder} IP')
    if strikeouts:
        labels.append(f'{strikeouts} K')
    for field, suffix, label in (('pitching_wins', 'w', 'Win'), ('quality_starts', 'qs', 'Quality start'),
                                 ('saves', 's', 'Save'), ('holds', 'h', 'Hold'),
                                 ('complete_games', 'cg', 'Complete game'), ('shutouts', 'sho', 'Shutout')):
        if line.get(field) == 1 and (won or suffix not in ('w', 's')):
            thirds += 3 * PXP_PITCHING_RATES[suffix]
            labels.append(label)
    return thirds, ', '.join(labels)


def measure_parallel_awards(state, record, won, *, card_ids=None, local_side=None):
    """Measure before the game or a staged Conquest battle consumes the match context."""
    modes = (*MISSION_MODES, DD_RANKED_SUBMODE) if local_side is None else (DD_FRIEND_SUBMODE,)
    if (record['game_type'] != 'ARENA' or record['sub_mode'] not in modes
            or record['outcome'] != 'FINISHED' or not record.get('stats')):
        return []
    if local_side is None:
        sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
        if len(sides) != 1:
            return []
        local_side, = sides
    lines = record['stats'][local_side]['cards']
    appearances = [card['batting'].get('plate_appearances') for card in lines.values()]
    if not won and (any(type(pa) is not int or pa < 0 for pa in appearances) or sum(appearances) < 8):
        return []
    match_cards = match_stat_cards(state, record, card_ids)
    if not match_cards:
        return []
    try:
        owned = {card['uuid'] for card in playable_cards(state) if card['quantity'] > 0}
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return []   # A catalogue problem must not prevent the game from settling.
    awards = []
    for item, line in lines.items():
        card = match_cards.get(item)
        if not card or card.get('uuid') not in owned:
            continue
        batting, bat_text = batting_pxp(line['batting'])
        pitching, pitch_text = pitching_pxp(line.get('pitching', {}), won)
        thirds = 3 * batting + pitching
        if thirds:
            awards.append((card['uuid'], card['name'], thirds,
                           ', '.join(text for text in (bat_text, pitch_text) if text)))
    return awards


def apply_parallel_awards(state, awards, mode, receipt):
    clear_parallel_xp_result(state)
    updates = []
    deltas = {}
    for uuid, name, thirds, description in awards:
        progress = state.setdefault('parallel_xp', {'rules_version': 1, 'cards': {}})
        edition = progress['cards'].setdefault(uuid, {'xp': 0, 'crossings': {}})
        carry = mission_count(edition, 'pitching_pxp_thirds') % 3
        earned, remainder = divmod(carry + thirds, 3)
        before = mission_count(edition, 'xp')
        after = min(0x7fffffff, before + earned)
        if remainder and after < 0x7fffffff:
            edition['pitching_pxp_thirds'] = remainder
        else:
            edition.pop('pitching_pxp_thirds', None)
        if after <= before:
            continue
        edition['xp'] = after
        deltas[uuid] = after - before
        for tier, threshold in enumerate(PXP_THRESHOLDS[1:], 1):
            if before < threshold <= after:
                edition['crossings'].setdefault(str(tier), receipt)
        # The bar animates from the pre-game tier. At max, keep the last
        # positive span so the client's two bound operands never coincide.
        level = sum(before >= threshold for threshold in PXP_THRESHOLDS[1:-1])
        updates.append(dict(name=name, describe=description, delta_xp=after - before, after_xp=after,
                            prev_level=PXP_THRESHOLDS[level], next_level=PXP_THRESHOLDS[level + 1],
                            prev_level_index=level, next_level_index=level + 1))
    if updates:
        progress['latest'] = {'receipt': receipt, 'sub_mode': mode, 'updates': updates}
    return deltas


def settle_parallel_pxp(state, record, won, receipt, *, card_ids=None):
    awards = measure_parallel_awards(state, record, won, card_ids=card_ids)
    deltas = apply_parallel_awards(state, awards, record['sub_mode'], receipt)
    return awards, pxp_mission_credits(record['sub_mode'], deltas)


def remember_parallel_cpu_quit(state, record, data):
    if not record['uuid'] or len(record['uuid']) > 128:
        return False
    try:
        summary_teams(record, summary_local_team(state))
    except ValueError:
        return False
    # CPU quits have no game-credit receipt. Track their display-only reset
    # so a delayed retry cannot remove the result of a newer completed game.
    receipt = hashlib.sha256(data).hexdigest()
    progress = state.setdefault('parallel_xp', {'rules_version': 1, 'cards': {}})
    seen = progress.setdefault('cpu_quit_receipts', [])
    if receipt in seen:
        return False
    seen.append(receipt)
    begin_game_rewards()
    clear_parallel_xp_result(state)
    return True


def parallel_levelups(_params):
    # 0xbfd870 builds skill/mode lists from info and independently stashes
    # the xp_updates vector.
    progress = load_state(migrate_team=False).get('parallel_xp', {})
    response = ET.Element('response')
    mini_node(response, 'info', levelup_trophy=0, **dict.fromkeys(PXP_MODIFIER_FIELDS, '1.0'))
    ET.SubElement(response, 'items')
    updates = ET.SubElement(response, 'xp_updates')
    for row in progress.get('latest', {}).get('updates', ()):
        mini_node(updates, 'xp_update', **row)
    return mini_xml(response)


def up_levels(xp):
    # GUESS: level_prog is a percent and cur_level_xp is XP into this level (0xaa1e30).
    level, into = divmod(xp, UP_XP_PER_LEVEL)
    return level, into * 100 // UP_XP_PER_LEVEL, into, UP_XP_PER_LEVEL


def queue_profile_xp(profile, amount):
    profile['xp'] = max(0, min(0xffffffff, profile.get('xp', 0) + amount))
    profile['pending_xp'] = profile.get('pending_xp', 0) + amount


GRANT_CLOCK_SLACK = 300     # seconds a grant may lie ahead of this PC's clock


def xp_grant_answer(body, *, casual_id=None, record_grants=True):
    # 0x16c6ac0: count, 18 bytes per entry, and two u64s at the end (zero and send time).
    r = Reader(body)
    n = r.u32()
    if r.left() != n * 18 + 16:
        raise ValueError(f'XP grant count {n} does not match body length {len(body)}')
    state = load_state()
    p = state.setdefault('profile', {})
    mark = p.get('grant_mark', {})
    if mark.get('time', -1) > time.time() + GRANT_CLOCK_SLACK:
        # Both times are UTC seconds of this PC. Its clock was ahead and has been corrected: without a new start here,
        # no play would earn XP until the real time has caught up.
        mark = {}
    mark_t, mark_counts = mark.get('time', -1), mark.get('counts', {})
    newest_t, newest_counts = mark_t, Counter(mark_counts)
    seen_at_mark = Counter()
    added, counted, unknown = 0, 0, 0
    diagnostic = SHOWDOWN_BLUE_TEST and SHOWDOWN_BLUE_GAME.get()
    # The queue is appended in time order. There is no unique grant ID. Keep the highest time
    # and the count of each wire record at that time; distinct records can share a second.
    for _ in range(n):
        event = r.take(18)
        idx, t = struct.unpack_from('<IQ', event)
        if t < mark_t:
            continue
        if t > newest_t:
            newest_t, newest_counts = t, Counter()
        identity = event.hex()
        if t == mark_t:
            seen_at_mark[identity] += 1
            if seen_at_mark[identity] <= mark_counts.get(identity, 0):
                continue
        if t == newest_t:
            newest_counts[identity] += 1
        if idx < len(XP_GRANT):
            if record_grants and not diagnostic:
                added += XP_GRANT[idx]
        else:
            unknown += 1
        counted += 1

    if n:
        p['grant_mark'] = {'time': newest_t, 'counts': dict(newest_counts)}
    if record_grants:
        if casual_id is None:
            queue_profile_xp(p, added)
        elif added:
            h2h = state.setdefault('h2h', {})
            receipt = h2h.get('matches', {}).get(casual_id)
            if receipt is None:
                pending = h2h.setdefault('casual_pending_xp', {})
                pending[casual_id] = pending.get(casual_id, 0) + added
            elif (receipt.get('casual_game_credit') or receipt.get('ranked_game_credit')
                  or receipt.get('friend_game_credit')):
                apply_casual_xp(state, receipt, added)
    elif casual_id is not None:
        state.get('h2h', {}).get('casual_pending_xp', {}).pop(casual_id, None)
    p.setdefault('xp', 0)
    level, prog, into, need = up_levels(p['xp'])
    # Reader 0x16c72c0, consumer 0xb14ad0: accepted clears the queue, cap_seconds 0 means no cap.
    w = (Writer().u32(p['xp']).u32(level).u32(prog).u32(p.get('prestige', 0)).u32(into).u32(need)
         .u8(1).u64(0))
    answer = frame('olUniversalProfileXPGrantEventResponse', w)
    save_state(state)
    note = 'first answer/backlog: ' if n and not mark else ''
    note += f'{n} grants, {counted} new, {added:+d} XP, total {p["xp"]}, level {level + 1}'
    if casual_id is not None:
        note += f', DD Casual {casual_id[:8]} (settlement gated)'
    if not record_grants:
        note += ', abandoned match'
    if diagnostic:
        note += ', Blue Test diagnostic'
    if unknown:
        note += f', {unknown} unknown grant indices (0 XP)'
    return answer, note


def game_create(params, game_data=None):
    global _affinity_lineup
    # 0x9e8460: keep the empty completion reply for mlb_game.create.
    if game_data is None:
        return '<response/>'
    try:
        record = decode_summary_record(bytes(game_data), include_stats=True)
    except (ValueError, struct.error):
        return '<response/>'
    if record['game_type'] == 'ARENA' and record['sub_mode'] in DD_PAIRED_SUBMODES:
        return '<response/>'  # These DD modes pay through the paired fixture.
    state = load_state(migrate_team=False)
    receipt = hashlib.sha256(game_data).hexdigest()
    if (receipt in state.get('game_upload_receipts', {})
            or receipt in state.get('team_affinity', {}).get('game_receipts', {})):
        return '<response/>'
    if (record['game_type'], record['sub_mode']) == ('ARENA', 3):
        won = cpu_upload_win(state, record)
        if won is None:
            # Keep the existing quit summary while withholding all game credit.
            if record['outcome'] in ('QUIT', 'QUIT_ON'):
                summary_changed = remember_summary_upload(state, record)
                pxp_changed = remember_parallel_cpu_quit(state, record, game_data)
                if summary_changed or pxp_changed:
                    save_state(state)
            return '<response/>'
        rewards = begin_game_rewards(receipt)
        credits = mission_game_credits(state, record, won)
        awards, pxp_credits = settle_parallel_pxp(state, record, won, receipt)
        credits.update(pxp_credits)
        if active_title_content().team_affinity:
            seasonal_affinity_record_game(state, receipt, record, awards, rewards=rewards)
            _affinity_lineup = None
        else:
            affinity_record_game(state, receipt, affinity_upload_clubs(state, record), won, rewards=rewards)
        settle_game_missions(state, credits, rewards=rewards)
    else:
        begin_game_rewards()
        clear_parallel_xp_result(state)

    # Dispatch and persistence are synchronous on the service event loop. All
    # credit, the receipt and any legacy team migration commit in one replace.
    migrate_local_team(state)
    # Some offline modes reuse a UUID across legitimate games. The payload
    # stays identical across transport request IDs and connection retries.
    state.setdefault('game_upload_receipts', {})[receipt] = True
    if record['game_type'] != 'ARENA' and record.get('outcome') == 'FINISHED':
        # Only an accepted, previously unseen upload can distinguish two
        # identical lists. Several games may share a single post-game page.
        state['challenge_report'] = receipt
    credit_game(state)
    remember_summary_upload(state, record)
    save_state(state)
    return '<response/>'


def credit_game(state):
    profile = state.setdefault('profile', {})
    profile['games'] = profile.get('games', 0) + 1
    profile['stubs'] = profile.get('stubs', 0) + STUBS_PER_GAME


def apply_casual_xp(state, receipt, amount, *, mission_xp=0):
    profile = state.setdefault('profile', {})
    before = profile.get('xp', 0)
    profile['xp'] = max(0, min(0xffffffff, before + amount))
    receipt['gameplay_xp'] = receipt.get('gameplay_xp', 0) + profile['xp'] - before
    # DD Casual can return through arena_game.summary without view_post_game.
    # Credit its earned tickets here, leaving other modes' pending XP for their UI.
    path_delta = max(0, receipt['gameplay_xp']) - receipt.get('gameplay_tickets', 0)
    if path_delta > 0:
        receipt['gameplay_tickets'] = receipt.get('gameplay_tickets', 0) + path_delta
    tickets = program_tickets(profile) + max(0, path_delta) + mission_xp
    profile['program_tickets'] = tickets
    if path_delta > 0 or mission_xp > 0:
        grant_program_tiers(state, tickets, effective_season_path())


# Reward Gates of March to October. A mission id stands for one gate, one team and one amount of Team Affinity.
# The rules and where they were read: gates-pay-design.md of the project notes.
GATE_SEASON = 5     # The program that gets the points: the newest season only. It can be raised later, never lowered.


@lru_cache(maxsize=1)
def gate_missions():
    """{mission id: (gate 1-5, Team Affinity, team 0-29)}; {} without the table, then nothing is settled."""
    try:
        with open(os.path.join(HERE, 'tables', 'gate-missions.csv'), encoding='ascii') as file:
            return {int(row['mission_id']): (int(row['gate']), int(row['team_affinity']), int(row['team']))
                    for row in csv.DictReader(file)}
    except OSError:
        return {}


def gate_rows(state):
    return [row for claim in state.get('client_mission_claims', []) for row in claim.get('ids', ())]


def take_open_gate(state, gate):
    """The campaign that has passed this gate without a payment, or None. Its gate is then used up."""
    for guid, campaign in state.get('gate_campaigns', {}).items():
        if gate in campaign['open']:
            campaign['open'].remove(gate)
            return guid
    return None


def pay_gate(state, row, say, campaign=None):
    gate, points, team = gate_missions()[row['id']]
    tracks = active_title_content().team_affinity
    track = tracks[AFFINITY_PROGRAM_BASE + (AFFINITY_SEASON - GATE_SEASON) * len(AFFINITY_DIVISIONS) + team // 5]
    affinity = state.setdefault('team_affinity', {})
    migrate_seasonal_affinity(state, tracks)
    if track.revised:
        affinity['track_claim_revision'] = track.revised
    saved = affinity.setdefault('tracks', {}).setdefault(str(track.id), {})
    saved['points'] = mission_count(saved, 'points') + points
    seasonal_affinity_grant(state, track, saved)
    row.update(status='paid', points=points, track=track.id)
    if campaign is not None:
        row['campaign'] = campaign
    say(f'March to October: Reward Gate {gate} pays {points} Team Affinity, '
        f'{AFFINITY_DIVISIONS[track.division]} Season {track.season}')


def open_gates(state, event):
    """Read the game's list of campaigns. It comes when one is opened and when a gate is passed, just before the claim.
    Returns what was passed since the list before, or None without a new list."""
    if not event or event == state.get('gate_event'):
        return None
    try:
        reader, campaigns = Reader(bytes.fromhex(event)), []
        reader.u64()
        reader.take(reader.u32())
        for _ in range(reader.u32()):
            reader.u16()
            gate, guid = reader.u8(), reader.string(check_length=True)
            reader.u16()
            reader.u64()
            campaigns.append((guid, gate))
    except (ValueError, struct.error):
        return None
    state['gate_event'] = event
    new = set()
    for guid, gate in campaigns:
        campaign = state.setdefault('gate_campaigns', {}).setdefault(guid, {'gate': 0, 'open': []})
        if campaign['gate'] < gate <= 5:
            passed = range(campaign['gate'] + 1, gate + 1)
            new.update((guid, number) for number in passed)
            campaign['open'].extend(passed)
            campaign['gate'] = gate
    return new


def decide_waiting(state, new, say):
    """A list shows every campaign as it was when the claims before it came in, so it decides about them."""
    rows = [row for row in gate_rows(state) if row.get('status') in ('paid', 'waiting') and 'campaign' not in row]
    for row in sorted(rows, key=lambda row: row['status']):     # paid ones first: a second copy must not take their gate
        campaign = take_open_gate(state, gate_missions()[row['id']][0])
        if row['status'] == 'paid':
            row['campaign'] = campaign or ''
        elif campaign is None:
            row['status'] = 'repeat'
        else:
            pay_gate(state, row, say, campaign)
    for guid, campaign in state.get('gate_campaigns', {}).items():      # Nothing came for a gate of an earlier list.
        campaign['open'] = [gate for gate in campaign['open'] if (guid, gate) in new]


def settle_gate_claims(state, say):
    """Pay what is written down and not settled yet. The caller saves the claims, the points and the rewards together."""
    table = gate_missions()
    for claim in state.get('client_mission_claims', []):
        if 'ids' in claim:
            continue
        new = open_gates(state, claim.get('campaign_event'))
        names = [name.strip() for name in claim['client_mission_ids'].split(',') if name.strip()]
        rows = claim['ids'] = [{'id': int(name) if name.isdecimal() else name} for name in names]
        best = {}       # An old scene can name all five amounts of gate 3 at once: only the highest counts.
        for row in rows:
            if row['id'] not in table:
                row['status'] = 'unknown'
            elif table[row['id']][0] == 3:
                best[table[row['id']][2]] = max(best.get(table[row['id']][2], 0), table[row['id']][1])
        for row in rows:
            if 'status' in row:
                continue
            gate, points, team = table[row['id']]
            if gate == 3 and points < best[team]:
                row['status'] = 'held'
                continue
            campaign = take_open_gate(state, gate)
            # Without a campaign that proves it, a list pays as many copies as it names. The game sends its whole
            # list again if it got no reply, so what was paid before counts.
            paid = sum(other['id'] == row['id'] and other.get('status') == 'paid' for other in gate_rows(state))
            if campaign is not None or paid < sum(other['id'] == row['id'] for other in rows):
                pay_gate(state, row, say, campaign)
            else:
                row['status'] = 'waiting'
        if new is not None:
            decide_waiting(state, new, say)


def note_campaigns(say=lambda text: None):
    state = load_state()
    before = copy.deepcopy(state)
    if gate_missions() and active_title_content().team_affinity:
        new = open_gates(state, CAMPAIGN_EVENT.get())
        if new is not None:
            decide_waiting(state, new, say)
            if state != before:
                save_state(state)


def side_claims_file():
    """Claims that came while the progress could not be read."""
    return os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), 'mission-claims.jsonl')


def take_side_claims(state):
    try:
        with open(side_claims_file(), encoding='utf-8') as file:
            lines = file.read().splitlines()
    except (OSError, UnicodeError):
        return False
    claims = state.setdefault('client_mission_claims', [])
    for line in lines:
        try:
            claim = json.loads(line)
            if isinstance(claim['client_mission_ids'], str) and claim['key'] not in [old.get('key') for old in claims]:
                claims.append(claim)
        except (ValueError, KeyError, TypeError):
            continue    # the computer stopped while this line was written
    return True


CHALLENGE_REQUESTS = ('mlb_game.view_post_game', 'mlb_game.view_post_game2', 'inventory.check_for_rewards')
CHALLENGE_IDS = ('10540', '14752')


def record_challenge_list(state, claim):
    """A lost answer leaves the list in the game. Without a new report, only its suffix is new."""
    ids = [n.strip() for n in claim['client_mission_ids'].split(',') if n.strip()]
    fresh = state.pop('challenge_report', None)
    previous = state.get('challenge_list', [])
    if not any(n in ids for n in CHALLENGE_IDS):
        state.pop('challenge_list', None)
        return bool(fresh or previous)
    first = 0 if fresh or ids[:len(previous)] != previous else len(previous)
    state['challenge_list'] = ids
    return record_challenge_ids(state, claim, ids, first)


def record_challenge_ids(state, claim, ids, first):
    count = ids[first:].count('10540')
    stars = ids[first:].count('14752') * 3
    claim['challenge'] = {'packs': count, 'stars': stars, 'skip': first}
    if count:
        state['challenge_owed'] = state.get('challenge_owed', 0) + count
    if stars:
        # The list identifies no Skill Set. Keep this separate from program XP.
        state['challenge_stars_owed'] = state.get('challenge_stars_owed', 0) + stars
    return True


def read_waiting_challenges(state):
    changed = False
    for claim in state.get('client_mission_claims', ()):
        if 'challenge' in claim:
            continue
        if 'ids' in claim:
            ids = [str(row['id']) if row.get('status') == 'unknown' else '' for row in claim['ids']]
        else:
            ids = [n.strip() for n in claim['client_mission_ids'].split(',') if n.strip()]
        if any(n in ids for n in CHALLENGE_IDS):
            if claim.get('unanswered'):
                changed |= record_challenge_list(state, claim)
            else:
                changed |= record_challenge_ids(state, claim, ids, 0)
    return changed


def issue_challenge_packs(state):
    count = state.get('challenge_owed', 0)
    if not count or not challenge_pool():
        return 0
    grant_reward_packs(state, [CHALLENGE_PACK], count)
    del state['challenge_owed']
    return count


def mark_challenge_rows(state):
    for claim in state.get('client_mission_claims', ()):
        receipt = claim.get('challenge')
        if receipt is None:
            continue
        for index, row in enumerate(claim.get('ids', ())):
            if str(row['id']) in CHALLENGE_IDS and row.get('status') in ('unknown', 'pack owed'):
                if index < receipt['skip']:
                    row['status'] = 'repeat'
                elif str(row['id']) == '14752':
                    row['status'] = 'stars owed'
                else:
                    row['status'] = 'pack owed' if state.get('challenge_owed') else 'pack paid'


def save_claims(state, changed, say, display=None, taken=False, required=True):
    paid = issue_challenge_packs(state)
    if not (changed or paid):
        return
    mark_challenge_rows(state)
    if not save_state(state):
        if required or paid:
            raise OSError('mission receipt not saved')
        return
    if taken:
        os.remove(side_claims_file())
    if paid:
        say(f'Road to the Show: {paid} Equipment Pack(s) granted')
        if display is not None:
            display.append(paid)


def pay_waiting_challenges(say):
    state = load_state()
    save_claims(state, read_waiting_challenges(state), say)


def note_client_missions(name, params, say=lambda text: None, *, display=None):
    """Save MTO gates and Ballplayer claims before replying. All three reply
    handlers (0xec90f0, 0xbfbd30, 0xb33d70) clear the game's shared list."""
    query = params_of(params) if 'client_mission_ids' in str(params) else None
    if not isinstance(query, dict):
        return ''
    ids = str(query.get('client_mission_ids') or '').strip()
    claim = {'time': int(time.time()), 'request': name, 'client_mission_ids': ids[:4000],
             'campaign_event': CAMPAIGN_EVENT.get()}
    try:
        state = load_state()
    except StateUnreadable:
        if ids:
            with open(side_claims_file(), 'a', encoding='utf-8') as file:
                file.write(json.dumps(dict(claim, key=uuid4().hex, unanswered=True)) + '\n')
                file.flush()
                os.fsync(file.fileno())
        raise
    taken = changed = take_side_claims(state)
    if not state.get('gate_list_cleared') and glob.glob(glob.escape(os.path.splitext(STATE_FILE)[0]) + '.before-reset-*'):
        # The first list after "Start over" was earned with the team before. Any reply clears it in the game.
        state['gate_list_cleared'] = changed = True
        for pending in state.get('client_mission_claims', ()):
            if pending.get('unanswered') and 'ids' not in pending:
                pending['ids'] = [{'id': n, 'status': 'earlier team'}
                                  for n in pending['client_mission_ids'].split(',')]
        if ids:
            claim['ids'] = [{'id': number, 'status': 'earlier team'} for number in ids.split(',')]
            state['challenge_list'] = [n.strip() for n in ids.split(',') if n.strip()]
            state.pop('challenge_report', None)
    changed |= read_waiting_challenges(state)
    claims = state.get('client_mission_claims', [])
    if name in CHALLENGE_REQUESTS and 'ids' not in claim:
        changed |= record_challenge_list(state, claim)
    if ids:
        claims = state.setdefault('client_mission_claims', [])
        claims.append(claim)
        del claims[:-500]
        changed = True
    if any('ids' not in old for old in claims) and gate_missions() and active_title_content().team_affinity:
        trial = copy.deepcopy(state)
        try:
            settle_gate_claims(trial, say)
            state = trial
        except Exception as error:      # The claim must be on disk before the reply, also if it can't be paid now.
            say(f'March to October: the Reward Gate is written down but could not be paid yet: {error!r}')
        changed = True
    save_claims(state, changed, say, display, taken, required='challenge' in claim)
    return ids


def view_post_game(params, *, event_match_id=None):
    # 0xbfbd30 reads generic rewards separately from the dedicated XP tier widgets. Of those the first xp_reward row is
    # the NEXT level and one less the current one: without a row the level bar stays empty.
    global _game_rewards
    pending, _game_rewards = _game_rewards, None
    state = load_state()
    p = state.setdefault('profile', {})
    earned = max(0, p.get('pending_xp', 0))
    before = program_tickets(p)
    after = before + earned
    p['program_tickets'], p['last_game_tickets'], p['pending_xp'] = after, earned, 0
    season = effective_season_path()
    grant_program_tiers(state, after, season)
    response = ET.Element('response')
    post = mini_node(response, 'post_game', earned_tickets=earned)
    rewards = ET.SubElement(post, 'rewards')
    # The levels just reached: their cards and packs. The Stubs are in the page's own number.
    reached = [tier for tier in season.tiers
               if before < tier.threshold <= after and (tier.card is not None or tier.pack_id)]
    for tier in reached[-POST_GAME_REWARD_LIMIT:]:
        post_game_reward(rewards, f'Level {tier.level}', card=tier.card, pack=tier.pack_id)
    if event_match_id is not None:
        append_event_post_game_rewards(rewards, state, event_match_id)
    elif pending:
        # UUIDs repeat. Only show rows for an accepted upload with this report digest.
        digest, rows = pending
        if (digest in state.get('game_upload_receipts', {})
                or digest in (state.get('conquest') or {}).get('receipts', {})
                or mini_saved_upload(state, None, digest)[1] is not None):
            append_game_rewards(rewards, rows)
    if CHALLENGE_DISPLAY.get() and len(rewards) < POST_GAME_REWARD_LIMIT:
        post_game_reward(rewards, 'Road to the Show', pack=CHALLENGE_PACK, quantity=CHALLENGE_DISPLAY.get()[0])
    program = mini_node(post, 'program', ticket_earned=min(after, PATH_TOTAL), total_tickets=PATH_TOTAL,
                        **program_fields(p))
    # 0xbf8890 finds where a level starts by row number, so row 0 has to be level 0.
    if season.tiers and season.tiers[0].level == 1:
        mini_node(program, 'reward_data', level=0, tickets_required=0)
    for tier in season.tiers:
        mini_node(program, 'reward_data', level=tier.level, tickets_required=tier.threshold)
    upcoming = [tier for tier in season.tiers if tier.threshold > after]
    for tier in upcoming[:8]:  # 0xbfcfff and 0xbfd238 populate only eight per-row display selectors.
        row = mini_node(program, 'xp_reward', level=tier.level, tickets_required=tier.threshold)
        extras = ET.SubElement(row, 'extra_reward')
        if tier.pack_id or tier.card is not None:
            program_item(ET.SubElement(row, 'reward'), tier)
        else:
            program_extra(extras, 'reward', tier.stubs)
    reply = mini_xml(response)
    save_state(state)
    return reply


def all_progress(params):
    # 0x9c3ae0 / 0xbfde90: stable program, stage and goal shape; the total is a divisor.
    profile = load_state().get('profile', {})
    fields = program_fields(profile)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    program_goal(program, fields['tickets_earned'])
    content = active_title_content()
    for definition in content.programs.values():
        saved = authored_program_state(profile, definition)
        points, current = authored_program_status(definition, saved, content.missions)
        row = mini_node(response, 'program', id=definition['id'], name=definition['name'],
                        tickets_earned=points, total_program_tickets=definition['total_points'])
        authored_program_goals(row, definition, saved, content.missions, authored_current_tab(definition, current))
    return mini_xml(response)


def update_currency(params):
    # 0xaa13d0: the server's wallet values overwrite the sent values. GUESS: currency is stubs.
    stubs = load_state().get('profile', {}).get('stubs', 0)
    return ('<response><wallet currency="%d" currency_earned="%d" currency_platform="0" currency_other="0" '
            'faction_tickets="0" client_currency_wallet_purchased="0" client_currency_wallet_earned="%d" '
            'client_faction_tickets="0" stub_cap_reached="0"/></response>' % (stubs, stubs, stubs))


def params_of(params):
    try:
        return json.loads(params or '{}')
    except ValueError:
        return {}


def arena_team_create(params):
    # Reply read by 0xdf1270: child arena_team with attribute id.
    state = load_state()
    team = params_of(params)
    team.pop('arena_team_id', None)
    team['id'] = DD_TEAM_ID
    state['arena_team'] = team
    save_state(state)
    return '<response><arena_team id="%d"/></response>' % DD_TEAM_ID


def arena_team_update(params, custom=False):
    # The game's uniform editor (arena_team.update_uniform, arena_team.update_uniform_id) and any other
    # arena_team.update_* request: keep whatever it sends with the team, so the next arena_team.view can
    # give it back. SEEN in run 85: arena_team.update_uniform sends arena_team_id, home_uniform_id,
    # away_uniform_id, uniform_favorite_colors and the twenty lists uniform_<part>_home / _away
    # (cap, jersey, sleeve, namenum, pants, helmet, sockshoes, batting_gloves, jacket, catcher_gear),
    # each "v,v,v," with a trailing comma: the very names the team reply readers 0x9a7590 / 0x9b07b0 want.
    state = load_state()
    team = state.setdefault('arena_team', {'id': DD_TEAM_ID})
    query = params_of(params)
    old_ids = (LEGACY_DD_TEAM_ID, str(LEGACY_DD_TEAM_ID))
    for k, v in query.items():
        if k in ('arena_team_id', 'id'):
            continue
        if k in ('home_uniform_id', 'away_uniform_id'):
            if v in (-1, '-1'):
                continue    # a custom uniform save only selects the side it is for
            # Only a custom editor save means "my kit" (0xbf04d7). A kit picker can
            # explicitly send Boston home, even from a client with the old team cached.
            if custom and query.get('arena_team_id') in old_ids and v in old_ids:
                v = DD_TEAM_ID
        team[k] = ','.join(str(x) for x in v) if isinstance(v, (list, tuple)) else v
    save_state(state)
    # arena_team.update_uniform_id's reply is read by 0x9b4140: <uniforms home_uniform_id= away_uniform_id=/>
    team_id = team.get('id', DD_TEAM_ID)
    return ('<response><arena_team id="%s"/><uniforms home_uniform_id="%s" away_uniform_id="%s"/></response>'
            % (team_id, team.get('home_uniform_id', team_id), team.get('away_uniform_id', team_id)))


def arena_state(params):
    # Sent by the front-end scripts (UI\\FRONTEND\\FRONTEND.PS4), which keep the reply as TEAMSTATE
    # and read [ONLINE.TEAMSTATE.CONTAINER.HASH.<NAME>] for HAS_TEAM, NEEDS_DRAFT, SEASON_LOCKED,
    # NEW_SEASON, HAS_REWARDS, ONRAMP_DONE and show_content_szn_intro. Whether CONTAINER and HASH
    # are elements of the reply or the script's words for "this node's attributes" is not known,
    # nor the letter case of the names or how true is written, so the reply carries every reading:
    # the flags as attributes in both cases on <response>, on <container><hash/> and on <hash/>.
    has_team = 1 if load_state().get('arena_team') else 0
    flags = {'HAS_TEAM': has_team, 'NEEDS_DRAFT': 0, 'SEASON_LOCKED': 0, 'NEW_SEASON': 0, 'HAS_REWARDS': 0,
             'ONRAMP_DONE': has_team, 'show_content_szn_intro': 0}
    attrs = ' '.join('%s="%d"' % (k, v) for name, v in flags.items() for k in sorted({name.upper(), name.lower()}))
    return '<response %s><container %s><hash %s/></container><hash %s/></response>' % (attrs, attrs, attrs, attrs)


# ---------------------------------------------------------------- cards and the squad
# A card of the site catalogue (snapshots\\theshow23-site, local) is joined to a player of the
# roster we serve by name; the roster gives the player number, the catalogue the card's ratings.
# The account's collection is every card that has a roster player ("all") or the user's real
# collection from the inventory snapshot ("mine"). FIRST ATTEMPT, NOT YET CONFIRMED BY THE GAME:
# the meaning of team_id, roster_player_id, position and new_position in a card entry is read
# from the handlers and the front-end script (see HANDOFF) but has not been seen working.
COLLECTION = 'all'
CARD_SOURCE = 'disc' if LAYOUT.install else 'site'
RARITY_ID = {'Common': 0, 'Bronze': 1, 'Silver': 2, 'Gold': 3, 'Diamond': 4}
FIELD_NUMBER = {'SP': 0, 'RP': 0, 'CP': 0, 'C': 1, '1B': 2, '2B': 3, '3B': 4, 'SS': 5, 'LF': 6, 'CF': 7, 'RF': 8, 'DH': 9}
RATINGS = ['ovr', 'stamina', 'pitching_clutch', 'hits_per_bf', 'k_per_bf', 'bb_per_bf', 'hr_per_bf', 'pitch_velocity',
           'pitch_control', 'pitch_movement', 'contact_left', 'contact_right', 'power_left', 'power_right',
           'plate_vision', 'plate_discipline', 'batting_clutch', 'bunting_ability', 'drag_bunting_ability',
           'hitting_durability', 'fielding_durability', 'fielding_ability', 'arm_strength', 'arm_accuracy',
           'reaction_time', 'blocking', 'speed', 'baserunning_ability', 'baserunning_aggression']
_cards = None
_all_cards = None


def roster_tables():
    """(players by name, team index by short name) of the roster source in use."""
    folder = ROSTER_DIRS[ROSTER_SOURCE]
    d = open(os.path.join(folder, 'PLAYERS.BIN'), 'rb').read()
    data = 8 + struct.unpack_from('<I', d, 4)[0]
    count, = struct.unpack_from('<I', d, data + 22)
    rec0 = data + 30
    for shift in range(-8, 9):
        r = d[rec0 + shift:rec0 + shift + 299]
        if r[36:37].isalpha() and r[52:53].isalpha() and r[51] == 0:
            rec0 += shift
            break
    players = {}
    for i in range(count):
        r = d[rec0 + i * 299:rec0 + (i + 1) * 299]
        if len(r) < 299:
            break
        first = r[36:52].split(b'\0')[0].decode('latin-1')
        last = r[52:68].split(b'\0')[0].decode('latin-1')
        if first or last:
            players.setdefault((first + ' ' + last).strip(), {'index': i, 'player_id': struct.unpack_from('<H', r, 32)[0],
                                                               'online_id': struct.unpack_from('<I', r, 80)[0]})
    t = open(os.path.join(folder, 'ROSTERS.BIN'), 'rb').read()
    tdata = 8 + struct.unpack_from('<I', t, 4)[0]
    tcount, = struct.unpack_from('<I', t, tdata + 22)
    teams = {}
    for i in range(tcount):
        r = t[tdata + 26 + i * 95:tdata + 26 + (i + 1) * 95]
        short = r[40:44].split(b'\0')[0].decode('latin-1')
        if short and short.isalnum():
            teams.setdefault(short, struct.unpack_from('<I', r, 46)[0])
    return players, teams


DISC_ROSTER_FILES = ('disc-cards.json', 'roster-records.json', 'appearance-fields.json',
                     'pitch-table.json', 'disc-art.json')
_disc_decoder = None


def disc_decoder():
    global _disc_decoder
    if _disc_decoder is None:
        _disc_decoder = load_adjacent('roster_decode')
    return _disc_decoder


_imported_cards_module = None


def imported_cards_module():
    global _imported_cards_module
    if _imported_cards_module is None:
        _imported_cards_module = load_adjacent('card_import')
    return _imported_cards_module


def derived_roster_path(name):
    folder = os.path.join(WORK, 'disc-roster') if CARD_SOURCE == 'disc' and not LAYOUT.install else WORK
    return os.path.join(folder, name)


def prepare_disc_roster(log=None):
    from pathlib import Path
    stamp_path = Path(derived_roster_path('disc-roster-stamp.json'))
    stamp = {'schema': 2, 'base': LAYOUT.base, 'update': LAYOUT.update,
             'executables': list(LAYOUT.executables), 'roster_source': ROSTER_SOURCE}
    if UPDATE_DIR != LAYOUT.update:
        stamp['update_art'] = False
    try:
        with stamp_path.open(encoding='utf-8') as file:
            current = json.load(file)
    except (OSError, ValueError):
        current = None
    if current == stamp and all(os.path.isfile(derived_roster_path(name)) for name in DISC_ROSTER_FILES):
        return
    decoder = disc_decoder()
    datasets = decoder.server_roster(Path(ROSTER_DIRS[ROSTER_SOURCE]), [club[0] for club in MLB_TEAMS])
    datasets['disc-art.json'] = decoder.disc_art_index(
        datasets['disc-cards.json'], LAYOUT.base, UPDATE_DIR)
    for name in DISC_ROSTER_FILES:
        decoder.write_json(Path(derived_roster_path(name)), datasets[name])
    decoder.write_json(stamp_path, stamp)
    if log is not None:
        log(f'disc roster: built {len(datasets["disc-cards.json"])} cards from {ROSTER_SOURCE}')


# Manage Squad lists long, four middle, two setup, closer. The playing roster
# lists closer, two setup, four middle, long. Keep the card's own RP/CP role.
_BULLPEN_ROLE_ORDER = (7, 5, 6, 1, 2, 3, 4, 0)


def legacy_bullpen(relief):
    return sorted(relief, key=lambda c: c['display_position'] != 'CP')


def bullpen_slots(relief):
    if len(relief) != 8:
        return relief
    ranked = legacy_bullpen(relief)
    if ranked[0]['display_position'] != 'CP':
        # Showdown and capped Events can select from a low-rated pool first.
        best = max(range(8), key=lambda i: ranked[i]['ovr'])
        ranked.insert(0, ranked.pop(best))
    return [ranked[i] for i in (7, 3, 4, 5, 6, 1, 2, 0)]


def showdown_bullpen(run, relief):
    # Draft slots refer to the original selection order. Keep it only while
    # a relief pick can still replace one of those cards.
    draft = run.get('draft', [])
    picks = run.get('picks', [])
    if (isinstance(draft, list) and isinstance(picks, list)
            and any(isinstance(entry, dict) and entry.get('group') == 'relief' for entry in draft[len(picks):])):
        run['draft_relief'] = [c['item_id'] for c in relief]
    else:
        run.pop('draft_relief', None)
    run['squad']['relief'] = [c['item_id'] for c in bullpen_slots(relief)]


def migrate_bullpens(state):
    """Recognize old starter and best-squad orders without changing the roster schema."""
    records = [state, state.get('deleted_squad')]
    saved = state.get('saved_squads')
    if isinstance(saved, dict) and isinstance(saved.get('slots'), list):
        records.extend(saved['slots'])
    if isinstance(state.get('deleted_squads'), list):
        records.extend(state['deleted_squads'])
    h2h = state.get('h2h')
    events = h2h.get('events') if isinstance(h2h, dict) else None
    if isinstance(events, dict):
        records.extend(events.values())
    account = state.get('showdown', {})
    if isinstance(account, dict):
        accounts = [account, account.get('wbc'), account.get('blue_test')]
        if isinstance(account.get('authored'), dict):
            accounts.extend(account['authored'].values())
        for entry in accounts:
            if isinstance(entry, dict):
                records.extend((entry.get('run'), entry.get('roster')))
    catalogue = None
    has_bullpen = False
    for record in records:
        if not isinstance(record, dict):
            continue
        for key in ('squad', 'unlocked_squad'):
            squad = record.get(key)
            if not isinstance(squad, dict) or not isinstance(squad.get('relief'), list) or len(squad['relief']) != 8:
                continue
            has_bullpen = True
            try:
                ids = squad_ids(squad)
            except (IndexError, TypeError):
                continue
            if any(type(item) is not int for item in ids):
                continue
            if catalogue is None:
                catalogue = {card['item_id']: card for card in all_cards()}
            if any(item not in catalogue for item in ids):
                continue
            relief = [catalogue[item] for item in squad['relief']]
            if any(card['display_position'] not in ('CP', 'RP') for card in relief):
                continue
            if legacy_bullpen(relief)[0] is relief[-1]:
                continue
            # Nobody has chosen a closer if the last slot still holds the starter squad's card there and its
            # natural closer is still first, or if a best-first order (Generate) is intact. A better pitcher
            # put last by the player breaks both, so his choice stays.
            starter = state.get('disc_starter')
            starter_order = (isinstance(starter, list) and len(starter) > 21
                             and [relief[0]['uuid'], relief[-1]['uuid']] == [starter[14], starter[21]])
            best_first = (all(a['ovr'] >= b['ovr'] for a, b in zip(relief, relief[1:]))
                          and relief[-1]['ovr'] < relief[0]['ovr'])
            if starter_order:
                # Only the two ends change places. What the player did with the six between them stays.
                squad['relief'] = [c['item_id'] for c in (relief[-1], *relief[1:-1], relief[0])]
            elif best_first:
                if 'draft' in record:
                    showdown_bullpen(record, relief)
                else:
                    squad['relief'] = [c['item_id'] for c in bullpen_slots(relief)]
    # A first run carries the marker into its first save. A read with no
    # complete pen should not otherwise write progress (e.g. a refused trade).
    return has_bullpen


def choose_disc_starter(pool):
    """Pick low-rated Commons and assign them to a complete starter squad."""
    commons = sorted((c for c in pool if c['rarity'] == 'Common'),
                     key=lambda c: (c['ovr'], c['roster_player_id']))
    chosen = []
    names = set()

    def add(card):
        names.add(card['name'])
        chosen.append(card['uuid'])
        return card

    def take(position, count):
        available = [c for c in commons if c['display_position'] == position]
        selected = []
        for card in available:
            if card['name'] not in names:
                selected.append(add(card))
                if len(selected) == count:
                    return selected
        raise ValueError(f'disc starter needs {count} Common {position} players')

    fields = ('C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF')
    lineup = [take(position, 1)[0] for position in fields]
    bench = take('C', 1)
    starters = take('SP', 5)
    relief = bullpen_slots(take('CP', 1) + take('RP', 7))
    needed = set(fields) - {'C'}

    def positions(card):
        return {card['display_position'], *card['display_secondary_positions'].split(',')}

    for _ in range(3):
        available = [c for c in commons if c['is_hitter'] and c['name'] not in names]
        if not available:
            raise ValueError('disc starter needs three flexible Common bench hitters')
        card = max(available, key=lambda c: len(needed & positions(c)))
        needed.difference_update(positions(card))
        bench.append(add(card))
    if needed:
        raise ValueError('disc starter lacks Common backups for ' + ', '.join(sorted(needed)))
    dh = next((c for c in commons if c['is_hitter'] and c['name'] not in names), None)
    if dh is None:
        raise ValueError('disc starter needs a Common designated hitter')
    lineup.append(add(dh))
    lineup.sort(key=lambda c: -(c['contact_right'] + c['power_right']))
    squad = {'lineup': [[c['item_id'], 9 if c is dh else FIELD_NUMBER[c['display_position']]] for c in lineup],
             'bench': [c['item_id'] for c in bench],
             'starters': [c['item_id'] for c in starters], 'relief': [c['item_id'] for c in relief]}
    return chosen, squad


def grant_starting_stubs(state):
    """Give a new player their opening Stubs once, with the starter squad."""
    profile = state.setdefault('profile', {})
    if not profile.get('starting_stubs_granted'):
        profile['stubs'] = profile.get('stubs', 0) + STARTING_STUBS
        profile['starting_stubs_granted'] = True


def load_disc_cards():
    prepare_disc_roster()
    with open(derived_roster_path('disc-cards.json'), encoding='utf-8') as file:
        pool = sorted(json.load(file), key=lambda c: (-c['ovr'], c['name'], c['roster_player_id']))
    starter = load_state(migrate_team=False).get('disc_starter')
    if starter is None:
        starter, _ = choose_disc_starter(pool)
    starter = set(starter)
    owned = [c for c in pool if c['uuid'] in starter]
    if LAYOUT.install and os.path.isdir(CATALOGUE_DIR):
        add_imported_specials(pool)
    return owned, pool


_special_records = {}
_special_art = {}
_import_picture_dir = None


def add_imported_specials(pool):
    global _special_records, _special_art, _import_picture_dir
    module = imported_cards_module()
    catalogue = module.complete_catalogue(CATALOGUE_DIR)
    if catalogue is None:
        return
    folder, site = catalogue
    pictures = module.disc_pictures(LAYOUT.base, LAYOUT.update)
    imported, _special_records, dropped = module.special_cards(
        site, pictures, disc_decoder(), ROSTER_DIRS[ROSTER_SOURCE], LAYOUT.base, LAYOUT.update,
        [team[0] for team in MLB_TEAMS], pool, FIELD_NUMBER, RARITY_ID)
    # Update filenames can identify players even when their images are suppressed.
    available = pictures if UPDATE_DIR == LAYOUT.update else module.disc_pictures(LAYOUT.base, UPDATE_DIR)
    _special_art = {card['item_id']: available[card['item_id']]
                    for card in imported if card['item_id'] in available}
    _import_picture_dir = folder / 'art' / 'img'
    converted = module.convert_cached_pictures(_import_picture_dir)
    if converted:
        print(f'imported card art: converted {converted} cached pictures to WebP')
    pool.extend(imported)
    pool.sort(key=lambda c: (-c['ovr'], c['name'], c['roster_player_id']))
    reasons = ', '.join(f'{count} {reason}' for reason, count in sorted(dropped.items()))
    print(f'imported cards: {len(imported)} matched, {sum(dropped.values())} dropped'
          + (f' ({reasons})' if reasons else ''))


def base_cards():
    """The read-only snapshot collection, best overall first."""
    global _cards, _all_cards
    if _cards is not None:
        return _cards
    if CARD_SOURCE == 'disc':
        _cards, _all_cards = load_disc_cards()
        return _cards
    _cards, _all_cards = [], []
    snap = CATALOGUE_DIR
    days = sorted(os.listdir(snap)) if os.path.isdir(snap) else []
    if not days:
        return _cards
    catalogue = sorted(json.load(open(os.path.join(snap, days[-1], 'items-mlb_card.json'), encoding='utf-8')),
                       key=lambda c: c['uuid'])
    owned = None
    inv = os.path.join(snap, days[-1], 'inventory-owned.json')
    if COLLECTION == 'mine' and os.path.exists(inv):
        owned = {r['uuid']: int(r['qty']) for r in json.load(open(inv, encoding='utf-8'))['items']['mlb_card']}
    players, teams = roster_tables()
    for n, c in enumerate(catalogue):
        player = players.get(c['name'].strip())
        if not player:
            continue
        card = dict(c, item_id=100000 + n, roster_player_id=player['player_id'],
                    # the site writes WAS where the roster has WSH; free agents (FA) stay -1,
                    # which is also the site's own number for them
                    team_id=teams.get({'WAS': 'WSH'}.get(c.get('team_short_name', ''), c.get('team_short_name', '')), -1),
                    quantity=(owned or {}).get(c['uuid'], 1), simulated_ownership=owned is None)
        _all_cards.append(card)
        if owned is None or c['uuid'] in owned:
            _cards.append(card)
    _cards.sort(key=lambda c: (-c['ovr'], c['name']))
    _all_cards.sort(key=lambda c: (-c['ovr'], c['name']))
    return _cards


def cards(state=None):
    """Apply local gains and exchange spends by UUID without modifying the snapshot cache."""
    owned = base_cards()
    if state is None:
        state = load_state()
    gains = state.get('pack_shop', {}).get('gained_cards', {})
    spent = state.get('exchanges', {}).get('spent_cards', {})
    if not gains and not spent:
        return owned
    owned_by_uuid = {c['uuid']: c for c in owned}
    merged = []
    for c in _all_cards:
        card = owned_by_uuid.get(c['uuid'])
        delta = gains.get(c['uuid'], 0) - spent.get(c['uuid'], 0)
        if delta:
            quantity = (card['quantity'] if card else 0) + delta
            if quantity > 0:
                merged.append(dict(c, quantity=quantity))
        elif card is not None:
            merged.append(card)
    return merged


def all_cards():
    base_cards()
    return _all_cards


@lru_cache(maxsize=8)
def read_unlock_setting(path):
    """Use one setting for this Play session, even while the launcher edits the next one."""
    try:
        with open(path, 'rb') as file:
            raw = file.read(4097)
        if len(raw) > 4096:
            return False
        settings = json.loads(raw.decode('utf-8'), object_pairs_hook=tuple)
    except (OSError, ValueError, RecursionError):
        return False
    return (isinstance(settings, tuple) and len(settings) == 1
            and settings[0][0] == 'unlock_all_cards' and settings[0][1] is True)


def unlock_all_cards_enabled():
    return read_unlock_setting(os.path.join(WORK, 'unlock-all-cards.json'))


_playable_cards_cache = None


def playable_cards(state=None):
    """Overlay ownership for play. Purchases, collections and spending still use cards()."""
    if not unlock_all_cards_enabled():
        return cards(state)
    global _playable_cards_cache
    state = load_state() if state is None else state
    base = base_cards()
    catalogue = all_cards()
    gains = state.get('pack_shop', {}).get('gained_cards', {})
    spent = state.get('exchanges', {}).get('spent_cards', {})
    if _playable_cards_cache:
        old_base, old_catalogue, old_gains, old_spent, rows = _playable_cards_cache
        if old_base is base and old_catalogue is catalogue and old_gains == gains and old_spent == spent:
            return rows
    quantities = {card['uuid']: card['quantity'] for card in base}
    rows = []
    for card in catalogue:
        uuid = card['uuid']
        quantity = max(1, quantities.get(uuid, 0) + gains.get(uuid, 0) - spent.get(uuid, 0))
        rows.append(card if card['quantity'] == quantity else dict(card, quantity=quantity))
    _playable_cards_cache = base, catalogue, dict(gains), dict(spent), rows
    return rows


ACTIONSHOT_DIR = os.path.join(LAYOUT.base, 'PS4', 'UI', 'ART', 'ACTIONSHOTS')
# Programme pictures on the disc are <prefix>_<TEAM>_[n_]LAST_FIRST (GUESS from the badge names)
SERIES_SHOT = {'All-Star': 'AS', 'Rookie': 'RC', 'Veteran': 'V', 'Breakout': 'B', '2nd Half Heroes': '2H', 'Postseason': 'P'}
SHOT_TEAM = {'WAS': 'WSH', 'CHW': 'CWS'}
_actionshots = None


def _shot_part(text):
    # what the game does to a roster name for a file name: drop ' , - . ` and spaces, upper case (accents: GUESS)
    import unicodedata
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return ''.join(ch for ch in text if ch not in " '.,-`").upper()


def actionshot_handle(c):
    """The disc picture for a card: its programme picture, else LAST_FIRST, else the generic one.

    The card template draws the picture with ONLINE.UTILS.PLAYER_TEXTURE[card] (case 7 of 0xa1a970): it wants
    BOTH actionshot_handle and actionshot_id on the card element and returns no texture without them (the blank
    pictures of runs 79 to 89). With them it looks in the downloaded-texture cache (empty here) and then loads
    <handle>.TEX from the disc's PS4\\UI\\ART\\ACTIONSHOTS (0xff3540, 0x8ce4d0; 20 slots keyed by actionshot_id;
    a missing file gives ActionGeneric). Study: reports\\online\\proposals\\card-images.md."""
    global _actionshots
    if _actionshots is None:
        try:
            _actionshots = {f[:-4].upper() for f in os.listdir(ACTIONSHOT_DIR) if f.upper().endswith('.TEX')}
        except OSError:
            _actionshots = set()
    first, _, last = c['name'].strip().partition(' ')
    base = _shot_part(last) + '_' + _shot_part(first)
    prefix = SERIES_SHOT.get(c.get('series'))
    if prefix:
        team = SHOT_TEAM.get(c.get('team_short_name', ''), c.get('team_short_name', ''))
        for cand in ['%s_%s_%s' % (prefix, team, base)] + ['%s_%s_%d_%s' % (prefix, team, n, base) for n in range(1, 6)]:
            if cand in _actionshots:
                return cand
    if base in _actionshots:
        return base
    head, _, tail = c['name'].strip().rpartition(' ')          # "Michael A. Taylor" is TAYLOR_MICHAELA on the disc
    alt = _shot_part(tail) + '_' + _shot_part(head)
    # Players the disc names differently (CASTILLO_LUISM ...) are in PS4\CHARACTERS\ASSETNAMES.CSV: for those the
    # game itself swaps the handle for its asset name (0xff3540), whatever is sent here.
    return alt if alt in _actionshots else 'ACTIONGENERIC'


def card_attrs(c, *, parallels=None, **extra):
    first, _, last = c['name'].strip().partition(' ')
    a = {'id': c['item_id'], 'item_id': c['item_id'], 'uuid': c['uuid'], 'team_id': c['team_id'],
         'roster_player_id': c['roster_player_id'], 'rarity_id': RARITY_ID.get(c['rarity'], 0),
         'rank': c['ovr'], 'original_rank': c['ovr'],          # the card reader 0x9c0900 calls the overall "rank"
         'first_name': first, 'last_name': last, 'name': c['name'].strip(), 'display_position': c['display_position'],
         'series': c.get('series', ''), 'quantity': c['quantity']}
    for k in RATINGS:
        a[k] = c[k] if c.get(k) is not None else 0     # always present: the squad screen subtracts them
    # the card picture: the update package's or the website's own art (card_art()), else the disc's action shot
    art = player_art()
    fallback = 'ACTIONGENERIC' if CARD_SOURCE == 'disc' else actionshot_handle(c)
    a['actionshot_handle'], a['actionshot_id'] = art['override'].get(c['item_id'], (fallback, c['item_id']))
    if c.get('imported_special'):
        a['series_texture_name'] = c.get('series_texture_name') or ''
        a['series_year'] = c.get('series_year') or 0
        a['series_name'] = c['series']
        a['set_name'] = c.get('set_name') or ''
    a.update(extra)
    level = parallels.get(c['uuid'], 0) if parallels else 0
    if level:
        a.update(seq_level=level, has_seq=1, sequence='1/1', my_seq_order=1, total_seq=1)
    a['border_style'] = 4 if c['item_id'] in art.get('full_art_ids', ()) else 0
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    return ' '.join('%s="%s"' % (k, esc(v)) for k, v in a.items())


def pick_squad(pool=None):
    """Best card per fielding position, then bench, five starters and eight relievers."""
    pool = playable_cards() if pool is None else pool
    used = set()

    def take(test, count=1):
        out = []
        for c in pool:
            if len(out) == count:
                break
            if c['name'] not in used and test(c):       # one card per person in a squad
                used.add(c['name'])
                out.append(c)
        return out
    lineup = []
    for pos in ('C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF'):
        lineup += take(lambda c, pos=pos: c['display_position'] == pos)
    dh = take(lambda c: c.get('is_hitter'))
    starters = take(lambda c: c['display_position'] == 'SP', 5)
    relief = take(lambda c: c['display_position'] in ('RP', 'CP'), 8)
    bench = take(lambda c: c.get('is_hitter'), 4)      # 9 + 4 + 5 + 8 = 26 players
    return lineup, dh, bench, starters, relief


# THE SAVED SQUAD (state.json "squad"): four groups named as the game names them in its substitution
# requests (table at 0x243e588: starters, lineup, bench, relief). A lineup place is [card id, position
# code]; the other groups are card ids. Made once from pick_squad(), then changed by
# arena_squad.assign_player {item_mlb_player_id, slot, type}, arena_squad.swap_player {slot_from,
# slot_to, type1, type2} and arena_squad.swap_position {slot_from, slot_to}.
# GUESS, not yet seen: slot is the place's index from 0 within its group, in the order we list it.
GROUPS = ('starters', 'lineup', 'bench', 'relief')


def card_by_id(item_id):
    for c in all_cards():
        if c['item_id'] == item_id:
            return c
    return None


def squad_storage_key(key='squad'):
    return 'unlocked_' + key if unlock_all_cards_enabled() else key


def active_saved_squad(state):
    return state.get(squad_storage_key()) or state.get('squad')


def squad_state():
    state = load_state()
    sq = active_saved_squad(state)
    if not sq:
        sq = default_squad()
        if sq['lineup'] and not unlock_all_cards_enabled():
            state['squad'] = sq
            save_state(state)
    return sq


def default_squad(pool=None):
    lineup, dh, bench, starters, relief = pick_squad(pool)
    relief = bullpen_slots(relief)
    order = sorted(lineup + dh, key=lambda c: -(c.get('contact_right', 0) + c.get('power_right', 0)))
    return {'lineup': [[c['item_id'], 9 if c in dh else FIELD_NUMBER.get(c['display_position'], 0)] for c in order],
            'bench': [c['item_id'] for c in bench], 'starters': [c['item_id'] for c in starters],
            'relief': [c['item_id'] for c in relief]}


def playable_ids(state):
    return {c['item_id'] for c in playable_cards(state) if c['quantity'] > 0}


def current_squad(sq=None, *, owned=None):
    """(lineup, dh, bench, starters, relief) as card records; lineup cards carry lineup_pos and come in batting order."""
    if sq is None:
        sq = squad_state()
        state = load_state()
        if 'saved_squads' in state:
            owned = playable_ids(state)

    def lookup(item):
        return card_by_id(item) if owned is None or item in owned else None

    lineup, dh = [], []
    for index, (item_id, pos) in enumerate(sq.get('lineup', [])):
        c = lookup(item_id)
        if c:
            (dh if pos == 9 else lineup).append(dict(c, lineup_pos=pos, lineup_ord=index))
    cards_of = lambda ids: [c for c in (lookup(i) for i in ids) if c]
    return lineup, dh, cards_of(sq.get('bench', [])), cards_of(sq.get('starters', [])), cards_of(sq.get('relief', []))


def squad_ids(sq):
    return [e[0] for e in sq.get('lineup', [])] + sq.get('bench', []) + sq.get('starters', []) + sq.get('relief', [])


def saved_squads(state, default=None):
    return dd_squads.Squads(state, default, saved_roster_ids)


def save_squad_change(state, changed=None):
    damaged = saved_squads(state).damaged
    if changed is None:
        changed = state
    if damaged:
        changed.setdefault('saved_squads_damaged', state['saved_squads'])
        if changed is state:
            del changed['saved_squads']
    save_state(changed)
    if damaged:
        progress_file._say('DD: damaged saved squads set aside. Recovered the active lineup.')


def squad_menu(state, squad):
    squads = saved_squads(state, squad)
    rows = ET.Element('squads', active=str(squads.active), has_curr_szn_squad='0')
    owned = playable_ids(state)
    for index, slot in enumerate(squads.slots):
        roster = current_squad(active_saved_squad(slot), owned=owned)
        everyone = [card for group in roster for card in group]
        ovr = sum(card['ovr'] for card in everyone) // max(1, len(everyone))
        mini_node(rows, 'squad', id=index, index=index, name=squads.name(index), ovr=ovr,
                  is_active=int(index == squads.active), is_season_squad=0, season_name='')
    options = ET.Element('squad_options')
    existing = ET.SubElement(options, 'existing')
    new = ET.SubElement(options, 'new')
    # FRONTEND F442dd0 / F443140: unrestricted generate, duplicate, rename, delete, create.
    mini_node(existing, 'opt', type=1)
    if len(squads.slots) < dd_squads.LIMIT:
        mini_node(existing, 'opt', type=2)
        mini_node(new, 'opt', type=6)
    mini_node(existing, 'opt', type=3)
    if len(squads.slots) > 1:
        mini_node(existing, 'opt', type=4)
    return mini_xml(rows) + mini_xml(options)


def best_fielders(pool):
    """The nine with the highest ratings together, as (card, position), or None if a position stays empty.

    A second position costs three points and loses ties (the rule of Show 21), and nobody plays where he can't."""
    players = {}
    for card in pool:
        if not card.get('is_hitter'):
            continue
        others = {text.strip() for text in str(card.get('display_secondary_positions') or '').split(',')}
        for position, text in SLOT_TEXT.items():
            primary = card['display_position'] == text
            if text != 'DH' and not primary and text not in others:
                continue
            # Equal in all: rather everybody in his main position, then rather the better player in the field than at DH.
            value = card['ovr'] * 100000
            if text != 'DH':
                value += card['ovr'] + (1000 if primary else -300000)
            places = players.setdefault(card['name'], {})
            if position not in places or value > places[position][0]:
                places[position] = value, card
    # Nine places need no more than the nine best players of each.
    needed = {name for position in SLOT_TEXT for name in sorted(
        (name for name in players if position in players[name]), key=lambda name: -players[name][position][0])[:9]}
    chosen = {0: (0, ())}
    for name in (name for name in players if name in needed):
        for filled, (total, nine) in list(chosen.items()):
            for position, (value, card) in players[name].items():
                mask = 1 << position
                if not filled & mask and total + value > chosen.get(filled | mask, (-1,))[0]:
                    chosen[filled | mask] = total + value, (*nine, (card, position))
    return chosen.get(sum(1 << position for position in SLOT_TEXT), (0, None))[1]


def manage_squad(name, params):
    """A rejected action returns the current lineup with success status. The page uses bail_screen."""
    state = load_state()
    roster = active_saved_squad(state) or default_squad(playable_cards(state))

    def best(pool):
        pool = sorted((c for c in pool if c['quantity'] > 0), key=lambda card: -card['ovr'])
        squad = default_squad(pool)
        fielders = best_fielders(pool)
        if fielders:
            # The nine first, then pitchers and bench as in pick_squad: nobody twice, not as batter and pitcher either.
            names = {card['name'] for card, _ in fielders}

            def take(count, test):
                chosen = []
                for card in pool:
                    if len(chosen) < count and test(card) and card['name'] not in names:
                        names.add(card['name'])
                        chosen.append(card)
                return chosen

            squad['lineup'] = [[card['item_id'], position] for card, position in sorted(
                fielders, key=lambda row: -(row[0].get('contact_right', 0) + row[0].get('power_right', 0)))]
            for group, picked in (('starters', take(5, lambda card: card['display_position'] == 'SP')),
                                  ('relief', bullpen_slots(take(8, lambda card: card['display_position'] in ('RP', 'CP')))),
                                  ('bench', take(4, lambda card: card.get('is_hitter')))):
                squad[group] = [card['item_id'] for card in picked]
        _dd_roster_ids(squad)
        return squad

    try:
        query = json.loads(params or '{}')
        if not isinstance(query, dict) or not state.get('arena_team'):
            raise ValueError('Missing squad or team')
        if 'arena_team_id' in query and str(query.pop('arena_team_id')) != str(DD_TEAM_ID):
            raise ValueError('Unknown team')
        squads = saved_squads(state, state.get('squad') or default_squad(cards(state)))
        changed = squads.apply(state, name.split('.')[1], query, lambda: best(cards(state)),
                               lambda: (squad_storage_key(), best(playable_cards(state))))
        selected = active_saved_squad(changed)
        saved_roster_ids(selected)
        reply = main_lineup_reply(changed, selected)
        ET.fromstring(reply)
    except (KeyError, TypeError, ValueError, ET.ParseError):
        return envelope(main_lineup_reply(state, roster)), 'squad unchanged'
    if changed != state:
        save_squad_change(state, changed)
    return envelope(reply), 'squad saved'


def _place(sq, group, slot):
    places = sq.get(group, [])
    return places if 0 <= slot < len(places) else None


def assign_squad_slot(sq, q, *, owned_ids=None):
    group = q.get('type', 'lineup')
    try:
        slot, new_id = int(q.get('slot', -1)), int(q.get('item_mlb_player_id', -1))
    except (TypeError, ValueError):
        slot, new_id = -1, -1
    places = _place(sq, group, slot)
    if places is not None and (owned_ids is None or new_id in owned_ids) and card_by_id(new_id):
        old = places[slot][0] if group == 'lineup' else places[slot]
        # a card that already sits elsewhere in the squad changes places with the one it replaces
        for g in GROUPS:
            for i, e in enumerate(sq.get(g, [])):
                if (e[0] if g == 'lineup' else e) == new_id:
                    if g == 'lineup':
                        e[0] = old
                    else:
                        sq[g][i] = old
        if group == 'lineup':
            places[slot][0] = new_id
        else:
            places[slot] = new_id
        return True
    return False


def squad_assign(params):
    from copy import deepcopy
    state = load_state()
    sq = deepcopy(active_saved_squad(state) or squad_state())
    owned_ids = playable_ids(state)
    if assign_squad_slot(sq, params_of(params), owned_ids=owned_ids):
        state[squad_storage_key()] = sq
        save_squad_change(state)
    return view_lineup(params)


def swap_squad_slots(sq, q):
    g1, g2 = q.get('type1', 'lineup'), q.get('type2', q.get('type1', 'lineup'))
    try:
        a, b = int(q.get('slot_from', -1)), int(q.get('slot_to', -1))
    except (TypeError, ValueError):
        a, b = -1, -1
    p1, p2 = _place(sq, g1, a), _place(sq, g2, b)
    if p1 is not None and p2 is not None:
        get = lambda g, places, i: places[i][0] if g == 'lineup' else places[i]

        def put(g, places, i, v):
            if g == 'lineup':
                places[i][0] = v
            else:
                places[i] = v
        if g1 == g2 == 'lineup' and 'type1' not in q:      # Field: trade positions, keep the batting order.
            p1[a][1], p1[b][1] = p1[b][1], p1[a][1]
        elif g1 == g2 == 'lineup':      # Batting order: each player keeps his position.
            p1[a], p1[b] = p1[b], p1[a]
        else:
            x, y = get(g1, p1, a), get(g2, p2, b)
            put(g1, p1, a, y)
            put(g2, p2, b, x)
        return True
    return False


def squad_swap(params):
    from copy import deepcopy
    state = load_state()
    sq = deepcopy(active_saved_squad(state) or squad_state())
    if swap_squad_slots(sq, params_of(params)):
        state[squad_storage_key()] = sq
        save_squad_change(state)
    return view_lineup(params)


def filter_inventory(params, squad=None, *, state=None, inventory=None):
    # The substitution list of Manage Squad: arena_squad.filter_inventory {"filt_pos":N,"filt_role":R,
    # "filt_type":T,"page":P,"per_page":7} (handler 0xe93fd0: <arena_cards><arena_card .../>..., each card
    # kept as ARENACARD<n>). filt_type 0 = cards whose own position is N, 1 = N among their secondary
    # positions, 2 = out of position; for pitchers (N = 0) filt_role 0 is a starter, 1 a reliever.
    # GUESS: the element's count attributes and which card attributes the list shows.
    q = params_of(params)
    num = lambda k, d: int(q.get(k, d)) if str(q.get(k, d)).lstrip('-').isdigit() else d
    pos, role, kind, page, per_page = num('filt_pos', -1), num('filt_role', -1), num('filt_type', 0), num('page', 0), max(1, num('per_page', 7))
    in_squad = set(squad_ids(squad_state() if squad is None else squad))
    code_of = lambda c: FIELD_NUMBER.get(c['display_position'], 0)
    others_of = lambda c: set(FIELD_NUMBER.get(x.strip(), -1) for x in str(c.get('display_secondary_positions') or '').split(','))
    is_pitcher = lambda c: not c.get('is_hitter')

    def wanted(c):
        if c['item_id'] in in_squad:
            return False
        if pos < 0:
            return True
        if pos == 0:                                   # a pitching place
            if not is_pitcher(c):
                return False
            starter = c['display_position'] == 'SP'
            own = role < 0 or (role == 0) == starter
            return own if kind == 0 else (False if kind == 1 else not own)
        if is_pitcher(c):
            return False
        if pos == 9:                                   # designated hitter: any hitter
            return kind == 0
        own, second = code_of(c) == pos, pos in others_of(c)
        return own if kind == 0 else (second and not own if kind == 1 else not own and not second)
    seen, pool = set(), []
    state = load_state() if state is None else state
    owned = playable_cards(state) if inventory is None else inventory
    for c in owned:
        if wanted(c) and c['name'] not in seen:        # one card per person, the best first
            seen.add(c['name'])
            pool.append(c)
    # Page numbers (study of 2026-11-19, reports\online\proposals\manage-squad-polish.md): the REQUEST's page
    # counts from 0 and is left out when the script's FILT_PAGE is negative; the REPLY's cur_page counts from 1
    # and max_page is the number of pages. The script prints both as sent, enables the arrows with
    # QCOMP[cur_page,!=,1] / QCOMP[cur_page,!=,max_page], and sets FILT_PAGE = cur_page - 1 after every reply.
    # Run 89 sent cur_page 0, so FILT_PAGE became -1 and no page could be turned.
    pages = max(1, -(-len(pool) // per_page))
    page = min(max(page, 0), pages - 1)
    chosen = pool[page * per_page:(page + 1) * per_page]
    # The run 85 crash blamed on extra attributes here was the script's IF_Q_ELSE_INT (see compare_attrs and the
    # emulator fix d61abd60), so a card may carry more than a collection card.
    eligible = 'false' if squad is None else '0'
    parallels = owned_parallel_levels(state, chosen)
    items = ''.join('<arena_card %s/>' % card_attrs(c, parallels=parallels, position=code_of(c), new_position=max(pos, 0), type_id=0, out_of_season=eligible,
                                                    order=page * per_page + i + 1, display_order=page * per_page + i + 1,
                                                    **compare_attrs(c, pos), **squad_card_text(c, pos), **captain_flags(c))
                    for i, c in enumerate(chosen))
    return ('<response><arena_cards count="%d" total="%d">%s</arena_cards><page_stats cur_page="%d" max_page="%d" total="%d" per_page="%d"/></response>'
            % (len(chosen), len(pool), items, page + 1, pages, len(pool), per_page))


def view_item(params):
    # The card view: inventory.view_item {"game_mode_id":6,"item_id":N} (handler 0xb22a50). It wants a
    # <player> element, read by the same all-or-nothing player parser as a squad member (0x9bf200) and
    # the looks reader, with appearance_names / attribute_names on the element itself; kept as
    # DATA_ITEM_PLAYER for the screen. Empty reply: "Starting Pitcher", 0 overall, 100 lbs, Alaska.
    q = params_of(params)
    try:
        c = card_by_id(int(q.get('item_id', -1)))
    except (TypeError, ValueError):
        c = None
    if not c:
        return None
    fields = player_fields(c)
    fields.update(position=FIELD_NUMBER.get(c['display_position'], 0),
                  role={'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7), series_id=0, remaining_time=0,
                  appearance_names='|'.join(f['name'] for f in looks_fields()), attribute_names=RATING_NAMES,
                  stat_names='ENERGY', player_appearances=player_looks(c), player_attributes=player_ratings(c),
                  player_stats='255', is_active='true', type_id=0, has_actionshot='false')
    state = load_state(migrate_team=False)
    uuid = c['uuid']
    owned = next((row for row in playable_cards(state) if row['uuid'] == uuid and row['quantity'] > 0), None)
    if owned is None:
        return '<response><player %s/></response>' % card_attrs(c, **fields)
    if unlock_all_cards_enabled():
        c = owned
    xp = mission_count(parallel_editions(state).get(uuid), 'xp')
    level = parallel_level(xp)
    attrs = card_attrs(c, parallels={uuid: level}, seq_level=level, **fields)
    return f'<response><player {attrs}/>{parallel_item_seq(xp, level)}</response>'


def compare_attrs(c, pos):
    """What the Manage Squad comparison panel reads from a card besides the ratings.

    The screen's script (FRONTEND.PS4) computes, for the card in the squad (stash ORIGINAL) and the card
    under the cursor (REPLACEMENT), things like
        [ONLINE.IF_Q_ELSE_INT[ONLINE.QCOMP[ONLINE.ORIGINAL.IS_OOP,==,1],ONLINE.ORIGINAL.OOP_ARM_ACCURACY,ONLINE.ORIGINAL.ARM_ACCURACY]]
        [ONLINE.SUBINT[ONLINE.ORIGINAL.CONTACT_LEFT,ONLINE.REPLACEMENT.CONTACT_LEFT]]
    and its arithmetic reads a missing operand as a handle: runs 85 and 86 crashed in 0xa3caf0 (cases
    0xc-0xf, the integer operations) as soon as the substitution list was drawn, because is_oop and the
    oop_ values were missing. is_oop is compared with the number 1."""
    own = FIELD_NUMBER.get(c['display_position'], 0)
    others = set(FIELD_NUMBER.get(x.strip(), -1) for x in str(c.get('display_secondary_positions') or '').split(','))
    oop = 0 if (pos in (own, 9) or pos in others or pos < 0 or (own == 0 and pos == 0)) else 1
    val = lambda k: int(c.get(k) or 0)
    worse = lambda k: val(k) * 6 // 10 if oop else val(k)          # GUESS at the out-of-position penalty
    return {'is_oop': oop, 'oop_arm_accuracy': worse('arm_accuracy'), 'oop_blocking': worse('blocking'),
            'oop_fielding_ability': worse('fielding_ability'), 'oop_reaction_time': worse('reaction_time'),
            'role': {'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7)}


SLOT_TEXT = {1: 'C', 2: '1B', 3: '2B', 4: '3B', 5: 'SS', 6: 'LF', 7: 'CF', 8: 'RF', 9: 'DH'}
POSAMT_ORDER = ('SP', 'RP', 'CP', 'C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF', 'DH')


def squad_card_text(c, slot_pos):
    """Text forms the Manage Squad script prints and the client's card routine 0x9e1fa0 reads.

    Only for arena_squad.filter_inventory cards and arena_squad.view_lineup positions. The script prints
    throw_hand / bat_hand raw ("Throws: R"), so they are LETTERS here, while the card view (inventory.view_item,
    0xb22a50) wants numbers and makes the letters itself. display_new_position is what the tabs print
    ("LF" / "Secondary LF"): its absence was the "0" / "Secondary 0" of run 89. sec_positions is a list of
    position codes the card routine uses for is_2nd and the out-of-position penalty."""
    a = {'throw_hand': c.get('throw_hand') if c.get('throw_hand') in ('L', 'R') else 'R',
         'bat_hand': c.get('bat_hand') if c.get('bat_hand') in ('L', 'R', 'S') else 'R',
         'display_new_position': SLOT_TEXT.get(slot_pos, c['display_position'])}
    sec = [FIELD_NUMBER[x.strip()] for x in str(c.get('display_secondary_positions') or '').split(',')
           if FIELD_NUMBER.get(x.strip(), 0) > 0]
    if sec:                                            # left out rather than sent empty
        a['sec_positions'] = ','.join(str(x) for x in sec)
    return a


def rarity_counts(params, squad=None, team=None, *, inventory=None):
    # arena_squad.rarity_counts (0xe964c0 keeps the whole reply as RARITY_COUNTS; the shape is the script's).
    # COUNTS.POSITION[POSAMTIDX].RARITY[0..4].AMOUNT (common ... diamond): the script sets POSAMTIDX 0 for a
    # starter's place, 1 for a reliever's, FILT_POS + 2 (3..11) for C ... DH; index 2 is taken to be the
    # closers (INFERENCE: the game's usual order SP, RP, CP, C ... DH). SQUADS: active (from 0),
    # has_curr_szn_squad, SQUAD rows with name, ovr, is_active, is_season_squad, season_name.
    # SQUAD_OPTIONS.EXISTING / NEW must both exist: an IF_Q_ELSE_INT reads OPT.VCOUNT of both.
    rows = []
    pool = playable_cards() if inventory is None else inventory
    for i, pos in enumerate(POSAMT_ORDER):
        amounts = [0] * 5
        for c in pool:
            if (c.get('is_hitter') if pos == 'DH' else c['display_position'] == pos):
                amounts[RARITY_ID.get(c['rarity'], 0)] += 1
        rows.append('<position id="%d">%s</position>' % (i, ''.join('<rarity id="%d" amount="%d"/>' % (k, n) for k, n in enumerate(amounts))))
    if squad is None and team is None:
        state = load_state()
        if regular_squad_request(params_of(params), reading=True):
            return '<response><counts>%s</counts>%s</response>' % (
                ''.join(rows), squad_menu(state, active_saved_squad(state) or default_squad(pool)))
        team = state.get('arena_team', {})
    elif team is None:
        team = load_state().get('arena_team', {})
    if squad is None:
        squad = squad_state()
    everyone = [c for group in current_squad(squad) for c in group]
    ovr = sum(c['ovr'] for c in everyone) // max(1, len(everyone))
    return ('<response><counts>%s</counts><squads active="0" has_curr_szn_squad="0">'
            '<squad id="0" name="%s" ovr="%d" is_active="1" is_season_squad="0" season_name=""/></squads>'
            '<squad_options><existing/><new/></squad_options></response>' %
            (''.join(rows), escape_mini_attr(team.get('name', 'Squad 1')), ovr))


def squad_ratings(hitters, pitchers):
    # The squad header ("Squad Attributes": Contact, Power, Speed, Defense, Pitching) prints LINEUPS.STATS.CON / PWR /
    # SPD / DEF / PIT as sent; without them run 93 showed stray numbers. Averages of the squad's own ratings (our
    # choice of formula). The sixth number, "Rating Mod", reads a value not yet named.
    avg = lambda cs, *keys: int(sum(sum(c.get(k) or 0 for k in keys) / len(keys) for c in cs) / max(1, len(cs)))
    return dict(con=avg(hitters, 'contact_left', 'contact_right'), pwr=avg(hitters, 'power_left', 'power_right'),
                spd=avg(hitters, 'speed'), def_=avg(hitters, 'fielding_ability'), pit=avg(pitchers, 'ovr'))


def squad_stats(hitters, pitchers):
    ratings = squad_ratings(hitters, pitchers)
    return 'con="{con}" pwr="{pwr}" spd="{spd}" def="{def_}" pit="{pit}"'.format(**ratings)


def view_lineup(params):
    saved = squad_state()
    state = load_state()
    if not regular_squad_request(params_of(params), reading=True):
        squad = current_squad(saved)
        return lineup_reply(squad, state.get('arena_team', {}), captains=captain_report(squad, state),
                            parallels=owned_parallel_levels(state))
    return main_lineup_reply(state, saved)


def main_lineup_reply(state, saved):
    slots = saved_squads(state)
    # A legacy exchange can leave a hole. Keep the ID in its place for a substitution,
    # but never render an unowned catalogue card as a player.
    squad = current_squad(saved, owned=playable_ids(state))
    return lineup_reply(squad, {'name': slots.name(slots.active)}, captains=captain_report(squad, state),
                        parallels=owned_parallel_levels(state), partial=True)


def lineup_reply(squad, team, *, mini=False, captains=None, parallels=None, partial=False):
    lineup, dh, bench, starters, relief = squad
    if not lineup and not partial:
        return None
    order = sorted(lineup + dh, key=lambda c: c.get('lineup_ord', 0))
    rows = lambda cs, group: ''.join(
        '<position %s/>' % card_attrs({k: v for k, v in c.items() if not k.startswith('lineup_')},
                                      parallels=parallels, new_rank=c['ovr'],
                                      position=FIELD_NUMBER.get(c['display_position'], 0),
                                      new_position=c.get('lineup_pos', 0),
                                      order=i + 1, display_order=c.get('lineup_ord', i) + 1, group=group,
                                      **compare_attrs(c, c.get('lineup_pos', FIELD_NUMBER.get(c['display_position'], 0))),
                                      **squad_card_text(c, c.get('lineup_pos', 0)), **captain_flags(c, captains))
        for i, c in enumerate(cs))
    everyone = lineup + dh + bench + starters + relief
    picked = captain_ids(captains)
    ovr = sum(c['ovr'] for c in everyone) // max(1, len(everyone))
    # curr_season_eligible picks the gold "Eligible" label instead of the red "Season ^d0^ Ineligible"; both print
    # season.short_name (run 90 showed "Season 925261104" without it). Study: proposals\home-screen.md section 5.
    inner = ('<arena_lineups name="%s" is_dd="1" is_season_squad="0" has_ineligible_set="0" has_dh="1" capt_pos="%d" capt_pit="%d" curr_season_eligible="1">'
             '<season name="Season 1" short_name="1"/><stats ovr="%d" %s/><lineup>%s</lineup><bench>%s</bench><starters>%s</starters><relief>%s</relief>'
             '</arena_lineups>' % (escape_mini_attr(team.get('name', 'Squad 1')),
                                   picked['position'], picked['pitcher'], ovr, squad_stats(lineup + dh, starters + relief), rows(order, 'lineup'), rows(bench, 'bench'),
                                   rows(starters, 'starters'), rows(relief, 'relief')))
    if mini:
        inner = inner.replace(' curr_season_eligible="1">', ' curr_season_eligible="1" ovr_limit="99">', 1)
    return '<response>%s</response>' % inner


# ---------------------------------------------------------------- Captains
# Study: reports\online\proposals\captains.md. The client side is all requests and UI script:
#   arena_captains.info {is_pitcher, squad_type}   (0xe96c20)  -> CAPTINFO.CAPTAINS.CAPTAIN[i] (Manage Squad, Captains tab)
#   arena_captains.info2 {captain_id}              (0xb23f90)  -> CAPT, the Captain tab of the card view
#   arena_squad.assign_captain {squad_type, item_mlb_player_id = CAPTCARD.id or REPLACEMENT.id}  (0xe96fd0)
#   arena_squad.view_lineup arena_lineups@capt_pos / @capt_pit and arena_team.view arena_team@capt_pos / @capt_pit
#   (0x9d3fa0 parses both per side into the online logic object).
# The site catalogue has no captain rules, so the theme, tiers and boosts below are LOCAL CHOICES: a captain
# boosts the players of his own division, hitting captains the nine hitters of the lineup, pitching captains
# the thirteen pitchers of the staff; more qualifying players reach a higher tier. Boosts are applied by the
# server to the ratings the game plays with (arena_team.view player_attributes).
CAPTAIN_SERIES = 'Captain'
CAPTAIN_LISTS = True        # False: arena_captains.info / info2 answer empty again (the old replies), e.g. if the tab crashes
CAPTAIN_TIERS = {'position': (3, 5, 7), 'pitcher': (4, 7, 10)}     # qualifying players for tiers 1, 2, 3
CAPTAIN_BOOST = (3, 6, 10)                                          # rating points per tier
CAPTAIN_ATTRS = {'position': (('contact_left', 'Contact L'), ('contact_right', 'Contact R'),
                              ('power_left', 'Power L'), ('power_right', 'Power R')),
                 'pitcher': (('hits_per_bf', 'H/9'), ('k_per_bf', 'K/9'), ('bb_per_bf', 'BB/9'),
                             ('pitching_clutch', 'Clutch'))}
CAPTAIN_RATING_CAP = 125
# disc_pitch[6:12] holds stamina, clutch, H/9, HR/9, K/9, BB/9 (same order as the non-disc pitcher block)
CAPTAIN_DISC_PITCH = {'pitching_clutch': 7, 'hits_per_bf': 8, 'hr_per_bf': 9, 'k_per_bf': 10, 'bb_per_bf': 11}
CAPTAIN_DIVISIONS = {'AL East': ('BAL', 'BOS', 'NYY', 'TB', 'TOR'), 'AL Central': ('CHW', 'CWS', 'CLE', 'DET', 'KC', 'MIN'),
                     'AL West': ('HOU', 'LAA', 'OAK', 'SEA', 'TEX'), 'NL East': ('ATL', 'MIA', 'NYM', 'PHI', 'WAS', 'WSH'),
                     'NL Central': ('CHC', 'CIN', 'MIL', 'PIT', 'STL'), 'NL West': ('ARI', 'AZ', 'COL', 'LAD', 'SD', 'SF')}
CAPTAIN_DIVISION_OF = {team: name for name, teams in CAPTAIN_DIVISIONS.items() for team in teams}


def is_captain_card(c):
    return bool(c) and c.get('series') == CAPTAIN_SERIES


def captain_kind(c):
    return 'position' if c.get('is_hitter') else 'pitcher'


def captain_theme(c):
    return CAPTAIN_DIVISION_OF.get(c.get('team_short_name') or '')


def captain_description(c):
    kind, theme = captain_kind(c), captain_theme(c) or 'his division'
    group = 'hitters in your lineup' if kind == 'position' else 'pitchers on your staff'
    attrs = ', '.join(label for _, label in CAPTAIN_ATTRS[kind])
    tiers = '; '.join(f'Tier {i + 1}: {need} {theme} players, +{CAPTAIN_BOOST[i]}'
                      for i, need in enumerate(CAPTAIN_TIERS[kind]))
    return f'{"Hitting" if kind == "position" else "Pitching"} Captain. Boosts {attrs} of {theme} {group}. {tiers}.'


def captain_assignments(state=None):
    """{'position': card or None, 'pitcher': card or None} for the main squad; stale picks drop out."""
    state = load_state() if state is None else state
    saved = state.get(squad_storage_key('captains'), state.get('captains'))
    saved = saved if isinstance(saved, dict) else {}
    owned = {c['item_id']: c for c in playable_cards(state) if c['quantity'] > 0}
    picks = {}
    for kind in ('position', 'pitcher'):
        c = owned.get(saved.get(kind))
        picks[kind] = c if is_captain_card(c) and captain_kind(c) == kind else None
    return picks


def captain_side(squad, kind):
    lineup, dh, bench, starters, relief = squad
    return lineup + dh if kind == 'position' else starters + relief


def captain_status(c, squad):
    """How far captain c gets with this squad: qualifying ids, count, tier and whether he is in the squad."""
    kind, theme = captain_kind(c), captain_theme(c)
    side = captain_side(squad, kind)
    in_squad = any(m['item_id'] == c['item_id'] for group in squad for m in group)
    qualifying = [m['item_id'] for m in side if theme and captain_theme(m) == theme]
    count = len(qualifying) + (0 if c['item_id'] in qualifying else 1)     # the captain counts once
    tier = sum(count >= need for need in CAPTAIN_TIERS[kind])
    return {'kind': kind, 'theme': theme, 'qualifying': qualifying, 'count': count, 'tier': tier,
            'in_squad': in_squad, 'boost': CAPTAIN_BOOST[tier - 1] if tier else 0}


def captain_report(squad=None, state=None):
    """Active captains of the main squad: {kind: (card, status)}; a captain outside the squad gives no boost."""
    state = load_state() if state is None else state
    squad = current_squad(active_saved_squad(state) or None) if squad is None else squad
    report = {}
    for kind, c in captain_assignments(state).items():
        if c is not None:
            report[kind] = (c, captain_status(c, squad))
    return report


def captain_boosts(report):
    """{item_id: {rating: points}} for the players an active captain boosts."""
    boosts = {}
    for kind, (c, status) in (report or {}).items():
        if status['in_squad'] and status['tier']:
            for item_id in status['qualifying']:
                for key, _ in CAPTAIN_ATTRS[kind]:
                    boosts.setdefault(item_id, {})[key] = boosts.get(item_id, {}).get(key, 0) + status['boost']
    return boosts


def boosted_card(c, boost):
    """A copy of card c with captain points added to the ratings the game plays with."""
    if not boost:
        return c
    c = dict(c)
    native = list(c['disc_pitch']) if c.get('disc_pitch') is not None else None
    for key, points in boost.items():
        c[key] = min(CAPTAIN_RATING_CAP, int(c.get(key) or 0) + points)
        if native is not None and key in CAPTAIN_DISC_PITCH and len(native) > CAPTAIN_DISC_PITCH[key]:
            index = CAPTAIN_DISC_PITCH[key]
            native[index] = min(CAPTAIN_RATING_CAP, int(native[index] or 0) + points)
    if native is not None:
        c['disc_pitch'] = native
    return c


def captain_flags(c, report=None):
    """Card attributes for captain state. Empty for a card that is neither a captain nor boosted, so those rows
    stay exactly as before. captain = the card is a Captain card; captained = an active captain boosts it."""
    flags = {}
    if is_captain_card(c):
        flags.update(captain=1, cpt_name=f'{captain_theme(c) or "Captain"}', cpt_texture='')
    if c['item_id'] in captain_boosts(report):
        flags['captained'] = 1
    return flags


def captain_ids(report):
    pick = lambda kind: (report or {}).get(kind, (None,))[0]
    return {kind: pick(kind)['item_id'] if pick(kind) else 0 for kind in ('position', 'pitcher')}


def captain_tiers_xml(kind, status):
    # CaptainTierBoosts reads req_str[0] (UI hash 0xdf011103) for each tier's fraction and checkbox.
    # The checkbox marks a met requirement, including in an unassigned Captain's preview.
    count = status['count']
    tiers = ''.join(
        '<attr_boosts tier="%d" required="%d" boost="%d" is_active="%d">%s'
        '<req_str progress="%d" desc="%d" active="%d"/></attr_boosts>'
        % (i + 1, need, CAPTAIN_BOOST[i], int(status['tier'] == i + 1),
           ''.join('<attr_boost name="%s" value="%d"/>' % (label, CAPTAIN_BOOST[i]) for _, label in CAPTAIN_ATTRS[kind]),
           count, need, int(count >= need))
        for i, need in enumerate(CAPTAIN_TIERS[kind]))
    current = ''.join('<attr_boost name="%s" value="%d"/>' % (label, status['boost'] if status['tier'] else -1)
                      for _, label in CAPTAIN_ATTRS[kind])
    return '<boost_tiers>%s</boost_tiers><boosts>%s</boosts>' % (tiers, current)


def captain_row(tag, c, status, active, *, parallels=None):
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    kind = status['kind']
    pos = FIELD_NUMBER.get(c['display_position'], 0)
    attrs = card_attrs(c, parallels=parallels, type_id=0, position=pos, new_position=pos, is_live_set=0, captain=1, captained=0,
                       cpt_name=status['theme'] or 'Captain', cpt_texture='', is_active=int(active),
                       cur_boost=status['tier'], in_squad=int(status['in_squad']), is_pitcher=int(kind == 'pitcher'),
                       qualifying=status['count'], required=CAPTAIN_TIERS[kind][min(status['tier'], 2)],
                       boost=status['boost'], captain_type='Hitting' if kind == 'position' else 'Pitching',
                       has_rank_change=0, has_matchup=0, has_augment=0, seq_level=0,
                       **compare_attrs(c, pos), **squad_card_text(c, pos))
    return '<%s %s desc="%s">%s</%s>' % (tag, attrs, esc(captain_description(c)), captain_tiers_xml(kind, status), tag)


def captains_info(params):
    """arena_captains.info: the owned Captain cards of one kind for the Captains tab of Manage Squad."""
    q = params_of(params)
    if not isinstance(q, dict) or str(q.get('squad_type', 0)) != '0':
        return None
    kind = 'pitcher' if str(q.get('is_pitcher', 0)) == '1' else 'position'
    state = load_state()
    squad = current_squad(active_saved_squad(state) or None)
    picked = captain_ids(captain_report(squad, state))[kind]
    seen, rows = set(), []
    owned = playable_cards(state)
    parallels = owned_parallel_levels(state, owned)
    for c in owned:
        if c['quantity'] > 0 and is_captain_card(c) and captain_kind(c) == kind and c['item_id'] not in seen:
            seen.add(c['item_id'])
            rows.append(captain_row('captain', c, captain_status(c, squad), c['item_id'] == picked,
                                    parallels=parallels))
    return '<response><captains>%s</captains></response>' % ''.join(rows) if rows else None


def captains_info2(params):
    """arena_captains.info2 {captain_id}: the Captain tab of the card view; nothing for other cards (as before)."""
    q = params_of(params)
    try:
        c = card_by_id(int(q.get('captain_id', -1)))
    except (AttributeError, TypeError, ValueError):
        c = None
    if not is_captain_card(c):
        return None
    state = load_state()
    squad = current_squad(active_saved_squad(state) or None)
    picked = captain_ids(captain_report(squad, state))[captain_kind(c)]
    return '<response>%s</response>' % captain_row('captain', c, captain_status(c, squad), c['item_id'] == picked,
                                                     parallels=owned_parallel_levels(state))


def assign_captain(params):
    """arena_squad.assign_captain {squad_type, item_mlb_player_id}: assigns the card as captain of its kind;
    sending the current captain again unassigns him (the menu offers Assign / Unassign on the same card)."""
    q = params_of(params)
    if not isinstance(q, dict) or str(q.get('squad_type', 0)) != '0':
        return envelope(status=1, message='Captains can be set for the main squad only.'), 'refused'
    try:
        item_id = int(q.get('item_mlb_player_id', -1))
    except (TypeError, ValueError):
        item_id = -1
    state = load_state()
    picks = captain_assignments(state)
    saved = {kind: c['item_id'] if c else 0 for kind, c in picks.items()}
    if item_id <= 0:
        saved = {'position': 0, 'pitcher': 0}
    else:
        c = next((x for x in playable_cards(state) if x['item_id'] == item_id and x['quantity'] > 0), None)
        if not is_captain_card(c):
            return envelope(status=1, message='That card is not one of your Captains.'), 'refused'
        kind = captain_kind(c)
        saved[kind] = 0 if saved[kind] == item_id else item_id
    state[squad_storage_key('captains')] = saved
    save_squad_change(state)
    return envelope(view_lineup(params) or '<response/>'), 'made'


def captain_reply(name, params):
    if name.startswith('arena_captains.') and not CAPTAIN_LISTS:
        return None
    if name == 'arena_captains.info':
        inner = captains_info(params)
    elif name == 'arena_captains.info2':
        inner = captains_info2(params)
    elif name == 'arena_squad.assign_captain':
        return assign_captain(params)
    else:
        return None
    return (envelope(inner), 'made') if inner else None


def loading_captains(report):
    """captains_home / captains_away content for one side (the Captain_Boost_Panel of the loading screen)."""
    attrs, children = {}, []
    for kind, role in (('pitcher', 'pitcher'), ('position', 'position')):
        c, status = (report or {}).get(kind, (None, None))
        active = c is not None and status['in_squad']
        attrs['has_' + role] = int(active)
        if active:
            name = c['name'].strip().replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
            values = ''.join('<attr_boost name="%s" value="%d"/>' % (label, status['boost'] if status['tier'] else -1)
                             for _, label in CAPTAIN_ATTRS[kind])
            children.append(f'<{role} name="{name}" boost="{status["tier"]}"><boosts>{values}</boosts></{role}>')
        else:
            children.append(f'<{role} name="" boost="0"><boosts>' + '<attr_boost name="" value="-1"/>' * 4
                            + f'</boosts></{role}>')
    return attrs, ''.join(children)


# ---------------------------------------------------------------- Showdown
# Wire layouts and handler offsets: reports/online/proposals/showdown.md.
from contextvars import ContextVar

SHOWDOWN_RAID_ID = 7001
SHOWDOWN_BLUE_TEST = True
SHOWDOWN_BLUE_RAID_ID = 7002
SHOWDOWN_WBC_RAID_ID = 7003
SHOWDOWN_NAME = 'STARTER'
SHOWDOWN_DESCRIPTION = ('Draft a squad, win short rallies, and earn upgrades for the final score chase. '
                        'This introduction takes its inspiration from the 2022 Cy Young winners, '
                        'Justin Verlander and Sandy Alcantara.')
SHOWDOWN_FEE = 0
SHOWDOWN_UPGRADES = True
SHOWDOWN_CHOICES = 4
SHOWDOWN_BATTER_POOLS = ('Diamond', 'Moonshot', '99 OVR', 'Charisma', 'Kaiju', 'Pirates',
                         'Program or Event', 'Clemente Award', 'Program', 'Incognito', 'Future Stars',
                         'Welcome to My Show')
# Welcome to My Show 2 is a Future Stars choice pack (514011). Its hitters stand in
# for the Future Stars board's last-tile "Diamond Welcome to My Show Batter".
SHOWDOWN_WTMS_BATTERS = frozenset((56610, 56580, 56614, 56600, 56599, 56603, 56596))
# Career Tribute tiles 6 and 7 and the Final add 1-player Career Tribute packs. A disc
# without Signature or Prime cards gets the same count of 1-Diamond packs instead.
SHOWDOWN_PACK_FALLBACK = 510065
SHOWDOWN_ROUNDS = (
    ('lineup', ('C',)),
    ('lineup', ('SS',)),
    ('starters', ('SP',)),
    ('relief', ('RP', 'CP')),
    ('lineup', ('CF',)),
    ('lineup', ('1B',)),
    ('lineup', ('2B',)),
    ('lineup', ('RF',)),
    ('perk', ()),
    ('perk', ()),
)


class ShowdownMoment(NamedTuple):
    identifier: int
    kind: int
    name: str
    art: str
    opponent: int
    cpu_score: int
    outs: int
    banked_runs: int
    difficulty: str
    ends_run_on_loss: bool
    stubs: int = 0
    xp: int = 0
    batter_upgrade: bool = False
    perk_rarity: str | None = None
    second_base: int | None = None
    batter_pool: str | None = None
    pack_rewards: dict | None = None


# Locally authored score chases. Types 3 and 4 use the native Showdown outs
# evaluator without depending on an unverified ordinary-Moments stat binder.
SHOWDOWN_DIFFICULTIES = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')
SHOWDOWN_LEGACY_MOMENTS = (
    ShowdownMoment(7101, 3, 'Opening Rally', 'MOM_STARTERPROGRAM_BKG', 0, 0, 3, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7102, 3, 'One Run Down', 'MOM_STARTERPROGRAM_BKG', 1, 1, 3, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7103, 3, 'Keep the Rally Going', 'MOM_STARTERPROGRAM_BKG', 2, 2, 6, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7104, 4, 'Final Showdown', 'BKG_SHOWDOWN_BOSS', 0, 4, 9, 0,
                   difficulty='Rookie', ends_run_on_loss=True, stubs=300, xp=500),
)
SHOWDOWN_NINTH_INNING_MOMENTS = (
    SHOWDOWN_LEGACY_MOMENTS[0]._replace(stubs=100, batter_upgrade=True, perk_rarity='Diamond'),
    SHOWDOWN_LEGACY_MOMENTS[1]._replace(stubs=75, batter_upgrade=True, perk_rarity='Gold'),
    SHOWDOWN_LEGACY_MOMENTS[3],
)
SHOWDOWN_MOMENTS = (
    SHOWDOWN_NINTH_INNING_MOMENTS[0]._replace(second_base=8),
    SHOWDOWN_NINTH_INNING_MOMENTS[1]._replace(second_base=8),
    SHOWDOWN_NINTH_INNING_MOMENTS[-1],
)
# The client recap asks for the previous tile after a nonterminal attempt.
# Keep that position backed by a valid, settled mission on every diagnostic.
SHOWDOWN_BLUE_RECAP = SHOWDOWN_NINTH_INNING_MOMENTS[0]._replace(
    identifier=7190, name='Recap marker', stubs=0, banked_runs=0,
    batter_upgrade=False, perk_rarity=None, ends_run_on_loss=False)
SHOWDOWN_BLUE_CASES = (
    # Batting WINS has no valid enum. Keep T0 on the same in-play run stat as T1.
    (0, 'R', 'team'),
    (1, 'R', 'team'),
    (2, 'R', 'leadoff'),
    (3, None, None),  # Known raid-outs control, with the shipped start situation.
)
SHOWDOWN_BLUE_MOMENTS = tuple(
    SHOWDOWN_BLUE_RECAP._replace(
        identifier=7191 + i, kind=kind,
        name=f'Blue Test {i + 1}/4 - T{kind} {field or "raid outs"}'
             + (' (leadoff)' if actor == 'leadoff' else ''))
    for i, (kind, field, actor) in enumerate(SHOWDOWN_BLUE_CASES)
)
# CRaidProgressView_StashRaidData (0xc83e6f) requires a type-4
# mission to populate the final panel even when the run is diagnostic.
SHOWDOWN_BLUE_FINAL = SHOWDOWN_MOMENTS[-1]._replace(
    identifier=7195, name='Final panel reference (locked)', stubs=0, xp=0)
# Local XML name with the exact hash the native Rewards reader compares
# at 0xa60952. The client sums it for completed moments at 0xa65faf.
SHOWDOWN_RUNS_ATTR = 'boss_runs3_mdORt'
# The game's last campaign message on this connection: which campaigns there are, and the last gate of each. Never answered,
# because the answer would write over the player's own record.
CAMPAIGN_EVENT = ContextVar('campaign_event', default='')
CHALLENGE_DISPLAY = ContextVar('challenge_display', default=None)
# The native situation request has no team or mission identifiers. The
# asyncio service connection scopes it to the current Showdown screen flow.
SHOWDOWN_SITUATION_RUN = ContextVar('showdown_situation_run', default=None)
SHOWDOWN_OPPONENT = ContextVar('showdown_opponent', default=None)
SHOWDOWN_BLUE_GAME = ContextVar('showdown_blue_game', default=False)


class ShowdownRefusal(ValueError):
    pass


def validate_showdown_content(rows, programs, moments, revision, invalid, *, multiple=False,
                              full_boards=False, missions=None, affinity=None, tile_packs=False):
    if not isinstance(rows, list) or not rows or (not multiple and len(rows) != 1):
        raise invalid('showdowns.json needs authored raids')
    raids = {}
    used = set(moments) | {node.identifier for node in (*SHOWDOWN_LEGACY_MOMENTS, *showdown_blue_order(0))}
    fields = {'id', 'name', 'description', 'cover', 'rounds', 'boss_roster_id', 'program_credit', 'moments'}
    full_fields = fields | {'entry_fee', 'draft_batters', 'draft_pool', 'boss_series', 'affinity_credit'}
    direct_goals = set()
    for row in rows:
        full = full_boards and isinstance(row, dict) and 'entry_fee' in row
        if (not content_record(row, full_fields if full else fields) or not content_positive(row['id'])
                or row['id'] in raids or row['id'] in (SHOWDOWN_RAID_ID, SHOWDOWN_BLUE_RAID_ID)):
            raise invalid('showdowns.json needs complete fields and unique authored raid ids')
        validate_showdown_definition(row, used, invalid, full=full, tile_packs=full and tile_packs)
        only_program = 732001 if row['id'] == SHOWDOWN_WBC_RAID_ID else None
        link = row['program_credit']
        if full and (link is None or isinstance(link, dict) and 'mission_id' in link):
            if link is not None:
                validate_final_program_credit(link, programs, missions, direct_goals, invalid)
            credit = row['affinity_credit']
            if credit is not None:
                if (link is not None or not content_record(credit, {'program_ids', 'points'})
                        or not content_positive(credit['points']) or not isinstance(credit['program_ids'], list)
                        or not credit['program_ids'] or any(not content_positive(pid) or pid not in affinity
                                                            for pid in credit['program_ids'])
                        or len(set(credit['program_ids'])) != len(credit['program_ids'])):
                    raise invalid('showdowns.json needs distinct Team Affinity programs and positive TA')
        else:
            if full and row['affinity_credit'] is not None:
                raise invalid('showdowns.json needs one kind of program credit per board')
            validate_linked_credit(link, programs, invalid, 'showdowns.json', only_program=only_program)
        raids[row['id']] = dict(row, revision=revision)
    if SHOWDOWN_WBC_RAID_ID not in raids:
        raise invalid('showdowns.json needs WBC raid id 7003')
    if full_boards and direct_goals != {mid for mid, mission in missions.items()
                                        if mission['evaluator'] == 'showdown_final'}:
        raise invalid('showdowns.json needs a board for every Showdown Final program task')
    return raids


def validate_final_program_credit(link, programs, missions, used, invalid):
    if (not content_record(link, {'program_id', 'mission_id'})
            or not all(content_positive(value) for value in link.values())):
        raise invalid('showdowns.json needs a specific program and Showdown Final task')
    program = programs.get(link['program_id'])
    mid = link['mission_id']
    if (not program or not program.get('parallel_goals') or mid in used
            or missions.get(mid, {}).get('evaluator') != 'showdown_final'
            or not any(goal['mission_id'] == mid for stage in program['stages'] for goal in stage['goals'])):
        raise invalid('showdowns.json needs a unique Showdown Final task in its owning program')
    used.add(mid)


def validate_showdown_definition(row, used, invalid, *, full=False, tile_packs=False):
    if (not all(content_text(row[field]) for field in ('name', 'description'))
            or not isinstance(row['cover'], str) or not re.fullmatch(r'[A-Z0-9_]+', row['cover'])):
        raise invalid('showdowns.json needs XML-safe text and a bare cover texture key')
    if not (full and row['boss_roster_id'] is None) and not content_positive(row['boss_roster_id']):
        raise invalid('showdowns.json needs a positive boss roster id')
    rounds = row['rounds']
    if not isinstance(rounds, list) or not 1 <= len(rounds) <= len(SHOWDOWN_ROUNDS):
        raise invalid('showdowns.json needs one to ten draft rounds')
    for entry in rounds:
        if (not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str)
                or not isinstance(entry[1], list) or any(not isinstance(pos, str) for pos in entry[1])
                or (entry[0], tuple(entry[1])) not in SHOWDOWN_ROUNDS):
            raise invalid('showdowns.json draft round must use a supported roster or perk slot')
    if full and (not content_positive(row['entry_fee'])
                 or type(row['draft_batters']) is not int
                 or not 0 <= row['draft_batters'] <= sum(group == 'lineup' for group, _ in rounds)
                 or row['draft_pool'] not in SHOWDOWN_BATTER_POOLS
                 or row['boss_series'] is not None and not content_text(row['boss_series'])):
        raise invalid('showdowns.json needs a positive entry fee and a supported draft pool')
    nodes = row['moments']
    if not isinstance(nodes, list) or not 2 <= len(nodes) <= (8 if full else 2):
        raise invalid('showdowns.json needs a rally and a matching type-4 final')
    fields = set(ShowdownMoment._fields)
    if not full:
        fields.remove('batter_pool')
    if not tile_packs:
        fields.remove('pack_rewards')
    for index, node in enumerate(nodes):
        kind = 4 if index == len(nodes) - 1 else 3
        if (not content_record(node, fields)
                or type(node['kind']) is not int or node['kind'] != kind):
            raise invalid('showdowns.json needs a type-3 rally followed by a complete type-4 final')
        if not content_positive(node['identifier']) or node['identifier'] in used:
            raise invalid('showdowns.json Moment ids must be unique')
        used.add(node['identifier'])
        if (not content_text(node['name']) or not isinstance(node['art'], str)
                or not re.fullmatch(r'[A-Z0-9_]+', node['art']) or node['difficulty'] not in SHOWDOWN_DIFFICULTIES):
            raise invalid('showdowns.json Moment text, art or difficulty is invalid')
        bounds = {'opponent': (0, len(MLB_TEAMS) - 1), 'cpu_score': (0, 99), 'outs': (1, 27),
                  'banked_runs': (0, (99 if full else 9) if kind == 3 else 0),
                  'stubs': (0, 0x7fffffff), 'xp': (0, 0x7fffffff)}
        for key, (low, high) in bounds.items():
            if type(node[key]) is not int or not low <= node[key] <= high:
                raise invalid(f'showdowns.json Moment {key} is out of bounds')
        second = node['second_base']
        if (second is not None and (type(second) is not int or not 1 <= second <= 8)
                or type(node['ends_run_on_loss']) is not bool or type(node['batter_upgrade']) is not bool
                or (node['perk_rarity'] is not None and node['perk_rarity'] not in ('Bronze', 'Gold', 'Diamond'))):
            raise invalid('showdowns.json Moment runners, failure action or upgrade is invalid')
        if full and (not node['ends_run_on_loss']
                     or node['batter_upgrade'] != (kind == 3)
                     or (node['perk_rarity'] is not None) != (kind == 3)
                     or (kind == 3 and node['batter_pool'] not in SHOWDOWN_BATTER_POOLS)
                     or (kind == 4 and node['batter_pool'] is not None)):
            raise invalid('showdowns.json elimination rounds need a hitter and perk pick before the Final')
        packs = node.get('pack_rewards')
        if packs is not None and (not content_record(packs, {'pack_id', 'quantity'})
                                  or packs['pack_id'] not in SHOP_PACKS or SHOP_PACKS[packs['pack_id']].cost
                                  or type(packs['quantity']) is not int or not 1 <= packs['quantity'] <= 10):
            raise invalid('showdowns.json pack rewards need a reward-only pack and 1-10 copies')
    if full and sum(node['banked_runs'] for node in nodes[:-1]) >= nodes[-1]['cpu_score']:
        raise invalid('showdowns.json Final must require at least one run with a full bank')


def showdown_is_blue(run):
    return bool(run and run.get('track') == 'blue_test')


def showdown_blue_order(candidate):
    others = SHOWDOWN_BLUE_MOMENTS[candidate:] + SHOWDOWN_BLUE_MOMENTS[:candidate]
    return (SHOWDOWN_BLUE_RECAP,) + others + (SHOWDOWN_BLUE_FINAL,)


def showdown_raid_id(run):
    if run and run.get('definition'):
        return run['definition']['id']
    return SHOWDOWN_BLUE_RAID_ID if showdown_is_blue(run) else SHOWDOWN_RAID_ID


def showdown_moments(run=None):
    if showdown_is_blue(run):
        return showdown_blue_order(run['candidate'])
    track = run.get('track') if run else 'starter_runner'
    if run and run.get('definition'):
        return tuple(ShowdownMoment(**node) for node in run['definition']['moments'])
    if track == 'starter_runner':
        return SHOWDOWN_MOMENTS
    if track == 'starter':
        return SHOWDOWN_NINTH_INNING_MOMENTS
    return SHOWDOWN_LEGACY_MOMENTS


def showdown_initial_rounds(run):
    # Runs created before the ten-round draft keep their persisted offers.
    return run.get('initial_rounds', 5) if run else len(SHOWDOWN_ROUNDS)


def showdown_ready(run):
    # Reward rounds stop entry to the next moment without hiding the hub.
    return bool(run and run['paid'] and len(run['picks']) >= showdown_initial_rounds(run))


def showdown_draft_pending(run):
    return bool(run and run['paid'] and len(run['picks']) < len(run['draft']))


def showdown_terminal(run):
    results = run.get('moment_results', []) if run else []
    if showdown_is_blue(run):
        return 3 if len(results) > 1 else None
    if run and run.get('eliminated'):
        return 4
    if len(results) == len(showdown_moments(run)):
        return 3 if results[-1] else 4
    return None


def showdown_progress(parent, run=None):
    ready = showdown_ready(run)
    terminal = showdown_terminal(run)
    state = terminal or (2 if ready else 1 if run else 0)
    perks = run.get('equipped_perks', [run['perk']] if run.get('perk') else []) if run else []
    progress = mini_node(parent, 'RaidProgress', State=state, TeamId=run['id'] if run else '',
                         PlayerIds=str(ACCOUNT_ID) if run else '', EquippedPerks=','.join(map(str, perks)))
    items = ET.SubElement(progress, 'items')
    for perk in perks:
        items.append(showdown_perk(perk))
    data = ET.SubElement(progress, 'Data')
    results = run.get('moment_results', []) if run else []
    for index, moment in enumerate(showdown_moments(run)):
        node_state = 4
        if index < len(results):
            node_state = int(results[index])
        elif index == len(results) and ready and terminal is None:
            # State 7 triggers an automatic loss on Continue. A pending
            # attempt from before the elimination rule can be retried first.
            unfinished = run.get('pending_moment') == index and run.get('pending_loss_on_resume')
            node_state = 7 if unfinished else 3
        mini_node(data, 'Node', State=node_state, MomentId=moment.identifier)


def showdown_catalogue(run=None, diagnostic=None, *, authored=None):
    response = ET.Element('response')
    available = ET.SubElement(response, 'AvailableRaids')
    in_progress = ET.SubElement(response, 'InProgressRaids')
    entries = [(run, SHOWDOWN_RAID_ID, SHOWDOWN_NAME, SHOWDOWN_DESCRIPTION, showdown_moments)]
    if SHOWDOWN_BLUE_TEST:
        diagnostic = diagnostic or {}
        case = diagnostic.get('next', 0)
        label = SHOWDOWN_BLUE_MOMENTS[case].name
        description = 'Practice a diagnostic chase. Forfeit to move on. This entry awards no prizes.'
        entries.append((diagnostic.get('run'), SHOWDOWN_BLUE_RAID_ID, label, description,
                        lambda run: showdown_blue_order(case)))
    active_runs = {raid_id: saved['run'] for raid_id, saved in showdown_authored_accounts(authored or {})
                   if saved.get('run') and showdown_terminal(saved['run']) is None}
    definitions = dict(active_title_content().showdowns)
    definitions.update((raid_id, run['definition']) for raid_id, run in active_runs.items())
    east_cover_in_use = any(definition['cover'] == 'SHOWDOWN_TA1_EAST' for definition in definitions.values())
    for raid_id, definition in definitions.items():
        if 'entry_fee' not in definition:
            continue
        showdown_catalogue_authored(available, in_progress, active_runs.get(raid_id), definition)
    for run, raid_id, label, description, moments in entries:
        active_run = run if showdown_terminal(run) is None else None
        # Continue is the progress screen. The available entry's Start Draft
        # flow can recover the saved offers and initial draft counter.
        resumable = showdown_ready(active_run)
        if showdown_is_blue(active_run):
            label = SHOWDOWN_BLUE_MOMENTS[active_run['candidate']].name
        cover = 'BKG_SHOWDOWN' if raid_id == SHOWDOWN_BLUE_RAID_ID and east_cover_in_use else None
        showdown_catalogue_raid(in_progress if resumable else available, active_run, raid_id,
                               label, description, moments(active_run), include_progress=resumable, cover=cover)
    for raid_id, definition in definitions.items():
        if 'entry_fee' not in definition:
            showdown_catalogue_authored(available, in_progress, active_runs.get(raid_id), definition)
    return mini_xml(response)


UNTITLED_SHOWDOWN_COVERS = {'PRO_FINEST'}       # a pattern without a title, also in the 1.21 update


def showdown_page_text(definition):
    """(cover, description). The game shows a Showdown's name only as part of its cover picture. Most covers came
    with the 1.21 update; without them the same stand-in is on every tile, so the text starts with the name."""
    cover, description = authored_texture(definition['cover']), definition['description']
    if not cover or cover in UNTITLED_SHOWDOWN_COVERS:
        description = f"{definition['name'].removesuffix(' Showdown')}: {description}"
    return cover or 'BKG_SHOWDOWN_BOSS', description


def showdown_catalogue_authored(available, in_progress, run, definition):
    resumable = showdown_ready(run)
    moments = tuple(ShowdownMoment(**node) for node in definition['moments'])
    cover, description = showdown_page_text(definition)
    showdown_catalogue_raid(in_progress if resumable else available, run, definition['id'],
                           definition['name'], description, moments,
                           include_progress=resumable, cover=cover, definition=definition)


def showdown_catalogue_raid(parent, run, raid_id, label, description, moments, *, include_progress,
                            cover=None, definition=None):
    # The diagnostic entry gets another stock cover: with the Starter's it was
    # taken for a duplicate on the select screen (run 114).
    if cover is None:
        cover = 'SHOWDOWN_TA1_EAST' if raid_id == SHOWDOWN_BLUE_RAID_ID else 'SHOWDOWN_STARTER'
    raid = mini_node(parent, 'Raid', Id=raid_id, Name=label, Description=description,
                     CoverTexture=cover, Timed='false', TimeText='', IsCoop='false',
                     EntryPrice=(definition or {}).get('entry_fee', SHOWDOWN_FEE), DraftData='{}')
    for index, moment in enumerate(moments):
        node = mini_node(raid, 'Node', type=moment.kind,
                         fail='true' if moment.ends_run_on_loss else 'false')
        rewards = mini_node(node, 'Rewards', stubs=moment.stubs, xp=moment.xp, item_quantity=0,
                            **{SHOWDOWN_RUNS_ATTR: moment.banked_runs})
        ET.SubElement(rewards, 'PlayerItems')
        upgrades = ET.SubElement(rewards, 'RaidItems')
        for entry in showdown_upgrade_options(run, index, moment):
            mini_node(upgrades, 'item', **entry['reward'])
    if include_progress:
        showdown_progress(raid, run)


def showdown_local_perks(source):
    # Retail Gold and Diamond definitions are absent from the local dump.
    # Keep the native stat IDs and art. Give each offline tier stronger bonuses
    # and separate IDs so tiered picks remain usable after saving the draft.
    for definition in source.values():
        if definition['rarity_id'] != '1':
            continue
        for rank, tier in enumerate(('Gold', 'Diamond'), 1):
            item_id = 760000 + int(definition['id']) * 2 + rank
            yield item_id, definition, tier, rank


def showdown_perk(perk_id):
    # Native progress needs the disc's benefit fields. Use the inventory
    # helper for text and art, and keep the disc ID stable across ownership changes.
    perks = inventory_data()['perks']
    source = next((d for d in perks.values() if int(d['id']) == perk_id), None)
    tier, rank = None, 0
    if source is None:
        for item_id, definition, rarity, bonus in showdown_local_perks(perks):
            if item_id == perk_id:
                source, tier, rank = definition, rarity, bonus
                break
    if source is None:
        raise ShowdownRefusal('This Showdown perk is missing from the local inventory data.')
    item = inventory_item('Perk', dict(name=source['name'], item_id=perk_id,
                                       uuid=f'local-showdown-perk-{perk_id}', quantity=1, no_sell=1))
    if not item:
        raise ShowdownRefusal('Showdown perk art is unavailable.')
    row = ET.fromstring(item)
    row.attrib.update({k: str(v) for k, v in source.items() if k not in row.attrib})
    if tier:
        row.set('name', f'{source["name"].removesuffix(" I")} ({tier})')
        row.set('rarity_id', str(RARITY_ID[tier]))
        for key, value in source.items():
            if key.startswith('attribute_') and key.endswith('_value') and int(value) > 0:
                row.set(key, str(int(value) + rank))
    row.set('series_id', '0')
    row.set('is_discovered', '1')
    return row


def showdown_perk_pool(*, graded=False):
    pool = {}
    source = inventory_data()['perks']
    identifiers = [int(definition['id']) for definition in source.values()]
    if graded:
        for identifier, _, _, _ in showdown_local_perks(source):
            identifiers.append(identifier)
    for identifier in identifiers:
        try:
            row = showdown_perk(identifier)
        except ShowdownRefusal:
            continue
        pool[identifier] = row.get('rarity_id')
    return pool


def showdown_upgrade_options(run, index, moment):
    # Advertise only rounds that can yield all four entries. Completed nodes
    # keep the exact descriptors attached to their persisted draft rounds.
    if not SHOWDOWN_UPGRADES or not (moment.batter_upgrade or moment.perk_rarity):
        return []
    if run and index < len(run.get('moment_results', [])):
        return [entry for entry in run['draft'] if entry.get('upgrade_node') == index]
    if moment.batter_pool:
        return showdown_elimination_upgrades(run, index, moment)

    cards_by_id = {card['item_id']: card for card in all_cards()}
    squad = run['squad'] if run else {}
    used = {identifier for identifier, _ in squad.get('lineup', ())}
    for group in ('bench', 'starters', 'relief'):
        used.update(squad.get(group, ()))
    for entry in run['draft'] if run else ():
        if entry['group'] != 'perk':
            used.update(entry['offers'])
    used_players = {cards_by_id[identifier]['roster_player_id'] for identifier in used if identifier in cards_by_id}
    eligible = {}
    positions = {position for _, position in squad['lineup']} if run else set(range(1, 10))
    for card in cards_by_id.values():
        player = card['roster_player_id']
        if (player > 0 and player not in used_players and card['is_hitter']
                and FIELD_NUMBER.get(card['display_position']) in positions
                and card['series'] == 'Live' and card['rarity'] == 'Diamond'):
            eligible.setdefault(player, card['item_id'])

    # Keep four choices available after each earlier draft consumes one perk.
    picks = run['picks'] if run else ()
    settled = len(run.get('moment_results', ())) if run else 0
    pending_perks = (sum(entry['group'] == 'perk' for entry in run['draft'][len(picks):])
                     if run else sum(group == 'perk' for group, _ in SHOWDOWN_ROUNDS))
    reserve = pending_perks + index - settled
    perk_pool = showdown_perk_pool()
    options = []
    if moment.batter_upgrade and len(eligible) >= SHOWDOWN_CHOICES * (1 + index - settled):
        options.append({'group': 'lineup', 'offers': sorted(eligible.values()), 'upgrade_node': index,
                        'reward': {'id': 1, 'type_id': 4, 'rarity_id': 4,
                                   'short_description': 'Diamond Live Series Batter'}})
    for rarity in (moment.perk_rarity, 'Bronze') if moment.perk_rarity else ():
        offers = sorted(identifier for identifier, tier in perk_pool.items()
                        if tier == str(RARITY_ID[rarity]) and identifier not in picks)
        if len(offers) >= SHOWDOWN_CHOICES + reserve:
            options.append({'group': 'perk', 'offers': offers, 'upgrade_node': index,
                            'reward': {'id': 2, 'type_id': 6, 'rarity_id': RARITY_ID[rarity],
                                       'short_description': f'{rarity} Perk'}})
            break
    return options


def showdown_batter_matches(card, pool):
    if not card['is_hitter'] or card['rarity'] != 'Diamond':
        return False
    if pool == 'Diamond':
        return True
    if pool == '99 OVR':
        return card['ovr'] == 99
    if pool == 'Pirates':
        return card['team_id'] == 23
    if pool in ('Program or Event', 'Program'):
        return card['series'] not in ('Live', 'Live Series', 'Free Agents')
    if pool == 'Welcome to My Show':
        return card['item_id'] in SHOWDOWN_WTMS_BATTERS
    if pool == 'Clemente Award':
        return card['series'] == 'Awards' or card['team_id'] == 23
    if pool == 'Moonshot':
        return card['series'] in ('Home Run Derby', '2023 Home Run Derby')
    return card['series'] == pool


def showdown_elimination_upgrades(run, index, moment):
    options = []
    perk_rarity = RARITY_ID[moment.perk_rarity]
    used = set(run['picks']) if run else set()
    perks = [item for item, tier in showdown_perk_pool(graded=True).items()
             if tier == str(perk_rarity) and item not in used]
    if len(perks) >= SHOWDOWN_CHOICES:
        options.append({'group': 'perk', 'offers': perks, 'upgrade_node': index,
                        'reward': {'id': 2, 'type_id': 6, 'rarity_id': perk_rarity,
                                   'short_description': f'{moment.perk_rarity} Perk'}})
    cards_by_id = {card['item_id']: card for card in all_cards()}
    squad = run['squad'] if run else {}
    used.update(item for item, _ in squad.get('lineup', ()))
    for group in ('bench', 'starters', 'relief'):
        used.update(squad.get(group, ()))
    players = {cards_by_id[item]['roster_player_id'] for item in used if item in cards_by_id}
    positions = {position for _, position in squad['lineup']} if run else set(range(1, 10))
    eligible = [card for card in cards_by_id.values()
                if card['is_hitter'] and card['roster_player_id'] > 0
                and card['roster_player_id'] not in players and FIELD_NUMBER.get(card['display_position']) in positions]
    label = 'Diamond Batter' if moment.batter_pool == 'Diamond' else f'Diamond {moment.batter_pool} Batter'
    preferred = (card for card in eligible if showdown_batter_matches(card, moment.batter_pool))
    choices = {card['roster_player_id']: card['item_id'] for card in preferred}
    if len(choices) < SHOWDOWN_CHOICES:
        label = 'Diamond Batter'
        choices = {card['roster_player_id']: card['item_id'] for card in eligible if card['rarity'] == 'Diamond'}
    if len(choices) >= SHOWDOWN_CHOICES:
        options.insert(0, {'group': 'lineup', 'offers': sorted(choices.values()), 'upgrade_node': index,
                           'reward': {'id': 1, 'type_id': 4, 'rarity_id': 4, 'short_description': label}})
    return options


def showdown_reward_pack(product):
    pack = SHOP_PACKS[product]
    if shop_picture_available(pack) and shop_reward_pools(pack) is not None:
        return product
    return SHOWDOWN_PACK_FALLBACK


def showdown_pack_text(moment):
    packs = moment.pack_rewards
    if not packs:
        return ''
    count = packs['quantity']
    name = SHOP_PACKS[showdown_reward_pack(packs['pack_id'])].name
    return f' Win to add {count} {name}{"s" if count > 1 else ""}.'


def showdown_number(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch('[0-9]{1,20}', value):
        return int(value)
    return None


def showdown_id(value):
    if isinstance(value, str):
        value = value.lower().replace('-', '')
        if re.fullmatch('[a-f0-9]{32}', value):
            return value
    return None


def showdown_run_for(run, query, *, required=False):
    requested = query.get('raid_team_id', query.get('team_id'))
    parsed = showdown_id(requested)
    if run is not None:
        if parsed and parsed == showdown_id(run['id']):
            return run
        if not required and showdown_terminal(run) is None and (
                requested in (None, '', 0, '0') or parsed == '0' * 32):
            return run
    if required:
        raise ShowdownRefusal('This Showdown entry could not be found. Open Showdown Select again.')
    return None


def showdown_authored_accounts(account):
    # Keep the original WBC save location for in-progress drafts and results.
    yield SHOWDOWN_WBC_RAID_ID, account.get('wbc', {})
    for key, saved in account.get('authored', {}).items():
        yield int(key), saved


def showdown_entry_account(account, query):
    requested = showdown_id(query.get('raid_team_id', query.get('team_id')))
    raid_id = showdown_number(query.get('raid_id'))
    for authored_id, entry in showdown_authored_accounts(account):
        run = entry.get('run') or {}
        if requested and requested in (showdown_id(run.get('id')), showdown_id(entry.get('last_abandoned'))):
            return entry
        if requested in (None, '0' * 32) and raid_id == authored_id:
            return entry
    if requested in (None, '0' * 32) and raid_id in active_title_content().showdowns:
        return {}
    if SHOWDOWN_BLUE_TEST:
        diagnostic = account.get('blue_test', {})
        run = diagnostic.get('run') or {}
        if requested and requested in (showdown_id(run.get('id')), showdown_id(diagnostic.get('last_abandoned'))):
            return diagnostic
        if not requested and showdown_number(query.get('raid_id')) == SHOWDOWN_BLUE_RAID_ID:
            return diagnostic
    return account


def showdown_blue_rotate(account, run):
    account['next'] = (run['candidate'] + 1) % len(SHOWDOWN_BLUE_CASES)
    if showdown_ready(run):
        account['roster'] = {key: run[key] for key in
                             ('squad', 'draft', 'picks', 'initial_rounds', 'perk', 'equipped_perks')}


def showdown_blue_log(moment):
    route = 'ordinary' if moment.kind < 3 else 'raid_outs'
    return f'{moment.name} type={moment.kind} route={route} node=1'


def showdown_create(state, account, query):
    raid_id = showdown_number(query.get('raid_id'))
    blue = SHOWDOWN_BLUE_TEST and raid_id == SHOWDOWN_BLUE_RAID_ID
    wbc = raid_id == SHOWDOWN_WBC_RAID_ID
    definition = active_title_content().showdowns.get(raid_id)
    if not blue and not definition and raid_id != SHOWDOWN_RAID_ID:
        raise ShowdownRefusal('This Showdown is unavailable.')
    state['showdown'] = account
    if blue:
        account = account.setdefault('blue_test', {})
    if wbc:
        account = account.setdefault('wbc', {})
    elif definition:
        account = account.setdefault('authored', {}).setdefault(str(raid_id), {})
    existing = account.get('run')
    if existing is not None and showdown_terminal(existing) is None:
        if not existing['paid'] and 'entry_fee' not in existing.get('definition', {}):
            showdown_pay(state, existing, query)
        return existing
    if blue and account.get('roster'):
        run = dict(account['roster'], id=str(uuid4()), track='blue_test', candidate=account.get('next', 0),
                   fee=0, paid=True, moment_results=[False])
        account['run'] = run
        save_state(state)
        return run
    rounds = definition['rounds'] if definition else SHOWDOWN_ROUNDS[:2] if blue else SHOWDOWN_ROUNDS
    # Draft loans are drawn from the catalogue. The owner's held variants
    # carry the usual display data. Never change either source inventory.
    pool = {c['item_id']: c for c in all_cards()}
    pool.update((c['item_id'], c) for c in cards(state))
    eligible = sorted((c for c in pool.values() if c['roster_player_id'] > 0
                       and c['display_position'] in FIELD_NUMBER), key=lambda c: (c['ovr'], c['item_id']))
    lineup, dh, bench, starters, relief = pick_squad(eligible)
    starter = lineup + dh + bench + starters + relief
    used = {c['roster_player_id'] for c in starter}
    if tuple(map(len, (lineup, dh, bench, starters, relief))) != (8, 1, 4, 5, 8) or len(used) != 26:
        raise ShowdownRefusal('The local catalogue cannot make a complete Showdown squad.')
    squad = {'lineup': [[c['item_id'], FIELD_NUMBER[c['display_position']]] for c in lineup]
                       + [[dh[0]['item_id'], 9]], 'bench': [c['item_id'] for c in bench],
             'starters': [c['item_id'] for c in starters], 'relief': [c['item_id'] for c in relief]}
    draft = []
    rng = random.SystemRandom()
    draft_batters = definition.get('draft_batters', 0) if definition else 0
    draft_pool = definition.get('draft_pool') if definition else None
    affinity = definition.get('affinity_credit') if definition else None
    regional_clubs = set()
    if affinity:
        for pid in affinity['program_ids']:
            track = active_title_content().team_affinity[pid]
            regional_clubs.update(affinity_division_clubs(track.division))
    remaining_perk_rounds = sum(group == 'perk' for group, _ in rounds)
    perk_ids = sorted(showdown_perk_pool()) if remaining_perk_rounds else []
    if remaining_perk_rounds and len(perk_ids) < SHOWDOWN_CHOICES + remaining_perk_rounds - 1:
        raise ShowdownRefusal('The local catalogue needs five Showdown perks with art.')
    for group, positions in rounds:
        if group == 'perk':
            # Later perk offers are sampled after the previous pick, so
            # both rounds have four different cards and cannot repeat a pick.
            offers = perk_ids if draft and draft[-1]['group'] == 'perk' else rng.sample(perk_ids, SHOWDOWN_CHOICES)
            draft.append({'group': group, 'offers': offers})
            continue
        # Use distinct people across the roster and all player offers,
        # including alternate card versions.
        candidates = [c for c in eligible if c['display_position'] in positions and c['roster_player_id'] not in used]
        regional = [c for c in candidates if c.get('team_id') in regional_clubs]
        if len({c['roster_player_id'] for c in regional}) >= SHOWDOWN_CHOICES:
            candidates = regional
        choices = {c['roster_player_id']: c['item_id'] for c in candidates}
        if group == 'lineup' and draft_batters > 0:
            preferred = {c['roster_player_id']: c['item_id'] for c in candidates
                         if showdown_batter_matches(c, draft_pool)}
            if len(preferred) < SHOWDOWN_CHOICES:
                preferred = {c['roster_player_id']: c['item_id'] for c in candidates
                             if showdown_batter_matches(c, 'Diamond')}
            if len(preferred) >= SHOWDOWN_CHOICES:
                choices = preferred
            elif len(choices) >= SHOWDOWN_CHOICES:
                # Some positions have fewer than four diamonds in the
                # disc catalogue, especially in a single region.
                best = sorted(choices, key=lambda player: (pool[choices[player]]['ovr'], choices[player]),
                              reverse=True)[:SHOWDOWN_CHOICES]
                choices = {player: choices[player] for player in best}
            draft_batters -= 1
        if len(choices) < SHOWDOWN_CHOICES:
            labels = '/'.join(positions)
            raise ShowdownRefusal(f'The local catalogue needs more {labels} cards for this draft.')
        draw = rng.sample(list(choices), SHOWDOWN_CHOICES)
        used.update(draw)
        slot = next(i for i, (_, pos) in enumerate(squad['lineup']) if pos == FIELD_NUMBER[positions[0]]) if group == 'lineup' else 0
        draft.append({'group': group, 'slot': slot, 'offers': [choices[i] for i in draw]})
    fee = definition.get('entry_fee', SHOWDOWN_FEE) if definition else SHOWDOWN_FEE
    run = {'id': str(uuid4()), 'track': 'starter_runner', 'fee': fee, 'paid': fee == 0, 'squad': squad,
           'draft': draft, 'initial_rounds': len(draft), 'picks': [], 'perk': None, 'equipped_perks': []}
    showdown_bullpen(run, relief)
    if blue:
        run.update(track='blue_test', candidate=account.get('next', 0), moment_results=[False])
    if definition:
        boss = select_showdown_boss(pool.values(), definition)
        run.update(track='wbc' if wbc else 'authored', definition=definition,
                   boss_item_id=boss['item_id'] if boss else None)
    account['run'] = run
    save_state(state)
    return run


def select_showdown_boss(cards, definition):
    candidates = [card for card in cards if card['roster_player_id'] == definition['boss_roster_id']
                  and card['display_position'] in ('SP', 'RP', 'CP')]
    series = definition.get('boss_series', 'World Baseball Classic' if definition['id'] == SHOWDOWN_WBC_RAID_ID
                            else 'Awards')
    return max(candidates, key=lambda card: (card['series'] == series,
                                             card['series'] in ('Live', 'Live Series'), card['ovr'],
                                             -card['item_id']), default=None)


def showdown_pay(state, run, query):
    if showdown_number(query.get('raid_id')) != showdown_raid_id(run):
        raise ShowdownRefusal('The entry fee does not match this Showdown.')
    if not run['paid']:
        fee = run.get('definition', {}).get('entry_fee', SHOWDOWN_FEE)
        if fee:
            profile = state.setdefault('profile', {})
            balance = profile.get('stubs', 0)
            if balance < fee:
                raise ShowdownRefusal('Not enough Stubs for this Showdown entry.')
            profile['stubs'] = balance - fee
        run.update(fee=fee, paid=True)
        save_state(state)
    return '<response><StateId>1</StateId></response>'


def showdown_pick(state, run, query):
    selected = showdown_number(query.get('item_mlb_player_id'))
    if selected in run['picks']:
        return True
    if not showdown_draft_pending(run) or showdown_terminal(run) is not None:
        return False
    entry = run['draft'][len(run['picks'])]
    if selected not in entry['offers']:
        return False
    group = entry['group']
    if group == 'perk':
        run['perk'] = selected
        if 'equipped_perks' in run:
            run['equipped_perks'] = (run['equipped_perks'] + [selected])[-3:]
        next_index = len(run['picks']) + 1
        if next_index < showdown_initial_rounds(run) and run['draft'][next_index]['group'] == 'perk':
            next_entry = run['draft'][next_index]
            remaining = [identifier for identifier in next_entry['offers'] if identifier != selected]
            next_entry['offers'] = random.SystemRandom().sample(remaining, SHOWDOWN_CHOICES)
    elif group == 'lineup':
        lineup = run['squad']['lineup']
        if 'upgrade_node' in entry:
            position = FIELD_NUMBER[card_by_id(selected)['display_position']]
            slot = next(i for i, (_, pos) in enumerate(lineup) if pos == position)
        else:
            slot = entry['slot']
        lineup[slot][0] = selected
    elif group == 'relief':
        ids = list(run.get('draft_relief', run['squad']['relief']))
        ids[entry['slot']] = selected
        relief = [card_by_id(item) for item in ids]
        if any(card is None for card in relief):
            return False
    else:
        run['squad'][group][entry['slot']] = selected
    run['picks'].append(selected)
    if group == 'relief':
        showdown_bullpen(run, relief)
    save_state(state)
    return True


def showdown_picks(run=None):
    response = ET.Element('response')
    index = len(run['picks']) if run else 0
    total = len(run['draft']) if run and run['paid'] else 0
    pending = index < total
    mini_node(response, 'draft_state', round=min(index + 1, total) if total else 1,
              max_round=total, is_first_draft=int(pending and index < showdown_initial_rounds(run)))
    count = SHOWDOWN_CHOICES if pending else 0
    offers = mini_node(response, 'arena_cards', count=count, total=count)
    rewards = ET.SubElement(response, 'rewards')
    if pending:
        entry = run['draft'][index]
        for identifier in entry['offers']:
            if entry['group'] == 'perk':
                row = showdown_perk(identifier)
                row.attrib.update(dict.fromkeys(RATINGS, '0'))
                row.attrib.update(position='0', new_position='0', role='0', roster_player_id='0', rank='0',
                                  is_oop='0', oop_arm_accuracy='0', oop_fielding_ability='0',
                                  oop_reaction_time='0', oop_blocking='0')
            else:
                card = card_by_id(identifier)
                position = FIELD_NUMBER[card['display_position']]
                row = ET.fromstring('<arena_card %s/>' % card_attrs(
                    card, position=position, new_position=position, type_id=0,
                    **compare_attrs(card, position), **squad_card_text(card, position)))
            row.attrib.update(pick0='0', pick1='0', quantity='1', is_live_set='0',
                              captained='0', marketplace_best_buy='0', quick_sell_value='0')
            row.tag = 'arena_card'
            offers.append(row)
            mini_node(rewards, 'card', **row.attrib)
    return mini_xml(response)


def showdown_lineup(run):
    body = lineup_reply(current_squad(run['squad']), {'name': run.get('definition', {}).get('name', SHOWDOWN_NAME)},
                        mini=True)
    response = ET.fromstring(body or showdown_neutral('raids.view_lineup'))
    lineups = response.find('arena_lineups')
    lineups.attrib.update(draft_state=str(len(run['picks'])),
                          draft_max=str(len(run['draft']) if run['paid'] else 0))
    for row in lineups.findall('.//position'):
        row.attrib.update(type_id='0', is_live_set='0', captained='0')
    return mini_xml(response)


def singles_options(opponent, user_team, situation_id, outs, difficulty_name, bases=None, *, stadium=None):
    # 0xae2699–0xae2bc9 immediately dereferences several of these lookups.
    # 0xae27e9 to 0xae2910 maps JSON strings '0' through '4' to native values 4 through 8.
    difficulty = str(SHOWDOWN_DIFFICULTIES.index(difficulty_name))
    gameplay = dict(Balks='Off', Ejections='Off', GuessPitch='Off', HittingDifficulty=difficulty,
                    PitchingDifficulty=difficulty, Injuries='Off', NumInnings=9, PresMode='Fast Play',
                    QuickCounts='Off', Stadium=str(opponent if stadium is None else stadium), Time='1100',
                    UmpireClosePlays='On', UmpiringAccuracy='Perfect', Weather='0',
                    BlackAndWhiteMode=False, VideoName='', StrikeZone='On', HotZones='Off')
    option = dict(GameplaySetupData=gameplay,
                  OpponentTeamData=dict(TeamType='mlb_team', TeamId=opponent),
                  UsersTeamData=dict(**user_team, allowLineupEditing=False),  # Required at 0xae3433.
                  StartingSituationData=dict(situationId=situation_id, userCurrentBatter=0,
                                             cpuCurrentBatter=0, cpuCurrentPitcher=0,
                                             userCurrentPitcher=0, cpuCurrentPitcherIsStarter=True,
                                             userCurrentPitcherIsStarter=True),
                  DurationData=dict(Type='outs', Value=outs))
    if bases is not None:
        option['StartingSituationData'].update(zip(('firstBase', 'secondBase', 'thirdBase'), bases))
    return json.dumps({'OptionsList': [option]})


def showdown_options(moment):
    bases = None if moment.second_base is None else (-1, moment.second_base, -1)
    return singles_options(moment.opponent, {'TeamType': 'user_dd_team', 'TeamId': DD_TEAM_ID},
                           moment.identifier, moment.outs, moment.difficulty, bases)


def showdown_banked_runs(run):
    return sum(moment.banked_runs for moment, won in zip(showdown_moments(run), run.get('moment_results', ())) if won)


MOMENT_CRITERIA_TEXT = {
    'R': ('Score ', ' runs', ' run'),
    'K': ('Strike out ', ' batters', ' batter'),
    'HR': ('Hit ', ' home runs', ' home run'),
    'OUTS': ('Fails at ', ' outs', ' out'),
    'RUNS': ('Fails at ', ' runs allowed', ' run allowed'),
}


def showdown_blue_criteria(field, threshold, actor=-1, *, mode='batting'):
    # The native sender copies this id into the result row (0x9eaa30).
    # The ordinary evaluator selects team or player stats separately (0xa7d8f6).
    pre, post, single = MOMENT_CRITERIA_TEXT.get(field, ('Reach ', f' {field}', f' {field}'))
    row = dict(mode=mode, field=field, condition='>=', value=threshold, id=actor,
               pre=pre, post=post, post_singular=single)
    return json.dumps(dict(stat_binder=0, stat_conditions=[row]))


def showdown_mission_definitions(ids, run=None, *, blue=False, definition=None):
    response = ET.Element('response')
    mission_set = ET.SubElement(response, 'SinglesMissionSet')
    if run and run.get('definition'):
        definition = run['definition']
    ready = showdown_ready(run)
    results = run.get('moment_results', []) if ready else []
    banked = showdown_banked_runs(run) if ready else 0
    moments = (tuple(ShowdownMoment(**node) for node in definition['moments']) if definition and not run
               else showdown_moments(run) if run or not blue else showdown_blue_order(0))
    for index, moment in enumerate(moments):
        if moment.identifier in ids:
            name = moment.name
            if moment.kind == 4 and definition:
                if run:
                    boss = pinned_showdown_boss(run['boss_item_id'], definition['boss_roster_id'])
                else:
                    boss = select_showdown_boss(all_cards(), definition)
                if boss is None:
                    team = MLB_TEAMS[moment.opponent][2 if 'entry_fee' in definition else 1]
                    name = f'Local {team} Final'
            # The native recap focuses the previous node (0xc84e70). Label
            # it as settled while keeping the active node's wire state intact.
            if index < len(results):
                result = 'won' if results[index] else 'lost'
                name = f'Played and {result} - {name}'
            elif ready and index == len(results) and showdown_terminal(run) is None:
                name = f'Next - {name}'
            user_score = banked if moment.kind == 4 else 0
            desc = f'Start {user_score}-{moment.cpu_score}. Take the lead before making {moment.outs} outs.'
            if moment.batter_pool:
                desc += ' A loss ends the run.'
            desc += showdown_pack_text(moment)
            if moment.second_base is not None:
                goal = 'Take the lead' if moment.cpu_score else 'Score'
                desc = (f'Start 0-{moment.cpu_score}. Top of the 10th, runner on second. '
                        f'{goal} before making three outs.')
            win = json.dumps({'outs_remaining': moment.outs})
            lose = '{"stat_conditions":[]}'
            raid_id = definition['id'] if definition else SHOWDOWN_BLUE_RAID_ID if blue else SHOWDOWN_RAID_ID
            if blue and moment.kind < 3:
                _, field, actor = SHOWDOWN_BLUE_CASES[moment.kind]
                player = card_by_id(run['squad']['lineup'][0][0]) if run and actor == 'leadoff' else None
                win = showdown_blue_criteria(field, 1, player['roster_player_id'] if player else -1)
                lose = showdown_blue_criteria('OUTS', 3)
                desc = 'Take the lead in the top of the tenth before making three outs.'
                if actor == 'leadoff':
                    desc += ' The tested condition targets the leadoff batter.'
            mini_node(mission_set, 'SinglesMission', Id=moment.identifier,
                      GroupId=raid_id, SetsId=raid_id,
                      Name=name, Description=desc, Large_Texture=moment.art, Order=index, StartDate=0,
                      EndDate=0, Timed='false', Repeatable='false', RewardsXp=moment.xp, RewardsStubs=moment.stubs,
                      RewardsItem=0, NumGames=1,
                      UnlockCriteriaType=0, UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
                      WinningCriteriaType=0, WinningCriteriaDetail=win,
                      LosingCriteriaType=0, LosingCriteriaDetail=lose,
                      PerGameOptions=showdown_options(moment), UserJerseyTeamId=0,
                      OppJerseyTeamId=moment.opponent, UserAbbreviation='LOC',
                      OppAbbreviation=MLB_TEAMS[moment.opponent][0])
    return mini_xml(response)


def showdown_situations(run):
    response = ET.Element('response')
    for moment in showdown_moments(run):
        # The final boss adds the accrued runs locally at 0x124b66f/0x124b739.
        runner_on_second = moment.second_base is not None
        top = runner_on_second or (showdown_is_blue(run) and moment.kind < 3)
        situation = dict(version=1, name=moment.name, inning=10 if top else 9, inningIsTop=top,
                         scoreCPU=moment.cpu_score, scoreUser=0, userIsHome=not top, balls=0, strikes=0, outs=0,
                         runnerOnFirst=False, runnerOnSecond=runner_on_second, runnerOnThird=False)
        mini_node(response, 'Situation', id=moment.identifier, data=json.dumps(situation))
    return mini_xml(response)


def showdown_team_reply(state, run):
    team = dict(_cpu_team(0, 'LOC', '', SHOWDOWN_NAME), **state.get('arena_team', {}))
    squad = current_squad(run['squad'])
    if tuple(map(len, squad)) != (8, 1, 4, 5, 8):
        raise ShowdownRefusal('The saved Showdown roster needs 26 players.')
    return singles_team_reply(squad, team)


def singles_team_reply(squad, team, *, jersey_team_id=None):
    response = ET.fromstring(team_reply(squad, team))
    # The Singles callback reads this in addition to the shared builder's
    # has_dh bit (0xb68cd2 and 0x9d3fa0).
    roster = response.find('arena_team')
    roster.set('use_dh', 'true')
    if jersey_team_id is not None:
        # The Singles roster callback reads jersey_team_id (0xb68fa2, hash
        # 0x4f3f443a) into the per-game selector at +0xe0 (0xb698e6).
        roster.set('jersey_team_id', str(jersey_team_id))
    return mini_xml(response)


PROGRAM_MOMENT_CONTEXT = ContextVar('program_moment_context', default=None)
PROGRAM_MOMENT_OPPONENT = ContextVar('program_moment_opponent', default=None)
PROGRAM_MOMENT_LAUNCH = ContextVar('program_moment_launch', default=None)
BROWSER_MOMENT_CONTEXT = ContextVar('browser_moment_context', default=())
MOMENT_RESULT_OPERAND = 'result_bzyyv77'  # XML hash 0x3ed28744 at 0x9e8c1d.
MOMENT_EMPTY_TOTALS = '{"winning_totals":[],"losing_totals":[]}'


def program_moment_definition(parent, moment, situation, *, order=0):
    outs = 3 - situation['outs']
    opponent = moment['opponent_club']
    user_club = moment['user_club']
    options = singles_options(opponent, {'TeamType': 'custom_team', 'TeamId': moment['team_id']},
                              situation['id'], outs, moment['difficulty'], situation['base_runners'],
                              stadium=user_club)
    objective = moment.get('objective', 'walk_off')
    mode, field, target = MOMENT_OBJECTIVES[objective]
    losing = (showdown_blue_criteria('RUNS', 1, mode='pitching') if mode == 'pitching'
              else showdown_blue_criteria('OUTS', outs))
    mini_node(parent, 'SinglesMission', Id=moment['id'], GroupId=moment['group_id'], SetsId=moment['set_id'],
              Name=moment['name'], Description=moment['description'], Large_Texture=authored_texture(moment['texture_name']),
              Order=order, StartDate=0, EndDate=0, Timed='false', TimeText='', Repeatable='true', NumGames=1,
              RewardsXp=0, RewardsStubs=moment['stubs'], RewardsItem=0,
              UnlockCriteriaInitialState=2, UnlockCriteriaType=0, UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
              WinningCriteriaType=0, WinningCriteriaDetail=showdown_blue_criteria(field, target, mode=mode),
              LosingCriteriaType=0, LosingCriteriaDetail=losing,
              PerGameOptions=options, UserJerseyTeamId=user_club, OppJerseyTeamId=opponent,
              UserAbbreviation=MLB_TEAMS[user_club][0], OppAbbreviation=MLB_TEAMS[opponent][0])


def program_moment_situation(parent, moment, situation):
    first, second, third = situation['base_runners']
    data = dict(version=1, name=moment['name'], inning=situation['inning'],
                inningIsTop=situation.get('inning_is_top', False),
                scoreCPU=situation['cpu_runs'], scoreUser=situation['user_runs'], userIsHome=True,
                balls=situation['balls'], strikes=situation['strikes'], outs=situation['outs'],
                runnerOnFirst=first != -1, runnerOnSecond=second != -1, runnerOnThird=third != -1)
    mini_node(parent, 'Situation', id=situation['id'], data=json.dumps(data))


def program_moment_launch(moment):
    club = moment['user_club']
    squad = cpu_squad(club)
    if tuple(map(len, squad)) != (8, 1, 4, 5, 8):
        return envelope(status=1, message='The local Moment roster needs 26 players.'), 'refused'
    team = dict(cpu_team(club), id=moment['team_id'])
    inner = singles_team_reply(squad, team, jersey_team_id=club)
    state = load_state(migrate_team=False)
    progress = state.setdefault('ordinary_moments', {}).setdefault(str(moment['id']),
                                                                  {'attempt': 0, 'receipts': {}})
    attempt = progress['attempt']
    if attempt == 0 or f'{attempt}:0' in progress['receipts']:
        # The native team request is part of the launch queue. Reads on the
        # program and duplicate roster requests during setup arm no extra attempt.
        progress['attempt'] += 1
        save_state(state)
    PROGRAM_MOMENT_CONTEXT.set((moment['id'],))
    PROGRAM_MOMENT_OPPONENT.set(moment['opponent_club'])
    PROGRAM_MOMENT_LAUNCH.set(moment['id'])
    return envelope(inner), 'moment roster'


def program_moment_start(params):
    moment_id = PROGRAM_MOMENT_LAUNCH.get()
    if moment_id is None:
        return None
    try:
        if json.loads(params) != {}:
            return None
    except ValueError:
        return None
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(moment_id))
    if not progress or not progress['attempt']:
        return None
    # An ordinary single-game loss restarts from this empty request without
    # fetching its roster again. The original start already has an armed slot.
    prior = progress['receipts'].get(f'{progress["attempt"]}:0')
    if prior and not prior['won']:
        progress['attempt'] += 1
        save_state(state)
    return envelope('<response><raid started="1"/></response>'), 'moment start'


def moment_criteria_hint(raw):
    flag = str(raw).lower()
    if flag in ('', 'false', '0'):
        return False
    if flag == 'true':
        return True
    # 0x9eaa30 emits a %d ID for each achieved criterion, joined by commas.
    # Keep the boolean spellings used by the older local requests as well.
    ids = flag.split(',')
    if len(ids) > 16 or any(not re.fullmatch(r'-?(?:0|[1-9][0-9]{0,9})', key)
                            or not -0x80000000 <= int(key) <= 0x7fffffff for key in ids):
        raise ValueError('invalid criteria flags')
    return True


def parse_moment_score(query, *, win_target=1):
    if showdown_number(query.get('game_id')) != 0:  # The sole OptionsList index.
        raise ValueError('invalid Moment game index')
    win_hint = moment_criteria_hint(query.get('winning_criteria_achieved'))
    loss_hint = moment_criteria_hint(query.get('losing_criteria_achieved'))
    data = query.get('data')
    if isinstance(data, str) and len(data) <= 8192:
        data = json.loads(data)
    if not content_record(data, {'winning_totals', 'losing_totals'}):
        raise ValueError('invalid criteria totals')
    for rows in data.values():
        if not isinstance(rows, list) or len(rows) > 16:
            raise ValueError('invalid criteria rows')
        for row in rows:
            if (not content_record(row, {'id', 'value', 'success'})
                    or type(row['id']) is not int or not -1 <= row['id'] <= 0x7fffffff
                    or type(row['value']) is not int or not 0 <= row['value'] <= 0x7fffffff
                    or type(row['success']) not in (bool, int) or row['success'] not in (0, 1)):
                raise ValueError('invalid criteria row')
    winning = data['winning_totals']
    losing = data['losing_totals']
    won = any(row['success'] for row in winning)
    lost = any(row['success'] for row in losing) if losing else loss_hint
    if won and lost:
        raise ValueError('conflicting criteria totals')
    if (won and not any(row['success'] and row['value'] >= win_target for row in winning)
            or not winning and win_hint and not lost):
        raise ValueError('win criteria total is missing')
    return won, json.dumps(data, separators=(',', ':'))


def program_moment_score(moment, query):
    try:
        won, data = parse_moment_score(query, win_target=MOMENT_OBJECTIVES[moment.get('objective', 'walk_off')][2])
    except (ValueError, RecursionError):
        return envelope(status=1, message='The local Moment result could not be read.'), 'refused'
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(moment['id']))
    if not progress or not progress['attempt']:
        return envelope(status=1, message='Launch the local Moment before submitting a result.'), 'refused'
    # game_id is games_completed when the client sends the score (0x9eaa30,
    # +0x194). One-game retries all send 0; the persisted launch scopes it.
    key = f'{progress["attempt"]}:0'
    receipt = progress['receipts'].get(key)
    if receipt is None:
        receipt = {'won': won, 'data': data}
        progress['receipts'][key] = receipt
        begin_game_rewards()
        clear_parallel_xp_result(state)
        if won:
            profile = state.setdefault('profile', {})
            profile['stubs'] = profile.get('stubs', 0) + moment['stubs']
            settle_program_moment(state, moment['id'])
        save_state(state)
    PROGRAM_MOMENT_OPPONENT.set(None)
    if receipt['won']:
        PROGRAM_MOMENT_LAUNCH.set(None)
    response = ET.Element('response')
    # The client writes this state back to the selected mission (0x9e87cd).
    # A zero drops it from the browser list (0xad99d0), so Retry can read
    # the next name at the same index. Keep a loss available for replay.
    loss_state = 2 if moment['id'] in BROWSER_MOMENT_CONTEXT.get() else 0
    mini_node(response, 'SinglesMissionProgress', state=4 if receipt['won'] else loss_state,
              games_completed=int(receipt['won']), data=receipt['data'], **{MOMENT_RESULT_OPERAND: 0})
    return envelope(mini_xml(response)), 'moment score'


def settle_program_moment(state, moment_id):
    for program in active_title_content().programs.values():
        for stage in program['stages']:
            link = stage.get('moment_goal')
            if link is None or link['moment_id'] != moment_id:
                continue
            # The linked one-unit goal can be reached through either route.
            # This awards the ordinary program tiers without touching dailies or TA.
            settle_authored_programs(state, {str(link['credit_mission_id']): 1}, program_id=program['id'])
            saved = authored_program_state(state['profile'], program)
            if saved:
                wins = saved.setdefault('moment_wins', [])
                if moment_id not in wins:
                    wins.append(moment_id)
            return


def moment_browser_complete(state, mid):
    progress = state.get('ordinary_moments', {}).get(str(mid), {})
    reset_after = progress.get('reset_after', 0)
    return any(receipt['won'] and int(key.partition(':')[0]) > reset_after
               for key, receipt in reversed(progress.get('receipts', {}).items()))


def moment_browser_reset(mid):
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(mid))
    if progress and progress['attempt'] > progress.get('reset_after', 0):
        attempt = progress['attempt']
        progress['reset_after'] = attempt
        # Consume an unfinished attempt too, so a delayed score cannot pay it.
        progress['receipts'].setdefault(f'{attempt}:0', {'won': False, 'data': MOMENT_EMPTY_TOTALS})
        save_state(state)
    if PROGRAM_MOMENT_LAUNCH.get() == mid:
        PROGRAM_MOMENT_LAUNCH.set(None)
        PROGRAM_MOMENT_OPPONENT.set(None)


def moment_browser_index(index, query, field):
    if field not in query:
        return list(index.values())
    ids = dict.fromkeys(showdown_number(part.strip()) for part in str(query[field]).split(','))
    return [index[mid] for mid in ids if mid in index]


MOMENT_BROWSER_METHODS = ('get_checksum', 'get_groups_list', 'view_groups', 'view_sets', 'view_missions',
                          'view_group_progress', 'view_set_progress')


def moment_browser_reply(method, query, content):
    groups = content.moment_groups
    if not groups:
        return None
    response = ET.Element('response')
    if method == 'get_checksum':
        definitions = (groups, content.moments, content.situations)
        checksum = hashlib.sha256(json.dumps(definitions, sort_keys=True).encode()).hexdigest()
        mini_node(response, 'Checksum', value=checksum)
    elif method == 'get_groups_list':
        mini_node(response, 'SinglesMissionGroups', ids=','.join(map(str, groups)))
    elif method == 'view_groups':
        container = ET.SubElement(response, 'SinglesMissionGroups')
        for group in moment_browser_index(groups, query, 'group_ids'):
            texture = authored_texture(group['texture_name'])
            mini_node(container, 'Group', id=group['id'], name=group['name'], Description=group['description'],
                      textureLarge=texture, textureSmall=texture, unlockCriteriaInitialState=2, unlockCriteriaType=0,
                      unlockCriteriaDesc='', unlockCriteriaDetail='{}',
                      TimeText='', EndDate=0)
    elif method == 'view_sets':
        for group in moment_browser_index(groups, query, 'group_ids'):
            container = ET.SubElement(response, 'SinglesMissionGroup')
            for row in group['sets'].values():
                texture = authored_texture(row['texture_name'])
                mini_node(container, 'Set', Id=row['id'], GroupId=group['id'], Name=row['name'],
                          Description=row['description'], TextureLarge=texture, TextureSmall=texture,
                          UnlockCriteriaInitialState=2, UnlockCriteriaType=0, NumGames=len(row['moment_ids']),
                          UnlockCriteriaDesc='', UnlockCriteriaDetail='{}', TimeText='', EndDate=0)
    else:
        sets = {sid: row for group in groups.values() for sid, row in group['sets'].items()}
        if method == 'view_missions':
            selected = moment_browser_index(sets, query, 'set_ids')
            ids = tuple(mid for row in selected for mid in row['moment_ids'])
            BROWSER_MOMENT_CONTEXT.set(ids)
            PROGRAM_MOMENT_CONTEXT.set(ids or None)
            PROGRAM_MOMENT_LAUNCH.set(None)
            for row in selected:
                container = mini_node(response, 'SinglesMissionSet', set_id=row['id'])
                for order, mid in enumerate(row['moment_ids']):
                    moment = content.moments[mid]
                    program_moment_definition(container, moment, content.situations[moment['situation_id']], order=order)
        else:
            state = load_state(migrate_team=False)
            if method == 'view_group_progress':
                container = ET.SubElement(response, 'SinglesGroupProgress')
                for group in moment_browser_index(groups, query, 'group_ids'):
                    done = all(moment_browser_complete(state, mid)
                               for row in group['sets'].values() for mid in row['moment_ids'])
                    mini_node(container, 'Group', group_id=group['id'], state=4 if done else 2)
            else:
                container = ET.SubElement(response, 'SinglesSetProgress')
                for row in moment_browser_index(sets, query, 'set_ids'):
                    done = all(moment_browser_complete(state, mid) for mid in row['moment_ids'])
                    mini_node(container, 'Set', set_id=row['id'], state=4 if done else 2)
    return envelope(mini_xml(response)), 'moment browser'


def program_moment_reply(name, params):
    relevant = ('singles_mission.view_missions_by_ids', 'singles_mission.view_situations',
                'arena_tutorial.singles_mission.view_situations', 'singles_mission.view_progress',
                'singles_mission.view_teams', 'singles_mission.score_post', 'singles_mission.reset_mission',
                'arena_team.view', 'textures.screen')
    namespace, _, method = name.rpartition('.')
    browser = namespace == 'singles_mission' and method in MOMENT_BROWSER_METHODS
    if name not in relevant and not browser:
        return None
    query = params_of(params)
    if not isinstance(query, dict):
        return None
    if name == 'textures.screen':
        if str(query.get('screen', '')).lower() == 'dd_navdiamonddynasty':
            PROGRAM_MOMENT_CONTEXT.set(None)
            PROGRAM_MOMENT_OPPONENT.set(None)
            PROGRAM_MOMENT_LAUNCH.set(None)
            BROWSER_MOMENT_CONTEXT.set(())
        return None
    if name == 'arena_team.view':
        opponent = PROGRAM_MOMENT_OPPONENT.get()
        if (opponent is not None and 'player_id' not in query and 'mini_run_id' not in query
                and showdown_number(query.get('team_id')) == opponent
                and showdown_number(query.get('squad_type', 0)) in (0, 4)):
            body = view_by_team(params)
            if body:
                return envelope(body), 'moment opponent'
        return None
    content = active_title_content()
    if browser:
        return moment_browser_reply(method, query, content)
    if name == 'singles_mission.view_teams':
        if 'raid_team_id' in query:
            return None
        team = showdown_number(query.get('team_ids'))
        for moment in content.moments.values():
            if moment['team_id'] == team:
                return program_moment_launch(moment)
        return None
    if name in ('singles_mission.score_post', 'singles_mission.reset_mission'):
        moment = content.moments.get(showdown_number(query.get('mission_id')))
        if moment is None:
            return None
        if name == 'singles_mission.score_post':
            return program_moment_score(moment, query)
        if moment['id'] in BROWSER_MOMENT_CONTEXT.get():
            moment_browser_reset(moment['id'])
        return envelope('<response/>'), 'moment reset'

    if name.endswith('view_missions_by_ids'):
        key = 'moment_ids'
    elif name.endswith('view_progress'):
        key = 'mission_ids'
    else:
        key = 'situation_ids'
    if key in query:
        ids = [showdown_number(part.strip()) for part in str(query[key]).split(',')]
        if key == 'situation_ids':
            ids = [m['id'] for m in content.moments.values() if m['situation_id'] in ids]
    else:
        ids = PROGRAM_MOMENT_CONTEXT.get() or ()
    selected = [content.moments[mid] for mid in dict.fromkeys(ids) if mid in content.moments]
    if name.endswith('view_missions_by_ids'):
        PROGRAM_MOMENT_CONTEXT.set(tuple(row['id'] for row in selected) or None)
    if not selected:
        return None
    response = ET.Element('response')
    if name.endswith('view_missions_by_ids'):
        parent = ET.SubElement(response, 'SinglesMissionSet')
        for row in selected:
            program_moment_definition(parent, row, content.situations[row['situation_id']])
    elif name.endswith('view_progress'):
        parent = ET.SubElement(response, 'SinglesMissionProgress')
        browser_ids = BROWSER_MOMENT_CONTEXT.get()
        state = load_state(migrate_team=False) if browser_ids else {}
        # State 4 displays completion (0xbe1be1), but games_completed indexes
        # OptionsList (0xc83f2a). Every replay needs index zero and fresh criteria.
        for row in selected:
            won = row['id'] in browser_ids and moment_browser_complete(state, row['id'])
            mini_node(parent, 'Mission', mission_id=row['id'], state=4 if won else (2 if row['id'] in browser_ids else 0),
                      games_completed=0,
                      data=MOMENT_EMPTY_TOTALS)
    else:
        for row in selected:
            program_moment_situation(response, row, content.situations[row['situation_id']])
    return envelope(mini_xml(response)), 'moment content'


# ---------------------------------------------------------------- Storylines, first step: browse and watch
# Requests and fields: reports/online/dd-content/storylines-contract-23.md. The stories, with our own titles and
# texts, are content/CUSA35521/storylines/storylines.json; videos and pictures are named, never shipped.
STORY_GROUP = 10041           # The only group number the program knows (0xcdc6a7, 0xcdc9b2).
STORY_SET_STATE = 2           # Open. The screen skips sets with state 0 and reads past an empty list (0xce0b0e).
STORY_TEAM = 737990           # Only episode launches ask for this team.
STORY_OPEN = ContextVar('storylines_open', default=False)
STORY_VIDEO_EPISODE, STORY_VIDEO_OUTRO = 1, 2       # 0 is the intro, 3 plays every episode video in a row.
# kind: (against you, mode, field, text before the number, after it, after a 1). Field names: 0xae0860.
STORY_GOALS = {
    'hits': (False, 'batting', 'H', 'Get ', ' hits', ' hit'),
    'extra_base_hits': (False, 'batting', 'XBH', 'Get ', ' extra-base hits', ' extra-base hit'),
    'home_runs': (False, 'batting', 'HR', 'Hit ', ' home runs', ' home run'),
    'rbi': (False, 'batting', 'RBI', 'Drive in ', ' runs', ' run'),
    'total_bases': (False, 'batting', 'TB', 'Collect ', ' total bases', ' total base'),
    'on_base': (False, 'batting', 'OB', 'Reach base ', ' times', ' time'),
    'steals': (False, 'batting', 'SB', 'Steal ', ' bases', ' base'),
    'innings': (False, 'pitching', 'INNINGS', 'Pitch ', ' innings', ' inning'),
    'strikeouts': (False, 'pitching', 'K', 'Strike out ', ' batters', ' batter'),
    'no_strikeouts': (True, 'batting', 'K', 'Fails at ', ' strikeouts', ' strikeout'),
    'no_caught': (True, 'batting', 'CS', 'Fails if caught stealing ', ' times', ' time'),
    'no_runs': (True, 'pitching', 'RUNS', 'Fails at ', ' runs allowed', ' run allowed'),
    'no_hits': (True, 'pitching', 'HITS', 'Fails at ', ' hits allowed', ' hit allowed'),
    'no_walks': (True, 'pitching', 'WALK', 'Fails at ', ' walks', ' walk'),
    'no_hit_batters': (True, 'pitching', 'HBP', 'Fails at ', ' hit batters', ' hit batter'),
}


@lru_cache(maxsize=1)
def storylines_content():
    path = MISSION_CONTENT_DIR.parent / 'storylines' / 'storylines.json'
    if not path.is_file():
        return None
    content = json.loads(path.read_text(encoding='utf-8'))
    for number, story in enumerate(content['stories'], 1):
        story['outro_mission_id'] = content['intro_mission_id'] + number
    return content


def story_progress(state):
    """What was watched: {'intro': bool, 'stories': {story id: {'episodes': [ids], 'outro': bool}}}."""
    saved = state.get('storylines')
    saved = saved if isinstance(saved, dict) else {}
    stories = saved.get('stories')
    return bool(saved.get('intro')), stories if isinstance(stories, dict) else {}


def story_done(state, story):
    """(episodes watched in a row from the first one, outro watched). The next episode is the open one."""
    saved = story_progress(state)[1].get(str(story['id']))
    saved = saved if isinstance(saved, dict) else {}
    watched = saved.get('episodes')
    watched = watched if isinstance(watched, list) else []
    done = 0
    for episode in story['episodes']:
        if episode['id'] not in watched:
            break
        done += 1
    return done, done == len(story['episodes']) and bool(saved.get('outro'))


def story_save(state, *, intro=False, story=None, episode=None, outro=False):
    if not isinstance(state.get('storylines'), dict):
        state['storylines'] = {}
    saved = state['storylines']
    before = json.dumps(saved, sort_keys=True)
    if intro:
        saved['intro'] = True
    if story is not None:
        if not isinstance(saved.get('stories'), dict):
            saved['stories'] = {}
        row = saved['stories'].get(str(story['id']))
        if not isinstance(row, dict) or not isinstance(row.get('episodes'), list):
            row = saved['stories'][str(story['id'])] = {'episodes': [], 'outro': False}
        if episode is not None and episode['id'] not in row['episodes']:
            row['episodes'].append(episode['id'])
        if outro:
            row['outro'] = True
    if json.dumps(saved, sort_keys=True) != before:
        save_state(state)


def story_criteria(goals, against):
    rows = []
    for index, (kind, value) in enumerate(goals, 1):
        lost, mode, field, pre, post, single = STORY_GOALS[kind]
        if lost == against:
            rows.append(dict(mode=mode, field=field, condition='>=', value=value, id=index,
                             pre=pre, post=post, post_singular=single))
    return json.dumps(dict(stat_binder=0, stat_conditions=rows))


def story_mission(parent, content, story, episode, order):
    (user, user_name), (opponent, opponent_name) = episode['teams']
    # The launch is refused, so today's clubs stand in for the old ones inside the options only.
    options = singles_options(0, {'TeamType': 'custom_team', 'TeamId': STORY_TEAM}, content['group_id'], 3,
                              SHOWDOWN_DIFFICULTIES[0])
    mini_node(parent, 'SinglesMission', Id=episode['id'], GroupId=STORY_GROUP, SetsId=story['id'],
              Name=episode['name'], Description=episode['description'],
              Large_Texture=story_art('EPISODE', story, order + 1), Order=order, StartDate=0, EndDate=0,
              Timed='false', TimeText='', Repeatable='true', NumGames=1, RewardsXp=0, RewardsStubs=0, RewardsItem=0,
              UnlockCriteriaInitialState=2, UnlockCriteriaType=0, UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
              WinningCriteriaType=0, WinningCriteriaDetail=story_criteria(episode['goals'], False),
              LosingCriteriaType=0, LosingCriteriaDetail=story_criteria(episode['goals'], True),
              PerGameOptions=options, UserJerseyTeamId=user, OppJerseyTeamId=opponent,
              UserAbbreviation=user_name, OppAbbreviation=opponent_name)


def story_art(kind, story, number=None):
    suffix = '' if number is None else '_%02d' % number if isinstance(number, int) else '_' + number
    return f'NGL_{kind}_{story["art"]}{suffix}'


def story_teams(episode):
    """The matchup line: 'KC MONARCHS' is the city KC and the name MONARCHS."""
    fields = {}
    for side, (_, club) in zip('ab', episode['teams']):
        fields[f'team_{side}_city'], _, fields[f'team_{side}_name'] = club.partition(' ')
    return fields


def story_video(name):
    """The name if the player's 1.21 update holds that video whole, else ''. The disc only has working copies, with a
    time code in the picture; the engine reads the finished ones from the update. An episode without a video leads
    back to its story at once. Bink 2 states the file's size at offset 4, so a cut-off copy shows."""
    if not name or not LAYOUT.update:
        return ''
    path = Path(LAYOUT.update, 'PS4', 'UI', 'MOVIES', 'STORYLINE', name + '.BIK')
    try:
        with path.open('rb') as file:
            head = file.read(8)
        whole = head[:3] == b'KB2' and int.from_bytes(head[4:8], 'little') + 8 == path.stat().st_size
    except OSError:
        return ''
    return name if whole else ''


def story_videos(story):
    """[(episode, its video or '')] and the outro's video. The outro has to play something: without its own, the
    story's last one."""
    episodes = [(episode, story_video(episode['video'])) for episode in story['episodes']]
    outro = story_video(story['outro']['video'])
    return episodes, outro or next((video for _, video in reversed(episodes) if video), '')


def story_closed(content):
    """Why the mode cannot open now, or None. Nothing is lost: what was watched stays in the save."""
    if not all(story_videos(story)[1] for story in content['stories']):
        return ("Storylines needs the game's optional 1.21 update. In the launcher, run Set up again and choose "
                'your 1.21 update.')
    # The engine writes "back" once its menu file leads back from a video; a mod's own menu file does not.
    notes = []
    for folder in (('engine', 'user'), ('user',)):
        path = Path(LAYOUT.work).parent.joinpath(*folder, 'storylines.txt')
        try:
            notes.append((path.stat().st_mtime, path.read_text(encoding='ascii')))
        except (OSError, ValueError):
            continue
    if not notes or max(notes)[1] != 'back':
        return "Storylines cannot open while a mod replaces the game's menus. Turn that mod off and start again."
    return None


def story_card(parent, tag, uuid):
    """The reward's real card. Left out while the special cards are not imported."""
    card = next((c for c in all_cards() if c['uuid'] == uuid), None)
    if card is not None:
        parent.append(program_card_item(card, 1, tag=tag))


def story_textures():
    """Pictures only the update holds; the disc's own need no download."""
    content = storylines_content()
    names = []
    for story in content['stories'] if content else ():
        names += [story_art(kind, story) for kind in ('STORYLINE', 'BACKGROUND', 'TITLE', 'LOADING')]
        names += [story_art('EPISODE', story, n) for n in [*range(1, len(story['episodes']) + 1), 'OUTRO', 'RECAP']]
    return tuple(name for name in names if not Path(LAYOUT.base, 'CROSS', 'LIVE', name + '.WEBP').is_file())


def storylines_main(content):
    state = load_state(migrate_team=False)
    response = ET.Element('response')
    watched = story_progress(state)[0] or not story_video(content['intro_video'])
    root = mini_node(response, 'storylines', intro_mission_id=content['intro_mission_id'],
                     intro_watched='true' if watched else 'false')
    story_card(root, 'captain_card', content['captain_card'])
    for story in content['stories']:
        done, outro = story_done(state, story)
        row = mini_node(root, 'storyline', id=story['id'], name=story['name'], position=story['position'],
                        description=story['description'], background_texture=story_art('BACKGROUND', story),
                        storyline_image=story_art('STORYLINE', story), name_texture=story_art('TITLE', story),
                        completed_episodes=done, total_episodes=len(story['episodes']),    # with the outro in, its tile stays locked
                        outro_watched='true' if outro else 'false', outro_title=story['outro']['name'],
                        outro_description=story['outro']['description'],
                        outro_thumbnail=story_art('EPISODE', story, 'OUTRO'),
                        narrative_thumbnail=story_art('EPISODE', story, 'RECAP'))
        story_card(root, 'accolade_card', story['card'])      # the screen takes them by the story's place
        for number, (episode, video) in enumerate(story_videos(story)[0], 1):
            mini_node(row, 'episode', id=episode['id'], episode_number=number, name=episode['name'],
                      description=episode['description'], image=story_art('EPISODE', story, number),
                      video=video, **story_teams(episode))
    return envelope(mini_xml(response)), 'storylines'


def storylines_video(content, query):
    kind = showdown_number(query.get('video_type'))
    response = ET.Element('response')
    # Leaving or skipping a video sends nothing, and an intro that does not count starts again at once. So each
    # video counts when it opens.
    if kind == 0:
        story_save(load_state(migrate_team=False), intro=True)
        mini_node(response, 'storyline_group', intro_mission_id=content['intro_mission_id'],
                  intro_video=content['intro_video'])
        return envelope(mini_xml(response)), 'storylines video'
    story = next((s for s in content['stories'] if s['id'] == showdown_number(query.get('storyline_id'))), None)
    if story is None:
        return envelope(status=1, message='This story is not on the local server.'), 'refused'
    if kind == STORY_VIDEO_OUTRO:
        state = load_state(migrate_team=False)
        if story_done(state, story)[0] == len(story['episodes']):
            story_save(state, story=story, outro=True)
    episodes, outro = story_videos(story)
    row = mini_node(response, 'storyline', storyline_video=outro,
                    outro_mission_id=story['outro_mission_id'] if kind == STORY_VIDEO_OUTRO else 0)
    videos = ET.SubElement(row, 'episode_list')
    # The PS5's recap length includes the outro.
    for video in dict.fromkeys([video for _, video in episodes if video] + [outro]):
        mini_node(videos, 'episode', episode_video=video)
    if kind == STORY_VIDEO_EPISODE:
        wanted = showdown_number(query.get('episode_id'))
        number = next((n for n, e in enumerate(story['episodes'], 1) if e['id'] == wanted), None)
        state = load_state(migrate_team=False)
        if number is None or number > story_done(state, story)[0] + 1:
            return envelope(status=1, message='Watch the episodes before this one first.'), 'refused'
        episode, video = episodes[number - 1]
        mini_node(row, 'current_episode', episode_number=number, current_episode_video=video)
        story_save(state, story=story, episode=episode)
    return envelope(mini_xml(response)), 'storylines video'


def storylines_advance(content, mission_id):
    """The program's own signal after the intro and after an outro. None for other missions."""
    story = next((s for s in content['stories'] if s['outro_mission_id'] == mission_id), None)
    if mission_id != content['intro_mission_id'] and story is None:
        return None
    state = load_state(migrate_team=False)
    if story is None:
        story_save(state, intro=True)
    elif story_done(state, story)[0] == len(story['episodes']):
        story_save(state, story=story, outro=True)
    return envelope('<response><advancement_results state_id="1"/></response>'), 'storylines watched'


def storylines_missions(content, method, query):
    """The Moments requests of the Storylines screen; None when they are not about Storylines."""
    stories = {story['id']: story for story in content['stories']}
    episodes = {e['id']: (s, e, n) for s in content['stories'] for n, e in enumerate(s['episodes'])}

    def numbers(field):
        return [showdown_number(part.strip()) for part in str(query.get(field, '')).split(',') if part.strip()]

    response = ET.Element('response')
    if method == 'get_groups_list':
        if not STORY_OPEN.get():
            return None
        mini_node(response, 'SinglesMissionGroups', ids=STORY_GROUP)
    elif method == 'view_groups':
        if numbers('group_ids') != [STORY_GROUP]:
            return None
        mini_node(ET.SubElement(response, 'SinglesMissionGroups'), 'Group', id=STORY_GROUP, name='The Negro Leagues',
                  Description='', textureLarge='', textureSmall='', unlockCriteriaInitialState=STORY_SET_STATE,
                  unlockCriteriaType=0, unlockCriteriaDesc='', unlockCriteriaDetail='{}', TimeText='', EndDate=0)
    elif method == 'view_sets':
        if numbers('group_ids') != [STORY_GROUP]:
            return None
        parent = ET.SubElement(response, 'SinglesMissionGroup')
        for story in content['stories']:
            texture = story_art('STORYLINE', story)
            mini_node(parent, 'Set', Id=story['id'], GroupId=STORY_GROUP, Name=story['name'],
                      Description=story['description'], TextureLarge=texture, TextureSmall=texture,
                      UnlockCriteriaInitialState=STORY_SET_STATE, UnlockCriteriaType=0,
                      NumGames=len(story['episodes']), UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
                      TimeText='', EndDate=0)
    elif method == 'view_missions':
        wanted = [stories[n] for n in dict.fromkeys(numbers('set_ids')) if n in stories]
        if not wanted:
            return None
        for story in wanted:
            parent = mini_node(response, 'SinglesMissionSet', set_id=story['id'])
            for order, episode in enumerate(story['episodes']):
                story_mission(parent, content, story, episode, order)
    elif method == 'view_missions_by_ids':
        wanted = [episodes[n] for n in dict.fromkeys(numbers('moment_ids')) if n in episodes]
        if not wanted:
            return None
        parent = ET.SubElement(response, 'SinglesMissionSet')
        for story, episode, order in wanted:
            story_mission(parent, content, story, episode, order)
    elif method == 'view_progress':
        wanted = [n for n in numbers('mission_ids') if n in episodes]
        if not wanted:
            return None
        state = load_state(migrate_team=False)
        parent = ET.SubElement(response, 'SinglesMissionProgress')
        for number in wanted:
            story, _, order = episodes[number]
            mini_node(parent, 'Mission', mission_id=number, games_completed=0, data=MOMENT_EMPTY_TOTALS,
                      state=4 if order < story_done(state, story)[0] else 2)
    elif method == 'view_situations':
        wanted = numbers('situation_ids')
        if wanted != [content['group_id']] and (wanted or not STORY_OPEN.get()):
            return None
        program_moment_situation(response, {'name': 'Storylines'}, dict(
            id=content['group_id'], inning=1, cpu_runs=0, user_runs=0, balls=0, strikes=0, outs=0,
            base_runners=(-1, -1, -1)))
    elif method == 'view_teams':
        if numbers('team_ids') != [STORY_TEAM]:
            return None
        return envelope(status=1, message='Episode watched, and the next one is open. '
                                          'Playing the episodes is not possible yet.'), 'refused'
    else:
        return None
    return envelope(mini_xml(response)), 'storylines missions'


def storylines_reply(name, params):
    content = storylines_content()
    query = params_of(params)
    if content is None or not isinstance(query, dict):
        return None
    namespace, _, method = name.rpartition('.')
    if name == 'textures.screen':
        if 'storyline' not in str(query.get('screen', '')).lower():
            STORY_OPEN.set(False)
        return None
    if name == 'mission.advance':
        return storylines_advance(content, showdown_number(query.get('mission_id')))
    if namespace == 'singles_mission':
        return storylines_missions(content, method, query)
    if name == 'storylines_main.view':
        closed = story_closed(content)
        if closed:
            STORY_OPEN.set(False)
            return envelope(status=1, message=closed), 'refused'
        STORY_OPEN.set(True)
        # An open Moment must not answer this screen's requests.
        PROGRAM_MOMENT_CONTEXT.set(None)
        PROGRAM_MOMENT_LAUNCH.set(None)
        PROGRAM_MOMENT_OPPONENT.set(None)
        return storylines_main(content)
    if name == 'storylines.view_progress':
        return storylines_missions(content, 'view_progress', query)
    if name == 'storylines_loading.view':
        story = next((s for s in content['stories'] if s['id'] == showdown_number(query.get('storyline_id'))), None)
        if story is None:
            return None
        response = ET.Element('response')
        mini_node(response, 'storyline', loading_texture=story_art('LOADING', story),
                  name_texture=story_art('TITLE', story))
        return envelope(mini_xml(response)), 'storylines loading'
    if name == 'storylines_video.view':
        return storylines_video(content, query)
    return None


def showdown_start_node(state, run, query):
    index = showdown_number(query.get('node_index'))
    if not (showdown_ready(run) and showdown_terminal(run) is None
            and not showdown_draft_pending(run) and index == len(run.get('moment_results', []))):
        return False
    if run.get('pending_moment') != index or not run.get('pending_loss_on_resume'):
        run['pending_moment'] = index
        run['pending_loss_on_resume'] = True
        save_state(state)
    return True


def showdown_record_result(state, run, query):
    if (not showdown_ready(run) or showdown_terminal(run) is not None
            or showdown_number(query.get('raid_id')) != showdown_raid_id(run)
            or showdown_number(query.get('player_id')) != ACCOUNT_ID):
        return None
    index = showdown_number(query.get('node_index'))
    if index is None or index != run.get('pending_moment') or index != len(run.get('moment_results', [])):
        return
    raw = query.get('raid_success')
    if type(raw) not in (bool, int, str) or raw not in (True, False, 'true', 'false', '0', '1'):
        return
    won = raw in (True, 'true', '1')
    moment = showdown_moments(run)[index]
    begin_game_rewards()
    clear_parallel_xp_result(state)
    if showdown_is_blue(run):
        del run['pending_moment']
        run.pop('pending_loss_on_resume', None)
        account = state['showdown']['blue_test']
        counters = account.setdefault('results', {}).setdefault(str(run['candidate']), {})
        result = 'wins' if won else 'losses'
        counters[result] = counters.get(result, 0) + 1
        if won:
            run['moment_results'].append(True)
            showdown_blue_rotate(account, run)
        save_state(state)
        return won
    rounds = showdown_upgrade_options(run, index, moment) if won else ()
    rng = random.SystemRandom()
    for entry in rounds:
        entry['offers'] = rng.sample(entry['offers'], SHOWDOWN_CHOICES)
        run['draft'].append(entry)
    run.setdefault('moment_results', []).append(won)
    del run['pending_moment']
    run.pop('pending_loss_on_resume', None)
    if not won and moment.ends_run_on_loss:
        run['eliminated'] = True
    if won and (moment.stubs or moment.xp):
        profile = state.setdefault('profile', {})
        profile['stubs'] = profile.get('stubs', 0) + moment.stubs
        profile['xp'] = min(0xffffffff, profile.get('xp', 0) + moment.xp)
    if won and moment.pack_rewards:
        shop = state.setdefault('pack_shop', {})
        product = showdown_reward_pack(moment.pack_rewards['pack_id'])
        for _ in range(moment.pack_rewards['quantity']):
            grant_owned_pack(shop, product)
    if won:  # The hub can also send false to close an unfinished attempt (0xc870e2).
        if not active_title_content().team_affinity:
            affinity_record_game(state, f'showdown:{run["id"]}:{index}',
                                 affinity_squad_clubs(current_squad(run['squad'])), True)
        if run.get('definition') and moment.kind == 4:
            showdown_program_credit(state, run['definition'])
    # Store the result and wallet change together. The consumed index and the
    # terminal state reject retries, including after a reload.
    save_state(state)


def showdown_program_credit(state, definition):
    credit = definition.get('affinity_credit')
    if credit:
        tracks = active_title_content().team_affinity
        migrate_seasonal_affinity(state, tracks)
        saved_tracks = state.setdefault('team_affinity', {}).setdefault('tracks', {})
        for program_id in credit['program_ids']:
            track = tracks.get(program_id)
            if track is None:
                continue
            saved = saved_tracks.setdefault(str(program_id), {})
            saved.setdefault('units', {})[str(definition['id'])] = 1
            saved['points'] = mission_count(saved, 'points') + credit['points']
            seasonal_affinity_grant(state, track, saved)
        if tracks[AFFINITY_PROGRAM_BASE].revised:
            state['team_affinity']['track_claim_revision'] = tracks[AFFINITY_PROGRAM_BASE].revised
        return
    link = definition['program_credit']
    if not link or 'mission_id' not in link:
        settle_linked_program_goal(state, link)
        return
    content = active_title_content()
    mission = content.missions.get(link['mission_id'])
    program = content.programs.get(link['program_id'])
    if mission is not None and program is not None:
        settle_authored_programs(state, {str(mission['id']): mission['target']},
                                 program_id=program['id'], keep_parallel_cycle=True)


def pinned_showdown_boss(item, roster):
    card = card_by_id(item) if item is not None else None
    if card and card['roster_player_id'] == roster and card['display_position'] in ('SP', 'RP', 'CP'):
        return card
    return None


def showdown_bind_opponent(run, cursor):
    moments = showdown_moments(run)
    if cursor >= len(moments):
        SHOWDOWN_OPPONENT.set(None)
        return
    moment = moments[cursor]
    if run.get('definition') and moment.kind == 4:
        SHOWDOWN_OPPONENT.set((moment.opponent, run['boss_item_id'], run['definition']['boss_roster_id']))
    else:
        SHOWDOWN_OPPONENT.set(moment.opponent)


def showdown_cpu_squad(index):
    squad = cpu_squad(index)
    binding = SHOWDOWN_OPPONENT.get()
    if not isinstance(binding, tuple) or binding[0] != index:
        return squad
    _, item, roster = binding
    boss = pinned_showdown_boss(item, roster)
    if boss is None or not squad[3]:
        return squad
    starters, relief = list(squad[3]), list(squad[4])
    first = starters[0]
    # Slot 0 is the starter selected by PerGameOptions. When another Doval
    # variant was already on the Giants roster, exchange its slot with the
    # displaced starter to keep 26 distinct players and all pitching slots.
    starters[0] = boss
    for group, start in ((starters, 1), (relief, 0)):
        for slot in range(start, len(group)):
            if group[slot]['roster_player_id'] == roster:
                group[slot] = first
                return (*squad[:3], starters, relief)
    return (*squad[:3], starters, relief)


def showdown_shared(name, params):
    tutorial = 'arena_tutorial.singles_mission.'
    relevant = ('singles_mission.view_missions_by_ids', 'singles_mission.view_teams',
                tutorial + 'view_situations', 'textures.screen', 'arena_team.view')
    if name not in relevant:
        if name.startswith(tutorial):
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
        return None
    query = params_of(params)
    if not isinstance(query, dict):
        return None
    if name == 'textures.screen':
        screen = str(query.get('screen', '')).lower()
        if screen == 'dd_navdiamonddynasty':
            SHOWDOWN_BLUE_GAME.set(False)
        if screen not in ('r_progress', 'r_startnew', 'r_draft', 'r_perks'):
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
        return None
    if name == 'arena_team.view':
        # The Singles queue can choose the generic team view module for the
        # CPU (0xb57a68). A preceding raid roster request scopes this lookup.
        # The by-team route already serves clubs.
        opponent = SHOWDOWN_OPPONENT.get()
        if isinstance(opponent, tuple):
            opponent = opponent[0]
        if (opponent is not None and 'player_id' not in query and 'mini_run_id' not in query
                and showdown_number(query.get('team_id')) == opponent
                and showdown_number(query.get('squad_type')) in (0, 4)):
            try:
                inner = view_by_team(params)
                if inner:
                    return envelope(inner), 'showdown opponent'
            except Exception as error:
                print(f'Showdown opponent failed ({type(error).__name__})', file=sys.stderr)
            return envelope(status=1, message='The local Showdown opponent could not be prepared.'), 'refused'
        return None
    if name == 'singles_mission.view_missions_by_ids':
        ids = {showdown_number(part.strip()) for part in str(query.get('moment_ids', '')).split(',')}
        blue = SHOWDOWN_BLUE_TEST and ids <= {moment.identifier for moment in showdown_blue_order(0)}
        if blue or ids <= {moment.identifier for moment in SHOWDOWN_LEGACY_MOMENTS}:
            try:
                account = load_state().get('showdown', {})
                run = (account.get('blue_test', {}) if blue else account).get('run')
                return envelope(showdown_mission_definitions(ids, run, blue=blue)), 'showdown definitions'
            except Exception as error:
                print(f'Showdown definitions failed ({type(error).__name__})', file=sys.stderr)
                return envelope(showdown_mission_definitions(ids, blue=blue)), 'showdown neutral'
        if None not in ids:
            account = load_state(migrate_team=False).get('showdown', {})
            runs = {raid_id: entry['run'] for raid_id, entry in showdown_authored_accounts(account) if entry.get('run')}
            definitions = dict(active_title_content().showdowns)
            definitions.update((raid_id, run['definition']) for raid_id, run in runs.items())
            for raid_id, definition in definitions.items():
                if ids <= {node['identifier'] for node in definition['moments']}:
                    run = runs.get(raid_id)
                    return envelope(showdown_mission_definitions(ids, run, definition=definition)), 'showdown definitions'
        SHOWDOWN_SITUATION_RUN.set(None)
        SHOWDOWN_OPPONENT.set(None)
        return None
    situations = name == tutorial + 'view_situations'
    identifier = SHOWDOWN_SITUATION_RUN.get() if situations else query.get('raid_team_id')
    if not showdown_id(identifier) or showdown_id(identifier) == '0' * 32:
        return None
    try:
        state = load_state()
        team_query = {'team_id': identifier}
        account = showdown_entry_account(state.get('showdown', {}), team_query)
        run = showdown_run_for(account.get('run'), team_query)
        if not showdown_ready(run):
            body = '<response><Situations/></response>' if situations else showdown_neutral('raids.view_team')
            return envelope(body), 'showdown neutral'
        if situations:
            return envelope(showdown_situations(run)), 'showdown situations'
        body = showdown_team_reply(state, run)
        cursor = len(run.get('moment_results', []))
        showdown_bind_opponent(run, cursor)
        return envelope(body), 'showdown drafted roster'
    except Exception as error:
        print(f'Showdown {name} failed ({type(error).__name__})', file=sys.stderr)
        if situations:
            return envelope('<response><Situations/></response>'), 'showdown neutral'
        return envelope(status=1, message='The local Showdown roster could not be prepared.'), 'refused'


def showdown_neutral(name, run=None):
    if name == 'raids.enter':
        return showdown_catalogue()
    if name == 'raids.get_picks':
        return showdown_picks()
    if name == 'raids.pick_card':
        return '<response><raid pick_accepted="0"/></response>'
    if name in ('raids.get_progress', 'raids.update_progress', 'raids.join_team'):
        response = ET.Element('response')
        if name == 'raids.update_progress':
            ET.SubElement(ET.SubElement(response, 'NodeRewards'), 'PlayerItems')
        if name == 'raids.join_team':
            ET.SubElement(response, 'TeamId').text = run['id'] if run else ''
        showdown_progress(response, run)
        return mini_xml(response)
    if name == 'raids.view_lineup':
        return ('<response><arena_lineups name="STARTER" draft_state="0" draft_max="0" '
                'is_dd="1" is_season_squad="0" has_ineligible_set="0" has_dh="1" capt_pos="0" capt_pit="0" '
                'curr_season_eligible="1" ovr_limit="99"><season short_name="1" name="Season 1"/>'
                '<stats ovr="0" con="0" pwr="0" spd="0" def="0" pit="0"/>'
                '<lineup/><bench/><starters/><relief/></arena_lineups></response>')
    if name == 'raids.view_team':
        response = ET.Element('response')
        mini_node(response, 'arena_team', id=DD_TEAM_ID, name=SHOWDOWN_NAME, location='', abbreviation='LOC',
                  has_dh=1, is_logo_approved='true', mini_cpu=0, wins=0, losses=0, draft_state=0, capt_pos=0,
                  capt_pit=0, home_uniform_team_id=0, away_uniform_team_id=0)
        mini_node(response, 'arena_players', total=0, appearance_names='', attribute_names=RATING_NAMES,
                  stat_names='ENERGY')
        return mini_xml(response)
    if name == 'raids.rarity_counts':
        response = ET.Element('response')
        counts = ET.SubElement(response, 'counts')
        for index, _ in enumerate(POSAMT_ORDER):
            position = mini_node(counts, 'position', id=index)
            for rarity in range(5):
                mini_node(position, 'rarity', id=rarity, amount=0)
        squads = mini_node(response, 'squads', active=0, has_curr_szn_squad=0)
        mini_node(squads, 'squad', id=0, name=SHOWDOWN_NAME, ovr=0, is_active=1, is_season_squad=0, season_name='')
        options = ET.SubElement(response, 'squad_options')
        ET.SubElement(options, 'existing')
        ET.SubElement(options, 'new')
        return mini_xml(response)
    return {
        'raids.start_node': '<response><raid started="0"/></response>',
        'raids.check_for_draft': '<response><raid needs_draft="0"/></response>',
        'raids.get_filter': '<response><search_filters/></response>',
        'raids.filter_inventory': '<response><arena_cards count="0" total="0"/>'
                                  '<page_stats cur_page="1" max_page="1" total="0" per_page="4"/></response>',
        'raids.captain_info': '<response><captain active="0" enabled="0"/></response>',
    }.get(name)


def showdown_reply(name, params):
    if not name.startswith('raids.'):
        return showdown_shared(name, params)
    if name in ('raids.enter', 'raids.create_team', 'raids.start_node'):
        PROGRAM_MOMENT_LAUNCH.set(None)
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            raise ShowdownRefusal('Invalid Showdown request.')
        state = load_state()
        account = state.get('showdown', {'version': 1})
        if account.get('version') != 1:
            raise ShowdownRefusal('This Showdown save version is unavailable.')
        root_account = account
        account = showdown_entry_account(account, query)
        run = account.get('run')
        kind = 'made'
        if name == 'raids.enter':
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
            SHOWDOWN_BLUE_GAME.set(False)
            inner = showdown_catalogue(root_account.get('run'), root_account.get('blue_test'), authored=root_account)
        elif name == 'raids.create_team':
            created = showdown_create(state, root_account, query)
            inner = f'<response><TeamId>{created["id"]}</TeamId></response>'
        elif name == 'raids.pick_card':
            requested = showdown_id(query.get('raid_team_id', query.get('team_id')))
            matched = run and requested == showdown_id(run['id'])
            accepted = bool(matched and showdown_pick(state, run, query))
            if accepted and showdown_ready(run):
                SHOWDOWN_SITUATION_RUN.set(run['id'])
            inner = f'<response><raid pick_accepted="{int(accepted)}"/></response>'
        elif name in ('raids.pay_entry_fees', 'raids.abandon'):
            abandoned = showdown_id(account.get('last_abandoned'))
            if name == 'raids.abandon' and abandoned and showdown_id(query.get('team_id')) == abandoned:
                return envelope('<response><raid abandoned="1"/></response>'), 'made'
            run = showdown_run_for(run, query, required=True)
            if name == 'raids.pay_entry_fees':
                inner = showdown_pay(state, run, query)
            else:
                if showdown_is_blue(run):
                    showdown_blue_rotate(account, run)
                    SHOWDOWN_BLUE_GAME.set(False)
                account.update(run=None, last_abandoned=run['id'])
                save_state(state)
                SHOWDOWN_SITUATION_RUN.set(None)
                SHOWDOWN_OPPONENT.set(None)
                inner = '<response><raid abandoned="1"/></response>'
        else:
            run = showdown_run_for(run, query)
            if name == 'raids.start_node':
                SHOWDOWN_SITUATION_RUN.set(None)
                SHOWDOWN_OPPONENT.set(None)
                if not showdown_id(query.get('team_id')):
                    run = None
                if showdown_start_node(state, run, query):
                    # This native ACK has no response-body reader (0x9e8460).
                    inner = '<response><raid started="1"/></response>'
                    diagnostic = showdown_is_blue(run)
                    SHOWDOWN_BLUE_GAME.set(diagnostic)
                    if run.get('definition'):
                        showdown_bind_opponent(run, run['pending_moment'])
                    if diagnostic:
                        moment = showdown_moments(run)[run['pending_moment']]
                        kind = f'blue test started {showdown_blue_log(moment)} success=pending'
                    else:
                        kind = f'showdown started node={run["pending_moment"]}'
                else:
                    inner = showdown_neutral(name)
                    kind = 'showdown neutral'
                    index = showdown_number(query.get('node_index'))
                    if run and index is not None and 0 <= index < len(run.get('moment_results', [])):
                        kind = f'showdown ignored settled node={index}'
            elif name == 'raids.update_progress':
                if not showdown_id(query.get('team_id')):
                    run = None
                previous = len(run.get('moment_results', [])) if run else 0
                diagnostic_result = showdown_record_result(state, run, query)
                results = run.get('moment_results', []) if run else []
                kind = 'showdown neutral'
                if showdown_is_blue(run) and diagnostic_result is not None:
                    moment = showdown_moments(run)[previous]
                    disposition = 'advance' if diagnostic_result else 'retry'
                    kind = (f'blue test result {showdown_blue_log(moment)} '
                            f'success={int(diagnostic_result)} {disposition}')
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                elif len(results) > previous:
                    banked = showdown_banked_runs(run)
                    kind = f'showdown result node={previous} success={int(results[-1])} banked={banked}'
                    terminal = showdown_terminal(run)
                    if terminal is not None:
                        kind += ' completed' if terminal == 3 else ' defeated'
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                    if run.get('definition'):
                        SHOWDOWN_OPPONENT.set(None)
                inner = showdown_neutral(name, run)
            elif name == 'raids.get_picks':
                inner = showdown_picks(run)
                if showdown_draft_pending(run) and showdown_ready(run):
                    kind = f'showdown upgrade round={len(run["picks"]) + 1}/{len(run["draft"])}'
            elif name == 'raids.view_lineup' and run:
                inner = showdown_lineup(run)
            elif name == 'raids.check_for_draft':
                needs_draft = int(showdown_draft_pending(run))
                if showdown_ready(run):
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                inner = f'<response><raid needs_draft="{needs_draft}"/></response>'
                kind = f'showdown needs_draft={needs_draft}'
            elif name == 'raids.view_team' and run:
                inner = showdown_team_reply(state, run)
            elif name == 'raids.rarity_counts':
                squad = run['squad'] if run else {}
                inner = rarity_counts(params, squad, {'name': SHOWDOWN_NAME})
            else:
                if name == 'raids.get_progress' and showdown_ready(run):
                    if showdown_is_blue(run) and 'pending_moment' not in run:
                        SHOWDOWN_BLUE_GAME.set(False)
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                    results = run.get('moment_results', [])
                    cursor = len(results)
                    next_node = (f'{cursor} moment={showdown_moments(run)[cursor].identifier}'
                                 if showdown_terminal(run) is None else 'none')
                    kind = f'showdown progress next_node={next_node} banked={showdown_banked_runs(run)}'
                inner = showdown_neutral(name, run)
        if not inner:
            if name == 'raids.skip_ahead':
                raise ShowdownRefusal('Play each rally before entering the final boss.')
            raise ShowdownRefusal('This Showdown action is not available on the local server.')
        return envelope(inner), kind
    except Exception as error:
        if not isinstance(error, ShowdownRefusal):
            print(f'Showdown {name} failed ({type(error).__name__})', file=sys.stderr)
        neutral = showdown_neutral(name)
        if neutral is not None:
            return envelope(neutral), 'showdown neutral'
        message = str(error) if isinstance(error, ShowdownRefusal) else 'The local Showdown request could not be completed.'
        return envelope(status=1, message=escape_mini_attr(message)), 'refused'


# ---------------------------------------------------------------- My Inventory: items that are not player cards
# Study: reports\online\proposals\inventory-numbering.md (2026-11-19). type_id: 0 MLB player,
# 1 stadium, 2 equipment, 3 sponsorship, 4 card pack, 5 souvenir, 6 choice pack, 7 unlockable, 8 perk, 9 archetype,
# 10 stadium prop, 11 pitch. Every item is drawn by the same card template. Operands that MUST be numbers on a row:
# type_id, is_live_set, captained; slot_type_id on equipment; sub_category_id on unlockables (10000-10008 choose
# the layout; 10005 profile icon reads texture_name_lg, 10006 banner reads texture_name_sm). Pictures are names
# looked up among the disc's CROSS\LIVE\*.WEBP stems and the front-end texture bank; a sponsorship draws its
# brand's logo from brand_id instead. Records come from the catalogue snapshot (and the disc's own item table for
# perks); which pictures exist is checked against the disc, with a generic picture of the kind as the fallback.
ITEM_TYPE = {'Stadium': 1, 'Equipment': 2, 'Sponsorship': 3, 'Unlockable': 7, 'Perk': 8}
ITEM_FILE = {'Stadium': 'stadium', 'Equipment': 'equipment', 'Sponsorship': 'sponsorship', 'Unlockable': 'unlockable', 'Perk': 'perk'}
ITEM_ID_BASE = {'Stadium': 200000, 'Equipment': 210000, 'Sponsorship': 220000, 'Unlockable': 230000, 'Perk': 240000}
STADIUM_ART = {'HUBERT_H_HUMPHREY_METRODOME': 'STADIUM_HUBERT_H_HUMPHREY', 'SOUTH_SIDE_PARK_NLB': 'STADIUM_SOUTHSIDE_PARK_NLB',
               'YANKEE_STADIUM_1976_2008': 'STADIUM_YANKEE_STADIUM_OLD', 'SPORTSMAN_S_PARK': 'STADIUM_SPORTSMANS_PARK'}
SLOT_ART = {0: 'COLLECT_EQUIPMENT_BATS', 1: 'COLLECT_EQUIPMENT_BATTINGGLOVES', 2: 'COLLECT_EQUIPMENT_FIELDINGGLOVES',
            3: 'COLLECT_EQUIPMENT_CLEATS', 4: 'COLLECT_EQUIPMENT_CATCHERMASKS', 5: 'COLLECT_EQUIPMENT_CHESTPROTECTORS',
            6: 'COLLECT_EQUIPMENT_LEGGUARDS', 7: 'COLLECT_EQUIPMENT_ELBOWGUARDS', 8: 'COLLECT_EQUIPMENT_SHINGUARDS',
            9: 'COLLECT_EQUIPMENT_WRISTGUARDS', 10: 'COLLECT_EQUIPMENT_COMPRESSIONSLEEVES', 11: 'COLLECT_EQUIPMENT_BATGRIPS',
            12: 'COLLECT_EQUIPMENT_EYEWEAR', 13: 'COLLECT_EQUIPMENT_RITUALS', 14: 'COLLECT_EQUIPMENT_SOCKS'}
UNLOCKABLE_ART = {10000: 'COLLECT_UNLOCKABLES_ANIMATIONS', 10004: 'COLLECT_UNLOCKABLES_ANIMATIONS', 10001: 'COLLECT_UNLOCKABLES_STADIUMSOUNDS',
                  10002: 'COLLECT_UNLOCKABLES_AUDIOCALLS', 10003: 'COLLECT_UNLOCKABLES_AUDIOCALLS', 10007: 'COLLECT_UNIFORMS',
                  10008: 'COLLECT_UNIFORMS'}
PERK_CATEGORY = {'power': 0, 'contact': 0, 'vision': 0, 'clutch': 0, 'discipline': 0, 'bunt': 0, 'fielding': 1, 'arm': 1,
                 'reaction': 1, 'blocking': 1, 'speed': 2, 'steal': 2, 'baserunning': 2, 'break': 3, 'control': 3, 'velocity': 3,
                 'stamina': 3, 'k/9': 3, 'h/9': 3, 'bb/9': 3, 'hr/9': 3}      # GUESS from the perk's name: 0 hitting, 1 fielding, 2 baserunning, 3 pitching
_inventory = None


def _item_key(value):
    import html, re as _re
    text = html.unescape(str(value)).lower().replace('^r^', '').replace('^t^', '').replace('®', '').replace('™', '')
    return _re.sub(r'[^a-z0-9]', '', text)


def _item_slug(value):
    import html, re as _re
    text = html.unescape(str(value)).replace('®', '').replace('™', '').replace('&reg;', '').replace('&trade;', '')
    return _re.sub(r'[^A-Z0-9]+', '_', text.upper()).strip('_')


# Model IDs in fixed rarity order. Never renumber an earned piece when a
# catalogue arrives. The 260000 block is outside the imported item ranges.
GEAR_IN_SHOP = False
DISC_GEAR = (
    (1, 2, 3, 46, 189, 313, 314, 315, 316, 245),
    (22, 23, 24, 369, 137, 270, 272, 284, 447, 372),
    (37, 38, 39, 60, 34, 36, 35, 70, 71, 81),
    (17, 18, 16, 136, 15, 14, 126, 127, 128, 528),
)
GEAR_TIERS = ('Bronze',) * 4 + ('Silver',) * 3 + ('Gold',) * 2 + ('Diamond',)


def add_disc_gear(inv, defs):
    with open(os.path.join(EQUIP_STOCK, 'EQUIPMENT', 'MLBEQUIPMENT.JSON'), encoding='utf-8-sig') as file:
        data = json.load(file)
    models = {m['id']: m for m in data['eqlist'] if m['enb']}
    makers = {m['id']: m['name'] for m in data['makers']}
    slots = {int(s.get('id')): s.get('name') for s in defs.findall('./slot_types/slot_type')}
    stats = {int(a.get('id')): a.get('name') for a in defs.findall('./attribute_types/attribute_type')}
    rows = []
    for slot, ids in enumerate(DISC_GEAR):
        # Local flat boosts, one per piece. The client reads signed stat values.
        stat = stats.get((3, 1, 17, 12)[slot])
        for model_id, rarity in zip(ids, GEAR_TIERS):
            model = models.get(model_id)
            if not model or model['type'] != EQUIP_MODEL_TYPE[slot] or slot not in slots or not stat:
                continue
            brand = makers.get(model['brand'])
            if not brand or _item_key(brand) not in inv['brands']:
                continue
            rows.append(dict(item_id=260000 + model_id, uuid=f'disc-gear-{model_id}', quantity=1,
                             name=model['name'], slot=slots[slot], brand=brand, rarity=rarity,
                             attribute_names=[stat], attribute_values=[RARITY_ID[rarity]], no_sell=1))
    if GEAR_IN_SHOP:
        inv['catalogue']['Equipment'] = rows
    else:
        inv['ballplayer_only'] = rows


def ballplayer_models(inv):
    """The RTTS templates and art also cover models outside the DD catalogue."""
    return list(inv.get('catalogue', {}).get('Equipment', ())) + inv.get('ballplayer_only', [])


def inventory_data():
    """Disc indexes and catalogue records for the non-card item kinds (built once)."""
    global _inventory
    if _inventory is not None:
        return _inventory
    import ast
    import xml.etree.ElementTree as _ET
    disc = LAYOUT.base
    inv = {'brands': {}, 'slots': {}, 'stems': set(), 'perks': {}, 'records': {}, 'catalogue': {}}
    try:
        defs = _ET.parse(os.path.join(disc, 'FRONTEND', 'RTTS', 'INVENTORYDATA.XML'))
        inv['brands'] = {_item_key(x.get('name')): int(x.get('id')) for x in defs.findall('./brands/brand')}
        inv['brands'].update({'underarmour': 7, 'lizardskins': 16, 'lizardskin': 16, '100eyewear': 31, '100percent': 31, 'ariagear': 36,
                              'aria': 36, 'absolutelyridiculous': 36, 'cooperstown': 37, 'cooperstownbatco': 37, 'blast': 38,
                              'blastmotion': 38, 'newera': 39, 'force3': 40, 'force3progear': 40})
        for short, full in (('birdman', 'birdmanbats'), ('chandler', 'chandlerbats'), ('axe', 'axebat')):
            if full in inv['brands']:
                inv['brands'].setdefault(short, inv['brands'][full])
        inv['slots'] = {_item_key(x.get('name')): int(x.get('id')) for x in defs.findall('./slot_types/slot_type')}
        inv['slots'].update({'catchermask': 4, 'catchersmask': 4, 'batgrip': 11, 'batgrips': 11, 'legguard': 6, 'wristguard': 9,
                             'sock': 14, 'cleat': 3})
        for x in defs.findall("./items/item[@type_id='8']"):
            inv['perks'][_item_key(x.get('name'))] = dict(x.attrib)
        try:
            add_disc_gear(inv, defs)
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f'disc gear unavailable ({type(error).__name__})', file=sys.stderr)
        inv['stems'] = {f[:-5].upper() for f in os.listdir(os.path.join(disc, 'CROSS', 'LIVE')) if f.upper().endswith('.WEBP')}
        with open(os.path.join(disc, 'PS4', 'UI', 'FRONTEND', 'FRONTEND.TEX'), 'rb') as f:
            head = f.read(0x30)
            if head[:8] == b'IFF0TX00':
                for _ in range(struct.unpack_from('<I', head, 0x14)[0]):
                    inv['stems'].add(f.read(0xa0).split(b'\0', 1)[0].decode('ascii', 'replace').upper())
    except Exception as e:
        print('inventory: disc indexes incomplete (%r)' % (e,))
    if CARD_SOURCE == 'disc' or not os.path.isdir(CATALOGUE_DIR):
        inv['catalogue']['Perk'] = [
            dict(name=perk['name'], item_id=int(perk['id']), uuid=f"disc-perk-{perk['id']}",
                 quantity=1, rarity=rarity)
            for perk in inv['perks'].values()
            for rarity, number in RARITY_ID.items()
            if perk.get('rarity_id') == str(number) and perk['id'].isdigit()
        ]
        if not os.path.isdir(CATALOGUE_DIR):
            _inventory = inv
            return inv
    try:
        snap = CATALOGUE_DIR
        day = os.path.join(snap, sorted(os.listdir(snap))[-1])
        owned = {}
        ownfile = os.path.join(day, 'inventory-owned.json')
        if COLLECTION == 'mine' and os.path.exists(ownfile):
            with open(ownfile, encoding='utf-8') as file:
                owned = json.load(file)['items']
        inv['equip_ownership_known'] = COLLECTION != 'mine' or bool(owned)
        for kind, short in ITEM_FILE.items():
            have = {r['uuid']: r for r in owned.get(short, [])} if owned else None
            rows = []
            catalogue = []
            path = os.path.join(day, 'items-%s.json' % short)
            if os.path.exists(path):
                with open(path, encoding='utf-8') as file:
                    definitions = json.load(file)
                for n, r in enumerate(sorted(definitions, key=lambda r: r['uuid'])):
                    if kind == 'Equipment' and n >= 10000:    # reserve 210000..219999 for imports
                        break
                    item = dict(r, item_id=ITEM_ID_BASE[kind] + n, quantity=1, no_sell=0)
                    if kind == 'Equipment':
                        owned_record = have.get(r['uuid'], {}) if have is not None else {}
                        item['equip_no_sell'] = owned_record.get('no_sell', r.get('no_sell'))
                    catalogue.append(item)
                    if have is None or r['uuid'] in have:
                        qty = int(have[r['uuid']].get('qty', 1)) if have is not None else 1
                        rows.append(dict(item, quantity=qty,
                                         no_sell=1 if have is not None and str(have[r['uuid']].get('no_sell')) == 'True' else 0))
            elif have is not None:                       # perks: no catalogue file; the owned row's first cell is the name
                for n, r in enumerate(sorted(have.values(), key=lambda r: r['uuid'])):
                    cells = r.get('cells')
                    cells = ast.literal_eval(cells) if isinstance(cells, str) else (cells or [])
                    if cells:
                        rows.append({'uuid': r['uuid'], 'name': cells[0], 'rarity': 'Common', 'item_id': ITEM_ID_BASE[kind] + n,
                                     'quantity': int(r.get('qty', 1)), 'no_sell': 1 if str(r.get('no_sell')) == 'True' else 0})
            inv['records'][kind] = rows
            if catalogue or rows or kind not in inv['catalogue']:
                if kind == 'Equipment':
                    catalogue = inv['catalogue'].get(kind, []) + catalogue
                inv['catalogue'][kind] = catalogue or rows
    except Exception as e:
        print('inventory: catalogue records incomplete (%r)' % (e,))
    _inventory = inv
    return inv


def inventory_item(kind, r, **extra):
    """One <item .../> of a non-card kind, or None when a required operand cannot be given."""
    import ast, html
    inv = inventory_data()
    stems = inv['stems']
    name = html.unescape(str(r['name'])).replace('®', '').replace('™', '')
    a = {'id': r['item_id'], 'item_id': r['item_id'], 'uuid': r['uuid'], 'type_id': ITEM_TYPE[kind], 'name': name,
         'rarity_id': RARITY_ID.get(str(r.get('rarity', 'Common')).title(), 0), 'quantity': r['quantity'], 'no_sell': r.get('no_sell', 0),
         'is_live_set': 0, 'captained': 0, 'captain': 0, 'is_discovered': 0, 'has_rank_change': 0, 'in_squad': 0}
    if r.get('description'):
        a['description'] = html.unescape(str(r['description']))
    slug = _item_slug(r['name'])
    field, candidates = 'texture_name', []
    if kind in ('Equipment', 'Sponsorship'):
        brand = html.unescape(str(r.get('brand', ''))).replace('®', '').strip()
        a['brand_name'] = brand
        brand_id = inv['brands'].get(_item_key(brand))
        if brand_id is not None:
            a['brand_id'] = brand_id
    if kind == 'Stadium':
        for src, dst in (('built', 'built'), ('surface', 'display_grass'), ('elevation', 'display_elevation'), ('capacity', 'display_capacity')):
            if r.get(src) not in (None, ''):
                a[dst] = r[src]
        nlb = slug[4:] + '_NLB' if slug.startswith('NLB_') else slug
        candidates = [STADIUM_ART.get(nlb), 'STADIUM_' + nlb, 'COLLECT_STADIUMS_CLASSIC']
    elif kind == 'Equipment':
        slot = inv['slots'].get(_item_key(r.get('slot', '')))
        if slot is None:
            return None                                  # slot_type_id is an operand of the card template
        a['slot_type_id'], a['slot_type_name'], a['is_official'] = slot, r.get('slot', ''), 0
        lists = []
        for k in ('attribute_names', 'attribute_values'):
            v = r.get(k)
            try:
                v = ast.literal_eval(v) if isinstance(v, str) and v.strip().startswith('[') else (v or [])
            except (ValueError, SyntaxError):
                v = []
            lists.append(list(v) if isinstance(v, (list, tuple)) else [])
        pairs = list(zip(*lists))
        a['total_attributes'] = len(pairs)
        for i, (label, value) in enumerate(pairs):
            # The value must be a bare NUMBER: the panel formats it with COLOR_NEG (0xa1b0b3 inside 0xa1a970) and adds
            # the sign itself. The catalogue writes "+9"; sent as it was, that crashed Team Equipment in run 94.
            try:
                number = int(str(value).replace('+', '').strip())
            except ValueError:
                number = 0
            a['attribute_%d_short_name' % i], a['attribute_%d_value' % i] = label, number
        prefix = {0: 'BATSKIN_', 13: 'RITUAL_', 14: 'SOCK_'}.get(slot)
        candidates = [slug, prefix + slug if prefix else None, 'BAT3_' + slug if slot == 0 else None, SLOT_ART.get(slot),
                      'COLLECT_STARTER_EQUIPMENT']
    elif kind == 'Sponsorship':
        if r.get('bonus'):
            a['bonus_0_name'] = r['bonus']
        if 'brand_id' not in a:
            return None                                  # the face is the brand's logo; without it there is nothing to draw
    elif kind == 'Unlockable':
        try:
            sub = int(r['sub_category_id'])
        except (KeyError, TypeError, ValueError):
            return None                                  # sub_category_id is the SUBINT operand
        a['sub_category_id'] = sub
        a.update(equip_vanity(r, inv))
        if str(r.get('category_id', '')).lstrip('-').isdigit():
            a['category_id'] = int(r['category_id'])
        if sub == 10005:
            field, candidates = 'texture_name_lg', ['ICON_' + slug + '_LG', 'ICON_8BIT_LG']
        elif sub == 10006:
            field, candidates = 'texture_name_sm', ['PROFILEBANNER_' + slug + '_SM', 'PROFILEBANNER_80S_RETRO_SM']
        else:
            candidates = ['UNI_' + slug if sub in (10007, 10008) else None, slug, UNLOCKABLE_ART.get(sub), 'COLLECT_STARTER_UNLOCKABLE']
    else:                                                # a perk: the disc's own definition supplies picture and text
        d = inv['perks'].get(_item_key(r['name']), {})
        if d.get('description') and 'description' not in a:
            a['description'] = d['description']
        if d.get('rarity_id', '').isdigit():
            a['rarity_id'] = int(d['rarity_id'])
        words = _item_key(a.get('description', '') + ' ' + name)
        a['attribute_category'] = next((v for k, v in PERK_CATEGORY.items() if _item_key(k) in _item_key(name)),
                                       next((v for k, v in PERK_CATEGORY.items() if _item_key(k) in words), 0))
        import re as _re
        plain = _re.sub(r'_(I|II|III|IV|V)$', '', slug)                # "Break III" uses the picture perk_icon_break
        level = {'I': 1, 'II': 2, 'III': 3}.get(slug[len(plain) + 1:])  # GUESS: level I bronze, II silver, III gold
        if level and not d.get('rarity_id', '').isdigit():
            a['rarity_id'] = level
        candidates = [d.get('texture_name'), 'PERK_ICON_' + slug, 'PERK_ICON_' + plain, 'COLLECT_UTILITY_PERKS']
    if candidates:
        pick = extra.get(field) or a.get(field) or next((s for s in candidates if s and s.upper() in stems), None)
        if pick is None:
            return None
        a[field] = pick
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    a.update(extra)
    return '<item %s/>' % ' '.join('%s="%s"' % (k, esc(v)) for k, v in a.items())


def owned_inventory_rows(kind, state=None):
    inventory = inventory_data()
    base = inventory['records'].get(kind, [])
    if state is None:
        state = load_state()
    gains = state.get('pack_shop', {}).get('gained_items', {}).get(kind, {})
    locked = collection_locked_uuids(state)
    if not gains:
        return [dict(row, no_sell=1) if row['uuid'] in locked else row for row in base] if locked else base
    by_uuid = {row['uuid']: row for row in base}
    for row in inventory['catalogue'].get(kind, []):
        card_id = row['uuid']
        gained = gains.get(card_id, 0)
        if gained:
            original = by_uuid.get(card_id)
            by_uuid[card_id] = dict(original or row, quantity=(original['quantity'] if original else 0) + gained,
                                    no_sell=original.get('no_sell', 0) if original else 1)
    return [dict(row, no_sell=1) if row['uuid'] in locked else row for row in by_uuid.values()]


# Definition-backed equipment. These are JSON model types, not inventory slot IDs.
EQUIP_MODEL_TYPE = (0, 1, 3, 2, 10, 11, 15, 9, 12, 14, 13, 8, 7, None, None)
EQUIP_ALLOW_NEUTRAL = True
EQUIP_STOCK = os.path.join(LAYOUT.base, 'FRONTEND')


class Wearable(NamedTuple):
    slot: int
    fields: dict
    stats: list
    matched: bool


def equip_values(record, attr_ids):
    """Pair real display labels with the native stat IDs and signed integer values."""
    import ast
    def sequence(k):
        value = record.get(k, [])
        if isinstance(value, str):
            value = ast.literal_eval(value) if value.strip() else []
        if not isinstance(value, (list, tuple)):
            raise ValueError('invalid equipment attribute list')
        return value

    if 'attribute_names' not in record or 'attribute_values' not in record:
        return None
    try:
        labels, values = sequence('attribute_names'), sequence('attribute_values')
        if len(labels) != len(values) or len(values) > 5:
            return None
        stats = []
        for label, value in zip(labels, values):
            if not re.fullmatch(r'[+-]?[0-9]+', str(value).strip()):
                return None
            number = int(value)
            # The team-slot copy sign-extends the low byte of each attribute value.
            if not -128 <= number <= 127:
                return None
            idx = attr_ids.get(_item_key(label))
            if idx is None:
                return None
            stats.append((idx, str(label), number))
        return stats
    except (SyntaxError, ValueError, TypeError):
        return None


def equip_registry():
    inv = inventory_data()
    cache_key = ('equip_registry', EQUIP_ALLOW_NEUTRAL)
    if cache_key in inv:
        return inv[cache_key]
    empty = {'equipment':{}, 'uniforms':{}, 'stock_perks':{}, 'native_ids':set(),
             'version':None, 'xml':'<response/>', 'hidden':{}}
    if not (ballplayer_models(inv) or inv['records'].get('Equipment')):
        return empty
    try:
        info = build_equip_registry(inv)
    except (OSError, ET.ParseError, ValueError, KeyError, TypeError) as error:
        print(f'equipment definitions unavailable ({type(error).__name__})', file=sys.stderr)
        return empty
    inv[cache_key] = info
    return info


# The .PS4 option rows link a native appearance property/style to a named TEX
# descriptor. The equipment inventory slot enum is different from both.
FACE_PROPERTIES = (278, 293, 266, 379, 397, 407, 412, 304, 313, 341, 346, 284, 325)
FACE_GENERICS = ('GENERIC_BAT_1','GENERIC_BG_1','GENERIC_FG_1','GENERIC_CLEAT_1',
                 'GENERIC_CM_TRADITIONAL','GENERIC_CP_1','GENERIC_LG_1','GENERIC_EG_SMALL',
                 'GENERIC_SHING_1','GENERIC_WG_1','GENERIC_CS_1','GENERIC_GRIP_1',
                 'GENERIC_SG_1','RITUAL_COIN','SOCK_STANCE_THESHOW23')


def face_key(value):
    import html
    return _item_key(re.sub(r'\^[A-Za-z]\^', '', html.unescape(str(value))))


def face_hash(text):
    h = 0
    for ch in text.lower():
        h = ((h << 8 | h >> 24) & 0xffffffff) ^ ord(ch)
    return h | 0x80000000


def face_model_codes(text):
    return {w.lower() for w in re.findall(r'[A-Za-z0-9]+',str(text))
            if len(w) >= 3 and any(c.isdigit() for c in w) and any(c.isalpha() for c in w)}


def face_model_key(text):
    # Only strip a colour suffix. A different model with the same brand stays distinct.
    return face_key(re.sub(r'(?:[\s(/,\-]+(?:black|white|navy|blue|red|grey|gray|green|yellow|pink|purple|orange|tan|brown)\b[)\s]*)+$',
                           '', str(text), flags=re.I))


class FaceFile(NamedTuple):
    path: str
    descriptor: bytes
    surface: bytes
    header: bytes
    offset: int
    size: int


def face_bank(path):
    """Index the v7 PS4 one-surface-per-image layout used by CreatePlayerOptions."""
    with open(path, 'rb') as f:
        head = f.read(48)
        if len(head) != 48 or head[:8] != b'IFF0TX00' or head[16:20] != b'PS4\0':
            raise ValueError('unexpected equipment texture bank')
        version, = struct.unpack_from('<I', head, 8)
        count, reserved, surfaces, packed, raw = struct.unpack_from('<5I', head, 20)
        data_start = 48 + 200 * count
        if version != 7 or reserved or surfaces != count or not 0 < count < 8192 or data_start + packed != os.fstat(f.fileno()).st_size:
            raise ValueError('unsupported equipment bank layout')
        descriptors = [f.read(160) for _ in range(count)]
        result = {}
        for desc in descriptors:
            surf = f.read(40)
            name = desc[:64].split(b'\0')[0].decode('ascii').upper()
            size, pos, raw_pos, raw_size = struct.unpack_from('<4I', desc, 0x50)
            if (pos + size > packed or raw_pos + raw_size > raw or size == 0
                    or struct.unpack_from('<I',desc,0x74)[0] != 1
                    or struct.unpack_from('<II',surf) != (0, raw_size)):
                raise ValueError('inconsistent equipment texture descriptor')
            result[name] = FaceFile(path, desc, surf, head, data_start + pos, size)
    return result


def face_payload(src):
    if not 0 < src.size <= 512*1024:
        raise ValueError('outside equipment picture budget')
    with open(src.path, 'rb') as f:
        f.seek(src.offset)
        body = f.read(src.size)
    if len(body) != src.size:
        raise ValueError('incomplete equipment picture')
    if not src.descriptor:
        if body[:4] != b'RIFF' or body[8:12] != b'WEBP':
            raise ValueError('invalid equipment WebP')
        return body, '.webp'
    # Rebase the two bank-relative payload offsets. Preserve the original native
    # descriptor, surface format, swizzle, and compressed pixels.
    head, desc = bytearray(src.header), bytearray(src.descriptor)
    pad = (-len(body)) % 16
    raw_size, = struct.unpack_from('<I', desc, 0x5c)
    struct.pack_into('<5I', head, 20, 1, 0, 1, len(body) + pad, raw_size)
    struct.pack_into('<II', desc, 0x54, 0, 0)
    return bytes(head + desc + src.surface + body + bytes(pad)), '.tex'


def face_options(path, stems):
    """Yield slot, style, original option label and its actual texture stem."""
    with open(path, 'rb') as f:
        data = f.read()
    base = data.index(b'VOIDASS0') + 16
    def ptr(at):
        return struct.unpack_from('<Q',data,at)[0]
    props = base + ptr(base+16)
    start, end = base + ptr(base+64), base + ptr(base+72)
    if not (props < start <= end <= len(data)) or (end-start) % 16:
        raise ValueError('unexpected equipment option table')
    hashes = {face_hash(s):s for s in stems}
    for tex, pair in struct.iter_unpack('<QQ',data[start:end]):
        prop, style = pair & 0xffff, pair >> 16
        if prop not in FACE_PROPERTIES or tex not in hashes:
            continue
        node = props + prop*88
        table = node + struct.unpack_from('<q',data,node+48)[0]
        pos = base + ptr(table+8*style)
        label = data[pos:data.index(b'\0',pos)].decode('utf-8', errors='replace')
        yield FACE_PROPERTIES.index(prop), style, label, hashes[tex]


def equipment_face_index(disc, update):
    sources, exact, variants, codes, brands = {}, {}, {}, {}, {}
    aliases = {'ls':'louisvilleslugger','rawling':'rawlings',
               'ua':'underarmour','underarmor':'underarmour','cooperstownbatco':'cooperstown',
               'cooperstownbat':'cooperstown','birdmanbats':'birdman','chandlerbats':'chandler',
               'dingerbats':'dinger','axebat':'axe','p100':'100percent','100eyewear':'100percent'}
    def brand(name):
        k = face_key(name)
        return aliases.get(k,k)
    def add(table, key, stem):
        table.setdefault(key, []).append(stem)
    def label(slot, maker, text, stem):
        k = face_key(text)
        if not k or k.startswith('tba') or 'placeholder' in k or stem.startswith('GENERIC_'):
            return
        for word in {k,k.removeprefix(maker) if maker else k,k.removeprefix('batskin')} - {''}:
            add(exact, (slot, maker, word), stem)
            add(exact, (slot, '', word), stem)
        if maker:
            add(variants, (slot,maker,face_model_key(text).removeprefix(maker)), stem)
            for code in face_model_codes(text):
                add(codes,(slot,maker,code),stem)
            add(brands, (slot,maker), stem)

    # Sources are discovered under fixed package paths. The request never supplies a path.
    editions = []
    for is_update, root in ((False,disc),(True,update)):
        if root is None:
            continue
        folder = os.path.join(root,'CROSS','LIVE')
        try:
            filenames = sorted(os.listdir(folder))
        except OSError:
            filenames = []
        loose = set()
        for filename in filenames:
            stem, ext = os.path.splitext(filename.upper())
            if ext != '.WEBP' or not stem.startswith(('BATSKIN_', 'BAT3_', 'SOCK_', 'RITUAL_')):
                continue
            slot = 14 if stem.startswith('SOCK_') else 13 if stem.startswith('RITUAL_') else 0
            loose.add(stem)
            path = os.path.join(folder,filename)
            sources.setdefault(stem,(slot, is_update, path if is_update else None))
        ui = os.path.join(root,'PS4','UI','CREATEPLAYEROPTIONS')
        try:
            bank = face_bank(ui+'.TEX')
            opts = list(face_options(ui+'.PS4', bank))
        except (OSError, ValueError, struct.error):
            bank, opts = {}, []
        try:
            with open(os.path.join(root,'FRONTEND','EQUIPMENT','MLBEQUIPMENT.JSON'), encoding='utf-8-sig') as f:
                models = json.load(f)
        except (OSError,ValueError):
            models = {}
        makers = {r['id']:brand(r['name']) for r in models.get('makers',[])}
        rows = {(r['type'],r['style']):r for r in models.get('eqlist',[]) if r.get('enb')}
        for slot, style, title, stem in opts:
            sources.setdefault(stem,(slot, is_update, bank[stem]))
            row = rows.get((EQUIP_MODEL_TYPE[slot],style))
            maker = makers.get(row['brand'],'') if row else ''
            label(slot,maker,title,stem)
            if row and face_key(row['name']) != 'tbd':
                label(slot,maker,row['name'],stem)
        editions.append(loose)
    # Loose skin names are their own item pictures, even when the create-player
    # model table points several skins to the same generic thumbnail.
    loose_names = {}
    for stem in sorted(set.union(*editions)):
        slot = sources[stem][0]
        tail = stem.split('_',1)[1]
        key = face_key(tail)
        loose_names[slot,key] = stem
        if stem.startswith('SOCK_STANCE_'):
            loose_names[slot,key.removeprefix('stance')] = stem
            add(brands,(slot,'stance'),stem)
        for token in ('louisvilleslugger','victus','rawlings','cooperstown','dinger','ls'):
            if key.startswith(token):
                maker = brand(token)
                shortened = key[len(token):]
                if shortened:
                    add(exact,(slot,maker,shortened),stem)
                    add(brands,(slot,maker),stem)
                break
    return sources, loose_names, exact, variants, codes, brands, brand


def equipment_face_choices(row, index, slot):
    sources, loose, exact, variants, codes, brands, brand_key = index
    name = row['name']
    key = face_key(name).removeprefix('batskin')
    maker = brand_key(row.get('brand',''))
    if maker in ('', 'batskin', 'batskins'):
        # Some skins list "Bat Skin" as their brand; use a spelled-out maker
        # only when the item name actually starts with that brand.
        candidates = [b for s,b in brands if s == slot and key.startswith(b)]
        if candidates:
            maker = max(candidates, key=len)
    def own(stem):
        return 'own_update' if sources[stem][1] else 'own_disc'
    for field in ('texture_name','feimage'):
        stem = str(row.get(field,'')).strip().upper().removesuffix('.WEBP').removesuffix('.TEX')
        if stem in sources and sources[stem][0] == slot:
            yield stem, own(stem)
    keys = [key, key.removeprefix(maker) if maker else key]
    if slot == 0 and 'cityconnect' in key:
        tail = key.replace('cityconnect','').removeprefix('nike').removesuffix('nike')
        for abbr,city,team in MLB_TEAMS:
            short = {'ARI':'AZ','CHW':'CWS','WAS':'WSH'}.get(abbr,abbr)
            if tail in (face_key(city+team),face_key(team),face_key(abbr)):
                keys.insert(0,'cityconnect'+short.lower())
    if slot == 13 and key == 'goodlucktiki':
        keys.insert(0,'tiki')
    for k in keys:
        stem = loose.get((slot,k))
        if stem:
            yield stem, own(stem)
    ambiguous = []
    for k in keys:
        matches = list(dict.fromkeys(exact.get((slot,maker,k), []))) if maker else []
        if not matches:
            possible = set(exact.get((slot,'',k), []))
            if maker and (slot,maker) in brands:
                possible.intersection_update(brands[slot,maker])
            matches = sorted(possible) if len(possible) == 1 else []
        if len(matches) == 1:
            yield matches[0], own(matches[0])
        else:
            ambiguous.extend(matches)
    for stem in dict.fromkeys(ambiguous):
        yield stem, 'model_variant'
    model = face_model_key(name).removeprefix(maker)
    if maker and model:
        for stem in sorted(set(variants.get((slot,maker,model), []))):
            yield stem, 'model_variant'
        code_sets = [set(codes[slot,maker,c]) for c in face_model_codes(name) if (slot,maker,c) in codes]
        if code_sets:
            for stem in sorted(set.intersection(*code_sets)):
                yield stem, 'model_variant'
    if maker:
        for stem in sorted(set(brands.get((slot,maker), []))):
            yield stem, 'same_brand'
    generic = FACE_GENERICS[slot]
    if generic in sources:
        yield generic, 'slot_generic'


def equipment_faces():
    inv = inventory_data()
    if 'equipment_faces' in inv:
        return inv['equipment_faces']
    index = equipment_face_index(os.path.dirname(EQUIP_STOCK), UPDATE_DIR)
    sources = index[0]
    registry = {'entries':[], 'files':{}, 'choices':{}}
    records = {r['uuid']:r for r in ballplayer_models(inv)}
    records.update((r['uuid'],r) for r in inv['records'].get('Equipment',[]))
    ids = {stem:61000000+i for i,stem in enumerate(sorted(sources))}
    ready, failed = set(), set()
    for uid, row in sorted(records.items()):
        raw_slot = _item_key(row.get('slot',''))
        slot = 0 if raw_slot in ('batskin','batskins') else inv['slots'].get(raw_slot)
        if slot not in range(15):
            continue
        for stem, reason in equipment_face_choices(row,index,slot):
            if stem in failed:
                continue
            source = sources[stem][2]
            if source is not None and stem not in ready:
                try:
                    if isinstance(source,str):
                        size = os.path.getsize(source)
                        if size > 512*1024:
                            raise ValueError('outside art ZIP budget')
                        source = FaceFile(source,b'',b'',b'',0,size)
                    payload, ext = face_payload(source)
                    if not register_picture(registry,stem,ids[stem],f'equip-{ids[stem]}',payload,ext):
                        raise ValueError('outside art ZIP budget')
                except (OSError,ValueError):
                    failed.add(stem)
                    continue
                ready.add(stem)
            registry['choices'][uid] = (stem, reason, slot)
            break
    inv['equipment_faces'] = registry
    return registry


def equipment_face_coverage():
    """Slot counts over owned identities and all catalogue faces; no persistent writes."""
    inv = inventory_data()
    try:
        state = load_state(migrate_team=False)
    except StateUnreadable:
        state = {}
    owned = {r['uuid'] for r in equip_owned_rows('Equipment',state if isinstance(state,dict) else {})
             if r['quantity'] > 0}
    choices = equipment_faces()['choices']
    records = {r['uuid']:r for r in inv.get('catalogue',{}).get('Equipment',[])}
    records.update((r['uuid'],r) for r in inv['records'].get('Equipment',[]))
    result = {}
    for uid,r in records.items():
        _, reason, slot = choices.get(uid, ('','unavailable',inv['slots'].get(_item_key(r.get('slot','')),-1)))
        counts = result.setdefault(slot, {'catalogue':{}, 'owned':{}})
        for scope in ('catalogue','owned') if uid in owned else ('catalogue',):
            counts[scope][reason] = counts[scope].get(reason,0) + 1
    return dict(sorted(result.items()))


def equip_description(text):
    import html
    clean = re.sub(r'\s*(?:<br\s*/?>|</p>\s*<p[^>]*>|[\r\n]+)\s*', ' ', html.unescape(text), flags=re.I)
    clean = re.sub(r'</?p(?:\s[^>]*)?>', '', clean, flags=re.I)
    return re.sub(r'(warm[- ]up partner)\s*(?=Happy Father)', r'\1. ', clean, flags=re.I).strip()


def equip_face(kind, record, **fields):
    try:
        if kind == 'Equipment':
            choice = equipment_faces()['choices'].get(record['uuid'])
            if choice is None:
                return None
            fields['texture_name'] = choice[0]
        xml = inventory_item(kind, record, **fields)
        return ET.fromstring(xml) if xml else None
    except (ValueError, ET.ParseError):
        return None


def build_equip_registry(inv):
    stock = ET.parse(os.path.join(EQUIP_STOCK, 'RTTS', 'INVENTORYDATA.XML')).getroot()
    with open(os.path.join(EQUIP_STOCK, 'EQUIPMENT', 'MLBEQUIPMENT.JSON'), encoding='utf-8') as f:
        models = json.load(f)
    art_types = stock.find('attribute_types')
    stat_labels = {int(e.get('id')):(e.get('name'),e.get('short_name')) for e in art_types}
    attrs = {_item_key(e.get(k)): int(e.get('id')) for e in art_types for k in ('name','short_name')
             if e.get(k) and int(e.get('id')) >= 0}
    attrs.update({'clutch':5, 'clt':5, 'bcl':5, 'pcl':21, 'vis':8, 'vision':8, 'platevis':8,
                  'battingcontact':1, 'battingpower':3, 'discipline':9, 'battingdiscipline':9,
                  'baserunningaggressiveness':14, 'bragg':14, 'aggressiveness':14,
                  'stealing':13, 'steal':13, 'fielding':17, 'reaction':18,
                  'dragbunt':7, 'bunt':6, 'accuracy':16, 'armacc':16, 'armstr':15})
    def brand_key(name):
        key = _item_key(name)
        return inv['brands'].get(key, key)
    makers = {r['id']: brand_key(r['name']) for r in models['makers']}
    by_model = {}
    neutral_types = set()
    for model in models['eqlist']:
        if not model['enb']:
            continue
        if model['brand'] == 0 and model['style'] == 0:
            neutral_types.add(model['type'])
        name = _item_key(model['name'])
        if name and name != 'tbd':
            k = model['type'], makers.get(model['brand']), name
            by_model.setdefault(k, set()).add(model['style'])

    info = {'equipment': {}, 'uniforms': {}, 'native_ids': set(), 'hidden': {},
            'items': stock.find('items')}
    # Definitions include potentially grantable pack items. Owning a new pack item
    # changes the quantity response, never the meaning of a cached definition.
    records = {r['uuid']:r for r in ballplayer_models(inv)}
    records.update((r['uuid'], r) for r in inv['records'].get('Equipment', []))
    for record in sorted(records.values(), key=lambda r: r['item_id']):
        is_bat_skin = _item_key(record.get('slot', '')) in ('batskin', 'batskins')
        slot = 0 if is_bat_skin else inv['slots'].get(_item_key(record.get('slot', '')))
        stats = equip_values(record, attrs)
        if slot is None or stats is None:
            info['hidden'][record['uuid']] = 'slot' if slot is None else 'stats'
            continue
        typ = EQUIP_MODEL_TYPE[slot]
        candidate = _item_key(record['name'])
        brand = _item_key(record.get('brand', ''))
        styles = by_model.get((typ, brand_key(brand), candidate), set())
        if not styles and brand and candidate.startswith(brand):
            styles = by_model.get((typ, brand_key(brand), candidate[len(brand):]), set())
        matched = len(styles) == 1
        sock = record.get('sock_type_id')
        if slot == 14 and str(sock).isascii() and str(sock).isdigit() and int(sock) in range(18):
            matched, style, sock = True, 0, int(sock)
        else:
            style = next(iter(styles)) if matched else 0
            sock = 0
        if not matched and not (EQUIP_ALLOW_NEUTRAL and (typ in neutral_types or slot == 14)):
            # Ritual has no drawable neutral model. Do not guess one.
            info['hidden'][record['uuid']] = 'model'
            continue
        face_record = dict(record, slot='Bat') if is_bat_skin else record
        face = equip_face('Equipment', face_record)
        if face is None:
            info['hidden'][record['uuid']] = 'face'
            continue
        fields = dict(slot_type_id=str(slot), servoy_equipment_id=str(style), sock_type_id=str(sock),
                      total_attributes=str(len(stats)))
        fields['description'] = equip_description(face.get('description', ''))
        fields['slot_type_name'] = face.get('slot_type_name')
        fields['style_name'] = record.get('style_name') or record['name']
        skin_label = any(_item_key(record.get(k,'')) in ('batskin','batskins')
                         for k in ('equipment_type','sub_category_name','type'))
        exact_skin = (face.get('texture_name','').upper().startswith('BATSKIN_')
                      and equipment_faces()['choices'][record['uuid']][1] in ('own_disc','own_update'))
        if slot == 0 and (is_bat_skin or skin_label or face.get('brand_id') == '19' or exact_skin):
            fields['brand_name'] = 'Bat Skin'
        else:
            fields['brand_name'] = face.get('brand_name', '')
        for i in range(5):
            idx, label, number = stats[i] if i < len(stats) else (-1, '', 0)
            full, short = stat_labels[idx] if idx >= 0 else ('', '')
            fields.update({f'attribute_{i}_id':str(idx), f'attribute_{i}_value':str(number),
                           f'attribute_{i}_name':full or label, f'attribute_{i}_short_name':short or label})
        iid = int(record['item_id'])
        native = {k:face.get(k,'') for k in ('id','type_id','rarity_id','name','description',
                                             'texture_name','is_official')}
        native.update(brand_id=face.get('brand_id','-1'), style_name=record['name'], is_new='0',
                      supported_archetypes='')
        native.update(fields)
        ET.SubElement(info['items'], 'item', native)
        info['equipment'][record['uuid']] = Wearable(slot, fields, stats, matched)
        info['native_ids'].add(iid)
    equip_other_definitions(info, inv, stock)
    stock.find('info').set('version', '')
    info['version'] = hashlib.sha256(ET.tostring(stock, encoding='utf-8')).hexdigest()
    stock.find('info').set('version', info['version'])
    info['xml'] = ET.tostring(stock, encoding='unicode')
    del info['items']
    return info


def equip_uniform_indexes():
    with open(MLB_UNIS, encoding='utf-8') as f:
        kits = json.load(f)['uniforms']
    by_pair, by_name = {}, {}
    for kit in kits:
        if kit['hideInFE'] or kit['caponly']:
            continue
        pair = kit['gameid'], kit['id']
        stem = ('UNI_' + kit['teamabb'] + '-' + kit['assetname']).upper()
        by_pair[pair] = stem
        keys = [stem]
        for club in (kit['teamabb'], kit['teamname']):
            for kit_name in (kit['dpy_name'], kit['assetname']):
                keys.extend((club + kit_name, club + str(kit['year']) + kit_name,
                             club + kit_name + str(kit['year'])))
        for k in keys:
            by_name.setdefault(_item_key(k), set()).add(pair)
    return by_pair, by_name


def equip_uniform(record, indexes):
    by_pair, by_name = indexes
    try:
        sub = int(record['sub_category_id'])
    except (KeyError, ValueError, TypeError):
        return None
    if sub not in (10007, 10008) and _item_key(record.get('sub_category_name','')) not in ('uniform','uniforms'):
        return None
    if 'unlock_id' in record and 'unlock_id2' in record:
        try:
            pair = int(record['unlock_id']), int(record['unlock_id2'])
        except (ValueError, TypeError):
            return None
        return (pair, by_pair[pair]) if pair in by_pair else None
    pair_set = None
    for text in (record.get('texture_name',''), record['name'],
                 str(record.get('team','')) + record['name']):
        hits = by_name.get(_item_key(text))
        if hits:
            pair_set = hits if pair_set is None else pair_set & hits
    if not pair_set or len(pair_set) != 1:
        return None
    pair, = pair_set
    return pair, by_pair[pair]


def equip_vanity(record, inv):
    sub = str(record.get('sub_category_id', ''))
    if sub not in ('10005', '10006'):
        return {}
    if '_vanity_art' not in inv:
        stems = inv['stems']
        by_name = {}
        for prefix, suffix in (('ICON_', '_LG'), ('PROFILEBANNER_', '_SM')):
            for stem in stems:
                if stem.startswith(prefix) and stem + suffix in stems:
                    k = prefix, _item_key(stem[len(prefix):])
                    by_name[k] = stem if k not in by_name else None
        inv['_vanity_art'] = by_name
    prefix, suffix, label, field = (('ICON_', '_LG', 'Icons', 'texture_name_lg') if sub == '10005'
                                    else ('PROFILEBANNER_', '_SM', 'Banners', 'texture_name_sm'))
    raw = str(record.get('texture_name') or record.get(field) or '').upper()
    stem = raw.removesuffix(suffix)
    if not (stem.startswith(prefix) and stem in inv['stems'] and stem + suffix in inv['stems']):
        name = _item_key(record['name'])
        names = (name, name.removesuffix('icon' if sub == '10005' else 'banner'))
        stem = next((inv['_vanity_art'][prefix, n] for n in names if inv['_vanity_art'].get((prefix,n))), None)
    if not stem:
        return {}
    return {'texture_name':stem, field:stem+suffix, 'sub_category_name':label}


def equip_other_definitions(info, inv, stock):
    try:
        kits = equip_uniform_indexes()
    except (OSError, ValueError, KeyError):
        kits = {}, {}
    bonuses = {_item_key(e.get(k)):e.get('id') for e in stock.findall('./partnership_bonuses/partnership_bonus')
               for k in ('name','short_name') if e.get(k)}
    perks = {_item_key(e.get('name')):e.get('id') for e in stock.findall("./items/item[@type_id='8']")}
    info['stock_perks'] = {}
    for kind in ('Unlockable','Sponsorship','Perk'):
        rows = {r['uuid']:r for r in inv.get('catalogue', {}).get(kind, [])}
        rows.update((r['uuid'],r) for r in inv['records'].get(kind, []))
        for row in sorted(rows.values(), key=lambda r: r['item_id']):
            if kind == 'Perk':
                perk_id = perks.get(_item_key(row['name']))
                if perk_id:
                    info['stock_perks'][row['uuid']] = perk_id
                continue
            if kind == 'Sponsorship':
                bonus_id = bonuses.get(_item_key(row.get('bonus','')))
                if not bonus_id:
                    continue
                extra = {'bonus_ids':bonus_id}
            else:
                kit = equip_uniform(row, kits)
                if kit is None:
                    continue
                (club, asset), stem = kit
                extra = {'unlock_id':str(club), 'unlock_id2':str(asset), 'sub_texture_name':stem}
                if stem in inv['stems']:
                    extra['texture_name'] = stem
            face = equip_face(kind, row, **extra)
            if face is not None:
                if kind == 'Unlockable':
                    info['uniforms'][row['uuid']] = extra
                    if not str(row.get('category_id','')).isdigit():
                        # Wardrobe resolves the row itself. Only install complete type-7 definitions.
                        continue
                info['items'].append(face)
                info['native_ids'].add(row['item_id'])


def equip_templates(params):
    query = params_of(params)
    if not isinstance(query, dict) or query.get('mode') != 'templates':
        return '<response/>'
    reg = equip_registry()
    return '<response/>' if query.get('version') == reg['version'] else reg['xml']


def equip_owned_rows(kind, state):
    inv = inventory_data()
    if inv.get('equip_ownership_known', True):
        return owned_inventory_rows(kind, state)
    # In personal mode the legacy browse path falls back to a catalogue if its
    # ownership capture is unavailable. Only newly earned grants prove ownership here.
    gains = state.get('pack_shop', {}).get('gained_items', {}).get(kind, {})
    return [dict(r, quantity=gains[r['uuid']], no_sell=1) for r in inv['catalogue'].get(kind, [])
            if gains.get(r['uuid'], 0) > 0]


def ballplayer_owned(state):
    inv = inventory_data()
    shop = state.get('pack_shop', {})
    gained = shop.get('gained_items', {}).get('Equipment', {})
    rewards = shop.get('ballplayer_items', {})
    # DD also browses unearned catalogue entries in a disc install. Only
    # actual gains belong in the Ballplayer quantity reply in that case.
    rows = {} if CARD_SOURCE == 'disc' and COLLECTION != 'mine' else {
        row['uuid']: row for row in equip_owned_rows('Equipment', state)}
    for model in ballplayer_models(inv):
        uid = model['uuid']
        quantity = rows[uid]['quantity'] if uid in rows else gained.get(uid, 0)
        quantity += rewards.get(uid, 0)
        if quantity:
            rows[uid] = dict(model, quantity=quantity, no_sell=1)
    return list(rows.values())


def equip_quantities(params):
    reg = equip_registry()
    if reg['version'] is None:
        return '<response/>'
    try:
        root = ET.parse(os.path.join(EQUIP_STOCK, 'RTTS', 'INVQUANTITYDATA.XML')).getroot()
    except (OSError, ET.ParseError):
        return '<response/>'
    items = root.find('items')
    stock_rows = {e.get('id'):e for e in items.findall('item')}
    state = load_state()
    for kind in ('Equipment','Unlockable','Perk','Sponsorship'):
        for row in ballplayer_owned(state) if kind == 'Equipment' else equip_owned_rows(kind, state):
            perk_id = reg['stock_perks'].get(row['uuid']) if kind == 'Perk' else None
            if perk_id and perk_id in stock_rows:
                existing = stock_rows[perk_id]
                existing.set('quantity', str(max(int(existing.get('quantity', '0')), row['quantity'])))
            elif row['quantity'] > 0 and row['item_id'] in reg['native_ids']:
                ET.SubElement(items, 'item', id=str(row['item_id']), quantity=str(row['quantity']), is_new='0')
    return ET.tostring(root, encoding='unicode')


def equip_owned(state):
    reg = equip_registry()['equipment']
    rows = [(r, reg[r['uuid']]) for r in equip_owned_rows('Equipment', state)
            if r['quantity'] > 0 and r['uuid'] in reg]
    if not LAYOUT.install and os.environ.get('SHAD_SCOUT_EQUIP_ONE_BAT') == '1':
        bats = [pair for pair in rows if pair[1].slot == 0]
        return sorted(bats, key=lambda p: (not p[1].matched, p[0]['item_id']))[:1]
    return rows


def equip_coverage():
    """Aggregate owned equipment identities, including pack gains, without names or UUIDs."""
    reg = equip_registry()
    inv = inventory_data()
    counts = {slot:dict(resolved=0, neutral=0, hidden=0) for slot in sorted(set(inv['slots'].values()))}
    try:
        state = load_state(migrate_team=False)
    except StateUnreadable:
        state = {}
    for row in equip_owned_rows('Equipment', state if isinstance(state, dict) else {}):
        if row['quantity'] <= 0:
            continue
        entry = reg['equipment'].get(row['uuid'])
        slot = entry.slot if entry else inv['slots'].get(_item_key(row.get('slot', '')), -1)
        bucket = counts.setdefault(slot, dict(resolved=0, neutral=0, hidden=0))
        status = ('resolved' if entry.matched else 'neutral') if entry else 'hidden'
        bucket[status] += 1
    return dict(sorted(counts.items()))


def equip_picker(query):
    root = ET.Element('response')
    items = ET.SubElement(root, 'items')
    state = load_state()
    kind, special = query.get('filter_type'), query.get('filter_special')
    if kind == 'Equipment':
        inv = inventory_data()
        slot = inv['slots'].get(_item_key(special))
        owned = equip_owned(state)
        selection = {row['uuid']:row for row, _ in owned}
        if LAYOUT.install or os.environ.get('SHAD_SCOUT_EQUIP_ONE_BAT') != '1':
            for record in inv.get('catalogue', {}).get(kind, []):
                if record['uuid'] not in selection:
                    selection[record['uuid']] = dict(record, quantity=0)
        registry = equip_registry()['equipment']
        for row in sorted(selection.values(), key=lambda r:(r['quantity'] <= 0, r['item_id'])):
            entry = registry.get(row['uuid'])
            if entry and entry.slot == slot:
                quantity = row['quantity']
                unsellable = quantity > 0 and any(str(row.get(k,'')).strip().casefold() in ('1','true')
                                                   for k in ('no_sell','equip_no_sell'))
                # These are presentation selectors on the DD picker only. The NO SELL
                # sprite is at index zero. The client uses INT_MAX to skip set/captain tabs.
                face = equip_face(kind, dict(row, slot=entry.fields['slot_type_name']),
                                 **entry.fields, has_item=min(quantity, 2), shade_tab_index=int(quantity <= 0),
                                 quantity_tab_index=1, no_sell=0 if unsellable else 1, is_live_set=2147483647,
                                 captained=2147483647, set_name='')
                if face is not None:
                    items.append(face)
    elif kind == 'Unlockable' and special in ('Uniforms','Icons','Banners'):
        inv = inventory_data()
        for row in equip_owned_rows(kind, state):
            if row['quantity'] <= 0:
                continue
            if special == 'Uniforms':
                extra = equip_registry()['uniforms'].get(row['uuid'])
            else:
                extra = equip_vanity(row, inv)
                if extra.get('sub_category_name') != special:
                    continue
            if extra:
                face = equip_face(kind, row, **extra)
                if face is not None:
                    items.append(face)
    count = str(len(items))
    collected = sum(int(item.get('quantity', '0')) > 0 for item in items)
    items.attrib.update(count=count, items_total=count, items_collected=str(collected))
    return ET.tostring(root, encoding='unicode')


def equipped_team_item_ids(slots, owned):
    # Resolve by UUID on every read, including after a catalogue reorder.
    by_uuid = {(row['uuid'], spec.slot): row['item_id'] for row, spec in owned}
    return [by_uuid.get((slots.get(str(slot), {}).get('uuid'), slot), -1) for slot in range(15)]


def equip_team(params, change=False):
    state = load_state()
    team = state.get('arena_team', {})
    slots = dict(team.get('equipment_slots', {}))
    eligible = {r['item_id']:(r, spec) for r,spec in equip_owned(state)}
    if change:
        q = params_of(params)
        if not isinstance(q, dict):
            q = {}
        try:
            slot, iid = int(str(q.get('item_slot'))), int(str(q.get('item_id')))
        except (ValueError, TypeError):
            slot, iid = -1, -1
        if slot in range(15):
            if iid == 0:
                slots.pop(str(slot), None)
            elif iid in eligible:
                row, (actual, fields, stats, _) = eligible[iid]
                if actual == slot:
                    slots[str(slot)] = dict(uuid=row['uuid'], item_id=iid, stats=[list(stat) for stat in stats],
                                            style=int(fields['servoy_equipment_id']),
                                            sock_type=int(fields['sock_type_id']))
            if slots != team.get('equipment_slots', {}):
                state.setdefault('arena_team', {'id':DD_TEAM_ID})['equipment_slots'] = slots
                save_state(state)
    root = ET.Element('response')
    ET.SubElement(root, 'items', {f'item_id_{slot}': str(item)
                                 for slot, item in enumerate(equipped_team_item_ids(slots, eligible.values()))})
    return ET.tostring(root, encoding='unicode')


def view_item_collection(kind):
    """inventory.view_collection for a non-card kind: the WHOLE category (the browse request has no page; the
    footer prints items_collected and items_total of <items>)."""
    rows = [x for x in (inventory_item(kind, r) for r in owned_inventory_rows(kind)) if x]
    return '<response><items count="%d" items_total="%d" items_collected="%d">%s</items></response>' % (
        len(rows), len(rows), len(rows), ''.join(rows))


COLLECTION_PAGE_SIZE = 25
COLLECTION_ALL_PLAYERS = 'All Players'


def collection_series():
    return ['Live Series'] + sorted({c['series'] for c in all_cards()
                                    if c.get('series') and c['series'] not in ('Live', 'Live Series')})


def collection_filter(parent, name, label, values, selected, *, tag='search_filter', read_only=False):
    choices = ','.join(values)
    ET.SubElement(parent, tag, opt_type='enum', name=name, display_name=label,
                  values=choices, display_values=choices, tool_tip='', min_length='0', max_length='0',
                  step='1', default_value=selected, read_only='true' if read_only else 'false')


def get_collection_filter(params):
    # 0xdbc800 reads search_filters/search_filter and clears the active flag on each enum.
    response = ET.Element('response')
    filters = ET.SubElement(response, 'search_filters')
    collection_filter(filters, 'filter_series', 'Series', ['All Series', *collection_series()], 'All Series')
    return ET.tostring(response, encoding='unicode')


def player_collection(query, *, search=False):
    series = collection_series()
    default = 'All Series' if search else 'Live Series'
    selected = query.get('filter_series') or default
    if selected == 'Default Series':
        selected = default
    wanted = 'Live' if selected == 'Live Series' else selected
    if isinstance(wanted, str) and wanted not in series and wanted.endswith(' Series') and wanted != 'All Series':
        wanted = wanted[:-7]                       # accept the retail suffixed form as well
    supported = query.get('filter_type', 'Mlb Player') == 'Mlb Player'
    if search and str(query.get('role', -1)) != '-1':
        supported = False                         # role-scoped picker ABI is unverified
    match = lambda c: supported and ((search and wanted == 'All Series') or c.get('series') == wanted)
    catalogue_count = sum(match(c) for c in all_cards())
    state = load_state()
    owned = [c for c in playable_cards(state) if c['quantity'] > 0 and match(c)]
    collected = len(owned)
    page, pages = 0, 1
    if search:
        pages = max(1, (collected + COLLECTION_PAGE_SIZE - 1) // COLLECTION_PAGE_SIZE)
        try:
            page = max(0, min(int(query.get('page', 0)), pages - 1))
        except (TypeError, ValueError, OverflowError):
            page = 0
        start = page * COLLECTION_PAGE_SIZE
        owned = owned[start:start + COLLECTION_PAGE_SIZE]
    parallels = owned_parallel_levels(state, owned)
    locked = collection_locked_uuids(state)
    used = regular_squad_cards(state)
    items = ''.join('<item %s/>' % card_attrs(c, parallels=parallels, type_id=0, order=i + 1, seq_level=0,
                                             is_live_set=0, no_sell=int(c['uuid'] in locked),
                                             in_squad=int(c['item_id'] in used),
                                             **{'captain': 0, 'captained': 0, **captain_flags(c)})
                    for i, c in enumerate(owned))
    body = '<items count="%d" total="%d" page="%d" pages="%d" items_collected="%d" items_total="%d">%s</items>' % (
        len(owned), collected, page + 1, pages, collected, catalogue_count, items)
    if search:
        body += '<page_stats cur_page="%d" max_page="%d" total="%d" per_page="%d"/>' % (
            page + 1, pages, collected, COLLECTION_PAGE_SIZE)
    else:
        # Browse has no page request. The dynamic series enum describes the active series.
        active = 'Live Series' if wanted == 'Live' else wanted
        if active in series and query.get('filter_special') in (None, '', COLLECTION_ALL_PLAYERS):
            filters = ET.Element('dynamic_filters')
            # 0xdbbb83-0xdbbba1 parse the three named children directly in this order.
            # CC_FILTER.VALUE[0] and [2] display the first and third options.
            collection_filter(filters, 'filter_special', 'Special', [COLLECTION_ALL_PLAYERS],
                              COLLECTION_ALL_PLAYERS, tag='filter_special', read_only=True)
            collection_filter(filters, 'filter_type', 'Type', ['Mlb Player'], 'Mlb Player',
                              tag='filter_type', read_only=True)
            collection_filter(filters, 'filter_series', 'Series', series, active, tag='filter_series')
            body += ET.tostring(filters, encoding='unicode')
    return '<response>%s</response>' % body


def view_collection(params):
    query = params_of(params)
    kind = query.get('filter_type', 'Mlb Player')
    if kind == 'Mlb Player':
        return player_collection(query)
    # Non-player equipment and uniform pickers use a different definition contract.
    if query.get('filter_special'):
        return equip_picker(query)
    return view_item_collection(kind) if kind in ITEM_TYPE else None


# The team the game PLAYS with comes from arena_team.view (handler 0x9c8f60, team builder
# 0x9d3fa0): <arena_team ...><arena_players total= appearance_names= attribute_names= stat_names=>
# with one <arena_player> per squad member. A player's ratings come as player_attributes="v|v|..."
# in the order of attribute_names, where a name is a FIELD of the game's rating block and a value
# may be a list "a,b,c" (see player_ratings below). Lineup slots: <who>_pos is the position code (pitcher 0 ... right field 8,
# designated hitter 9) and <who>_ord the batting order from 0, for rwdh (against a right-hander,
# with DH), rwodh (without DH), lwdh and lwodh.
# EVERY active player must carry BOTH pitching_role and pitching_position, or the builder never
# puts him on the roster (run 80: all 26 parsed, none placed, "ten position players" box).
# pitching_role is the roster role: 1 rotation (pitching_position 0-4), 2 closer (0), 3 setup
# (0-1), 4 middle relief (0-3), 5 long relief (0-2), 6 further pitchers (0-14). Any other value
# (we send 0) lets the game place the player itself: a position player (position code not 0) goes
# to the 40 position-player places, which is what the "ready to play" check counts.
# The player parser 0x9bf200 writes NOTHING into the player's record (not even his position) unless
# every one of these attributes is present: id, roster_player_id, first_name, last_name,
# first_name_id, last_name_id, age, then the list below in one all-or-nothing chain. Run 80, second
# try: with the list missing all 26 players reached the roster with position 0, so the game took
# every one for a pitcher and the 40 position-player places stayed empty.
# Numbers we do not know yet (looks, stances, announcer names) are sent as 0: the players will
# look and stand alike until the real values are read from the game's own roster records.
# true/false attributes are compared with the word "true" (reader 0xacd700).
HAND = {'R': 0, 'L': 1, 'S': 2}                       # R and L confirmed against real records (run 82)
PLAYER_ZERO_FIELDS = ['ethnicity', 'player_icon', 'birthplace', 'anim_walkup', 'anim_take_pitch_strike', 'anim_practice_swing',
                      'anim_stride', 'anim_take_pitch', 'anim_miss', 'anim_follow_through', 'anim_batting_style',
                      'anim_home_run_celeb', 'anim_pitching_style', 'anim_homerun_left', 'anim_homerun_right',
                      'bs_hand_offset_x', 'bs_hand_offset_y', 'bs_hand_offset_z', 'bs_hand_rot_z', 'bs_hand_waggle_rot_z',
                      'bs_back_elbow_offset_y', 'bs_front_elbow_offset_y', 'bs_hips_offset_x', 'bs_hips_offset_y',
                      'bs_hips_offset_z', 'bs_forward_foot_offset_x', 'bs_forward_foot_offset_z', 'years_pro',
                      'mlb_service_years', 'mlb_service_days', 'first_name_id', 'last_name_id']
SECONDARY = {'SP': 'sp', 'RP': 'rp', 'CP': 'cp', 'C': 'c', '1B': '1b', '2B': '2b', '3B': '3b', 'SS': 'ss', 'LF': 'lf', 'CF': 'cf', 'RF': 'rf'}


# THE REAL PLAYER. tools\roster-dump.py copies every roster player's record and looks block out of
# the running game (probes\olserver\roster-records.json, local). From them we send back what the
# reply would otherwise wipe: looks and body shape (player_appearances), stance, animations,
# announcer name, birthplace. The record's layout is the inverse of the parser 0x9bf200.
_roster_records = None
_looks_fields = None


def roster_record(c):
    global _roster_records
    if c.get('imported_special'):
        return _special_records.get(c['roster_player_id'])
    if _roster_records is None:
        try:
            with open(derived_roster_path('roster-records.json'), encoding='utf-8') as file:
                _roster_records = json.load(file)
        except (OSError, ValueError):
            _roster_records = {}
    return _roster_records.get(c.get('roster_record_key', c['name'].strip()))


def looks_fields():
    global _looks_fields
    if _looks_fields is None:
        try:
            fields = json.load(open(derived_roster_path('appearance-fields.json'), encoding='utf-8'))
            _looks_fields = sorted((f for f in fields if f.get('offset') is not None), key=lambda f: f['offset'])
        except (OSError, ValueError):
            _looks_fields = []
    return _looks_fields


def player_looks(c):
    """Value text for appearance_names: the real player's looks block, field by field."""
    import base64
    rec = roster_record(c)
    if not rec or not looks_fields():
        return ''
    block = base64.b64decode(rec['looks'])
    out = []
    for f in looks_fields():
        raw = block[f['offset']:f['offset'] + f['bytes']]
        if f['elem'] == 4:
            vals = struct.unpack('<%dI' % f['count'], raw)
        elif f['type'] == 5:                                    # signed bytes
            vals = struct.unpack('<%db' % f['count'], raw)
        else:
            vals = raw
        out.append(','.join(str(v) for v in vals))
    return '|'.join(out)


def player_fields(c):
    import base64
    import re

    def number(text, default):
        m = re.search(r'\d+', str(text or ''))
        return int(m.group()) if m else default
    feet = re.match(r"\s*(\d+)'\s*(\d+)", str(c.get('height') or ''))
    a = {k: 0 for k in PLAYER_ZERO_FIELDS}
    jersey = number(c.get('jersey_number'), 0)
    # WEIGHT IS POUNDS MINUS 100 (one byte; real records: Judge 282 lb -> 182, Arraez 175 -> 75). Sent in
    # pounds, every player was 100 lb heavier ("big boy mode", run 82). Height is inches, hands are
    # R 0 / L 1 / S 2: both confirmed against real records.
    a.update(age=number(c.get('age'), 27), throw_hand=HAND.get(c.get('throw_hand'), 0), bat_hand=HAND.get(c.get('bat_hand'), 0),
             weight=max(0, min(255, number(c.get('weight'), 200) - 100)),
             height=(int(feet.group(1)) * 12 + int(feet.group(2))) if feet else 73,
             jersey_number=jersey, original_jersey_number=jersey, has_actionshot='false', i_am_legend='false', audio_data='')
    others = set(x.strip() for x in str(c.get('display_secondary_positions') or '').split(','))
    for code, tail in SECONDARY.items():
        a['secondary_pos_' + tail] = 'true' if code in others else 'false'
    rec = roster_record(c)
    if rec:
        r = base64.b64decode(rec['record'])
        w94, w9c, wa4 = struct.unpack_from('<QQQ', r, 0x94)
        wac, = struct.unpack_from('<I', r, 0xac)
        flags, = struct.unpack_from('<I', r, 0x4c)
        a.update(anim_batting_style=struct.unpack_from('<H', r, 0)[0], anim_home_run_celeb=struct.unpack_from('<H', r, 2)[0],
                 anim_pitching_style=struct.unpack_from('<H', r, 4)[0], anim_homerun_left=r[6], anim_homerun_right=r[7],
                 anim_walkup=(wa4 >> 32) & 15, anim_take_pitch_strike=(wa4 >> 36) & 15, anim_practice_swing=(wa4 >> 40) & 15,
                 anim_stride=(wa4 >> 44) & 15, anim_take_pitch=(wa4 >> 48) & 15, anim_miss=(wa4 >> 52) & 15,
                 anim_follow_through=(w9c >> 13) & 15, ethnicity=(w94 >> 25) & 7, mlb_service_years=(w94 >> 42) & 63,
                 years_pro=(w9c >> 26) & 63, player_icon=(w9c >> 37) & 31, birthplace=(wac >> 14) & 127, mlb_service_days=r[0xc5],
                 has_actionshot='true' if (w9c >> 7) & 1 else 'false', i_am_legend='true' if (flags >> 18) & 1 else 'false',
                 audio_data=','.join(str(v) for v in struct.unpack_from('<4I', r, 8)))
        for n, key in enumerate(('bs_hand_offset_x', 'bs_hand_offset_y', 'bs_hand_offset_z', 'bs_hand_rot_z', 'bs_hand_waggle_rot_z',
                                 'bs_back_elbow_offset_y', 'bs_front_elbow_offset_y', 'bs_hips_offset_x', 'bs_hips_offset_y',
                                 'bs_hips_offset_z', 'bs_forward_foot_offset_x', 'bs_forward_foot_offset_z')):
            a[key] = r[0x54 + n]
    return a


# RATINGS. The reader 0x9ae2b0 knows only these names (hash table at 0x2dcfba0 and 0x2dcd030):
# PLR_ATTRIBUTES, PITCH_TYPES, PITCHER_ATTS, HIT_ZONES, BAT_PRC_FLY_GB, BAT_PRC_L_FIELD,
# BAT_PRC_R_FIELD, WAR_MOD_RANK, MORALE (and "ovr"). One name per rating (CON_L, POW_R ...) is
# NOT understood: with those every rating but the overall stayed 0 (run 81: "CON R 0, POW R 0").
# PLR_ATTRIBUTES is 20 numbers separated by commas, in the order below (worked out by reading real
# players' blocks in the running game and comparing with their cards: Cole, Judge, Realmuto ...).
# PITCH_TYPES is 6 pitch type codes (255 = none); PITCHER_ATTS is 24 numbers: stamina, clutch,
# H/BF, HR/BF, K/BF, BB/BF, then control, velocity rating and movement for each of the 6 pitches.
# Type codes and the velocity rating (the site only gives mph) come from tools\pitch-table.py,
# which pairs 956 pitchers of the game's own roster with their cards (probes\olserver, local).
PLR_ATTRIBUTES = ['ovr', 'contact_left', 'contact_right', 'power_left', 'power_right', 'batting_clutch', 'bunting_ability',
                  'drag_bunting_ability', 'plate_vision', 'plate_discipline', 'ovr',      # the 11th is the potential
                  'durability', 'speed', 'baserunning_ability', 'baserunning_aggression', 'arm_strength', 'arm_accuracy',
                  'fielding_ability', 'reaction_time', 'blocking']
RATING_NAMES = 'PLR_ATTRIBUTES|PITCH_TYPES|PITCHER_ATTS'
_pitch_table = None


def pitch_table():
    global _pitch_table
    if _pitch_table is None:
        try:
            _pitch_table = json.load(open(derived_roster_path('pitch-table.json'), encoding='utf-8'))
        except (OSError, ValueError):       # without the table: the common pitches by their codes, flat velocity
            _pitch_table = {'types': {'4-Seam Fastball': 0, 'Sinker': 1, 'Curveball': 2, 'Slider': 3, 'Changeup': 6,
                                      '2-Seam Fastball': 8, 'Cutter': 9, 'Circle Change': 10}, 'velocity': {}}
    return _pitch_table


PITCHER_CORE_RATINGS = ('stamina', 'pitching_clutch', 'hits_per_bf', 'hr_per_bf', 'k_per_bf', 'bb_per_bf')
PITCH_SKILL_CAP = 99
PARALLEL_125_RATINGS = frozenset((*PITCHER_CORE_RATINGS, 'contact_left', 'contact_right', 'power_left',
                                 'power_right', 'batting_clutch', 'plate_vision', 'plate_discipline'))


def parallel_rating(value, level, cap=CAPTAIN_RATING_CAP):
    base = max(0, int(value or 0))
    return max(base, min(cap, base + level))


def parallel_named_rating(key, value, level):
    return parallel_rating(value, level, CAPTAIN_RATING_CAP if key in PARALLEL_125_RATINGS else 99)


def parallel_playing_ratings_mode():
    """The local playing roster uses one Parallel input, never both."""
    try:
        with open(os.path.join(WORK, 'parallel-rating-mode.json'), encoding='utf-8') as file:
            raw = file.read(4097)
        value = json.loads(raw) if len(raw) <= 4096 else None
    except (OSError, ValueError, RecursionError):
        value = None
    return 'native' if isinstance(value, dict) and value.get('playing_ratings') == 'native' else 'server'


def parallel_playing_card(card, level):
    # Keep the rating scalars consistent with the vector. Do not alter the
    # source edition, card overall, potential or pitch speed in mph.
    fields = [key for key in PLR_ATTRIBUTES if key not in ('ovr', 'durability')]
    fields.extend(('hitting_durability', 'fielding_durability'))
    boosted = dict(card, **{key: parallel_named_rating(key, card.get(key), level) for key in fields})
    if not card.get('is_hitter') or card['display_position'] in ('SP', 'RP', 'CP'):
        for key in PITCHER_CORE_RATINGS:
            boosted[key] = parallel_rating(card.get(key), level)
        for key in ('pitch_control', 'pitch_velocity', 'pitch_movement'):
            if card.get(key) is not None:
                boosted[key] = parallel_rating(card[key], level, PITCH_SKILL_CAP)
    return boosted


def player_ratings(c, *, parallel=0):
    """The value text for RATING_NAMES."""
    byte = lambda v: max(0, min(255, int(v or 0)))
    get = lambda k: (c.get('hitting_durability') or c.get('fielding_durability')) if k == 'durability' else c.get(k)
    ratings = [parallel_named_rating(k, get(k), parallel) if parallel and k != 'ovr' else byte(get(k))
               for k in PLR_ATTRIBUTES]
    native = c.get('disc_pitch')
    if native is not None:
        ratings[10] = byte(c.get('potential', c['ovr']))
        codes, pitcher = native[:6], native[6:30]
        if parallel and (not c.get('is_hitter') or c.get('display_position') in ('SP', 'RP', 'CP')):
            pitcher = [
                parallel_rating(value, parallel) if i < 6 else
                parallel_rating(value, parallel, PITCH_SKILL_CAP) if codes[(i - 6) % 6] != 255 else value
                for i, value in enumerate(pitcher)
            ]
        return '|'.join(','.join(map(str, group)) for group in (ratings, codes, pitcher))
    main = ','.join(map(str, ratings))
    table = pitch_table()
    pitches = [x for x in (c.get('pitches') or []) if x.get('name') in table['types']][:6] if not c.get('is_hitter') else []
    if not pitches:                         # what the game's own roster holds for a position player
        return main + '|0,1,2,255,255,255|0,0,0,0,0,0,10,10,10,0,0,0,0,0,0,0,0,0,10,10,10,0,0,0'
    codes, control, velocity, movement = [], [], [], []
    for x in pitches:
        code = table['types'][x['name']]
        slope, intercept = (table['velocity'].get(str(code)) or [0, 70])[:2]
        codes.append(code)
        velo = max(1, min(PITCH_SKILL_CAP, int(round(slope * (x.get('speed') or 0) + intercept))))
        control.append(parallel_rating(x.get('control'), parallel, PITCH_SKILL_CAP) if parallel else byte(x.get('control')))
        velocity.append(parallel_rating(velo, parallel, PITCH_SKILL_CAP) if parallel else velo)
        movement.append(parallel_rating(x.get('movement'), parallel, PITCH_SKILL_CAP) if parallel else byte(x.get('movement')))
    pad = 6 - len(pitches)
    text = lambda vals, fill: ','.join(str(v) for v in vals + [fill] * pad)
    head = ','.join(str(parallel_rating(c.get(k), parallel) if parallel else byte(c.get(k))) for k in PITCHER_CORE_RATINGS)
    return '%s|%s|%s,%s,%s,%s' % (main, text(codes, 255), head, text(control, 0), text(velocity, 0), text(movement, 0))


MLB_TEAMS = [('BAL', 'Baltimore', 'Orioles'), ('BOS', 'Boston', 'Red Sox'), ('NYY', 'New York', 'Yankees'), ('TB', 'Tampa Bay', 'Rays'),
             ('TOR', 'Toronto', 'Blue Jays'), ('CWS', 'Chicago', 'White Sox'), ('CLE', 'Cleveland', 'Guardians'), ('DET', 'Detroit', 'Tigers'),
             ('KC', 'Kansas City', 'Royals'), ('MIN', 'Minnesota', 'Twins'), ('HOU', 'Houston', 'Astros'), ('LAA', 'Los Angeles', 'Angels'),
             ('OAK', 'Oakland', 'Athletics'), ('SEA', 'Seattle', 'Mariners'), ('TEX', 'Texas', 'Rangers'), ('ATL', 'Atlanta', 'Braves'),
             ('MIA', 'Miami', 'Marlins'), ('NYM', 'New York', 'Mets'), ('PHI', 'Philadelphia', 'Phillies'), ('WSH', 'Washington', 'Nationals'),
             ('CHC', 'Chicago', 'Cubs'), ('CIN', 'Cincinnati', 'Reds'), ('MIL', 'Milwaukee', 'Brewers'), ('PIT', 'Pittsburgh', 'Pirates'),
             ('STL', 'St. Louis', 'Cardinals'), ('ARI', 'Arizona', 'Diamondbacks'), ('COL', 'Colorado', 'Rockies'), ('LAD', 'Los Angeles', 'Dodgers'),
             ('SD', 'San Diego', 'Padres'), ('SF', 'San Francisco', 'Giants')]       # the roster's team order (D_TEAM_PROF 0-29)
LEGACY_CPU_TEAM_BASE = 101    # older captures and any in-flight requests can carry index + 101
MLB_UNIS = os.path.join(LAYOUT.base, 'FRONTEND', 'UNIFORMS', 'MLBUNIS.JSON')
_mlb_uniforms = None


def cpu_squad(index):
    """The CPU opponent: the Live Series cards of one MLB team, filled up from the rest of the series."""
    live = [c for c in all_cards() if c.get('series') == 'Live']
    own = [c for c in live if c['team_id'] == index]
    return pick_squad(own + [c for c in live if c['team_id'] != index and c['ovr'] < 75])


def cpu_team(index):
    global _mlb_uniforms
    if _mlb_uniforms is None:
        with open(MLB_UNIS, encoding='utf-8') as f:
            rows = json.load(f)['uniforms']
        _mlb_uniforms = {}
        for row in rows:
            _mlb_uniforms.setdefault(row['gameid'], []).append(row)
    team = _cpu_team(index, *MLB_TEAMS[index])
    for side in ('home', 'away'):
        ordinal, = [i for i, row in enumerate(_mlb_uniforms[index]) if row['assetname'] == side]
        # VERIFIED picker layout (0xdb8a18, 0xdb7499): club in the low 16 bits,
        # club-relative uniform ordinal in each of the three high lanes.
        team[f'{side}_uniform_id'] = index | (ordinal * 0x0001000100010000)
    return team


TEAM_PRESENTATION_DEFAULTS = {
    'primary_hue': 0, 'primary_saturation': 0, 'primary_brightness': 60,
    'secondary_hue': 0, 'secondary_saturation': 0, 'secondary_brightness': 255,
    'tertiary_hue': 0, 'tertiary_saturation': 0, 'tertiary_brightness': 0,
    'audio_comm_location': 0, 'audio_comm_name': 0,
}


def _cpu_team(index, short, city, name):
    return {'id': index, 'name': name, 'location': city, 'abbreviation': short, 'mini_cpu': 0,
            **TEAM_PRESENTATION_DEFAULTS}


def view_team(params):
    # our own team: arena_team.view {"player_id":<account>,"squad_type":0}
    squad = current_squad()
    state = load_state()
    team = state.get('arena_team')
    if team and ranked_enabled():
        record = ranked_record(state, ranked_season()[0])
        team = {**team, 'ranked_rating': record.get('rating', RANKED_START_RATING),
                'casual_wins': record.get('wins', 0), 'casual_losses': record.get('losses', 0)}
    if team and br_enabled():
        team = {**team, 'br_free': 1}
    return team_reply(squad, team, captains=captain_report(squad, state),
                      parallels=owned_parallel_levels(state))


def view_by_team(params):
    # THE OPPONENT (Play vs. CPU asks arena_team.view_by_team {"squad_type":0,"team_id":N} after the
    # home/away choice; the reply goes through the same builder 0x9d3fa0 into team record 1, and
    # 0xb70dc0 then wants 5 starters and 8 relievers there or says "Your Opponent has an invalid
    # roster"). team_id 0 is what the game sends while the team list is empty.
    # VERIFIED: the reply id replaces the chosen club index at logic+0x5d8 (0xea7f72, 0x9d44a6).
    # Echo 0-29 for the real uniform (0x1997313) and logo (0x9e7885) loaders.
    q = params_of(params)
    try:
        index = int(q.get('team_id', 0))
    except (TypeError, ValueError):
        index = 0
    if index >= LEGACY_CPU_TEAM_BASE:
        index -= LEGACY_CPU_TEAM_BASE
    index = index if 0 <= index < len(MLB_TEAMS) else 0
    return team_reply(showdown_cpu_squad(index), cpu_team(index))


COLLECTION_ITEM_TYPES = ('Player', 'Equipment', 'Unlockable', 'Stadium')
COLLECTION_UNIFORM_TYPES = ('standard', 'alternates', 'al_throwbacks', 'nl_throwbacks', 'milb')
COLLECTION_SET_NAMES = ('CORE', 'SET 1', 'SET 2', 'SET 3', 'SET 4', 'SET 5')


def collection_uuid(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def collection_values(value, allowed):
    return (isinstance(value, list) and bool(value)
            and all(type(member) is type(allowed[0]) and member in allowed for member in value)
            and len(value) == len(set(value)))


def valid_collection_selector(selector):
    if not isinstance(selector, dict):
        return False
    if 'live_teams' in selector:
        return (content_record(selector, {'live_teams'})
                and collection_values(selector['live_teams'], tuple(range(-1, len(MLB_TEAMS)))))
    if 'set' in selector:
        if not selector.keys() <= {'set', 'order'} or selector['set'] not in COLLECTION_SET_NAMES:
            return False
        if 'order' not in selector:
            return True
        order = selector['order']
        return (selector['set'] in COLLECTION_SET_NAMES[1:] and isinstance(order, list) and bool(order)
                and all(collection_uuid(uuid) for uuid in order) and len(order) == len(set(order)))
    if 'affinity' in selector:
        return (content_record(selector, {'affinity'}) and type(selector['affinity']) is int
                and 1 <= selector['affinity'] <= AFFINITY_SEASON)
    if 'live_rarities' in selector:
        return (selector.keys() <= {'live_rarities', 'positions'}
                and collection_values(selector['live_rarities'], tuple(RARITY_ID))
                and ('positions' not in selector or collection_values(selector['positions'], tuple(FIELD_NUMBER))))
    if 'members' in selector:
        members = selector['members']
        return (content_record(selector, {'members'}) and isinstance(members, dict) and bool(members)
                and members.keys() <= set(COLLECTION_ITEM_TYPES)
                and all(isinstance(ids, list) and bool(ids) and all(collection_uuid(uuid) for uuid in ids)
                        and len(ids) == len(set(ids)) for ids in members.values()))
    kind = selector.get('inventory')
    if kind == 'Equipment':
        return (selector.keys() <= {'inventory', 'rarity', 'skin', 'slots'} and len(selector) > 1
                and ('rarity' not in selector or selector['rarity'] in tuple(RARITY_ID))
                and ('skin' not in selector or type(selector['skin']) is bool)
                and ('slots' not in selector or
                     isinstance(selector['slots'], list) and bool(selector['slots'])
                     and all(content_text(slot) for slot in selector['slots'])
                     and len(selector['slots']) == len(set(selector['slots']))))
    if kind == 'Unlockable':
        return (selector.keys() <= {'inventory', 'rarity', 'subcategory', 'uniform'} and len(selector) > 1
                and ('rarity' not in selector or selector['rarity'] in tuple(RARITY_ID))
                and ('subcategory' not in selector or
                     collection_values(selector['subcategory'], tuple(range(10000, 10009))))
                and ('uniform' not in selector or selector['uniform'] in COLLECTION_UNIFORM_TYPES
                     and selector.get('subcategory') == [10008]))
    return False


def validate_collection_content(data, packs, invalid):
    if not content_record(data, {'groups', 'collections'}):
        raise invalid('collections.json needs groups and collections')
    groups, collections = {}, {}
    for key, index, fields in (
        ('groups', groups, {'id', 'name', 'texture'}),
        ('collections', collections, {'id', 'name', 'texture', 'group_id', 'description', 'selector', 'tiers'}),
    ):
        records = data[key]
        if not isinstance(records, list) or not records:
            raise invalid(f'collections.json {key} must be a nonempty list')
        for number, record in enumerate(records, 1):
            if (not content_record(record, fields) or not content_positive(record['id'])
                    or record['id'] in index or not content_text(record['name'])
                    or not isinstance(record['texture'], str)
                    or not re.fullmatch(r'COLLECT_[A-Z0-9_]+', record['texture'])):
                raise invalid(f'collections.json {key} row {number} needs a unique ID, name and collection texture')
            index[record['id']] = record
    if any(not content_positive(row['group_id']) or row['group_id'] not in groups for row in collections.values()):
        raise invalid('collections.json collection references an unknown group')
    if {row['group_id'] for row in collections.values()} != groups.keys():
        raise invalid('collections.json every group needs at least one collection')
    for row in collections.values():
        label = f"collections.json collection {row['id']}"
        if not content_text(row['description']) or not valid_collection_selector(row['selector']):
            raise invalid(f'{label} needs a description and a valid membership selector')
        tiers = row['tiers']
        if not isinstance(tiers, list) or not tiers:
            raise invalid(f'{label} needs reward tiers')
        previous = 0
        for number, tier in enumerate(tiers, 1):
            if not content_record(tier, {'threshold', 'reward'}):
                raise invalid(f'{label} tier {number} needs a threshold and reward')
            threshold, reward = tier['threshold'], tier['reward']
            if threshold != 'all' or number != len(tiers):
                if not content_positive(threshold) or threshold <= previous:
                    raise invalid(f'{label} tiers must increase and only the final tier may require All')
                previous = threshold
            kind = reward.get('kind') if isinstance(reward, dict) else None
            if kind in ('currency', 'pack'):
                validate_expanded_reward(reward, packs, label, invalid)
                if kind == 'pack' and (len(reward['products']) != 1
                                       or not reward.keys() <= {'kind', 'products', 'quantity', 'stubs', 'xp'}):
                    raise invalid(f'{label} tier {number} needs one pack product')
                continue
            fields = {'kind', 'name'}
            if kind in ('card', 'item'):
                fields.add('uuid')
            if kind == 'item':
                fields.add('item_type')
            if (kind not in ('card', 'item', 'substitute')
                    or not fields <= reward.keys() <= fields | {'stubs', 'xp'}
                    or not content_text(reward['name'])
                    or 'uuid' in fields and not collection_uuid(reward['uuid'])
                    or kind == 'item' and reward['item_type'] not in COLLECTION_ITEM_TYPES[1:]
                    or any(not content_positive(reward[key]) for key in ('stubs', 'xp') if key in reward)):
                raise invalid(f'{label} tier {number} needs a valid item reward or substitute')
    return {'groups': groups, 'collections': collections}


def collection_saved(state, collection_id):
    return state.get('collections', {}).get(str(collection_id), {})


def collection_locked_uuids(state):
    return {uuid for saved in state.get('collections', {}).values() for uuid in saved.get('locked', ())}


def collection_uniform_type(row):
    name = row['name'].strip().casefold()
    if name.startswith('cleveland '):
        name = re.sub(r'^cleveland (?!guardians )', 'cleveland guardians ', name)
    for club, (_, city, nick) in enumerate(MLB_TEAMS):
        prefix = f'{city} {nick} '.casefold()
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix):]
        if re.fullmatch(r'(?:home|road|alternate|digital camo).* \d{4}', suffix):
            return 'al_throwbacks' if club < 15 else 'nl_throwbacks'
        if suffix in ('home', 'road', 'bp home', 'bp road'):
            return 'standard'
        if suffix.startswith(('alternate', 'digital camo')):
            return 'alternates'
        return None
    if row.get('rarity') == 'Silver' and name.endswith((' home', ' road')):
        return 'milb'
    return None


def collection_inventory_match(selector, row):
    if 'rarity' in selector and row.get('rarity') != selector['rarity']:
        return False
    if 'slots' in selector and row.get('slot') not in selector['slots']:
        return False
    if 'skin' in selector:
        skin = ('batskin' in _item_key(row.get('name', ''))
                or _item_key(row.get('brand', '')) in ('batskin', 'batskins')
                or _item_key(row.get('slot', '')) in ('batskin', 'batskins'))
        if skin != selector['skin']:
            return False
    if ('subcategory' in selector
            and exchange_card_number(row.get('sub_category_id')) not in selector['subcategory']):
        return False
    return 'uniform' not in selector or collection_uniform_type(row) == selector['uniform']


def collection_item_face(kind, row, **fields):
    if kind == 'Player':
        return ET.fromstring('<item %s/>' % card_attrs(row, type_id=0, **fields))
    face = inventory_item(kind, row, **fields)
    return ET.fromstring(face) if face else None


def collection_affinity_members(season):
    content = active_title_content()
    item_ids = {item_id
                for track in content.team_affinity.values() if track.season == season
                for product_id in track.choices.values()
                for item_id in choice_pack_options(content.choice_packs[product_id])}
    return {hashlib.md5(str(item_id).encode('ascii'), usedforsecurity=False).hexdigest() for item_id in item_ids}


def collection_members(selector):
    if 'members' in selector:
        for kind, identities in selector['members'].items():
            rows = all_cards() if kind == 'Player' else inventory_data()['catalogue'].get(kind, ())
            uuids = set(identities)
            for row in rows:
                if row['uuid'] in uuids and (kind == 'Player' or collection_item_face(kind, row) is not None):
                    yield kind, row
        return
    if 'inventory' in selector:
        kind = selector['inventory']
        for row in inventory_data()['catalogue'].get(kind, ()):
            if collection_inventory_match(selector, row) and collection_item_face(kind, row) is not None:
                yield kind, row
        return
    if 'set' in selector:
        cards = [card for card in all_cards()
                 if card.get('set_name') == selector['set']
                 and card.get('series') not in ('Live', 'Live Series', 'Ballplayer')]
        if 'order' in selector:
            position = {uuid: i for i, uuid in enumerate(selector['order'])}
            cards.sort(key=lambda card: (
                -card['ovr'], position.get(card['uuid'], len(position)), card['uuid']))
        yield from (('Player', card) for card in cards)
        return
    affinity = collection_affinity_members(selector['affinity']) if 'affinity' in selector else set()
    for card in all_cards():
        live = card.get('series') in ('Live', 'Live Series')
        if 'live_teams' in selector:
            match = live and card['team_id'] in selector['live_teams']
        elif 'live_rarities' in selector:
            match = (live and card['rarity'] in selector['live_rarities']
                     and ('positions' not in selector or card['display_position'] in selector['positions']))
        else:
            match = card['uuid'] in affinity
        if match:
            yield 'Player', card


def collection_texture(record):
    texture = record['texture']
    for folder in (LAYOUT.base, UPDATE_DIR):
        if folder and (Path(folder) / 'CROSS' / 'LIVE' / (texture + '.WEBP')).is_file():
            return texture
    return 'COLLECT_SERIES'


def collection_tiers(definition, count):
    authored = definition['tiers']
    final = authored[-1]['threshold']
    for tier in authored:
        threshold = tier['threshold']
        if final != 'all' or threshold == 'all' or threshold < count:
            yield str(threshold), count if threshold == 'all' else threshold, tier['reward']


def collection_progress(definition, members, saved):
    locked = set(saved.get('locked', ()))
    total = definition['tiers'][-1]['threshold']
    if total != 'all' and definition['selector'].get('set') in COLLECTION_SET_NAMES[1:]:
        # A catalogue change can hide a saved edition. Its UUID still counts for settlement.
        return len(locked), total
    count = sum(row['uuid'] in locked for _, row in members)
    return min(count, total) if total != 'all' else count, len(members) if total == 'all' else total


def collection_inventory(state, members):
    kinds = {kind for kind, _ in members}
    inventory = {}
    for kind in kinds:
        rows = cards(state) if kind == 'Player' else equip_owned_rows(kind, state)
        for row in rows:
            if row.get('simulated_ownership'):
                row = dict(row, quantity=row['quantity'] - 1)
            if row['quantity'] > 0:
                inventory[kind, row['uuid']] = row
    return inventory


class CollectionReward(NamedTuple):
    stubs: int
    xp: int
    kind: str
    row: dict | None = None
    product: int = 0
    quantity: int = 1


def collection_reward(reward):
    stubs, xp, kind = reward.get('stubs', 0), reward.get('xp', 0), reward['kind']
    if kind == 'currency':
        return CollectionReward(stubs, xp, 'currency')
    if kind == 'card':
        card = next((row for row in all_cards() if row['uuid'] == reward['uuid']), None)
        if card and card.get('roster_player_id', 0) > 0 and card['display_position'] in FIELD_NUMBER:
            handle, art_id = player_art()['override'].get(card['item_id'], ('', 0))
            native_uuid = hashlib.md5(str(art_id).encode('ascii'), usedforsecurity=False).hexdigest()
            if handle and handle != 'ACTIONGENERIC' and (art_id == card['item_id'] or native_uuid == card['uuid']):
                return CollectionReward(stubs, xp, 'Player', card)
    elif kind == 'item':
        item_type = reward['item_type']
        row = next((row for row in inventory_data()['catalogue'].get(item_type, ())
                    if row['uuid'] == reward['uuid']), None)
        if row and collection_item_face(item_type, row) is not None:
            return CollectionReward(stubs, xp, item_type, row)
    elif kind == 'pack':
        product = reward['products'][0]
        if product in SHOP_PACKS:
            available = shop_reward_pools(SHOP_PACKS[product]) is not None
        else:
            try:
                choice_pack_offer(choice_pack_products()[product])
            except ShopRefusal:
                available = False
            else:
                available = True
        if available:
            return CollectionReward(stubs, xp, 'pack', product=product, quantity=reward.get('quantity', 1))
    return CollectionReward(stubs + AFFINITY_CARD_FALLBACK_STUBS, xp, 'currency')


def collection_reward_face(reward):
    fields = dict(collection_index=0, slot_type_id=0, sub_category_id=0, seq_level=0)
    if reward.row is not None:
        # The source face supplies category and slot for non-player types.
        face = collection_item_face(reward.kind, reward.row, quantity=1, no_sell=1, collection_index=0, seq_level=0)
        face.attrib.setdefault('slot_type_id', '0')
        face.attrib.setdefault('sub_category_id', '0')
        face.attrib.setdefault('short_description', face.get('name', ''))
        return face
    if reward.product:
        product = SHOP_PACKS.get(reward.product)
        if product is None:
            choice = choice_pack_products()[reward.product]
            name, type_id = choice['name'], 6
            texture = choice['texture'] if choice['texture'] in shop_pack_art(UPDATE_DIR)['names'] else 'PACK_THESHOW'
        else:
            name, type_id = product.name, 4
            texture = product.texture if shop_picture_available(product) else 'PACK_THESHOW'
        return mini_node(ET.Element('preview'), 'item', id=reward.product, item_id=reward.product, type_id=type_id,
                         name=name, short_description=name, texture_name=texture, rarity_id=RARITY_ID['Diamond'],
                         rank=0, quantity=reward.quantity, no_sell=1, **fields)
    return None


def collection_detail(definition, members, state, gained=(), resolved=None):
    response = ET.Element('response')
    saved = collection_saved(state, definition['id'])
    progress, total = collection_progress(definition, members, saved)
    detail = mini_node(response, 'collection', id=definition['id'], name=definition['name'],
                       description=definition['description'], is_complete=str(progress >= total).lower())
    if gained:
        detail.set('gained_item_ids', ','.join(map(str, gained)))
    items = ET.SubElement(detail, 'items')
    inventory = collection_inventory(state, members)
    parallels = owned_parallel_levels(state, [row for (kind, _), row in inventory.items() if kind == 'Player'])
    locked = set(saved.get('locked', ()))
    no_sell = collection_locked_uuids(state)
    for kind, row in members:
        current = inventory.get((kind, row['uuid']))
        fields = dict(quantity=current['quantity'] if current else 0, collection_index=int(row['uuid'] in locked),
                      no_sell=int(bool(current) and (row['uuid'] in no_sell or row.get('is_sellable') is False
                                                    or str(current.get('no_sell', 0)).lower() in ('1', 'true'))),
                      seq_level=0)
        if kind == 'Player':
            fields.update(parallels=parallels, short_description='Player card', set_name=row.get('set_name') or '',
                          series_name='Live Series' if row.get('series') == 'Live' else row.get('series', ''),
                          series_texture_name=row.get('series_texture_name') or '')
        item = collection_item_face(kind, row, **fields)
        item.attrib.setdefault('slot_type_id', '0')
        item.attrib.setdefault('sub_category_id', '0')
        items.append(item)
    # The client counts collected item rows for the grid counter. Reward progress tops out at the final tier.
    rewards = mini_node(detail, 'rewards', progress_current=min(progress, total), progress_max=total)
    claimed = set(saved.get('paid', ()))
    for key, threshold, reward in reversed(list(collection_tiers(definition, len(members)))):
        tier = resolved[key] if resolved and key in resolved else collection_reward(reward)
        face = collection_reward_face(tier)
        element = mini_node(rewards, 'reward', item_id=face.get('item_id') if face is not None else 0,
                            qty_required=0 if key == 'all' else threshold, has_collected=str(key in claimed).lower(),
                            xp=tier.xp, stubs=tier.stubs)
        if face is not None:
            element.append(face)
    return mini_xml(response)


class CollectionRefusal(Exception):
    """A collection request could not be applied."""


def collection_advance(definition, members, state, item_ids):
    by_id = {row['item_id']: (kind, row['uuid']) for kind, row in members}
    if not isinstance(item_ids, str) or len(item_ids) > 11 * len(by_id):
        raise CollectionRefusal('Select owned items to collect.')
    selected = [exchange_card_number(value) for value in item_ids.split(',')]
    if len(set(selected)) != len(selected) or any(value not in by_id for value in selected):
        raise CollectionRefusal('The selection has invalid or ineligible items.')
    inventory = collection_inventory(state, members)
    if any(by_id[value] not in inventory for value in selected):
        raise CollectionRefusal('You must own every selected item.')
    saved = collection_saved(state, definition['id'])
    locked = set(saved.get('locked', ()))
    new = {by_id[value][1] for value in selected} - locked
    if not new:
        return collection_detail(definition, members, state)
    count, total = collection_progress(definition, members, saved)
    updated_count = count + len(new)
    if updated_count > total and definition['selector'].get('set') not in COLLECTION_SET_NAMES[1:]:
        raise CollectionRefusal('The selection exceeds the remaining collection requirement.')
    saved = state.setdefault('collections', {}).setdefault(str(definition['id']), {})
    saved['locked'] = sorted(locked | new)
    claimed = set(saved.get('paid', ()))
    profile = state.setdefault('profile', {})
    gained, resolved = [], {}
    for key, threshold, reward in collection_tiers(definition, len(members)):
        if key in claimed or threshold > updated_count:
            continue
        tier = resolved[key] = collection_reward(reward)
        note_owed_reward(state, reward, tier.kind == 'currency', {'collection': definition['id'], 'tier': key})
        if tier.kind == 'Player':
            grant_card_copies(state, tier.row, 1)
            gained.append(tier.row['item_id'])
        elif tier.kind == 'pack':
            shop = state.setdefault('pack_shop', {})
            for _ in range(tier.quantity):
                gained.append(grant_owned_pack(shop, tier.product))
        elif tier.row is not None:
            items = state.setdefault('pack_shop', {}).setdefault('gained_items', {})
            gains = items.setdefault(tier.kind, {})
            uuid = tier.row['uuid']
            gains[uuid] = gains.get(uuid, 0) + 1
            gained.append(tier.row['item_id'])
        if tier.stubs:
            profile['stubs'] = profile.get('stubs', 0) + tier.stubs
        if tier.xp:
            queue_profile_xp(profile, tier.xp)
        claimed.add(key)
    saved['paid'] = sorted(claimed)
    # Complete the synchronous transaction only after the reply is serializable.
    reply = collection_detail(definition, members, state, gained, resolved)
    save_state(state)
    return reply


def collections_reply(name, params):
    """Collect > Collections. See reports/online/dd-content/collections.md for the wire contract."""
    query = params_of(params)
    content = active_title_content().collections
    if not isinstance(query, dict) or content is None:
        return None
    groups, definitions = content['groups'], content['collections']
    response = ET.Element('response')
    if name == 'collection.view_groups':
        parent = ET.SubElement(response, 'collection_groups')
        for group_id, group in groups.items():
            if any(next(collection_members(row['selector']), None) is not None
                   for row in definitions.values() if row['group_id'] == group_id):
                mini_node(parent, 'collection_group', id=group_id, name=group['name'],
                          texture_name=collection_texture(group))
        return mini_xml(response)
    if name == 'collection.view_collections':
        parent = ET.SubElement(response, 'collections')
        group_id = exchange_card_number(query.get('collection_group_id'))
        if group_id in groups:
            state = load_state(migrate_team=False)
            for row in definitions.values():
                if row['group_id'] != group_id:
                    continue
                members = list(collection_members(row['selector']))
                if members:
                    progress, total = collection_progress(row, members, collection_saved(state, row['id']))
                    mini_node(parent, 'collection', id=row['id'], name=row['name'],
                              texture_name=collection_texture(row), is_complete=str(progress >= total).lower())
        return mini_xml(response)
    collection_id = exchange_card_number(query.get('collection_id'))
    definition = definitions.get(collection_id)
    members = list(collection_members(definition['selector'])) if definition else []
    if not members:
        return None
    state = load_state(migrate_team=False)
    if name == 'collection.advance':
        return collection_advance(definition, members, state, query.get('item_ids'))
    if name == 'collection.view':
        return collection_detail(definition, members, state)
    return None


def home_panels(params):
    """arena_home.panels (0xe203a0 -> 0xe1e770, stash ARENA_PANELS); study proposals\\home-screen.md.

    <roster><position/> x10 become BADGE0..BADGE9 in XML order: the ten squad cards on the Home field diagram
    (order P, C, 1B, 2B, 3B, SS, LF, CF, RF, DH is INFERRED from the field coordinates; the pitcher is the first
    starter). <curr_season><season short_name= time_remaining= all_sets_eligible=><sets/></season> fills the
    "Season Squad Set Requirements" box (short_name 1 shows "S1"). <squad_stats ovr= con= pwr= spd= def= pit=/>
    fills the team summary beside the diagram (Overall, Contact, Power, Speed, Defense, Pitching); that summary is
    what Home shows once the starter tutorial counts as done (five tasks, step 5), as in the real game. Other
    panels (best, packs...) are optional and left out."""
    squad = current_squad()
    lineup, dh, bench, starters, relief = squad
    # Same numbers as the squad list (ovr) and the Manage Squad header (the five ratings).
    summary = '<squad_stats ovr="%d" %s/>' % (mini_overall(squad), squad_stats(lineup + dh, starters + relief))
    slots = {c.get('lineup_pos'): c for c in lineup + dh}
    if starters:
        slots[0] = starters[0]
    # The Collect screen's season box prints curr_season time_remaining as a plain count
    # ("N Remaining"), so it stays 0; only the program panel below carries a time.
    s6 = ranked_enabled()
    number = 6 if s6 else 1
    season_days = math.ceil((ranked_season()[1] - time.time()) / 86400) if s6 else 0
    sets = ('<sets>' + ''.join(f'<set name="{name}" enabled="1" is_live_set="{int(name == "CORE")}"/>'
                              for name in COLLECTION_SET_NAMES) + '</sets>') if s6 else '<sets/>'
    season = (f'<curr_season><season name="Season {number}" short_name="{number}" '
              f'time_remaining="{season_days}" all_sets_eligible="1">{sets}</season></curr_season>')
    # The hub reads ARENA_PANELS.program.id / remaining_time for the Programs menu's "Ends In"
    # (EXPIRED when the panel is missing; found by the Show 24 session).
    season += '<program id="%d" remaining_time="%d"/>' % (PROGRAM_ID, PERMANENT_PROGRAM_TIME)
    season += summary
    state = load_state()
    if s6:
        season += ranked_hub_panel(state)
    affinity = affinity_home_panel(state)
    if any(i not in slots for i in range(10)):
        return '<response>%s%s</response>' % (season, affinity)
    report = captain_report(state=state)
    parallels = owned_parallel_levels(state)
    rows = ''.join('<position %s/>' % card_attrs(slots[i], parallels=parallels, position=i, new_position=i,
                                                 **{'captain': 0, 'captained': 0, **captain_flags(slots[i], report)},
                                                 is_oop=0, is_2nd=0, has_rank_change=0, has_matchup=0, has_augment=0)
                   for i in range(10))
    return '<response><roster>%s</roster>%s%s</response>' % (rows, season, affinity)


CARD_ART_HOST = 's3.amazonaws.com'
CARD_ART_PATH = '/mlb23-production-2023/scout-card-art/'
PLAYER_ART_DOWNLOAD_LIMIT = 3500  # Leave room in the 4,000-entry client cache.
_card_art = None

# THE GAME'S OWN UPDATE PACKAGE (v1.21, unpacked beside the base game) carries the real art of the special cards:
# CROSS\LIVE\AS_<handle>_<id>.WEBP, 2,674 files, named exactly like the download cache key as_<handle>_<id>, and
# 457 more action shots under PS4\UI\ART\ACTIONSHOTS. The v1.00 game does not see that folder, so the server
# hands the files over through the same download route as the website art. <handle> is [series code]_[team]_
# LAST_FIRST; the series codes below are the dominant code among each series' cards (counted 2026-11-19).
UPDATE_DIR = None if LAYOUT.install and os.environ.get('SHOW23_NO_UPDATE_ART') == '1' else LAYOUT.update
SERIES_ART = {'Captain': 'CPT', 'Topps Now': 'TN', '2023 Finest': 'F23', 'Monthly Awards': 'MA', 'Kaiju': 'KAI',
              'World Baseball Classic': 'WBC', 'Future Stars': 'FS', 'Finest': 'F', 'Charisma': 'CAR', 'Snapshot': 'SNP',
              '2023 All-Star': 'AS23', '2023 Postseason': 'P23', 'Awards': 'AW', 'Milestone': 'MS', 'All-Star Game': 'ASG',
              'Home Run Derby': 'HRD', "Great Race of '98": 'GR98', 'Postseason': 'P', 'Signature': 'S', 'Prime': 'PR',
              '2023 Home Run Derby': 'HR23', 'Jin Kim': 'WTR', 'Sanford Greene': 'SG', 'London': 'LON', 'Mexico City': 'MXS',
              '2023 Draft': 'DRFT', 'Incognito': 'IC', '2nd Half Heroes': '2H', 'All-Star': 'AS', 'Rookie': 'RC',
              'Veteran': 'V', 'Breakout': 'B'}                    # GUESS for the last five and for Jin Kim / Sanford Greene
_update_art = None


def update_art(c):
    """(handle, id, file path, 'webp' | 'tex') of a card's own picture in the update package, or None."""
    global _update_art
    if UPDATE_DIR is None:
        return None
    if _update_art is None:
        import re as _re
        _update_art = {'live': {}, 'tex': {}}
        try:
            for f in os.listdir(os.path.join(UPDATE_DIR, 'CROSS', 'LIVE')):
                m = _re.match(r'^AS_(.+)_(\d+)\.WEBP$', f.upper())
                if m:
                    tail = '_'.join(m.group(1).split('_')[-2:])
                    _update_art['live'].setdefault(tail, []).append((m.group(1), int(m.group(2)), os.path.join(UPDATE_DIR, 'CROSS', 'LIVE', f)))
            shots = os.path.join(UPDATE_DIR, 'PS4', 'UI', 'ART', 'ACTIONSHOTS')
            for f in os.listdir(shots):
                if f.upper().endswith('.TEX'):
                    _update_art['tex'][f[:-4].upper()] = os.path.join(shots, f)
        except OSError:
            pass
    first, _, last = c['name'].strip().partition(' ')
    base = _shot_part(last) + '_' + _shot_part(first)
    cands = _update_art['live'].get(base, [])
    series = c.get('series')
    if series == 'Live':
        plain = sorted(x for x in cands if x[0] == base)
        if plain:
            return plain[-1] + ('webp',)                       # the newest plain picture
    else:
        code = SERIES_ART.get(series)
        if code:
            team = SHOT_TEAM.get(c.get('team_short_name', ''), c.get('team_short_name', ''))
            mine = sorted(x for x in cands if x[0].startswith(code + '_'))
            exact = [x for x in mine if x[0] == '%s_%s_%s' % (code, team, base)]
            if exact or mine:
                return (exact or mine)[0] + ('webp',)          # several cards of one series and player: the first
    if actionshot_handle(c) == 'ACTIONGENERIC' and base in _update_art['tex']:
        return (base, c['item_id'], _update_art['tex'][base], 'tex')
    return None


def register_picture(registry, name, art_id, url_id, data, extension='.webp', limit=512 * 1024):
    """Publish one texture ZIP using the existing manifest and HTTP routes."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED, allowZip64=False) as z:
        z.writestr(zipfile.ZipInfo(name + extension), data)
    body = buf.getvalue()
    if len(body) > limit:
        return False
    digest = hashlib.md5(body).hexdigest()
    path = '%s%s-%s.zip' % (CARD_ART_PATH, url_id, digest)
    registry['entries'].append((name, art_id, digest, 'https://%s%s' % (CARD_ART_HOST, path)))
    registry['files']['/__host/' + CARD_ART_HOST + path] = body
    return True


def walkup_player_handle(card):
    first, _, last = card['name'].strip().partition(' ')
    # 0x9bf200 copies at most 15 bytes per name. 0x9c5360 joins last_first,
    # removes the listed delimiters and folds ASCII case.
    raw = b'_'.join(part.encode('utf-8')[:15] for part in (last, first))
    try:
        name = raw.translate(None, b" \\.,`-'").lower().decode('utf-8')
    except UnicodeDecodeError:
        return None
    return name if all(char.isalnum() or char == '_' for char in name) else None


def texture_cache_hash(name):
    value = 0
    for byte in name.encode('utf-8').lower():
        value = (((value << 8) | (value >> 24)) ^ (byte if byte < 128 else byte - 256)) & 0xffffffff
    return value | 0x80000000  # Native 0x1ae47d0.


def prepare_walkup_art(registry, pool):
    """Point each in-game edition at its existing picture or a cache alias."""
    import io

    published = {name: url for name, _, _, url in registry['entries']}
    if not published:
        return
    prefixes = registry['walkup_prefixes']
    occupied = {texture_cache_hash(name) for name in published}
    for card in pool:
        item_id = card['item_id']
        art = registry['override'].get(item_id)
        if not art or card.get('series') in (None, '', 'Live', 'Live Series'):
            continue
        handle, art_id = art
        if item_id not in registry['full_art_ids'] and not (card.get('imported_special') and item_id == art_id):
            continue  # The override can be a plain photo borrowed from a different edition.
        source = f'as_{handle}_{art_id}'
        url = published.get(source)
        player_handle = walkup_player_handle(card)
        if not url or not player_handle:
            continue
        # The in-game getter uses the roster item_id as the suffix. If the
        # existing key matches, it only needs the part before last_first.
        if art_id == item_id and handle.lower().endswith(player_handle):
            prefix = handle[:-len(player_handle)]
            if re.fullmatch(r'[A-Za-z0-9_]{0,14}', prefix):
                prefixes[item_id] = prefix
                continue
        alias = f'as_ig_{player_handle}_{item_id}'
        key = texture_cache_hash(alias)
        if len(registry['entries']) >= PLAYER_ART_DOWNLOAD_LIMIT or key in occupied:
            continue
        try:
            archive = registry['files']['/__host/' + url.removeprefix('https://')]
            with zipfile.ZipFile(io.BytesIO(archive)) as file:
                picture = file.read(source + '.webp')
        except (KeyError, zipfile.BadZipFile):
            continue
        if register_picture(registry, alias, item_id, f'walkup-{item_id}', picture):
            occupied.add(key)
            prefixes[item_id] = 'ig_'


def designed_card_series(card):
    return card.get('series') not in (None, '', 'Live', 'Live Series', 'Captain')


def publish_special_art(registry, card):
    item_id = card['item_id']
    source = _special_art.get(item_id)
    if source:
        handle, path = source
        kind = 'disc'
    else:
        handle = 'SITE'
        path = _import_picture_dir / (card['uuid'] + '.webp')
        kind = 'site'
    try:
        with path.open('rb') as file:
            data = file.read(512 * 1024 + 1)
    except OSError:
        return None
    if imported_cards_module().picture_suffix(data) != '.webp':
        return None
    name = f'as_{handle}_{item_id}'
    if register_picture(registry, name, item_id, item_id, data):
        registry['override'][item_id] = (handle, item_id)
        if designed_card_series(card):
            registry['full_art_ids'].add(item_id)
        return kind
    return None


def publish_disc_art(registry):
    pool = all_cards()
    if not pool:
        return
    with open(derived_roster_path('disc-art.json'), encoding='utf-8') as file:
        index = json.load(file)
    plain = [card for card in pool if not card.get('imported_special')]
    special = [card for card in pool if card.get('imported_special')]
    for card in plain:
        source = index.get(str(card['roster_player_id']))
        if not source:
            continue
        handle = source['handle']
        item_id = card['item_id']
        art_id = source['art_id'] or item_id
        if source['edition'] == 'base' and source['kind'] != 'mug':
            # The base bank and its plain WebPs are mounted by the client.
            registry['override'][item_id] = (handle, art_id)
            continue
        root = LAYOUT.base if source['edition'] == 'base' else UPDATE_DIR
        if root is None:
            continue
        path = os.path.abspath(os.path.join(root, source['path']))
        if os.path.commonpath((root, path)) != root:
            continue
        try:
            with open(path, 'rb') as file:
                data = file.read(512 * 1024 + 1)
        except OSError:
            continue
        extension = '.webp' if source['kind'] == 'webp' else '.tex'
        if register_picture(registry, 'as_%s_%d' % (handle, art_id), art_id, item_id, data, extension):
            registry['override'][item_id] = (handle, art_id)
    print('disc card art: %d matches, %d downloads' % (len(registry['override']), len(registry['entries'])))
    if special:
        counts = Counter()
        plain_by_player = {card['roster_player_id']: registry['override'][card['item_id']]
                           for card in plain if card['item_id'] in registry['override']}
        for card in special:
            kind = publish_special_art(registry, card) if len(registry['entries']) < PLAYER_ART_DOWNLOAD_LIMIT else None
            if kind is None:
                fallback = plain_by_player.get(card['roster_player_id'])
                if fallback:
                    registry['override'][card['item_id']] = fallback
                kind = 'photo' if fallback else 'generic'
            counts[kind] += 1
        print('imported card art: %d disc, %d site, %d plain photo, %d generic'
              % tuple(counts[kind] for kind in ('disc', 'site', 'photo', 'generic')))
        prepare_walkup_art(registry, special)


def player_art():
    """Special cards' own art, served as downloads (study: reports\\online\\proposals\\card-art-download.md).

    The card picture function (case 7 of 0xa1a970) looks in the downloaded-texture cache for the key
    as_<actionshot_handle>_<actionshot_id> before the disc. The cache is announced by <textures><texture name= id=
    md5= content_url=/> in the mlb_login.post_update reply (0x1d41740 -> 0xa88c10); the game GETs content_url and
    wants a ZIP holding <name>.webp (0xa87019; md5 = lowercase md5 of the whole ZIP, compared with strcmp). Disc
    action shots are 256 x 256, so the art is padded onto a 256 x 256 canvas. The pictures are the site's `img` of
    the user's special cards (tools\\theshow-cardart.py; downloaded with his approval, 2026-11-19). Returns
    the texture entries, ZIP files, card picture overrides and IDs with a complete designed face."""
    global _card_art
    if _card_art is not None:
        return _card_art
    _card_art = {'entries': [], 'files': {}, 'override': {}, 'full_art_ids': set(), 'walkup_prefixes': {}}
    if CARD_SOURCE == 'disc':
        publish_disc_art(_card_art)
        return _card_art
    import io
    files = {}
    if CARD_SOURCE == 'site':
        try:
            snap = CATALOGUE_DIR
            folder = os.path.join(snap, sorted(os.listdir(snap))[-1], 'art', 'img')
            files = {f.split('.')[0]: os.path.join(folder, f) for f in os.listdir(folder) if not f.endswith(('.json', '.part'))}
        except Exception:
            pass
    counts = {'update': 0, 'update_tex': 0, 'site': 0}

    def publish(c, handle, art_id, member_ext, data, kind):
        name = 'as_%s_%d' % (handle, art_id)
        if register_picture(_card_art, name, art_id, c['item_id'], data, member_ext):
            _card_art['override'][c['item_id']] = (handle, art_id)
            # Research item IDs are local. The site's UUID identifies the real card.
            if designed_card_series(c) and (
                kind == 'site' or (
                    kind == 'update' and
                    hashlib.md5(str(art_id).encode('ascii'), usedforsecurity=False).hexdigest() == c['uuid']
                )
            ):
                _card_art['full_art_ids'].add(c['item_id'])
            counts[kind] += 1
    seen = set()
    owned = cards(load_state(migrate_team=False))
    # A collection must be able to preview a prize the player has yet to earn.
    collections = (active_title_content().collections or {}).get('collections', {})
    rewards = {tier['reward']['uuid'] for row in collections.values()
               for tier in row['tiers'] if tier['reward']['kind'] == 'card'}
    missing = rewards - {card['uuid'] for card in owned}
    pool = [*owned, *(card for card in all_cards() if card['uuid'] in missing)]
    prize_cards = [card for card in pool if card['uuid'] in rewards]
    if prize_cards:
        importer = imported_cards_module()
        prize_ids = importer.card_ids(prize_cards)
        prize_pictures = importer.disc_pictures(LAYOUT.base, UPDATE_DIR)
    else:
        prize_ids, prize_pictures = {}, {}
    for c in pool:
        try:
            # 1. An exact authored prize or a picture from the update package.
            prize_id = prize_ids.get(c['uuid'])
            prize = prize_pictures.get(prize_id)
            own = (prize[0], prize_id, prize[1], 'webp') if prize else update_art(c)
            if own and (own[0], own[1]) not in seen:
                seen.add((own[0], own[1]))
                publish(c, own[0], own[1], '.' + own[3], open(own[2], 'rb').read(), 'update' if own[3] == 'webp' else 'update_tex')
                continue
            if own:
                _card_art['override'][c['item_id']] = (own[0], own[1])
                continue
            # 2. The website's picture of a special card; preserve the whole design.
            src = files.get(c['uuid'])
            if not src or c.get('series') == 'Live':
                continue
            from PIL import Image, ImageOps
            with Image.open(src) as pic:
                rgba = ImageOps.exif_transpose(pic).convert('RGBA')
            canvas = ImageOps.pad(rgba, (256, 256), Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
            webp = io.BytesIO()
            canvas.save(webp, 'WEBP', quality=90, method=4)
            publish(c, actionshot_handle(c), c['item_id'], '.webp', webp.getvalue(), 'site')
        except Exception as e:
            print('card art: %s skipped (%r)' % (c['name'], e))
    print('card art: %d from the update package (+%d action shots), %d from the website download'
          % (counts['update'], counts['update_tex'], counts['site']))
    prepare_walkup_art(_card_art, owned)
    return _card_art


@lru_cache(maxsize=8)
def authored_preview_art(update_dir, previews, namespace, art_base, limit=512 * 1024):
    """Expose update-only covers through the existing texture registry."""
    registry = {'entries': [], 'files': {}}
    if update_dir:
        for index, name in enumerate(previews):
            try:
                with open(Path(update_dir, 'CROSS', 'LIVE', name + '.WEBP'), 'rb') as source:
                    data = source.read(limit + 1)
            except OSError:
                continue
            if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
                register_picture(registry, name, art_base + index, f'{namespace}-{index}', data, limit=limit)
    return registry


# Full-screen backgrounds run to 1.6 MB in the update; other downloads keep the 512 KiB limit.
MOMENT_BACKGROUND_LIMIT = 2 * 1024 * 1024


def moment_backgrounds(content, registered=()):
    """Update-only Moment and Showdown moment backgrounds not already served as program art."""
    names = [row.get('texture_name') for row in (content.moments or {}).values()]
    names.extend(node.get('art') for row in (content.showdowns or {}).values() for node in row.get('moments', ()))
    return tuple(dict.fromkeys(
        name for name in names if name and name not in registered
        and not Path(LAYOUT.base, 'CROSS', 'LIVE', name + '.WEBP').is_file()))


WEEKLY_CONTENT = MISSION_CONTENT_DIR.parent / 'weekly' / 'challenges.json'
WEEKLY_NAMES = ('challenge.current', 'challenge.post_stats', 'challenge.view_leaderboard', 'leaderboard.view_challenge')


def weekly_document(name, params):
    query = params_of(params) if name == 'document.view_by_title' else None
    return query.get('title') if isinstance(query, dict) and query.get('document_category') == 'COTW' else None


def weekly_today():
    return datetime.date.today()


@lru_cache(maxsize=2)
def weekly_entries(path, stamp):
    return weekly_challenge.read_content(path)


@lru_cache(maxsize=2)
def weekly_players(path, stamp, art_path, art_stamp):
    with open(art_path, encoding='utf-8') as file:
        pictures = json.load(file)
    with open(path, encoding='utf-8') as file:
        players = {card['roster_player_id']: card for card in json.load(file) if card['series'] == 'Live'}
    return players, pictures


def file_stamp(path):
    # Two writes in a row can have the same time on Windows, so the size counts as well.
    status = os.stat(path)
    return status.st_mtime_ns, status.st_size


def weekly_matchup(day):
    entries = weekly_entries(WEEKLY_CONTENT, file_stamp(WEEKLY_CONTENT))
    prepare_disc_roster()
    path = derived_roster_path('disc-cards.json')
    art = derived_roster_path('disc-art.json')
    players, pictures = weekly_players(path, file_stamp(path), art, file_stamp(art))
    chosen = weekly_challenge.matchup(entries, day, players)
    if chosen and any(str(card['roster_player_id']) not in pictures for card in chosen[1:]):
        weekly_failure('missing card picture')
        return None
    return chosen


@lru_cache(maxsize=8)
def weekly_art(folders, requests):
    registry = {'entries': [], 'files': {}, 'names': set()}
    source = next((path for path in (Path(folder, 'CROSS', 'LIVE', 'PROFILEBANNER_COTW.WEBP') for folder in folders)
                   if path.is_file()), None)
    for index, (name, *texts) in enumerate(requests if source else ()):
        data = weekly_challenge.render_matchup(source, *texts)
        if not data or not register_picture(registry, name, 521900 + index, name, data):
            raise ValueError('weekly picture unavailable')
        registry['names'].add(name)
    return registry


@lru_cache(maxsize=8)
def weekly_failure(reason):
    # The same manifest is requested for every download, including the roster.
    print(f'weekly challenge unavailable ({reason})', file=sys.stderr)


def active_weekly_art(today=None):
    # The client takes the manifest at sign-in, so include the next week as well.
    requests = []
    try:
        today = weekly_today() if today is None else today
        for day in (today, today + datetime.timedelta(days=7)):
            chosen = weekly_matchup(day)
            if chosen:
                entry, batter, pitcher = chosen
                requests.append((weekly_challenge.picture_name(day), weekly_challenge.last_name(pitcher),
                                 weekly_challenge.last_name(batter), tuple((b['name'], b['points']) for b in entry['bonuses'])))
        return weekly_art(tuple(folder for folder in (UPDATE_DIR, LAYOUT.base) if folder), tuple(requests))
    except Exception as error:
        weekly_failure(type(error).__name__)
        return {'entries': [], 'files': {}, 'names': set(), 'unavailable': True}


def weekly_reply(name, params):
    try:
        day = weekly_today()
        chosen = weekly_matchup(day)
        if chosen is None:
            return EMPTY_XML, 'weekly challenge: no matchup'
        art = active_weekly_art(day)
        if art.get('unavailable'):
            return EMPTY_XML, 'weekly challenge: unavailable'
        if name == 'document.view_by_title':
            answer = weekly_challenge.document(weekly_document(name, params), chosen[0])
            return (envelope(answer), 'weekly challenge: text page') if answer else (EMPTY_XML, 'weekly challenge: no such page')
        state = load_state(migrate_team=False)
        if name == 'challenge.post_stats':
            what = weekly_challenge.take_upload(state, day, chosen[1]['roster_player_id'],
                                                weekly_challenge.parse_upload(params))
            if what is None:
                return EMPTY_XML, 'weekly challenge: ignored'
            if what != 'the same end again' and not save_state(state):
                return EMPTY_XML, 'weekly challenge: save pending'
            return EMPTY_XML, f'weekly challenge: {what}'
        user = os.environ.get('BB_USER_NAME', '').strip()
        if USER_NAME != 'ScoutLocal' or not user.isprintable() or not 0 < len(user) <= 32:
            user = USER_NAME
        if name == 'challenge.current':
            picture = weekly_challenge.picture_name(day)
            if picture not in art['names']:
                picture = ''
            answer = weekly_challenge.current(state, day, chosen, picture)
        elif name == 'challenge.view_leaderboard':
            answer = weekly_challenge.board(state, day, user)
        else:
            answer = weekly_challenge.page(state, day, user, ACCOUNT_ID)
        return envelope(answer), 'weekly challenge'
    except Exception as error:
        weekly_failure(type(error).__name__)
        return EMPTY_XML, 'weekly challenge: unavailable'


def card_art():
    """Combined registry used by post_update and the HTTP handler, including after hot reload."""
    players = player_art()
    packs = shop_pack_art(UPDATE_DIR)
    affinity = affinity_tile_art(UPDATE_DIR)
    previews = tuple(dict.fromkeys(row['preview_texture'] for row in conquest_maps().values()
                                  if row['id'] != CQ_CHALLENGE))
    conquest = authored_preview_art(UPDATE_DIR, previews, 'conquest', 521000)
    content = active_title_content()
    covers = tuple(row['cover'] for row in content.showdowns.values())
    showdown = authored_preview_art(UPDATE_DIR, covers, 'showdown', 521100)
    program_faces = []
    for row in content.programs.values():
        program_faces.extend((row['texture_name'], row['texture_name_bkg']))
        program_faces.extend(tier['reward'].get('texture') for tier in row['tiers'])
    program_textures = tuple(dict.fromkeys(
        name for name in program_faces if name and name not in packs.get('names', ())
        and not Path(LAYOUT.base, 'CROSS', 'LIVE', name + '.WEBP').is_file()))
    program = authored_preview_art(UPDATE_DIR, program_textures, 'program', 521200)
    collection_textures = tuple(dict.fromkeys(
        row['texture'] for index in (content.collections or {}).values() for row in index.values()
        if not Path(LAYOUT.base, 'CROSS', 'LIVE', row['texture'] + '.WEBP').is_file()))
    collections = authored_preview_art(UPDATE_DIR, collection_textures, 'collection', 521400)
    events = event_banner_art(UPDATE_DIR)
    moments = authored_preview_art(UPDATE_DIR, moment_backgrounds(content, program_textures), 'moment', 521600,
                                   limit=MOMENT_BACKGROUND_LIMIT)
    stories = authored_preview_art(UPDATE_DIR, story_textures(), 'storyline', 521800, limit=MOMENT_BACKGROUND_LIMIT)
    gear = equipment_faces()
    weekly = active_weekly_art()
    return {'entries': (players['entries'] + packs['entries'] + affinity['entries'] + conquest['entries']
                        + showdown['entries'] + gear['entries'] + program['entries'] + collections['entries']
                        + events['entries'] + moments['entries'] + stories['entries'] + weekly['entries']),
            'files': ChainMap(players['files'], packs['files'], affinity['files'], conquest['files'],
                              showdown['files'], gear['files'], program['files'], collections['files'],
                              events['files'], moments['files'], stories['files'], weekly['files']),
            'override': players['override']}


def post_update(params):
    # mlb_login.post_update: the reply file, plus the <textures> list of downloadable card art (see card_art()).
    with open(os.path.join(REPLIES_DIR, 'mlb_login.post_update.xml'), encoding='utf-8') as f:
        text = f.read()
    text = (text.replace('{now}', str(int(time.time()))).replace('{account_id}', str(ACCOUNT_ID)).replace('{user_name}', USER_NAME))
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    entries = card_art()['entries']
    if entries:
        textures = '<textures>%s</textures>' % ''.join('<texture name="%s" id="%d" md5="%s" content_url="%s"/>' % (esc(n), i, d, esc(u))
                                                      for n, i, d, u in entries)
        text = text.replace('</response>', textures + '</response>')
    return text.strip()


DD_UNLOCKED_STADIUM_IDS = (*range(30), 77)


def unlocked_stadiums(params):
    # arena_buy_stadiums.unlocked_stadiums / unlocked_stadiums2 (0x9c9790, 0xcd8500): both walk
    # response/stadiums/stadium and mark each numeric id unlocked. Ids 0-29 are the thirty MLB parks (table
    # 0x249d010); 77 is the park the saved stadium choice of run 84 named. Our choice of what is unlocked.
    return '<response><stadiums>%s</stadiums></response>' % ''.join(
        '<stadium id="%d"/>' % stadium_id for stadium_id in DD_UNLOCKED_STADIUM_IDS)


def view_cpu_teams(params):
    # The list behind the Play vs. CPU team select (stash VS_CPU; the screen code 0xea87b0 walks
    # VSCPU_VALUE.SKILL_LEVEL[difficulty].TEAM[index] and 0xea7980 uses the index as the MLB team
    # number). Names from the study reports\online\proposals\vs-cpu-setup.md (script hashes matched):
    # the screen reads VS_DIFFICULTY.NAME and, of the chosen TEAM, TEAM_ID (name and logo come from the
    # game's own team table), DIVISION, OVR_VAL / CON_VAL / PWR_VAL / PIT_VAL / DEF_VAL / SPD_VAL (the
    # bars), RECORD / TEAM_AVG / TEAM_ERA, and the reward chances COMMON ... DIAMOND (numbers; it adds
    # the percent sign). The row index must equal team_id. Counts come from the repeated children.
    levels = ['Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend']
    divisions = ['AL East', 'AL Central', 'AL West', 'NL East', 'NL Central', 'NL West']
    avg = lambda cs, *keys: int(sum(sum(c.get(k) or 0 for k in keys) / len(keys) for c in cs) / max(1, len(cs)))
    teams = []
    for i in range(len(MLB_TEAMS)):
        lineup, dh, bench, starters, relief = cpu_squad(i)
        hit, pit = lineup + dh, starters + relief
        teams.append('<team team_id="%d" division="%s" ovr_val="%d" con_val="%d" pwr_val="%d" pit_val="%d" def_val="%d" spd_val="%d" '
                     'record="0-0" team_avg=".000" team_era="0.00" common="0" bronze="0" silver="0" gold="0" diamond="0"/>'
                     % (i, divisions[i // 5], avg(hit + pit, 'ovr'), avg(hit, 'contact_left', 'contact_right'),
                        avg(hit, 'power_left', 'power_right'), avg(pit, 'ovr'), avg(hit, 'fielding_ability'), avg(hit, 'speed')))
    rows = ''.join(teams)
    return '<response><vscpu_value>%s</vscpu_value></response>' % ''.join('<skill_level name="%s">%s</skill_level>' % (level, rows)
                                                                           for level in levels)


FALLBACK_UNIFORM_CLUB = 1  # Boston's stock kit when generated uniforms are disabled.


def worn_uniform(value, side):
    """Send the saved kit when the paired renderer supports generated uniforms."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = -1
    if (value & 0xffff) < 10000 or (value >= 0 and os.environ.get('BB_SHOW_UNIFORM_READBACK') != '0'):
        return value
    return cpu_team(FALLBACK_UNIFORM_CLUB)['%s_uniform_id' % side]


def team_reply(squad, team, captains=None, *, parallels=None, equipment=None, allow_empty=False, mini=False):
    lineup, dh, bench, starters, relief = squad
    boosts = captain_boosts(captains)
    picked = captain_ids(captains)
    if not team or (not lineup and not allow_empty):
        return None
    if any('lineup_ord' in c for c in lineup + dh):       # a saved squad: its own batting order and positions
        order = sorted(lineup + dh, key=lambda c: c.get('lineup_ord', 0))
    else:
        order = sorted(lineup + dh, key=lambda c: -(c.get('contact_right', 0) + c.get('power_right', 0)))
    order_nodh = [c for c in order if c not in dh]
    players = []
    team_id = team.get('id', DD_TEAM_ID)
    walkup = (player_art().get('walkup_prefixes', {})
              if team_id >= len(MLB_TEAMS) and not team.get('mini_cpu') else {})
    use_server_boost = bool(parallels) and parallel_playing_ratings_mode() == 'server'
    item_equips = ','.join(map(str, equipment)) if equipment else None

    def add(c, **slots):
        slots.update(player_fields(c))
        if c['item_id'] in walkup:
            slots['actionshot_small'] = walkup[c['item_id']]
        slots.setdefault('pitching_role', 0)
        slots.setdefault('pitching_position', 0)
        slots.setdefault('role', {'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7))   # 0 starter, 1 reliever, 2 closer, 7 position player (seen in the game's own team records)
        # The H2H team callback reads this list on each arena_player (0xb631d1, 0xb649e3).
        if item_equips is not None:
            slots['item_equips'] = item_equips
        level = parallels.get(c['uuid'], 0) if use_server_boost else 0
        effective = boosted_card(c, boosts.get(c['item_id']))
        ratings = player_ratings(effective, parallel=level) if level else player_ratings(effective)
        if level:
            c = parallel_playing_card(effective, level)
            slots['seq_level'] = 0
        # is_active is compared with the word "true" (0x9d3fa0); "1" made the builder skip every player
        # player_stats follows stat_names (reader 0x9aebf0). The one name that matters to play is
        # ENERGY: it goes into the player's record (+0xc0); without it every pitcher starts at 0
        # ("pitcher out of energy" before the first pitch, run 81). 255 asks for the game's own
        # default by pitcher kind (tables at 0x2018c5c / 0x2018c68).
        c = {k: v for k, v in c.items() if not k.startswith('lineup_')}
        players.append('<arena_player %s/>' % card_attrs(c, parallels=None if use_server_boost else parallels,
                                                         is_active='true', player_attributes=ratings,
                                                         player_appearances=player_looks(c), player_stats='255', **slots))
    for c in order:
        code = c.get('lineup_pos', 9 if c in dh else FIELD_NUMBER.get(c['display_position'], 0))
        slots = {'position': FIELD_NUMBER.get(c['display_position'], 0), 'rwdh_pos': code, 'rwdh_ord': order.index(c),
                 'lwdh_pos': code, 'lwdh_ord': order.index(c)}
        if c in order_nodh:
            slots.update(rwodh_pos=code, rwodh_ord=order_nodh.index(c), lwodh_pos=code, lwodh_ord=order_nodh.index(c))
        add(c, **slots)
    for c in bench:
        add(c, position=FIELD_NUMBER.get(c['display_position'], 0))
    for i, c in enumerate(starters):
        slots = {'position': 0, 'pitching_role': 1, 'pitching_position': i}
        if i == 0:       # without a DH the first starter bats ninth
            slots.update(rwodh_pos=0, rwodh_ord=8, lwodh_pos=0, lwodh_ord=8)
        add(c, **slots)
    roles = [(2, 0), (3, 0), (3, 1), (4, 0), (4, 1), (4, 2), (4, 3), (5, 0)]     # closer, 2 setup, 4 middle, 1 long
    if team_id == DD_TEAM_ID and len(relief) == 8 and not mini:
        bullpen = [relief[i] for i in _BULLPEN_ROLE_ORDER]
    else:
        bullpen = legacy_bullpen(relief)
    for c, (role, slot) in zip(bullpen, roles):
        add(c, position=0, pitching_role=role, pitching_position=slot)
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    colours = ' '.join('%s="%s"' % (k, esc(v)) for k, v in team.items() if k.endswith(('_hue', '_saturation', '_brightness'))
                       or k in ('audio_comm_location', 'audio_comm_name') or (k.startswith('uniform_') and k != 'uniform_id'))
    if team.get('br_free'):
        colours += ' br_free="1"'
    names = RATING_NAMES
    return ('<response><arena_team id="%d" name="%s" location="%s" abbreviation="%s" mini_cpu="%d" tier="" trophy_data="" is_logo_approved="true" '
            'draft_state="0" has_dh="1" wins="%d" losses="%d" rating="%d" rating_coop="0" logo_version="0" br_wins="0" br_losses="0" '
            # onramp_step is the tutorial's step again, as in starter_missions: below the five tasks Open Packs
            # goes the tutorial's way after a game, and that way is not made for choice packs.
            'capt_pit="%d" capt_pos="%d" onramp_step="5" home_uniform_team_id="%d" away_uniform_team_id="%d" %s/>'
            # arena_players is a SIBLING of arena_team (0x9d3fa0 looks both up under <response>);
            # nested inside the team it was ignored and the game's roster stayed empty.
            '<arena_players total="%d" appearance_names="%s" attribute_names="%s" stat_names="ENERGY">%s</arena_players>'
            '</response>'
            % (team_id, esc(team.get('name', 'Squad')), esc(team.get('location', '')), esc(team.get('abbreviation', '')),
               team.get('mini_cpu', 0), team.get('casual_wins', team.get('mini_wins', 0)),
               team.get('casual_losses', team.get('mini_losses', 0)),
               team.get('ranked_rating', 0),
               picked['pitcher'], picked['position'],
               # WHICH UNIFORM A TEAM WEARS: home_uniform_team_id / away_uniform_team_id (own team: logic+0x780 / +0x778,
               # the same fields arena_team.update_uniform_id sends as home_uniform_id / away_uniform_id). A value
               # whose low 16 bits are 10000 or more goes to the CUSTOM loader (0x199723a -> 0x19d56e0), which has never worked;
               # a smaller value is club number + packed row = that club's REAL uniform (0x19d41d0). -1 is custom too, which is what we
               # sent until run 85: no uniform textures were made and the players were smeared.
               worn_uniform(team.get('home_uniform_id', team_id), 'home'), worn_uniform(team.get('away_uniform_id', team_id), 'away'),
               colours, len(players), '|'.join(f['name'] for f in looks_fields()), names, ''.join(players)))


def loading_screen(params):
    global _affinity_lineup
    _affinity_lineup = None
    query = params_of(params)
    try:
        team_ids = [int(query[f'{side}_team_id']) for side in ('home', 'away')]
    except (KeyError, TypeError, ValueError):
        return None
    if team_ids.count(DD_TEAM_ID) != 1:
        return None
    club, = (team_id for team_id in team_ids if team_id != DD_TEAM_ID)
    if not 0 <= club < len(MLB_TEAMS):
        return None

    squads = {DD_TEAM_ID: current_squad(), club: showdown_cpu_squad(club)}
    state = load_state()
    report = captain_report(squads[DD_TEAM_ID], state)
    levels = owned_parallel_levels(state)
    body = loading_cards(*(squads[team_id] for team_id in team_ids),
                         captains=tuple(report if team_id == DD_TEAM_ID else None for team_id in team_ids),
                         parallels=tuple(levels if team_id == DD_TEAM_ID else None for team_id in team_ids))
    if body is not None:
        local = squads[DD_TEAM_ID]
        _affinity_lineup = (team_ids, affinity_squad_clubs(local),
                            tuple(card['item_id'] for group in local for card in group))
    return body


def loading_cards(home, away, captains=(None, None), *, parallels=(None, None)):
    rows = []
    for roster, report, levels in zip((home, away), captains, parallels):
        squad = [card for group in roster for card in group]
        # VERIFIED 0x9c7ef0: the lookup uses rows 0–25 for home and the rest for away.
        if len(squad) != 26:
            return None
        for card in squad:
            rows.append('<player %s/>' % card_attrs(
                card, parallels=levels, bat_hand=HAND.get(card.get('bat_hand'), 0),
                throw_hand=HAND.get(card.get('throw_hand'), 0),
                is_live_set=int(card.get('series') == 'Live'),
                **{'captain': 0, 'captained': 0, **captain_flags(card, report)}, set_name=card.get('set_name') or ''))

    sides = []
    for side, report in zip(('home', 'away'), captains):
        attrs, captain_slots = loading_captains(report)
        sides.append(f'<captains_{side} has_pitcher="{attrs["has_pitcher"]}" has_position="{attrs["has_position"]}">'
                     f'{captain_slots}</captains_{side}>')
    captains = ''.join(sides)
    # VERIFIED 0xb602f0: the callback stashes this response as arena_ls_stash.
    return (f'<response><tourncheck home="0" away="0"/><cards>{"".join(rows)}</cards>'
            f'{captains}</response>')


# DD Casual freezes the inputs to the existing XML writers. Only card IDs and
# bounded team fields cross the internet. Both servers render the guest payloads
# from their own catalogue and verify that the playing view matches the sender.
DD_SNAPSHOT_MAX_BYTES = 4096
_DD_ROSTER_SIZES = {'lineup': 9, 'bench': 4, 'starters': 5, 'relief': 8}
_DD_TEAM_LABELS = {'name': 40, 'location': 40, 'abbreviation': 8}
_DD_TEAM_NUMBERS = TEAM_PRESENTATION_DEFAULTS.keys()
_DD_TEAM_RECORDS = {'mini_wins', 'mini_losses', 'casual_wins', 'casual_losses', 'ranked_rating'}
_DD_UNIFORM_IDS = frozenset(('home_uniform_id', 'away_uniform_id'))
_DD_UNIFORM_PALETTES = frozenset(
    f'uniform_{part}_{side}' for side in ('home', 'away')
    for part in ('cap', 'jersey', 'sleeve', 'namenum', 'pants', 'helmet', 'sockshoes',
                 'batting_gloves', 'jacket', 'catcher_gear')
) | {'uniform_favorite_colors'}
_DD_TEAM_FIELDS = _DD_TEAM_LABELS.keys() | _DD_TEAM_NUMBERS | _DD_TEAM_RECORDS | _DD_UNIFORM_PALETTES | _DD_UNIFORM_IDS


def _dd_uniform_id_ok(value):
    if type(value) is not int and not (isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,19}", value)):
        return False
    value = int(value)
    if value == -1 or 10000 <= value <= 0xffff:
        return True  # Saved custom selection. Rendering still uses the existing fallback.
    # Low word is the stock club. The three signed-byte ordinals occupy separate 16-bit lanes.
    return (0 <= value <= 0x007f007f007f0086 and (value & 0xffff) <= 134
            and all(((value >> shift) & 0xffff) <= 127 for shift in (16, 32, 48)))


def _dd_equipment_ok(equipment):
    if (not isinstance(equipment, list) or len(equipment) != 15
            or any(type(item) is not int or not (item == -1 or 1 <= item <= 0x7fffffff)
                   for item in equipment)):
        return False
    if all(item == -1 for item in equipment):
        return True
    inv = inventory_data()
    specs = equip_registry()['equipment']
    known = {(row['item_id'], specs[row['uuid']].slot)
             for source in ('catalogue', 'records') for row in inv.get(source, {}).get('Equipment', [])
             if row['uuid'] in specs}
    return all(item == -1 or (item, slot) in known for slot, item in enumerate(equipment))


class DDPlayingSquad(NamedTuple):
    view: str
    roster: tuple
    captains: dict
    parallels: dict
    team: dict


class DDMatch(NamedTuple):
    peer_id: int
    own_view: str
    peer_view: str
    loading: str
    role: str
    own_card_ids: tuple
    teams: dict
    mode: str = 'dd_casual'
    season: int | None = None
    event_id: str | None = None
    event_run: int | None = None
    event_week: int | None = None
    br_run: int | None = None
    stadium_id: int | None = None
    friend_innings: int | None = None
    friend_peer: int | None = None


def dd_view_digest(view):
    return hashlib.sha256(ET.canonicalize(view).encode('utf-8')).hexdigest()


def saved_roster_ids(saved):
    if not isinstance(saved, dict) or saved.keys() != _DD_ROSTER_SIZES.keys():
        raise ValueError('invalid DD roster groups')
    for group, size in _DD_ROSTER_SIZES.items():
        if not isinstance(saved[group], list) or len(saved[group]) > size:
            raise ValueError('invalid DD roster group')
    lineup = saved['lineup']
    if (any(not isinstance(row, list) or len(row) != 2 or type(row[1]) is not int for row in lineup)
            or any(not 1 <= row[1] <= 9 for row in lineup)):
        raise ValueError('invalid DD field positions')
    ids = squad_ids(saved)
    if any(type(item) is not int or not 1 <= item <= 0xffffffff for item in ids):
        raise ValueError('invalid DD card IDs')
    return ids


def _dd_roster_ids(saved):
    ids = saved_roster_ids(saved)
    if any(len(saved[group]) != size for group, size in _DD_ROSTER_SIZES.items()):
        raise ValueError('incomplete DD roster')
    if {row[1] for row in saved['lineup']} != set(range(1, 10)):
        raise ValueError('invalid DD field positions')
    if len(set(ids)) != 26:
        raise ValueError('invalid DD card IDs')
    return ids


def freeze_dd_squad(*, ranked_year=None, event=None, state=None, drafted=None):
    try:
        if drafted is not None:
            saved, record = drafted
        elif event is None:
            saved = squad_state()
            state = load_state()
        else:
            saved = event_data(state, event).get('squad')
            validate_event_squad(event, saved, event_pool(state, event))
    except StateUnreadable as error:
        raise ValueError('DD progress could not be read') from error
    team = state.get('arena_team')
    if not isinstance(team, dict) or not team:
        raise ValueError('create a DD team before searching')
    if isinstance(saved, dict):
        saved = {group: saved.get(group, []) for group in _DD_ROSTER_SIZES}
    ids = _dd_roster_ids(saved)
    if ranked_year is not None:
        validate_ranked_squad(state, ids)
    if event is None and drafted is None and 'saved_squads' in state and not set(ids) <= playable_ids(state):
        raise ValueError('Replace missing squad cards before searching.')
    roster = current_squad(saved)
    captains = captain_report(roster, state) if event is None and drafted is None else {}
    levels = owned_parallel_levels(state) if drafted is None else {}
    slots = team.get('equipment_slots')
    equipment = equipped_team_item_ids(slots, equip_owned(state)) if slots else None
    if equipment and all(item == -1 for item in equipment):
        equipment = None
    # 0x9d3fa0 checks every audio and HSV attribute before setting the uniform IDs
    # and stashing ARENA_HOME_TEAM / ARENA_AWAY_TEAM for the loading screen.
    team_fields = TEAM_PRESENTATION_DEFAULTS | {key: value for key, value in team.items() if key in _DD_TEAM_FIELDS}
    if event is not None:
        data = event_data(state, event)
        record = data['runs'][str(data['active_run'])]
    elif drafted is None:
        record = (ranked_record(state, ranked_year) if ranked_year is not None
                  else state.get('h2h', {}).get('dd_casual', {}))
    team_fields.update(casual_wins=record.get('wins', 0), casual_losses=record.get('losses', 0))
    if ranked_year is not None:
        team_fields['ranked_rating'] = record.get('rating', RANKED_START_RATING)
    view = team_reply(roster, {'id': DD_TEAM_ID, **team_fields}, captains, parallels=levels, equipment=equipment)
    if view is None:
        raise ValueError('complete the DD squad before searching')
    picks = captain_ids(captains)
    card_uuids = {card['item_id']: card['uuid'] for group in roster for card in group}
    snapshot = {
        'version': 1,
        'roster': saved,
        'team': team_fields,
        'captains': [picks['position'], picks['pitcher']],
        'levels': [levels.get(card_uuids.get(item), 0) for item in ids],
        'view_sha256': dd_view_digest(view),
    }
    if equipment:
        snapshot['equipment'] = equipment
    # Apply the same validation to old/local saves as an incoming snapshot.
    return snapshot, restore_dd_squad(snapshot)


def restore_dd_squad(snapshot):
    fields = {'version', 'roster', 'team', 'captains', 'levels', 'view_sha256'}
    if (not isinstance(snapshot, dict) or not fields <= snapshot.keys() <= fields | {'equipment'}
            or type(snapshot['version']) is not int or snapshot['version'] != 1
            or len(json.dumps(snapshot).encode('utf-8')) > DD_SNAPSHOT_MAX_BYTES):
        raise ValueError('invalid DD squad snapshot')
    saved = snapshot['roster']
    ids = _dd_roster_ids(saved)
    cards = [card_by_id(item) for item in ids]
    if any(card is None for card in cards):
        raise ValueError('a DD card is missing from the local catalogue')
    levels, picks = snapshot['levels'], snapshot['captains']
    if (not isinstance(levels, list) or len(levels) != 26
            or any(type(level) is not int or not 0 <= level <= 5 for level in levels)):
        raise ValueError('invalid DD parallel levels')
    if (not isinstance(picks, list) or len(picks) != 2
            or any(type(item) is not int or not 0 <= item <= 0xffffffff for item in picks)):
        raise ValueError('invalid DD captain IDs')
    team = snapshot['team']
    if not isinstance(team, dict) or team.keys() - _DD_TEAM_FIELDS:
        raise ValueError('invalid DD team fields')
    for key, value in team.items():
        if key in _DD_TEAM_LABELS:
            valid = isinstance(value, str) and len(value) <= _DD_TEAM_LABELS[key] and (not value or value.isprintable())
        elif key in _DD_UNIFORM_IDS:
            valid = _dd_uniform_id_ok(value)
        elif key in _DD_TEAM_RECORDS:
            valid = type(value) is int and 0 <= value <= 0xffffffff
        elif key in _DD_TEAM_NUMBERS:
            valid = (type(value) is int or isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,10}', value))
            valid = valid and -(2**31) <= int(value) <= 0xffffffff
        else:
            valid = (isinstance(value, str) and len(value) <= 512
                     and re.fullmatch(r'(?:-?[0-9]{1,5},)*', value)
                     and all(-1 <= int(part) <= 255 for part in value.split(',')[:-1]))
        if not valid:
            raise ValueError('invalid DD team presentation')
    equipment = snapshot.get('equipment')
    if 'equipment' in snapshot and not _dd_equipment_ok(equipment):
        raise ValueError('invalid DD equipment or missing catalogue definition')
    roster = current_squad(saved)
    captains = {}
    for kind, item in zip(('position', 'pitcher'), picks):
        if item:
            card = card_by_id(item)
            if not is_captain_card(card) or captain_kind(card) != kind:
                raise ValueError('a DD captain is missing from the local catalogue')
            captains[kind] = (card, captain_status(card, roster))
    parallels = {card['uuid']: level for card, level in zip(cards, levels) if level}
    view = team_reply(roster, {'id': DD_TEAM_ID, **team}, captains, parallels=parallels, equipment=equipment)
    if view is None or dd_view_digest(view) != snapshot['view_sha256']:
        raise ValueError('DD playing views differ between card catalogues')
    return DDPlayingSquad(view, roster, captains, parallels, team)


def bind_dd_squads(own, peer, role, peer_id, mode='dd_casual', stadium_id=None):
    home, away = (own, peer) if role == 'host' else (peer, own)
    loading = loading_cards(home.roster, away.roster, (home.captains, away.captains),
                            parallels=(home.parallels, away.parallels))
    if loading is None:
        raise ValueError('could not build both DD loading sides')
    teams = {}
    for side, squad in (('home', home), ('away', away)):
        team = squad.team
        local = side == ('home' if role == 'host' else 'away')
        teams[side] = dict(id=DD_TEAM_ID, name=team.get('name', ''), location=team.get('location', ''),
                           owner_id=ACCOUNT_ID if local else peer_id,
                           owner_name=USER_NAME if local else '',
                           **{key: team.get(key, '0') for key in (
                               'primary_hue', 'primary_saturation', 'primary_brightness')})

    def loading_team(squad):
        # DYNAMICLOADINGSCREENS.PS4 0x2bb14/0x2bb2c binds the caption
        # under the club name to ONLINE.ARENA_{AWAY,HOME}_TEAM.USERNAME.
        team = squad.team
        label = (str(team.get('ranked_rating', RANKED_START_RATING)) if mode == RANKED_MODE
                 else f"{team.get('casual_wins', 0)}-{team.get('casual_losses', 0)}")
        view = ET.fromstring(squad.view)
        view.find('arena_team').set('username', label)
        return mini_xml(view)

    cards = tuple(card['item_id'] for group in own.roster for card in group)
    return DDMatch(peer_id, loading_team(own), loading_team(peer), loading, role, cards, teams, mode,
                   stadium_id=stadium_id)


# The ARENA reply reader (0xb730a0) reaches stadium_id (0xb738a9) only after
# reading all 14 rules. These are the Casual settings observed with its empty reply.
# Hitting and pitching map the stored Dynamic option (1) to All-Star (6) at
# 0x1f407f and 0x1f1b17. The native score reports use the effective All-Star value.
DD_CASUAL_GAME_OPTIONS = dict(
    innings=9, hitting_difficulty='All-Star', pitching_difficulty='All-Star',
    guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='On',
    balks='Off', umpire_accuracy='Personalized', umpire_close_plays='Average',
    ejections='Off', injuries='On', presentation_mode='Hybrid', extra_innings_runner='On',
)


def h2h_dd_reply(req, match):
    if match is None or req['name'] not in ('arena_team.view', 'arena_squad.get_loading_screen', 'game_option.view'):
        return None
    q = params_of(req['params'])
    if not isinstance(q, dict):
        return None
    label = {RANKED_MODE: 'DD Ranked', EVENT_MODE: 'DD Events', BR_MODE: 'Battle Royale',
             FRIEND_MODE: 'DD Friend'}.get(
        match.mode, 'DD Casual')
    squad_type = {EVENT_MODE: EVENT_SQUAD_TYPE, BR_MODE: BR_SQUAD_TYPE}.get(match.mode, 0)
    types = (0, squad_type)
    if req['name'] == 'game_option.view' and match.mode in ('dd_casual', FRIEND_MODE) and q.get('game_type') == 'ARENA':
        stadium_id = match.stadium_id
        options = DD_CASUAL_GAME_OPTIONS
        if match.mode == FRIEND_MODE:
            stadium_id = stadium_id if stadium_id in DD_UNLOCKED_STADIUM_IDS else 0
            options = dict(options, innings=match.friend_innings)
        if type(stadium_id) is int and stadium_id in DD_UNLOCKED_STADIUM_IDS:
            response = ET.Element('response')
            mini_node(response, 'game_options', **options, stadium_id=stadium_id)
            return envelope(mini_xml(response)), f'{label}: home park {stadium_id}'
    if req['name'] == 'game_option.view' and match.mode == BR_MODE and q.get('game_type') == 'ARENAGAUNT':
        return envelope(h2h_options_xml(BR_INNINGS, 'All-Star')), 'Battle Royale: 3 innings, All-Star'
    if req['name'] == 'game_option.view' and match.mode == EVENT_MODE and q.get('game_type') == 'ARENAEVENT':
        event = EVENTS[match.event_id]
        return envelope(h2h_options_xml(event.innings, event.difficulty)), f'{label}: {event.innings} innings, {event.difficulty}'
    online = q.get('is_cpu_game') is False or (match.mode == FRIEND_MODE and q.get('is_cpu_game') is None)
    if req['name'] == 'arena_team.view' and q.get('squad_type') in types and online:
        player = q.get('player_id')
        if player == ACCOUNT_ID or (match.mode == FRIEND_MODE and player == (ACCOUNT_ID & 0xffffffff)):
            return envelope(match.own_view), f'{label}: own squad'
        if player == match.peer_id or (match.mode == FRIEND_MODE and player is not None and player == match.friend_peer):
            return envelope(match.peer_view), f'{label}: peer squad'
        return envelope(status=1, message=f'Unknown {label} player.'), 'refused'
    if (req['name'] == 'arena_squad.get_loading_screen'
            and q.get('home_team_id') == q.get('away_team_id') == DD_TEAM_ID
            and q.get('home_squad_type') == q.get('away__squad_type', q.get('away_squad_type'))
            and q.get('home_squad_type') in types):
        return envelope(match.loading), f'{label}: loading squads'
    return None


# ---------------------------------------------------------------- Play vs. CPU postgame summary
SUMMARY_SIDES = ('home', 'away')
INNING_HEADER = re.compile(r'(?:\^c\d+\^)?Inning (\d+):(?:\^c\d+\^)?')
BATTING_HEADER = re.compile(r'(?:^|\^n\^)([^^\r\n]+?) batting\.\s')
HALF_TOTALS = re.compile(r'\^n\^Runs:\s*(\d+)\s+Hits:\s*(\d+)\s+Walks:\s*\d+'
                         r'\s+Errors:\s*(\d+)\s+Pitches:\s*\d+')
_summary_setup = None


# Aggregate writer 0xa6a670 and collector 0xa768e0–0xa787ec. Compact card
# offsets in the study are relative to B/P, not to the start of the record.
TEAM_STAT_WORDS = {
    'hits': 0, 'at_bats': 1, 'total_bases': 2, 'home_runs': 3, 'doubles': 4, 'triples': 5,
    'rbi': 6, 'runs': 7, 'walks': 8, 'batting_strikeouts': 12, 'stolen_bases': 13, 'errors': 17,
    'hits_allowed': 23, 'runs_allowed': 24, 'earned_runs_allowed': 25, 'walks_allowed': 26,
    'pitching_strikeouts': 27,
}
CARD_BATTING_WORDS = {
    'hits': 5, 'at_bats': 0, 'total_bases': 11, 'home_runs': 24, 'doubles': 22, 'triples': 23,
    'rbi': 9, 'runs': 8, 'walks': 36, 'batting_strikeouts': 10, 'stolen_bases': 44, 'errors': 42,
    'plate_appearances': 13,  # B+0x1a, includes walks and sacrifices.
}
CARD_PITCHING_WORDS = {
    'pitching_outs': 19, 'hits_allowed': 4, 'runs_allowed': 8, 'earned_runs_allowed': 9,
    'walks_allowed': 41, 'pitching_strikeouts': 12,
    # Compact P offsets 0x2c, 0x2f, 0x30, 0x31, 0x32, 0x33, 0x39 and 0x3d.
    'pitching_appearances': 22, 'pitching_starts': 25, 'complete_games': 26, 'shutouts': 27,
    'quality_starts': 28, 'pitching_wins': 29, 'saves': 35, 'holds': 39,
}


def stat_array(r, count):
    if r.u8() != count:
        raise ValueError('unexpected game stat array count')
    r.take(count * 4)


def stat_vector_count(r):
    count = r.u32()
    if count > 64:  # Observed player vectors have 26 rows; leave room for display notes/substitutions.
        raise ValueError('game stat vector exceeds 64 entries')
    return count


GAME_STAT_DIAGNOSTICS = ContextVar('game_stat_diagnostics', default=None)


def read_stat_box(r, side, team_id, words, diagnostics):
    # 0xa6b610: the inning display has nine slots. Full-game named totals
    # include extra innings, so reconcile those instead of summing the slots.
    r.string(check_length=True)
    display_team = r.u32()
    if display_team != team_id:
        diagnostics.append(f'{side} display team {display_team} vs report {team_id}')
    r.take(8)
    for _ in range(3):
        stat_array(r, 9)
    # The name-based batter rows independently corroborate aggregate
    # doubles, triples, HR, steals and errors (0xa7284b–0xa72956).
    batting_lanes = ((0, 1), (1, 7), (2, 0), (3, 6), (4, 8), (5, 12),
                     (7, 4), (8, 5), (9, 3), (13, 17), (16, 13))
    named_batting = [0] * len(batting_lanes)
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        values = struct.unpack('<25I', r.take(25 * 4))
        for i, (field, _) in enumerate(batting_lanes):
            named_batting[i] += values[field]
    batting = struct.unpack('<6I', r.take(24))
    for _ in range(2):
        for _ in range(stat_vector_count(r)):
            r.string(check_length=True)
    named_pitching = [0] * 5
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        r.string(check_length=True)
        values = struct.unpack('<18I', r.take(18 * 4))
        for i, value in enumerate(values[:5]):
            named_pitching[i] += value
    r.string(check_length=True)
    pitching = struct.unpack('<5I', r.take(20))
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        r.string(check_length=True)
    # Presentation can omit a card, e.g. a pitcher's fielding error in a DH game.
    fields = {index: field for field, index in TEAM_STAT_WORDS.items()}
    for label, values, indices in (
        ('display batting totals', batting, (1, 7, 0, 6, 8, 12)),
        ('display pitching totals', pitching, (23, 24, 25, 26, 27)),
        ('named batting rows', named_batting, [i for _, i in batting_lanes]),
        ('named pitching rows', named_pitching, (23, 24, 25, 26, 27)),
    ):
        for value, index in zip(values, indices):
            if value != words[index]:
                diagnostics.append(f'{side} {label} {fields[index]}={value} vs aggregate={words[index]}')


def read_card_game_stats(r, team_id, *, project=True):
    # Native 0xa6fe90 writes the two item IDs, the team, variable-length injury
    # text and compact batting/pitching blocks. Duplicate rows are ambiguous.
    cards = {}
    count = stat_vector_count(r)
    outs = 0 if count else None
    for _ in range(count):
        item, _, team, lookup = struct.unpack('<iiQi', r.take(20))
        r.take(35)
        r.string(check_length=True)
        batting_raw, pitching_raw = r.take(63), r.take(66)
        r.string(check_length=True)
        if not project:
            row_outs, = struct.unpack_from('<h', pitching_raw, 2 * CARD_PITCHING_WORDS['pitching_outs'])
            outs = outs + row_outs if outs is not None and row_outs >= 0 else None
            continue
        if item <= 0 or item != lookup or team != team_id or item in cards:
            raise ValueError('ambiguous game stat card or team')
        batting = struct.unpack('<17h29B', batting_raw)
        pitching = struct.unpack('<22h22B', pitching_raw)
        bat = {field: batting[index] for field, index in CARD_BATTING_WORDS.items()}
        pitch = {field: pitching[index] for field, index in CARD_PITCHING_WORDS.items()}
        cards[item] = {'batting': bat, 'pitching': pitch}
    if project and not cards:
        raise ValueError('empty game stat card vector')
    return cards if project else outs


def validate_pitching_bonuses(cards, side, diagnostics):
    starts = [card['pitching']['pitching_starts'] for card in cards.values()]
    unique_starter = starts.count(1) == 1 and all(start in (0, 1) for start in starts)
    for item, card in cards.items():
        line = card['pitching']
        started = line['pitching_starts']
        appeared = line['pitching_appearances'] == 1
        outs = line.get('pitching_outs')
        earned_runs = line.get('earned_runs_allowed')
        # Reconciliation can drop the outs or ER lane. Either is needed to corroborate a QS.
        qualifies = (unique_starter and started == 1 and appeared and outs is not None and outs >= 18
                     and earned_runs is not None and 0 <= earned_runs <= 3)
        if line['quality_starts'] != int(qualifies):
            diagnostics.append(f'{side} card {item} dropped quality_starts={line.pop("quality_starts")}')
        # The game tracks the entry situation. The finished box can only rule out
        # contradictory decisions and appearances that could never earn a hold.
        holds = line['holds']
        if holds and (holds != 1 or started != 0 or not appeared or not outs
                      or line['pitching_wins'] != 0 or line['saves'] != 0):
            diagnostics.append(f'{side} card {item} dropped holds={line.pop("holds")}')


def decode_game_stats(r, aggregates, ids, record, *, validate_only=False, include_outs=False):
    """Validate the optional tail independently of the accepted result header."""
    diagnostics = GAME_STAT_DIAGNOSTICS.get()
    if diagnostics is None:
        diagnostics = []
    try:
        if not 0 < r.left() <= 1 << 20:
            raise ValueError('missing or oversized stat tail')
        for _ in SUMMARY_SIDES:  # pitcher-slot blocks, 0xa6ae30
            r.take(8)
            stat_array(r, 5)
            stat_array(r, 7)
            r.take(4)
        for _ in range(3):      # pitcher decisions, 0xa6a4b0
            r.string(check_length=True)
            r.take(12)
        for side in SUMMARY_SIDES:
            read_stat_box(r, side, ids[side], aggregates[side], diagnostics)
        r.take(37)              # game metadata, 0xa6eb00
        challenge = r.u32()     # active challenge at metadata +37, 0xa6ec44–4b
        if not validate_only and record['game_type'] == 'ARENA' and record['sub_mode'] == 8:
            record['conquest_challenge_id'] = challenge
        sides = {}
        pitching_outs = {}
        for side in SUMMARY_SIDES:
            words = aggregates[side]
            cards = read_card_game_stats(r, ids[side], project=not validate_only)
            if validate_only:
                # The team aggregate tracks whole innings only. For settlement the compact rows
                # give exact outs, even when Rated supplies no usable card identifiers.
                if cards is not None and cards // 3 == words[22]:
                    pitching_outs[side] = cards
                continue
            team = {field: words[index] for field, index in TEAM_STAT_WORDS.items()}
            totals = dict(team, pitching_outs=words[22])
            for field, total in totals.items():
                lane = 'batting' if field in CARD_BATTING_WORDS else 'pitching'
                values = [card[lane][field] for card in cards.values()]
                compact = sum(values)
                comparable = compact // 3 if field == 'pitching_outs' else compact
                if comparable != total or min(values) < 0:
                    diagnostics.append(f'{side} dropped {field}: compact={compact}, aggregate={total}'
                                       + (' innings' if field == 'pitching_outs' else '')
                                       + (' (negative card value)' if min(values) < 0 else ''))
                    team.pop(field, None)
                    for card in cards.values():
                        del card[lane][field]
                else:
                    team[field] = compact
            validate_pitching_bonuses(cards, side, diagnostics)
            # Saves have no team aggregate. A finished game can have one
            # credited reliever, and settlement additionally requires a win.
            pitches = [card['pitching'] for card in cards.values()]
            if (all(line['saves'] in (0, 1) and (not line['saves'] or line['pitching_appearances'] == 1)
                    for line in pitches) and (saves := sum(line['saves'] for line in pitches)) <= 1):
                team['saves'] = saves
            sides[side] = {'team': team, 'cards': cards}
            if 'pitching_outs' in team:
                pitching_outs[side] = team['pitching_outs']
        if r.left():
            raise ValueError('unexpected bytes after game stat records')
        if include_outs:
            record['pitching_outs'] = pitching_outs
        return sides
    except (ValueError, struct.error) as error:
        diagnostics.append(f'dropped stat tail: {error}')
        return None


def decode_summary_record(data, *, include_stats=False, include_outs=False):
    # VERIFIED writer order 0xb33633-0xb339d3. Strings have the same two lengths as
    # service messages (0xa74c50); enforce both lengths on this attachment.
    r = Reader(data)
    game_type, outcome, uuid = (r.string(check_length=True) for _ in range(3))
    r.u32()
    sub_mode = r.u32()  # INFERRED from ARENA logic+0xde8 (0xa75631)
    r.u64()
    r.string(check_length=True)
    r.take(28)          # u32, 16 bytes, two u32 (0xb3371f)
    players = {}
    for side in SUMMARY_SIDES:
        if r.u8() != 3:
            raise ValueError('unexpected player ID count')
        players[side] = r.u64()
        r.take(16)
    ids = {side: r.u32() for side in SUMMARY_SIDES}
    r.take(8)           # eight flags (0xb337c2)
    scheduled = r.u32()
    r.take(8)
    totals, aggregates = {}, {}
    for side in SUMMARY_SIDES:
        stats = struct.unpack('<35I', r.take(35 * 4))
        # 0xa76f57 collects RBI at word 6, 0xa77067 collects runs at word 7.
        totals[side] = {'runs': stats[7], 'hits': stats[0]}
        aggregates[side] = stats
    if r.u8() != 26:
        raise ValueError('unexpected counter count')
    r.take(26 * 4)      # counters are unrelated to innings (0xa70bf9)
    record = dict(game_type=game_type, outcome=outcome, uuid=uuid, sub_mode=sub_mode,
                  players=players, ids=ids, scheduled=scheduled, totals=totals,
                  fielding_errors={side: stats[TEAM_STAT_WORDS['errors']]
                                   for side, stats in aggregates.items()},
                  log=r.string(check_length=True))
    if include_stats or include_outs:
        stats = decode_game_stats(r, aggregates, ids, record, validate_only=not include_stats,
                                  include_outs=include_outs)
        if include_stats:
            record['stats'] = stats
    outs = record.get('pitching_outs', {})
    if 'home' in outs and outs['home'] == outs.get('away') and totals['away']['runs'] > totals['home']['runs']:
        record['full_line_score_innings'] = full_line_score_innings(record)
    return record


def casual_score_record(data, match_id, match):
    """Accept stats only from the game-control session that owns this DD fixture."""
    if data[:16].hex() != match_id or len(data) > 1024 * 1024:
        raise ValueError('wrong Casual score session or record size')
    record = decode_summary_record(data[16:], include_stats=True, include_outs=True)
    own = 'home' if match.role == 'host' else 'away'
    other = 'away' if own == 'home' else 'home'
    peer = record['players'][other]
    submode = {RANKED_MODE: DD_RANKED_SUBMODE, EVENT_MODE: DD_EVENT_SUBMODE, BR_MODE: DD_BR_SUBMODE,
               FRIEND_MODE: DD_FRIEND_SUBMODE}.get(match.mode, DD_CASUAL_SUBMODE)
    own_ids = (ACCOUNT_ID,)
    peer_ids = (match.peer_id, match.peer_id | (0xffffffff00000000 if match.peer_id >> 31 else 0))
    if match.mode == FRIEND_MODE:
        record['uuid'] = str(UUID(record['uuid']))
        own_ids = (ACCOUNT_ID, ACCOUNT_ID & 0xffffffff)
        peer_ids = (match.peer_id, match.friend_peer)
    if ((match.mode != FRIEND_MODE and record['uuid'] != str(UUID(hex=match_id)))
            or (record['game_type'], record['sub_mode']) != ('ARENA', submode)
            or any(record['ids'][side] != DD_TEAM_ID for side in SUMMARY_SIDES)
            or record['players'][own] not in own_ids or peer not in peer_ids
            or not 1 <= record['scheduled'] <= 9
            or (match.mode == FRIEND_MODE and record['scheduled'] != match.friend_innings)
            or (match.mode == EVENT_MODE and record['scheduled'] != EVENTS[match.event_id].innings)
            or (match.mode == BR_MODE and record['scheduled'] != BR_INNINGS)
            or any(record['totals'][side]['runs'] > 999 for side in SUMMARY_SIDES)):
        raise ValueError('DD score does not match the fixture')
    return record


CASUAL_HALF_COMPLETE = re.compile(
    r'\^n\^Runs:\s*\d+\s+Hits:\s*\d+\s+Walks:\s*\d+\s+Errors:\s*\d+'
    r'\s+Pitches:\s*\d+\s+Runners Left On:\s*\d+\^n\^')


def casual_completed_innings(record):
    """Count consecutive innings with two completed half-inning lines."""
    sections = INNING_HEADER.split(record['log'].partition('^n^Game Log Legend')[0])
    complete = 0
    for label, inning in zip(sections[1::2], sections[2::2]):
        halves = BATTING_HEADER.split(inning)
        if (label != str(complete + 1) or len(halves) != 5
                or any(len(CASUAL_HALF_COMPLETE.findall(half)) != 1 for half in halves[2::2])):
            break
        complete += 1
    return complete


def full_line_score_innings(record):
    """Corroborate the full score in batting order, including two clubs with the same name."""
    sections = INNING_HEADER.split(record['log'].partition('^n^Game Log Legend')[0])
    score = {side: [0, 0] for side in SUMMARY_SIDES}
    innings = list(zip(sections[1::2], sections[2::2]))
    for inning, (label, section) in enumerate(innings, 1):
        halves = BATTING_HEADER.split(section)[2::2]
        if int(label) != inning or len(halves) != 2:
            return None
        for side, half in zip(('away', 'home'), halves):
            rows = HALF_TOTALS.findall(half)
            if len(rows) != 1:
                return None
            score[side][0] += int(rows[0][0])
            score[side][1] += int(rows[0][1])
    if all(score[side] == [record['totals'][side][field] for field in ('runs', 'hits')]
           for side in SUMMARY_SIDES):
        return len(innings)
    return None


def walkoff_half_totals(record, inning, half, scores, hits, errors):
    """Reconcile a final home half without a totals row against the completed game."""
    if (inning not in scores['away'] or record['outcome'] != 'FINISHED'
            or inning < record['scheduled']):
        raise ValueError('missing half-inning totals')
    plays, footer, _ = half.partition('^n^Game Log Legend^n^')
    if not footer or not plays.removesuffix('^n^').strip() or '^n^Runs:' in plays:
        raise ValueError('missing or malformed walk-off play-by-play')
    home = record['totals']['home']
    home_before = sum(scores['home'].values())
    away = sum(scores['away'].values())
    if (not home_before <= away < home['runs']
            or inning > record['scheduled'] and home_before != away - scores['away'][inning]):
        raise ValueError('missing totals for a half-inning without a walk-off')
    half_hits = home['hits'] - hits['home']
    field_errors = record.get('fielding_errors', {}).get('away', errors['away']) - errors['away']
    if min(half_hits, field_errors) < 0:
        raise ValueError('line score disagrees with aggregate')
    return home['runs'] - home_before, half_hits, field_errors


def decode_line_score(record, teams):
    by_name = {}
    for side, team in teams.items():
        for name in (team['name'], f'{team["location"]} {team["name"]}'):
            if by_name.setdefault(name.strip().casefold(), side) != side:
                raise ValueError('ambiguous batting names')
    scores = {side: {} for side in SUMMARY_SIDES}
    hits = dict.fromkeys(SUMMARY_SIDES, 0)
    errors = dict.fromkeys(SUMMARY_SIDES, 0)
    sections = INNING_HEADER.split(record['log'])
    innings = list(zip(sections[1::2], sections[2::2]))
    last = 0
    for label, section in innings:
        inning = int(label)
        halves = BATTING_HEADER.split(section)
        if inning != last + 1 or (last and last not in scores['home']):
            raise ValueError('missing inning log')
        for name, half in zip(halves[1::2], halves[2::2]):
            side = by_name.get(name.strip().casefold())
            totals = HALF_TOTALS.findall(half)
            if side is None or inning in scores[side] or len(totals) > 1:
                raise ValueError('unknown, repeated or incomplete half-inning')
            if totals:
                runs, half_hits, field_errors = map(int, totals[0])
            elif side == 'home' and inning == len(innings):
                runs, half_hits, field_errors = walkoff_half_totals(record, inning, half, scores, hits, errors)
            else:
                raise ValueError('missing half-inning totals')
            scores[side][inning] = runs
            hits[side] += half_hits
            # VERIFIED 0x34b41b-0x34b579: errors are charged to the fielding side.
            errors['home' if side == 'away' else 'away'] += field_errors
        if inning not in scores['away']:
            raise ValueError('missing top half')
        last = inning
    if not last:
        raise ValueError('missing inning log')
    for side in SUMMARY_SIDES:
        aggregate = record['totals'][side]
        if (sum(scores[side].values()), hits[side]) != (aggregate['runs'], aggregate['hits']):
            raise ValueError('line score disagrees with aggregate')
    if record['outcome'] == 'FINISHED':
        home_ahead = record['totals']['home']['runs'] > record['totals']['away']['runs']
        if last < record['scheduled'] or (last not in scores['home'] and not home_ahead):
            raise ValueError('finished game log ends early')
    return last, scores, errors


# VERIFIED script aliases (FRONTEND.PS4 chunks 0x3daae0, 0x1d0720). Values are GUESS defaults.
SUMMARY_DEFAULTS = {
    's_____99z7rvf5xb__': 0,   # 0xec726f5d
    's_____99z94war_a_9': 0,   # 0x8d706872
    's_____9z99alst9_z9': 0,   # 0xbe161c74
    's_____9999vvrves9d': '',  # 0xf5635e2b
    's_____9999rsfvyz1m': '',  # 0xed6f4222
    's_____99yzyvcc_rz_': 0,   # 0xc0624c46
}
SUMMARY_TEAM_DEFAULTS = {
    's_____779z018c____': '',  # 0x87067246
    's_____79991vfv_b5z': '',  # 0x86724635
    's_____79991vfw_b5z': '',  # 0x86724634
    's_____79993war_a9y': '',  # 0x84704d32
    's_____79993war_a9x': '',  # 0x84704d33
}


def summary_teams(record, mine):
    # VERIFIED 0xa78a92-0xa78ae2: the first player on each side identifies the local account.
    local, = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
    cpu = 'home' if local == 'away' else 'away'
    if record['ids'][local] not in (mine['id'], LEGACY_DD_TEAM_ID):
        raise ValueError('unknown local team')
    club = record['ids'][cpu]
    if club >= LEGACY_CPU_TEAM_BASE:  # Convert only the CPU side of an older upload (run 91).
        club -= LEGACY_CPU_TEAM_BASE
    if not 0 <= club < len(MLB_TEAMS):
        raise ValueError('unknown MLB opponent')
    opponent = _cpu_team(club, *MLB_TEAMS[club])
    return {local: mine, cpu: dict(opponent, owner_id=0, owner_name='CPU')}


def summary_local_team(state):
    team = state.get('arena_team')
    if not isinstance(team, dict):
        team = {}
    mine = dict(id=DD_TEAM_ID, name=team.get('name') or 'Squad', location=team.get('location') or '',
                owner_id=ACCOUNT_ID, owner_name=USER_NAME)
    for part in ('hue', 'saturation', 'brightness'):
        key = 'primary_' + part
        try:
            mine[key] = int(team.get(key, 0))
        except (TypeError, ValueError):
            mine[key] = 0
    return mine


def remember_summary_setup(params):
    # Run 91 loading request #109 gives both wire IDs, before the upload has a UUID.
    global _summary_setup
    _summary_setup = None
    query = params_of(params)
    try:
        ids = {side: int(query[f'{side}_team_id']) for side in SUMMARY_SIDES}
    except (KeyError, ValueError, TypeError):
        return
    _summary_setup = (ids, summary_local_team(load_state()))


def remember_summary_upload(state, record):
    global _summary_setup
    setup, _summary_setup = _summary_setup, None
    try:
        if record['game_type'] != 'ARENA' or not record['uuid']:
            return False
        if state.get('last_game_summary', {}).get('uuid') == record['uuid']:
            return False  # Reused UUID: retain the original setup and capture time.
        mine = setup[1] if setup and setup[0] == record['ids'] else summary_local_team(state)
        summary_teams(record, mine)  # Validate sides before committing metadata (game_create saves).
    except ValueError:
        return False
    state['last_game_summary'] = dict(uuid=record['uuid'], local_team=mine, created_at=int(time.time()))
    return True


def summary_response(teams, record=None, innings=0, scores=None, errors=None, created_at=0, *, casual=None):
    # VERIFIED native children and colour triplets (0xb5a440, 0xbfd560). See
    # reports/online/proposals/game-summary.md for the script operands and their aliases.
    def node(parent, tag, fields):
        return ET.SubElement(parent, tag, {k: str(v) for k, v in fields.items()})

    scores = scores or {}
    errors = errors or {}
    winner = loser = None
    if record and record['outcome'] == 'FINISHED':
        home, away = (record['totals'][side]['runs'] for side in SUMMARY_SIDES)
        if home != away:
            winner, loser = SUMMARY_SIDES if home > away else SUMMARY_SIDES[::-1]
    if casual is not None:
        winner = casual.get('winner')
        loser = 'away' if winner == 'home' else 'home' if winner == 'away' else None
    # Only paired games can supply a winner for a quit.
    won = bool(winner and teams[winner]['owner_id'] == ACCOUNT_ID)
    lost = bool(loser and teams[loser]['owner_id'] == ACCOUNT_ID)
    mode_label = 'Play vs. CPU' if casual is None else casual.get('label', 'Casual')
    attrs = dict(SUMMARY_DEFAULTS, game_type=mode_label, created_at=created_at,
                 sub_mode=record['sub_mode'] if record else 0, home_won=int(winner == 'home'),
                 is_ai_game=str(casual is None).lower(), is_winning_team=str(won).lower(),
                 winning_team=teams[winner]['name'] if winner else '', display_index=0,
                 tickets_earned=casual.get('tickets', 0) if casual is not None else 0,
                 wins=int(won), losses=int(lost), cum_wins=int(won),
                 skill_level_id=0, skill_level_name='Rookie' if record else '')  # GUESS difficulty default
    # GUESS: hold all reward thresholds above the single-match win counter on a decoded game.
    for prefix, count in (('reward', 5), ('cum_reward', 4)):
        attrs.update({f'{prefix}{i}': i + 1 if record else 0 for i in range(1, count + 1)})
    for label, side in (('home', 'home'), ('away', 'away'), ('win', winner), ('lose', loser)):
        for part in ('hue', 'saturation', 'brightness'):
            key = 'primary_' + part
            attrs[f'{label}_{key}'] = teams.get(side, {}).get(key, 0) if record else 0

    response = ET.Element('response')
    summary = node(response, 'arena_game_summary', attrs)
    game = {'innings': innings, 's_____99z9vvcviz_3': ''}  # 0xf96a6a7c, GUESS blank result detail
    inning_columns = range(1, max(9, innings) + 1)
    game.update({f'inning_{i}': i for i in inning_columns})
    for side in SUMMARY_SIDES:
        team = teams[side]
        totals = record['totals'][side] if record else {}
        game.update({f'{side}_name': team['name'], f'{side}_full_id': team['owner_name'],
                     f'{side}_player_id': record['players'][side] if record else 0,
                     f'{side}_runs': totals.get('runs', 0), f'{side}_hits': totals.get('hits', 0),
                     f'{side}_errors': errors.get(side, 0)})
        for i in inning_columns:
            game[f'{side}_runs_{i}'] = scores.get(side, {}).get(i, '-' if record else 0)
    node(summary, 'game', game)
    for side in SUMMARY_SIDES:
        team = teams[side]
        fields = dict(SUMMARY_TEAM_DEFAULTS, **{k: team[k] for k in ('id', 'name', 'location', 'owner_id', 'owner_name')})
        for suffix in ('', '2', '3'):
            for part in ('init', 'change', 'end'):
                fields[f'rating_{part}{suffix}'] = 0  # GUESS: no local rating change.
        node(summary, f'{side}_team', fields)
    return ET.tostring(response, encoding='unicode')


def arena_game_summary(params):
    state = load_state()
    mine = summary_local_team(state)
    # GUESS fallback presentation when the attachment cannot establish sides.
    teams = {'away': mine, 'home': dict(id=0, name='CPU', location='', owner_id=0, owner_name='CPU')}
    query = params_of(params)
    if not isinstance(query, dict) or not query.get('uuid'):
        return summary_response(teams)
    if casual := casual_game_summary(query['uuid'], state):
        return casual
    try:
        with open(os.path.join(WORK, 'last-game_data.bin'), 'rb') as f:
            record = decode_summary_record(f.read())
            created_at = int(os.fstat(f.fileno()).st_mtime)  # GUESS: capture time as Unix seconds
        if record['game_type'] != 'ARENA' or record['uuid'] != query['uuid']:
            raise ValueError('no matching ARENA attachment')
        saved = state.get('last_game_summary', {})
        if saved.get('uuid') == record['uuid']:
            mine = saved['local_team']
            created_at = saved['created_at']
        teams = summary_teams(record, mine)
        innings, scores, errors = decode_line_score(record, teams)
    except (OSError, ValueError):
        return summary_response(teams)
    return summary_response(teams, record, innings, scores, errors, created_at)


def casual_game_summary(game_uuid, state, *, control=None):
    if not isinstance(game_uuid, str) or len(game_uuid) != 36:
        return None
    match_id = game_uuid.replace('-', '')
    h2h = state.get('h2h', {})
    keys = ('latest_casual_box', 'latest_ranked_box', 'latest_event_box', 'latest_br_box', 'latest_friend_box')
    box = next((h2h[key] for key in reversed(keys) if h2h.get(key, {}).get('uuid') == game_uuid), None)
    if box is not None:
        record, teams = box['record'], box['teams']
        match_id = box.get('match_id', match_id)
    elif control is not None:
        match = control.matches.get(match_id)
        if match is None:
            for candidate, fixture in control.matches.items():
                if (getattr(fixture['casual'], 'mode', None) == FRIEND_MODE
                        and (fixture.get('score') or {}).get('uuid') == game_uuid):
                    match_id, match = candidate, fixture
                    break
        if match is None:
            return None
        record, casual = match.get('score'), match.get('casual')
        if not casual or not record or record['uuid'] != game_uuid:
            return None
        teams = casual.teams
    else:
        return None
    try:
        innings, scores, errors = decode_line_score(record, teams)
    except ValueError:
        innings, scores, errors = 0, {}, {}
    matches = h2h.get('matches', {})
    receipt = matches.get(match_id, {})
    winner = receipt.get('settlement', {}).get('winner')
    # The guest can ask before agreement. A receipt, including a dispute or no contest,
    # always supersedes the live preview. No rewards or history come from this fallback.
    if box is None and match_id not in matches and record['sub_mode'] == DD_FRIEND_SUBMODE:
        winner = control.friend_summary_winner(match_id)
    return summary_response(teams, record, innings, scores, errors, receipt.get('at', 0),
                            casual={'winner': winner if winner in SUMMARY_SIDES else None,
                                    'label': {DD_RANKED_SUBMODE: '1v1 Ranked', DD_EVENT_SUBMODE: 'Events',
                                              DD_FRIEND_SUBMODE: 'DD Friend',
                                              DD_BR_SUBMODE: 'Battle Royale'}.get(
                                        record['sub_mode'], 'Casual'),
                                    'tickets': receipt.get('gameplay_tickets', 0) + receipt.get('mission_xp', 0)})


# ---------------------------------------------------------------- Mini Seasons Classic
# Wire contract and offsets: reports/online/proposals/mini-seasons.md.
MINI_PREFIX = 'arena_mini_season.'
MINI_CLUBS = (3, 7, 11, 15, 19, 23, 27)  # Local roster sources in league-slot order.
MINI_THEMES = (
    ('Cairo', 'Cats', 'CAI'), ('Lichtenstein', 'Whales', 'LIW'), ('Lima', 'Lemurs', 'LIM'),
    ('London', 'Lords', 'LON'), ('New Orleans', 'Pinheads', 'NOP'), ('Seoul', 'Singers', 'SS'),
    ('Tokyo', 'Kaiju', 'TOK'),
)
MINI_OWNERS = (ACCOUNT_ID, *range(21001, 21008))
MINI_TYPES = frozenset(str(value) for value in range(6, 14))
MINI_STATS = (
    'b_h b_hr b_bb b_hbp b_sf b_double b_triple b_ab b_avg b_ops b_rbi b_runs b_sb '
    'b_risp_h b_risp_rbi b_risp_ab b_risp_avg b_fielding_pct b_putout b_iso b_games '
    'p_k p_sv p_er p_ip p_era p_whip p_avg_vs_lhb p_avg_vs_rhb p_k_per_9 p_wins p_losses '
    'p_bb p_games p_blown_sv p_hr p_so p_hit_batter'
).split()  # VERIFIED consumers 0xb67282–0xb68062.
MINI_STAT_REPORT = (
    'id,b_h,b_hr,b_bb,b_hbp,b_sf,b_double,b_triple,b_ab,b_avg,b_ops,b_rbi,b_runs,b_sb,b_risp_h,b_risp_rbi,'
    'b_risp_ab,b_fielding_pct,b_putout,b_iso,b_games,b_risp_avg,p_k,p_sv,p_er,p_ip,p_era,p_whip,p_avg_vs_lhb,'
    'p_avg_vs_rhb,p_k_per_9,p_bb_per_9,p_hr_per_9,p_wins,p_losses,p_bb,p_games,p_blown_sv,p_hr,p_so,'
    'p_hit_batter,b_lhp_ab,b_rhp_ab,b_lhp_h,b_rhp_h,b_assist,b_error,energy,pos,role,used'
)  # Run 96 request #69 has pipe-delimited rows and comma-delimited columns.
MINI_STAT_COUNTS = tuple(
    name for name in MINI_STAT_REPORT.split(',')
    if name not in ('id', 'b_avg', 'b_ops', 'b_fielding_pct', 'b_iso', 'b_risp_avg', 'p_era', 'p_whip',
                    'p_avg_vs_lhb', 'p_avg_vs_rhb', 'p_k_per_9', 'p_bb_per_9', 'p_hr_per_9', 'energy', 'pos', 'role', 'used')
)
MINI_MISSIONS = (
    ('wins', 1, 'First Win', 'Win one game in this Mini Season.', 250, 100),
    ('wins', 10, 'Ten Wins', 'Win ten games in this Mini Season.', 1000, 400),
    ('games', 28, 'Complete Classic', 'Finish all 28 regular-season games.', 1500, 500),
    ('qualified', 1, 'Playoff Bound', 'Finish in the top four.', 1000, 400),
)  # Local award amounts. No cards.


class MiniSeasonRefusal(ValueError):
    pass


def mini_node(parent, tag, /, **attrs):
    return ET.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})


def mini_xml(response):
    return ET.tostring(response, encoding='unicode')


def escape_mini_attr(value):
    return str(value).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')


def mini_ack(run, **fields):
    response = ET.Element('response')
    mini_node(response, 'mini_season', run_id=run['id'], **fields)
    return mini_xml(response)


def mini_days():
    ring = list(range(8))
    rounds = []
    for _ in range(7):
        rounds.append([(ring[i], ring[7 - i]) for i in range(4)])
        ring[1:] = ring[-1:] + ring[1:-1]
    return [[pair if (cycle + day) % 2 == 0 else pair[::-1] for pair in fixtures]
            for cycle in range(4) for day, fixtures in enumerate(rounds)]


def mini_run(state, query, *, allow_create=False):
    run = state.get('mini_season')
    # INFERRED: the client can continue sending 0 for logic+0xf54. Scope that alias to this local run.
    ids = [int(query[key]) for key in ('run_id', 'mini_run_id') if key in query]
    if run is None and allow_create and not any(ids):
        from copy import deepcopy
        unlocked = unlock_all_cards_enabled()
        real_squad = state.get('squad') or (default_squad(cards(state)) if unlocked else default_squad())
        run = {'version': 1, 'id': 1, 'clubs': list(MINI_CLUBS), 'days': mini_days(),
               'squad': deepcopy(real_squad),
               'results': [], 'uploads': {}, 'pending': None, 'seconds': 0}
        if unlocked and state.get('unlocked_squad'):
            run['unlocked_squad'] = deepcopy(state['unlocked_squad'])
        state['mini_season'] = run
        return run, True
    if run is None:
        raise MiniSeasonRefusal('Start Mini Seasons Classic before requesting a run.')
    if not isinstance(run, dict) or run.get('version') != 1:
        raise MiniSeasonRefusal('This local Mini Seasons save uses an unsupported format.')
    if any(run_id not in (0, run['id']) for run_id in ids):
        raise MiniSeasonRefusal('Unknown Mini Seasons run.')
    return run, False


def mini_roster(run, slot):
    squad = current_squad(active_saved_squad(run)) if slot == 0 else cpu_squad(run['clubs'][slot - 1])
    lineup, dh, bench, starters, relief = squad
    batters, pitchers = lineup + dh + bench, starters + relief
    if (tuple(map(len, squad)) != (8, 1, 4, 5, 8)
            or len({card['roster_player_id'] for card in batters + pitchers}) != 26
            or not all(card.get('is_hitter') for card in batters)
            or any(card.get('is_hitter') for card in pitchers)):
        raise MiniSeasonRefusal('Mini Seasons requires a complete 26-player squad for each side.')
    return squad


def mini_team(state, run, slot):
    if slot == 0:
        team = dict(_cpu_team(0, 'DD', '', 'Squad'), **state.get('arena_team', {}))
        team.update(id=DD_TEAM_ID, mini_cpu=0)
        return team
    city, name, short = MINI_THEMES[slot - 1]
    return dict(cpu_team(run['clubs'][slot - 1]), name=name, location=city, abbreviation=short, mini_cpu=1)


def mini_fixture(run):
    day = len(run['results'])
    if day >= len(run['days']):
        raise MiniSeasonRefusal('This regular season is complete. Local playoffs are unavailable.')
    return day, dict(zip(SUMMARY_SIDES, run['days'][day][0]))


def mini_standings(run, through=None):
    records = [[0, 0] for _ in MINI_OWNERS]
    versus = [[[0, 0] for _ in MINI_OWNERS] for _ in MINI_OWNERS]
    streaks = [0] * 8
    if run:
        peers = run.get('cpu_results', [])
        for day, result in enumerate(run['results'][:through]):
            home_wins = [result['home_won']]
            if day < len(peers):
                home_wins.extend(home > away for home, away in peers[day])
            for (home, away), home_won in zip(run['days'][day], home_wins):
                winner, loser = (home, away) if home_won else (away, home)
                records[winner][0] += 1
                records[loser][1] += 1
                versus[winner][loser][0] += 1
                versus[loser][winner][1] += 1
                streaks[winner] = max(0, streaks[winner]) + 1
                streaks[loser] = min(0, streaks[loser]) - 1
    pct = [wins / max(1, wins + losses) for wins, losses in records]
    order = sorted(range(8), key=lambda slot: (-pct[slot], -records[slot][0], records[slot][1], slot))
    return records, versus, streaks, pct, order


def mini_goals(run, wins):
    run = run or {}
    values = {'wins': wins, 'games': len(run.get('results', ())),
              'qualified': int(0 in run.get('postseason', {}).get('seeds', ()))}
    return [dict(id=index, name=name, description=description, current_progress=min(target, values[metric]),
                 max_progress=target, is_complete=int(values[metric] >= target), xp_amount=xp, stubs_amount=stubs)
            for index, (metric, target, name, description, xp, stubs) in enumerate(MINI_MISSIONS, 1)]


def mini_missions(parent, run, wins):
    goals = mini_goals(run, wins)
    missions = mini_node(parent, 'missions', num_complete=sum(goal['is_complete'] for goal in goals),
                         total_xp=sum(goal['xp_amount'] for goal in goals), total_items=0,
                         earned_xp=sum(goal['xp_amount'] for goal in goals if goal['is_complete']),  # 0x3114c8
                         ms__aadabexac__p=len(goals))  # script hash 0x8d281c2f
    for goal in goals:
        mission = mini_node(missions, 'mission', ms__aaaaasafi_78=0, **goal)
        mini_node(mission, 'item', id=0, type_id=0, name='', short_description='', texture_name='')


def mini_challenges(state):
    run = state.get('mini_season')
    if run is not None:
        run, _ = mini_run(state, {})
    records, _, _, _, order = mini_standings(run)
    wins, losses = records[0]
    response = ET.Element('response')
    description = 'Play a season with your Diamond Dynasty squad.'
    if run and run.get('postseason'):
        champion = mini_team(state, run, run['postseason']['champion'])['name']
        description = f'Season complete. Finished #{order.index(0) + 1}. Champion: {champion}.'
    row = mini_node(response, 'challenge', mission_id=1, run_id=run['id'] if run else 0,
                    start=int(run is not None), classic=1, cur_game=wins + losses, wins=wins, losses=losses,
                    rank=order.index(0) + 1, seconds_played=run['seconds'] if run else 0,
                    name='Classic', description=description,
                    texture='MINISEASONS_CLASSIC', time_left='', time_colour=0)
    mini_missions(row, run, wins)
    return mini_xml(response)


def mini_overall(squad):
    everyone = [card for group in squad for card in group]
    return sum(card['ovr'] for card in everyone) // max(1, len(everyone))


def mini_sim_game(run, home, away, key):
    rng = random.Random(f"{run['id']}:{key}:{home}:{away}")
    difference = run['strengths'][home] - run['strengths'][away]
    home_rate = max(.08, min(.65, .29 + difference * .006))
    away_rate = max(.08, min(.65, .27 - difference * .006))
    hs = sum(rng.random() < home_rate for _ in range(10))
    aws = sum(rng.random() < away_rate for _ in range(10))
    if hs == aws:
        home_won = rng.random() < max(.1, min(.9, .52 + difference * .015))
        hs += int(home_won)
        aws += int(not home_won)
    return [hs, aws]


def mini_sim_series(run, seed_a, seed_b, name):
    # Local best-of-five fallback. The interactive state-3/4 series contract is unverified.
    wins = dict.fromkeys((seed_a, seed_b), 0)
    games = []
    for game in range(5):
        home, away = (seed_a, seed_b) if game in (0, 1, 4) else (seed_b, seed_a)
        hs, aws = mini_sim_game(run, home, away, f'{name}:{game}')
        winner = home if hs > aws else away
        wins[winner] += 1
        games.append({'home': home, 'away': away, 'home_runs': hs, 'away_runs': aws})
        if wins[winner] == 3:
            return {'name': name, 'teams': [seed_a, seed_b], 'games': games, 'winner': winner}


def mini_advance_league(state, run, rosters=None):
    """Backfill saved stage-2 runs and commit peer results and goal grants with each player result."""
    changed = False
    if 'strengths' not in run:
        if rosters is None:
            rosters = [mini_roster(run, slot) for slot in range(8)]
        run['strengths'] = [mini_overall(squad) for squad in rosters]
        changed = True
    peers = run.setdefault('cpu_results', [])
    for day in range(len(peers), len(run['results'])):
        peers.append([mini_sim_game(run, home, away, f'regular:{day}:{slot}')
                      for slot, (home, away) in enumerate(run['days'][day][1:], 1)])
        changed = True
    records, _, _, _, order = mini_standings(run)
    if len(run['results']) == len(run['days']) and 'postseason' not in run:
        first = mini_sim_series(run, order[0], order[3], 'semifinal-1')
        second = mini_sim_series(run, order[1], order[2], 'semifinal-2')
        final = mini_sim_series(run, first['winner'], second['winner'], 'final')
        run['postseason'] = {'seeds': order[:4], 'series': [first, second, final], 'champion': final['winner']}
        changed = True
    claims = run.setdefault('mission_claims', [])
    for goal in mini_goals(run, records[0][0]):
        if goal['is_complete'] and goal['id'] not in claims:
            profile = state.setdefault('profile', {})
            old_xp = profile.get('xp', 0)
            profile['xp'] = min(0xffffffff, old_xp + goal['xp_amount'])
            profile['pending_xp'] = profile.get('pending_xp', 0) + profile['xp'] - old_xp
            profile['stubs'] = profile.get('stubs', 0) + goal['stubs_amount']
            claims.append(goal['id'])
            changed = True
    return changed


def mini_restart(state, old):
    from copy import deepcopy
    state.setdefault('mini_season_archive', {})[str(old['id'])] = old
    run = {'version': 1, 'id': old['id'] + 1, 'clubs': list(old['clubs']), 'days': mini_days(),
           'squad': deepcopy(old['squad']), 'results': [], 'uploads': {}, 'pending': None, 'seconds': 0}
    if 'unlocked_squad' in old:
        run['unlocked_squad'] = deepcopy(old['unlocked_squad'])
    state['mini_season'] = run
    return run


def mini_preview(parent, team, squad):
    lineup, dh, _, starters, relief = squad
    batters = sorted(lineup + dh, key=lambda card: card.get('lineup_ord', 0))
    stats = squad_ratings(batters, starters + relief)
    row = mini_node(parent, 'squad', name=team['name'], overall=mini_overall(squad), pitching=stats['pit'],
                    contact=stats['con'], power=stats['pwr'], speed=stats['spd'], defense=stats['def_'],
                    ms__aaaaadxaxz_7=0)  # script hash 0x950c1968
    for name, cards_in_group in (('lineup', batters), ('rotation', starters)):
        group = mini_node(row, name)
        for card in cards_in_group:
            group.append(ET.fromstring('<item %s/>' % card_attrs(
                card, bat_hand=HAND.get(card.get('bat_hand'), 0), type_id=0)))


def mini_empty_stats(parent):
    return mini_node(parent, 'stats', avg_show=0, era_show=0, ops_show=0, hr_show=0, k_show=0,
                     sv_show=0, mvp_show=0, ms__aaataap9mo3_=0)  # script hash 0x801c7d4d


def mini_stat_fields(counts):
    count = Counter(counts)
    result = {key: count[key] for key in MINI_STATS}
    hits, ab, bb, hbp, sf = (count[key] for key in ('b_h', 'b_ab', 'b_bb', 'b_hbp', 'b_sf'))
    extra = count['b_double'] + 2 * count['b_triple'] + 3 * count['b_hr']
    chances = count['b_putout'] + count['b_assist']
    result.update(
        b_avg=hits / max(1, ab), b_iso=extra / max(1, ab),
        b_ops=(hits + bb + hbp) / max(1, ab + bb + hbp + sf) + (hits + extra) / max(1, ab),
        b_risp_avg=count['b_risp_h'] / max(1, count['b_risp_ab']),
        b_fielding_pct=chances / max(1, chances + count['b_error']),
        # Run 96 reports 9 outs for a complete three-inning pitcher.
        p_era=27 * count['p_er'] / max(1, count['p_ip']),
        p_k_per_9=27 * count['p_k'] / max(1, count['p_ip']),
    )
    return result


def mini_leaders(parent, run):
    stats = mini_empty_stats(parent)
    totals = run.get('player_totals', {})
    if not totals:
        return
    catalogue = {card['item_id']: card for card in all_cards()}
    players = [(int(slot), catalogue[int(item)], counts, mini_stat_fields(counts))
               for slot, rows in totals.items() for item, counts in rows.items() if int(item) in catalogue]
    categories = (
        ('avg', 'b_avg', 'b_ab', False), ('era', 'p_era', 'p_ip', True), ('ops', 'b_ops', 'b_ab', False),
        ('hr', 'b_hr', 'b_hr', False), ('k', 'p_k', 'p_k', False), ('sv', 'p_sv', 'p_sv', False),
    )
    for name, metric, qualifier, ascending in categories:
        qualified = [player for player in players if player[2].get(qualifier, 0) > 0]
        qualified.sort(key=lambda p: (p[3][metric] if ascending else -p[3][metric], p[0], p[1]['item_id']))
        leaders = qualified[:5]
        stats.set(f'{name}_show', str(len(leaders)))
        for slot, card, _, fields in leaders:
            value = fields[metric]
            attrs = card_attrs(card, team_idx=slot, type_id=0, value=f'{value:.3f}' if isinstance(value, float) else value)
            stats.append(ET.fromstring(f'<{name}_leader {attrs}/>'))


def mini_enter(state, query):
    if int(query.get('goal_id', 0)) not in (0, 1):
        raise MiniSeasonRefusal('Only Mini Seasons Classic is available.')
    run, created = mini_run(state, query, allow_create=True)
    start_new = int(query.get('start_new', 0))
    if start_new not in (0, 1, 2):
        raise MiniSeasonRefusal('Invalid Mini Seasons start selection.')
    # 0x9e09eb writes start_new=2 on Yes from the native season-complete dialog.
    complete = len(run['results']) == len(run['days'])
    if complete and start_new:
        mini_advance_league(state, run)
        run = mini_restart(state, run)
        created, complete = True, False
    day = len(run['results'])
    rosters = [mini_roster(run, slot) for slot in range(8)]
    advanced = mini_advance_league(state, run, rosters)
    teams = [mini_team(state, run, slot) for slot in range(8)]
    records, versus, streaks, pct, order = mini_standings(run)
    response = ET.Element('response')
    # 0x9cd8c0 remaps state 5 to 7, the completion branch in dd_MiniSeasonMain.
    mini = mini_node(response, 'mini_season', run_id=run['id'], state=5 if complete else 0,
                     is_new=int(created), cur_game=day,
                     name='Classic', time_played=run['seconds'], cpu_sim_day=-1, cpu_sim_game=-1,
                     pitcher_energy='', results=','.join(str(int(row['user_won'])) for row in run['results']))
    next_slots = {side: other for home, away in ([] if complete else run['days'][day])
                  for side, other in ((home, away), (away, home))}
    leader_wins, leader_losses = records[order[0]]
    for slot in order:
        wins, losses = records[slot]
        streak = streaks[slot]
        row = mini_node(mini, 'team', index=slot, name=teams[slot]['name'], abbrev=teams[slot]['abbreviation'],
                        overall=mini_overall(rosters[slot]), wins=wins, losses=losses, win_percent=f'{pct[slot]:.3f}',
                        games_back=f'{((leader_wins - wins) + (losses - leader_losses)) / 2:g}',
                        streak=(f'W{streak}' if streak > 0 else f'L{-streak}') if streak else '-',
                        next_opp='-' if complete else teams[next_slots[slot]]['abbreviation'], known=1,
                        eliminated=int(complete and slot not in run['postseason']['seeds']),
                        ms_rxm8cf=MINI_OWNERS[slot], ms_aerqklm=0)  # native account and park hashes
        for other, (head_wins, head_losses) in enumerate(versus[slot], 1):
            row.set(f'team{other}Record', f'{head_wins}-{head_losses}')
    schedule = mini_node(mini, 'schedule')
    for fixtures in run['days']:
        schedule_day = mini_node(schedule, 'day')
        for home, away in fixtures:
            mini_node(schedule_day, 'game', home_team=home, away_team=away)
    mini_leaders(mini, run)
    mini_missions(response, run, records[0][0])
    previews = mini_node(response, 'squads')
    for team, squad in zip(teams, rosters):
        mini_preview(previews, team, squad)
    reply = mini_xml(response)
    if created or advanced:
        save_state(state)
    return reply


def mini_team_slot(query):
    if 'mini_cpu_idx' in query:
        index = int(query['mini_cpu_idx'])
        if not 1 <= index <= 7:
            raise MiniSeasonRefusal('Unknown Mini Seasons opponent.')
        return index
    if 'player_id' in query:
        owner = int(query['player_id'])
        if owner not in MINI_OWNERS:
            raise MiniSeasonRefusal('Unknown Mini Seasons team owner.')
        return MINI_OWNERS.index(owner)
    slot = int(query.get('squad_type', 6)) - 6
    if not 0 <= slot <= 7:
        raise MiniSeasonRefusal('Unknown Mini Seasons squad type.')
    return slot


def mini_team_reply(state, run, slot):
    records, _, _, _, _ = mini_standings(run)
    team = mini_team(state, run, slot)
    team['mini_wins'], team['mini_losses'] = records[slot]
    return team_reply(mini_roster(run, slot), team, parallels=owned_parallel_levels(state) if slot == 0 else None,
                      mini=True)


def mini_side_slots(query, type_suffix, id_suffix=None):
    slots = {}
    for side in SUMMARY_SIDES:
        side_type = query.get(f'{side}_{type_suffix}')
        if side_type is None:
            raise MiniSeasonRefusal('The Mini Seasons request must name both squads.')
        slot = mini_team_slot({'squad_type': side_type})
        if id_suffix is not None and int(query.get(f'{side}_{id_suffix}', -1)) != MINI_OWNERS[slot]:
            raise MiniSeasonRefusal('Mini Seasons sides do not match the requested squads.')
        slots[side] = slot
    if slots['home'] == slots['away']:
        raise MiniSeasonRefusal('Choose two distinct Mini Seasons squads.')
    return slots


def mini_cpu_teams(state, run, query):
    # 0x9d00b0 reads repeated arena_team and a nested arena_players per side.
    slots = mini_side_slots(query, 'squad_type', 'team')
    response = ET.Element('response')
    for side, label in enumerate(SUMMARY_SIDES):
        team = ET.fromstring(mini_team_reply(state, run, slots[label]))
        row = team.find('arena_team')
        row.set('home_away', str(side))  # INFERRED convention from builder order at 0x9d0235.
        row.append(team.find('arena_players'))
        response.append(row)
    return mini_xml(response)


def mini_stats_reply(run, query):
    slots = mini_side_slots(query, 'squad')
    response = ET.Element('response')
    for side in SUMMARY_SIDES:
        group = mini_node(response, f'{side}_stats')
        for cards_in_group in mini_roster(run, slots[side]):
            for card in cards_in_group:
                card_id = card['item_id']
                totals = run.get('player_totals', {}).get(str(slots[side]), {})
                # Report #69 uses catalogue item IDs. The receiver compares player ID at +0xb4.
                mini_node(group, 'player', id=card_id, energy=255,
                          **mini_stat_fields(totals.get(str(card_id), {})))
    return mini_xml(response)


def mini_awards(run):
    response = ET.Element('response')
    awards = mini_node(response, 'awards')
    mini_leaders(awards, run)
    for group in ('mvp', 'cy', 'hank', 'roty', 'wacky', 'allstar'):
        mini_node(awards, group)
    return mini_xml(response)


def mini_start_game(state, run):
    day, slots = mini_fixture(run)
    unlocked = unlock_all_cards_enabled()
    if run['pending'] is None or run['pending'].get('unlock_all_cards', False) != unlocked:
        teams, card_ids = {}, {}
        for side, slot in slots.items():
            card_ids[side] = [card['item_id'] for group in mini_roster(run, slot) for card in group]
            if slot:
                teams[side] = dict(mini_team(state, run, slot), owner_id=MINI_OWNERS[slot], owner_name='CPU')
            else:
                teams[side] = summary_local_team(state)
        run['pending'] = {'day': day, 'teams': teams, 'card_ids': card_ids, 'started_at': int(time.time())}
        if unlocked:
            run['pending']['unlock_all_cards'] = True
        save_state(state)
    return mini_ack(run, cur_game=day)


def mini_loading(state, run, query):
    # VERIFIED 0xb604be: both wire side IDs can be the local account. The fixture owns side placement.
    _, slots = mini_fixture(run)
    wire = tuple(int(query.get(f'{side}_team_id', -1)) for side in SUMMARY_SIDES)
    owners = tuple(MINI_OWNERS[slots[side]] for side in SUMMARY_SIDES)
    teams = tuple(mini_team(state, run, slots[side])['id'] for side in SUMMARY_SIDES)
    if wire not in ((ACCOUNT_ID, ACCOUNT_ID), owners, teams):
        raise MiniSeasonRefusal('The loading request does not match the scheduled Mini Seasons sides.')
    levels = owned_parallel_levels(state)
    return loading_cards(*(mini_roster(run, slots[side]) for side in SUMMARY_SIDES),
                         parallels=tuple(levels if slots[side] == 0 else None for side in SUMMARY_SIDES))


def mini_game_mode(data):
    if data is not None:
        reader = Reader(data)
        if reader.string(check_length=True) == 'ARENA':
            reader.string(check_length=True)  # outcome
            reader.string(check_length=True)  # UUID
            reader.u32()
            return reader.u32()
    return None


def mini_saved_upload(state, key, digest=None):
    runs = (state.get('mini_season'), *reversed(tuple(state.get('mini_season_archive', {}).values())))
    for run in runs:
        if not isinstance(run, dict):
            continue
        uploads = run.get('uploads', {})
        saved = uploads.get(key) if digest is None else next(
            (game for game in uploads.values() if game.get('digest') == digest), None)
        if saved is not None:
            return run, saved
    return None, None


def mini_finish(state, run, data):
    record = decode_summary_record(data, include_stats=True)
    key = record['uuid']
    if not key or len(key) > 128:
        raise MiniSeasonRefusal('The Mini Seasons upload needs a valid game ID.')
    digest = hashlib.sha256(data).hexdigest()
    # The game reuses ONE id for every game (the same uuid in runs 91, 92 and 96), so the id alone cannot tell a
    # repeated upload from the next game: the report's own bytes do. A report already recorded is acknowledged
    # again; a different report under the same id is the next game, and the earlier one is kept under id#n.
    prior_run, prior = mini_saved_upload(state, key, digest)
    if prior is not None:
        return mini_ack(prior_run, cur_game=prior['cur_game'])
    if key in run['uploads']:
        run['uploads']['%s#%d' % (key, len(run['uploads']))] = run['uploads'].pop(key)
    pending = run['pending']
    day, _ = mini_fixture(run)
    if pending is None or pending['day'] != day:
        raise MiniSeasonRefusal('No matching Mini Seasons game has been started.')
    teams = pending['teams']
    local = next(side for side in SUMMARY_SIDES if teams[side]['owner_id'] == ACCOUNT_ID)
    if (record['scheduled'] != 3
            or record['ids'] != {side: team['id'] for side, team in teams.items()}
            or [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID] != [local]):
        raise MiniSeasonRefusal('The upload does not match the scheduled three-inning Mini Seasons game.')
    home, away = (record['totals'][side]['runs'] for side in SUMMARY_SIDES)
    finished = record['outcome'] == 'FINISHED'
    if finished and home == away:
        raise MiniSeasonRefusal('A finished Mini Seasons game needs a winner.')
    if record['outcome'] not in ('FINISHED', 'QUIT', 'QUIT_ON'):
        raise MiniSeasonRefusal('Unsupported Mini Seasons game outcome.')
    try:
        innings, scores, errors = decode_line_score(record, teams)
    except ValueError:
        # INFERRED: the validated aggregate survives even when the optional inning log is incomplete.
        innings, scores, errors = (record['scheduled'] if finished else 0), {}, {}
    record.pop('log')
    now = int(time.time())
    # GUESS: a quit leaves the fixture replayable. Only a finished upload advances the season.
    rewards = begin_game_rewards(digest if finished else None)
    if finished:
        won = (home > away) == (local == 'home')
        run['results'].append({'uuid': key, 'home_won': home > away, 'user_won': won})
        run['seconds'] += max(0, now - pending['started_at'])
        profile = state.setdefault('profile', {})
        profile['games'] = profile.get('games', 0) + 1
        profile['stubs'] = profile.get('stubs', 0) + STUBS_PER_GAME
        cards = pending.get('card_ids', {}).get(local, ())
        match_ids = cards or squad_ids(active_saved_squad(run))
        awards, pxp_credits = settle_parallel_pxp(state, record, won, digest, card_ids=match_ids)
        if active_title_content().team_affinity:
            seasonal_affinity_record_game(state, digest, record, awards, card_ids=match_ids, rewards=rewards)
        else:
            clubs = (affinity_card_clubs(card_by_id(item_id) for item_id in cards[:9] + cards[13:18])
                     if len(cards) == 26 else affinity_squad_clubs(current_squad(active_saved_squad(run))))
            affinity_record_game(state, digest, clubs, won, rewards=rewards)
        credits = mission_game_credits(state, record, won, card_ids=match_ids)
        credits.update(pxp_credits)
        settle_game_missions(state, credits, rewards=rewards)
        mini_advance_league(state, run)
    else:
        clear_parallel_xp_result(state)
    record.pop('stats')
    run['uploads'][key] = {'teams': teams, 'record': record, 'innings': innings, 'scores': scores, 'errors': errors,
                           'created_at': now, 'cur_game': len(run['results']), 'digest': digest, 'day': day,
                           'card_ids': pending.get('card_ids', {})}
    run['pending'] = None
    save_state(state)
    return mini_ack(run, cur_game=len(run['results']))


def mini_stat_rows(text):
    columns = MINI_STAT_REPORT.split(',')
    rows = {}
    for row in text.split('|'):
        values = row.split(',')
        if len(values) != len(columns):
            raise MiniSeasonRefusal('The Mini Seasons player stat row has the wrong width.')
        fields = dict(zip(columns, values))
        item_id = int(fields['id'])
        counts = {key: int(fields[key]) for key in MINI_STAT_COUNTS}
        if item_id in rows or item_id <= 0 or any(not 0 <= n <= 100000 for n in counts.values()):
            raise MiniSeasonRefusal('Invalid Mini Seasons player statistics.')
        rows[item_id] = counts
    if len(rows) > 26:
        raise MiniSeasonRefusal('Too many Mini Seasons stat rows for one team.')
    return rows


def mini_apply_stats(state, run, query, slots):
    day = len(run['results'])
    # Request #69 in run 96 followed mlb_game.create. The report has no UUID, so only associate
    # the immediately preceding confirmed fixture while no newer game is pending.
    if (not day or run['pending'] is not None or
            [slots[side] for side in SUMMARY_SIDES] != run['days'][day - 1][0]):
        return
    result = run['results'][-1]
    saved = next((game for game in run['uploads'].values() if
                  game['cur_game'] == day and game['record']['outcome'] == 'FINISHED'), None)
    if saved is None or 'stat_digest' in saved:
        return
    if query.get('stat_names') != MINI_STAT_REPORT or int(query['winner']) != int(result['home_won']):
        raise MiniSeasonRefusal('The Mini Seasons stats do not match the uploaded game.')
    sides = {side: mini_stat_rows(query[f'{side}_stats']) for side in SUMMARY_SIDES}
    for side, rows in sides.items():
        roster = saved.get('card_ids', {}).get(side)
        totals = saved['record']['totals'][side]
        actual = tuple(sum(values[key] for values in rows.values()) for key in ('b_runs', 'b_h'))
        if (roster is not None and not rows.keys() <= set(roster)) or actual != (totals['runs'], totals['hits']):
            raise MiniSeasonRefusal('The Mini Seasons stat roster or totals disagree with the game upload.')
    payload = '|'.join(query[f'{side}_stats'] for side in SUMMARY_SIDES)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    if any(game.get('stat_digest') == digest for game in run['uploads'].values()):
        return
    totals = run.setdefault('player_totals', {})
    for side, rows in sides.items():
        players = totals.setdefault(str(slots[side]), {})
        for item_id, counts in rows.items():
            key = str(item_id)
            previous = Counter(players.get(key, {}))
            previous.update(counts)
            players[key] = dict(previous)
    saved['stat_digest'] = digest
    save_state(state)


def mini_score_ack(state, run, query):
    # CPU fixtures are generated on the server. Accept only the verified gameplay report.
    if int(query.get('sim_game', 0)) != -1:
        raise MiniSeasonRefusal('CPU league simulation is unavailable.')
    slots = mini_side_slots(query, 'squad', 'id')
    day = len(run['results'])
    reported = tuple(slots[side] for side in SUMMARY_SIDES)
    if not any(reported == tuple(fixtures[0]) for fixtures in run['days'][max(0, day - 1):day + 1]):
        raise MiniSeasonRefusal('The score report does not match a recent Mini Seasons fixture.')
    if any(f'{side}_stats' in query for side in SUMMARY_SIDES):
        mini_apply_stats(state, run, query, slots)
    response = ET.Element('response')
    mini_node(response, 'cpu_stat', cpu_sim_day=-1, cpu_sim_game=-1)
    return mini_xml(response)


def mini_summary(run, saved):
    scores = {side: {int(inning): runs for inning, runs in rows.items()} for side, rows in saved['scores'].items()}
    response = ET.fromstring(summary_response(saved['teams'], saved['record'], saved['innings'], scores,
                                              saved['errors'], saved['created_at']))
    summary = response.find('arena_game_summary')
    summary.set('game_type', 'Mini Seasons')
    # FRONTEND 0x3e2854 passes created_at directly to the text renderer.
    created = datetime.datetime.fromtimestamp(saved['created_at'], datetime.timezone.utc)
    summary.set('created_at', created.date().isoformat())
    finished = saved['record']['outcome'] == 'FINISHED'
    day = saved.get('day', saved['cur_game'] - int(finished))
    records, _, _, _, _ = mini_standings(run, through=day)
    home_won = summary.get('home_won') == '1'
    for side, slot in zip(SUMMARY_SIDES, run['days'][day][0]):
        wins, losses = records[slot]
        before = 1000 + 10 * (wins - losses)  # Local season rating.
        delta = (10 if home_won == (side == 'home') else -10) if finished else 0
        team = summary.find(f'{side}_team')
        for suffix in ('', '2', '3'):
            team.set(f'rating_init{suffix}', str(before))
            team.set(f'rating_change{suffix}', str(delta))
            team.set(f'rating_end{suffix}', str(before + delta))
    return mini_xml(response)


MINI_SERVICES = {
    'load': lambda state, run, q: mini_ack(run),
    'view_cpu_teams': mini_cpu_teams,
    'view_stats': lambda state, run, q: mini_stats_reply(run, q),
    'awards': lambda state, run, q: mini_awards(run),
    'start_game': lambda state, run, q: mini_start_game(state, run),
    'score_cpu_game': mini_score_ack,
}


def mini_scoped(query):
    types = ('squad_type', 'home_squad_type', 'away__squad_type', 'away_squad_type')
    return ('mini_run_id' in query or 'mini_squad_id' in query or 'mini_cpu_idx' in query
            or any(str(query.get(name)) in MINI_TYPES for name in types))


def mini_shared(name, state, run, query, params):
    if name == 'arena_team.view':
        return mini_team_reply(state, run, mini_team_slot(query))
    if name == 'arena_squad.get_loading_screen':
        return mini_loading(state, run, query)
    if int(query.get('squad_type', 6)) != 6:
        raise MiniSeasonRefusal('Only the player squad is editable in Mini Seasons.')
    if name in ('arena_squad.view_inventory', 'arena_squad.generate_lineup'):
        return mini_ack(run)
    squad = active_saved_squad(run)
    if name in ('arena_squad.filter_inventory', MINI_PREFIX + 'filtered_players'):
        reply = filter_inventory(params, squad, state=state)
        if ET.fromstring(reply).find('arena_cards/arena_card') is None:
            raise MiniSeasonRefusal('There are no eligible replacement players for this filter.')
        return reply
    team = mini_team(state, run, 0)
    if name == 'arena_squad.rarity_counts':
        return rarity_counts(params, squad, team)
    if name == 'arena_squad.view_lineup':
        return lineup_reply(mini_roster(run, 0), team, mini=True, parallels=owned_parallel_levels(state))
    if name in ('arena_squad.assign_player', 'arena_squad.swap_player', 'arena_squad.swap_position'):
        if run['pending'] is not None:
            raise MiniSeasonRefusal('Finish the current Mini Seasons game before editing its squad.')
        from copy import deepcopy
        squad = deepcopy(squad)
        if name.endswith('assign_player'):
            owned_ids = {card['item_id'] for card in playable_cards(state) if card['quantity'] > 0}
            changed = assign_squad_slot(squad, query, owned_ids=owned_ids)
        else:
            changed = swap_squad_slots(squad, query)
        if not changed:
            raise MiniSeasonRefusal('Invalid Mini Seasons lineup change.')
        key = squad_storage_key()
        reply = lineup_reply(mini_roster(dict(run, **{key: squad}), 0), team, mini=True)
        run[key] = squad
        save_state(state)
        return reply
    raise MiniSeasonRefusal('This Mini Seasons request is unavailable on the local server.')


def mini_reply(name, params, game_data):
    # None delegates an ordinary request to its original route.
    if (not name.startswith((MINI_PREFIX, 'arena_squad.'))
            and name not in ('arena_team.view', 'online.universal_profile_stats', 'mlb_game.create', 'arena_game.summary')):
        return None
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            if name.startswith(MINI_PREFIX):
                raise MiniSeasonRefusal('Invalid Mini Seasons request parameters.')
            return None
        if name == 'mlb_game.create':
            try:
                mode = mini_game_mode(game_data)
            except (ValueError, struct.error):
                season = load_state().get('mini_season')
                if isinstance(season, dict) and season.get('pending') is not None:
                    raise MiniSeasonRefusal('The Mini Seasons game report is unreadable.') from None
                return None
            if mode != 6:
                return None
            state = load_state()
            run, _ = mini_run(state, query)
            inner = mini_finish(state, run, game_data)
        elif name == 'arena_game.summary':
            run, saved = mini_saved_upload(load_state(), query.get('uuid'))
            if saved is None:
                return None
            inner = mini_summary(run, saved)
        elif name == 'online.universal_profile_stats':
            if str(query.get('player_id')) != str(ACCOUNT_ID):
                return None
            response = ET.Element('response')
            mini_node(response, 'squad_stats', ovr=mini_overall(current_squad()))
            h2h_profile_history(response, load_state(migrate_team=False))
            inner = mini_xml(response)
        elif name.startswith(MINI_PREFIX):
            service = name[len(MINI_PREFIX):]
            state = load_state()
            if service == 'view_challenges':
                inner = mini_challenges(state)
            elif service == 'enter':
                inner = mini_enter(state, query)
            elif service == 'filtered_players' or service in MINI_SERVICES:
                run, _ = mini_run(state, query)
                if service == 'filtered_players':
                    inner = mini_shared(name, state, run, query, params)
                else:
                    inner = MINI_SERVICES[service](state, run, query)
            else:
                raise MiniSeasonRefusal('This Mini Seasons request is unavailable on the local server.')
        elif mini_scoped(query):
            state = load_state()
            run, _ = mini_run(state, query)
            inner = mini_shared(name, state, run, query, params)
        else:
            return None
        if not inner:
            raise MiniSeasonRefusal('The local server could not construct the Mini Seasons reply.')
        return envelope(inner), 'made'
    except MiniSeasonRefusal as error:
        return envelope(status=1, message=escape_mini_attr(error)), 'refused'
    except Exception as error:
        print(f'Mini Seasons {name} failed ({type(error).__name__})', file=sys.stderr)
        return envelope(status=1, message='The local Mini Seasons reply could not be prepared.'), 'refused'


DYNAMIC = {'content_update.latest': content_update_reply, 'arena_team.create': arena_team_create,
           'arena_team.check_arena_state': arena_state, 'arena_squad.view_lineup': view_lineup,
           'inventory.view_collection': view_collection, 'arena_team.view': view_team,
           'inventory.client': equip_templates, 'inventory.view': equip_quantities, 'inventory.view2': equip_quantities,
           'arena_team.team_items': equip_team, 'arena_team.equip': lambda p: equip_team(p, change=True),
           'inventory.search_collection': lambda p: player_collection(params_of(p), search=True),
           'inventory.get_filter': get_collection_filter,
           'arena_team.view_by_team': view_by_team, 'arena_team.view_cpu_teams': view_cpu_teams,
           'arena_team.edit_team': arena_team_update,
           'arena_team.update_uniform': lambda p: arena_team_update(p, custom=True),
           'arena_team.update_uniform_id': arena_team_update,
           'arena_home.panels': home_panels, 'arena_tutorial.get_user_progress': starter_missions,
           'mlb_login.post_update': post_update,
           'collection.view_groups': lambda p: collections_reply('collection.view_groups', p),
           'collection.view_collections': lambda p: collections_reply('collection.view_collections', p),
           'collection.view': lambda p: collections_reply('collection.view', p),
           'arena_buy_stadiums.unlocked_stadiums': unlocked_stadiums, 'arena_buy_stadiums.unlocked_stadiums2': unlocked_stadiums,
           'arena_squad.filter_inventory': filter_inventory, 'inventory.view_item': view_item,
           'arena_squad.rarity_counts': rarity_counts,
           'arena_squad.assign_player': squad_assign, 'arena_squad.swap_player': squad_swap,
           'arena_squad.swap_position': squad_swap,
           'mlb_game.create': game_create, 'mlb_game.view_post_game': view_post_game,
           'arena_game.summary': arena_game_summary, 'arena_team.get_levelups': parallel_levelups,
           'program.all_progress': all_progress, 'program.list': program_list, 'program.view': program_view,
           'mission.view_slots': mission_slots, 'reward_game.add_bonus_xp': add_bonus_xp,
           'universal_profile.update_currency': update_currency}


# Replies are remade from this file whenever it changes, WITHOUT restarting the server: a restart
# drops the game's connection and sends the player back to the main menu. Only the reply code is
# taken from the new copy; the connection handling keeps running as started.
_reload = {'mtime': None, 'module': None, 'note': None}


def live_module():
    if globals().get('_IS_RELOAD'):
        return None
    try:
        mtime = os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        return _reload['module']
    if _reload['mtime'] is None:
        _reload['mtime'] = mtime
    if mtime != _reload['mtime']:
        _reload['mtime'] = mtime
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('olserver_live', os.path.abspath(__file__))
            module = importlib.util.module_from_spec(spec)
            module._IS_RELOAD = True
            module._INHERITED_LAYOUT = LAYOUT
            module._INHERITED_PROGRESS = progress_file
            spec.loader.exec_module(module)
            module.GAME_STAT_DIAGNOSTICS = GAME_STAT_DIAGNOSTICS
            module.CHALLENGE_DISPLAY = CHALLENGE_DISPLAY
            module.ONLINE_OFF = ONLINE_OFF
            module.active_title_content()
            module.ACCOUNT_ID, module.USER_NAME, module.MINI_OWNERS = ACCOUNT_ID, USER_NAME, MINI_OWNERS
            module.COLLECTION, module.ROSTER_SOURCE = COLLECTION, ROSTER_SOURCE
            module.CARD_SOURCE = CARD_SOURCE
            module.read_unlock_setting = read_unlock_setting
            if LAYOUT.install or CARD_SOURCE == 'disc':
                module.STATE_FILE = STATE_FILE
            if LAYOUT.install:
                module._content_info = _content_info
            _reload['module'], _reload['note'] = module, 'reply code reloaded'
        except Exception as e:                      # a broken edit keeps the last good copy
            _reload['note'] = 'reply code NOT reloaded: %r' % (e,)
    return _reload['module']


# Modes whose screens lock up on empty replies get a refusal instead (status id 1 and a text), and the
# game shows the text and leaves the screen (confirmed for Conquest in run 83; it then also shows
# a "NETWORK ERROR" box with the same text). Conquest (arena_quests.*) asked view / view_challenges / content_season_check /
# skip_phase in an endless loop on empty replies and could not be left (run 82).
# Owner's decisions of 2026-11-20: the Community Market stays off for good; Stubs cannot be bought, they are earned
# by playing; packs are bought with Stubs.
EARN_STUBS_TEXT = 'Stubs cannot be bought on the local server. Play games to earn Stubs.'
EMPTY_MARKET_REPLIES = {
    'marketplace.view': ('<response><items page="1" total_pages="1" count="0" '
                         'has_newly_completed_orders="false"/><search_filters/></response>'),
    'marketplace.view_my_orders': '<response><orders page="1" total_pages="1" count="0"/></response>',
    'marketplace.view_completed_orders': '<response><orders page="1" total_pages="1" count="0"/></response>',
    'marketplace.view_listing': '<response><marketplace owned="0" sellable="0"/></response>',
}
DISABLED = (('marketplace.', 'The Community Market is not part of the local server.'),
            ('arena_tutorial.marketplace.', 'The Community Market is not part of the local server.'))
# arena_matchups.list answered empty crashed run 93 (read at 0x18 after the reply). Storylines requests that
# storylines_reply() leaves open are refused: an empty storylines_main.view reply crashed the game (0xce0b0e).
NOT_OFFERED = ('arena_matchups.', 'storylines_main.', 'storylines_video.', 'storylines_postgame.')


class PackDraw(NamedTuple):
    count: int
    series: tuple = ('Live',)
    rarity: str = ''
    teams: tuple = ()
    kind: str = 'Player'
    item_id: int = 0
    minimum_rarity: str = ''
    minimum_ovr: int = 0
    maximum_rarity: str = ''
    rarity_odds: tuple = ()


class ShopPack(NamedTuple):
    name: str
    texture: str
    source: str
    cost: int
    draws: tuple
    featured_uuids: tuple = ()
    featured_chance: float = 0
    featured_slot: int = -1
    description: str = ''
    legacy_chase: bool = False
    allow_partial_features: bool = False
    featured_minimum_ovr: int = 0


class ShopBundle(NamedTuple):
    name: str
    texture: str
    count: int
    bonus: int


# Each pair gives a cumulative 1-in-N chance for that tier or better.
SHOW_ODDS = (('Diamond', 50), ('Gold', 10), ('Silver', 3))
SILVER_TOPPER_ODDS = (('Diamond', 50), ('Gold', 10), ('Silver', 1))
GOLD_TOPPER_ODDS = (('Diamond', 25), ('Gold', 1))
CHASE_TWO_ODDS = (('Diamond', 2), ('Gold', 1))
SHOW_PACK = 510001
SHOW_PACK_PROGRAM_NAME = 'Standard Player Pack'  # Preserve the program preview wire labels.

# The purchasable two-piece pack must never pay the challenge duplicate bonus.
CHALLENGE_PACK = 510045
GEAR_ODDS = {'Bronze': (55, 250), 'Silver': (30, 500), 'Gold': (12, 1500), 'Diamond': (3, 5000)}
SHOP_PACKS = {
    CHALLENGE_PACK: ShopPack('RTTS Equipment Pack', 'PACK_EQUIPMENT', 'base', 0,
                             (PackDraw(1, kind='Equipment'),),
                             description='One new piece. Bronze 55%, Silver 30%, Gold 12%, Diamond 3%. '
                                         'Completed tiers are skipped. All owned? Same odds for '
                                         '250 / 500 / 1,500 / 5,000 Stubs.'),
    # Zero cost marks reward-only packs. They are granted directly and use the regular opener.
    510060: ShopPack('Bronze Exchange Player Pack', 'PACK_EXCHANGE_BRONZE', 'base', 0, (PackDraw(1, rarity='Bronze'),)),
    510061: ShopPack('Silver Exchange Player Pack', 'PACK_EXCHANGE_SILVER', 'base', 0, (PackDraw(1, rarity='Silver'),)),
    510062: ShopPack('Gold Exchange Player Pack', 'PACK_EXCHANGE_GOLD', 'base', 0, (PackDraw(1, rarity='Gold'),)),
    SHOW_PACK: ShopPack('The Show Pack', 'PACK_THESHOW', 'base', 120,
                        (PackDraw(3, maximum_rarity='Bronze'), PackDraw(1, rarity_odds=SHOW_ODDS),
                         PackDraw(1, kind='Assorted')),
                        description='Contains 4 player items and 1 assorted item.'),
    # Keep the original pack ID openable for existing inventory and WBC rewards.
    510002: ShopPack('Player Pack Bundle', 'PACK_SCOUTINGREPORT', 'base', 0, (PackDraw(8),)),
    510063: ShopPack('Silver or Better Player Pack', 'PACK_TOPPERS_SILVER', 'base', 0,
                     (PackDraw(1, minimum_rarity='Silver', rarity_odds=SILVER_TOPPER_ODDS),),
                     description='Contains 1 Silver or better player item.'),
    510064: ShopPack('Gold or Better Player Pack', 'PACK_TOPPERS_GOLD', 'base', 0,
                     (PackDraw(1, minimum_rarity='Gold', rarity_odds=GOLD_TOPPER_ODDS),),
                     description='Contains 1 Gold or better player item.'),
    510065: ShopPack('Diamond Chase Pack', 'PACK_CHASE01', 'base', 0,
                     (PackDraw(1, rarity='Diamond'),),
                     description='Contains 1 Diamond player item. Odds: 1:1 85+ Diamond.'),
    510003: ShopPack('Diamond Headliner Pack', 'PACK_HEADLINERS_01', 'base', 900,
                     (PackDraw(3), PackDraw(1, rarity='Diamond'))),
    510004: ShopPack('Bronze Player Pack', 'PACK_THESHOW', 'base', 85, (PackDraw(2), PackDraw(1, rarity='Bronze'))),
    510005: ShopPack('Silver Player Pack', 'PACK_BALLINHABIT', 'base', 130, (PackDraw(2), PackDraw(1, rarity='Silver'))),
    510006: ShopPack('Gold Player Pack', 'PACK_BALLINCONTROL', 'base', 280, (PackDraw(2), PackDraw(1, rarity='Gold'))),
    510010: ShopPack('AL East Live Pack', 'PACK_ALEAST_LIVE', 'base', 160, (PackDraw(4, teams=('BAL', 'BOS', 'NYY', 'TB', 'TOR')),)),
    510011: ShopPack('AL Central Live Pack', 'PACK_ALCENTRAL_LIVE', 'base', 160, (PackDraw(4, teams=('CHW', 'CLE', 'DET', 'KC', 'MIN')),)),
    510012: ShopPack('AL West Live Pack', 'PACK_ALWEST_LIVE', 'base', 160, (PackDraw(4, teams=('HOU', 'LAA', 'OAK', 'SEA', 'TEX')),)),
    510013: ShopPack('NL East Live Pack', 'PACK_NLEAST_LIVE', 'base', 160, (PackDraw(4, teams=('ATL', 'MIA', 'NYM', 'PHI', 'WAS')),)),
    510014: ShopPack('NL Central Live Pack', 'PACK_NLCENTRAL_LIVE', 'base', 160, (PackDraw(4, teams=('CHC', 'CIN', 'MIL', 'PIT', 'STL')),)),
    510015: ShopPack('NL West Live Pack', 'PACK_NLWEST_LIVE', 'base', 160, (PackDraw(4, teams=('ARI', 'COL', 'LAD', 'SD', 'SF')),)),
    510020: ShopPack('All-Star Pack', 'PACK_RANKEDSEASON_AS', 'base', 220, (PackDraw(2, ('All-Star', 'All-Star Game', '2023 All-Star')),)),
    510021: ShopPack('Awards Pack', 'PACK_CAREERTRIBUTE', 'update', 450, (PackDraw(2, ('Awards',)),)),
    510022: ShopPack('Milestone Pack', 'PACK_DIAMONDDREAM', 'base', 450, (PackDraw(2, ('Milestone',)),)),
    510023: ShopPack('Signature Pack', 'PACK_HEADLINERS_01', 'base', 450, (PackDraw(2, ('Signature',)),)),
    510024: ShopPack('Topps Now Pack', 'PACK_SCOUTINGREPORT', 'base', 450, (PackDraw(2, ('Topps Now',)),)),
    510025: ShopPack('Finest Pack', 'PACK_THESHOW', 'base', 450, (PackDraw(2, ('Finest', '2023 Finest')),)),
    510026: ShopPack('Future Stars Pack', 'PACK_SCOUTINGREPORT', 'base', 450, (PackDraw(2, ('Future Stars',)),)),
    510027: ShopPack('Monthly Awards Pack', 'PACK_SCOUTINGREPORT_SEPTEMBER', 'update', 450, (PackDraw(2, ('Monthly Awards',)),)),
    510028: ShopPack('Postseason Pack', 'PACK_PENNANTCHASE', 'update', 450, (PackDraw(2, ('Postseason', '2023 Postseason')),)),
    510029: ShopPack('Captain Pack', 'PACK_THESHOW', 'base', 250, (PackDraw(1, ('Captain',)),),
                     description='One random Diamond Captain. Assign him in My Squad, Captains, to boost players of his division.'),
    510030: ShopPack('Kaiju Pack', 'PACK_THESHOW_KAIJUTAKEOVER', 'update', 450, (PackDraw(2, ('Kaiju',)),)),
    510031: ShopPack('Home Run Derby Pack', 'PACK_BALLINCONTROL', 'base', 450, (PackDraw(2, ('Home Run Derby', '2023 Home Run Derby')),)),
    510040: ShopPack('Diamond Duos Pack', 'PACK_DIAMONDDUOS_01', 'update', 1200, (PackDraw(2, rarity='Diamond'),)),
    510041: ShopPack('Chase Pack', 'PACK_CHASE01', 'base', 260, (PackDraw(4),),
                     featured_chance=.05, legacy_chase=True),
    510042: ShopPack('Equipment Pack', 'PACK_EQUIPMENT', 'base', 90, (PackDraw(2, kind='Equipment'),)),
    510043: ShopPack('Unlockables Pack', 'PACK_UNLOCKABLE', 'base', 70, (PackDraw(2, kind='Unlockable'),)),
    510044: ShopPack('Jumbo Player Bundle', 'PACK_THESHOW_JUMBO', 'update', 440, (PackDraw(12),)),
}

SHOP_PACKS.update({
    510081: ShopPack('Spring Training Reward', 'PACK_RANKEDSEASON_ST', 'base', 0, (PackDraw(4),)),
    510082: ShopPack('Regular Season Reward', 'PACK_RANKEDSEASON_RS', 'base', 0, (PackDraw(2, rarity='Silver'),)),
    510083: ShopPack('Division Series Reward', 'PACK_RANKEDSEASON_DS', 'base', 0, (PackDraw(1, rarity='Diamond'),)),
})

SHOP_BUNDLES = {
    510051: ShopBundle('The Show 10 Packs', 'BOX10_THESHOW', 10, 510063),
    510052: ShopBundle('The Show 20 Packs', 'BOX20_THESHOW', 20, 510064),
    510053: ShopBundle('The Show 50 Packs', 'BOX50_THESHOW', 50, 510065),
}

# Featured UUIDs and pack art are from the event-pack study. The odds and
# quantities below are the local shop rules.
_CHASE_UUIDS = (
    '198271ab5e4be000a01629484af17363',
    '2eca337b20ca8d8a80df64d82747d7fb',
    'b426c5f3840b91f8672101501fbe3d37',
    '5fd56c1fa3e5c045ac028e4eab875eb0',
    '67d6e2e2005aba18289fbf1680da1c53',
    '647a924986a26860d4813818f03672f5',
    'd1f1195d8fcaeb9d00b328f9adb46fdf',
    '155dd30defc13bf436cfbb1b274b6ed2',
    '6708d004c4cc52b1a3f1947c75b76395',
    'b2433c612c78aa10cd60cb777b144b7f',
)
_DUOS_UUIDS = (
    ('f4206cef9f9d1e29b398f6c7609e4554', '00595c0d01d488a33a068852a0c6b2b8'),
    ('31d08e66ac5b3a4f66a9f76a340169b8', '20107e53de721e12455287303a3e30ec'),
    ('a4713247c553519f3d5df34d190cd021', '06829d625cc05b1654af8bcd004469aa'),
    ('aa91f2906006ff1a8c611fa382ff3a57', 'c88094947db574f3615db340e88ae839'),
    ('85661ed56b052a83a3f03ed7844be0bc', 'b47922d24ff79d93ab05c564dd032604'),
    ('b846c46807b0807662828f26b4671bab', '1e84b99d808422f0b2db6d84ee7fe24f'),
    ('4eef81afcca65a2bec89409a35bc237d', 'ae0e61a84d697474e48f631ccb0cfc97'),
    ('fc1f2fc90d6a8d4da9d43ddb9a1c67e8', 'aa4d2cc997ef93ea84cd37bebe087dd8'),
    ('817c46f0490bf236f3c30f7fdd6e5df3', 'a325bb461e4691cc10f03b999efbab24'),
    ('3f8b41ca55adc5ad0b56522aed203f7f', '6b7171488140901d29a8139235d430b8'),
    ('f43886c531b689e61b79974a4bed99b0', 'a3afb61ac96b7786cfd31e7db5900307'),
    ('76400c750e76ddba4118ee7c6eeefb99', '7344044c1efdb52cf7f286dd8e3abaab'),
    ('533e37db0ee49552dd0717509513d61a', 'f6f0bb7deeb1f63423324e2d462f710e'),
    ('54896249c59acd568ee071229d0883c9', '4ecbcd40187fe5abe6ab91aeb1a53205'),
    ('0ca7431c23779c0d3af61359b69ba86d', '5aad2871f5c1d9f44b8ba2bc3e480b7c'),
    ('802d6a1fb8903d131d0771140f5e6225', 'c22cceb041eb7130216c3870cec9a3dd'),
    ('dbfb50185782142df7a88143aebb8bf3', '67154ec1f669ac6533e2d145c6420ed9'),
    ('ae4ca10cb9d1368a32a2355376dac75a', '89d29b60192d1138df19ad3521fe5a29'),
    ('942713fd837ce3fad7c9439c61faf89c', 'd918bcf224a77f0ee73952e03283cdbd'),
    ('710c4bc13d50ebdc72c005ec9a78ef9a', '60f84107a8b3ddfdf8c67365b18e7c5e'),
    ('ebf76e113d5506e0b532903328160b3a', 'eae273cfbc56e933377183feacf616f2'),
    ('04beb026201ce4b3261d8d6f182e1e9a', '7f74350fdf72467eab97e3fbf19d849c'),
    ('7c7b7bb2543be27ea5152979a9fbe9d5', '6dc1db86de91d7b72dd07106bf78a073'),
    ('af9ce95313c86da5870c00e2bf90a39c', 'e30589c912b2b6539832534734f766a3'),
    ('542219354765613eb520924f6a7527cc', '0d3ab194e0a62a333949db2b544cd1da'),
    ('bbe700a29f7d4a49b6f06eaf059bdf5d', '3b113a77cbe79d8428a27a2cf66cfa13'),
    ('08b0ad8c2bba3a3b53abe73c7d5a797a', '3348719c1f28a34c5d7b201bd0d07662'),
    ('62ead42398363f326ebad6142bf4cfd6', 'ee9af505f187a867352db5787c4689d1'),
    ('7faa7ab718e8975c774d43ef3a2f047e', '14529fad4175c31fdadb320e8fcd5c83'),
    ('d93b3d7650696d5b93f3da79f57afe5f', 'eb6fa05facc89d3a26ec8698ca58a1ae'),
    ('1effd2a7004fba1258c87c7b3aee3513', '3d9ca21c6f428bafd84442926c4f7e9c'),
    ('20f9389d9d20f60602788f9d1238b253', '0278edddd8a644613430170b1e9ad893'),
    ('829553a543bd6c9dd8e4e2b0ea16e9be', '0c2dff1526d796ce7c01c4aa836222d3'),
    ('cd8719a80f2e8f78c3cd052feee7abe7', '8fd5c456b112ba4623f5add706d799c2'),
    ('5bc77550bd2d3265945662749b9a144b', 'c06047423e2b2352c776abe49c5b8fee'),
    ('91ab82a786bdbccd20aa63772937bfc0', 'bb729a240f58ad88d4e91fad8a78226c'),
    ('1e1b9769dc6e463eb0b4fcc1bd5c7274', 'caa79d56bc14b4991f2958bc5561c49c'),
    ('e5f15cc640c8a7408103dd190ced966c', 'f00dad3140cc39380413ec130bab9a6f'),
    ('a222168483af36c9ad47e59b0370953c', 'e28d769e2c0bb6971976edb08af27812'),
    ('eaaa7e83b88d2f65720030da315db525', '16b04751929f5cdd7c6d96751d0c525c'),
)
_KAIJU_UUIDS = (
    'b7c32810c4b4ae54b11da418e4932bc6',
    'c4c6a5e8daae7e254e5e76c8b7317ac7',
    'ab5287fbe0de1b6305981037a40fe221',
    '93c699d6bce54df63333db97f881844e',
    '2f7d1ea39ab845adeb9b283ce20faed7',
    'c1e0628c9308cd5456ad679ec647ed70',
    'd07f3d227bb2eaeaa9575eef6ea74931',
    'd571a56e0ed10b01d720ea67e9de7bea',
    'b7b832a91ff6acb7171f8319febe11aa',
    '3c89308f7c344de64ddbf085405a0192',
    '83daf814c3f89387be1f449166d6f38f',
    'c79064de09fa06c44fd35fd23fd1bcb8',
    'c117284e1408d0f1065bf45d3882de8e',
)
_PENNANT_UUIDS = (
    'dc6bc5e7146357185ee1ac6b5933ff28',
    'a88fed17c7e74dc17e021116d25a50a2',
    'ac3e5ff830f0473531f8d849251da188',
    '19918b29fe1c625ce856529cf8c33735',
    '770aab654c3e3ba01b062bb49c223c1a',
)

for _number, _uuid in enumerate(_CHASE_UUIDS, 1):
    _minimum = 'Gold' if _number == 2 else 'Diamond'
    _odds = CHASE_TWO_ODDS if _number == 2 else (('Diamond', 1),)
    SHOP_PACKS[511000 + _number] = ShopPack(
        f'Chase Pack {_number}', f'PACK_CHASE{_number:02d}', 'base' if _number <= 6 else 'update',
        500 if _number == 2 else 900,
        (PackDraw(1, minimum_rarity=_minimum, rarity_odds=_odds),),
        (_uuid,), .05,
        description=f'Contains 1 {_minimum} or better player item. 5% chance of {{featured}}.',
    )
for _season in (3, 4):
    SHOP_PACKS[511100 + _season] = ShopPack(
        f'Chase Season {_season} Pack', f'PACK_CHASE_SEASON{_season}', 'update', 0,
        (PackDraw(1, rarity='Diamond'),), description='Contains 1 local Diamond player.',
    )
SHOP_PACKS[511105] = ShopPack(
    'Chase Season 5 Pack', 'PACK_CHASE_SEASON5', 'update', 0,
    (PackDraw(1, rarity='Diamond'),), _CHASE_UUIDS[-2:], .05,
    description='Contains 1 Diamond player. Local 5% chance of {featured}.', allow_partial_features=True,
)
for _number, _pair in enumerate(_DUOS_UUIDS, 1):
    SHOP_PACKS[512000 + _number] = ShopPack(
        f'Diamond Duos {_number:02d}', f'PACK_DIAMONDDUOS_{_number:02d}', 'update', 1050,
        (PackDraw(3), PackDraw(1, rarity='Diamond')), _pair, .10,
        description='Three players plus a Diamond. 10% chance the Diamond is {featured}.',
        allow_partial_features=True,
    )
for _product, _first, _last in ((512041, 2, 25), (512042, 26, 40)):
    SHOP_PACKS[_product] = ShopPack(
        f'Diamond Duos Guaranteed Set {_first}-{_last}', 'PACK_DUOS_GUARANTEE', 'update', 2500,
        (PackDraw(1, rarity='Diamond'),),
        tuple(uuid for pair in _DUOS_UUIDS[_first - 1:_last] for uuid in pair), 1,
        description=f'Contains 1 Diamond Duos Featured Player ({_first}-{_last}). Odds: 1:1 99 OVR.',
        allow_partial_features=True, featured_minimum_ovr=99,
    )
SHOP_PACKS.update({
    513001: ShopPack('Kaiju Takeover Show Pack', 'PACK_THESHOW_KAIJUTAKEOVER', 'update', 170,
                     (PackDraw(4), PackDraw(1, kind='Equipment')), _KAIJU_UUIDS, .01, -2,
                     'Four players and one equipment item. 1% chance the last player is a featured Kaiju card.',
                     allow_partial_features=True),
    513002: ShopPack('Jumbo Kaiju Takeover Pack', 'PACK_JUMBO_THESHOW_KAIJUTAKEOVER', 'update', 1250,
                     (PackDraw(40), PackDraw(1, minimum_rarity='Gold')), _KAIJU_UUIDS, 1/6,
                     description='Forty players plus a Gold or better. One in six chance the last player is a featured Kaiju card.',
                     allow_partial_features=True),
    513003: ShopPack('Pennant Chase Pack', 'PACK_PENNANTCHASE', 'update', 450,
                     (PackDraw(1),), _PENNANT_UUIDS, 1/6,
                     description='One player. One in six chance of a featured Awards card.'),
    513004: ShopPack('Lou Gehrig Day Pack', 'PACK_GEHRIG', 'update', 450,
                     (PackDraw(1),), ('b6bffc020e2140d7ea2a41cb95f6f195',), 1,
                     description='One guaranteed Incognito Lou Gehrig (The Iron Horse).'),
    # Six published Career Tribute headliners, using the local Diamond Headliner draw layout and price.
    513005: ShopPack('Career Tribute Pack', 'PACK_CAREERTRIBUTE', 'update', 900,
                     (PackDraw(3), PackDraw(1, rarity='Diamond')),
                     ('19a4516a42ef71c7f399b2af7f839188', 'f4f2bdc71b9cb4bc59f2e15e910568a3',
                      'b395da6a793cdd8e9e8d9b3aa5921ace', '6e0b4ddb9f9bea023d5e1074b1d1ca82',
                      '14258a58715128abae1cb7d513da1ef4', '68c65932168bf9c9824ce31801b6596c'), 1,
                     description='Local Career Tribute pack. Three Live Series players and one of six '
                                 'equally likely 99 OVR headliners: {featured}.'),
    513006: ShopPack('Diamond Topper', 'PACK_DIAMOND_TOPPER', 'update', 750,
                     (PackDraw(1, rarity='Diamond'),),
                     description='Local Diamond Topper. One random Live Series Diamond.'),
    513007: ShopPack('90+ Live Series Pack', 'PACK_LIVE_DIAMOND_90+', 'update', 1000,
                     (PackDraw(1, rarity='Diamond', minimum_ovr=90),),
                     description='Local 90+ pack. One random Live Series Diamond rated 90 OVR or higher.'),
    # Showdown reward (r26). The catalogue files the Career Tribute program cards
    # under Signature and Prime, as in packs 513005 and 516005.
    513011: ShopPack('Career Tribute Player Pack', 'PACK_CAREERTRIBUTE', 'update', 0,
                     (PackDraw(1, ('Signature', 'Prime')),),
                     description='Local Career Tribute reward. One Signature or Prime player item.'),
})

for _number, (_item, _name) in enumerate(
        ((60736, 'Wade Boggs'), (60737, 'Bill Mazeroski'), (60738, 'Lee Smith')), 1):
    _uuid = hashlib.md5(str(_item).encode('ascii'), usedforsecurity=False).hexdigest()
    SHOP_PACKS[513007 + _number] = ShopPack(
        f'Finders Keepers Pack {_number}', 'PACK_DIAMONDDREAM', 'base', 1000, (PackDraw(1),), (_uuid,), 1,
        description=f'Local Finders Keepers pack with one guaranteed 99 OVR Finest {_name}.',
    )

PACK_WEIGHTS = {'Common': 45, 'Bronze': 32, 'Silver': 16, 'Gold': 6, 'Diamond': 1}
PACK_RANDOM = random.SystemRandom()  # tests replace this with a seeded random.Random
SHOP_RECEIPT_WINDOW = 32
LEGACY_EVENT_PRODUCTS = {510040, 510041}
LIVE_OHTANI_UUIDS = {'disc-player-16578', 'f1105c2f23b2c673114e6c8a16b135b2'}


def imported_pack_cards():
    if not LAYOUT.install or CARD_SOURCE != 'disc':
        return {}
    return {card['uuid']: card for card in all_cards() if card.get('imported_special')}


def pack_featured_cards(pack, imported):
    available = tuple(imported[uuid] for uuid in pack.featured_uuids
                      if uuid in imported and imported[uuid]['ovr'] >= pack.featured_minimum_ovr)
    if len(available) == len(pack.featured_uuids) or (available and pack.allow_partial_features):
        return available
    return None


RANKED_CHOICE_PACKS = {519401: 'Pennant Race', 519402: 'Wild Card', 519403: 'Championship Series', 519404: 'World Series'}

# Ordered native edition IDs from the PS5 pack previews. The rating rewards (choose 1) and the Forever program's
# Reward Rewind packs (choose 2) show the same cards.
RANKED_REWIND_POOLS = {
    519411: (56361, 56360, 57827, 57828, 57832, 57831, 58901, 58886, 59480,
             57615, 59477, 59501, 60059, 60217, 60567, 60443, 60749, 60746),
    519412: (56359, 54428, 57826, 57825, 57834, 57833, 58878, 58879, 59466,
             59389, 59372, 59471, 60060, 39264, 60566, 60565, 60748, 60751),
    519413: (57823, 57824, 57829, 57830, 58808, 58877, 59386, 59387,
             59368, 59487, 56611, 60058, 60564, 60563, 60747, 60750),
    519414: (56354, 56358, 56534, 57442, 57274, 57588, 57565, 57589, 57613,
             59205, 58797, 58782, 59392, 59390, 59391, 59512, 59688, 59689,
             59947, 56584, 59946, 60562, 60470, 60561, 60744, 60745, 60743),
}


def ranked_choice_packs():
    products = {}
    textures = {519401: 'CPACK_RANKEDSEASONS_P', 519402: 'PACK_RANKEDSEASON_WC',
                519403: 'CPACK_RANKED_CS', 519404: 'CPACK_RANKEDSEASONS_WS'}
    for product, division in RANKED_CHOICE_PACKS.items():
        pool = RANKED_REWIND_POOLS[product + 10]
        for offset, label, count in ((0, 'Reward', 1), (10, 'Reward Rewind', 2)):
            pid = product + offset
            products[pid] = dict(id=pid, name=f'{division} {label}', source='base', cost=0, texture=textures[product],
                                 description=f'Choose {count} Diamond player item{"s" * (count > 1)}.',
                                 rounds=[{'picks': count, 'options': pool}], recorded_rewind=True)
    products[519415] = dict(id=519415, name='Division Series Reward Rewind', source='base', cost=0,
                            texture='CPACK_RANKED_DS', description='Choose 2 Diamond bat skins.',
                            rounds=[], ranked_bats=True)
    return products


def choice_pack_products():
    return (active_title_content().choice_packs or {}) | ranked_choice_packs() | event_choice_packs() | br_choice_packs()


def choice_card_catalogue(item_ids, *, allow_live=False):
    """A choice is available only with its playable edition and its own card picture."""
    candidates = {card['item_id']: card for card in all_cards() if card['item_id'] in item_ids}
    art = player_art()['override'] if candidates else {}
    resolved = {}
    for item_id, card in candidates.items():
        handle, art_id = art.get(item_id, ('', 0))
        uuid = hashlib.md5(str(item_id).encode('ascii'), usedforsecurity=False).hexdigest()
        live = allow_live and card.get('series') in ('Live', 'Live Series')
        if ((card.get('uuid') == uuid and art_id == item_id or live) and card.get('roster_player_id', 0) > 0
                and card.get('display_position') in FIELD_NUMBER
                and handle and handle != 'ACTIONGENERIC'):
            resolved[item_id] = card
    return resolved


def choice_pack_options(pack):
    return {item_id for row in pack['rounds'] for item_id in row['options']}


# The button's name in the launcher: the text tells the player where to import. Show 21 uses the same words.
CHOICE_IMPORT_REQUIRED = ('Its cards are not installed yet. Close the game, then choose Download special cards '
                          'on the Cards page of the launcher. This pack stays yours.')


def reward_choice_description(pack):
    if pack.get('ranked_bats'):
        return pack['description']
    description = pack['description']
    if pack.get('recorded_rewind') or pack.get('event_local') or pack.get('br_picks'):
        try:
            rounds, _ = choice_pack_offer(pack)
        except ShopRefusal:
            return f'{description} {CHOICE_IMPORT_REQUIRED}'
        if pack.get('recorded_rewind') and len(rounds[0]['options']) < len(pack['rounds'][0]['options']):
            return f"{description} This install offers {len(rounds[0]['options'])} of the recorded cards."
        return description
    if 'inventory_rounds' in pack:
        rounds, _ = affinity_inventory_offer(pack)
        if len(rounds) < len(pack['inventory_rounds']):
            return f'{description} Missing item kinds use the local Unlockables Pack.'
        return description
    options = choice_pack_options(pack)
    available = choice_card_catalogue(options)
    if not available:
        return f'{description} {CHOICE_IMPORT_REQUIRED}'
    if options - available.keys():
        return f'{description} This install offers the available named cards.'
    return description


def choice_pack_offer(pack):
    if pack.get('ranked_bats'):
        catalogue = {row['item_id']: dict(row, inventory_kind='Equipment')
                     for row in inventory_data()['catalogue'].get('Equipment', ())
                     if row.get('slot') == 'Bat' and row.get('rarity') == 'Diamond'
                     and affinity_inventory_face(dict(row, inventory_kind='Equipment')) is not None}
        if len(catalogue) < 2:
            raise ShopRefusal('Install the equipment catalogue to open this choice pack. This pack remains owned.')
        options = sorted(catalogue)[:4]
        return [{'picks': 2, 'options': options}], {item: catalogue[item] for item in options}
    if 'inventory_rounds' in pack:
        rounds, catalogue = affinity_inventory_offer(pack)
        if not rounds:
            raise ShopRefusal('Install the item catalogue to open this choice pack. This pack remains owned.')
        return rounds, catalogue
    if pack.get('br_picks') and not pack.get('recorded_rewind'):
        return br_choice_offer(pack)
    source_rounds = event_choice_rounds(pack) if pack.get('event_local') else pack['rounds']
    options = {item for row in source_rounds for item in row['options']}
    catalogue = choice_card_catalogue(options, allow_live=pack.get('event_local', False))
    rounds = []
    for row in source_rounds:
        options = [item for item in row['options'] if item in catalogue]
        if pack.get('recorded_rewind') and len(options) < row['picks']:
            raise ShopRefusal(CHOICE_IMPORT_REQUIRED)
        if options:
            rounds.append({'picks': min(row['picks'], len(options)), 'options': options})
    if not rounds:
        raise ShopRefusal(CHOICE_IMPORT_REQUIRED)
    return rounds, catalogue


@lru_cache(maxsize=2)
def shop_pack_art(update_dir):
    registry = {'entries': [], 'files': {}, 'names': set()}
    imported = imported_pack_cards()
    for pid, pack in SHOP_PACKS.items():
        if pack.featured_uuids:
            if pack_featured_cards(pack, imported) is None:
                continue
        elif pack.source != 'update':
            continue  # ordinary base pictures are already mounted by the client
        source_root = update_dir if pack.source == 'update' else LAYOUT.base
        if source_root is None or pack.texture in registry['names']:
            continue
        try:
            with open(os.path.join(source_root, 'CROSS', 'LIVE', pack.texture + '.WEBP'), 'rb') as source:
                data = source.read(512 * 1024 + 1)
        except OSError:
            continue
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            if register_picture(registry, pack.texture, pid, f'pack-{pid}', data):
                registry['names'].add(pack.texture)
    choices = choice_pack_products()
    if choices:
        options = {item for pack in choices.values() for item in choice_pack_options(pack)}
        catalogue = choice_card_catalogue(options)
        for pid, pack in choices.items():
            texture = pack['texture']
            if texture in registry['names'] or (not (pack.get('partial_pool') or pack.get('recorded_rewind'))
                                                 and not choice_pack_options(pack) <= catalogue.keys()):
                continue
            root = update_dir if pack['source'] == 'update' else LAYOUT.base
            if root is None:
                continue
            try:
                with open(Path(root, 'CROSS', 'LIVE', texture + '.WEBP'), 'rb') as source:
                    data = source.read(512 * 1024 + 1)
            except OSError:
                continue
            if (data[:4] == b'RIFF' and data[8:12] == b'WEBP'
                    and register_picture(registry, texture, pid, f'pack-{pid}', data)):
                registry['names'].add(texture)
    return registry


class ShopRefusal(ValueError):
    pass


def shop_number(query, key):
    raw = str(query.get(key, ''))
    if not re.fullmatch(r'[0-9]{1,10}', raw):
        raise ShopRefusal('The pack request has an invalid item, product, or quantity.')
    return int(raw)


def shop_description(pack, rewards):
    if pack.description:
        featured = rewards[1] if rewards else ()
        description = pack.description
        if '{featured}' in description:
            label = ' or '.join(card['name'].strip() for card in featured) or 'a featured player'
            description = description.format(featured=label.rstrip('.'))
        if featured and pack.allow_partial_features and len(featured) < len(pack.featured_uuids):
            description += f' Local pool: {len(featured)} of {len(pack.featured_uuids)} featured editions available.'
        odds = next((draw.rarity_odds for draw in pack.draws if draw.rarity_odds), ())
        if odds:
            labels = {'Diamond': '85+ Diamond', 'Gold': '80+ Gold or better', 'Silver': '75+ Silver or better'}
            description += ' Odds: ' + ', '.join(f'1:{ratio} {labels[tier]}' for tier, ratio in odds) + '.'
        return description
    first = pack.draws[0]
    count = sum(draw.count for draw in pack.draws)
    if first.kind != 'Player':
        return f'{count} random {first.kind.lower()} items.'
    series = 'Live Series' if first.series == ('Live',) else first.series[0]
    description = f'{count} {series} players'
    if first.teams:
        description += f' from the {pack.name.split(" Live")[0]}'
    description += '.'
    for draw in pack.draws:
        if draw.rarity:
            distinct = ' distinct' if draw.count > 1 else ''
            players = 'player' if draw.count == 1 else 'players'
            description += f' Includes {draw.count}{distinct} guaranteed {draw.rarity} {players}.'
    if pack.legacy_chase:
        return description + ' 5% chance to pull Live Series Shohei Ohtani.'
    if rewards and not first.rarity:
        tiers = {card['rarity'] for card in rewards[0][0]}
        if tiers == {'Diamond'}:
            description += ' All are Diamond.'
        elif 'Diamond' in tiers:
            odds = 100 * PACK_WEIGHTS['Diamond'] / sum(PACK_WEIGHTS[tier] for tier in tiers)
            description += f' {odds:.2g}% Diamond chance per random player.'
    return description


def shop_picture_available(pack):
    if pack.source == 'update' or pack.featured_uuids:
        return pack.texture in shop_pack_art(UPDATE_DIR)['names']
    return os.path.isfile(os.path.join(LAYOUT.base, 'CROSS', 'LIVE', pack.texture + '.WEBP'))


def shop_bundle_available(bundle, imported=None):
    return all(shop_picture_available(SHOP_PACKS[pid]) and shop_reward_pools(SHOP_PACKS[pid], imported) is not None
               for pid in (SHOW_PACK, bundle.bonus))


def shop_product(parent, product_id, name, description, texture, cost):
    product = mini_node(parent, 'product', id=product_id, name=name, description=description,
                        texture_name=texture, cost=cost, display_cost=cost,
                        time_remaining=0, purchase_limit=0, purchase_limit_used=0,
                        purchase_limit_tab=0, quantity_remaining=2147483647, odds_valid=0)
    ET.SubElement(product, 'item_exclusives')
    return product


def shop_shelf(product_id=0):
    response = ET.Element('response')
    products = ET.SubElement(response, 'products')
    imported = imported_pack_cards()
    for pid, pack in SHOP_PACKS.items():
        if pack.cost <= 0 or (product_id and pid != product_id):
            continue
        if imported and pid in LEGACY_EVENT_PRODUCTS:
            continue
        if not shop_picture_available(pack):
            continue
        rewards = shop_reward_pools(pack, imported)
        if rewards is None:
            continue
        shop_product(products, pid, pack.name, shop_description(pack, rewards), pack.texture, pack.cost)
    for pid, bundle in SHOP_BUNDLES.items():
        if (not product_id or product_id == pid) and shop_bundle_available(bundle, imported):
            show, bonus = SHOP_PACKS[SHOW_PACK], SHOP_PACKS[bundle.bonus]
            description = f'Contains {bundle.count} The Show packs and 1 {bonus.name}.'
            description += f' Topper: {shop_description(bonus, None)}'
            shop_product(products, pid, bundle.name, description, bundle.texture, bundle.count * show.cost)
    choices = [pack for pid, pack in choice_pack_products().items()
               if pack['cost'] > 0 and (not product_id or pid == product_id)]
    if choices:
        faces = shop_pack_art(UPDATE_DIR)['names']
        options = {item for pack in choices for item in choice_pack_options(pack)}
        available = choice_card_catalogue(options)
        for pack in choices:
            if pack['texture'] in faces and choice_pack_options(pack) <= available.keys():
                shop_product(products, pack['id'], pack['name'], pack['description'], pack['texture'],
                             pack['cost']).set('item_type_id', '6')
    return ET.tostring(response, encoding='unicode')


PACK_CONTENT_ROWS = 80      # in one answer: the largest one the game is known to take has 148 KB, a card has 1.6


def shop_owned_packs(shop):
    response = ET.Element('response')
    items = ET.SubElement(response, 'items')
    descriptions, contents, room = {}, {}, PACK_CONTENT_ROWS
    choices = choice_pack_products()
    for item_id, product_id in shop.get('owned_packs', {}).items():
        choice = choices.get(product_id)
        if choice is not None:
            texture = choice['texture'] if choice['texture'] in shop_pack_art(UPDATE_DIR)['names'] else 'PACK_THESHOW'
            if product_id not in descriptions:
                descriptions[product_id] = reward_choice_description(choice)
                rows = [affinity_inventory_face(card) if card.get('inventory_kind') else program_card_item(card, 1)
                        for card in program_choice_preview(product_id)]
                contents[product_id] = [row for row in rows if row is not None]
            item = mini_node(items, 'item', id=item_id, item_id=item_id, type_id=6, quantity=1,
                             rarity_id=RARITY_ID['Diamond'], anim_index=0, item_draft_pack_id=item_id,
                             name=choice['name'], texture_name=texture, description=descriptions[product_id],
                             odds_valid=0, no_sell=1, quantity_tab_index=0, is_live_set=0, captain=0,
                             captained=0, has_rank_change=0, in_squad=0, set_name='')
            # "Choice Pack Contents" (Triangle on the pack) lists these; the page asks for nothing else.
            exclusives = ET.SubElement(item, 'item_exclusives')
            if len(contents[product_id]) <= room:       # otherwise this pack lists nothing, as all did before
                room -= len(contents[product_id])
                for row in contents[product_id]:
                    row.tag = 'item_exclusive'
                    exclusives.append(row)
            continue
        pack = SHOP_PACKS.get(product_id)
        if pack is None:
            # From a newer version. It stays in the save, and the other packs stay visible.
            print(f'packs: pack {item_id} (number {product_id}) is not known to this version, kept in the save', flush=True)
            continue
        if product_id not in descriptions:
            descriptions[product_id] = shop_description(pack, shop_reward_pools(pack))
        item = ET.SubElement(
            items, 'item', id=item_id, item_id=item_id, type_id='4', quantity='1',
            rarity_id=str(max(RARITY_ID.get(draw.rarity or draw.minimum_rarity, 0) for draw in pack.draws)),
            anim_index='0', item_draft_pack_id='0', name=pack.name,
            texture_name=pack.texture if shop_picture_available(pack) else 'PACK_THESHOW',
            description=descriptions[product_id], odds_valid='0', no_sell='1', quantity_tab_index='0',
            is_live_set='0', captain='0', captained='0', has_rank_change='0', in_squad='0', set_name='',
        )
        ET.SubElement(item, 'item_exclusives')
    return ET.tostring(response, encoding='unicode')


def shop_item_pool(kind, inv):
    return [
        item for item in inv['catalogue'].get(kind, [])
        if (kind != 'Equipment' or _item_key(item.get('brand', '')) in inv['brands'])
        and (kind != 'Unlockable' or str(item.get('sub_category_id')) in {
            '10000', '10001', '10002', '10003', '10004', '10005', '10006', '10007', '10008'
        })
        and inventory_item(kind, item) is not None
    ]


def challenge_pool():
    inv = inventory_data()
    if 'challenge_pool' not in inv:
        registry = equip_registry()['equipment']
        groups = {tier: [] for tier in GEAR_ODDS}
        for row in ballplayer_models(inv):
            wearable = registry.get(row['uuid'])
            tier = row.get('rarity')
            if wearable and wearable.matched and tier in groups and wearable.slot < 4:
                groups[tier].append(row)
        # Don't issue a pack with missing odds or artwork.
        inv['challenge_pool'] = groups if all(groups.values()) and shop_picture_available(
            SHOP_PACKS[CHALLENGE_PACK]) else None
    return inv['challenge_pool']


def challenge_draw(state):
    groups = challenge_pool()
    if not groups:
        raise ShopRefusal('Equipment is unavailable. This pack remains owned.')
    owned = {r['uuid'] for r in ballplayer_owned(state) if r['quantity'] > 0}
    available = {tier: [row for row in rows if row['uuid'] not in owned] for tier, rows in groups.items()}
    tiers = [tier for tier in available if available[tier]] or list(GEAR_ODDS)
    tier = PACK_RANDOM.choices(tiers, weights=[GEAR_ODDS[t][0] for t in tiers])[0]
    if available[tier]:
        return [('Equipment', PACK_RANDOM.choice(available[tier]))], 0
    return [], GEAR_ODDS[tier][1]


def shop_reward_pools(pack, imported=None):
    pools = []
    featured = ()
    if pack.featured_uuids:
        featured = pack_featured_cards(pack, imported_pack_cards() if imported is None else imported)
        if featured is None:
            return None
    aliases = {'CWS': 'CHW', 'WSH': 'WAS'}
    for draw in pack.draws:
        if draw.kind == 'Player':
            pool = [
                card for card in all_cards()
                if card.get('series') in draw.series and card['rarity'] in PACK_WEIGHTS
                and card['roster_player_id'] > 0 and card['team_id'] >= 0 and card['display_position'] in FIELD_NUMBER
                and (not draw.rarity or card['rarity'] == draw.rarity)
                and (not draw.minimum_rarity or RARITY_ID[card['rarity']] >= RARITY_ID[draw.minimum_rarity])
                and (not draw.maximum_rarity or RARITY_ID[card['rarity']] <= RARITY_ID[draw.maximum_rarity])
                and (not draw.minimum_ovr or card['ovr'] >= draw.minimum_ovr)
                and (not draw.item_id or card['item_id'] == draw.item_id)
                and (not draw.teams or aliases.get(card.get('team_short_name'), card.get('team_short_name')) in draw.teams)
            ]
            if pack.legacy_chase:
                featured = tuple(c for c in pool if c['uuid'] in LIVE_OHTANI_UUIDS and c['rarity'] == 'Diamond')
                if not featured:
                    return None
                pool = [c for c in pool if c['uuid'] not in LIVE_OHTANI_UUIDS]
            if draw.rarity_odds:
                tiers = {card['rarity'] for card in pool}
                advertised = {tier for tier, _ in draw.rarity_odds}
                if advertised - tiers or (draw.rarity_odds[-1][1] != 1 and not tiers - advertised):
                    return None
        elif draw.kind == 'Assorted':
            inv = inventory_data()
            pool = [(kind, item) for kind in ('Equipment', 'Unlockable', 'Perk') for item in shop_item_pool(kind, inv)]
        else:
            pool = shop_item_pool(draw.kind, inventory_data())
        if len(pool) < (draw.count if draw.rarity else 1):
            return None
        pools.append(pool)
    return pools, featured


def shop_draw_rewards(pack, pools, featured):
    rewards = []
    featured_chance = pack.featured_chance
    for draw, pool in zip(pack.draws, pools):
        if draw.kind == 'Assorted':
            rewards.extend(PACK_RANDOM.choices(pool, k=draw.count))
            continue
        if draw.rarity:
            selection = PACK_RANDOM.sample(pool, draw.count)
        elif draw.kind == 'Player':
            by_rarity = {}
            for card in pool:
                by_rarity.setdefault(card['rarity'], []).append(card)
            if draw.rarity_odds:
                roll = PACK_RANDOM.random()
                hit = next((tier for tier, ratio in draw.rarity_odds if roll < 1 / ratio), None)
                fallback = by_rarity.keys() - {tier for tier, _ in draw.rarity_odds}
                tiers = [hit] if hit else PACK_RANDOM.choices(
                    [tier for tier in by_rarity if tier in fallback],
                    [PACK_WEIGHTS[tier] for tier in by_rarity if tier in fallback], k=1)
                if featured:  # The featured card occupies part of the Diamond hit in a one-player Chase.
                    featured_chance = pack.featured_chance * draw.rarity_odds[0][1] if hit == 'Diamond' else 0
            else:
                tiers = PACK_RANDOM.choices(list(by_rarity), [PACK_WEIGHTS[r] for r in by_rarity], k=draw.count)
            selection = [PACK_RANDOM.choice(by_rarity[tier]) for tier in tiers]
        else:
            selection = PACK_RANDOM.choices(pool, k=draw.count)
        rewards.extend((draw.kind, item) for item in selection)
    if featured and (featured_chance == 1 or featured_chance and PACK_RANDOM.random() < featured_chance):
        card = featured[0] if len(featured) == 1 else PACK_RANDOM.choice(featured)
        rewards[pack.featured_slot] = ('Player', card)
    return rewards


def shop_purchase_receipt(receipt_id, item_type=4):
    return f'<response><purchase uuid="{receipt_id}" item_type_id="{item_type}"/></response>'


def save_shop_state(state, shop):
    # Keep a finite replay window. Consumed instance IDs are never reused, so an
    # expired open cannot grant cards again.
    for key in ('purchases', 'opened_packs'):
        receipts = shop.get(key)
        if receipts is not None:
            while len(receipts) > SHOP_RECEIPT_WINDOW:
                del receipts[next(iter(receipts))]
    return save_state(state)


def grant_owned_pack(shop, product_id):
    item_id = shop.get('next_pack_id', 610001)
    shop['next_pack_id'] = item_id + 1
    shop.setdefault('owned_packs', {})[str(item_id)] = product_id
    return item_id


def grant_shop_bundle(shop, bundle):
    for _ in range(bundle.count):
        grant_owned_pack(shop, SHOW_PACK)
    grant_owned_pack(shop, bundle.bonus)


def shop_buy(state, shop, query):
    pid = shop_number(query, 'product_id')
    pack = SHOP_PACKS.get(pid)
    bundle = SHOP_BUNDLES.get(pid)
    choice = None if pack or bundle else choice_pack_products().get(pid)
    if bundle:
        cost = bundle.count * SHOP_PACKS[SHOW_PACK].cost
    else:
        cost = pack.cost if pack else choice['cost'] if choice else 0
    if cost <= 0 or (pid in LEGACY_EVENT_PRODUCTS and imported_pack_cards()):
        raise ShopRefusal('That pack is unavailable on the local server.')
    if shop_number(query, 'quantity') != 1:
        raise ShopRefusal('Buy one pack at a time.')
    profile = state.setdefault('profile', {})
    balance = profile.get('stubs', 0)
    if balance < cost:
        raise ShopRefusal('Not enough Stubs for this pack. Play games to earn Stubs.')
    if bundle:
        available = shop_bundle_available(bundle)
    elif choice:
        options = choice_pack_options(choice)
        available = (choice['texture'] in shop_pack_art(UPDATE_DIR)['names']
                     and options <= choice_card_catalogue(options).keys())
    else:
        available = shop_picture_available(pack) and shop_reward_pools(pack) is not None
    if not available:
        raise ShopRefusal('That pack is unavailable with the local catalogue or pack art.')
    receipt_id = str(uuid4())
    if bundle:
        grant_shop_bundle(shop, bundle)
    else:
        grant_owned_pack(shop, pid)
    shop.setdefault('purchases', {})[receipt_id] = 6 if choice else None
    profile['stubs'] = balance - cost
    save_shop_state(state, shop)
    return shop_purchase_receipt(receipt_id, 6 if choice else 4)


def shop_revealed_card(card, quantity, *, is_new):
    pos = FIELD_NUMBER[card['display_position']]
    special = card if card.get('imported_special') else {}
    return '<item %s/>' % card_attrs(
        card, type_id=0, quantity=quantity, is_new=int(is_new), position=pos,
        anim_index=0, no_sell=1, quick_sell_value=0, marketplace_best_buy=0, quantity_tab_index=0,
        legend=0, series_year=special.get('series_year') or 2023,
        series_name='Live Series' if card['series'] == 'Live' else card['series'],
        long_position=card['display_position'],
        league_logo='', series_texture_name=special.get('series_texture_name') or '',
        has_augment=0, has_matchup=0, has_rank_change=0,
        sequence=0, seq_level=0, stars=0, new_rank=card['ovr'], in_squad=0,
        **{'captain': 0, 'captained': 0, **captain_flags(card)}, is_live_set=0, set_name=special.get('set_name') or '',
        **compare_attrs(card, pos), **squad_card_text(card, pos),
    )


def shop_open(state, shop, query):
    item_id = str(shop_number(query, 'item_id'))
    opened = shop.get('opened_packs', {})
    if item_id in opened:
        return opened[item_id]
    owned = shop.get('owned_packs', {})
    if item_id not in owned:
        raise ShopRefusal('That pack is not in your inventory.')
    if owned[item_id] in choice_pack_products():
        raise ShopRefusal('Open that choice pack from the choice screen.')
    pack = SHOP_PACKS[owned[item_id]]
    bonus = 0
    challenge = owned[item_id] == CHALLENGE_PACK
    if challenge:
        before = copy.deepcopy(state)
        draws, bonus = challenge_draw(state)
    else:
        pack_pools = shop_reward_pools(pack)
        if pack_pools is None:
            raise ShopRefusal('The local reward pool for this pack is unavailable.')
        draws = shop_draw_rewards(pack, *pack_pools)
    gained = Counter((kind, item['uuid']) for kind, item in draws)
    old_quantities = {}
    for kind in {kind for kind, _ in draws}:
        if challenge:
            owned_rows = ballplayer_owned(state)
        else:
            owned_rows = cards(state) if kind == 'Player' else owned_inventory_rows(kind, state)
        old_quantities.update({(kind, item['uuid']): item['quantity'] for item in owned_rows})
    rows = []
    for kind, item in draws:
        key = (kind, item['uuid'])
        previous = old_quantities.get(key, 0)
        quantity = previous + gained[key]
        if kind == 'Player':
            row = shop_revealed_card(item, quantity, is_new=not previous)
        else:
            art = {}
            if challenge:
                art['texture_name'] = equipment_faces()['choices'][item['uuid']][0]
            row = inventory_item(kind, item, quantity=quantity, is_new=int(not previous), **art,
                                 no_sell=1, quick_sell_value=0, marketplace_best_buy=0, anim_index=0,
                                 quantity_tab_index=0, set_name='', position=0, role=0,
                                 roster_player_id=0, team_id=0, rank=0, original_rank=0,
                                 series_year=0, legend=0)
        rows.append(row)
    reply = '<response><items>%s</items></response>' % ''.join(rows)
    if bonus:
        profile = state.setdefault('profile', {})
        profile['stubs'] = profile.get('stubs', 0) + bonus
        reply = f'<response><items earned_stubs="{bonus}"/></response>'
    for (kind, card_id), count in gained.items():
        if kind == 'Player':
            gains = shop.setdefault('gained_cards', {})
        elif challenge:
            gains = shop.setdefault('ballplayer_items', {})
        else:
            gains = shop.setdefault('gained_items', {}).setdefault(kind, {})
        gains[card_id] = gains.get(card_id, 0) + count
    del owned[item_id]
    # A recent repeat returns the exact same reveal without adding ownership again.
    shop.setdefault('opened_packs', {})[item_id] = reply
    if not save_shop_state(state, shop) and challenge:
        progress_file.progress(STATE_FILE).take_back(before)
        raise ShopRefusal('Equipment could not be saved. Please try again.')
    return reply


def choice_draft_xml(state, rounds, previous, catalogue, round_index):
    complete = round_index == len(rounds)
    response = ET.Element('response')
    draft = mini_node(response, 'draft', round_current=min(round_index + 1, len(rounds)), round_total=len(rounds),
                      picks_total=0 if complete else rounds[round_index]['picks'])
    current = ET.SubElement(draft, 'picks_current')
    awarded = ET.SubElement(draft, 'picks_previous')
    kinds = {row.get('inventory_kind') for row in catalogue.values()}
    quantities = {card['uuid']: card['quantity'] for card in cards(state)} if None in kinds else {}
    for kind in kinds - {None}:
        quantities.update((row['uuid'], row['quantity']) for row in owned_inventory_rows(kind, state))
    pending = Counter(previous)

    def add(parent, item_id, n, selected):
        entry = catalogue[item_id]
        kind = entry.get('inventory_kind')
        quantity = quantities.get(entry['uuid'], 0)
        if kind:
            row = affinity_inventory_face(entry, quantity=quantity + n, is_new=int(not quantity))
        else:
            row = ET.fromstring(shop_revealed_card(entry, quantity + n, is_new=not quantity))
        row.set('pick_index', str(int(selected)))
        row.set('slot_type_name', row.get('slot_type_name') or kind or 'Player')
        parent.append(row)

    if not complete:
        for item_id in rounds[round_index]['options']:
            add(current, item_id, pending[item_id], False)
    for item_id in previous:
        add(awarded, item_id, pending[item_id], True)
    return mini_xml(response)


def choice_offer_grew(product, draft):
    """An offer that was seen stays as it was. The one exception: nothing is picked yet, and cards the pack names have
    been imported since."""
    if (product is None or 'rounds' not in draft or draft['receipts'] or 'inventory_rounds' in product
            or product.get('ranked_bats') or product.get('event_local')
            or product.get('br_picks') and not product.get('recorded_rewind')):
        return False
    try:
        rounds, _ = choice_pack_offer(product)
    except ShopRefusal:
        return False
    seen, now = ({item for row in offer for item in row['options']} for offer in (draft['rounds'], rounds))
    return seen < now


def shop_choice_open(state, shop, query):
    item_id = str(shop_number(query, 'item_id'))
    drafts = shop.get('choice_drafts', {})
    product = choice_pack_products().get(shop.get('owned_packs', {}).get(item_id))
    if item_id in drafts and not choice_offer_grew(product, drafts[item_id]):
        saved = drafts[item_id]
        return saved['open_reply'] if 'rounds' in saved else saved['receipts'][-1]['reply']
    if product is None:
        raise ShopRefusal('That choice pack is not in your inventory.')
    rounds, catalogue = choice_pack_offer(product)
    reply = choice_draft_xml(state, rounds, [], catalogue, 0)
    draft = {'rounds': rounds, 'receipts': [], 'open_reply': reply}
    if product.get('event_local'):
        draft['allow_live'] = True
    if product.get('br_picks'):
        draft['br_cards'] = {str(item): row['uuid'] for item, row in catalogue.items()}
    if 'inventory_rounds' in product or product.get('ranked_bats'):
        draft['inventory'] = {str(item): (row['inventory_kind'], row['uuid'])
                              for item, row in catalogue.items()}
    shop.setdefault('choice_drafts', {})[item_id] = draft
    save_shop_state(state, shop)
    return reply


def shop_choice_submit(state, shop, query):
    item_id = str(shop_number(query, 'item_draft_pack_id'))
    round_index = shop_number(query, 'current_round')  # Native reply reader subtracts 1 from round_current.
    raw = query.get('item_pick_ids')
    if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{1,10}(?:,[0-9]{1,10}){0,11}', raw):
        raise ShopRefusal('The choice pack needs a comma-separated list of selected cards.')
    picked = sorted(map(int, raw.split(',')))
    draft = shop.get('choice_drafts', {}).get(item_id)
    if draft is None:
        raise ShopRefusal('Open this choice pack before submitting picks.')
    receipts = draft['receipts']
    if round_index < len(receipts):
        receipt = receipts[round_index]
        if picked == receipt['picks']:
            return receipt['reply']
        raise ShopRefusal('Picks for that round have already been saved.')
    rounds = draft.get('rounds')
    owned = shop.get('owned_packs', {})
    if item_id not in owned or not rounds or round_index != len(receipts):
        raise ShopRefusal('Select cards for the current round of your choice pack.')
    options = rounds[round_index]['options']
    if len(picked) != rounds[round_index]['picks'] or len(set(picked)) != len(picked) or not set(picked) <= set(options):
        raise ShopRefusal('Choose the required number of distinct cards offered in this round.')
    # Retain the offer order for display. Receipt comparison accepts any ordering of the same picks.
    selected = [item for receipt in receipts for item in receipt['selected']]
    round_picks = [item for item in options if item in picked]
    selected.extend(round_picks)
    next_round = round_index + 1
    required = set(selected)
    complete = next_round == len(rounds)
    if not complete:
        required.update(rounds[next_round]['options'])
    if 'inventory' in draft:
        catalogue = {}
        entries = draft['inventory']
        uuids = {(kind, uuid): item for item in required if str(item) in entries
                 for kind, uuid in [entries[str(item)]]}
        for kind in {kind for kind, _ in uuids}:
            for entry in inventory_data()['catalogue'].get(kind, ()):
                item = uuids.get((kind, entry['uuid']))
                if item is not None:
                    row = dict(entry, inventory_kind=kind, item_id=item)
                    if affinity_inventory_face(row) is not None:
                        catalogue[item] = row
    elif 'br_cards' in draft:
        pinned = draft['br_cards']
        catalogue = {item: card for item, card in br_cards().items()
                     if item in required and pinned.get(str(item)) == card['uuid']}
    else:
        # Older drafts keep the Live cards already shown in their persisted offer.
        catalogue = choice_card_catalogue(required, allow_live=draft.get('allow_live', False))
    if not required <= catalogue.keys():
        raise ShopRefusal('Install the required card catalogue and art to continue this choice pack.')
    # Both open and submit use 0xe5b0f0. At completion, 0xe5bd20 tests
    # picks_total == 0 and the completed screen draws picks_previous.
    reply = choice_draft_xml(state, rounds, selected, catalogue, next_round)
    receipts.append({'picks': picked, 'selected': round_picks, 'reply': reply})
    if complete:
        for card_id, count in Counter(selected).items():
            item = catalogue[card_id]
            if item.get('inventory_kind'):
                grant_affinity_inventory(state, item, count)
            else:
                grant_card_copies(state, item, count)
        del owned[item_id]
        shop['choice_drafts'][item_id] = {'receipts': receipts}
    else:
        draft['open_reply'] = reply
    save_shop_state(state, shop)
    return reply


def shop_reply(name, params):
    if name == 'show_shop_product.view_platform_products':
        return envelope('<response><products/><redeemables/></response>'), 'made'
    if name == 'inventory.check_for_rewards':
        if CHALLENGE_DISPLAY.get():
            response = ET.Element('response')
            fields = program_pack_fields(CHALLENGE_PACK)
            fields.update(quantity=CHALLENGE_DISPLAY.get()[0], position=0, role=0,
                          marketplace_best_buy=0, quick_sell_value=0)
            mini_node(ET.SubElement(response, 'items'), 'item', **fields)
            return envelope(mini_xml(response)), 'made'
        return envelope('<response><items/></response>'), 'made'
    # A new player's first game puts the Open Packs screen into the game's new-player flow, where it
    # asks through arena_tutorial.*. The packs are the same ones: answered empty, the screen showed
    # no pack although one was owned.
    if name in ('inventory.view_packs', 'arena_tutorial.inventory.view_packs'):
        return envelope(shop_owned_packs(load_state().get('pack_shop', {}))), 'made'
    if name == 'inventory.quick_sell':
        return envelope(status=1, message='This inventory action is unavailable on the local server.'), 'refused'
    if not (name.startswith('show_shop_product.')
            or name in ('inventory.open_pack', 'arena_tutorial.inventory.open_pack',
                        'inventory.draft_pack_open', 'inventory.draft_pack_submit_picks')):
        return None
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            raise ShopRefusal('Invalid pack request.')
        state = load_state()
        shop = state.setdefault('pack_shop', {})
        if name == 'show_shop_product.view':
            if query.get('filter') == 'STUBS':
                return envelope('<response><products/></response>'), 'made'
            if query.get('filter', 'PACKS') != 'PACKS':
                raise ShopRefusal(EARN_STUBS_TEXT)
            product_id = shop_number(query, 'filter_id') if 'filter_id' in query else 0
            inner = shop_shelf(product_id)
        elif name == 'show_shop_product.buy':
            inner = shop_buy(state, shop, query)
        elif name in ('inventory.open_pack', 'arena_tutorial.inventory.open_pack'):
            inner = shop_open(state, shop, query)
        elif name == 'inventory.draft_pack_open':
            inner = shop_choice_open(state, shop, query)
        elif name == 'inventory.draft_pack_submit_picks':
            inner = shop_choice_submit(state, shop, query)
        elif name == 'show_shop_product.purchase_complete':
            receipt_id = query.get('purchase_uuid')
            if not isinstance(receipt_id, str) or receipt_id not in shop.get('purchases', {}):
                raise ShopRefusal(EARN_STUBS_TEXT)
            inner = shop_purchase_receipt(receipt_id, shop['purchases'][receipt_id] or 4)
        elif name == 'show_shop_product.redeem_all':
            # Sign-in checks for pending platform grants. Local packs are credited during buy.
            inner = '<response><purchases/></response>'
        elif name == 'show_shop_product.redeem':
            raise ShopRefusal('Platform entitlements cannot be redeemed on the local server.')
        else:
            raise ShopRefusal('This shop request is unavailable on the local server.')
        return envelope(inner), 'made'
    except ShopRefusal as error:
        return envelope(status=1, message=escape_mini_attr(error)), 'refused'
    except OSError:
        return envelope(status=1, message='The local pack request could not be saved or read.'), 'refused'



# ---------------------------------------------------------------- Player exchanges
EXCHANGE_GROUP_ID = 720001
# Group Select has four compiled slots, each bound to the matching vector index.
EXCHANGE_GROUPS = {
    EXCHANGE_GROUP_ID: ('Players', 'EXCHANGE_PLAYERS'),
    720002: ('BATTLE ROYALE', 'EXCHANGE_BR'),
    720003: ('MY BALLPLAYER', 'EXCHANGE_BALLPLAYER'),
    720004: ('ITEMS', 'EXCHANGE_ITEMS'),
}
EXCHANGE_PAGE_SIZE = 24
EXCHANGE_DESCRIPTION = 'description_aaaa819e____'  # script hash 0xf96c6a13
EXCHANGE_SHOW_POINTS = 'show_feed_value_aaadajazg_x_'  # ItemCard visibility, script hash 0xc370616d
EXCHANGE_LIMIT_TAB = 'repeat_limit_tab_aaaa6iaa__y8'  # script hash 0x80706642
EXCHANGE_REPEAT_COUNT = 'repeats_afaaa8tty_98'  # script hash 0xea102f17
EXCHANGE_OVR_VALUES = {
    61: 106, 62: 128, 63: 156, 64: 191, 66: 285, 67: 349, 69: 528,
    72: 997, 73: 1238, 76: 2404, 77: 3013, 79: 4775, 80: 6037,
    83: 12425, 84: 15909, 90: 75926,
}


def exchange_value(ovr):
    if ovr <= 60:
        return 100
    if ovr >= 92:
        return 100000
    if ovr in EXCHANGE_OVR_VALUES:
        return EXCHANGE_OVR_VALUES[ovr]
    t = ovr - 75
    return min(100000, max(100, round(math.exp(7.55991802 + 0.222300533 * t
                                             + 0.00129263993 * t**2 + 0.0000151926318 * t**3))))


class ExchangeRefusal(ValueError):
    pass


class ProgramExchange(NamedTuple):
    target: int
    description: str
    program: AffinityTrack | dict
    tier: int = 0
    set_name: str = ''

    def matches(self, card):
        if self.set_name:
            return card.get('set_name') == self.set_name
        return card.get('team_id') in affinity_division_clubs(self.program.division)


def program_exchange_rule(mission_id):
    content = active_title_content()
    track_index, tier = divmod(mission_id - AFFINITY_EXCHANGE_BASE, len(AFFINITY_EXCHANGE_ROMANS))
    if 0 <= track_index < AFFINITY_PROGRAM_COUNT:
        track = (content.team_affinity or {}).get(AFFINITY_PROGRAM_BASE + track_index)
        if track and (tasks := track.groups.get('Exchanges')):
            task = tasks[tier]
            return ProgramExchange(task.target, task.description, track, tier)
    mission = content.missions.get(mission_id)
    if mission and mission['evaluator'] == 'set_exchange':
        program = next(program for program in content.programs.values()
                       if any(goal['mission_id'] == mission_id
                              for stage in program['stages'] for goal in stage['goals']))
        return ProgramExchange(mission['target'], mission['description'], program, set_name=mission['set_name'])
    return None


def program_exchange_goal(group, mission_id, name, description, target, progress, tickets, *, complete=False):
    row = mini_node(group, 'goal', id=mission_id, type=2, type_tab=0, mode_name='Exchanges',
                    name=name, description=description, is_complete=int(complete or progress >= target),
                    tickets=tickets, progress_current=progress, progress_max=target,
                    mission_criteria_id=2, preview_count=0, stat='Exchange Value')
    ET.SubElement(row, 'items')


def add_set_exchange_goals(stage, program, saved, goals, missions):
    points, _ = authored_program_status(program, saved, missions)
    capped = points >= program['total_points']
    group = mini_node(stage, 'goals', id=goals[0]['mission_id'], name='OPTIONAL: Exchange',
                      description=missions[goals[0]['mission_id']]['description'],
                      type=2, type_tab=0, is_group=1, is_complete=1, tickets=0, mode_name='Exchanges')
    for goal in goals:
        mid = goal['mission_id']
        mission = missions[mid]
        progress = min(mission['target'], mission_count(saved.get('units'), str(mid)))
        complete = capped or progress >= mission['target']
        if not complete:
            group.set('is_complete', '0')
        program_exchange_goal(group, mid, mission['name'], mission['description'], mission['target'],
                              progress, goal['points'], complete=complete)


def affinity_exchange_position(points, tasks):
    laps, remainder = divmod(points, sum(task.target for task in tasks))
    earned = laps * sum(task.ta for task in tasks)
    for tier, task in enumerate(tasks):
        if remainder < task.target:
            return tier, remainder, earned
        remainder -= task.target
        earned += task.ta


def program_exchange_progress(state, mission_id, rule):
    if rule.set_name:
        program = rule.program
        saved = authored_program_state(state.get('profile', {}), program)
        progress = min(rule.target, mission_count(saved.get('units'), str(mission_id)))
        points, _ = authored_program_status(program, saved, active_title_content().missions)
        return progress, progress < rule.target and points < program['total_points']
    track = rule.program
    saved = seasonal_affinity_saved(state, track)
    tier, progress, _ = affinity_exchange_position(mission_count(saved, 'exchange_points'),
                                                  track.groups['Exchanges'])
    return (rule.target if rule.tier < tier else progress if rule.tier == tier else 0), rule.tier >= tier


class ExchangeRule(NamedTuple):
    rarity: str
    reward_rarity: str
    points: int
    target: int
    pack_id: int

    @property
    def description(self):
        return f'Exchange {self.rarity} Players and Receive a {self.reward_rarity} Player Pack'


# Tier values and the last two targets are local. Every feed visit opens a reusable tier.
EXCHANGE_RULES = {
    720101: ExchangeRule('Common', 'Bronze', 100, 250, 510060),
    720102: ExchangeRule('Bronze', 'Silver', 150, 400, 510061),
    720103: ExchangeRule('Silver', 'Gold', 200, 550, 510062),
}


def exchange_reward_available(rule):
    pack = SHOP_PACKS[rule.pack_id]
    return shop_picture_available(pack) and shop_reward_pools(pack) is not None


def exchange_groups():
    response = ET.Element('response')
    groups = ET.SubElement(response, 'mission_groups')
    for group_id, (name, texture) in EXCHANGE_GROUPS.items():
        mini_node(groups, 'mission_group', id=group_id, name=name, texture_name=texture)
    return mini_xml(response)


def exchange_missions(group_id):
    response = ET.Element('response')
    missions = ET.SubElement(response, 'missions')
    if group_id != EXCHANGE_GROUP_ID:
        name, _ = EXCHANGE_GROUPS[group_id]
        notice = mini_node(missions, 'mission', id=group_id, name='Nothing to exchange yet',
                           description=f'{name} exchanges are unavailable on the local server.',
                           criteria_id=0, is_complete='true', time_remaining=0, repeatable_tab=0,
                           **{EXCHANGE_LIMIT_TAB: 0, EXCHANGE_REPEAT_COUNT: 0})
        # The extras layout takes a zero-row vector and has no item preview.
        ET.SubElement(mini_node(notice, 'reward', display_index=3), 'extras')
        return mini_xml(response)
    for mission_id, rule in EXCHANGE_RULES.items():
        if not exchange_reward_available(rule):
            continue
        name = f'Exchange^n^{rule.rarity} Players for a {rule.reward_rarity} Player'
        mission = mini_node(missions, 'mission', id=mission_id, name=name, description=rule.description,
                            criteria_id=2, is_complete='false',
                            time_remaining=0, repeatable_tab=0,
                            **{EXCHANGE_LIMIT_TAB: 0, EXCHANGE_REPEAT_COUNT: 0})
        reward = mini_node(mission, 'reward', display_index=0)
        preview = mini_node(reward, 'item', **program_pack_fields(rule.pack_id),
                            quantity_tab_index=0, in_squad=0, has_rank_change=0)
        ET.SubElement(preview, 'item_exclusives')
        ET.SubElement(reward, 'extras')
    return mini_xml(response)


def exchange_card_number(value):
    text = str(value)
    return int(text) if re.fullmatch(r'[0-9]{1,10}', text) else 0


def regular_squad_cards(state):
    used = {exchange_card_number(item) for item in squad_ids(state.get('squad') or default_squad(cards(state)))}
    used.update(exchange_card_number(item) for item in squad_ids(state.get('unlocked_squad') or {}))
    for roster in saved_squads(state).inactive_rosters():
        used.update(squad_ids(roster))
    return used


def exchange_protected_cards(state, *, program=False):
    protected = regular_squad_cards(state)

    def visit(node):
        if isinstance(node, dict):
            protected.update(exchange_card_number(slot[0]) for slot in node.get('lineup', ())
                             if isinstance(slot, (list, tuple)) and slot)
            for name in ('bench', 'starters', 'relief', 'rotation', 'bullpen'):
                protected.update(exchange_card_number(card) for card in node.get(name, ())
                                 if isinstance(card, (int, str)))
            # Showdown saves player offers alongside the assembled squad.
            for entry in node.get('draft', ()):
                if isinstance(entry, dict) and entry.get('group') != 'perk':
                    protected.update(exchange_card_number(card) for card in entry.get('offers', ()))
            for key, child in node.items():
                if key != 'unlocked_squad':
                    visit(child)
        elif isinstance(node, (tuple, list)):
            for child in node:
                visit(child)

    if program and not active_saved_squad(state):
        visit(default_squad(playable_cards(state)))
    for key in ('mini_season', 'mini_season_archive', 'conquest', 'showdown'):
        visit(state.get(key))
    return protected


def event_squad_cards(state):
    """Cards in the saved Events squads. Matchmaking checks them against the inventory."""
    ids = set()
    for saved in state.get('h2h', {}).get(EVENT_MODE, {}).values():
        squad = saved.get('squad') if isinstance(saved, dict) else None
        if isinstance(squad, dict):
            ids.update(slot[0] for slot in squad.get('lineup', ()))
            for group in ('bench', 'starters', 'relief'):
                ids.update(squad.get(group, ()))
    return ids


def exchange_reserved_uuids(state):
    """Editions that keep one copy: collection locks and cards in a saved Events squad."""
    in_events = event_squad_cards(state)
    return collection_locked_uuids(state) | {card['uuid'] for card in cards(state) if card['item_id'] in in_events}


def exchange_spare(card, locked=()):
    # The research collection keeps one copy of every card; with cards from the game folder a
    # player can trade any card that is not in a squad, as in the original game.
    reserve = CARD_SOURCE != 'disc' or card['uuid'] in locked
    return card['quantity'] - int(reserve)


def exchange_eligible(state, rule):
    protected = exchange_protected_cards(state)
    locked = exchange_reserved_uuids(state)
    return {card['item_id']: card for card in cards(state)
            if card['rarity'] == rule.rarity and exchange_spare(card, locked) > 0
            and card['item_id'] not in protected and card['display_position'] in FIELD_NUMBER}


def exchange_progress(state, mission_id, rule):
    """The points already traded in towards the goal. One more card is always needed to finish."""
    return min(mission_count(state.get('exchanges', {}).get('progress', {}), str(mission_id)), rule.target - 1)


def exchange_feed(state, mission_id, page):
    rule = EXCHANGE_RULES.get(mission_id)
    available = rule and exchange_reward_available(rule)
    eligible = list(exchange_eligible(state, rule).values()) if available else []
    pages = max(1, -(-len(eligible) // EXCHANGE_PAGE_SIZE))
    page = min(pages, max(1, page))
    start = (page - 1) * EXCHANGE_PAGE_SIZE
    visible = eligible[start:start + EXCHANGE_PAGE_SIZE]
    description = rule.description if rule else 'Exchange unavailable'
    target = rule.target if rule else 1
    items = []
    locked = exchange_reserved_uuids(state)
    for card in visible:
        row = ET.fromstring(shop_revealed_card(card, exchange_spare(card, locked), is_new=False))
        row.set('feed_value', str(rule.points))
        row.set(EXCHANGE_SHOW_POINTS, '1')
        row.set('is_feed', '0')
        items.append(row)
    response = ET.Element('response')
    feed = mini_node(response, 'feed', page=page, total_pages=pages)
    mini_node(feed, 'mission', id=mission_id, display_type=0, max_progress=target,
              current_progress=exchange_progress(state, mission_id, rule) if rule else 0, description=description,
              **{EXCHANGE_DESCRIPTION: description})
    mini_node(feed, 'items', count=len(visible), total=len(eligible)).extend(items)
    reply = mini_xml(response)
    exchange = state.get('exchanges', {})
    completed = exchange.get('completed', {})
    key = str(mission_id)
    if key in completed:
        # Receipts from the one-time implementation represent one prior completion.
        exchange.setdefault('completion_counts', {}).setdefault(key, 1)
        del completed[key]
        save_state(state)
    if key in exchange.get('partial', {}):
        del exchange['partial'][key]
        save_state(state)
    return reply


def exchange_selection(query):
    ids = query.get('item_ids')
    qtys = query.get('item_qtys')
    if not isinstance(ids, str) or not isinstance(qtys, str):
        return None
    ids = ids.removesuffix(',').split(',')
    qtys = qtys.removesuffix(',').split(',')
    if not 1 <= len(ids) == len(qtys) <= 99:
        return None
    rows = sorted([exchange_card_number(i), exchange_card_number(q)] for i, q in zip(ids, qtys))
    if len({i for i, _ in rows}) != len(rows) or any(not i or not qty for i, qty in rows):
        return None
    return rows


def program_exchange_cards(rule):
    return {card['item_id']: card for card in all_cards()
            if card['display_position'] in FIELD_NUMBER and rule.matches(card)}


def program_exchange_inventory(state):
    # The development snapshot can supply a simulated copy of each card.
    owned = {card['uuid']: card['quantity'] - int(card.get('simulated_ownership', False))
             for card in cards(state)}
    protected = exchange_protected_cards(state, program=True) | event_squad_cards(state)
    return owned, protected, collection_locked_uuids(state)


def program_exchange_feed(state, mission_id, rule, page):
    progress, available = program_exchange_progress(state, mission_id, rule)
    owned, protected, locked = program_exchange_inventory(state)
    # The real grid lists the cards the player has (recording 2026-11-26_20-40-09: duplicate badges,
    # no empty tiles); cards lent by Unlock all cards and cards never pulled are left out.
    eligible = sorted((card for card in program_exchange_cards(rule).values() if owned.get(card['uuid'], 0) > 0),
                      key=lambda card: (exchange_value(card['ovr']), card['item_id']))
    pages = max(1, -(-len(eligible) // EXCHANGE_PAGE_SIZE))
    opening = page <= 1
    page = min(pages, max(1, page))
    start = (page - 1) * EXCHANGE_PAGE_SIZE
    visible = eligible[start:start + EXCHANGE_PAGE_SIZE]
    response = ET.Element('response')
    feed = mini_node(response, 'feed', page=page, total_pages=pages)
    mini_node(feed, 'mission', id=mission_id, display_type=0, max_progress=rule.target,
              current_progress=progress, description=rule.description,
              **{EXCHANGE_DESCRIPTION: rule.description})
    items = mini_node(feed, 'items', count=len(visible), total=len(eligible))
    for card in visible:
        uuid, item = card['uuid'], card['item_id']
        reserve = uuid in locked or item in protected
        quantity = max(0, owned.get(uuid, 0) - reserve)
        row = ET.fromstring(shop_revealed_card(card, quantity, is_new=False))
        row.attrib.update(feed_value=str(exchange_value(card['ovr'])), is_feed='0',
                          no_sell=str(int(uuid in locked)), set_name=card.get('set_name') or '',
                          **{EXCHANGE_SHOW_POINTS: '1'})
        items.append(row)
    reply = mini_xml(response)
    receipts = state.get('exchanges', {}).get('program_receipts', {})
    key = str(mission_id)
    if available and opening and key in receipts:
        # A new first page is the same transaction boundary used by Collect's
        # repeatable missions. Paging past page one and advancing another tier
        # leave the original mission's receipt intact.
        del receipts[key]
        save_state(state)
    return reply


def program_exchange_advance(state, mission_id, rule, query):
    selection = exchange_selection(query)
    if selection is None:
        raise ExchangeRefusal('Choose cards and valid quantities to exchange.')
    key = str(mission_id)
    receipt = state.get('exchanges', {}).get('program_receipts', {}).get(key)
    if receipt is not None:
        if receipt == selection:
            return True
        raise ExchangeRefusal('Reopen View Exchange to start another trade.')
    _, available = program_exchange_progress(state, mission_id, rule)
    if not available:
        raise ExchangeRefusal('This exchange is already complete.')
    eligible = program_exchange_cards(rule)
    owned, protected, locked = program_exchange_inventory(state)
    debits = Counter()
    points = 0
    for item, qty in selection:
        card = eligible.get(item)
        if card is None:
            raise ExchangeRefusal('That card is not eligible for this exchange.')
        uuid = card['uuid']
        count = owned.get(uuid, 0) - debits[uuid]
        if qty > count:
            raise ExchangeRefusal('You can only exchange real owned copies of that card.')
        if qty == count:
            if item in protected:
                raise ExchangeRefusal('You cannot exchange the last copy of a card in your squad.')
            if uuid in locked:
                raise ExchangeRefusal('That copy is locked in a collection.')
        debits[uuid] += qty
        points += qty * exchange_value(card['ovr'])
    if rule.set_name:
        settle_authored_programs(state, {key: points}, program_id=rule.program['id'])
    else:
        track = rule.program
        migrate_seasonal_affinity(state, active_title_content().team_affinity)
        affinity = state.setdefault('team_affinity', {})
        if track.revised:
            affinity['track_claim_revision'] = track.revised
        saved = affinity.setdefault('tracks', {}).setdefault(str(track.id), {})
        tasks = track.groups['Exchanges']
        previous = mission_count(saved, 'exchange_points')
        total = previous + points
        _, _, prior_ta = affinity_exchange_position(previous, tasks)
        _, _, total_ta = affinity_exchange_position(total, tasks)
        saved['exchange_points'] = total
        saved['points'] = mission_count(saved, 'points') + total_ta - prior_ta
        seasonal_affinity_grant(state, track, saved)
    exchange = state.setdefault('exchanges', {})
    spent = exchange.setdefault('spent_cards', {})
    for uuid, qty in debits.items():
        spent[uuid] = spent.get(uuid, 0) + qty
    exchange.setdefault('program_receipts', {})[key] = selection
    save_state(state)
    return True


def exchange_advance(state, mission_id, query):
    """Trade in the selected cards. True once the goal is reached: the game then says the exchange is complete.
    As in the original game, a smaller trade keeps its points for the next one. That returns False, and the game
    shows the new progress when it loads the page again after the trade."""
    selection = exchange_selection(query)
    if selection is None:
        return False
    exchange = state.setdefault('exchanges', {})
    completed = exchange.setdefault('completed', {})
    key = str(mission_id)
    if key in completed:
        return selection == completed[key]
    rule = EXCHANGE_RULES[mission_id]
    if not exchange_reward_available(rule):
        return False
    partial = exchange.setdefault('partial', {})
    if partial.get(key) == selection:
        return False        # the same request again, before the page was loaded: its cards are already traded
    points = exchange_progress(state, mission_id, rule) + sum(qty for _, qty in selection) * rule.points
    if points >= rule.target + rule.points:
        return False        # at least one card too many
    eligible = exchange_eligible(state, rule)
    locked = exchange_reserved_uuids(state)
    if any(i not in eligible or qty > exchange_spare(eligible[i], locked) for i, qty in selection):
        return False
    spent = exchange.setdefault('spent_cards', {})
    for i, qty in selection:
        card_id = eligible[i]['uuid']
        spent[card_id] = spent.get(card_id, 0) + qty
    if points < rule.target:
        exchange.setdefault('progress', {})[key] = points
        partial[key] = selection
        save_state(state)
        return False
    exchange.get('progress', {}).pop(key, None)
    partial.pop(key, None)
    completed[key] = selection
    counts = exchange.setdefault('completion_counts', {})
    counts[key] = counts.get(key, 0) + 1
    grant_owned_pack(state.setdefault('pack_shop', {}), rule.pack_id)
    save_state(state)
    return True


def exchange_reply(name, params):
    if name not in ('mission.view_groups', 'mission.view_group', 'mission.view_exchange', 'mission.advance'):
        return None
    q = params_of(params)
    if not isinstance(q, dict):
        return None
    if name == 'mission.view_groups' and q.get('mission_group_category') == 'exchange':
        return exchange_groups()
    if name == 'mission.view_group':
        group_id = exchange_card_number(q.get('mission_group_id'))
        if group_id in EXCHANGE_GROUPS:
            return exchange_missions(group_id)
    mission_id = exchange_card_number(q.get('mission_id'))
    if name == 'mission.view_exchange':
        state = load_state()
        page = exchange_card_number(q.get('page'))
        rule = program_exchange_rule(mission_id)
        if rule is not None:
            return program_exchange_feed(state, mission_id, rule, page)
        return exchange_feed(state, mission_id, page)
    if name == 'mission.advance':
        rule = program_exchange_rule(mission_id)
        if rule is not None:
            advanced = program_exchange_advance(load_state(), mission_id, rule, q)
        elif mission_id in EXCHANGE_RULES:
            advanced = exchange_advance(load_state(), mission_id, q)
        else:
            return None
        return '<response><advancement_results state_id="%d"/></response>' % int(advanced)
    return None


# ---------------------------------------------------------------- Conquest, Batter Up 1
# v1.00 fixed sprite grid and reply readers: reports/online/proposals/conquest.md.
# Only the active positions are saved. The other 360 still occupy words on the wire.
from contextvars import ContextVar

CQ_CHALLENGE = 101  # Save migration and the legacy default selection.
CQ_MINE, CQ_EMPTY = 30, 63
CQ_GRID_SIZE = 387
# Resident native grid, 19 MSB-first masks at 0x201a570. IDs enumerate row/column.
CQ_GRID_MASKS = (
    0x08000000, 0x3fc000c6, 0x1ffff0fb, 0x3ffffefe, 0x3ffffffe, 0x7ffffffe,
    0x7ffffffc, 0x7ffffff8, 0x3ffffff8, 0x3ffffff8, 0x3ffffff8, 0x3ffffff0,
    0x0ffffff0, 0x07ffffe0, 0x00ffffe0, 0x001fffe0, 0x000bcc70, 0x00038030, 0x00018010,
)
CQ_LEVELS = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')
CQ_NO_STORY = '<response><stories/></response>'
CQ_MUTATIONS = frozenset('attack_empty reinforce move skip_phase restart update_active fight sim'.split())
CQ_CHOOSER = ContextVar('conquest_chooser_eligibility', default=False)
CQ_STEAL_PICKER = ContextVar('conquest_steal_picker', default=False)


class ConquestGoal(NamedTuple):
    id: int
    description: str
    target: int
    stubs: int
    xp: int
    pack: int
    metric: str

class ConquestRefusal(ValueError):
    pass


@lru_cache(maxsize=1)
def conquest_grid():
    positions = [(x, y) for y, mask in enumerate(CQ_GRID_MASKS) for x in range(32)
                 if mask & (1 << (31 - x))]
    grid = {position: i for i, position in enumerate(positions)}
    neighbors = {}
    for (x, y), tile in grid.items():
        left = x + (y % 2) - 1
        around = ((x-1, y), (x+1, y), (left, y-1), (left+1, y-1),
                  (left, y+1), (left+1, y+1))
        neighbors[tile] = tuple(grid[p] for p in around if p in grid)
    return neighbors


def validate_conquest_content(rows, programs, invalid, *, multi_club=False):
    if not isinstance(rows, list) or not rows:
        raise invalid('conquest.json needs authored maps')
    grid = conquest_grid()
    if len(grid) != CQ_GRID_SIZE:
        raise invalid('native Conquest grid must contain 387 hexes')
    maps = {}
    fields = {'id', 'name', 'description', 'preview_texture', 'start', 'cells', 'goals', 'program_credit'}
    for row in rows:
        expanded = multi_club and isinstance(row, dict) and 'strongholds' in row
        layout_fields = {'strongholds', 'board_revision'} if expanded else {'enemy_stronghold', 'enemy_club', 'garrison'}
        if (not content_record(row, fields | layout_fields) or not content_positive(row['id']) or row['id'] in maps):
            raise invalid('conquest.json maps need complete fields and unique positive ids')
        label = f'conquest.json map {row["id"]}'
        if not all(content_text(row[field]) for field in ('name', 'description')):
            raise invalid(f'{label} needs an XML-safe name and description')
        if not isinstance(row['preview_texture'], str) or not re.fullmatch(r'[A-Z0-9_]+', row['preview_texture']):
            raise invalid(f'{label} preview_texture needs a bare texture key')
        revision = row.get('board_revision', 1)
        if not content_positive(revision):
            raise invalid(f'{label} needs a positive board revision')
        declarations = (row['strongholds'] if expanded
                        else [[row['enemy_stronghold'], row['enemy_club'], row['garrison']]])
        if not isinstance(declarations, list) or not 1 <= len(declarations) <= len(MLB_TEAMS):
            raise invalid(f'{label} needs defending strongholds')
        strongholds, clubs = {}, set()
        for entry in declarations:
            if not isinstance(entry, list) or len(entry) != 3 or any(type(value) is not int for value in entry):
                raise invalid(f'{label} stronghold needs integer hex id, club and garrison')
            capital, club, garrison = entry
            if capital not in grid or capital in strongholds or club in clubs or not 0 <= club < len(MLB_TEAMS):
                raise invalid(f'{label} strongholds need distinct active hexes and real enemy clubs')
            if not 1 <= garrison <= 127:
                raise invalid(f'{label} garrison must fit the seven-bit fan lane')
            strongholds[capital] = (club, garrison)
            clubs.add(club)
        if not isinstance(row['cells'], list) or not row['cells']:
            raise invalid(f'{label} needs active hexes')
        cells = {}
        for cell in row['cells']:
            if not isinstance(cell, list) or len(cell) != 3 or any(type(value) is not int for value in cell):
                raise invalid(f'{label} hex needs integer id, owner and fans')
            tile, owner, fans = cell
            if tile not in grid or tile in cells:
                raise invalid(f'{label} hex ids must be distinct and between 0 and 386')
            if owner not in (CQ_MINE, CQ_EMPTY) and owner not in clubs:
                raise invalid(f'{label} hex owner must be local, neutral, or a defending club')
            low, high = (0, 0) if owner == CQ_EMPTY else (1, 127)
            if not low <= fans <= high:
                raise invalid(f'{label} hex fan count cannot be encoded')
            cells[tile] = [owner, fans]
        start = row['start']
        if (type(start) is not int or start not in cells or cells[start][0] != CQ_MINE
                or cells[start][1] < 2 or not any(n in cells and cells[n][0] != CQ_MINE for n in grid[start])):
            raise invalid(f'{label} needs an owned start with two fans and an attack target')
        if any(capital not in cells or cells[capital][0] != club
               for capital, (club, _) in strongholds.items()):
            raise invalid(f'{label} needs each enemy stronghold on a hex owned by its club')
        neighbors = {tile: tuple(n for n in grid[tile] if n in cells) for tile in sorted(cells)}
        reached, todo = {start}, [start]
        while todo:
            new = set(neighbors[todo.pop()]) - reached
            reached.update(new)
            todo.extend(new)
        if reached != cells.keys():
            raise invalid(f'{label} active hexes and capitals must be connected')

        if not isinstance(row['goals'], list) or not row['goals']:
            raise invalid(f'{label} needs numbered goals')
        goals = []
        metrics = {'territories': len(cells), 'fans': len(cells) * 127, 'strongholds': 1 + len(strongholds)}
        for goal in row['goals']:
            if (not content_record(goal, set(ConquestGoal._fields))
                    or not content_positive(goal['id']) or any(other.id == goal['id'] for other in goals)
                    or not content_text(goal['description']) or not content_positive(goal['target'])):
                raise invalid(f'{label} goals need unique ids, descriptions and positive targets')
            if (not isinstance(goal['metric'], str) or goal['metric'] not in metrics
                    or goal['target'] > metrics[goal['metric']]):
                raise invalid(f'{label} goal metric or target is unreachable')
            if (any(type(goal[key]) is not int or not 0 <= goal[key] <= 0x7fffffff
                    for key in ('stubs', 'xp', 'pack'))
                    or not any(goal[key] for key in ('stubs', 'xp', 'pack'))
                    or (goal['pack'] and goal['pack'] not in SHOP_PACKS)):
                raise invalid(f'{label} goal rewards need valid amounts and known packs')
            goals.append(ConquestGoal(**goal))
        completion = [goal for goal in goals if goal.metric == 'strongholds']
        if len(completion) != 1 or completion[0].target != metrics['strongholds']:
            raise invalid(f'{label} needs one goal for all strongholds')
        if row['program_credit'] is not None:
            validate_linked_credit(row['program_credit'], programs, invalid, label,
                                   only_program=None if multi_club else 732001)
        maps[row['id']] = dict(row, cells=cells, neighbors=neighbors, goals=tuple(goals),
                               completion=completion[0].id, strongholds=strongholds, clubs=clubs,
                               board_revision=revision)
    if CQ_CHALLENGE not in maps:
        raise invalid('conquest.json needs legacy campaign 101')
    return maps


def validate_linked_credit(link, programs, invalid, label, *, only_program=None):
    if (not content_record(link, {'program_id', 'mission_ids'}) or not content_positive(link['program_id'])
            or only_program is not None and link['program_id'] != only_program):
        target = 'WBC' if only_program == 732001 else 'an authored program'
        raise invalid(f'{label} program credit must reference {target}')
    program = programs.get(link['program_id'])
    expected = [g['mission_id'] for stage in program['stages'] for g in stage['goals']] if program else None
    if not expected or link['mission_ids'] != expected:
        name = 'WBC' if only_program == 732001 else program['name'] if program else 'authored program'
        raise invalid(f'{label} program credit must list the {name} objectives in stage order')


def conquest_maps():
    return active_title_content().conquest


@lru_cache(maxsize=1)
def conquest_legacy_wbc():
    # Revision 1 was shipped through r7. Keep the authored snapshot available
    # for any active or parked run until the user explicitly restarts it.
    return load_title_content(Path(HERE) / 'content' / 'CUSA35521' / 'r7').conquest[102]


def conquest_map(run):
    key = run['challenge_id']
    revision = run.get('board_revision', 1)
    board = conquest_maps().get(key)
    if board is not None and revision == board['board_revision']:
        return board
    if key == 102 and revision == 1:
        return conquest_legacy_wbc()
    raise ConquestRefusal('This Conquest save has an unsupported board revision.')


def conquest_neighbors(run):
    return conquest_map(run)['neighbors']


def conquest_capitals(run):
    board = conquest_map(run)
    return board['start'], *board['strongholds']


def conquest_fresh(state=None, challenge_id=CQ_CHALLENGE, *, prior_claims=()):
    board = conquest_maps()[challenge_id]
    cells = {str(tile): owner_fans.copy() for tile, owner_fans in board['cells'].items()}
    run = dict(challenge_id=challenge_id, board_revision=board['board_revision'],
               cells=cells, turn=1, phase=0, pool=0, revision=0, shown=-1,
               last=None, pending=None, receipts={}, latest=None)
    conquest_init_campaign(run, prior_claims)
    conquest_progress({} if state is None else state, run)
    return run


def conquest_init_campaign(run, prior_claims=()):
    run.update(version=3, cycle=1, claimed=list(prior_claims), seed=uuid4().int >> 64,
               completed=False, progress={}, prior_claims=list(prior_claims),
               notices=[], presented=[], last_cpu=None)


def conquest_check(run):
    board = conquest_map(run)
    if (run['version'] not in (1, 2, 3)
            or run['phase'] not in (0, 3, 4, 5, 8) or run['turn'] < 1
            or not 0 <= run['pool'] <= 127 or set(run['cells']) != {str(i) for i in board['cells']}):
        raise ConquestRefusal('This Conquest save has an unsupported board.')
    for tile, (owner, fans) in run['cells'].items():
        # An enemy stronghold can retain just its separately encoded garrison.
        floor = 0 if owner == CQ_EMPTY or conquest_garrison(run, int(tile), owner) else 1
        if (type(owner) is not int or (owner not in (CQ_MINE, CQ_EMPTY) and owner not in board['clubs'])
                or type(fans) is not int
                or not floor <= fans <= 127 or (owner == CQ_EMPTY and fans != 0)):
            raise ConquestRefusal('This Conquest territory has an invalid fan count or owner.')
    if run['version'] >= 2 and not isinstance(run['seed'], int):
        raise ConquestRefusal('This Conquest campaign has an invalid turn seed.')
    if run['version'] == 3 and (
            not content_positive(run['cycle']) or not isinstance(run['claimed'], list)
            or any(type(goal) is not int or goal not in {row.id for row in board['goals']}
                   for goal in run['claimed'])):
        raise ConquestRefusal('This Conquest campaign has invalid reward claims.')


def conquest_number(query, key):
    raw = str(query.get(key, ''))
    if not re.fullmatch(r'(?:0|[1-9][0-9]{0,8})', raw):
        raise ConquestRefusal('The Conquest request contains an invalid number.')
    return int(raw)


def conquest_cell(run, tile):
    board = conquest_map(run)
    if tile not in board['cells']:
        name = board['name'].removesuffix(' (local)')
        raise ConquestRefusal(f'That territory is outside the {name} map.')
    return run['cells'][str(tile)]


def conquest_component(run, source):
    if conquest_cell(run, source)[0] != CQ_MINE:
        return set()
    reached, todo = {source}, [source]
    while todo:
        for tile in conquest_neighbors(run)[todo.pop()]:
            if tile not in reached and conquest_cell(run, tile)[0] == CQ_MINE:
                reached.add(tile)
                todo.append(tile)
    return reached


def conquest_reconcile_completion(run, claims):
    """Derive completion from the board without altering payouts."""
    capitals = conquest_capitals(run)
    goal = conquest_map(run)['completion']
    caps = sum(conquest_cell(run, tile)[0] == CQ_MINE for tile in capitals)
    won = caps == len(capitals)
    changed = run.get('completed') != won or run['progress'].get(str(goal)) != caps
    run['completed'] = won
    run['progress'][str(goal)] = caps
    if won or run['phase'] == 8:
        phase = 8 if won else 0
        if phase != run['phase'] or run['pool'] != 0:
            run.update(phase=phase, pool=0, last=None)
            changed = True
    if not won:
        for key in ('notices', 'presented'):
            if goal in run[key]:
                run[key] = [notice for notice in run[key] if notice != goal]
                changed = True
        if goal in claims and goal not in run['prior_claims']:
            run['prior_claims'].append(goal)
            changed = True
    return changed


def settle_linked_program_goal(state, link, *, rewards=None):
    if link is None:
        return
    content = active_title_content()
    program = content.programs.get(link['program_id'])
    if program is None:
        return
    saved = authored_program_state(state.setdefault('profile', {}), program)
    _, current = authored_program_status(program, saved, content.missions)
    if current == len(program['stages']):
        current, saved = 0, {}
    units = saved.get('units')
    candidates = {goal['mission_id'] for goal in program['stages'][current]['goals']}
    for mid in link['mission_ids']:
        if mid not in candidates:
            continue
        target = content.missions[mid]['target']
        if mission_count(units, str(mid)) < target:
            settle_authored_programs(state, {str(mid): target}, program_id=program['id'], rewards=rewards)
            return


def conquest_progress(state, run, *, rewards=None):
    owned = [fans for owner, fans in run['cells'].values() if owner == CQ_MINE]
    profile = state.setdefault('profile', {})
    board = conquest_map(run)
    claims = run['claimed']
    conquest_reconcile_completion(run, claims)
    metrics = {'territories': len(owned), 'fans': sum(owned),
               'strongholds': run['progress'][str(board['completion'])]}
    for goal in board['goals']:
        key = str(goal.id)
        value = max(run['progress'].get(key, 0), min(goal.target, metrics[goal.metric]))
        run['progress'][key] = value
        if value < goal.target or goal.id in claims:
            continue
        if goal.xp:
            xp = profile.get('xp', 0)
            added = max(0, min(goal.xp, 0xffffffff - xp))
            profile['xp'] = xp + added
            profile['pending_xp'] = profile.get('pending_xp', 0) + added
        if goal.stubs:
            profile['stubs'] = profile.get('stubs', 0) + goal.stubs
        if goal.pack:
            grant_owned_pack(state.setdefault('pack_shop', {}), goal.pack)
            record_game_reward(rewards, board['name'], pack=goal.pack)
        if goal.id == board['completion']:
            settle_linked_program_goal(state, board['program_credit'], rewards=rewards)
        claims.append(goal.id)
        run['notices'].append(goal.id)


def conquest_goal(parent, run, rule, number):
    value = run['progress'][str(rule.id)]
    already_paid = rule.id in run['prior_claims']
    text = rule.description
    if already_paid:
        text += ' Reward already claimed.'
    goal = mini_node(parent, 'goal', id=rule.id, number=number, description=text,
                     complete=int(value == rule.target), is_repeatable=0, display_index=0, has_progress=1,
                     progress_cur=value, progress_max=rule.target, stubs_amount=0 if already_paid else rule.stubs,
                     xp_amount=0 if already_paid else rule.xp, item_id=0)
    mini_node(goal, 'item', id=0, type_id=0, rarity_id=0, rank=0, name='', texture_name='')


def conquest_chooser(*runs):
    response = ET.Element('response')
    group = mini_node(response, 'challenges', auto_load=-1)
    for run in runs:
        board = conquest_map(run)
        preview = board['preview_texture']
        row = mini_node(group, 'challenge', id=board['id'], name=board['name'],
                        description=board['description'],
                        preview_texture=preview if board['id'] == CQ_CHALLENGE else authored_texture(preview),
                        requires_szn=0, timed=0, time_text='')
        count = sum(run['progress'][str(goal.id)] == goal.target for goal in board['goals'])
        goals = mini_node(row, 'goals', num_complete=count)
        for number, rule in enumerate(board['goals'], 1):
            conquest_goal(goals, run, rule, number)
    return mini_xml(response)


def conquest_move_targets(run, source):
    # The Move dialog increments the displayed destination total only below 99 (0x4e4158).
    return sorted(i for i in conquest_component(run, source) if i != source and conquest_cell(run, i)[1] < 99)


def conquest_move_sources(run):
    return [i for i in conquest_neighbors(run) if conquest_cell(run, i)[0] == CQ_MINE and conquest_cell(run, i)[1] >= 2
            and conquest_move_targets(run, i)]


def conquest_start_hex(run):
    board = conquest_map(run)
    start = board['start']
    if run['phase'] == 5:
        return max(conquest_move_sources(run), key=lambda i: conquest_cell(run, i)[1], default=start)
    if run['phase'] != 0:
        return start
    # ArenaQuest_GenSelList (0xe06d7a) arms a friendly stack first; only its
    # neighbors can then reach challenge_team_view. START_HEX positions the cursor.
    selected = start
    best = (False, 0, False)
    for tile, adjacent in conquest_neighbors(run).items():
        owner, fans = conquest_cell(run, tile)
        if owner != CQ_MINE or fans < 2:
            continue
        owners = {conquest_cell(run, other)[0] for other in adjacent}
        if not owners - {CQ_MINE}:
            continue
        rank = (bool(board['clubs'] & owners), fans, tile == start)
        if rank > best:
            selected, best = tile, rank
    return selected


def conquest_garrison(run, tile, owner):
    defender, fans = conquest_map(run)['strongholds'].get(tile, (None, 0))
    return fans if owner == defender else 0


def conquest_board(run):
    board = conquest_map(run)
    start, *enemy_capitals = conquest_capitals(run)
    capitals = {start, *enemy_capitals}
    words = [CQ_EMPTY << 14] * CQ_GRID_SIZE
    count = fans = 0
    for tile in conquest_neighbors(run):
        owner, mobile = conquest_cell(run, tile)
        cap = tile in capitals
        garrison = conquest_garrison(run, tile, owner)
        words[tile] = (1 << 21) | (int(cap) << 20) | (owner << 14) | (mobile << 7) | garrison
        if owner == CQ_MINE:
            count += 1
            fans += mobile
    response = ET.Element('response')
    group = mini_node(response, 'quests')
    q = mini_node(group, 'quest', chal_id=run['challenge_id'], turn=run['turn'], phase=run['phase'],
                  start_hex=conquest_start_hex(run),
                  cap_tally=count, fan_tally=fans, skip=0, get_story=0, reinforce=run['pool'],
                  reinforcements=run['pool'], team_lookup=','.join(map(str, range(31))),
                  bits=','.join(map(str, words)))
    q.set('cq___a_a_d_pyxl4', board['name'])  # hidden-reward title slot, hash 9a0c337a
    mini_node(mini_node(group, 'container', empty=1), 'hash', terr_id_them=enemy_capitals[0],
              terr_id_me=start, difficulty=0, difficulty_name='Rookie')
    teams = mini_node(group, 'teams')
    for i in range(31):
        mini_node(teams, 'team', team_id=DD_TEAM_ID if i == CQ_MINE else i)
    goals = mini_node(group, 'completed_goals')
    for number, rule in enumerate(board['goals'], 1):
        if rule.id in run['notices']:
            conquest_goal(goals, run, rule, number)
    return mini_xml(response)


def conquest_connected(ids, tag):
    response = ET.Element('response')
    group = mini_node(response, 'connected')
    for tile in sorted(ids):
        mini_node(group, tag, id=tile)
    return mini_xml(response)


def conquest_matchup():
    response = ET.Element('response')
    row = mini_node(response, 'challenge', bar_pos=4, cq________a_6cvl='Local matchup')
    # Local difficulty policy: offer every named level, including Rookie.
    for name in CQ_LEVELS:
        mini_node(row, 'skill_level', name=name, locked=0)
    return mini_xml(response)


def conquest_steal_award(run, tile, skill):
    owner, mobile = conquest_cell(run, tile)
    if run['phase'] != 3 or not conquest_garrison(run, tile, owner):
        return 0
    # Rookie through Legend offer 1..5M. Leave the permanent garrison and
    # sufficient space in the next Reinforce pool for its normal growth.
    return min(skill + 1, mobile, 127 - conquest_growth(run, CQ_MINE))


def conquest_opponent(run, source, target):
    if source == -1:
        if not conquest_steal_award(run, target, 0):
            raise ConquestRefusal('Choose an enemy stronghold with available fans in the Steal Fans phase.')
        return conquest_cell(run, target)[0]
    _, dst = conquest_edge(run, source, target)
    clubs = conquest_map(run)['clubs']
    if dst[0] not in clubs:
        if len(clubs) == 1:
            city = MLB_TEAMS[next(iter(clubs))][1]
            raise ConquestRefusal(f'Select a territory occupied by {city}.')
        raise ConquestRefusal('Select a territory occupied by an enemy club.')
    return dst[0]


def conquest_steal_target(run, club):
    for tile, (defender, _) in conquest_map(run)['strongholds'].items():
        if defender == club and conquest_steal_award(run, tile, 0):
            return tile
    return None


def conquest_steal_teams(run):
    response = ET.Element('response')
    teams = mini_node(mini_node(response, 'steal_fans'), 'teams')
    for tile, (club, garrison) in conquest_map(run)['strongholds'].items():
        owner, mobile = conquest_cell(run, tile)
        if owner != club:
            continue
        _, city, name = MLB_TEAMS[owner]
        team = mini_node(teams, 'team', team_id=owner, team_name=f'{city} {name}', aux=mobile + garrison)
        # Keep a defending team listed even when its last fan is the garrison.
        for skill, label in enumerate(CQ_LEVELS):
            mini_node(team, 'skill', skill_name=label, value=conquest_steal_award(run, tile, skill), terr_id=tile)
    return mini_xml(response)


def conquest_options():
    # ARENACONQ requires the two text attributes before setup proceeds. The
    # client applies the selected dialog row + 4 to BOTH gameplay settings
    # (0x9dde59, 0xb7391e/32). The row is only sent later, with fight.
    response = ET.Element('response')
    mini_node(response, 'game_options', innings=3, hitting_difficulty='Rookie', pitching_difficulty='Rookie',
              guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='Off', balks='Off',
              umpire_accuracy='Perfect', umpire_close_plays='Perfect', ejections='Off', injuries='Off',
              presentation_mode='Broadcast', extra_innings_runner='On')
    return mini_xml(response)


def conquest_ack(run):
    return f'<response><quest_ack revision="{run["revision"]}"/></response>'


def conquest_edge(run, a, d):
    src, dst = conquest_cell(run, a), conquest_cell(run, d)
    if (run['phase'] != 0 or d not in conquest_neighbors(run)[a] or src[0] != CQ_MINE or src[1] < 2):
        raise ConquestRefusal('Select an owned territory with at least two fans and an adjacent target.')
    return src, dst


def conquest_growth(run, owner):
    return max(1, sum(cell[0] == owner for cell in run['cells'].values()) // 3)


def conquest_cpu_turn(run):
    """Resolve one CPU attack, grow fans, then redeploy to a frontier."""
    board = conquest_map(run)
    capitals = conquest_capitals(run)
    result = dict(turn=run['turn'], attack=None, reinforcements=[], move=None)
    run['last_cpu'] = result
    active = [(tile, club) for tile, (club, _) in board['strongholds'].items()
              if conquest_cell(run, tile)[0] == club]
    if not active:
        return
    # The native story applies one attack. Let a different surviving club act
    # each turn and keep rival clubs from taking each other's strongholds.
    capital, club = active[(run['turn'] - 1) % len(active)]
    rng = random.Random(f"{run['seed']}:{run['turn']}:{MLB_TEAMS[club][2].lower()}")
    neighbors = conquest_neighbors(run)
    cells = {tile: conquest_cell(run, tile) for tile in neighbors}

    def enemy_neighbors(tile):
        return sum(cells[n][0] == CQ_MINE for n in neighbors[tile])

    attacks = []
    for a, (owner, fans) in cells.items():
        if owner != club or fans <= 1:
            continue
        for d in neighbors[a]:
            defender, strength = cells[d]
            # The human stronghold defense prompt has no confirmed wire sequence.
            if defender not in (CQ_MINE, CQ_EMPTY) or d in capitals:
                continue
            priority = 2 if defender == CQ_MINE and fans - 1 > strength else int(defender == CQ_EMPTY)
            attacks.append((priority, enemy_neighbors(d), fans-1-strength, rng.random(), a, d))
    if attacks:
        *_, a, d = max(attacks)
        src, dst = cells[a], cells[d]
        attackers, defenders = src[1] - 1, dst[1]
        # Each duel removes one fan. The larger remaining force has better odds.
        while attackers and defenders:
            if rng.randrange(attackers + defenders) < attackers:
                defenders -= 1
            else:
                attackers -= 1
        src[1] = 1
        if attackers:
            dst[:] = [club, attackers]
        else:
            dst[1] = defenders
        result['attack'] = dict(att_hex_id=a, def_hex_id=d, att_hex_result=1,
                                def_hex_result=dst[1], def_owner_res=dst[0])

    owned = [i for i in cells if cells[i][0] == club]
    available = conquest_growth(run, club)
    for tile in sorted(owned, key=lambda i: (i != capital, -enemy_neighbors(i), i)):
        amount = min(127 - cells[tile][1], available)
        if amount:
            cells[tile][1] += amount
            result['reinforcements'].append([tile, amount])
            available -= amount
        if not available:
            break

    moves = []
    for a in owned:
        if cells[a][1] < 2:
            continue
        for d in neighbors[a]:
            if cells[d][0] != club or cells[d][1] == 127 or d == capital:
                continue
            frontier = sum(cells[n][0] != club for n in neighbors[d])
            if frontier and (a == capital or enemy_neighbors(d) > enemy_neighbors(a)):
                moves.append((enemy_neighbors(d), frontier, rng.random(), a, d))
    if moves:
        *_, a, d = max(moves)
        amount = min(cells[a][1] - 1, 127 - cells[d][1])
        cells[a][1] -= amount
        cells[d][1] += amount
        result['move'] = [a, d, amount]


def conquest_cpu_story(run):
    turn = run['last_cpu']
    if not turn or not turn['attack']:
        return CQ_NO_STORY
    response = ET.Element('response')
    # ApplyStory writes absolute populations. A later reinforcement or friendly
    # move this turn may have changed either endpoint after the CPU battle.
    story = turn['attack'].copy()
    if story['def_hex_id'] not in conquest_neighbors(run).get(story['att_hex_id'], ()):
        raise ConquestRefusal('The saved Conquest story has invalid hexes.')
    story['att_hex_result'] = conquest_cell(run, story['att_hex_id'])[1]
    story['def_owner_res'], story['def_hex_result'] = conquest_cell(run, story['def_hex_id'])
    mini_node(mini_node(response, 'stories'), 'story', **story)
    return mini_xml(response)


def conquest_mutate(state, run, service, query):
    fields = {'attack_empty': ('hex_id_from', 'hex_id_to'), 'reinforce': ('terr_id', 'amount'),
              'move': ('terr_from_id', 'terr_to_id', 'amount'),
              'sim': ('attacker_id', 'defender_id', 'attacker_score', 'defender_score')}
    values = [conquest_number(query, k) for k in fields.get(service, ())]
    last = [service, *values]
    story = service in ('attack_empty', 'skip_phase', 'sim')
    repeated = run['last'] == last
    # A board refresh arms the next skip. For move/reinforce, the eligibility query
    # for the next selection arms another identical allocation.
    if repeated and (service != 'skip_phase' or run['shown'] != run['revision']):
        if service == 'skip_phase' and run['phase'] == 0:
            return conquest_cpu_story(run)
        return CQ_NO_STORY if story else conquest_ack(run)
    pending = run['pending']
    if service != 'restart' and pending and (pending.get('options') or pending.get('uuid') or pending.get('upload')):
        raise ConquestRefusal('Finish the pending Conquest game or restart the map.')
    if service == 'restart':
        fresh = conquest_fresh(state, run['challenge_id'])
        fresh.update(revision=run['revision'], receipts=run['receipts'], latest=run['latest'], cycle=run['cycle'] + 1)
        state['conquest'] = run = fresh
    elif service == 'skip_phase':
        old = run['phase']
        if old == 8:
            return CQ_NO_STORY
        run['phase'] = {0:3, 3:4, 4:5, 5:0}[old]
        if old == 3:
            run['pool'] = conquest_growth(run, CQ_MINE)
        else:
            run['pool'] = 0
        if old == 5:
            conquest_cpu_turn(run)
            run['turn'] += 1
    elif service == 'attack_empty':
        src, dst = conquest_edge(run, *values)
        if dst[0] != CQ_EMPTY:
            raise ConquestRefusal('This territory is occupied.')
        dst[:] = [CQ_MINE, src[1]-1]
        src[1] = 1
    elif service == 'sim':
        a, d, attackers, defenders = values
        src, dst = conquest_edge(run, a, d)
        if (d in conquest_capitals(run) or dst[0] not in conquest_map(run)['clubs'] or
                not pending or (pending['from'], pending['to'], pending['revision']) != (a, d, run['revision']) or
                attackers >= src[1] or defenders > dst[1] or bool(attackers) == bool(defenders)):
            raise ConquestRefusal('The simulation must match the selected ordinary territory and its available fans.')
        # 0xe09126/38 sends survivors; 0xe09365-a7 leaves one fan at the source.
        # The client has already animated the player battle, so do not replay it as a CPU story.
        src[1] = 1
        if defenders:
            dst[1] = defenders
        else:
            dst[:] = [CQ_MINE, attackers]
    elif service == 'reinforce':
        tile, amount = values
        dst = conquest_cell(run, tile)
        if (run['phase'] != 4 or tile not in conquest_component(run, conquest_map(run)['start'])
                or not 1 <= amount <= min(run['pool'], 127-dst[1])):
            raise ConquestRefusal('This territory cannot receive that many reinforcements.')
        dst[1] += amount
        run['pool'] -= amount
    else:  # move
        a, d, amount = values
        src, dst = conquest_cell(run, a), conquest_cell(run, d)
        if (run['phase'] != 5 or a == d or d not in conquest_component(run, a)
                or not 1 <= amount <= min(src[1]-1, 99-dst[1])):
            raise ConquestRefusal('Move fans between connected, owned territories and leave one behind.')
        src[1] -= amount
        dst[1] += amount
    run['pending'] = None
    run['revision'] += 1
    run['last'] = last
    conquest_progress(state, run)
    save_state(state)
    if service == 'skip_phase' and run['phase'] == 0:
        return conquest_cpu_story(run)
    return CQ_NO_STORY if story else conquest_ack(run)


def conquest_settle(state, run):
    battle = run['pending']
    saved = battle.get('upload')
    if not (saved and battle.get('uuid')):
        return
    record = saved['record']
    if record['uuid'] != battle['uuid'] or record.get('conquest_challenge_id') != run['challenge_id']:
        raise ConquestRefusal('The result does not match the selected Conquest game.')
    club = conquest_opponent(run, battle['from'], battle['to'])
    if record['ids'] != {'home': club, 'away': DD_TEAM_ID}:
        raise ConquestRefusal('The report clubs do not match the selected Conquest game.')
    dst = conquest_cell(run, battle['to'])
    if battle['revision'] != run['revision']:
        raise ConquestRefusal('The Conquest board changed before the game finished.')
    clear_parallel_xp_result(state)
    stolen = 0
    rewards = begin_game_rewards(saved['digest'] if record['outcome'] == 'FINISHED' else None)
    if record['outcome'] == 'FINISHED':
        won = record['totals']['away']['runs'] > record['totals']['home']['runs']
        if battle['from'] == -1:
            if won:
                stolen = conquest_steal_award(run, battle['to'], battle['skill_level'])
                dst[1] -= stolen
            run['pool'] = conquest_growth(run, CQ_MINE) + stolen
            run['phase'] = 4
        else:
            src = conquest_cell(run, battle['from'])
            if won:
                dst[:] = [CQ_MINE, src[1]-1]
            src[1] = 1
        profile = state.setdefault('profile', {})
        profile['games'] = profile.get('games', 0) + 1
        profile['stubs'] = profile.get('stubs', 0) + STUBS_PER_GAME
        staged = saved.pop('affinity_lines', [])
        if active_title_content().team_affinity:
            played = match_stat_cards(state, record, [item for item, _, _ in staged])
            seasonal_affinity_settle(state, saved['digest'], record,
                                     [(item, played[item], line, pxp) for item, line, pxp in staged if played.get(item)],
                                     rewards=rewards)
        else:
            clubs = saved.get('affinity_clubs')
            if clubs is None:  # Battle staged before the affinity patch.
                clubs = affinity_upload_clubs(state, record)
            affinity_record_game(state, saved['digest'], clubs, won, rewards=rewards)
        credits = saved.pop('mission_credits', {})
        deltas = apply_parallel_awards(state, saved.pop('parallel_awards', []), 8, saved['digest'])
        credits.update(pxp_mission_credits(8, deltas))
        settle_game_missions(state, credits, rewards=rewards)
    conquest_progress(state, run, rewards=rewards)
    run['receipts'][saved['digest']] = dict(uuid=battle['uuid'], source=battle['from'],
                                            target=battle['to'], turn=run['turn'], skill_level=battle.get('skill_level', 0),
                                            cycle=run['cycle'], outcome=record['outcome'], stolen=stolen,
                                            home=record['totals']['home']['runs'], away=record['totals']['away']['runs'])
    run['latest'] = saved
    run['pending'] = None
    run['last'] = None
    run['revision'] += 1


def conquest_upload(state, run, data):
    record = decode_summary_record(data, include_stats=True)
    if record.get('conquest_challenge_id') != run['challenge_id']:
        raise ConquestRefusal('This Conquest upload does not identify the selected campaign.')
    digest = hashlib.sha256(data).hexdigest()
    if digest in run['receipts']:
        return conquest_ack(run)
    battle = run['pending']
    if not battle or not (battle.get('options') or battle.get('uuid')):
        raise ConquestRefusal('No matching Conquest game has started.')
    if battle.get('upload'):
        if battle['upload']['digest'] != digest:
            raise ConquestRefusal('A different result is already waiting for this Conquest fight.')
        return conquest_ack(run)
    target = battle['to']
    if battle['from'] == -1 and target is None:
        # Steal Fans can send options first, then upload before fight. In that
        # ordering only the defending club in the report identifies the target.
        target = conquest_steal_target(run, record['ids']['home'])
    if target is None:
        raise ConquestRefusal('This report does not name an eligible Conquest opponent.')
    club = conquest_opponent(run, battle['from'], target)
    if (not isinstance(record['uuid'], str) or not 0 < len(record['uuid']) <= 128
            or record['scheduled'] != 3 or record['sub_mode'] != 8 or record['game_type'] != 'ARENA'
            or record['ids'] != {'home': club, 'away': DD_TEAM_ID}
            or record['players']['away'] != ACCOUNT_ID or record['players']['home'] == ACCOUNT_ID
            or record['outcome'] not in ('FINISHED', 'QUIT', 'QUIT_ON')
            or (record['outcome'] == 'FINISHED' and record['totals']['home']['runs'] == record['totals']['away']['runs'])):
        city = MLB_TEAMS[club][1]
        raise ConquestRefusal(f'This report does not match a three-inning Conquest game at {city}.')
    teams = summary_teams(record, summary_local_team(state))
    try:
        innings, scores, errors = decode_line_score(record, teams)
    except ValueError:  # Same aggregate-score fallback as Mini Seasons.
        innings, scores, errors = (3 if record['outcome'] == 'FINISHED' else 0), {}, {}
    won = record['totals']['away']['runs'] > record['totals']['home']['runs']
    credits = mission_game_credits(state, record, won)
    awards = measure_parallel_awards(state, record, won)
    appearances = (seasonal_affinity_appearances(state, record, awards)
                   if record['outcome'] == 'FINISHED' and active_title_content().team_affinity else [])
    record.pop('log')
    record.pop('stats')
    battle['to'] = target
    battle['upload'] = dict(record=record, teams=teams, innings=innings, scores=scores, errors=errors,
                            digest=digest, created_at=int(time.time()))
    if record['outcome'] == 'FINISHED':
        battle['upload']['affinity_clubs'] = affinity_upload_clubs(state, record)
        if credits:
            battle['upload']['mission_credits'] = credits
        if awards:
            battle['upload']['parallel_awards'] = awards
        if appearances:
            # The fight request can come later, after a restart. Keep what it needs to pay.
            battle['upload']['affinity_lines'] = [[item, line, pxp] for item, _, line, pxp in appearances]
    conquest_settle(state, run)
    save_state(state)
    return conquest_ack(run)


def conquest_service(state, run, service, query):
    if service == 'view':
        pending = run['pending']
        cancelled = pending and pending.get('options') and not (pending.get('uuid') or pending.get('upload'))
        if cancelled:
            run['pending'] = None
        if cancelled or run['shown'] != run['revision'] or run['presented'] != run['notices']:
            run['shown'] = run['revision']
            run['presented'] = list(run['notices'])
            save_state(state)
        return conquest_board(run)
    if service in ('skip_phase','attack_empty','reinforce','move','restart','sim'):
        return conquest_mutate(state, run, service, query)
    if service == 'steal_fans_view':
        return conquest_steal_teams(run)
    if service == 'get_connected_capital':
        ids = conquest_component(run, conquest_map(run)['start'])
        if run['pool'] and run['last'] and run['last'][0] == 'reinforce':
            run['last'] = None
            save_state(state)
        return conquest_connected((i for i in ids if conquest_cell(run, i)[1] < 127), 'con')
    if service == 'get_connected_terr':
        a = conquest_number(query, 'terr_id')
        ids = conquest_move_targets(run, a) if a in conquest_move_sources(run) else []
        if ids and run['last'] and run['last'][0] == 'move':
            run['last'] = None
            save_state(state)
        return conquest_connected(ids, 'con')
    if service == 'move_fans_sources':
        return conquest_connected(conquest_move_sources(run), 'owned')
    if service == 'challenge_team_view':
        a = -1 if str(query.get('terr_id_from')) == '-1' else conquest_number(query, 'terr_id_from')
        d = conquest_number(query, 'terr_id_to')
        conquest_opponent(run, a, d)
        battle = run['pending']
        if not battle or (battle['from'],battle['to']) != (a,d):
            if battle and (battle.get('options') or battle.get('uuid') or battle.get('upload')):
                raise ConquestRefusal('A different Conquest game is already pending.')
            run['pending'] = {'from':a,'to':d,'revision':run['revision']}
            save_state(state)
        return conquest_matchup()
    if service == 'fight':
        a = -1 if str(query.get('terr_from')) == '-1' else conquest_number(query, 'terr_from')
        d = conquest_number(query, 'terr_id')
        key = query.get('uuid')
        skill = conquest_number(query, 'skill_level')
        if (not isinstance(key,str) or not 0 < len(key) <= 128 or
                conquest_number(query,'action') != 1 or skill >= len(CQ_LEVELS)):
            raise ConquestRefusal('Select an available Conquest difficulty and matchup.')
        battle = run['pending']
        if not battle and any((r['uuid'], r['source'], r['target']) == (key, a, d)
                              for r in run['receipts'].values()):
            return conquest_ack(run)
        if (battle and battle.get('uuid') not in (None, key) and not battle.get('upload')
                and battle['from'] == a and battle['to'] in (None, d)):
            # The bound game never delivered an accepted result (a crash, a quit, or a refused
            # upload), so nothing was settled for it: a new game for the same matchup replaces it.
            battle.pop('uuid', None)
            battle.pop('skill_level', None)
        if (not battle or battle['from'] != a or battle['to'] not in (None, d)
                or battle.get('uuid', key) != key):
            raise ConquestRefusal('Select the Conquest matchup before starting the game.')
        conquest_opponent(run, a, d)
        if battle.get('skill_level', skill) != skill:
            raise ConquestRefusal('This game already has a different difficulty.')
        battle.update(to=d, uuid=key, skill_level=skill)
        conquest_settle(state, run)
        save_state(state)
        return conquest_ack(run)
    if service in ('def_cards', 'def_pick'):
        if len(conquest_map(run)['clubs']) == 1:
            raise ConquestRefusal('Defender assignments are unavailable on this single-stronghold map.')
        raise ConquestRefusal('Defender assignments are unavailable on this local map.')
    name = conquest_map(run)['name'].removesuffix(' (local)')
    raise ConquestRefusal(f'This action is unavailable in the local {name} campaign.')


def conquest_legacy_claims(state):
    old = state.setdefault('profile', {}).pop('conquest_batter_up_1_claims', [])
    allowed = {goal.id for goal in conquest_maps()[CQ_CHALLENGE]['goals']}
    return [goal for goal in old if type(goal) is int and goal in allowed]


def conquest_upgrade(state, run):
    if run['version'] == 3:
        return False
    # The legacy account only tracked lifetime claims for 101. Conservatively
    # attach them to this campaign until its first explicit restart.
    prior = conquest_legacy_claims(state)
    if run['version'] == 1:
        conquest_init_campaign(run, prior)
        conquest_progress(state, run)
    else:
        claims = list(dict.fromkeys([*run['prior_claims'], *prior]))
        run.update(version=3, cycle=1, claimed=claims)
        conquest_reconcile_completion(run, claims)
    for saved in (run.get('latest'), (run.get('pending') or {}).get('upload')):
        if saved:
            # This attachment was already validated against the only legacy map.
            saved['record'].setdefault('conquest_challenge_id', CQ_CHALLENGE)
    return True


def conquest_selection(state, service, query):
    active = state.get('conquest')
    current_id = active['challenge_id'] if active else CQ_CHALLENGE
    wanted = conquest_number(query, 'challenge_id') if 'challenge_id' in query else 0
    wanted = wanted or current_id  # Uninitialized v1.00 chooser can send 0.
    if wanted not in conquest_maps():
        raise ConquestRefusal('That Conquest campaign is unavailable.')
    changed = False
    if active is None:
        active = state['conquest'] = conquest_fresh(state, prior_claims=conquest_legacy_claims(state))
        changed = True
    conquest_check(active)
    changed = conquest_upgrade(state, active) or changed
    parked = state.get('conquest_inactive', {})
    if service == 'update_active':
        if wanted != active['challenge_id']:
            target = parked.get(str(wanted))
            if target is None:
                target = conquest_fresh(state, wanted)
            conquest_check(target)
            conquest_upgrade(state, target)
            parked[str(active['challenge_id'])] = active
            parked.pop(str(wanted), None)
            state['conquest_inactive'] = parked
            active = state['conquest'] = target
            changed = True
        if changed:
            save_state(state)
        return conquest_ack(active)
    if service == 'view':
        changed = conquest_reconcile_completion(active, active['claimed']) or changed
        if changed:
            save_state(state)
        return conquest_service(state, active, service, query)

    # A filtered chooser refresh acknowledges the notices displayed on this map.
    ids = (wanted,) if 'challenge_id' in query else conquest_maps()
    choices = []
    for challenge in ids:
        if challenge == active['challenge_id']:
            run = active
            if 'challenge_id' in query and run['presented']:
                run['notices'] = [i for i in run['notices'] if i not in run['presented']]
                run['presented'] = []
                changed = True
        else:
            run = parked.get(str(challenge))
            if run is None:
                run = conquest_fresh(challenge_id=challenge)
            else:
                conquest_check(run)
        choices.append(run)
    if changed:
        save_state(state)
    CQ_CHOOSER.set(True)
    return conquest_chooser(*choices)


def conquest_reply(name, params, game_data):
    prefix = 'arena_quests.'
    steal_picker = CQ_STEAL_PICKER.get()
    if steal_picker:
        CQ_STEAL_PICKER.set(False)
    # Scout 82: the chooser's eligibility query follows view_challenges on the same
    # service connection. Each connection runs in a separate asyncio task.
    if name == 'arena_squad.content_season_check':
        if not CQ_CHOOSER.get():
            return None
    elif CQ_CHOOSER.get():
        CQ_CHOOSER.set(False)
    shared = ('arena_squad.content_season_check','arena_team.view','game_option.view',
              'mlb_game.create','arena_game.summary')
    if not name.startswith(prefix) and name not in shared:
        return None
    try:
        q = json.loads(params or '{}') if name.startswith(prefix) else params_of(params)
        if not isinstance(q, dict):
            if not name.startswith(prefix):
                return None
            raise ValueError('params')
        if name == 'arena_team.view' and ('team_id' not in q or 'player_id' in q or mini_scoped(q)):
            return None
        if name == 'game_option.view' and q.get('game_type') != 'ARENACONQ':
            return None
        if name == 'mlb_game.create':
            try:
                if game_data is None:
                    pending = (load_state().get('conquest') or {}).get('pending')
                    if pending and (pending.get('uuid') or pending.get('options')):
                        raise ValueError('missing attachment')
                if mini_game_mode(game_data) != 8:
                    return None
            except (ValueError, struct.error):
                if not (load_state().get('conquest') or {}).get('pending'):
                    return None
                raise ConquestRefusal('The pending Conquest game report is unreadable.') from None
        state = load_state()
        if name in (prefix+'view_challenges', prefix+'view', prefix+'update_active'):
            inner = conquest_selection(state, name[len(prefix):], q)
            kind = 'conquest'
            if name == prefix + 'view':
                run = state['conquest']
                goals = conquest_map(run)['goals']
                mine = [fans for owner, fans in run['cells'].values() if owner == CQ_MINE]
                done = sum(run['progress'][str(g.id)] == g.target for g in goals)
                kind += f' map turn={run["turn"]} phase={run["phase"]} territories={len(mine)} fans={sum(mine)}'
                kind += f' goals={done}/{len(goals)} complete={int(run["completed"])} challenge={run["challenge_id"]}'
            return envelope(inner), kind
        completion_repaired = False
        run = state.get('conquest')
        if run is None:
            if name.startswith(prefix) or name in ('game_option.view', 'mlb_game.create'):
                raise ConquestRefusal('Open a Conquest campaign before starting a game.')
            return None
        board = conquest_map(run)
        battle = run['pending']
        if name == 'arena_team.view':
            club = showdown_number(q.get('team_id'))
            if club not in board['clubs'] or str(q.get('squad_type', 0)) != '0':
                return None
            if battle and battle['to'] is not None:
                if conquest_cell(run, battle['to'])[0] != club:
                    return None
            elif not battle and not (steal_picker and run['phase'] == 3):
                return None
        if name == 'arena_game.summary':
            # UUIDs repeat across modes. The normal transport captures the latest attachment
            # before dispatch. Never substitute a Conquest result for another mode's UUID.
            latest = (battle or {}).get('upload') or run['latest']
            if not latest or latest['record']['uuid'] != q.get('uuid'):
                return None
            try:
                with open(os.path.join(WORK,'last-game_data.bin'),'rb') as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                    if digest != latest['digest']:
                        return None
            except FileNotFoundError:
                return None
            scores = {side:{int(i):v for i,v in rows.items()} for side,rows in latest['scores'].items()}
            root = ET.fromstring(summary_response(latest['teams'],latest['record'],latest['innings'],
                                                  scores,latest['errors'],latest['created_at']))
            summary = root.find('arena_game_summary')
            summary.set('game_type','Conquest')
            summary.set('created_at',datetime.datetime.fromtimestamp(latest['created_at'],datetime.timezone.utc).date().isoformat())
            inner = mini_xml(root)
        elif name == 'arena_team.view':
            inner = view_by_team(params)
            if inner and battle and battle['from'] == -1 and battle['to'] is None:
                target = conquest_steal_target(run, club)
                if target is not None:
                    battle['to'] = target
                    save_state(state)
        elif name == 'arena_squad.content_season_check':
            if mini_scoped(q):
                return None
            inner = squad_check_xml(state, 1)
        else:
            conquest_check(run)
            if conquest_upgrade(state, run) or conquest_reconcile_completion(run, run['claimed']):
                save_state(state)
                completion_repaired = True
            prior_claims = set(run['claimed'])
            if name == 'mlb_game.create':
                inner = conquest_upload(state,run,game_data)
            elif name == 'game_option.view':
                if run['phase'] == 3 and not battle:
                    # The steal picker jumps straight to setup without a native
                    # challenge_team_view. The roster or fight identifies the
                    # choice when more than one stronghold can be selected.
                    targets = [tile for tile in board['strongholds'] if conquest_steal_award(run, tile, 0)]
                    if not targets:
                        raise ConquestRefusal('No opposing stronghold has fans left to steal.')
                    battle = run['pending'] = {'from': -1, 'to': targets[0] if len(targets) == 1 else None,
                                               'revision': run['revision']}
                if not battle:
                    raise ConquestRefusal('Select an enemy-held territory before choosing Play Game.')
                if battle['to'] is not None:
                    conquest_opponent(run, battle['from'], battle['to'])
                if battle['revision'] != run['revision']:
                    raise ConquestRefusal('The selected Conquest matchup has changed.')
                if not battle.get('options'):
                    battle['options'] = True
                    save_state(state)
                inner = conquest_options()
            else:
                inner = conquest_service(state,run,name[len(prefix):],q)
        kind = 'conquest'
        if name == prefix + 'steal_fans_view' and run['phase'] == 3:
            CQ_STEAL_PICKER.set(True)
        elif name == prefix + 'skip_phase' and run['phase'] == 0 and run['last_cpu']:
            cpu = run['last_cpu']
            attack = cpu['attack']
            pair = f'{attack["att_hex_id"]}>{attack["def_hex_id"]}' if attack else 'none'
            move = cpu['move']
            move_text = f'{move[0]}>{move[1]}' if move else 'none'
            growth = sum(n for _, n in cpu['reinforcements'])
            kind += f' cpu turn={cpu["turn"]} attack={pair} growth={growth} move={move_text}'
        elif name == prefix + 'sim':
            tile = conquest_number(q, 'defender_id')
            kind += f' sim hex={tile} owner={conquest_cell(run, tile)[0]}'
        elif name in (prefix + 'fight', 'mlb_game.create'):
            kind += ' awaiting companion' if run['pending'] else ' recorded'
            if name == prefix + 'fight':
                skill = conquest_number(q, 'skill_level')
                kind += f' skill={skill} ({CQ_LEVELS[skill]})'
            elif game_data:
                receipt = run['receipts'].get(hashlib.sha256(game_data).hexdigest())
                if receipt:
                    kind += f' {receipt["outcome"]} away={receipt["away"]} home={receipt["home"]}'
                    if receipt.get('source') == -1:
                        kind += f' stolen={receipt.get("stolen", 0)}M'
        if completion_repaired:
            kind += ' completion-reconciled'
        if name.startswith(prefix) or name == 'mlb_game.create':
            grants = set(state['conquest']['claimed']) - prior_claims
            if grants:
                kind += ' granted_goals=' + ','.join(str(i) for i in sorted(grants))
        return envelope(inner), kind
    except ConquestRefusal as exc:
        return envelope(status=1,message=escape_mini_attr(exc)), 'refused'
    except Exception as exc:
        print(f'Conquest {name} failed ({type(exc).__name__})',file=sys.stderr)
        return envelope(status=1,message='The local Conquest reply could not be prepared.'), 'refused'


def conquest_transport_reply(cache, req, mode, game_data):
    # IDs are scoped to the service connection. Preserve the original ACK even when
    # a retry arrives after the next view (and the next legal mutation is identical).
    name = req['name']
    if name in BR_MUTATIONS or name in dd_squads.EDITS:
        key = (req['id'], name, req['params'])
        if key in cache:
            return cache[key]
        result = reply_body(name, mode, req['params'], game_data)
        if result[1] != 'refused':
            cache[key] = result
        return result
    if name in ('singles_mission.view_teams', 'singles_mission.score_post', 'raids.start_node'):
        key = (req['id'], name, req['params'])
        if key in cache:
            return cache[key]
        result = reply_body(name, mode, req['params'], game_data)
        if result[1] in ('moment roster', 'moment score', 'moment start'):
            cache[key] = result
        return result
    if not name.startswith('arena_quests.'):
        return reply_body(name, mode, req['params'], game_data)
    try:
        if name.split('.', 1)[1] not in CQ_MUTATIONS:
            return reply_body(name, mode, req['params'], game_data)
        key = (req['id'], name, req['params'])
        if key not in cache:
            result = reply_body(name, mode, req['params'], game_data)
            if result[1] == 'refused':
                return result
            cache[key] = result
        return cache[key]
    except Exception as exc:
        print(f'Conquest transport failed ({type(exc).__name__})', file=sys.stderr)
        return envelope(status=1, message='The local Conquest request could not be completed.'), 'refused'


def regular_squad_request(query, *, reading=False):
    return (isinstance(query, dict) and str(query.get('squad_type', 0)) == '0'
            and not mini_scoped(query) and 'raid_team_id' not in query
            and (not reading or not query.keys() & {'tournament_team', 'singles_criteria',
                                                    'singles_player_ovr_min', 'singles_team_max'})
            and query.get('tournament_team') in (None, '', 0, '0')
            and not query.get('singles_criteria'))


def event_squad_params(name, params):
    # Shared squad requests can omit the type while the Event menu is open.
    if name in dd_squads.EDITS | {
            'arena_squad.rarity_counts', 'arena_squad.view_lineup', 'arena_squad.filter_inventory',
            'arena_squad.view_inventory', 'arena_squad.get_filter'}:
        query = params_of(params)
        if regular_squad_request(query) and 'squad_type' not in query:
            if name != 'arena_squad.dupe' or query:
                return json.dumps(dict(query, squad_type=EVENT_SQUAD_TYPE))
    return params


def reply_body(name, mode, params='', game_data=None):
    """The reply text for a request name: replies\\<name>.xml if it exists, else the empty reply.

    A file that starts with <response is put into the envelope; anything else is sent as it is.
    Place holders: {now} seconds since 1970, {account_id}, {user_name}."""
    live = live_module()
    if live is not None:
        return live.reply_body(name, mode, params, game_data)
    if name in WEEKLY_NAMES or weekly_document(name, params) is not None:
        return weekly_reply(name, params)
    if name == 'mlb_game.create' and game_data is not None:
        try:
            if mini_game_mode(game_data) in DD_PAIRED_SUBMODES:
                return envelope('<response/>'), 'DD PvP: pairing owns settlement'
        except (ValueError, struct.error):
            pass
    if name == 'arena_squad.dupe' and (params or '{}').strip() == '{}':
        return envelope('<response/>'), 'bare dupe: squad unchanged'
    storylines = storylines_reply(name, params)
    if storylines is not None:
        return storylines
    conquest = conquest_reply(name, params, game_data)
    if conquest is not None:
        return conquest
    ranked = ranked_reply(name, params)
    if ranked is not None:
        return ranked
    battle_royale = br_reply(name, params)
    if battle_royale is not None:
        return battle_royale
    event = events_reply(name, params)
    if event is not None:
        return event
    mini = mini_reply(name, params, game_data)
    if mini is not None:
        return mini
    if name == 'raids.start_node':
        moment_start = program_moment_start(params)
        if moment_start is not None:
            return moment_start
    showdown = showdown_reply(name, params)
    if showdown is not None:
        return showdown
    moment = program_moment_reply(name, params)
    if moment is not None:
        return moment
    if name == 'arena_squad.get_loading_screen':
        remember_summary_setup(params)
        if not LAYOUT.install and os.environ.get('SHAD_SCOUT_CAPTURE_ARM'):
            # a match is about to load: let the emulator's marker capture go (launcher -CaptureMarker)
            try:
                open(os.environ['SHAD_SCOUT_CAPTURE_ARM'], 'a').close()
            except OSError:
                pass
        inner = loading_screen(params)
        if inner is not None:
            return envelope(inner), 'made'
        return envelope(status=1, message='The local loading screen requires two complete Play vs. CPU squads.'), 'refused'
    if name in dd_squads.EDITS:
        query = params_of(params)
        if not regular_squad_request(query):
            return envelope('<response/>'), 'squad unchanged: other mode'
        if name in dd_squads.ACTIONS:
            return manage_squad(name, params)
    captain = captain_reply(name, params)
    if captain is not None:
        return captain
    if name in EMPTY_MARKET_REPLIES:
        return envelope(EMPTY_MARKET_REPLIES[name]), 'made'
    try:
        exchange = exchange_reply(name, params)
    except ExchangeRefusal as error:
        return envelope('<response><advancement_results state_id="0"/></response>',
                        status=1, message=escape_mini_attr(error)), 'refused'
    if exchange is not None:
        return envelope(exchange), 'made'
    for prefix, message in DISABLED:          # parts the owner decided the local server will not offer
        if name.startswith(prefix):
            return envelope(status=1, message=message), 'refused'
    shop = shop_reply(name, params)
    if shop is not None:
        return shop
    if name.startswith(NOT_OFFERED):
        return envelope(status=1, message='This mode is not available on the local server yet.'), 'refused'
    if name == 'collection.advance':
        try:
            inner = collections_reply(name, params)
        except CollectionRefusal as error:
            return envelope(status=1, message=str(error)), 'refused'
        if inner is None:
            return envelope(status=1, message='That collection is unavailable.'), 'refused'
        return envelope(inner), 'made'
    if name in DYNAMIC:
        kwargs = {'game_data': game_data} if name == 'mlb_game.create' else {}
        inner = DYNAMIC[name](params, **kwargs)
        if inner:
            return envelope(inner), 'made'
    path = os.path.join(REPLIES_DIR, name + '.xml')
    if os.path.exists(path):
        text = open(path, encoding='utf-8').read().strip()
        text = (text.replace('{now}', str(int(time.time()))).replace('{account_id}', str(ACCOUNT_ID))
                .replace('{user_name}', USER_NAME))
        return (envelope(text) if text.startswith('<response') else text), 'file'
    if name == 'mlb_game.view_post_game':
        return POST_GAME_FALLBACK, 'required post_game fallback'
    if mode == 'none':
        return None, 'none'
    return EMPTY_XML, 'empty'


# ---------------------------------------------------------------- server
class Log:
    def __init__(self, path=None):
        self.f = open(path, 'a', encoding='utf-8') if path else None
        self.t0 = time.time()

    def __call__(self, text):
        line = f'{time.time() - self.t0:9.3f} {text}'
        print(line, flush=True)
        if self.f:
            self.f.write(line + '\n')
            self.f.flush()


def hexdump(data, limit=256):
    return data[:limit].hex(' ') + (f' ... ({len(data)} bytes)' if len(data) > limit else '')


# Head-to-head recon switches (test only, both off by default; reports/online/pvp-desk/in-game-recon.md):
# OLSERVER_FULL_BODIES=1  messages without a known answer are logged whole, not cut at 256 bytes
# OLSERVER_H2H_STATUS=1   an olChallengeRequestMatchH2H is answered with one olChallengeMatchingStatus
#                         (12 zero bytes) and nothing else, to see whether it holds the search screen
H2H_RECON_FULL_BODIES = os.environ.get('OLSERVER_FULL_BODIES') == '1'
H2H_RECON_STATUS = not LAYOUT.install and os.environ.get('OLSERVER_H2H_STATUS') == '1'
# OLSERVER_H2H_GAMECONTROL=denied,end,closed,silent   test switch (reports/online/pvp-desk/in-game-s3.md,
#                         Q6a): with OLSERVER_H2H_DESCRIPTOR=<bind>:10000 the game opens its
#                         game-control stream to this server; each olGameRequest*Session on it is
#                         answered with olGameSessionDenied / End / Closed (one string) or not at
#                         all, one item per request in turn (the last one repeats)
H2H_RECON_GAMECONTROL = ([] if LAYOUT.install else
                         [w.strip() for w in os.environ.get('OLSERVER_H2H_GAMECONTROL', '').split(',') if w.strip()])
_gamecontrol_count = [0]
GAME_CONTROL_PING = 10.0      # seconds between olServerPing on a C2 game-control stream
# OLSERVER_H2H_INNINGS=<1..9>  test switch (c2-round2.md): game_option.view {"game_type":"EXHIBITION"}
#                         (asked by the Online Rated match modules before the ball game) is answered
#                         with that many innings, so a test game reaches its end quickly. Both copies'
#                         servers must use the same value. Off by default (the empty answer).
H2H_TEST_INNINGS = os.environ.get('OLSERVER_H2H_INNINGS', '').strip()


def h2h_test_options(req):
    """(text, kind) for game_option.view EXHIBITION under OLSERVER_H2H_INNINGS, else None."""
    if LAYOUT.install or not H2H_TEST_INNINGS or req['name'] != 'game_option.view':
        return None
    q = req['params'] if isinstance(req['params'], dict) else params_of(req['params'])
    if not isinstance(q, dict) or q.get('game_type') != 'EXHIBITION':
        return None
    innings = max(1, min(9, int(H2H_TEST_INNINGS)))
    return envelope(h2h_options_xml(innings, 'Veteran')), f'test: {innings} innings (OLSERVER_H2H_INNINGS)'


def h2h_options_xml(innings, difficulty):
    response = ET.Element('response')
    mini_node(response, 'game_options', innings=innings, hitting_difficulty=difficulty,
              pitching_difficulty=difficulty, guess_pitch='Off', quick_counts='Off', strike_zone='On',
              hot_zones='Off', balks='Off', umpire_accuracy='Perfect', umpire_close_plays='Perfect',
              ejections='Off', injuries='Off', presentation_mode='Broadcast', extra_innings_runner='On')
    return mini_xml(response)
GAMECONTROL_ANSWERS = {'denied': 'olGameSessionDenied', 'end': 'olGameSessionEnd', 'closed': 'olGameSessionClosed'}

# Installed head-to-head requires the opt-in in pvp.json beside this file.
# The launcher can disable pairing for this process, including development runs.
ONLINE_OFF = False
_pvp = {}


def pvp_setup():
    """(module, config) for the head-to-head search, or None when it is off."""
    global ACCOUNT_ID, USER_NAME, MINI_OWNERS
    if ONLINE_OFF:
        return None
    if 'config' not in _pvp:
        _pvp['config'] = None
        config_path = Path(HERE) / 'pvp.json'
        if LAYOUT.install:
            if config_path.exists():
                try:
                    module = load_adjacent('pvp_match')
                    ticket = bytes(session_ticket(Writer()).b)
                    files = [os.path.abspath(__file__), os.path.join(HERE, 'pvp_match.py')]
                    _pvp['config'] = module.Config.from_runtime(config_path, BIND, ticket, USER_NAME, files,
                                                               PORT, LAYOUT)
                except (OSError, ValueError) as error:
                    _pvp['error'] = str(error)
        elif os.environ.get('OLSERVER_PVP_SERVICE', '').strip():
            module = load_adjacent('pvp_match')
            ticket = bytes(session_ticket(Writer()).b)
            files = [os.path.abspath(__file__), os.path.join(HERE, 'pvp_match.py')]
            _pvp['config'] = module.Config.from_environment(os.environ, BIND, ticket, USER_NAME, files, PORT)
        if _pvp['config'] is not None:
            _pvp['module'] = module
            config = _pvp['config']
            if config.friend is not None:
                ACCOUNT_ID, USER_NAME = config.friend.login_account, config.name
                MINI_OWNERS = (ACCOUNT_ID, *MINI_OWNERS[1:])
                config.ticket = bytes(session_ticket(Writer()).b)
            _pvp['config'].on_settled = h2h_record_result
            _pvp['config'].dd_freeze = freeze_dd_squad
            _pvp['config'].dd_restore = restore_dd_squad
            _pvp['config'].dd_bind = bind_dd_squads
            _pvp['config'].ranked_prepare = ranked_prepare
            _pvp['config'].event_prepare = event_prepare
            _pvp['config'].event_current = event_is_current
            _pvp['config'].event_validate_peer = validate_event_peer
            _pvp['config'].br_prepare = br_prepare
            _pvp['config'].br_run_open = br_run_open
            _pvp['config'].br_validate_peer = validate_br_peer
    return (_pvp['module'], _pvp['config']) if _pvp['config'] is not None else None


_h2h_tasks = set()    # settlement tasks of ended head-to-head matches (kept referenced)


# ---------------------------------------------------------------- Diamond Dynasty Battle Royale
BR_PROGRAM_ID = 20099
BR_SQUAD_TYPE = 1
BR_INNINGS = 3
BR_CHOICES = (519520, 519521, 519522, 519523, 519524)
BR_REWIND, BR_FLAWLESS = BR_CHOICES[-2:]
BR_STREAK = ((3, 75, 79), (6, 80, 84), (9, 85, 89), (12, 90, 99))
BR_FIELD = ('C', '2B', 'LF', '1B', '3B', 'SS', 'CF', 'RF')
BR_ROUNDS = (*[('lineup', pos) for pos in BR_FIELD], ('lineup', 'DH'),
             *[('starters', 'SP')] * 5, *[('relief', 'RP')] * 8, *[('bench', 'DH')] * 4)


def br_enabled():
    setup = pvp_setup()
    return setup is not None and BR_MODE in setup[1].modes


def br_data(state, *, create=False):
    if create:
        return state.setdefault('h2h', {}).setdefault(BR_MODE, {})
    return state.get('h2h', {}).get(BR_MODE, {})


def br_cards():
    return {c['item_id']: c for c in all_cards()
            if c.get('roster_player_id', 0) > 0 and c.get('display_position') in FIELD_NUMBER}


def br_fits(card, position):
    primary = card['display_position']
    if position == 'SP':
        return primary == 'SP'
    if position == 'RP':
        return primary in ('RP', 'CP')
    if primary in ('SP', 'RP', 'CP'):
        return False
    return position == 'DH' or position == primary or position in (
        card.get('display_secondary_positions') or '').split(',')


def br_order(cards, seed, context):
    return sorted(cards, key=lambda c: (-RARITY_ID.get(c['rarity'], 0),
                  hashlib.sha256(f'{seed}:{context}:{c["item_id"]}'.encode()).digest(), c['item_id']))


def br_field_offers(cards, seed):
    """Give every fielding position four choices without sharing athletes across those rounds."""
    eligible = [br_order((c for c in cards.values() if br_fits(c, pos)), seed, pos) for pos in BR_FIELD]
    slots = [None] * (4 * len(BR_FIELD))
    places = {}

    def assign(slot, seen, diamonds):
        for card in eligible[slot // 4]:
            if diamonds and card['rarity'] != 'Diamond':
                break
            player = card['roster_player_id']
            if player in seen:
                continue
            seen.add(player)
            previous = places.get(player)
            if previous is None or assign(previous, seen, diamonds):
                places[player] = slot
                slots[slot] = card['item_id']
                return True
        return False

    # Start by maximizing the Diamond slots, then fill any gaps from the installed catalogue.
    for slot in range(len(slots)):
        assign(slot, set(), True)
    for slot, item in enumerate(slots):
        if item is None and not assign(slot, set(), False):
            raise ValueError('The installed catalogue cannot fill four offers for every field position.')
    return [slots[i:i + 4] for i in range(0, len(slots), 4)]


def br_offer(run, cards):
    index = len(run['picks'])
    if index == len(BR_ROUNDS):
        return []
    if index < len(BR_FIELD):
        return run['field_offers'][index]
    _, position = BR_ROUNDS[index]
    used = {cards[item]['roster_player_id'] for item in run['picks']}
    options = []
    for card in br_order((c for c in cards.values() if br_fits(c, position)), run['seed'], index):
        player = card['roster_player_id']
        if player not in used:
            options.append(card['item_id'])
            used.add(player)
            if len(options) == 4:
                return options
    raise ValueError('The installed catalogue cannot fill four offers for this draft round.')


def br_save_offer(run, cards):
    run['offer'] = br_offer(run, cards)
    if run['offer']:
        rarities = [cards[item]['rarity'] for item in run['offer']]
        run['offer_rarities'].append(rarities)


def br_squad(run):
    squad = {group: [] for group in _DD_ROSTER_SIZES}
    for (group, pos), item in zip(BR_ROUNDS, run.get('picks', ())):
        squad[group].append([item, FIELD_NUMBER[pos]] if group == 'lineup' else item)
    return squad


def validate_br_squad(saved, cards):
    ids = _dd_roster_ids(saved)
    if any(item not in cards for item in ids):
        raise ValueError('A Battle Royale card is missing from the installed catalogue.')
    if len({cards[item]['roster_player_id'] for item in ids}) != 26:
        raise ValueError('A Battle Royale squad must contain 26 different players.')
    if (any(not br_fits(cards[item], BR_FIELD_POSITION[pos]) for item, pos in saved['lineup'])
            or any(not br_fits(cards[item], 'DH') for item in saved['bench'])
            or any(not br_fits(cards[item], 'SP') for item in saved['starters'])
            or any(not br_fits(cards[item], 'RP') for item in saved['relief'])):
        raise ValueError('A Battle Royale player is in an ineligible roster slot.')


BR_FIELD_POSITION = {number: pos for pos, number in FIELD_NUMBER.items() if number}


def br_run_open(run_id):
    try:
        data = br_data(load_state(migrate_team=False))
    except StateUnreadable:
        return False
    run = data.get('runs', {}).get(str(run_id), {})
    return data.get('active_run') == run_id and bool(run) and not run.get('closed')


def br_prepare():
    try:
        state = load_state()
    except StateUnreadable as error:
        raise ValueError('Battle Royale progress could not be read.') from error
    data = br_data(state)
    run_id = data.get('active_run')
    run = data.get('runs', {}).get(str(run_id), {})
    if run.get('closed') or len(run.get('picks', ())) != len(BR_ROUNDS):
        raise ValueError('Finish a Battle Royale draft before starting matchmaking.')
    squad = br_squad(run)
    validate_br_squad(squad, br_cards())
    return run_id, freeze_dd_squad(state=state, drafted=(squad, run))


def validate_br_peer(snapshot):
    validate_br_squad(snapshot['roster'], br_cards())
    if any(snapshot['captains']) or any(snapshot['levels']):
        raise ValueError('Battle Royale drafts do not use owned-squad boosts.')


def br_start(data, cards):
    run_id = data.get('next_run', 0) + 1
    seed = os.urandom(16).hex()
    rewards = {}
    for wins, lo, hi in BR_STREAK:
        pool = br_order((c for c in cards.values() if event_series(c) == 'liveseries'
                         and lo <= c['ovr'] <= hi), seed, f'reward-{wins}')
        if not pool:
            raise ValueError(f'The installed catalogue has no {lo}–{hi} OVR run reward.')
        rewards[str(wins)] = pool[0]['item_id']
    # Minimum reserves for the flexible rounds, including three alternatives in the last round.
    for pos, minimum in (('DH', 16), ('SP', 8), ('RP', 11)):
        if len({c['roster_player_id'] for c in cards.values() if br_fits(c, pos)}) < minimum:
            raise ValueError('The installed catalogue cannot support a complete Battle Royale draft.')
    run = {'seed': seed, 'picks': [], 'pick_rarities': [], 'offer_rarities': [],
           'field_offers': br_field_offers(cards, seed), 'wins': 0, 'losses': 0, 'reward_cards': rewards}
    br_save_offer(run, cards)
    data['active_run'] = data['next_run'] = run_id
    data.setdefault('runs', {})[str(run_id)] = run
    return run_id, run


def br_lineup(run_id, run):
    roster = current_squad(br_squad(run))
    xml = lineup_reply(roster, {'name': 'Battle Royale'}, mini=True)
    root = ET.fromstring(xml) if xml else ET.fromstring(
        '<response><arena_lineups><stats ovr="0" con="0" pwr="0" spd="0" def="0" pit="0"/><lineup/><bench/><starters/><relief/></arena_lineups></response>')
    lineup = root.find('arena_lineups')
    lineup.attrib.update(id=str(run_id or 0), arena_team_id=str(run_id or 0),
                         draft_state=str(len(run['picks']) if run else -1),
                         wins=str(run.get('wins', 0)), losses=str(run.get('losses', 0)))
    return root


def br_offer_view(run, cards):
    root = ET.Element('response')
    items = ET.SubElement(root, 'arena_cards')
    count = len(run.get('picks', ()))
    offers = run.get('offer', ())
    counts = dict.fromkeys((rarity.lower() for rarity in RARITY_ID), 0)
    counts['diamond'] = max(0, len(BR_ROUNDS) - count)
    if offers and all(cards[item]['rarity'] != 'Diamond' for item in offers):
        counts['diamond'] -= 1
        counts[cards[offers[0]]['rarity'].lower()] = 1
    mini_node(root, 'draft_state', draft_round=count + 1, round=count + 1)
    # The original tag spelling is unknown. The client compares this script hash at 0x32a8d0.
    mini_node(root, 'br_rarity_apepb_z093', **counts)
    for item in offers:
        card = cards[item]
        row = program_card_item(card, 1, tag='arena_card')
        position = card['display_position']
        row.attrib.update(item_mlb_player_id=str(item),
                          role=str({'SP': 0, 'RP': 1, 'CP': 2}.get(position, 7)),
                          is_hitter=str(int(br_fits(card, 'DH'))))
        items.append(row)
    return root


def br_reward_row(parent, wins, *, card=None, pack=0, earned=False, flawless=False):
    if card:
        node = program_card_item(card, 1, tag='card')
    elif pack:
        node = ET.Element('card', {key: str(value) for key, value in program_pack_fields(pack).items()})
    else:
        low, high = next((low, high) for threshold, low, high in BR_STREAK if threshold == wins)
        label = f'{low}–{high} OVR Player' if wins < 12 else '90+ OVR Player'
        rarity = 'Silver' if wins == 3 else 'Gold' if wins == 6 else 'Diamond'
        node = ET.Element('card', id='0', item_id='0', type_id='0', quantity='1', name=label,
                          rarity_id=str(RARITY_ID[rarity]))
    node.attrib.update(wins_num=str(wins), earned=str(int(earned)), flawless=str(int(flawless)))
    parent.append(node)


def br_reward_view(run, cards, *, entry=False):
    root = ET.Element('response')
    rewards = ET.SubElement(root, 'rewards')
    wins, losses = run.get('wins', 0), run.get('losses', 0)
    complete = len(run.get('picks', ())) == len(BR_ROUNDS)
    br_reward_row(rewards, 0, pack=SHOW_PACK, earned=complete)
    for threshold, _, _ in BR_STREAK:
        br_reward_row(rewards, threshold, card=cards.get(run.get('reward_cards', {}).get(str(threshold))),
                      earned=wins >= threshold)
    br_reward_row(rewards, 12, pack=BR_FLAWLESS, earned=wins == 12 and losses == 0, flawless=True)
    upcoming = ET.SubElement(root, 'upcoming')
    for threshold, _, _ in BR_STREAK:
        if wins < threshold:
            card = cards.get(run.get('reward_cards', {}).get(str(threshold)))
            if card:
                br_reward_row(upcoming, threshold, card=card)
                upcoming.attrib.update(upcoming[0].attrib)
            break
    mini_node(root, 'over', over=int(bool(run.get('closed'))))
    mini_node(root, 'program', id=BR_PROGRAM_ID)
    if entry:
        exclusives = ET.SubElement(root, 'item_exclusives')
        for card in program_choice_preview(BR_FLAWLESS):
            exclusives.append(program_card_item(card, 1, tag='item_exclusive'))
    return root


def br_end_run(state, run, reason):
    if run.get('closed'):
        return []
    run['closed'] = reason
    if len(run['picks']) != len(BR_ROUNDS):
        return []
    shop = state.setdefault('pack_shop', {})
    grant_owned_pack(shop, SHOW_PACK)
    paid = [{'pack': SHOW_PACK}]
    for threshold, _, _ in BR_STREAK:
        if run['wins'] >= threshold:
            item = run['reward_cards'][str(threshold)]
            if card := card_by_id(item):
                grant_card_copies(state, card, 1)
                paid.append({'card': item})
            else:
                run.setdefault('unavailable_rewards', []).append(item)
    if run['wins'] == 12 and run['losses'] == 0:
        grant_owned_pack(shop, BR_FLAWLESS)
        paid.append({'pack': BR_FLAWLESS})
    run['rewards'] = paid
    return paid


BR_MUTATIONS = frozenset(('arena_gauntlet.pay_gauntlet', 'arena_squad.pick_card',
                          'arena_squad.delete_gauntlet'))
BR_RUN_ACTIONS = frozenset(('arena_squad.view_picks', 'arena_squad.pick_card',
                            'arena_squad.view_rewards', 'arena_squad.delete_gauntlet'))
BR_SQUAD_ACTIONS = frozenset(('arena_squad.view_lineup', 'arena_squad.swap_player',
                              'arena_squad.assign_player', 'arena_squad.swap_position',
                              'arena_squad.generate_lineup', 'arena_team.view'))


def br_reply(name, params):
    is_br_rpc = name.startswith('arena_gauntlet.') or name in BR_RUN_ACTIONS
    if not is_br_rpc and name not in BR_SQUAD_ACTIONS:
        return None
    query = params_of(params)
    typed = isinstance(query, dict) and str(query.get('squad_type')) == str(BR_SQUAD_TYPE)
    if not (is_br_rpc or typed):
        return None

    def refuse(message):
        return envelope(status=1, message=escape_mini_attr(message)), 'refused'

    if not br_enabled():
        return refuse('Battle Royale is disabled on this local server.')
    if not isinstance(query, dict):
        return refuse('Invalid Battle Royale request.')

    def draft_log(run_id, run):
        if not run['offer']:
            return f'BR entry {run_id}: draft complete'
        rarities = ', '.join(run['offer_rarities'][-1])
        return f'BR entry {run_id} draft round {len(run["picks"]) + 1}: {rarities}'
    if name == 'arena_gauntlet.get_gauntlet_price':
        return envelope('<response><gauntlet_price price="0"/></response>'), 'BR entry price'

    state = load_state(migrate_team=False)
    data = br_data(state, create=True)
    run_id = data.get('active_run')
    run = data.get('runs', {}).get(str(run_id), {})
    requested = query.get('arena_team_id')
    # Zero (and the usual DD team ID) are the native menu's unspecified/current team sentinels.
    if (name in BR_RUN_ACTIONS and requested not in (None, 0, '0', DD_TEAM_ID, str(DD_TEAM_ID))
            and str(requested) != str(run_id)):
        if name == 'arena_squad.delete_gauntlet':
            return envelope('<response/>'), 'BR forfeit already processed'
        return refuse('This Battle Royale entry is no longer active.')
    if name == 'arena_squad.view_lineup':
        return envelope(mini_xml(br_lineup(run_id, run))), 'BR draft squad'
    if name == 'arena_team.view':
        if query.get('player_id') != ACCOUNT_ID:
            return refuse('Unknown local Battle Royale player.')
        team = {**TEAM_PRESENTATION_DEFAULTS, **state.get('arena_team', {}), 'id': DD_TEAM_ID, 'br_free': 1}
        # The stock UI refreshes its own type-1 team after clearing the entry.
        # An empty roster still carries the club identity and the free-entry flag.
        return envelope(team_reply(current_squad(br_squad(run)), team, allow_empty=True)), 'BR draft team'
    if name == 'arena_squad.delete_gauntlet':
        board = getattr(pvp_setup()[1], 'game_control', None)
        if run and board and board.entry_pending(br_run=run_id):
            return refuse('Wait for the previous Battle Royale result before forfeiting.')
        if run:
            if not run.get('closed'):
                br_end_run(state, run, 'forfeit')
            data['active_run'] = None
            save_state(state)
        return envelope('<response/>'), 'BR forfeit'
    cards = br_cards()
    try:
        if name == 'arena_gauntlet.pay_gauntlet':
            if not run or run.get('closed'):
                run_id, run = br_start(data, cards)
                save_state(state)
            return envelope('<response/>'), draft_log(run_id, run)
        if name in ('arena_gauntlet.entry', 'arena_squad.view_rewards'):
            return envelope(mini_xml(br_reward_view(run, cards, entry=name == 'arena_gauntlet.entry'))), 'BR rewards'
        if name == 'arena_squad.view_picks':
            return envelope(mini_xml(br_offer_view(run, cards))), 'BR draft offers'
        if name == 'arena_squad.pick_card':
            item = query.get('item_mlb_player_id')
            if type(item) is str and item.isascii() and item.isdecimal() and len(item) <= 10:
                item = int(item)
            if not run or run.get('closed') or type(item) is not int:
                return refuse('Start a Battle Royale draft and select a card.')
            if run['picks'] and item == run['picks'][-1]:
                return envelope('<response/>'), 'BR draft pick already processed'
            if item not in run['offer']:
                return refuse('Select a card from the current Battle Royale offers.')
            run['picks'].append(item)
            run['pick_rarities'].append(cards[item]['rarity'])
            br_save_offer(run, cards)
            if len(run['picks']) == len(BR_ROUNDS):
                validate_br_squad(br_squad(run), cards)
            save_state(state)
            return envelope('<response/>'), draft_log(run_id, run)
    except (ValueError, KeyError) as error:
        return refuse(str(error) if isinstance(error, ValueError) else 'Restore the saved draft catalogue before continuing.')
    return refuse('This Battle Royale squad operation is unavailable.')



# IDs are the edition UUIDs in the installed catalogue. Six 99 OVR editions per set.
# Local rule: BR Flawless 12-0 uses this same pool with one pick pending a retail capture.
BR_FLAWLESS_POOL = (
    '86e8bebff83780f707e3428a3711c2fc', 'ee6440fae92f53bf4429b21e7f886d17',
    '1c9261a8e404615b4bb8bdaee81fa0d7', '416375086af8dc738b089e393d177725',
    'ed65d29dbae22c48a8a59a8c6b7ef102', '0d892db620a99268d105ca5490d94d13',
    '6af90263cfef090d63ca7af8509b775d', '11b2988b7bfd6d90be985131502814be',
    '7aa2deff124d9532b2fd1320635e2b71', '6fdceb5c446f700471d211a98c875149',
    '8e7b7b0a23152d1de94f5cb6b3f3cb8a', 'b7be11f1c3a8aba967e0a54a2fb2bd21',
    'c12a34983b37ecfd4778ebb5bd7809b4', '014da5b73b920833ca827999c0462030',
    '5c3f4e8fbf5a96a3fea58f30d976848e', '7cf64721b76a6355fe9ee5a3ba6b72d6',
    'db8fd996bde03224bfb6808f56734712', 'f9c8456cea28b26ecfa01b951351fc76',
    'c36c3d7e84c2823e397bdbb28a240b0a', '26927c12b1f71e3e4b13b550305bb8c5',
    '064b14cca89b2918f0a332470da2cebf', '4e36c7212974acfbc9cc502f8c9297be',
    '215b8dd1a29cc2f9c21ed47186fe05e6', '01b8230294960d45c8613a2a3d7caec0',
    '5f167cfe2bb7b3a1a03724db3e95a818', 'c6cc6d6fe6b0ba0eeef93f6e0501bbeb',
    '6a878e164861d528050e8fe8d1025267', '5578430811d9c473602a403ea8ad8500',
    'f7bc62a37656d71fe8a18d363690db7f', 'd033aff6993bb00a70857e13ed2830c7',
)

BR_MISSIONS = (
    ('wins', 'Win 1 Battle Royale Game', 1, 1, 'WIN'),
    ('flawless', 'Go 12-0 in One Battle Royale Entry', 1, 20, 'WIN'),
    ('nine', 'Win 9+ Games in One Battle Royale Entry', 1, 10, 'WIN'),
    ('entry_pxp', 'Earn 4,000 Parallel XP in a Single BR Entry', 4000, 10, 'PXP'),
    ('pxp', 'Earn 15,000 Parallel XP in BR Games', 15000, 15, 'PXP'),
    ('pitching_strikeouts', 'Tally 20 Strikeouts in BR Games', 20, 5, 'K'),
    ('total_bases', 'Tally 100 Total Bases in BR Games', 100, 5, 'TB'),
    ('stolen_bases', 'Tally 5 Stolen Bases in BR Games', 5, 5, 'SB'),
)

_BR_SILVER, _BR_GOLD, _BR_DIAMOND = BR_CHOICES[:3]
# Ordered native edition IDs from the PS5 Battle Royale Forever program.
BR_PROGRAM_REWIND_POOLS = {
    _BR_SILVER: (56342, 56341, 56338, 56339, 28962, 58323, 58275, 58324, 58915,
                 58916, 58914, 58913, 59465, 59467, 43847, 59464, 59872, 59873, 43891,
                 53247, 28614, 29689, 28968, 60381, 53210, 60665, 60666, 60667),
    _BR_GOLD: (56335, 56337, 56158, 56344, 58319, 58320, 58322, 58321, 58917,
               58919, 58920, 58918, 59461, 59462, 59460, 59414, 60378, 29259, 59871,
               59870, 60380, 60379, 60377, 43886, 51620, 43872, 43224, 39616),
    _BR_DIAMOND: (56334, 56326, 56332, 56324, 58326, 58328, 58327, 58329, 58922,
                  58924, 58923, 58921, 59459, 59415, 59458, 59457, 59868, 59867, 59869,
                  59862, 60374, 60376, 60373, 60375, 60659, 60452, 60442, 60463),
}
BR_TIER_PACKS = (
    _BR_SILVER, 0, _BR_GOLD, _BR_SILVER, _BR_GOLD, _BR_DIAMOND, _BR_SILVER, BR_REWIND, _BR_GOLD, _BR_DIAMOND,
    _BR_SILVER, _BR_GOLD, 0, BR_REWIND, _BR_DIAMOND, _BR_SILVER, _BR_GOLD, BR_REWIND, _BR_DIAMOND, BR_REWIND,
    _BR_SILVER, _BR_GOLD, _BR_DIAMOND, BR_REWIND, 510005, _BR_DIAMOND, BR_REWIND, _BR_SILVER, _BR_GOLD, BR_REWIND,
    _BR_DIAMOND, SHOW_PACK, 511103, BR_REWIND, 0, 511104, BR_REWIND, 511105, SHOW_PACK, BR_REWIND,
)


# 1.00 disc pack faces (CROSS/LIVE); Flawless Rewind has no base face and keeps the standard pack.
BR_PACK_TEXTURES = {_BR_SILVER: 'CPACK_BR_PRO_SILVER', _BR_GOLD: 'CPACK_BR_PRO_GOLD',
                    _BR_DIAMOND: 'CPACK_BR_PRO_DIAMOND', BR_FLAWLESS: 'CPACK_BR_FLAWLESS'}


def br_choice_packs():
    definitions = zip(BR_CHOICES, ('Program Rewind Silver', 'Program Rewind Gold', 'Program Rewind Diamond',
                                   'Flawless Rewind', 'BR Flawless 12-0'),
                      ('Silver', 'Gold', 'Diamond', None, None), (4, 4, 4, 2, 1))
    packs = {}
    for pid, name, rarity, picks in definitions:
        texture = BR_PACK_TEXTURES.get(pid, 'PACK_THESHOW')
        pool = BR_PROGRAM_REWIND_POOLS.get(pid)
        description = (f'Choose {picks} of {len(pool)} {rarity} Battle Royale Exclusive player items.'
                       if pool else f'Choose {picks} of 30 Diamond player items.')
        packs[pid] = dict(id=pid, name=name, source='base', cost=0, texture=texture,
                          rounds=[{'picks': picks, 'options': pool}] if pool else [],
                          description=description, br_picks=picks, recorded_rewind=pool is not None)
    return packs


def br_choice_offer(pack):
    by_uuid = {c['uuid']: c for c in br_cards().values() if c['ovr'] == 99 and c['rarity'] == 'Diamond'}
    chosen = {by_uuid[uuid]['item_id']: by_uuid[uuid] for uuid in BR_FLAWLESS_POOL if uuid in by_uuid}
    if len(chosen) < pack['br_picks']:
        raise ShopRefusal(CHOICE_IMPORT_REQUIRED)
    return [{'picks': pack['br_picks'], 'options': list(chosen)}], chosen


def br_program_tiers():
    for level, (threshold, pack) in enumerate(zip((*range(5, 101, 5), *range(110, 301, 10)), BR_TIER_PACKS), 1):
        xp = {10: 5000, 20: 10000, 30: 20000, 40: 30000}.get(level, 0)
        stubs = {2: 2500, 13: 5000, 35: 20000}.get(level, 0)
        yield PathTier(level, threshold, stubs, pack, xp=xp), {25: 5, 32: 20, 39: 50}.get(level, 1)


def br_program_view(state):
    data = br_data(state)
    points = data.get('points', 0)
    run = data.get('runs', {}).get(str(data.get('active_run')), {})
    tiers = list(br_program_tiers())
    reached = sum(tier.threshold <= points for tier, _ in tiers)
    name = 'Battle Royale Forever Program'
    fields = program_fields({})
    fields.update(id=BR_PROGRAM_ID, name=name, name_short=name, subtitle='Battle Royale Forever Tasks',
                  description='Complete BR Missions to earn Battle Royale points.',
                  tickets_earned=points, total_program_tickets=300, max_program_tickets=300, max_tickets=300,
                  percent_complete=points // 3, is_complete=int(points == 300), xp_earned=points,
                  xp_earned_apao34n_=points, current_level=max(1, reached), next_level=min(40, reached + 1),
                  xp_to_next_level=max(0, tiers[min(reached, 39)][0].threshold - points),
                  ui_type=2, max_bonus_tickets=BONUS_STEP, just_completed_program='False',
                  reward_unlocks_aaaa0aaa_yvx=reached, has_unlimited_reward='False',
                  remaining_time=max(0, EVENT_END - int(time.time())))
    root = ET.Element('response')
    program = mini_node(root, 'program', **fields)
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    goals = mini_node(stage, 'goals', id=BR_PROGRAM_ID, name='BR Missions', mode_name='Battle Royale',
                      description='Complete repeatable Battle Royale missions.',
                      type=2, is_group=1, is_complete=0, type_tab=0, tickets=0)
    for index, (key, label, target, points_award, unit) in enumerate(BR_MISSIONS, 1):
        current = data.get('units', {}).get(key, 0) % target
        display_target = {'flawless': 12, 'nine': 9}.get(key, target)
        if key == 'flawless':
            current = run.get('wins', 0) if not run.get('losses') else 0
        elif key == 'nine':
            current = min(run.get('wins', 0), 9)
        elif key == 'entry_pxp':
            current = run.get('pxp_thirds', 0) // 3 % target
        goal = mini_node(goals, 'goal', id=BR_PROGRAM_ID * 10 + index, name=label, description=label,
                         type=2, type_tab=0, mode_name='Battle Royale', tickets=points_award,
                         progress_current=current, progress_max=display_target, repeatable=1,
                         is_complete=int(current == display_target), mission_criteria_id=0,
                         preview_count=0, stat=unit)
        ET.SubElement(goal, 'items')
    rewards = ET.SubElement(program, 'rewards')
    previews = {}
    fields = ('id', 'item_id', 'type_id', 'uuid', 'team_id', 'roster_player_id', 'rarity_id', 'rank',
              'original_rank', 'first_name', 'last_name', 'name', 'position', 'display_position',
              'long_position', 'series', 'series_name', 'quantity', 'actionshot_handle', 'actionshot_id',
              'border_style', 'series_texture_name', 'series_year', 'set_name', 'no_sell')
    for tier, quantity in tiers:
        row = program_tier_row(rewards, tier, points, tier.level in data.get('claims', ()), preview_limit=0)
        row.find('item').set('quantity', str(quantity))
        if tier.pack_id not in BR_CHOICES:
            continue
        if tier.pack_id not in previews:
            rows = (program_card_item(card, 1).attrib for card in program_choice_preview(tier.pack_id))
            # The program repeats the same pack across many tiers. Send the card face
            # fields here. The normal pack opener supplies the full selected card.
            previews[tier.pack_id] = [{key: row[key] for key in fields if key in row} for row in rows]
        exclusives = row.find('item/item_exclusives')
        for card in previews[tier.pack_id]:
            ET.SubElement(exclusives, 'item_exclusive', card)
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(root)


def br_add_program_progress(state, data, run, receipt, view):
    units = data.setdefault('units', {})
    credits = {}
    if receipt['outcome'] == 'win':
        credits.update(wins=1, nine=int(run['wins'] == 9),
                       flawless=int(run['wins'] == 12 and run['losses'] == 0))
    record = view.get('record') or {}
    stats = (record.get('stats') or {}).get(view['side'], {})
    if record.get('outcome') == 'FINISHED' or receipt['completed_innings'] > 0:
        for key in ('pitching_strikeouts', 'total_bases', 'stolen_bases'):
            credits[key] = mission_count(stats.get('team', {}), key)
        drafted = set(run['picks'])
        won = receipt['outcome'] == 'win'
        squad = br_squad(run)
        pitchers = set(squad['starters'] + squad['relief'])
        thirds = 0
        for item, lines in stats.get('cards', {}).items():
            if item not in drafted:
                continue
            if item in pitchers:
                thirds += pitching_pxp(lines['pitching'], won)[0]
            thirds += 3 * batting_pxp(lines['batting'])[0]
        previous = run.get('pxp_thirds', 0)
        run['pxp_thirds'] = previous + thirds
        credits['entry_pxp'] = (run['pxp_thirds'] // 3 // 4000 - previous // 3 // 4000) * 4000
        previous = data.get('pxp_thirds', 0)
        data['pxp_thirds'] = previous + thirds
        credits['pxp'] = data['pxp_thirds'] // 3 - previous // 3
    before = data.get('points', 0)
    earned = 0
    for key, _, threshold, points, _ in BR_MISSIONS:
        amount = credits.get(key, 0)
        if amount:
            old = units.get(key, 0)
            units[key] = old + amount
            earned += (units[key] // threshold - old // threshold) * points
    data['points'] = min(300, before + earned)
    receipt['br_points'] = data['points'] - before
    claims = data.setdefault('claims', [])
    for tier, quantity in br_program_tiers():
        if tier.threshold > data['points'] or tier.level in claims:
            continue
        if tier.pack_id:
            shop = state.setdefault('pack_shop', {})
            for _ in range(quantity):
                grant_owned_pack(shop, tier.pack_id)
        if tier.stubs or tier.xp:
            profile = state.setdefault('profile', {})
            if tier.stubs:
                profile['stubs'] = profile.get('stubs', 0) + tier.stubs
            if tier.xp:
                queue_profile_xp(profile, tier.xp)
        claims.append(tier.level)
        receipt.setdefault('br_tiers', []).append(tier.level)


def settle_br_rewards(state, receipt, view):
    run_id = view['br_run']
    data = br_data(state)
    run = data['runs'][str(run_id)]
    record = view.get('record')
    receipt.update(br_run=run_id, sub_mode=DD_BR_SUBMODE,
                   completed_innings=casual_completed_innings(record) if record else 0)
    remember_paired_box(state, view, 'latest_br_box')
    if run.get('closed') or len(run.get('picks', ())) != len(BR_ROUNDS) or receipt['outcome'] not in ('win', 'loss'):
        return
    count = 'wins' if receipt['outcome'] == 'win' else 'losses'
    run[count] += 1
    br_add_program_progress(state, data, run, receipt, view)
    if run['wins'] == 12 or run['losses'] == 2:
        receipt['br_rewards'] = br_end_run(state, run, 'finished' if run['wins'] == 12 else 'eliminated')



# ---------------------------------------------------------------- Diamond Dynasty Events
EVENT_PROGRAM_ID = 20098
EVENT_SQUAD_TYPE = 2
EVENT_END = int(datetime.datetime(2037, 12, 31, 19, tzinfo=datetime.UTC).timestamp())
# Week zero starts on Monday 2026-11-30 at 00:00 UTC.
EVENT_ROTATION_START = int(datetime.datetime(2026, 11, 30, tzinfo=datetime.UTC).timestamp())
EVENT_WEEK_SECONDS = 7 * 24 * 60 * 60
EVENT_STREAK = ((3, 75, 79, 'Silver'), (6, 80, 84, 'Gold'), (9, 85, 89, 'Diamond'),
                (12, 90, 99, 'Diamond'))


class DDEvent(NamedTuple):
    id: str
    title: str
    description: str
    team_max: int
    player_min: int = 0
    player_max: int = 99
    pitcher_max: int = 99
    common_pitchers: bool = False
    series: tuple = ()
    teams: tuple = ()
    track: tuple = ()
    innings: int = 3
    difficulty: str = 'All-Star'


# Product IDs 519501–505 are season rewind and 519511–515 are streak rewind.
# The Events packs and all counts are from the PS5 track. The 12-win packs show no season there; except for the first
# one, their season is a local rotation.
EVENT_REWIND_PRODUCTS = (
    (519501, 3), (519502, 4), (519503, 2), (519504, 2), (519505, 2),
    (519512, 1), (519501, 3), (519513, 1), (519502, 4), (519514, 1),
    (519503, 2), (519515, 1), (519504, 4), (519511, 1), (519505, 2),
    (519512, 1), (519502, 4), (519513, 1), (519503, 3), (519514, 1),
    (519504, 4), (519515, 1), (519505, 3), (519512, 1), (519502, 4),
    (519514, 2), (519503, 3), (519515, 1), (519504, 4), (519513, 1),
    (519505, 3), (519514, 2), (519504, 4), (519515, 1), (511103, 1),
    (519513, 1), (511104, 1), (519514, 3), (511105, 1), (519515, 1),
)
EVENT_TRACK = tuple((wins, pack, count) for wins, (pack, count) in zip(
    (1, *range(5, 95, 5), *range(100, 301, 10)), EVENT_REWIND_PRODUCTS, strict=True))
EVENTS = {event.id: event for event in (
    DDEvent('moonshot-forever', 'Moonshot: Forever',
            'Any Batters and Common Pitchers^n^Max Pitcher Overall: 64 OVR', 99,
            pitcher_max=64, common_pitchers=True, track=EVENT_TRACK),
    DDEvent('april-monthly-awards', 'April Monthly Awards',
            'Monthly Awards, Topps Now and Live Series', 90, player_min=70,
            series=('Monthly Awards', 'Topps Now', 'Live Series'),
            track=((10, ('Matt Carpenter', 'Topps Now', 95), 1), (20, ('Sean Manaea', 'Topps Now', 97), 1))),
    DDEvent('kaiju-part-1', 'Kaiju, Part 1',
            'Kaiju, Incognito, Future Stars and Live Series', 95, player_min=70,
            series=('Kaiju', 'Incognito', 'Future Stars', 'Live Series'),
            track=((10, ('Lefty Grove', 'Kaiju', 95), 1), (20, ('Mike Mussina', 'Kaiju', 97), 1))),
    DDEvent('career-tribute', 'Career Tribute',
            'Awards, Signature, Great Race 98, Prime, Live Series, Tigers and Cardinals', 99, player_min=75,
            series=('Awards', 'Signature', 'Great Race 98', 'Prime', 'Live Series'), teams=(7, 24),
            track=((5, ('Lance Lynn', 'Signature', None), 1), (20, ('Xander Bogaerts', 'Signature', None), 1))),
)}
EVENT_ROTATION = tuple(EVENTS)
# Events dashboard banner (event@texture). The 1.00 disc has one generic 1024x512 banner; the
# 1.21 update has the retail banners, served when an update folder is present.
EVENT_BANNER_FALLBACK = 'EVENT_TECHTEST'
EVENT_BANNERS = {'moonshot-forever': 'EVENT_MOONSHOT_MILEHIGH', 'april-monthly-awards': 'EVENT_APRILMONTHLYAWARDS',
                 'kaiju-part-1': 'EVENT_KAIJU_THECITY'}


def event_banner_art(update_dir):
    return authored_preview_art(update_dir, tuple(dict.fromkeys(EVENT_BANNERS.values())), 'event', 521700)


def event_banner(event):
    name = EVENT_BANNERS.get(event.id)
    served = {entry[0] for entry in event_banner_art(UPDATE_DIR)['entries']}
    return name if name in served else EVENT_BANNER_FALLBACK


def events_enabled():
    setup = pvp_setup()
    return setup is not None and EVENT_MODE in setup[1].modes


def event_rotation():
    override = os.environ.get('OLSERVER_DD_EVENT')
    if override is not None:
        return EVENTS.get(override.strip()), None, EVENT_END
    week = math.floor((time.time() - EVENT_ROTATION_START) / EVENT_WEEK_SECONDS)
    end = EVENT_ROTATION_START + (week + 1) * EVENT_WEEK_SECONDS
    return EVENTS[EVENT_ROTATION[week % len(EVENT_ROTATION)]], week, end


def active_event():
    return event_rotation()[0]


def event_is_current(event_id, week):
    event, current_week, _ = event_rotation()
    return event is not None and (event.id, current_week) == (event_id, week)


def event_data(state, event, *, create=False):
    h2h = state.setdefault('h2h', {}) if create else state.get('h2h', {})
    mode = h2h.setdefault(EVENT_MODE, {}) if create else h2h.get(EVENT_MODE, {})
    return mode.setdefault(event.id, {}) if create else mode.get(event.id, {})


def forfeit_event_run(data):
    run_id = data['active_run']
    # Event awards are granted at each settled win. Closing an entry has no extra payout.
    data['runs'][str(run_id)]['closed'] = 'forfeit'
    data['active_run'] = None


def event_run_pending(event_id, run_id):
    setup = pvp_setup()
    return setup is not None and setup[1].game_control.event_pending(event_id, run_id)


def close_expired_event_runs(state, rotation, *, settled=None):
    current, week, _ = rotation
    if week is None:  # Manual overrides keep their existing entry behavior.
        return False
    changed = False
    for event_id, data in state.get('h2h', {}).get(EVENT_MODE, {}).items():
        run_id = data.get('active_run')
        if run_id is None:
            continue
        run = data['runs'][str(run_id)]
        if (event_id, run.get('week')) == (current.id, week):
            continue
        if settled != (event_id, run_id) and event_run_pending(event_id, run_id):
            continue
        forfeit_event_run(data)
        changed = True
    return changed


def load_event_state(rotation, *, migrate_team=True):
    state = load_state(migrate_team=migrate_team)
    if close_expired_event_runs(state, rotation):
        save_state(state)
    return state


def event_prepare():
    rotation = event_rotation()
    event, week, _ = rotation
    try:
        state = load_event_state(rotation)
    except StateUnreadable as error:
        raise ValueError('Event progress could not be read.') from error
    data = event_data(state, event) if event else {}
    run = data.get('active_run')
    if run is None:
        raise ValueError('Register a complete eligible squad for the active Event.')
    return event.id, week, run, freeze_dd_squad(event=event, state=state)


def validate_event_peer(event_id, snapshot):
    event = EVENTS.get(event_id)
    if event is None:
        raise ValueError('Unknown Event.')
    validate_event_squad(event, snapshot['roster'], all_cards())


def event_series(card):
    name = re.sub(r'[^a-z0-9]+', '', card.get('series', '').lower())
    return 'liveseries' if name in ('live', 'liveseries') else name


def event_card_allowed(event, card):
    ovr = card['ovr']
    if not card.get('is_hitter') and (
            ovr > event.pitcher_max or event.common_pitchers and card['rarity'] != 'Common'):
        return False
    if event.series and not (event_series(card) in {event_series({'series': series}) for series in event.series}
                             or card.get('team_id') in event.teams):
        return False
    return event.player_min <= ovr <= event.player_max


def event_pool(state, event):
    return [card for card in playable_cards(state) if card['quantity'] > 0 and event_card_allowed(event, card)]


def generate_event_squad(pool):
    squad = default_squad(pool)
    positions = {position for _, position in squad['lineup']}
    used = set(squad_ids(squad))
    names = {card['name'] for card in pool if card['item_id'] in used}
    for position in sorted(set(SLOT_TEXT) - positions):
        candidates = [card for card in pool if card.get('is_hitter') and card['name'] not in names]
        if not candidates:
            break
        card = next((card for card in candidates if SLOT_TEXT[position] in
                     {secondary.strip() for secondary in (card.get('display_secondary_positions') or '').split(',')}),
                    candidates[0])
        squad['lineup'].append([card['item_id'], position])
        names.add(card['name'])
    return squad


def edit_event_squad(squad, query, name, pool):
    from copy import deepcopy
    editable = deepcopy(squad)
    used = {position for _, position in editable['lineup']}
    editable['lineup'].extend([0, position] for position in sorted(set(SLOT_TEXT) - used))
    for group in ('bench', 'starters', 'relief'):
        editable[group].extend([0] * (_DD_ROSTER_SIZES[group] - len(editable[group])))
    if name == 'arena_squad.assign_player':
        changed = assign_squad_slot(editable, query, owned_ids={card['item_id'] for card in pool})
    else:
        changed = swap_squad_slots(editable, query)
    if not changed:
        return None
    editable['lineup'] = [row for row in editable['lineup'] if row[0]]
    for group in ('bench', 'starters', 'relief'):
        editable[group] = [item for item in editable[group] if item]
    return editable


def validate_event_squad(event, squad, inventory):
    try:
        ids = _dd_roster_ids(squad)
    except ValueError as error:
        raise ValueError('Fill every slot in your Event squad.') from error
    eligible = {card['item_id']: card for card in inventory if event_card_allowed(event, card)}
    if any(item not in eligible for item in ids):
        raise ValueError('Use eligible players in every Event squad slot.')
    if len({eligible[item]['roster_player_id'] for item in ids}) != 26:
        raise ValueError('Use only one card per player in your Event squad.')
    if (any(not eligible[item].get('is_hitter') for item in ids[:13])
            or any(eligible[item]['display_position'] != 'SP' for item in squad['starters'])
            or any(eligible[item]['display_position'] not in ('RP', 'CP') for item in squad['relief'])):
        raise ValueError('Use eligible hitters, starters and relievers in their roster groups.')
    if sum(eligible[item]['ovr'] for item in ids) // len(ids) > event.team_max:
        raise ValueError(f'Your team exceeds the Event limit of {event.team_max} OVR.')


def event_description(event, end):
    closes = datetime.datetime.fromtimestamp(end, tz=datetime.UTC).strftime('%B %d, %Y at %H:%M UTC')
    lines = [f'Ends {closes}', event.description]
    if event.player_min:
        lines.append(f'Min Player Overall: {event.player_min} OVR')
    lines.extend((f'Max Player Overall: {event.player_max} OVR',
                  f'Max Team Overall: {event.team_max} OVR', f'{event.innings}-Inning Games',
                  f'Difficulty: {event.difficulty}', 'Free Entries'))
    return '^n^'.join(lines)


def event_dashboard(state, event, end=EVENT_END):
    response = ET.Element('response')
    events = mini_node(response, 'events', has_event=int(event is not None))
    if event is None:
        return mini_xml(response)
    data = event_data(state, event)
    run = data.get('runs', {}).get(str(data.get('active_run')), {})
    wins = data.get('cumulative_wins', 0)
    preview = [tier[0] for tier in event.track if tier[0] > wins][:4]
    preview.extend([event.track[-1][0]] * (4 - len(preview)))
    mini_node(events, 'reg', state=2 if run else 1)
    mini_node(events, 'over', over=0)
    mini_node(events, 'squad', wins=run.get('wins', 0), losses=run.get('losses', 0), cum_wins=wins)
    ET.SubElement(events, 'rewards')
    detail = mini_node(events, 'event', name=event.title, id=event.id, description=event_description(event, end),
                       texture=event_banner(event), ovr_limit=event.team_max, stadium_id=0, program_id=EVENT_PROGRAM_ID,
                       end_time=end, innings=event.innings, difficulty=event.difficulty, tickets_earned=wins,
                       **{f'cumu_num_{i}': n for i, n in enumerate(preview, 1)})
    streaks = ET.SubElement(detail, 'streak_rewards')
    for threshold, low, high, rarity in EVENT_STREAK:
        band = f'{low}+' if high == 99 else f'{low}-{high}'
        mini_node(streaks, 'streak', wins=threshold, wins_num=threshold, rarity_id=RARITY_ID[rarity],
                  short_description=f'{band} Live Series {rarity}')
    return mini_xml(response)


def event_card_reward(product):
    name, series, ovr = product
    return next((card for card in all_cards() if card['name'] == name
                 and event_series(card) == event_series({'series': series}) and (not ovr or card['ovr'] == ovr)), None)


def event_program_view(state, event, end=EVENT_END):
    if event is None:
        return '<response/>'
    data = event_data(state, event)
    points = data.get('cumulative_wins', 0)
    claims = data.get('cumulative_claims', ())
    total = event.track[-1][0]
    count = len(event.track)
    reached = sum(threshold <= points for threshold, *_ in event.track)
    fields = program_fields({})
    next_threshold = event.track[min(reached, count - 1)][0]
    fields.update(id=EVENT_PROGRAM_ID, name=event.title, name_short=event.title, subtitle='Cumulative Wins',
                  description='Earn cumulative wins in this Event.',
                  tickets_earned=points, xp_earned=points, xp_earned_apao34n_=points,
                  total_program_tickets=total, max_program_tickets=total, max_tickets=total,
                  max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False', just_completed_program='False',
                  percent_complete=min(100, points * 100 // total), is_complete=int(points >= total),
                  current_level=max(1, reached), next_level=min(count, reached + 1),
                  xp_to_next_level=max(0, next_threshold - points), ui_type=4,
                  reward_unlocks_aaaa0aaa_yvx=reached, remaining_time=max(0, end - int(time.time())))
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    program_goal(program, points, maximum=total, goal_name='Cumulative Wins', show_xp_tier=False)
    rewards = ET.SubElement(program, 'rewards')
    for level, (threshold, product, quantity) in enumerate(event.track, 1):
        card = event_card_reward(product) if isinstance(product, tuple) else None
        row = program_tier_row(rewards, PathTier(level, threshold, 0, product if type(product) is int else 0,
                                                card=card),
                               points, threshold in claims,
                               preview_limit=None if product in EVENT_REWIND_POOLS else 4)
        item = row.find('item')
        item.set('quantity', str(quantity))
        item.set('no_sell', '1')
        if isinstance(product, tuple) and card is None:
            row.set('name', product[0])
            row.set('display_index', '0')
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def event_lineup(state, event, squad):
    roster = current_squad(squad)
    xml = lineup_reply(roster, {**state.get('arena_team', {}), 'name': 'Event Squad'}, mini=True,
                       parallels=owned_parallel_levels(state))
    if xml:
        root = ET.fromstring(xml)
        root.find('arena_lineups').set('ovr_limit', str(event.team_max))
        return mini_xml(root)
    return ('<response><arena_lineups><stats ovr="0"/><lineup/><bench/><starters/><relief/>'
            '</arena_lineups></response>')


def events_reply(name, params):
    if name == 'document.view_by_title':
        q = params_of(params)
        if isinstance(q, dict) and q.get('document_category') == 'DD_EVENT' and q.get('title') == 'Detailed Event Info':
            event, _, end = event_rotation() if events_enabled() else (None, None, None)
            if event is not None:
                return envelope(event_handbook(event, end)), 'Event handbook'
        return None
    is_event_rpc = name.startswith('arena_events.') or name == 'arena_squad.delete_event'
    if not is_event_rpc and not name.startswith('arena_squad.'):
        return None
    q = params_of(params)
    if not is_event_rpc and (not isinstance(q, dict) or str(q.get('squad_type')) != str(EVENT_SQUAD_TYPE)):
        return None
    if name in dd_squads.ACTIONS and name != 'arena_squad.generate_lineup':
        return envelope(status=1, message='This Event squad operation is unavailable.'), 'refused'
    rotation = event_rotation() if events_enabled() else (None, None, None)
    event, week, end = rotation
    if name == 'arena_events.view':
        state = load_event_state(rotation, migrate_team=False) if event else {}
        return envelope(event_dashboard(state, event, end)), 'Event dashboard'
    if event is None:
        return envelope(status=1, message='There is no active local Event.'), 'refused'
    state = load_event_state(rotation)
    data = event_data(state, event, create=True)
    if name in ('arena_events.view_stats', 'arena_events.view_stats_friends'):
        return envelope(event_standings(data)), 'Event standings'
    squad = data.get('squad')
    if name == 'arena_squad.delete_event':
        if data.get('active_run') is not None:
            forfeit_event_run(data)
            save_state(state)
        return envelope('<response/>'), 'Event forfeit'
    if name == 'arena_events.register':
        try:
            validate_event_squad(event, squad, event_pool(state, event))
        except ValueError as error:
            return envelope(status=1, message=escape_mini_attr(error)), 'refused'
        if data.get('active_run') is None:
            run = data['next_run'] = data.get('next_run', 0) + 1
            data['active_run'] = run
            data.setdefault('runs', {})[str(run)] = {'wins': 0, 'losses': 0, 'week': week}
            save_state(state)
        return envelope(event_dashboard(state, event, end)), 'Event entry'
    pool = event_pool(state, event)
    if squad is None or name == 'arena_squad.generate_lineup' and data.get('active_run') is None:
        squad = generate_event_squad(pool)
        cards = {card['item_id']: card for card in pool}
        ids = squad_ids(squad)
        if ids and sum(cards[item]['ovr'] for item in ids) // len(ids) > event.team_max:
            squad = generate_event_squad(sorted(pool, key=lambda card: card['ovr']))
        data['squad'] = squad
        save_state(state)
    if name in ('arena_squad.filter_inventory', 'arena_squad.view_inventory'):
        return envelope(filter_inventory(params, squad, state=state, inventory=pool)), 'Event inventory'
    if name == 'arena_squad.rarity_counts':
        return envelope(rarity_counts(params, squad, state.get('arena_team', {}), inventory=pool)), 'Event rarity counts'
    if name in ('arena_squad.get_filter', 'arena_squad.generate_lineup', 'arena_squad.view_lineup'):
        return envelope(event_lineup(state, event, squad)), 'Event squad'
    if name not in ('arena_squad.assign_player', 'arena_squad.swap_player', 'arena_squad.swap_position'):
        return envelope(status=1, message='This Event squad operation is unavailable.'), 'refused'
    edited = edit_event_squad(squad, q, name, pool)
    if edited is None:
        return envelope(status=1, message='Choose an eligible Event player and roster slot.'), 'refused'
    data['squad'] = edited
    save_state(state)
    return envelope(event_lineup(state, event, edited)), 'Event squad edit'


def event_handbook(event, end):
    response = ET.Element('response')
    text = mini_node(response, 'document', title='Event Info')
    text.text = '^n^^n^'.join((
        event.title + '^n^' + event_description(event, end),
        'Cumulative wins^n^Open View Rewards to see the prizes. Each cumulative milestone pays once. '
        'Your wins for this Event carry across entries and are saved when the rotation changes.',
        'Streak rewards^n^Each entry can earn the 3, 6, 9 and 12-win rewards once. '
        'One loss still leaves you eligible for every milestone, including a 12–1 run.',
        'Double elimination^n^A second loss ends the entry. You can enter again for free with an eligible squad. '
        'Re-entry resets the entry record and preserves cumulative wins.',
    ))
    return mini_xml(response)


def event_standings(data):
    response = ET.Element('response')
    runs = data.get('runs', {})
    leaderboard = mini_node(response, 'leaderboard', total=int(bool(runs)), page=1, total_pages=1)
    columns = ET.SubElement(response, 'leaderboard_columns')
    # The client renders Rank and Online ID separately and starts the stat descriptors at index 1.
    for name in ('rank', 'rating', 'entries', 'g', 'w', 'l', 'winpct'):
        mini_node(columns, 'column', name=name, display_name=name.upper())
    mine = ET.SubElement(response, 'my_stats')
    if runs:
        wins = sum(run['wins'] for run in runs.values())
        losses = sum(run['losses'] for run in runs.values())
        games = wins + losses
        setup = pvp_setup()
        row = dict(rank=1, username=setup[1].player_name() if setup else USER_NAME,
                   player_id=ACCOUNT_ID, rating=wins, entries=len(runs),
                   g=games, w=wins, l=losses, winpct=round(100 * wins / games, 5) if games else 0)
        mini_node(leaderboard, 'player', **row)
        mini_node(mine, 'player', **row)
    return mini_xml(response)


# Ordered native edition IDs for the Moonshot packs with complete PS5 previews. Only 12 Wins Season 1 is missing.
EVENT_REWIND_POOLS = {
    519501: (56462, 56463, 56840, 56839, 57420, 57421),
    519502: (57835, 57836, 57888, 57889, 57890, 57891, 57862, 58269,
             58268, 58462, 58463, 58465, 58466, 58478, 58468, 58469),
    519503: (58904, 58907, 59290, 59292, 59343, 59344, 59347, 59348, 59349, 59350),
    519504: (59483, 59864, 59895, 59897, 60009, 60011, 60074, 60075, 60188,
             60189, 60421, 60422, 60553, 60554, 60582, 60579, 60429, 60430),
    519505: (60433, 60434, 60766, 60761, 60436, 60469, 60445, 60471, 60475, 60440),
    519512: (58464, 58467, 58470),
    519513: (59160, 59291, 59345, 59346, 59351),
    519514: (59865, 59898, 60013, 60076, 60190, 60420, 60555, 60589, 60431),
    519515: (60435, 60763, 60459, 60462, 60712),
}


def event_choice_packs():
    packs = {}
    for start, label, minimum in ((519500, 'Events Rewind', 85), (519510, '12 Wins Rewind', 90)):
        streak = start == 519510
        for season in range(1, 6):
            pack = start + season
            pool = EVENT_REWIND_POOLS.get(pack)
            if not pool:
                description = 'Choose 1 local Diamond player item.'
            elif streak:
                description = f'Select 1 of any previous Event 12 Win Streak Reward player items from Season {season}.'
            else:
                description = f'Select 1 of any previous Season {season} Event Reward player items.'
            texture = 'CPACK_EVENT_WINREWARD' if streak else f'CPACK_EVENTREWIND_SEASON{season}'
            packs[pack] = dict(id=pack, name=f'{label} Season {season}',
                               source='update' if UPDATE_DIR else 'base', cost=0,
                               texture=texture if UPDATE_DIR else 'PACK_THESHOW',
                               description=f'{description} Items cannot be sold.',
                               event_local=pool is None, event_band=(minimum, season),
                               recorded_rewind=pool is not None,
                               rounds=[{'picks': 1, 'options': pool}] if pool else [])
    return packs


def event_choice_rounds(pack):
    minimum, season = pack['event_band']
    pool = sorted((card for card in all_cards() if card['ovr'] >= minimum
                   and event_series(card) == 'liveseries'), key=lambda card: card['item_id'])
    # A stable 12-card subset prevents unbounded menus and works with the base catalogue.
    ids = [card['item_id'] for card in pool[season - 1::5][:12]]
    return [{'picks': 1, 'options': ids}]


def settle_event_rewards(state, receipt, view):
    event = EVENTS[view['event_id']]
    data = event_data(state, event)
    run_id = view['event_run']
    run = data['runs'][str(run_id)]
    record = view.get('record')
    receipt.update(event_id=event.id, event_run=run_id, sub_mode=DD_EVENT_SUBMODE,
                   completed_innings=casual_completed_innings(record) if record else 0)
    remember_paired_box(state, view, 'latest_event_box')
    state['h2h'].get('casual_pending_xp', {}).pop(view['match_id'], None)
    if receipt['outcome'] not in ('win', 'loss') or run['losses'] >= 2:
        return
    if receipt['outcome'] == 'loss':
        run['losses'] += 1
        if run['losses'] >= 2 and data.get('active_run') == run_id:
            run['closed'] = 'eliminated'
            data['active_run'] = None
        return
    run['wins'] += 1
    total = data['cumulative_wins'] = data.get('cumulative_wins', 0) + 1
    awarded = receipt['event_rewards'] = []
    claims = run.setdefault('streak_claims', [])
    for threshold, low, high, rarity in EVENT_STREAK:
        if run['wins'] < threshold or threshold in claims:
            continue
        pool = sorted((card for card in all_cards() if event_series(card) == 'liveseries'
                       and low <= card['ovr'] <= high and card['rarity'] == rarity),
                      key=lambda card: card['item_id'])
        if pool:
            index = int.from_bytes(hashlib.sha256(f'{view["match_id"]}:{threshold}'.encode()).digest(), 'big')
            card = pool[index % len(pool)]
            grant_card_copies(state, card, 1)
            claims.append(threshold)
            awarded.append({'streak': threshold, 'card': card['item_id']})
    claims = data.setdefault('cumulative_claims', [])
    for threshold, product, quantity in event.track:
        if total < threshold or threshold in claims:
            continue
        if isinstance(product, tuple):
            card = event_card_reward(product)
            if card is None:
                continue
            grant_card_copies(state, card, quantity)
            reward = {'card': card['item_id']}
        else:
            shop = state.setdefault('pack_shop', {})
            for _ in range(quantity):
                grant_owned_pack(shop, product)
            reward = {'pack': product}
        claims.append(threshold)
        awarded.append({'cumulative': threshold, 'quantity': quantity, **reward})


def append_game_rewards(parent, rows, source=None):
    for award in rows:
        if len(parent) >= POST_GAME_REWARD_LIMIT:
            break
        # A catalogue change or a broken face must never prevent saving the XP path.
        try:
            card = card_by_id(award['card']) if 'card' in award else None
            if card is not None or 'pack' in award:
                post_game_reward(parent, source or award['source'], card=card, pack=award.get('pack'),
                                 quantity=award.get('quantity', 1))
        except Exception:
            continue


def append_event_post_game_rewards(parent, state, match_id):
    receipt = state.get('h2h', {}).get('matches', {}).get(match_id, {})
    if receipt.get('mode') != EVENT_MODE:
        return
    event = EVENTS.get(receipt.get('event_id'))
    append_game_rewards(parent, receipt.get('event_rewards', ()), event.title if event else 'Events')


def post_game_reward(parent, source, *, card=None, pack=None, quantity=1):
    """One card or pack in the Rewards window after a game. Only shown: it has been granted before."""
    if card is None:
        fields = program_pack_fields(pack)
        fields.update(quantity=quantity, position=0, role=0)
        reward = mini_node(parent, 'reward', **fields)
    else:
        reward = program_card_item(card, quantity, tag='reward')
        reward.set('role', str({'SP': 0, 'RP': 1, 'CP': 2}.get(card['display_position'], 7)))
        parent.append(reward)
    reward.attrib.update(source_name=source, qaction_eligible='0',
                         market_best_buy_price='0', quick_sell_value='0')


# ---------------------------------------------------------------- Diamond Dynasty 1v1 Ranked Seasons
RANKED_PROGRAM_ID = 20090
RANKED_START_RATING = 175
RANKED_RATING_STEP = 25
RANKED_FIRST_END_YEAR = 2037
RANKED_PROGRAM_END = int(datetime.datetime(2037, 12, 31, 19, tzinfo=datetime.UTC).timestamp())
# Division, rating (0 is the first game), displayed Stubs, pack, additional currency item.
RANKED_LADDER = (
    ('Spring Training', 0, 100, 510081, 0),
    ('Regular Season', 200, 500, 510082, 0),
    ('All-Star', 400, 750, 510020, 0),
    ('Pennant Race', 500, 1000, 519401, 0),
    ('Wild Card', 600, 1500, 519402, 0),
    ('Division Series', 700, 2000, 510083, 0),
    ('Championship Series', 800, 3000, 519403, 0),
    ('World Series', 900, 5000, 519404, 0),
    ('Bonus', 1000, 10000, 0, 1000),
    ('Bonus', 1100, 15000, 510052, 0),
    ('Bonus', 1200, 20000, 510053, 0),
)

# The observed pack counts are 1 or 2. Unread counts use one local pack.
RANKED_PROGRAM_REWARDS = (
    (519411, 1), (519415, 1), (519412, 1), (519411, 1), (519412, 1),
    (519413, 1), (519411, 1), (519414, 1), (519412, 1), (519413, 1),
    (519411, 1), (519412, 1), (519415, 1), (519414, 1), (519413, 1),
    (519411, 1), (519412, 1), (519414, 1), (519413, 1), (519414, 1),
    (519411, 2), (519412, 2), (519413, 1), (519414, 1), (519415, 1),
    (519413, 1), (519414, 1), (519411, 2), (519412, 2), (519414, 2),
    (519413, 2), (519415, 2), (511003, 1), (519414, 2), (0, 20000),
    (511004, 1), (519414, 2), (511005, 1), (510053, 1), (519414, 2),
)

# Thresholds and points from the observed mission list. Later entries, if any, are unknown.
RANKED_SOLO_INNINGS = (
    *((n, 5) for n in (9, 25, *range(50, 226, 25))),
    *((n, 10) for n in range(250, 501, 50)),
    *((n, 20) for n in range(550, 901, 50)), (950, 30),
)
RANKED_COOP_INNINGS = (
    (9, 5), *((n, 10) for n in (25, *range(50, 226, 25))),
    (250, 20), (300, 20), (350, 20), (500, 30), (600, 30), (650, 30),
)
RANKED_STATS = (
    ('hits', 'Hits', 15, 5), ('total_bases', 'Total Bases', 100, 10),
    ('pitching_strikeouts', 'Strikeouts', 25, 10), ('rbi', 'Runs Batted In', 50, 15),
)
RANKED_PXP = (('pxp', 'Parallel XP', 10000, 10), *(
    (f'pxp_{product}', f'Parallel XP with {name} Choice Pack players', 500, 5)
    for product, name in ((519401, 'Pennant Race'), (519402, 'Wild Card'),
                          (519403, 'Championship Series'), (519404, 'World Series'))
))
RANKED_MISSIONS = (
    ('Solo Missions', tuple(('innings', f'Play {n} Solo Ranked Innings', n, points)
                           for n, points in RANKED_SOLO_INNINGS), False),
    ('Solo Stats Missions', RANKED_STATS, True),
    ('Solo Parallel XP Missions', RANKED_PXP, True),
    ('Co-Op Missions', tuple(('coop_innings', f'Play {n} Co-Op Ranked Innings', n, points)
                             for n, points in RANKED_COOP_INNINGS), False),
)


def ranked_season(now=None):
    """The Forever rotation ends Dec 31 at 11 AM Pacific, then rolls over annually."""
    now = time.time() if now is None else now
    year = max(RANKED_FIRST_END_YEAR, datetime.datetime.fromtimestamp(now, datetime.UTC).year)
    end = datetime.datetime(year, 12, 31, 19, tzinfo=datetime.UTC)
    if now >= end.timestamp():
        end = end.replace(year=year + 1)
    return end.year, int(end.timestamp())


def ranked_record(state, year):
    seasons = state.get('h2h', {}).get(RANKED_MODE, {}).get('seasons', {})
    return seasons.get(str(year), {})


def ranked_division(rating):
    return max(i for i, (_, threshold, *_rest) in enumerate(RANKED_LADDER[:8]) if rating >= threshold)


def ranked_enabled():
    setup = pvp_setup()
    return setup is not None and RANKED_MODE in setup[1].modes


def validate_ranked_squad(state, ids):
    # The practice inventory is also an intentional local source of playable cards.
    cards = {card['item_id']: card for card in playable_cards(state) if card['quantity'] > 0}
    for item in ids:
        card = cards.get(item)
        if card is None or (card.get('set_name') or 'CORE').strip().upper() not in COLLECTION_SET_NAMES:
            raise ValueError('Select a complete eligible Season 6 Diamond Dynasty squad.')


def ranked_prepare():
    year, _ = ranked_season()
    return year, freeze_dd_squad(ranked_year=year)


def ranked_squad_check(state):
    return squad_check_xml(state, 6)


def squad_check_xml(state, season):
    response = ET.Element('response')
    rows = ET.Element('squads')
    slots = saved_squads(state, state.get('squad') or default_squad(cards(state)))
    owned = playable_ids(state)
    for index, slot in enumerate(slots.slots):
        roster = active_saved_squad(slot)
        if season == 6:
            if not state.get('arena_team'):
                break
            try:
                validate_ranked_squad(state, _dd_roster_ids(roster))
            except ValueError:
                continue
        elif not set(squad_ids(roster)) <= owned:
            continue
        mini_node(rows, 'squad', index=index, name=slots.name(index), is_szn_squad=0)
    mini_node(response, 'info', current_szn=season, is_squad_eligible=int(bool(len(rows))))
    response.append(rows)
    return mini_xml(response)


def ranked_hub_panel(state):
    year, _ = ranked_season()
    record = ranked_record(state, year)
    rating = record.get('rating', RANKED_START_RATING)
    division = ranked_division(rating)
    progress = ET.Element('progress')
    progress.attrib.update(rating_current=str(rating), rating_highest=str(record.get('highest_rating', rating)),
                           division_name=RANKED_LADDER[division][0], wins=str(record.get('wins', 0)),
                           losses=str(record.get('losses', 0)), show_ranked_record_aaaaaeaam_vx='1')
    # FRONTEND 0x4b89f0 evaluates this flag by its script hash, 0xc41c082e.
    rewards = ET.Element('ranked_seasons')
    for pack in (519414, 519413, 519415):
        mini_node(rewards, 'item_exclusive', **program_pack_fields(pack))
    return mini_xml(progress) + mini_xml(rewards)


def ranked_ladder_view(state):
    year, end = ranked_season()
    record = ranked_record(state, year)
    rating = record.get('rating', RANKED_START_RATING)
    peak = record.get('highest_rating', rating)
    division = ranked_division(rating)
    response = ET.Element('response')
    mini_node(response, 'info', id=year, season_id=year, end_time=end, season_end=end,
              end_date='12/31 @ 2:00 PM', content_season_name=6,
              program_id=RANKED_PROGRAM_ID, rating=rating, current_rating=rating, highest_rating=peak,
              division=division, division_name=RANKED_LADDER[division][0], games=record.get('games', 0),
              wins=record.get('wins', 0), losses=record.get('losses', 0),
              current_szn=6, requires_szn=1, is_coop=0)
    # The stock 0–900 progress bar reads a scalar at SEASONINFO.RATINGS.RATING.
    mini_node(response, 'ratings', rating=rating)
    rewards = ET.SubElement(response, 'rewards')
    claims = record.get('ladder_claims', ())
    for level, (name, threshold, stubs, pack, item_stubs) in enumerate(RANKED_LADDER, 1):
        row = program_tier_row(rewards, PathTier(level, threshold, stubs, pack), rating, level in claims)
        row.attrib.update(division=str(level - 1), division_name=name, rating=str(threshold),
                          games_required=str(int(level == 1)), stubs=str(stubs), xp='0', name=name)
        if item_stubs:
            row.find('item').set('quantity', str(item_stubs))
    return mini_xml(response)


def ranked_program_tiers():
    for level, (pack, quantity) in enumerate(RANKED_PROGRAM_REWARDS, 1):
        threshold = level * 5 if level <= 20 else level * 10 - 100
        yield PathTier(level, threshold, 0 if pack else quantity, pack), quantity if pack else 0


def ranked_program_view(state):
    season = state.get('h2h', {}).get(RANKED_MODE, {})
    progress = season.get('forever', {})
    points = progress.get('points', 0)
    reached = sum(tier.threshold <= points for tier, _ in ranked_program_tiers())
    fields = program_fields({})
    name = 'Ranked Forever Program'
    fields.update(id=RANKED_PROGRAM_ID, name=name, name_short=name, subtitle='Ranked Forever Tasks',
                  description='Complete Ranked missions to earn program points.', tickets_earned=points,
                  total_program_tickets=300, max_program_tickets=300, max_tickets=300,
                  percent_complete=points // 3, is_complete=int(points == 300), xp_earned=points,
                  xp_earned_apao34n_=points, current_level=max(1, reached), next_level=min(40, reached + 1),
                  reward_unlocks_aaaa0aaa_yvx=reached, has_unlimited_reward='False',
                  remaining_time=max(0, RANKED_PROGRAM_END - int(time.time())))
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    stages = ET.SubElement(program, 'stages')
    units = progress.get('units', {})
    for i, (title, missions, repeatable) in enumerate(RANKED_MISSIONS):
        mode = '2 vs 2 or 3 vs 3 Ranked' if i == 3 else '1 vs 1 Ranked'
        stage = mini_node(stages, 'stage', stage=i, is_unlocked=1)
        goals = mini_node(stage, 'goals', id=20091 + i, name=title, mode_name=mode,
                          type=2, is_group=1, is_complete=1, type_tab=0, tickets=0)
        for j, (key, label, target, award) in enumerate(missions):
            value = mission_count(units, key)
            current = value % target if repeatable else min(target, value)
            label = f'Tally {target:,} {label} in Solo Ranked' if repeatable else label
            goal = mini_node(goals, 'goal', id=200910 + i * 100 + j, name=label, description=label,
                             type=2, type_tab=0, mode_name=mode, tickets=award,
                             is_complete=int(current == target), repeatable=int(repeatable),
                             progress_current=current, progress_max=target,
                             mission_criteria_id=0, preview_count=0, stat=label)
            ET.SubElement(goal, 'items')
    rewards = ET.SubElement(program, 'rewards')
    for tier, quantity in ranked_program_tiers():
        row = program_tier_row(rewards, tier, points, tier.level in progress.get('claims', ()))
        if quantity:
            row.find('item').set('quantity', str(quantity))
    ET.SubElement(program, 'unlimited_rewards')
    return mini_xml(response)


def ranked_reply(name, params):
    if name not in ('arena_season.view', 'arena_squad.content_season_check') or not ranked_enabled():
        return None
    query = params_of(params)
    if not isinstance(query, dict):
        return None
    if name == 'arena_season.view':
        flag = query.get('is_coop')
        if type(flag) not in (bool, int, str) or flag not in (0, '0'):
            return None
        return envelope(ranked_ladder_view(load_state(migrate_team=False))), 'Ranked season'
    return envelope(ranked_squad_check(load_state())), 'Ranked S6 squad check'


def h2h_record_result(view):
    """Commit the result and its rewards together, once per match ID."""
    state = load_state(migrate_team=False)
    h2h = state.setdefault('h2h', {})
    matches = h2h.setdefault('matches', {})
    if view['match_id'] in matches:
        confirm_saved()
        if view['match_id'] in load_state(migrate_team=False).get('h2h', {}).get('matches', {}):
            return False
        return h2h_record_result(view)      # The file was changed by another program. Record it there.
    mode = view.get('mode', 'online_rated')
    if mode not in ('online_rated', 'dd_casual', FRIEND_MODE, RANKED_MODE, EVENT_MODE, BR_MODE):
        return False
    settlement = view.get('settlement') or {}
    status = settlement.get('status')
    if mode == FRIEND_MODE and (settlement.get('final') is not True or view.get('record') is None):
        return False
    if status == 'single':
        pairing = _pvp.get('module') or load_adjacent('pvp_match')
        if not pairing.single_result_ready(settlement, allow_legacy=mode == 'online_rated'):
            return False
    elif mode in (RANKED_MODE, EVENT_MODE, BR_MODE) and status not in ('agreed', 'disputed'):
        return False  # A retry with an agreed result still has to be accepted.
    outcome = view['outcome']
    if mode == EVENT_MODE:
        event = EVENTS.get(view.get('event_id'))
        if not event or str(view.get('event_run')) not in event_data(state, event).get('runs', {}):
            return False
    if mode == BR_MODE and str(view.get('br_run')) not in br_data(state).get('runs', {}):
        return False
    begin_game_rewards()
    if mode not in (RANKED_MODE, EVENT_MODE, BR_MODE):
        counts = h2h.setdefault('rated' if mode == 'online_rated' else mode, {})
        key = {'win': 'wins', 'loss': 'losses', 'tie': 'ties', 'no_contest': 'no_contest',
               'disputed': 'disputed'}.get(outcome, 'unconfirmed')
        counts[key] = counts.get(key, 0) + 1
    summary = view.get('summary') or {}
    innings = summary.get('scheduled')
    record = view.get('record')
    if record and record['outcome'] == 'FINISHED' and view.get('teams'):
        try:
            innings, _, _ = decode_line_score(record, view['teams'])
        except ValueError:
            pass
    receipt = matches[view['match_id']] = {
        'at': int(time.time()), 'outcome': outcome, 'side': view['side'], 'role': view['role'],
        'mode': mode,
        'settlement': settlement, 'report': view.get('report'),
        'game': summary.get('uuid'), 'teams': summary.get('ids'), 'totals': summary.get('totals'),
        'innings': innings,
    }
    if mode == 'dd_casual':
        settle_casual_rewards(state, receipt, view)
    elif mode == FRIEND_MODE:
        settle_friend_rewards(state, receipt, view)
    elif mode == RANKED_MODE:
        settle_ranked_rewards(state, receipt, view)
    elif mode == EVENT_MODE:
        settle_event_rewards(state, receipt, view)
        close_expired_event_runs(state, event_rotation(), settled=(view['event_id'], view['event_run']))
    elif mode == BR_MODE:
        settle_br_rewards(state, receipt, view)
    if not save_state(state):
        confirm_saved()
        if view['match_id'] not in load_state(migrate_team=False).get('h2h', {}).get('matches', {}):
            return h2h_record_result(view)  # The file was changed by another program. Record it there.
    return True


def remember_paired_box(state, view, key):
    record = view.get('record')
    if record and view.get('teams'):
        kept = {field: record[field] for field in ('uuid', 'outcome', 'sub_mode', 'players',
                                                   'scheduled', 'totals', 'log')}
        if 'fielding_errors' in record:
            kept['fielding_errors'] = record['fielding_errors']
        box = {
            'uuid': record['uuid'], 'teams': view['teams'], 'record': kept,
        }
        state['h2h'][key] = box
        return box


def settle_friend_rewards(state, receipt, view):
    receipt['sub_mode'] = DD_FRIEND_SUBMODE
    box = remember_paired_box(state, view, 'latest_friend_box')
    if box is not None:
        box['match_id'] = view['match_id']
    record = view['record']
    paid = (receipt['outcome'] in ('win', 'loss') and record['outcome'] == 'FINISHED'
            and receipt['settlement'].get('decided_by') == 'score')
    receipt['friend_game_credit'] = paid
    gameplay_xp = state['h2h'].get('casual_pending_xp', {}).pop(view['match_id'], 0)
    if paid:
        apply_casual_xp(state, receipt, gameplay_xp)
        awards = measure_parallel_awards(state, record, receipt['outcome'] == 'win',
                                         card_ids=view.get('card_ids'), local_side=view['side'])
        apply_parallel_awards(state, awards, DD_FRIEND_SUBMODE, view['match_id'])


def grant_ranked_reward(state, pack, quantity, stubs):
    profile = state.setdefault('profile', {})
    profile['stubs'] = profile.get('stubs', 0) + stubs
    if pack:
        shop = state.setdefault('pack_shop', {})
        bundle = SHOP_BUNDLES.get(pack)
        for _ in range(quantity):
            if bundle:
                grant_shop_bundle(shop, bundle)
            else:
                grant_owned_pack(shop, pack)


def settle_ranked_rewards(state, receipt, view):
    h2h = state['h2h']
    year = view['season']  # The queued fixture owns the season even if settlement spans rollover.
    receipt['season'] = year
    record = view.get('record')
    completed = casual_completed_innings(record) if record else 0
    receipt.update(sub_mode=DD_RANKED_SUBMODE, completed_innings=completed)
    remember_paired_box(state, view, 'latest_ranked_box')
    gameplay_xp = h2h.get('casual_pending_xp', {}).pop(view['match_id'], 0)
    settlement = receipt['settlement']
    won = receipt['outcome'] == 'win'
    decided = settlement.get('status') == 'agreed' or (
        settlement.get('status') == 'single' and settlement.get('final') is True)
    if not decided or receipt['outcome'] not in ('win', 'loss'):
        return
    ranked = h2h.setdefault(RANKED_MODE, {})
    season = ranked.setdefault('seasons', {}).setdefault(str(year), {})
    key = 'wins' if won else 'losses'
    season[key] = season.get(key, 0) + 1
    season['games'] = season.get('games', 0) + 1
    before = season.get('rating', RANKED_START_RATING)
    after = season['rating'] = max(0, before + (RANKED_RATING_STEP if won else -RANKED_RATING_STEP))
    season['highest_rating'] = max(season.get('highest_rating', before), after)
    receipt.update(rating_before=before, rating_after=after, ladder_claims=[], ladder_stubs=0)
    claims = season.setdefault('ladder_claims', [])
    for level, (_, threshold, stubs, pack, item_stubs) in enumerate(RANKED_LADDER, 1):
        if threshold <= after and level not in claims:
            grant_ranked_reward(state, pack, 1, stubs + item_stubs)
            claims.append(level)
            receipt['ladder_claims'].append(level)
            receipt['ladder_stubs'] += stubs + item_stubs
    finished = settlement.get('decided_by') == 'score'
    paid = receipt['ranked_game_credit'] = finished or (won and completed >= DD_CASUAL_MIN_REWARD_INNINGS)
    if paid:
        apply_casual_xp(state, receipt, gameplay_xp)
        if record and year <= RANKED_FIRST_END_YEAR:
            settle_ranked_program(state, ranked, receipt, view, finished)


def settle_ranked_program(state, ranked, receipt, view, finished):
    progress = ranked.setdefault('forever', {})
    units = progress.setdefault('units', {})
    units['innings'] = units.get('innings', 0) + receipt['completed_innings']
    record = view['record']
    if finished and record.get('outcome') == 'FINISHED' and record.get('stats'):
        cards = view.get('card_ids', ())
        lines = record['stats'][view['side']]['cards']
        for key, _, _, _ in RANKED_STATS:
            lane = 'pitching' if key == 'pitching_strikeouts' else 'batting'
            amount = sum(mission_count(line[lane], key) for item, line in lines.items() if item in cards)
            units[key] = units.get(key, 0) + amount
        awards = measure_parallel_awards(state, record, receipt['outcome'] == 'win', card_ids=cards)
        if awards:
            deltas = apply_parallel_awards(state, awards, DD_RANKED_SUBMODE, view['match_id'])
            units['pxp'] = units.get('pxp', 0) + sum(deltas.values())
            for pack in RANKED_CHOICE_PACKS:
                key = f'pxp_{pack}'
                pool = [card for item in RANKED_REWIND_POOLS[pack + 10] if (card := card_by_id(item)) is not None]
                units[key] = units.get(key, 0) + sum(deltas.get(card['uuid'], 0) for card in pool)
    total = sum((units.get(key, 0) // goal if repeatable else int(units.get(key, 0) >= goal)) * points
                for _, missions, repeatable in RANKED_MISSIONS for key, _, goal, points in missions)
    before = progress.get('points', 0)
    progress['points'] = min(total, 300)
    receipt['ranked_program_points'] = progress['points'] - before
    claims = progress.setdefault('claims', [])
    for tier, quantity in ranked_program_tiers():
        if tier.threshold <= progress['points'] and tier.level not in claims:
            grant_ranked_reward(state, tier.pack_id, quantity, tier.stubs)
            claims.append(tier.level)


def settle_casual_rewards(state, receipt, view):
    record = view.get('record')
    completed = casual_completed_innings(record) if record else 0
    settlement = receipt['settlement']
    decided = settlement.get('status') in ('agreed', 'single')
    finished = decided and settlement.get('decided_by') == 'score'
    outcome = receipt['outcome']
    early_win = decided and outcome == 'win' and completed >= DD_CASUAL_MIN_REWARD_INNINGS
    paid = receipt['casual_game_credit'] = outcome in ('win', 'loss') and (finished or early_win)
    receipt['completed_innings'] = completed
    receipt['sub_mode'] = DD_CASUAL_SUBMODE
    receipt['base_stubs'] = STUBS_PER_GAME if paid else 0
    remember_paired_box(state, view, 'latest_casual_box')
    pending = state['h2h'].get('casual_pending_xp', {})
    gameplay_xp = pending.pop(view['match_id'], 0)
    if not paid:
        return
    credit_game(state)
    mission_xp = 0
    if finished and record and record['outcome'] == 'FINISHED':
        won = outcome == 'win'
        cards = view.get('card_ids', ())
        profile = state['profile']
        before = profile.get('pending_xp', 0)
        credits = mission_game_credits(state, record, won, card_ids=cards)
        awards, parallel_credits = settle_parallel_pxp(state, record, won, view['match_id'], card_ids=cards)
        credits.update(parallel_credits)
        if active_title_content().team_affinity:
            seasonal_affinity_record_game(state, view['match_id'], record, awards, card_ids=cards)
        settle_game_missions(state, credits)
        mission_xp = profile.get('pending_xp', 0) - before
        if mission_xp:
            profile['pending_xp'] = before
    apply_casual_xp(state, receipt, gameplay_xp, mission_xp=mission_xp)
    receipt['mission_xp'] = mission_xp


def h2h_history_tally(state):
    """The player's settled head-to-head results by UTC calendar year: {year: {wins, losses,
    games, runs}}. Results are already unique by match id; only win/loss/tie outcomes of agreed
    or single settlements count. Missing game totals contribute zero runs."""
    years = {}
    for match in state.get('h2h', {}).get('matches', {}).values():
        if (match.get('mode', 'online_rated') != 'online_rated'
                or match.get('outcome') not in ('win', 'loss', 'tie')
                or (match.get('settlement') or {}).get('status') not in ('agreed', 'single')):
            continue
        year = time.gmtime(match['at']).tm_year
        row = years.setdefault(year, {'wins': 0, 'losses': 0, 'games': 0, 'runs': 0})
        row['games'] += 1
        if match['outcome'] == 'win':
            row['wins'] += 1
        elif match['outcome'] == 'loss':
            row['losses'] += 1
        own = (match.get('totals') or {}).get(match.get('side'), {})
        row['runs'] += own.get('runs', 0) or 0
    return years


def h2h_history_row(tally, **extra):
    """One Online Stats row from a tally. Hits alone cannot provide AVG, nor do scheduled innings
    provide ERA/K9/WHIP, so those and HR/SB stay zero until the underlying stats are recorded."""
    return {**extra, 'wins': tally['wins'], 'losses': tally['losses'], 'games': tally['games'],
            'runs_per_game': round(tally['runs'] / tally['games'], 2) if tally['games'] else 0.0,
            'hr': 0, 'stolen_bases': 0, 'batting_average': 0.0, 'era': 0.0, 'k_per_9': 0.0,
            'whip': 0.0}


def h2h_history_rows(state):
    """The year rows of the Online Stats table, newest first."""
    years = h2h_history_tally(state)
    return [h2h_history_row(years[year], year=year) for year in sorted(years, reverse=True)]


def h2h_history_total(state):
    """The Total line of the Online Stats table: every counted result together."""
    total = {'wins': 0, 'losses': 0, 'games': 0, 'runs': 0}
    for tally in h2h_history_tally(state).values():
        for key in total:
            total[key] += tally[key]
    return h2h_history_row(total)


PROFILE_HISTORY_VERSION = 1


def h2h_profile_history_answer():
    """GET /__show23/profile_history on the loopback web port (online-stats-own-profile.md): the
    rows for the runtime to put into the primary account's history vector (account +0x9518) just
    before the game builds its own UNIVERSAL_PROFILE (0xaa1e30), which is what My Profile ->
    Universal Profile -> Online Stats shows. The page lists every record but the last as a year
    row and shows the last one as its Total line, so the runtime stores the year rows and then
    'total'. Versioned; the runtime ignores an answer of another version."""
    state = load_state(migrate_team=False)
    return {'version': PROFILE_HISTORY_VERSION, 'years': h2h_history_rows(state),
            'total': h2h_history_total(state)}


def h2h_profile_history(response, state):
    """Online Stats: runtime lookups at 0x8cb980 read player_history/year (online-stats.md).
    The rows of h2h_history_rows in the service reply; the own-profile page itself reads the
    locally built UNIVERSAL_PROFILE, which the runtime fills from /__show23/profile_history.
    The UI's loss attribute is spelled 'loses'. No head-to-head test switch is required.
    """
    history = mini_node(response, 'player_history')
    for row in h2h_history_rows(state):
        mini_node(history, 'year', year=row['year'], wins=row['wins'], loses=row['losses'],
                  runs_per_game=f"{row['runs_per_game']:.2f}", hr=0, stolen_bases=0,
                  batting_average='0.000', era='0.00', k_per_9='0.00')


def h2h_player_info(req):
    """(text, kind) for player.info about this player while head-to-head is on, else None.
    Handler 0xa32210 reads one value, <player elo=.../> (signed int, account +0x2b4); the Online
    Rated team screen shows it as the "User" matchmaking rating and adds the team and pitcher terms
    (0xd40700). The empty answer leaves mlb_login.post_update's elo="0" in place."""
    if req['name'] != 'player.info' or not pvp_setup():
        return None
    q = req['params'] if isinstance(req['params'], dict) else params_of(req['params'])
    if not isinstance(q, dict) or str(q.get('id')) != str(ACCOUNT_ID):
        return None
    state = load_state(migrate_team=False)
    elo = h2h_rating(state)
    rated = state.get('h2h', {}).get('rated', {})
    response = ET.Element('response')
    mini_node(response, 'player', elo=elo)
    return envelope(mini_xml(response)), (f'head-to-head rating {elo} ({rated.get("wins", 0)}-'
                                          f'{rated.get("losses", 0)} rated)')


def h2h_rating(state):
    """The rating player.info gives the game (shown as "User" under MATCHMAKING RATINGS on the
    Online Rated team screen): the game's own default 1500, moved 10 per rated win or loss. A
    display value only; nothing ranks players."""
    rated = state.get('h2h', {}).get('rated', {})
    return max(0, 1500 + 10 * (rated.get('wins', 0) - rated.get('losses', 0)))


def friend_list_reply(desk, name, query):
    response = ET.Element('response')
    friends = ET.SubElement(response, 'Friends')
    include_friends = (name == 'player.get_friend_list'
                       or isinstance(query, dict) and query.get('include_friends') is True)
    rows = sorted(desk.rows.values(), key=lambda row: (row['name'].lower(), row['account'])) if include_friends else ()
    for row in rows:
        entry = mini_node(friends, 'FriendEntry', Username=row['name'], Icon='', IsInvite='false',
                          IsMyInvite='false', AreFriends='true', IsBlocked='false', AcctId=row['account'],
                          HasPenalty='false', Presence=1, Platform=desk.platform,
                          DisplayString='In a game' if row['busy'] else 'In Diamond Dynasty',
                          SkillLevel=0, NamePlate='', Level=1, LevelProgress=0, Prestige=0)
        mini_node(ET.SubElement(entry, 'Platforms'), 'PlatformInfo', Platform=desk.platform,
                  PlatformId=row['account'], PlatformUsername=row['name'])
    return envelope(mini_xml(response)), f'DD Friend: {len(rows)} listed'


async def handle(reader, writer, log, opts, counter=[0]):
    counter[0] += 1
    cid = counter[0]
    peer = writer.get_extra_info('peername')
    sslobj = writer.get_extra_info('ssl_object')
    log(f'[c{cid}] connected from {peer}, {sslobj.version() if sslobj else "no TLS"}, '
        f'{sslobj.cipher()[0] if sslobj else ""}')
    seen = {}
    conquest_receipts = {}
    matcher = [None]        # head-to-head search of this connection (pvp_match.Matcher)

    async def send(data, what):
        writer.write(chunk(data))
        await writer.drain()
        log(f'[c{cid}] -> {what} ({len(data)} bytes)')

    def head_to_head():
        if matcher[0] is None and (setup := pvp_setup()) is not None:
            module, config = setup

            async def h2h_send(message, payload, what):
                await send(frame(message, payload), what)

            matcher[0] = module.Matcher(config, h2h_send, lambda text: log(f'[c{cid}] {text}'))
        return matcher[0]

    plain = bytearray()
    chunks = [0]

    async def read_frame():
        while True:
            if len(plain) >= 8:
                length, type_id = struct.unpack_from('<II', plain)
                if length < 8 or length > 16 * 1024 * 1024:
                    raise ValueError(f'bad frame length {length}: {bytes(plain[:32]).hex(" ")}')
                if len(plain) >= length:
                    body = bytes(plain[8:length])
                    del plain[:length]
                    return type_id, body
            flags, data = await read_chunk(reader)
            chunks[0] += 1
            if chunks[0] <= 4 or flags != 2:
                log(f'[c{cid}] chunk {chunks[0]}: flags {flags:#04x}, {len(data)} bytes'
                    + (' (was compressed)' if flags & 4 else ''))
            plain.extend(data)

    # This connection is a match's game-control stream (C2). The game sends olClientPong on it every
    # 15 s and closes it (and with it the match's UDP leg: "The game server connection was severed.")
    # when no olServerPing came for 30 s (c2-round1.md run 1), so it is pinged every 10 s.
    game_control = [False]
    control_match = [None, None]   # C2: the match id of this game-control stream, its last decoded record
    stall_task = None

    async def check_match_progress(board, match_id, period):
        while True:
            await asyncio.sleep(period)
            if board.check_progress(match_id):
                return

    async def pinger():
        try:
            while opts['ping'] > 0:
                await asyncio.sleep(min(opts['ping'], GAME_CONTROL_PING) if game_control[0] else opts['ping'])
                await send(frame('olServerPing', Writer().u8(0)),
                           'olServerPing' + (' (game control)' if game_control[0] else ''))
        except (ConnectionError, asyncio.CancelledError):
            pass

    ping_task = asyncio.create_task(pinger())
    try:
        while True:
            type_id, body = await read_frame()
            name = NAMES.get(type_id, f'unknown_{type_id:08x}')
            if opts.get('stopping') and not (game_control[0] and name == 'olGameScoreInfo'):
                break
            seen[name] = seen.get(name, 0) + 1
            if (name in ('olUniversalProfileChallengeOptionEvent', 'olChallengeRequestMatchCoop')
                    or name.startswith('olMatchSessionCoOp')):
                if h2h := head_to_head():
                    h2h.arena_menu.observe(name)
            if name == 'olServiceRequest':
                try:
                    req = parse_service_request(body)
                except Exception as e:  # keep the bytes if our reading of the layout is wrong
                    log(f'[c{cid}] <- olServiceRequest could not be read ({e}): {hexdump(body)}')
                    continue
                log(f'[c{cid}] <- request #{req["id"]} {req["name"]} {req["params"]}'
                    + (f' attachments {req["attachments"]}' if req['attachments'] else ''))
                if req['name'].startswith('arena_') or req['name'] in (
                        'player.set_player_settings', 'textures.screen', 'playnow_settings.view',
                        'player.get_block_list'):
                    if h2h := head_to_head():
                        h2h.arena_menu.observe(req['name'], req['params'])
                        if EVENT_MODE in h2h.cfg.modes and h2h.arena_menu.blocker == EVENT_MODE:
                            req['params'] = event_squad_params(req['name'], req['params'])
                game_data = None
                if 'game_data' in req['blobs']:
                    game_data = req['blobs']['game_data']
                    try:
                        os.makedirs(WORK, exist_ok=True)
                        with open(os.path.join(WORK, 'last-game_data.bin'), 'wb') as f:
                            f.write(game_data)
                    except OSError as e:
                        log(f'[c{cid}] game_data capture failed: {e!r}')
                stat_diagnostics = []
                diagnostic_token = GAME_STAT_DIAGNOSTICS.set(stat_diagnostics)
                display_token = CHALLENGE_DISPLAY.set([])
                try:
                    try:
                        note_client_missions(req['name'], req['params'], log, display=CHALLENGE_DISPLAY.get())
                    except Exception as error:
                        if req['name'] in CHALLENGE_REQUESTS and any(n in req['params'] for n in CHALLENGE_IDS):
                            log(f'Challenge claim could not be saved, withholding reply: {error!r}')
                            return
                        raise
                    friend_reply = None
                    if (not game_control[0] and req['name'] in ('player.get_friend_list', 'player.mlbts_get_friend_list')
                            and (h2h := head_to_head()) is not None):
                        desk = await h2h.friend_refresh()
                        if desk is not None:
                            friend_reply = friend_list_reply(desk, req['name'], params_of(req['params']))
                    dd_match = matcher[0].dd_match if matcher[0] is not None else None
                    summary = None
                    event_post_game = None
                    if matcher[0] is not None:
                        if req['name'] == 'game_option.view':
                            query = params_of(req['params'])
                            if isinstance(query, dict) and query.get('game_type') != 'ARENAEVENT':
                                matcher[0].event_post_game_match = None
                        elif req['name'] == 'mlb_game.view_post_game' and (
                                event_match_id := matcher[0].event_post_game_match):
                            settling = matcher[0].casual_watches.get(event_match_id)
                            if settling is not None:
                                await asyncio.wait((settling,), timeout=2)
                            event_post_game = (envelope(view_post_game(req['params'], event_match_id=event_match_id)),
                                               'DD Events: post-game rewards')
                    if req['name'] in ('arena_game.summary', 'game_option.view') and (setup := pvp_setup()):
                        board = setup[1].game_control
                        if req['name'] == 'arena_game.summary':
                            query = params_of(req['params'])
                            if isinstance(query, dict):
                                xml = casual_game_summary(query.get('uuid'), load_state(migrate_team=False), control=board)
                                if xml is not None:
                                    summary = envelope(xml), 'DD PvP: paired summary'
                        else:
                            active = board.matches.get(board.casual_id())
                            if active and active['control_ended']:
                                board.casual_xp_match = None
                            abandoned = board.matches.get(board.abandoned_xp_match)
                            if abandoned and abandoned['control_ended']:
                                board.abandoned_xp_match = None
                    text, kind = (friend_reply or summary or event_post_game or h2h_dd_reply(req, dd_match)
                                  or h2h_test_options(req) or h2h_player_info(req)
                                  or conquest_transport_reply(conquest_receipts, req, opts['reply'], game_data))
                except Exception as e:      # a reply that cannot be made must not end the connection
                    log(f'[c{cid}] reply for {req["name"]} failed: {e!r}')
                    if req['name'] == 'mlb_game.view_post_game':
                        text, kind = POST_GAME_FALLBACK, 'required post_game fallback'
                    elif type(e).__name__ == 'StateUnreadable':     # by name: the class is new after a code reload
                        text = envelope(status=1, message='Your progress file could not be read. Close the game '
                                                          'and check your progress after restarting.')
                        kind = 'refused: progress unreadable'
                    else:
                        text, kind = EMPTY_XML, 'empty after an error'
                finally:
                    GAME_STAT_DIAGNOSTICS.reset(diagnostic_token)
                    CHALLENGE_DISPLAY.reset(display_token)
                if stat_diagnostics:
                    log(f'[c{cid}] game stats #{req["id"]}: ' + ' | '.join(stat_diagnostics))
                if _reload['note']:
                    log(_reload['note'])
                    _reload['note'] = None
                if text is not None:
                    await send(build_service_response(req['id'], req['name'], text),
                               f'reply #{req["id"]} {req["name"]} ({kind})')
            elif name.startswith('olAuthLogin') and not name.startswith('olAuthLoginResult'):
                log(f'[c{cid}] <- {name}: {hexdump(body)}')
                await send(build_auth_result(), 'olAuthLoginResultV3 (accepted)')
            elif name in ('olAccountLoginRequest', 'olAccountLoginWithFlagsRequest'):
                log(f'[c{cid}] <- {name}: {hexdump(body, 96)}')
                pvp_setup()
                await send(build_account_response(), 'olAccountLoginResponse (accepted)')
            elif name == 'olQueryService':
                log(f'[c{cid}] <- olQueryService: {hexdump(body, 48)}')
                await send(build_service_answer(), f'olServiceAnswer ({BIND}:{PORT})')
            elif name == 'olClientPong':
                if seen[name] <= 3:
                    log(f'[c{cid}] <- olClientPong {body.hex()}')
            elif name == 'olUniversalProfileXPGrantMultipleEvent':
                try:
                    live = live_module()
                    fn = live.xp_grant_answer if live is not None else xp_grant_answer
                    setup = pvp_setup()
                    board = setup[1].game_control if setup else None
                    casual_id = board.casual_id() if board else None
                    if board and board.xp_abandoned(control_match[0]):
                        answer, note = xp_grant_answer(body, casual_id=casual_id, record_grants=False)
                    else:
                        answer, note = fn(body, casual_id=casual_id)
                except Exception as e:
                    answer, note = None, f'xp grant answer failed: {e!r}'
                if _reload['note']:
                    log(_reload['note'])
                    _reload['note'] = None
                log(f'[c{cid}] <- {name}: {note}')
                if answer:
                    await send(answer, 'olUniversalProfileXPGrantEventResponse')
            elif (name == 'olChatMessage' and not game_control[0] and matcher[0] is not None
                  and matcher[0].friend_desk() is not None):
                await matcher[0].on_chat(body)
            elif name == 'olChallengeRequestMatchInvite' and not game_control[0] and (h2h := head_to_head()):
                await h2h.on_invite(body)
            elif name == 'olChallengeUdsInfo':
                log(f'[c{cid}] <- {name}: {len(body)} bytes')
            elif name in ('olChallengeRequestMatchH2H', 'olChallengeCancelRequest') and (h2h := head_to_head()):
                if name == 'olChallengeRequestMatchH2H':
                    log(f'[c{cid}] <- {name} ({len(body)} bytes): {hexdump(body, len(body))}')
                    await h2h.on_request(body)
                else:
                    await h2h.on_cancel(body)
            elif name.startswith('olGameRequest') and name.endswith('Session') and H2H_RECON_GAMECONTROL:
                n = _gamecontrol_count[0]
                _gamecontrol_count[0] += 1
                choice = H2H_RECON_GAMECONTROL[min(n, len(H2H_RECON_GAMECONTROL) - 1)]
                log(f'[c{cid}] <- {name} ({len(body)} bytes, game control #{n + 1}, test answer {choice}): '
                    + hexdump(body, len(body)))
                if choice in GAMECONTROL_ANSWERS:
                    message = GAMECONTROL_ANSWERS[choice]
                    await send(frame(message, Writer().string(f'local test: {choice}')), f'{message} (test)')
            elif (name.startswith('olGameRequest') and name.endswith('Session') and pvp_setup()
                  and pvp_setup()[1].control == 'stock'):
                # C2 (reports/online/pvp-desk/c2-round1.md): the game's stock JoinMatch opened its
                # game-control stream to this server; olGameSession and two player announcements
                # let it finish by itself. The stream stays open for the whole match.
                game_control[0] = True
                module, config = pvp_setup()
                answers, note = config.game_control.answers(name, body)
                if not control_match[0] and answers and answers[0][0] == 'olGameSession':
                    control_match[0] = module.parse_game_request(body)['session_id'].hex()
                    stall_task = asyncio.create_task(check_match_progress(config.game_control, control_match[0],
                                                                          module.PVP_ABANDON_CHECK_SECONDS))
                log(f'[c{cid}] <- {name} ({len(body)} bytes, game control: {note}): {hexdump(body, len(body))}')
                for message, payload, what in answers:
                    await send(frame(message, payload), what)
            elif game_control[0] and name.startswith('olGame'):
                # olGameScoreInfo: id16 then the game record the client keeps sending during the
                # match and once more right before it closes the stream (c2-round2.md). Every one is
                # logged by size; the latest is kept whole for study (last-h2h-score.bin beside the
                # server log, or in WORK without one).
                log(f'[c{cid}] <- {name} on the game-control stream ({len(body)} bytes): '
                    + hexdump(body, 96 if seen[name] <= 3 else 24))
                if name == 'olGameScoreInfo' and control_match[0]:
                    module, cfg = pvp_setup()
                    if not cfg.game_control.score_progress(control_match[0], body):
                        log(f'[c{cid}]    score record ignored (inactive, abandoned or wrong match)')
                        continue
                    try:
                        where = os.path.dirname(log.f.name) if getattr(log, 'f', None) else WORK
                        os.makedirs(where, exist_ok=True)
                        with open(os.path.join(where, 'last-h2h-score.bin'), 'wb') as f:
                            f.write(body)
                    except OSError as e:
                        log(f'[c{cid}] score record not kept: {e!r}')
                    # S4 (c2-s4.md): the record is the upload codec's game record after the session
                    # id; the last one the game sends before it closes the stream is the result.
                    try:
                        fixture = cfg.game_control.matches.get(control_match[0], {})
                        match = fixture.get('casual')
                        if match is not None:
                            decoded = casual_score_record(body, control_match[0], match)
                        else:
                            if body[:16].hex() != control_match[0] or len(body) > 1024 * 1024:
                                raise ValueError('wrong Rated score session or record size')
                            decoded = decode_summary_record(body[16:], include_outs=True)
                            if decoded['game_type'] != 'EXHIBITION':
                                raise ValueError('unexpected game type on the Rated game-control stream')
                        previous = control_match[1]
                        if (previous is not None and getattr(match, 'mode', None) == FRIEND_MODE
                                and previous['uuid'] != decoded['uuid']):
                            raise ValueError('friend score record changed its game UUID')
                        if (previous is None or previous['outcome'] not in module.END_REASONS
                                or decoded['outcome'] in module.END_REASONS):
                            fixture['score'] = decoded
                            control_match[1] = decoded
                        totals = decoded['totals']
                        log(f'[c{cid}]    score record: {decoded["game_type"]} {decoded["outcome"] or "-"}, '
                            f'home {decoded["ids"]["home"]} {totals["home"]["runs"]} - away '
                            f'{decoded["ids"]["away"]} {totals["away"]["runs"]}, {decoded["scheduled"]} innings, '
                            f'game {decoded["uuid"][:8]}, submode {decoded["sub_mode"]}')
                    except (ValueError, struct.error) as e:
                        log(f'[c{cid}]    score record not understood: {e}')
            elif name == 'olChallengeRequestMatchH2H' and H2H_RECON_STATUS:
                log(f'[c{cid}] <- {name} ({len(body)} bytes, test answer): {hexdump(body, len(body))}')
                await send(frame('olChallengeMatchingStatus', bytes(12)), 'olChallengeMatchingStatus (test, zeros)')
            else:
                if name == 'olUniversalProfileMarchToOctoberEvent':
                    CAMPAIGN_EVENT.set(body[:4096].hex())
                    try:
                        note_campaigns(log)
                    except Exception as error:      # it has no answer, and it must not end the connection
                        log(f'[c{cid}] the list of March to October campaigns was not used: {error!r}')
                log(f'[c{cid}] <- {name} (no answer known): '
                    + hexdump(body, len(body) if H2H_RECON_FULL_BODIES else 256))
    except asyncio.IncompleteReadError as e:
        log(f'[c{cid}] closed by the game' + (f'; {len(e.partial)} bytes of an unfinished chunk: {e.partial[:48].hex(" ")}' if e.partial else '')
            + (f'; {len(plain)} bytes of an unfinished frame: {bytes(plain[:48]).hex(" ")}' if plain else ''))
    except ValueError as e:
        log(f'[c{cid}] could not read the stream ({e}); closing')
    except ConnectionError as e:
        log(f'[c{cid}] connection error: {e}')
    finally:
        ping_task.cancel()
        if stall_task is not None:
            stall_task.cancel()
        if game_control[0] and control_match[0] and pvp_setup():
            # The game closed the match's game-control stream: its last record settles the match.
            _, config = pvp_setup()
            task = asyncio.get_running_loop().create_task(
                config.game_control.game_over(control_match[0], control_match[1]))
            _h2h_tasks.add(task)
            task.add_done_callback(_h2h_tasks.discard)
        if matcher[0] is not None:
            try:
                await matcher[0].close()
            except BaseException as e:      # shutting down: the pairing game expires by itself
                log(f'[c{cid}] head-to-head cleanup stopped: {e!r}')
        log(f'[c{cid}] summary: ' + ', '.join(f'{k} x{v}' for k, v in sorted(seen.items())))
        try:
            writer.close()
        except Exception:
            pass


def server_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(os.path.join(WORK, 'server.pem'), os.path.join(WORK, 'server.key'))
    return ctx  # the game's client certificate is neither asked for nor checked


def connection_handler(opts, handler, *args):
    async def connected(reader, writer):
        if opts.get('stopping'):
            writer.close()
            return
        connections = opts.setdefault('connections', {})
        task = asyncio.current_task()
        connections[task] = writer
        try:
            await handler(reader, writer, *args)
        finally:
            connections.pop(task, None)
    return connected


async def serve(host, port, log, opts):
    return await asyncio.start_server(connection_handler(opts, handle, log, opts), host, port, ssl=server_context())


STOP_FILE_POLL = 1.0
SETTLE_STOP_WAIT = 45.0
CONNECTION_STOP_WAIT = 5.0
STOP_EXIT_LIMIT = 63.0  # Leave time for the poll and scheduling within the launcher's 65 seconds.


async def stop_service(listeners, opts, config, log):
    """Close both ports, let control streams submit their last scores, then drain the results."""
    if __name__ == '__main__':
        # Even after asyncio.run returns, Python joins executor threads. System DNS
        # cannot be cancelled. Only the standalone launcher process has this deadline.
        import threading
        deadline_exit = threading.Timer(STOP_EXIT_LIMIT, os._exit, args=(0,))
        deadline_exit.daemon = True
        deadline_exit.start()
    deadline = asyncio.get_running_loop().time() + SETTLE_STOP_WAIT
    opts['stopping'] = True
    if config:
        config.shutting_down = True
        config.game_control.abandoned = None
    for listener in listeners:
        listener.close()
    log('launcher requested stop')
    connections = opts.get('connections', {})
    for writer in connections.values():
        try:
            writer.close()
        except OSError as error:
            log(f'stop: connection close failed: {error}')
    if connections:
        _, late = await asyncio.wait(list(connections), timeout=CONNECTION_STOP_WAIT)
        for task in late:
            task.cancel()
        # handle() schedules game_over in its finally block, including on cancellation.
        await asyncio.sleep(0)

    if config:
        # A report in _h2h_tasks can start a new Rated or DD watcher as it finishes.
        # Recheck both sets under one deadline, even if several matches are pending.
        loop = asyncio.get_running_loop()
        while pending := {t for t in _h2h_tasks | config.settling if not t.done()}:
            _, late = await asyncio.wait(pending, timeout=max(0, deadline - loop.time()))
            if late:
                for task in _h2h_tasks | config.settling:
                    task.cancel()
                break
        for game_id, match in config.game_control.matches.items():
            owner = match['owner']
            if owner is None or match['abandoned']:
                continue
            reason = match.get('settlement_issue')
            if not reason and (match['started'] or match['control_ended']) and game_id not in owner.settled:
                reason = 'settlement timeout' if pending else 'no final result'
            if reason:
                mode = getattr(match['casual'], 'mode', 'online_rated')
                log(f'stop: unsettled {game_id} {mode}: {reason}')

    # Bound both listeners together, including TLS close and web keep-alives.
    closing = [asyncio.create_task(listener.wait_closed()) for listener in listeners]
    _, late = await asyncio.wait(closing, timeout=CONNECTION_STOP_WAIT)
    for task in late:
        task.cancel()
    # Here and not only in main(): leftover threads can keep asyncio.run() until the deadline above.
    progress_file.flush_all(wait=UNSAVED_LAST_WAIT, last=True)


# ---------------------------------------------------------------- the account service's web API
# The game asks the console's web API layer for the block list, presence and the like. With
# SHAD_SCOUT_WEBAPI_URL the emulator sends those requests here as plain HTTP.
WEB_PORT = 10080


def web_answer(method, path):
    base, _, query = path.partition('?')
    if base == '/v1/users/me/blocks':
        return 200, {'blocks': [], 'nextOffset': None, 'totalItemCount': 0}
    if base == '/v1/users/basicPresences':
        ids = [x for part in query.split('&') if part.startswith('accountIds=') for x in part[11:].split(',') if x]
        return 200, {'basicPresences': [{'accountId': i, 'onlineStatus': 'online', 'inContext': False} for i in ids]}
    if base.startswith('/v2/profanity/filter'):
        return 200, {'message': ''}
    if base.startswith('/__host/') and method in ('GET', 'HEAD'):
        art = (live_module() or sys.modules[__name__]).card_art()['files'].get(base)
        if art is not None:
            return 200, art                 # a special card's art ZIP (card_art())
    if base.startswith('/__host/'):
        # A file the game fetches from an outside host (SHAD_SCOUT_HTTP_SINK). The maintenance
        # notice is read for these three keys (parser at image offset 0xbb99f0).
        if base.endswith('/maint/message.json'):
            return 200, {'currently_under_maintenance': False, 'start_time_epoch': 0, 'message': ''}
        if '/scout-content/' in base:
            name = os.path.basename(base)
            for kind, info in _content_info.items():
                if name in (info['name'], kind + '.zip'):
                    return 200, info['data']
        return 404, {}
    return 200, {}


async def handle_web(reader, writer, log):
    try:
        while True:
            head = await reader.readuntil(b'\r\n\r\n')
            lines = head.decode('latin1').split('\r\n')
            method, path, _ = (lines[0].split(' ') + ['', ''])[:3]
            headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(':') for l in lines[1:] if l)}
            body = await reader.readexactly(int(headers.get('content-length', '0') or 0))
            if path == '/__pvp/status' and method == 'GET':
                data = b'enabled\n' if pvp_setup() else b'disabled\n'
                writer.write((f'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n'
                              f'Content-Length: {len(data)}\r\nConnection: close\r\n\r\n').encode() + data)
                await writer.drain()
                return
            if path.partition('?')[0] == '/__pvp/match' and method == 'GET':
                setup = pvp_setup()
                obj = setup[1].game_control.match_status() if setup else {'state': 'none'}
                data = json.dumps(obj).encode()
                writer.write((f'HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n'
                              f'Cache-Control: no-store\r\nContent-Length: {len(data)}\r\n'
                              'Connection: close\r\n\r\n').encode() + data)
                await writer.drain()
                return
            if path.partition('?')[0] == '/__pvp/fixture' and method == 'GET':
                # The runtime's fixture poll (--show23-pvp, every 250 ms): answered from the
                # head-to-head search's FixtureBoard (pvp_match.py), logged only when it changes.
                setup = pvp_setup()
                status, obj = setup[0].BOARD.answer(path.partition('?')[2]) if setup else (200, {'fixture': None})
                text = json.dumps(obj)
                # The relay credential (S5) is the runtime's alone: never written to the log.
                shown = obj
                if isinstance(obj.get('fixture'), dict) and isinstance(obj['fixture'].get('relay'), dict):
                    shown = {'fixture': {**obj['fixture'], 'relay': {**obj['fixture']['relay'],
                                                                     'credential': '(not logged)'}}}
                said = json.dumps(shown)
                if _pvp.get('fixture_said') != (said, path):
                    _pvp['fixture_said'] = (said, path)
                    log(f'[web] {method} {path} -> {status} {said[:240]}')
                data = text.encode()
                writer.write((f'HTTP/1.1 {status} OK\r\nContent-Type: application/json; charset=utf-8\r\n'
                              f'Content-Length: {len(data)}\r\nConnection: keep-alive\r\n\r\n').encode() + data)
                await writer.drain()
                continue
            if path.partition('?')[0] == '/__show23/profile_history' and method == 'GET':
                # The runtime's own-profile history (local mode): once per profile build.
                obj = h2h_profile_history_answer()
                text = json.dumps(obj)
                log(f'[web] {method} {path} -> 200 {len(obj["years"])} year rows')
                data = text.encode()
                writer.write((f'HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n'
                              f'Content-Length: {len(data)}\r\nConnection: keep-alive\r\n\r\n').encode() + data)
                await writer.drain()
                continue
            status, obj = web_answer(method, path)
            if isinstance(obj, bytes):
                log(f'[web] {method} {path} -> {status} file of {len(obj)} bytes' + (f' ({headers["range"]})' if 'range' in headers else ''))
                data, kind = obj, 'application/zip'
            else:
                log(f'[web] {method} {path}' + (f' body {body[:300]!r}' if body else '')
                    + (f' -> {status} {json.dumps(obj)[:200]}' if obj != {} else f' -> {status} {{}} (no answer known)'))
                data, kind = json.dumps(obj).encode(), 'application/json; charset=utf-8'
            head = (f'HTTP/1.1 {status} {"OK" if status == 200 else "Not Found"}\r\nContent-Type: {kind}\r\n'
                    f'Content-Length: {len(data)}\r\nConnection: keep-alive\r\n\r\n').encode()
            writer.write(head if method == 'HEAD' else head + data)
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------- certificates
RSA_BITS = 2048
RSA_EXPONENT = 65537
RSA_PRIME_ROUNDS = 64


@lru_cache(maxsize=1)
def small_primes():
    primes = []
    for candidate in range(2, 2000):
        if all(candidate % p for p in primes if p * p <= candidate):
            primes.append(candidate)
    return tuple(primes)


def probable_prime(candidate):
    if any(candidate % p == 0 for p in small_primes()):
        return False
    odd = candidate - 1
    shifts = (odd & -odd).bit_length() - 1
    odd >>= shifts
    for _ in range(RSA_PRIME_ROUNDS):
        witness = secrets.randbelow(candidate - 3) + 2
        value = pow(witness, odd, candidate)
        if value in (1, candidate - 1):
            continue
        for _ in range(shifts - 1):
            value = value * value % candidate
            if value == candidate - 1:
                break
        else:
            return False
    return True


def rsa_prime():
    bits = RSA_BITS // 2
    while True:
        # The high two bits guarantee a full-width modulus.
        candidate = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if math.gcd(candidate - 1, RSA_EXPONENT) == 1 and probable_prime(candidate):
            return candidate


def der(tag, payload):
    size = len(payload)
    if size < 128:
        length = bytes([size])
    else:
        raw = size.to_bytes((size.bit_length() + 7) // 8, 'big')
        length = bytes([128 | len(raw)]) + raw
    return bytes([tag]) + length + payload


def der_seq(*fields):
    return der(0x30, b''.join(fields))


def der_int(number):
    raw = number.to_bytes(max(1, (number.bit_length() + 7) // 8), 'big')
    return der(2, b'\0' + raw if raw[0] & 128 else raw)


def der_oid(*arcs):
    body = bytearray()
    for arc in (40 * arcs[0] + arcs[1], *arcs[2:]):
        groups = [arc & 127]
        arc >>= 7
        while arc:
            groups.append((arc & 127) | 128)
            arc >>= 7
        body.extend(reversed(groups))
    return der(6, bytes(body))


RSA_ALGORITHM = der_seq(der_oid(1, 2, 840, 113549, 1, 1, 1), der(5, b''))
CERT_SIGNATURE = der_seq(der_oid(1, 2, 840, 113549, 1, 1, 11), der(5, b''))
SHA256_ALGORITHM = der_seq(der_oid(2, 16, 840, 1, 101, 3, 4, 2, 1), der(5, b''))


class RsaKey(NamedTuple):
    modulus: int
    private: int
    p: int
    q: int

    def public_der(self):
        return der_seq(der_int(self.modulus), der_int(RSA_EXPONENT))

    def private_der(self):
        return der_seq(*(der_int(n) for n in (0, self.modulus, RSA_EXPONENT, self.private, self.p, self.q,
                                             self.private % (self.p - 1), self.private % (self.q - 1),
                                             pow(self.q, -1, self.p))))

    def sign(self, data):
        info = der_seq(SHA256_ALGORITHM, der(4, hashlib.sha256(data).digest()))
        width = (self.modulus.bit_length() + 7) // 8
        block = b'\x00\x01' + b'\xff' * (width - len(info) - 3) + b'\0' + info
        return pow(int.from_bytes(block, 'big'), self.private, self.modulus).to_bytes(width, 'big')


def rsa_key():
    p, q = rsa_prime(), rsa_prime()
    while p == q:
        q = rsa_prime()
    private = pow(RSA_EXPONENT, -1, math.lcm(p - 1, q - 1))
    return RsaKey(p * q, private, p, q)


def certificate_name(common_name):
    return der_seq(der(0x31, der_seq(der_oid(2, 5, 4, 3), der(0x0c, common_name.encode('utf-8')))))


def certificate_time(value):
    if 1950 <= value.year < 2050:
        return der(0x17, value.strftime('%y%m%d%H%M%SZ').encode('ascii'))
    return der(0x18, value.strftime('%Y%m%d%H%M%SZ').encode('ascii'))


def certificate_expiry(now, years):
    try:
        return now.replace(year=now.year + years)
    except ValueError:   # February 29 in a non-leap expiry year
        return now.replace(year=now.year + years, day=28)


def certificate_extension(oid, value, *, critical=False):
    flag = der(1, b'\xff') if critical else b''
    return der_seq(oid, flag, der(4, value))


def certificate(subject, issuer, key, signing_key, start, end, *, ca):
    ski = hashlib.sha1(key.public_der()).digest()
    aki = hashlib.sha1(signing_key.public_der()).digest()
    ext = [
        certificate_extension(der_oid(2, 5, 29, 19), der_seq(der(1, b'\xff') if ca else b''), critical=ca),
        certificate_extension(der_oid(2, 5, 29, 15), der(3, b'\x01\x06' if ca else b'\x05\xa0'), critical=ca),
        certificate_extension(der_oid(2, 5, 29, 14), der(4, ski)),
        certificate_extension(der_oid(2, 5, 29, 35), der_seq(der(0x80, aki))),
    ]
    if not ca:
        hosts = [der(0x82, h.encode('ascii')) for h in HOSTS + ['localhost']]
        hosts.append(der(0x87, bytes([127, 0, 0, 1])))
        ext.extend((
            certificate_extension(der_oid(2, 5, 29, 37), der_seq(der_oid(1, 3, 6, 1, 5, 5, 7, 3, 1))),
            certificate_extension(der_oid(2, 5, 29, 17), der_seq(*hosts)),
        ))
    serial = secrets.randbits(159) | (1 << 158)
    public = der_seq(RSA_ALGORITHM, der(3, b'\0' + key.public_der()))
    tbs = der_seq(der(0xa0, der_int(2)), der_int(serial), CERT_SIGNATURE, issuer,
                  der_seq(certificate_time(start), certificate_time(end)), subject,
                  public, der(0xa3, der_seq(*ext)))
    return der_seq(tbs, CERT_SIGNATURE, der(3, b'\0' + signing_key.sign(tbs)))


def pem(label, payload):
    text = base64.b64encode(payload)
    lines = b'\n'.join(text[i:i + 64] for i in range(0, len(text), 64))
    return b'-----BEGIN ' + label + b'-----\n' + lines + b'\n-----END ' + label + b'-----\n'


def gen_certs():
    ca_key, server_key = rsa_key(), rsa_key()
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    start = now - datetime.timedelta(days=1)
    issuer = certificate_name('Scout local online authority')
    ca = certificate(issuer, issuer, ca_key, ca_key, start, certificate_expiry(now, 10), ca=True)
    server = certificate(certificate_name(HOSTS[1]), issuer, server_key, ca_key,
                         start, certificate_expiry(now, 2), ca=False)
    files = {'ca.pem': pem(b'CERTIFICATE', ca), 'ca.key': pem(b'RSA PRIVATE KEY', ca_key.private_der()),
             'server.pem': pem(b'CERTIFICATE', server), 'server.key': pem(b'RSA PRIVATE KEY', server_key.private_der())}
    os.makedirs(WORK, exist_ok=True)
    staged = {}
    try:
        for name, payload in files.items():
            fd, path = tempfile.mkstemp(prefix='.local-tls-', dir=WORK)
            staged[name] = path
            with os.fdopen(fd, 'wb') as file:
                file.write(payload)
        for name, path in staged.items():
            os.replace(path, os.path.join(WORK, name))
    finally:
        for path in staged.values():
            if os.path.exists(path):
                os.unlink(path)
    print('Generated local CA and server certificates in ' + WORK)


# ---------------------------------------------------------------- self-test
async def selftest():
    if not os.path.exists(os.path.join(WORK, 'server.pem')):
        gen_certs()
    lines = []
    log = lambda t: lines.append(t)
    srv = await serve('127.0.0.1', 0, log, {'ping': 0, 'reply': 'empty'})
    port = srv.sockets[0].getsockname()[1]
    cctx = ssl.create_default_context(cafile=os.path.join(WORK, 'ca.pem'))
    r, w = await asyncio.open_connection('127.0.0.1', port, ssl=cctx, server_hostname=HOSTS[1])

    async def recv():
        flags, data = await read_chunk(r)
        length, type_id = struct.unpack_from('<II', data)
        assert flags == 2 and length == len(data)
        return NAMES[type_id], data[8:]

    send_plain = w.write
    w.write = lambda data: send_plain(chunk(data))
    # LZ4: 3 literals, a 12-byte match at distance 3, then 5 closing literals
    packed = bytes([0x38]) + b'abc' + b'\x03\x00' + bytes([0x50]) + b'xyz12'
    assert lz4_block_decode(packed) == b'abc' + b'abcabcabcabc' + b'xyz12'
    assert chunk(b'x' * (CHUNK_MAX + 1))[:6] == b'\xa5\x02' + struct.pack('<I', CHUNK_MAX)
    # the first message split over two chunks
    first = frame('olAuthLoginPS4V2', Writer().string('ScoutLocalAuthCode0001').u32(256).u8(0).u16(2023))
    send_plain(chunk(first[:10]) + chunk(first[10:]))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olAuthLoginResultV3' and rd.u8() == 1
    exp = rd.string(); rd.take(16); rd.blob(); rd.blob(); rd.u32(); rd.string(); rd.u64()
    assert rd.left() == 0 and len(exp) == 23 and exp[19] == '.' and exp.endswith('Z'), exp
    w.write(frame('olAccountLoginRequest', auth_ticket(Writer()).u8(0)))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olAccountLoginResponse' and rd.u8() == 0 and rd.u64() == ACCOUNT_ID
    rd.u64(); assert rd.string() == USER_NAME
    rd.string(); rd.take(16); rd.blob(); rd.blob()
    assert rd.left() == 0
    w.write(frame('olQueryService', session_ticket(Writer())))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olServiceAnswer' and rd.u8() == 1 and rd.take(16)[:6] == bytes([127, 0, 0, 1, 255, 255])
    assert rd.take(2) == struct.pack('>H', PORT) and len(rd.take(16)) == 16 and rd.u64() == 1 and rd.left() == 0
    long_params = json.dumps({'points': 12, 'note': 'x' * 300})
    w.write(frame('olServiceRequest', Writer().u32(7).string('challenge.post_stats').string(long_params).u32(0)))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olServiceResponse' and rd.u32() == 7 and rd.string() == 'challenge.post_stats'
    assert rd.string() == EMPTY_XML and rd.left() == 0
    w.write(frame('olUniversalProfileRegisterClient', b'\x01\x02\x03'))
    await w.drain()
    await asyncio.sleep(0.2)
    w.close()
    srv.close()
    await asyncio.sleep(0.1)
    text = '\n'.join(lines)
    assert long_params in text and 'olUniversalProfileRegisterClient (no answer known): 01 02 03' in text, text
    assert Reader(Writer().string('a' * 200).b).string() == 'a' * 200
    web = await asyncio.start_server(lambda r, w: handle_web(r, w, log), '127.0.0.1', 0)
    wr, ww = await asyncio.open_connection('127.0.0.1', web.sockets[0].getsockname()[1])
    for path, want in (('/v1/users/me/blocks?offset=0&limit=2000', b'"blocks": []'),
                       ('/__host/s3.amazonaws.com/mlb23-production-2023/maint/message.json', b'"currently_under_maintenance": false'),
                       ('/v1/users/basicPresences?accountIds=81985529216486895', b'"accountId": "81985529216486895"')):
        ww.write(f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n'.encode())
        head = await wr.readuntil(b'\r\n\r\n')
        n = int([l for l in head.split(b'\r\n') if l.lower().startswith(b'content-length')][0].split(b':')[1])
        assert head.startswith(b'HTTP/1.1 200') and want in await wr.readexactly(n), path
    ww.close()
    web.close()
    print('selftest passed: TLS with our authority, sign-in, account login, a service request and an unknown message')
    print('\n'.join(lines))


def start_over_command(state_file, wait=10):
    """What "start-over --json" does: put the progress aside for the launcher. Returns (exit code, answer).

    Nothing is deleted. A damaged progress file is no obstacle: this is the way out of one."""
    folder = os.path.dirname(os.path.abspath(state_file))
    stem = os.path.splitext(os.path.basename(state_file))[0]

    def files():
        return {name for name in os.listdir(folder) if name.startswith(stem + '.') and not name.endswith('.lock')}
    answer = {'schema': 1, 'command': 'start-over', 'ok': False, 'error': None, 'kept': [], 'nothing_to_reset': False}
    try:
        progress_file.hold(state_file, wait)
    except progress_file.StateUnreadable as error:
        answer['error'] = str(error)
        return 1, answer
    try:
        before = files()
        for attempt in range(10):       # A virus scanner can have a file open for a moment.
            try:
                claims = os.path.join(folder, 'mission-claims.jsonl')   # first: they belong to the team that goes
                if os.path.exists(claims):
                    os.rename(claims, f'{claims}.before-reset-{int(time.time())}')
                progress_file.start_over(state_file)
                break
            except OSError as error:
                if files() != before:
                    answer['error'] = ('Starting over stopped halfway. Nothing was deleted: the files with '
                                       '"before-reset" in their name hold the progress.')
                    return 1, answer
                if attempt == 9:
                    answer['error'] = ('The progress could not be set aside '
                                       f'({error.strerror or "unknown reason"}). Nothing was changed. '
                                       'Close other programs that may be using it, then try again.')
                    return 1, answer
                time.sleep(.2)
        answer['kept'] = sorted(files() - before)
        answer['ok'], answer['nothing_to_reset'] = True, not answer['kept']
        return 0, answer
    finally:
        progress_file.let_go()


def log_missing_derived(log):
    limits = {
        'roster-records.json': 'using fallback player metadata, stances and appearances',
        'appearance-fields.json': 'real player appearance fields are unavailable',
        'pitch-table.json': 'using common pitch codes and fallback velocity',
    }
    for name, limitation in limits.items():
        if not os.path.isfile(os.path.join(WORK, name)):
            log(f'install: {name} missing. {limitation.capitalize()}.')


def main():
    global CARD_SOURCE, ROSTER_SOURCE, STATE_FILE, ONLINE_OFF
    args = _command_args if __name__ == '__main__' else sys.argv[1:]
    cmd = args[0] if args else 'run'
    options = args[1:]
    stop_file = None
    ONLINE_OFF = False
    for option in options:
        name, _, path = option.partition('=')
        if name == '--stop-file':
            if cmd != 'run' or stop_file is not None or not Path(path).is_absolute():
                sys.exit('usage: run --stop-file=<absolute path>')
            stop_file = path
        elif name == '--online':
            if cmd not in ('run', 'friend-runtime-env') or option != '--online=off' or ONLINE_OFF:
                sys.exit('usage: run or friend-runtime-env with --online=off')
            ONLINE_OFF = True
    if ONLINE_OFF:
        options.remove('--online=off')
    roster_option = None
    if LAYOUT.install and '--collection=mine' in options:
        sys.exit('--collection=mine is development-only')
    for option in options:
        if option.startswith('--cards='):
            source = option.split('=', 1)[1]
            if source not in ('disc', 'site'):
                sys.exit('--cards must be disc or site')
            if LAYOUT.install and source == 'site':
                sys.exit('--cards=site is development-only')
            CARD_SOURCE = source
    if LAYOUT.install or cmd == 'build-roster':
        for arg in options:
            if arg.startswith('--rosters='):
                roster_option = arg.split('=', 1)[1]
        if roster_option is not None:
            if roster_option == 'patch' and LAYOUT.update is None:
                sys.exit('install layout: --rosters=patch requires an update; game.json has no update')
            if roster_option not in ROSTER_DIRS:
                sys.exit(f'--rosters must be one of {", ".join(ROSTER_DIRS)}')
            ROSTER_SOURCE = roster_option
    if cmd == 'start-over':
        if options != ['--json'] or not LAYOUT.install:
            sys.exit('usage: start-over --json --install <folder>')
        progress_file.log_to(lambda text: print(text, file=sys.stderr))
        code, answer = start_over_command(LAYOUT.state)
        print(json.dumps(answer))
        sys.exit(code)
    if cmd == 'play':
        sys.exit(load_adjacent('manual_mode').play_cli(LAYOUT, __file__, options, (PORT, WEB_PORT)))
    elif cmd == 'friend-runtime-env':
        if options or not LAYOUT.install:
            sys.exit('usage: friend-runtime-env --install <folder> [--online=off]')
        setup = pvp_setup()
        if setup is None or setup[1].friend is None:
            sys.exit(_pvp.get('error') or 'enable dd_friend in the installed server\'s pvp.json')
        config = setup[1]
        print(f'BB_LOCAL_ACCOUNT_ID={config.friend.login_account}')
        print(f'BB_USER_NAME={config.name}')
    elif cmd == 'import-cards':
        if not LAYOUT.install or any(option != '--pictures' for option in options):
            sys.exit('usage: import-cards --install <folder> [--pictures]')
        sys.exit(imported_cards_module().cli_import(
            CATALOGUE_DIR, LAYOUT.base, LAYOUT.update, '--pictures' in options))
    elif cmd == 'build-roster':
        if not LAYOUT.install:
            CARD_SOURCE = 'disc'
        try:
            prepare_disc_roster(print)
        except (OSError, ValueError, KeyError, struct.error) as error:
            sys.exit(f'cannot build disc roster: {error}')
    elif cmd == 'gen-certs':
        gen_certs()
    elif cmd == 'build-content':
        sources = (roster_option,) if roster_option is not None else ROSTER_DIRS
        for source in sources:
            ROSTER_SOURCE = source
            build_content()
    elif cmd == 'selftest':
        if LAYOUT.install:
            log_missing_derived(print)
        asyncio.run(selftest())
    elif cmd == 'run':
        try:
            active_title_content()
        except MissionContentInvalid as error:
            sys.exit(str(error))
        opts = {'ping': 20.0, 'reply': 'empty'}
        option_iter = iter(options)
        for a in option_iter:
            if a.startswith('--ping='):
                opts['ping'] = float(a.split('=')[1])
            elif a.startswith('--reply='):
                opts['reply'] = a.split('=')[1]
            elif a.startswith('--rosters='):
                globals()['ROSTER_SOURCE'] = a.split('=')[1]
                if ROSTER_SOURCE not in ROSTER_DIRS:
                    sys.exit(f'--rosters must be one of {", ".join(ROSTER_DIRS)}')
            elif a.startswith('--collection='):
                globals()['COLLECTION'] = a.split('=')[1]
                if COLLECTION not in ('all', 'mine'):
                    sys.exit('--collection must be all or mine')
            elif a.startswith('--log='):
                opts['log'] = a.split('=', 1)[1].strip('"')
            elif a.startswith('--bind='):
                address = loopback_bind(a.split('=', 1)[1])
                if address is None:
                    sys.exit('--bind must be a loopback address 127.x.y.z (never a wildcard or LAN address)')
                globals()['BIND'] = address
            elif LAYOUT.install and a == '--log':
                opts['log'] = next(option_iter, '')
                if not opts['log'] or opts['log'].startswith('--'):
                    sys.exit('install layout: --log requires a path')
        if stop_file:
            try:
                os.remove(stop_file)
            except FileNotFoundError:
                pass
            except OSError as error:
                sys.exit(f'cannot clear --stop-file: {error}')
        if not os.path.exists(os.path.join(WORK, 'server.pem')):
            gen_certs()
        if 'log' not in opts:
            os.makedirs(LOGDIR, exist_ok=True)
            pattern = 'server-%Y%m%d-%H%M%S.log' if LAYOUT.install else 'olserver-%Y%m%d-%H%M%S.log'
            # An install names its logs in UTC, like the launcher's own logs beside them.
            opts['log'] = os.path.join(LOGDIR, time.strftime(pattern, time.gmtime() if LAYOUT.install else time.localtime()))
        elif LAYOUT.install and not os.path.isabs(opts['log']):
            opts['log'] = os.path.join(LOGDIR, opts['log'])
            os.makedirs(os.path.dirname(os.path.abspath(opts['log'])), exist_ok=True)
        log = Log(opts['log'])
        progress_file.log_to(log)
        if LAYOUT.install or CARD_SOURCE == 'disc':
            if not LAYOUT.install:
                STATE_FILE = derived_roster_path('state.json')
            try:
                progress_file.hold(STATE_FILE)
                prepare_disc_roster(log)
                state = load_state()
                if CARD_SOURCE == 'disc' and 'disc_starter' not in state:
                    state['disc_starter'], squad = choose_disc_starter(all_cards())
                    if not state.get('squad'):
                        state['squad'] = squad
                    grant_starting_stubs(state)
                    save_state(state)
                elif not os.path.exists(STATE_FILE):
                    save_state(state)
            except StateUnreadable as error:
                refuse_start(log, error)
            except (OSError, ValueError, KeyError, struct.error) as error:
                sys.exit(f'cannot prepare disc roster: {error}')
        try:
            progress_file.hold(STATE_FILE)
            load_state()                # before any listener: an unreadable progress file stops the start
        except StateUnreadable as error:
            refuse_start(log, error)
        build_content(log)
        equip_registry()  # prepare cached Ballplayer templates before sign-in
        try:
            pay_waiting_challenges(log)
        except StateUnreadable as error:
            refuse_start(log, error)
        except Exception as error:
            log(f'Challenge packs wait ({type(error).__name__})')
        try:
            log(f'cards: collection "{COLLECTION}", {len(cards())} cards with a roster player')
            if unlock_all_cards_enabled():
                log(f'cards: unlock mode active, {len(playable_cards())} playable editions')
        except StateUnreadable as error:
            refuse_start(log, error)
        except Exception as e:  # the snapshot or the roster may be absent; the server still runs
            log(f'cards: none ({type(e).__name__}: {e})')
        try:
            pay_owed_rewards_at_start(log)
        except StateUnreadable as error:
            refuse_start(log, error)
        except Exception as e:  # a reward must never stop the server; nothing was saved, the next start tries again
            log(f'rewards: not checked ({type(e).__name__}: {e})')

        async def go():
            retry = asyncio.create_task(retry_unsaved())  # The name keeps the task alive.
            pvp = pvp_setup()
            if _pvp.get('error'):
                log(f'head-to-head disabled: {_pvp["error"]}')
            srv = await serve(BIND, PORT, log, opts)
            web = await asyncio.start_server(connection_handler(opts, handle_web, log), BIND, WEB_PORT)
            log(f'listening on {BIND}:{PORT} for {", ".join(HOSTS)}; ping every {opts["ping"]} s, '
                f'replies: {opts["reply"]}; web API on http://{BIND}:{WEB_PORT}')
            if pvp:
                config = pvp[1]
                log(f'head-to-head: pairing service {config.service[0]}:{config.service[1]} (from {BIND}), '
                    f'identity {config.identity}, descriptor '
                    f'{config.descriptor_address}:{config.descriptor_port}')
            if stop_file:
                while not os.path.isfile(stop_file):
                    await asyncio.sleep(STOP_FILE_POLL)
                await stop_service((srv, web), opts, pvp[1] if pvp else None, log)
                return
            async with srv, web:
                try:
                    await asyncio.gather(srv.serve_forever(), web.serve_forever())
                finally:
                    if pvp:
                        pvp[1].shutting_down = True
                        pvp[1].game_control.abandoned = None
        try:
            asyncio.run(go())
        except KeyboardInterrupt:
            pass
        finally:
            progress_file.flush_all(wait=UNSAVED_LAST_WAIT, last=True)
            progress_file.let_go()
    else:
        sys.exit(__doc__ or 'usage: setup | play | gen-certs | selftest | run')


if __name__ == '__main__':
    main()
