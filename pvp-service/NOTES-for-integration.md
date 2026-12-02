# Notes for the runtime-side tunnel

Open questions that the service cannot answer on its own, each with a
recommendation. "Tunnel" means the code inside a player's runtime that wraps
the game's datagrams; "launcher" means the program that talks to the pairing
API and starts the runtime. The wire format is in the README ("Relay
protocol", version 3); `pvp_service/relay_client.py` implements it in one
file.

## 1. How does the tunnel learn that the peer has arrived?

Three signals exist, from fastest to most reliable:

* the relay sends `READY` (0x11) unprompted to the side that was already
  registered, at the moment the second side registers;
* every successful `PROVE` and every `KEEPALIVE` is answered with the
  current status (`WAITING` 0x10 or `READY` 0x11);
* the launcher's heartbeat answer has `peer_joined` and
  `peer_relay_registered`.

The unprompted `READY` is a single datagram and can be lost.

**Recommendation:** treat the status as a state, not an event. Send
`KEEPALIVE` every 0.5 s while the last status seen is `WAITING`, and every
`keepalive_interval` seconds after that. Start (or release) the game's own
connection attempt on the first `READY`. Do not buffer game datagrams while
waiting: the relay drops `DATA` until both sides are registered, and a
connection handshake that retries will simply succeed on a later attempt.

## 2. What does the game connect to?

The game expects "host listens, joiner connects to an address". With the
tunnel there is no peer address to give it.

**Recommendation:** intercept at the runtime's socket layer rather than
running a separate local proxy. The host's game binds as usual; the joiner's
game is told a fixed placeholder address. The tunnel rewrites every
datagram the game sends to its one peer into `DATA` to the relay, and hands
every received `DATA` payload to the game as if it came from that
placeholder address and port. One peer, one mapping, no table. Check early
whether the game puts its own or its peer's address *inside* payloads (some
engines do); if it does, the placeholder must be what both sides expect,
and see section 16.

## 3. Ordering, loss and duplication

The relay forwards each datagram once, in the order it reads them from its
socket. The network on either leg can still lose, duplicate or reorder
datagrams, exactly as on a direct connection, and the relay drops datagrams
over the rate caps. The session's sequence numbers exist for authentication
only: a duplicate is dropped, a datagram up to 63 positions late is still
delivered, an older one is dropped. Apply WAITING, READY and CLOSED only in increasing status-sequence order for the current session.

**Recommendation:** add no further sequence numbers and no retransmission in
the tunnel. The game already runs over UDP and has its own handling; a
second reliability layer would add latency and fight with it. The tunnel
must never reorder or coalesce: one game datagram in, one `DATA` out.

## 4. Datagram size (MTU)

