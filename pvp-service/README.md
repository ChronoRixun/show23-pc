# Pairing service and relay

A small meeting point for head-to-head play. Two copies of the game can
already play each other directly over UDP when one hosts and the other joins
by address. That needs an open port and an exchange of addresses. This
service removes both needs:

* the **pairing service** (HTTP + JSON) lets the launcher on each PC find an
  opponent, by a six-character code or by picking any compatible open game;
* the **relay** (UDP) forwards the game's datagrams between the two players,
  so neither opens a port and the service never tells either player the
  other's network address.

The game never talks to the service. The launcher talks to the pairing
service, and a small tunnel inside each player's runtime wraps the game's
datagrams and sends them to the relay.

It is one Python process using only the standard library (Python 3.11 or
newer, Linux or Windows). All state is in memory.

## What it does not do

* **No accounts.** Nobody logs in. A display name is just a label.
* **No ranking.** Each PC settles its own rewards. The pairing service
  compares result reports and checks peer activity on Show 23 departure claims.
* **No anti-cheat.** The service cannot tell an honest game from a modified one.
* **No knowledge of the game protocol.** Payloads are forwarded as opaque
  bytes. They are never inspected, stored or logged.
* **No encryption of game traffic.** Relay datagrams are authenticated, not
  encrypted: anyone on the path can read the payloads.
* **No persistence.** A restart forgets every game and invalidates every
  token and relay credential.
* **No NAT hole punching.** All game traffic goes through the relay.

## Quick start

```sh
python demo.py                            # guided tour on loopback
python -m unittest discover -s tests      # the test suite
python -m pvp_service                     # run the service (loopback by default)
```

With the defaults the service listens on `127.0.0.1` only: TCP 10030 for the
pairing API and UDP 34500 for the relay. For direct access from other
machines, set `PVP_BIND_ADDRESS`, `PVP_TLS_CERT` and `PVP_TLS_KEY`.

## How two players meet

1. The host's launcher calls `POST /v1/games` and gets a `game_id`, a
   `host_token`, a `relay_credential` and, for a friend game, a `code`.
2. The other launcher calls `POST /v1/games/join` with that code (or asks for
   any open game) and gets a `join_token`, a `relay_credential` and the
   host's `settings`.
3. Each launcher keeps its token (it is the API credential) and hands the
   relay credential and the relay address to its runtime. While the runtime
   starts, the launcher calls the heartbeat endpoint every
   `heartbeat_interval` seconds so the game is not dropped.
4. Each tunnel registers with the relay: `HELLO`, then `PROVE` with the
   cookie the relay sent back. When both are registered, the relay tells
   both `READY` and from then on forwards `DATA` between them. Both tunnels
   must be registered within `PVP_RENDEZVOUS_TIMEOUT` (180 s) of the join.
5. When the game ends, each launcher may report the score and then deletes
   the game.

## Configuration

Everything is set through environment variables. Unset variables keep the
default.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PVP_BIND_ADDRESS` | `127.0.0.1` | Address both listeners bind to. Use an IP literal, e.g. `0.0.0.0` for all IPv4 interfaces. |
| `PVP_HTTP_PORT` | `10030` | TCP port of the pairing API. |
| `PVP_RELAY_PORT` | `34500` | UDP port of the relay. |
| `PVP_RELAY_PUBLIC_HOST` | empty | Relay host name told to launchers. Empty means "the host you reached the API on". |
| `PVP_RELAY_PUBLIC_PORT` | `0` | Relay port told to launchers. `0` means the port the relay is bound to. Only needed behind port forwarding. |
| `PVP_SECRET_FILE` | empty | File holding the secret that API tokens, relay keys, presence marks and knock network ids are derived from (at least 32 bytes, at most 64 KiB, a regular file). On POSIX it must be owner-only (`chmod 600`); a file its group or others may read or write stops the start. On Windows the ACL is not checked and every start logs the `icacls` step. Empty means a random secret is generated in memory at start, and a warning is logged: everything derived from it changes at each restart; allowed only on a numeric loopback bind. Set it for any deployment. |
| `PVP_INVITE_CODES_FILE` | empty | File with one invite code per line (blank and `#` lines ignored). When set, `POST /v1/games` and `POST /v1/games/join` need a matching `invite` field. Read at start and on `SIGHUP` where the platform has it; the codes are never logged. Empty means no invite is required. |
| `PVP_TLS_CERT` | empty | Certificate chain (PEM). Required with `PVP_TLS_KEY` for binds outside a numeric loopback IP. |
| `PVP_TLS_KEY` | empty | Private key (PEM) for the certificate. |
| `PVP_UNJOINED_TTL` | `600` | Seconds a game may wait for an opponent. |
| `PVP_MATCH_TTL` | `14400` | Hard lifetime of a match in seconds (4 hours). |
| `PVP_IDLE_TIMEOUT` | `60` | Seconds without a heartbeat or a relay datagram after which a game is dropped; also the time after which a silent side is unregistered from the relay. Greater than twice the advertised heartbeat and keepalive intervals. |
| `PVP_RENDEZVOUS_TIMEOUT` | `180` | Seconds after the join within which both tunnels must have been registered with the relay together; otherwise the match is dropped, heartbeats or not. |
| `PVP_SWEEP_INTERVAL` | `1` | Seconds between expiry sweeps. Deadlines are also checked on every access, so this only governs how soon unused state is freed. |
| `PVP_MAX_WAITING_GAMES` | `500` | Cap on games waiting for an opponent. |
| `PVP_MAX_MATCHES` | `100` | Cap on simultaneous matches. |
| `PVP_MAX_GAMES_PER_ADDRESS` | `4` | Cap on waiting games created from one source address. |
| `PVP_MAX_MATCHES_PER_ADDRESS` | `4` | Cap on matches in progress that one source address takes part in, as host or as joiner. |
| `PVP_BLOCK48_CAP` | `16` | Cap on listed players, on waiting games and on matches (each counted on its own) that one IPv6 /48 holds across its /64s. Raise it when many players share an ISP or mobile /48 pool. A refusal answers 429 naming "your network" and is logged at most once a minute per kind, with the count, never the block. IPv4 sources have only the per-address caps. |
| `PVP_MAX_CONNECTIONS` | `256` | API connections open at once, TLS handshakes included. |
| `PVP_MAX_CONNECTIONS_PER_ADDRESS` | `16` | API connections open at once from one source address. |
| `PVP_ALLOWED_ORIGINS` | empty | Comma-separated allowed Origin header values (e.g. `https://example.com`). Empty means every request that carries an `Origin` header is refused. |
| `PVP_RATE_CREATE_PER_MIN` | `10` | Game creations per minute per source address. |
| `PVP_RATE_JOIN_PER_MIN` | `30` | Join attempts per minute per source address. |
| `PVP_RATE_REQUESTS_PER_MIN` | `300` | API connections per minute per source address, counted when the connection is accepted. |
| `PVP_MAX_BODY_BYTES` | `4096` | Largest request body. |
| `PVP_MAX_SETTINGS_BYTES` | `1024` | Largest `settings` object, encoded as compact JSON. |
| `PVP_MAX_PAYLOAD` | `1400` | Largest game payload in one `DATA` datagram (at most 1400). |
| `PVP_RELAY_PACKETS_PER_SEC` | `300` | Datagrams per second accepted from each side of a match. |
| `PVP_RELAY_BYTES_PER_SEC` | `200000` | Bytes per second accepted from each side of a match, counted on the wire (13 bytes of framing included). At least `13 + PVP_MAX_PAYLOAD` and at least 67. |
| `PVP_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |

A malformed value or an unusable combination stops the start with a message
naming the setting. The secret, tokens, relay keys, payloads, request
contents and player addresses are never written to the log; an internal
error is logged by its exception type only.

## Pairing API

Base path `/v1`. Requests and responses are JSON (`application/json`,
UTF-8). The server answers one request per connection. Tokens are sent as
`Authorization: Bearer <token>`.

Requests must be well-formed HTTP/1.1 (with exactly one `Host` header) or
HTTP/1.0, with an origin-form target (`/path?query`). A request with a body
(create, join, result) must say `Content-Type: application/json`; the other
requests must not carry a body. Requests that carry an `Origin` header, as
browsers add to requests from web pages, are refused unless that origin is
listed in `PVP_ALLOWED_ORIGINS`. This setting filters request headers. The API serves native launchers and supplies neither CORS response headers nor browser preflight handling.

### Identity

Every create, join and list request carries the game identity. Two players
are compatible only if all four fields are equal.

| Field | Format | Meaning |
| --- | --- | --- |
| `title` | 1-32 of `A-Z a-z 0-9 . _ -` | Title id, e.g. `CUSA00000`. |
| `version` | 1-32 of `A-Z a-z 0-9 . _ + -` | Game version. |
| `build` | 1-64 of `A-Z a-z 0-9 . _ + -` | Runtime build id. |
| `data_hash` | 8-128 hex digits | Fingerprint of the gameplay data; compared without regard to letter case. |

Optional `name`: display name. Control and formatting characters are
removed, white space is collapsed, and it is cut to 24 characters; an empty
or missing name becomes `Player`. It is untrusted text: escape it before
showing it.

### Endpoints

| Method and path | Token | Request | Success |
| --- | --- | --- | --- |
| `POST /v1/games` | no | identity, `mode` (`"friend"` or `"open"`), optional `settings` (object), optional `name`, optional `test` (boolean), `invite` when required | `201` `{game_id, mode, code, host_token, relay_credential, relay, expires_in, heartbeat_interval}`; `code` is `null` for an open game |
| `POST /v1/games/join` | no | identity, optional `name`, optional `settings` (the joiner's own, object), `invite` when required, and exactly one of `code` (string), `quick` (`true`) or `game_id` (an open game from the list) | `200` `{game_id, join_token, relay_credential, settings, host_name, relay, expires_in, rendezvous_timeout, heartbeat_interval}` |
| `GET /v1/games?title=..&version=..&build=..&data_hash=..` | no | identity in the query | `200` `{games: [{game_id, name, settings, age}]}`, open games waiting for an opponent, oldest first, at most 50 |
| `POST /v1/games/{id}/heartbeat` | yes | no body | `200` `{state, role, peer_joined, peer_name, peer_settings, relay_registered, peer_relay_registered, rendezvous_done, rendezvous_expires_in, expires_in, result, settlement}` |
| `DELETE /v1/games/{id}` | yes | no body | `200` `{deleted: true}`; the game ends for both sides |
| `POST /v1/games/{id}/result` | yes | `{home_score, away_score, innings, reason}`, optional `side` (`home`/`away`) | `200` `{result: {reports, agreed}, settlement: {status, winner, decided_by}}` |
| `GET /v1/games/{id}/result` | yes | no body | `200` same result and settlement as POST, without refreshing either role's activity |
| `GET /v1/health` | no | no body | `200` `{status, waiting_games, matches, listed_players, relay_bound_sides}` |
| `GET /v1/stats` | no | no body | `200` `{status, games: {<game>: {waiting, in_match, listed, modes: {<mode>: {waiting, in_match, listed}}}}, test_games_hidden}` |

Details:

* `GET /v1/stats` gives counts for a public status board. A title is split at its
  first `.` into game and mode (`CUSA35521.online_rated` is game `CUSA35521`, mode
  `online_rated`); a title without a `.` counts under mode `default`. `waiting` is games
  waiting for an opponent, `in_match` is matches in progress and `listed` is players on
  the friends list. It holds counts only: no names, codes, addresses or game ids.
* A game created with `"test": true` (a test run's game) is left out of `/v1/stats` and
  counted in `test_games_hidden`, including after it is joined. It pairs and plays like
  any other game, and `/v1/health` still counts it. Clients that don't send the field are
  unaffected.
* `mode: "friend"` games are joined with their `code` only and never appear
  in the list. `mode: "open"` games appear in the list and are joined with
  `quick` (the oldest compatible one) or by `game_id`.
* When `PVP_INVITE_CODES_FILE` is set, `POST /v1/games` and
  `POST /v1/games/join` also need `invite`: a string equal to one of its
  codes, so only invited players obtain relay credentials. A missing or
  wrong `invite` is refused with 403 `invite_required`; the codes are
  compared in constant time and never logged.
* A `code` has six characters from `ABCDEFGHJKMNPQRSTUVWXYZ23456789` (no
  `0 O 1 I L`). Case, spaces and dashes are ignored when joining.
* `settings` is free-form and not interpreted: an object of strings (up to
  128 printable characters), finite numbers, booleans, nulls, arrays and
  objects, at most four levels deep. The joiner receives it unchanged.
  A joiner may send its own `settings` with the join (same rules and size
  limit); the host then sees them unchanged as `peer_settings` in its
  heartbeat answer. `peer_settings` is `null` before the join, when the
  joiner sent none, and always in the joiner's own heartbeat.
* `relay_credential` is what the runtime's tunnel needs to register with
  the relay (see "Relay protocol"). It is not an API token and the API
  refuses it; the token is not accepted by the relay.
* `relay` is `{host, port, protocol, max_payload, keepalive_interval,
  idle_timeout}`. `host: null` means "the host you reached this API on".
  `protocol` is the relay protocol version, currently `3`.
* `expires_in` is the hard limit in seconds (waiting time, or match
  lifetime). Independently, a game without a heartbeat or relay traffic for
  `idle_timeout` seconds is dropped, so call the heartbeat endpoint every
  `heartbeat_interval` seconds until the tunnels carry traffic. A match
  whose two tunnels have not both registered within the rendezvous timeout
  is dropped as well. Join returns the configured window in seconds as
  `rendezvous_timeout`. Heartbeat returns the remaining seconds in
  `rendezvous_expires_in` while a matched game awaits both tunnels, otherwise
  `null`. Once both sides are verified together, `rendezvous_done` stays true.
* Either token may call heartbeat, delete and result. `state` is `waiting`
  or `matched`. `relay_registered` / `peer_relay_registered` say whether
  each tunnel is currently registered (verified) with the relay.
* Open games whose host address already takes part in
  `PVP_MAX_MATCHES_PER_ADDRESS` matches are left out of the list and of
  quick join, because they could not be joined.
* Result reports: scores `0-999`, `innings` `0-99`, `reason` 1-24 of
  `a-z 0-9 _`. One report per side, only for a matched game. `agreed` is
  `null` until both have reported, then `true` only if all four fields are
  equal. The reports themselves are never returned. Report before deleting.
* Settlement (`pvp_service/settlement.py`): `reason` is how the game ended
  for the reporting side, in the game's own end names in lower case:
  `finished` (the score decides); `quit`, `forfeit`, `concede`,
  `surrendered` (the reporter left: it loses); `quit_on`, `forfeit_on`,
  `concede_on`, `disconnected_on` (the other side left or vanished: the
  reporter wins); `friendly_quit`, `friendly_quit_on`, `divergence` (no
  contest). `side` is the side the reporter played; without it the host
  counts as home and the joiner as away. `settlement.status` is `pending`
  (nothing settles yet: no report, a lone `finished` report, or a reason
  outside this list), `single` (one report whose reason names a leaver or no
  contest), `agreed` (two reports that tell the same story: the same score
  and innings for a finished game, or one side's `quit` and the other's
  `quit_on`, and so on) or `disputed` (two reports that do not). `winner` is
  `home`, `away`, `tie`, `none` (no contest) or `null`; `decided_by` is
  `score` or the leaver's reason. Ranking and rewards stay with the players.
* Show 23 DD and Online Rated settlements include `final`. A single
  admission or no-contest report can become final after 20 seconds.
  A single accusation stays pending until the accused role sends neither an
  authenticated heartbeat nor authenticated relay data for 45 seconds after
  the report or that role's most recent activity, whichever is later.
  Its final single verdict includes `peer_inactive: true`. Expiry with a
  pending accusation ends the match without a winner.
* A final settlement never changes (single-report finality). Once a lone
  report is final, the other side's report is refused with 409
  `result_closed`: a late reporter cannot turn the verdict into `agreed` or
  `disputed`, and reads it with `GET /v1/games/{id}/result` instead.
* No response contains a network address the service learned from a
  player's connection. Display names and `settings` are passed on as the
  players wrote them.

### Errors

Errors are `{"error": {"code": "...", "message": "...", ...}}`. Switch on
`code`; `message` is for developers.

| Status | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | Malformed HTTP: request line, target, header syntax, missing or repeated `Host`, a header that may appear once repeated, `Content-Length` together with `Transfer-Encoding`, a body shorter than announced. |
| 400 | `invalid_json` | Body is not one JSON object (also: repeated keys, `NaN`, bad UTF-8, nesting too deep). |
| 400 | `missing_field`, `unknown_field`, `invalid_field` | A field is absent, not accepted or malformed; `field` names it. |
| 400 | `invalid_request` | Fields contradict each other (e.g. both `code` and `quick`), or a body was sent to a request that takes none. |
| 400 | `settings_too_large` | `settings` exceeds the size limit. |
| 401 | `token_required`, `token_invalid` | No token, or one that is not genuine. |
| 403 | `token_wrong_game` | A genuine token for a different game. |
| 403 | `origin_not_allowed` | The request carries an `Origin` header that is not in `PVP_ALLOWED_ORIGINS`. |
| 403 | `invite_required` | `PVP_INVITE_CODES_FILE` is set and `invite` was missing or wrong. |
| 404 | `not_found` | No such path. |
| 404 | `game_not_found` | The game is over, expired or (for join by id) not an open game. |
| 404 | `code_not_found` | No game has this code. |
| 404 | `no_open_game` | Quick join found nothing compatible. |
| 405 | `method_not_allowed` | See the `Allow` header. |
| 408 | `request_timeout` | The request took longer than 10 seconds to arrive. |
| 409 | `identity_mismatch` | Identity differs from the host's; `field` is the first differing field, `fields` all of them. The host's values are not revealed. |
| 409 | `game_full` | The game already has two players. |
| 409 | `not_matched`, `already_reported` | Result reported for a game without an opponent, or twice by one side. |
| 409 | `result_closed` | A guarded result is already final (for example a lone report after 20 seconds); the report is not stored. |
| 410 | `code_expired` | The code belonged to a game that has ended. |
| 413 | `body_too_large` | Body larger than `PVP_MAX_BODY_BYTES`. |
| 415 | `unsupported_media_type` | A body that is not declared as `application/json`. |
| 429 | `rate_limited` | Too many requests from this address; see `Retry-After` and `retry_after`. |
| 429 | `too_many_games` | This address already has too many games waiting. |
| 429 | `too_many_matches` | This address, or the host's, already takes part in too many matches. |
| 431 | `headers_too_large` | Request head (request line, headers and the blank line) larger than 8192 bytes. |
| 501 | `not_implemented` | Chunked request bodies are not supported. |
| 503 | `service_full` | The cap on waiting games or on matches is reached. |

## Relay protocol

Version 3. One UDP port. Every datagram starts with a type byte; integers
are big-endian; `|` is concatenation and `[:n]` keeps the first `n` bytes.

### The relay credential

The API answer's `relay_credential` is 64 characters of unpadded base64url
encoding 48 bytes:

```
version (1, = 3) | role (1: 1 host, 2 join) | game_id (16) | relay_key (30)
```

The relay key is secret. It is derived by the service from its secret, the
game id and the role, and it is never sent over UDP.

### Registration (handshake)

| Type | Name | Direction | Body | Size |
| --- | --- | --- | --- | --- |
| `0x00` | `HELLO` | client to relay | `offer (26) \| hello_tag (16)` | 43 |
| `0x14` | `CHALLENGE` | relay to client | `version (1) \| cookie (24) \| challenge_tag (16)` | 42 |
| `0x04` | `PROVE` | client to relay | `claim (18) \| cookie (24) \| nonce (8) \| proof (16)` | 67 |
| `0x13` | `REJECTED` | relay to client | `version (1)` | 2 |

All labels below are ASCII terminated by one zero byte (`\0`). Use the
16 raw game ID bytes, the one-byte role from the credential and the following
layouts. Generate independent random eight-byte values for `attempt` (each
new HELLO) and `nonce` (each new PROVE). Retransmit an identical PROVE if
its answer is lost.

```
claim = version | game_id | role
offer = claim | attempt
hello_tag = HMAC-SHA256(relay_key, "pvp-relay/v3/hello\0" | offer)[:16]
challenge_tag = HMAC-SHA256(relay_key, "pvp-relay/v3/challenge\0" | offer | cookie)[:16]
proof = HMAC-SHA256(relay_key, "pvp-relay/v3/prove\0" | game_id | role | cookie | nonce)[:16]
```

The client echoes the entire cookie. The first eight bytes are an unsigned
big-endian generation. The remaining 16 bytes are the first 16 bytes of
HMAC-SHA256 under the relay's process-only cookie secret, over
`"pvp-relay/v3/cookie\0" | period | generation | claim | endpoint`.
The period is the signed big-endian 8-byte count of five-second monotonic
intervals. The endpoint is the IP version byte (4 or 6), the packed IP
address (4 or 16 bytes), the big-endian 2-byte port and the big-endian
4-byte IPv6 scope ID (zero for IPv4).

* A live role's authenticated HELLO earns an address-bound challenge.
  The client verifies its tag against the outstanding offer before sending
  PROVE. The relay accepts cookies from the current and preceding periods.
* The first generation is 1. The relay advertises the role's last accepted
  generation plus one. Only a valid proof for that generation can open a
  new session or move its binding. A competing proof must obtain another
  challenge. The counter survives idle expiry and BYE and never wraps.
* The relay answers an identical proof for the current, still-live binding
  while the cookie remains valid. It keeps both directional sequence states.
  Older generations cannot reopen a session. The prior verified binding can
  carry traffic until another binding proves itself or its deadline passes.
* REJECTED is an unauthenticated hint. A client keeps trying within its
  original deadline and raw-read budget. Only authenticated session traffic
  confirms the registration. A version hint cannot negotiate a downgrade.
* Each direct reply fits within the triggering request. Rejections and keyed
  challenges have separate relay-wide token buckets. An expired HELLO leaves
  removal and CLOSED notifications to the sweep or a subsequent game operation.

### Session

After a successful `PROVE` both sides of the exchange derive two keys:

```
K_c2r = HMAC-SHA256(relay_key, "pvp-relay/v3/client-to-relay\0" | cookie | nonce)
K_r2c = HMAC-SHA256(relay_key, "pvp-relay/v3/relay-to-client\0" | cookie | nonce)
```

Every later datagram in either direction has this form:

```
type (1) | seq (4) | payload (0..max_payload, DATA only) | tag (8)
tag = HMAC-SHA256(K, type | seq | payload)[:8]      K = K_c2r or K_r2c by direction
```

| Type | Name | Direction | Payload | Meaning |
| --- | --- | --- | --- | --- |
| `0x01` | `DATA` | both | 0 to 1400 bytes of game payload | Client to relay: forward to the peer. Relay to client: a game datagram from the peer. |
| `0x02` | `KEEPALIVE` | client to relay | none | Keeps the registration alive. Answered with the current status. |
| `0x03` | `BYE` | client to relay | none | Unregisters the sender. The game itself stays until deleted or idle. |
| `0x10` | `WAITING` | relay to client | none | You are registered; your peer is not (yet, or any more). |
| `0x11` | `READY` | relay to client | none | You are registered and so is your peer. |
| `0x12` | `CLOSED` | relay to client | none | The game has ended (deleted, expired, idle or service stopping). You are no longer registered. |

* **Overhead: 13 bytes per datagram** (type, 4-byte sequence number, 8-byte
  tag). A full 1400-byte payload is a 1413-byte UDP payload, 1441 bytes
  with IPv4 and UDP headers. Status datagrams and `KEEPALIVE` are 13 bytes.
* `seq` starts at 1 in each direction of each session and goes up by one
  per datagram sent. A receiver accepts each sequence number once and
  accepts numbers up to 63 behind the newest one it has seen, so moderate
  reordering passes and replays do not. At 2^32 - 1 the sender stops to avoid wrapping. Start a new
  registration before either direction runs out. Apply status changes only
  in increasing status sequence order within each session. DATA retains the
  full reorder window.
* A datagram with a wrong tag, a repeated or too old sequence number, a
  wrong size, or from an address that is not verified is dropped without an
  answer. The relay checks the game's and both sides' deadlines with the
  same clock reading before a datagram refreshes anything or is forwarded.
* A payload is only ever sent to the verified address of the other side of
  the same game, and only while both sides are registered.
* A status is sent in answer to `PROVE` and `KEEPALIVE`, and unprompted when
  the peer registers, leaves or goes silent, and when the game ends. An
  unprompted status can be lost like any datagram; the answer to the next
  `KEEPALIVE` carries the current state.
* The relay keeps UDP semantics: datagrams may be lost, duplicated or
  reordered by the network; the relay itself adds no reordering.

### Evolving the protocol

The credential and every handshake datagram carry the version. A relay
answers a handshake in a version it does not speak with `REJECTED`, which
names the version it does speak; the API advertises it as `relay.protocol`.
Session datagrams carry no version: it is fixed by the handshake that
opened the session. Type values `0x05`-`0x0f` and `0x15`-`0xff` are unused.

`pvp_service/relay_client.py` is a self-contained reference client
(`hello`, `send`, `receive`, `poll`, `keepalive`, `wait_for_peer`,
`close`). It keeps at most `max_inbox` (256) received payloads, dropping the
oldest. Each negotiation, receive or peer wait allows up to 256 raw reads.
`poll` takes an explicit `max_datagrams` raw-read limit (default 256) and
returns the number handled. All retries share the original deadline. A zero
poll or receive timeout requests a bounded nonblocking drain.

## Limits

| Limit | Default | What happens beyond it |
| --- | --- | --- |
| Waiting time of an unjoined game | 10 minutes | Game removed; its code answers `code_expired`. |
| Match lifetime | 4 hours | Match removed; both tunnels get `CLOSED`. |
| Rendezvous after the join | 180 seconds | Match removed unless both tunnels have registered together. |
| Idle time (no heartbeat, no datagram) | 60 seconds | Game removed. A side silent that long is unregistered and its peer told `WAITING`. |
| Datagrams per side | 300 per second, burst of one second's worth | Excess dropped silently. `PROVE` and `KEEPALIVE` count. |
| Bytes per side | 200 000 per second, burst of one second's worth | Excess dropped silently. Counted with the 13-byte framing. |
| Game payload | 1400 bytes | Larger datagrams dropped. |
| UDP handshake replies | Separate 100/s buckets for rejections and challenges (200/s combined), plus 32 challenges/s per API admission source and 16 challenges/s per game role. Each bucket holds one second of burst. | Excess replies are dropped. |
| Challenge cookie | valid 5 to 10 seconds | `PROVE` answered `REJECTED`; start again with `HELLO`. |
| Simultaneous matches | 100, and 4 per source address (16 per IPv6 /48, `PVP_BLOCK48_CAP`) | Join answers `service_full` / `too_many_matches`. |
| Waiting games | 500, and 4 per source address (16 per IPv6 /48, `PVP_BLOCK48_CAP`) | Create answers `service_full` / `too_many_games`. |
| Listed players (presences) | 500, and 4 per source address (16 per IPv6 /48, `PVP_BLOCK48_CAP`) | Create answers `presence_full` / `too_many_presences`. |
| Creates / joins per source address | 10 / 30 per minute | `rate_limited`. |
| Connections per source address | 300 per minute, counted on accept | HTTPS closes the TCP connection before TLS. Plain HTTP returns 429. |
| Request body / head | 4096 bytes / 8192 bytes | `body_too_large` / `headers_too_large`. |
| Time to complete the TLS handshake | 10 seconds | The connection is aborted. |
| Time to send a request | 10 seconds | `request_timeout`. |
| Time for an orderly close | 2 seconds | The connection is aborted. |
| Connections at once | 256, and 16 per source address | Further connections are aborted on accept, before any TLS handshake. A connection counts until its socket is closed. |

Admission sources use the API peer's IPv4 address or IPv6 /64 prefix.
Waiting games, matches and listed players are also capped per IPv6 /48 as
a whole (`PVP_BLOCK48_CAP`, 16 of each by default), so one subscriber
cannot fill the service by rotating /64s. A /48 at its cap is refused with
a message naming "your network" (not "this address") and logged as
`an IPv6 /48 reached its cap of N <kind> (PVP_BLOCK48_CAP)`, at most once a
minute per kind; players sharing an ISP or mobile /48 pool who meet it need
a larger value.
Both roles share the 32-challenge allowance when they join through the
same source, including two players behind one NAT. Changing a tunnel's
UDP address leaves its admission source and allowance in place.

## Running it on a server

The service needs Python 3.11+ and this folder, nothing else.

**Secret.** Create a secret file once and make it readable by the service
user only:

```sh
python -c "import secrets; print(secrets.token_hex(32))" > /etc/pairing-service/secret
chmod 600 /etc/pairing-service/secret
```

The service refuses to start on POSIX when the file is open to its group or
to others (any of the mode bits `077`), names the mode it found, and asks for
`chmod 600`. On Windows the mode bits do not say who may read a file (its
ACL does) and the service does not read ACLs, so every start there logs a
warning with the step: restrict the file to the service account, SYSTEM and
Administrators yourself, for example

```bat
icacls "C:\pairing-service\secret" /inheritance:r /grant:r "<service account>:(R)" "*S-1-5-18:(F)" "*S-1-5-32-544:(F)"
```

Without `PVP_SECRET_FILE` the service starts only on a numeric loopback
bind (like plain HTTP), with a random secret and a warning in the log; any
other bind refuses to start until the file is set.

The marks listed players are shown with (`mark` in the presence answers,
an HMAC of this secret over the player's tag) and the network ids knocks
carry (`block`) come from it as well: keep the file and back it up, or
every listed player's mark and every knock network id changes at each
restart.

**Ports.** For direct deployments, allow inbound TCP on the API port and
inbound UDP on the relay port. Keep the relay port below 49152, outside the
range the system hands out for outgoing connections. Players need no open
ports.

**Direct HTTPS.** Any bind outside a numeric loopback IP, including
`0.0.0.0` and `::`, requires `PVP_TLS_CERT` and `PVP_TLS_KEY`. The service
loads the PEM certificate chain and its matching private key before opening
either listener. Use a certificate players trust for the hostname they
connect to. The reference client takes a verifying context such as
`ssl.create_default_context()` for HTTPS. Restart the service after a
certificate renewal.

**TLS-terminating proxy.** Bind the service to `127.0.0.1` or `::1` and
leave its TLS settings empty. Have a trusted proxy listen on public HTTPS
and forward pairing requests over HTTP to that loopback address. Keep the
backend TCP port local and expose the pairing routes only over HTTPS.
Separately forward the public UDP relay port to the loopback relay, with
distinct backend endpoints for different UDP clients. Set
`PVP_RELAY_PUBLIC_HOST` and `PVP_RELAY_PUBLIC_PORT` if the advertised relay
endpoint differs from the API hostname or backend UDP port. The service
uses the TCP peer and ignores forwarding headers, so users of one proxy
share its API limits and UDP challenge allowance. Check those limits when
sizing a proxy deployment. Plain HTTP also works directly on loopback for
development.

If a public plaintext deployment may have exposed credentials, revoke
affected invite codes and invalidate affected live matches after switching
to HTTPS. Restarting the service invalidates all live matches.

**As a system service.** An example unit for systemd:

```ini
[Unit]
Description=Pairing service and relay
After=network-online.target
Wants=network-online.target