The tunnel adds 13 bytes (type, sequence number, tag). The relay accepts up
to 1400 payload bytes (`relay.max_payload` in the API answer), which makes
1441 bytes on the wire with IPv4 and UDP headers: safe on ordinary links
(1500, or 1492 with PPPoE), too large for some tunnelled or mobile links
(the relay's operator can lower `PVP_MAX_PAYLOAD`). A larger datagram is
dropped silently by the relay.

**Recommendation:** measure the largest datagram the game ever sends during
a full game on a LAN (roster exchange and end-of-game screens included)
before anything else. If it stays under 1400, nothing more is needed; make
the tunnel log (not send) anything larger. If the game does send larger
datagrams, the tunnel needs fragmentation and reassembly, which is a real
design task and should be decided before the tunnel is written.

## 5. What happens when a player's address changes?

The relay knows a player by its verified source address and port. If a NAT
gives the player a new mapping mid-game (idle mapping expired, router
restarted, connection switched), the player's `DATA` now arrives from an
unverified address and is dropped without an answer, and the peer's `DATA`
goes to the old mapping. Neither side is told.

**Recommendation:** the tunnel keeps the relay credential for the whole
match and watches for silence. If nothing at all has arrived from the relay
for about three keepalive intervals, register again (`HELLO`, then `PROVE`
with the new cookie), and keep doing so with a back-off. Registering again
is safe: until the new address has proved itself, the old one keeps
working, and from the same address it just opens a fresh session. Send
`KEEPALIVE` every `keepalive_interval` seconds regardless of traffic; the
answer both proves the registration is alive and keeps the NAT mapping open
(some mappings expire after 30 seconds of silence in the inbound
direction).

## 6. Who does what, and how does the credential reach the runtime?

**Recommendation:**

* The launcher makes every API call and keeps the API token to itself. The
  runtime only speaks UDP and only needs the relay credential, the relay
  host and port, and `max_payload`.
* The launcher passes those to the runtime through an environment variable
  or a file only the user can read, not on the command line (command lines
  are visible to other processes).
* The launcher calls the heartbeat endpoint every `heartbeat_interval`
  seconds from the moment the game is created or joined until its heartbeat
  answer shows `relay_registered: true`, then may slow down or stop: relay
  traffic keeps the game alive from there. A runtime that needs longer than
  `idle_timeout` (60 s) to start would otherwise lose the game before it
  registers.
* Both tunnels must be registered at the same time within
  `rendezvous_timeout` (180 s by default) of the join, or the match is
  dropped even while heartbeats continue. Join advertises the operator's window. While waiting, show the heartbeat's `rendezvous_expires_in` countdown until `rendezvous_done` becomes true. A runtime that can take longer to
  start needs the operator to raise `PVP_RENDEZVOUS_TIMEOUT`.
* The heartbeat endpoint takes no body; requests with a body must say
  `Content-Type: application/json`; and the API refuses requests carrying
  an `Origin` header, so do not call it from a browser view.
* When the runtime exits, the launcher reports the result and then deletes
  the game. Deleting first makes the report impossible.

## 7. How does the launcher learn the score?

The result endpoint needs `home_score`, `away_score`, `innings` and a
`reason`. The service cannot know them; something on the PC must.

**Recommendation:** decide this with the reward logic, since each PC settles
its own rewards from the same data. Agree on a fixed list of `reason` values
that both sides produce identically for the same ending (for example
`completed`, `forfeit_host`, `forfeit_join`, `disconnect`), because the
service compares the four fields for exact equality. A disagreement is only
reported back as `agreed: false`; nothing acts on it.

## 8. Settings, sides and the data hash

The service stores the host's `settings` and hands them to the joiner
unchanged. It does not check them and does not know which side is home.

**Recommendation:** put everything both runtimes must agree on into
`settings` (teams, stadium, innings, rule options, and who is home) and have
the joiner's launcher apply them without asking. Define precisely what
`data_hash` covers: every file that changes gameplay or the simulation
(rosters, attribute tables, patches), and nothing cosmetic, so that players
are not kept apart by differences that cannot desynchronise a game. Compute
it once per installation and cache it.

## 9. Quick match when nobody is waiting

`quick` joins the oldest compatible open game and fails with `no_open_game`
if there is none. Two players who press "quick match" at the same moment
both get that answer, both create an open game, and both wait.

**Recommendation:** in the launcher: try `quick`; on `no_open_game` create
an open game; while waiting, list open games every few seconds, and if an
*older* compatible game than one's own appears, delete one's own and join
the older one. Age ordering makes exactly one of the two give way. A later
service version could offer this as a single "join or create" call.

## 10. When the peer disappears

If the peer says `BYE`, goes silent for the idle timeout, or re-registers,
the tunnel receives `WAITING` or `READY` again. If the game is deleted or
expires, both tunnels receive `CLOSED`. The game itself only sees silence.

**Recommendation:** on `CLOSED`, tell the runtime to end the session at once
and let the launcher show why. On `WAITING` after `READY`, keep the session
for a grace period (the peer may be re-registering after an address change)
and let the game's own timeout decide. Send `BYE` on a clean exit so the
other side learns immediately.

## 11. Trust in addresses and credentials

Protocol 3 authenticates HELLO and CHALLENGE with the role's relay key and
a fresh attempt nonce. Verify the challenge against the outstanding HELLO.
Echo its generation-bearing cookie in PROVE, and include the whole cookie
in both directional session keys. A restarted tunnel learns the next
generation from the relay. Only an exact, live proof retry preserves the
current keys and counters.

* Payloads are authenticated and travel in cleartext.
* REJECTED carries an unverified hint. Continue within the original deadline
  and raw-read budget. Only authenticated session traffic confirms success.
* A network participant can still delay or discard packets.
* the API answers must travel over HTTPS, since they carry both
  credentials.

**Recommendation:** accept these for unranked play. If payload privacy
matters later, the session keys are already in place: a future version could
encrypt `DATA` with an AEAD from a library the runtime already ships. The
`protocol` field in the API answer and the version byte in every handshake
datagram exist so that tunnels and relay can tell versions apart.

## 12. Latency and where the relay runs

Every datagram takes two legs instead of one. With a single relay, two
players far from it but close to each other pay for the detour.

**Recommendation:** show the player a number before the game starts. The
time between sending `KEEPALIVE` and receiving the status is the round trip
to the relay; the launcher can add its own and the peer's (exchanged through
`settings` or shown separately). The API answer already carries `relay.host`
so that a later version can direct a match to one of several relays.

## 13. Are the rate caps right for this game?

The defaults (300 datagrams and 200 000 bytes per second per side) are a
guess. Datagrams over the cap are dropped silently and look like packet
loss. `KEEPALIVE` and `PROVE` count towards the datagram cap, and the byte
cap counts each datagram with its 13 bytes of framing.

**Recommendation:** capture a full game between two copies on a LAN and
record the peak datagrams per second and bytes per second per side (add 13
bytes per datagram). Set the caps to about three times the peak.

## 14. IPv4 and IPv6

The relay binds one address family. A registration is per address, so a
client must use one family consistently for a match.

**Recommendation:** IPv4 only for the first version; resolve the relay host
to an IPv4 address in the tunnel.

## 15. Players on the same network

Two players behind the same router are sent through the relay like anyone
else, although a direct connection would be faster. They also share the
per-address caps (4 matches, 4 waiting games, 16 API connections).

**Recommendation:** leave it: friends on one LAN already have direct play.

## 16. What "the peer never learns your address" covers

The service never returns or logs the network addresses it learns from
connections and datagrams. It passes on unchanged what the players
themselves supply: display names, `settings`, and every game payload.

**Recommendation:** before telling players their address stays private,
capture the real game's traffic and check that no payload carries a local
or public address, a console or account identifier, or a host name. If one
does, the tunnel has to rewrite it, and the placeholder from section 2 is
the natural replacement.