[Service]
User=pairing
WorkingDirectory=/opt/pairing-service
ExecStart=/usr/bin/python3 -m pvp_service
Environment=PVP_BIND_ADDRESS=0.0.0.0
Environment=PVP_SECRET_FILE=/etc/pairing-service/secret
Environment=PVP_TLS_CERT=/etc/pairing-service/fullchain.pem
Environment=PVP_TLS_KEY=/etc/pairing-service/privkey.pem
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

On Windows, run the same command (`python -m pvp_service`) from any service
wrapper with the variables set in the service's environment.

**Sizing.** Worst-case relay bandwidth is `matches x 2 x bytes per second`
in each direction: 40 MB/s with the defaults, far more than a real game
uses. Set `PVP_MAX_MATCHES` and `PVP_RELAY_BYTES_PER_SEC` to what the
machine's connection can carry. Each forwarded datagram costs the relay two
truncated HMAC-SHA256 computations (one check, one new tag).

**Stopping.** On `SIGTERM` or Ctrl+C the service stops accepting
connections, tells every registered tunnel `CLOSED`, aborts API connections
that are still open after at most 2 seconds, and exits. Running games do not
survive a restart. Embedded callers create a new `PairingService` instance for each run.

## Security notes

* **Two credentials per player.** The API token (48 characters) authorises
  heartbeat, result and delete for one role of one game. The relay
  credential carries a separate 30-byte relay key for the same role. Both
  are HMAC-SHA256 values under the service secret with different labels, so
  neither can be computed from the other, and each is refused where the
  other belongs. Both travel only inside API answers; serve the API over
  HTTPS.
* **Nothing secret crosses UDP.** A tunnel proves it holds the relay key with
  an HMAC over a relay-chosen cookie and its own nonce. Someone who records
  the handshake learns the game id and role, which give no rights.
* **Return reachability.** An address becomes a forwarding destination only
  after it has received a cookie and returned it, so a forged source
  address cannot be made a destination. The cookie is bound to the address,
  game and role and expires within 10 seconds; the relay stores nothing per
  `HELLO`.
* **Authenticated session.** Every `DATA`, `KEEPALIVE`, `BYE` and status
  carries an 8-byte tag and a sequence number with a replay window. A
  datagram forged from a registered player's address, or replayed, is
  dropped; it cannot inject data, refresh activity or end the registration.
* **Bounded handshake replies.** Each answer to an unverified endpoint
  fits inside its request size. Rejection traffic cannot draw from the
  authenticated challenge allowance.
* **Traffic visibility and loss.** Payloads travel in cleartext. An observer
  can replay a HELLO to solicit a bounded challenge. Each CHALLENGE is
  authenticated against its HELLO attempt. REJECTED conveys an unverified
  hint. Someone on the path can still drop packets and interrupt play.
* **Privacy.** The service never returns or logs the network addresses it
  learns from players' connections. It cannot keep private what players put
  in their display names or `settings`, or what the game itself puts in its
  payloads (some games embed addresses); check the real game's traffic
  before promising players that their address stays hidden.
* **Friend codes** have about 29.7 bits (six of 31 symbols). Joins are rate
  limited per source address, so guessing a live code takes very many
  addresses; an unknown code and an expired one get different answers.
* Result reports are statements by the players, not facts.

## Layout

| Path | Content |
| --- | --- |
| `pvp_service/config.py` | Settings, environment variables, secret loading. |
| `pvp_service/tokens.py` | API tokens and relay credentials. |
| `pvp_service/validation.py` | Strict parsing of everything a client sends. |
| `pvp_service/ratelimit.py` | Token buckets and per-address limiting. |
| `pvp_service/registry.py` | Games in memory: create, join, expire, results. |
| `pvp_service/settlement.py` | Settling a match from the two result reports. |
| `pvp_service/http_api.py` | The HTTP/1.1 server and the API routes. |
| `pvp_service/protocol.py` | Relay wire format: constants, HMACs, replay window. |
| `pvp_service/relay.py` | The UDP relay. |
| `pvp_service/service.py` | Wires the parts together. |
| `pvp_service/__main__.py` | `python -m pvp_service`. |
| `pvp_service/relay_client.py` | Reference relay client (standalone). |
| `pvp_service/api_client.py` | Minimal API client. |
| `pvp_service/background.py` | Runs the service on a thread (tests, demo). |
| `demo.py` | Guided tour on loopback. |
| `tests/` | The test suite. |
| `NOTES-for-integration.md` | Open questions for the runtime-side tunnel. |

## Licence

MIT. See `LICENSE`.
