// Self-test of the --show23-versus address rule (gpu/bbnet/show23_versus_rule.h): parsing, what a
// host and a joiner accept, lock onto, send and bind; and of the --show23-pvp fixture rule
// (gpu/bbnet/show23_pvp_rule.h). No sockets; runs without the game.
//   ninja -C out/gpu show23-versus-test && out/gpu/show23-versus-test.exe

#include "show23_versus_rule.h"
#include "show23_pvp_rule.h"
#include "show23_relay_rule.h"

#include <cassert>
#include <cstdio>
#include <string>

using namespace Show23Versus;

static uint32_t A(const char* text) {
    uint32_t value = 0;
    const bool ok = ParseAddress(text, value);
    assert(ok);
    return value;
}

static const uint8_t connect_request[13] = {0x01, 0x00, 0x01, 0xc0, 0xec, 0xe0, 0xf2,
                                            0x02, 0xc2, 0xad, 0xd2, 0x8e, 0x02};
static const uint8_t accept_reply[8] = {0x02, 0x00, 0x01, 0xc0, 0xec, 0xe0, 0xf2, 0x02};
static const uint8_t keep_alive[2] = {0x18, 0x00};
static const uint8_t data_packet[29] = {0x30, 0x00, 0x14, 0x18};

static Config Parsed(const char* spec, uint16_t local_port = GamePort) {
    Config c;
    std::string error;
    const bool ok = ParseSpec(spec, c, error);
    if (!ok) {
        std::fprintf(stderr, "unexpected refusal of %s: %s\n", spec, error.c_str());
    }
    assert(ok);
    Finish(c, local_port);
    return c;
}

static std::string Refusal(const char* spec) {
    Config c;
    std::string error;
    const bool ok = ParseSpec(spec, c, error);
    assert(!ok && !error.empty());
    return error;
}

static int checks = 0;
#define CHECK(x)                                                                                   \
    do {                                                                                           \
        assert(x);                                                                                 \
        ++checks;                                                                                  \
    } while (0)

static void Addresses() {
    uint32_t a = 0;
    CHECK(ParseAddress("127.0.0.1", a) && a == 0x7f000001);
    CHECK(ParseAddress("192.168.1.20", a) && a == 0xc0a80114);
    CHECK(ParseAddress("0.0.0.0", a) && a == 0);
    for (const char* bad : {"", "1.2.3", "1.2.3.4.5", "1.2.3.256", "01.2.3.4", "1.2.3.4 ", " 1.2.3.4",
                            "1..3.4", "a.b.c.d", "1.2.3.4:", "localhost", "-1.2.3.4", "1.2.3.0x4",
                            "1111.2.3.4"}) {
        CHECK(!ParseAddress(bad, a));
    }
    CHECK(IsUnicast(A("10.0.0.1")) && IsUnicast(A("127.0.0.2")) && IsUnicast(A("100.64.1.1")));
    CHECK(!IsUnicast(A("0.0.0.0")) && !IsUnicast(A("0.1.2.3")) && !IsUnicast(A("224.0.0.1")) &&
          !IsUnicast(A("239.255.255.250")) && !IsUnicast(A("255.255.255.255")) &&
          !IsUnicast(A("240.0.0.1")));
    uint16_t p = 0;
    CHECK(ParsePort("3450", p) && p == 3450);
    CHECK(ParsePort("65535", p) && p == 65535);
    CHECK(ParsePort("1024", p) && p == 1024);
    for (const char* bad : {"", "0", "1023", "65536", "03450", "34a0", "-3450", "99999999"}) {
        CHECK(!ParsePort(bad, p));
    }
}

static void Specs() {
    Config c = Parsed("host");
    CHECK(c.role == Role::Host && !c.peer_given && c.peer_port == 0 && c.local_port == 3450);
    c = Parsed("host:127.0.0.2");
    CHECK(c.role == Role::Host && c.peer_given && c.peer_addr == A("127.0.0.2") && c.peer_port == 0);
    c = Parsed("host:203.0.113.7:4000");
    CHECK(c.peer_given && c.peer_addr == A("203.0.113.7") && c.peer_port == 4000);
    c = Parsed("join:127.0.0.1");
    CHECK(c.role == Role::Join && c.peer_addr == A("127.0.0.1") && c.peer_port == 3450);
    c = Parsed("join:192.168.1.20", 4000); // the joiner sends to the host on its own port
    CHECK(c.peer_port == 4000 && c.local_port == 4000);
    c = Parsed("join:127.0.0.1:3450", 3451); // two copies on one address: ports differ
    CHECK(c.peer_port == 3450 && c.local_port == 3451);

    CHECK(Refusal("join").find("host's address") != std::string::npos);
    CHECK(Refusal("join:").find("host's address") != std::string::npos);
    CHECK(!Refusal("host:").empty());
    CHECK(!Refusal("").empty());
    CHECK(!Refusal("Host").empty());
    CHECK(!Refusal("hostx").empty());
    CHECK(!Refusal("client:1.2.3.4").empty());
    CHECK(Refusal("join:example.com").find("numeric") != std::string::npos);
    CHECK(Refusal("join:0.0.0.0").find("unicast") != std::string::npos);
    CHECK(Refusal("join:255.255.255.255").find("unicast") != std::string::npos);
    CHECK(Refusal("join:224.0.0.5").find("unicast") != std::string::npos);
    CHECK(Refusal("join:1.2.3.4:80").find("port") != std::string::npos);
    CHECK(Refusal("join:1.2.3.4:").find("port") != std::string::npos);
    CHECK(!Refusal("join:1.2.3.4:3450:1").empty());
    CHECK(!Refusal("join:[::1]").empty());
}

static void Joiner() {
    const Config c = Parsed("join:127.0.0.1");
    Lock l = InitialLock(c);
    const Endpoint host{A("127.0.0.1"), 3450};
    CHECK(l.locked && l.peer == host);
    // Accepts exactly the host's address and port, anything it sends.
    CHECK(Inbound(c, l, host, keep_alive, sizeof(keep_alive)) == In::Accept);
    CHECK(Inbound(c, l, host, connect_request, sizeof(connect_request)) == In::Accept);
    // Everything else is dropped: other port, other address, connect requests included.
    CHECK(Inbound(c, l, {A("127.0.0.1"), 3451}, keep_alive, 2) == In::Drop);
    CHECK(Inbound(c, l, {A("127.0.0.3"), 3450}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("10.0.0.9"), 3450}, data_packet, 29) == In::Drop);
    // Sends only to the host (as the game names it: the address and port 3450).
    Endpoint wire;
    CHECK(Outbound(l, {A("127.0.0.1"), 3450}, wire) && wire == host);
    CHECK(!Outbound(l, {A("127.0.0.3"), 3450}, wire));
    CHECK(!Outbound(l, {A("127.0.0.1"), 10000}, wire));
    CHECK(!Outbound(l, {A("8.8.8.8"), 3450}, wire));
    CHECK(BindFor(c) == Bind::Instance);
    CHECK(BindFor(Parsed("join:192.168.1.20")) == Bind::Route);
}

static void JoinerOtherPort() {
    // Host on 3450, joiner bound to 3451 on the same address: the game still names port 3450.
    const Config c = Parsed("join:127.0.0.1:3450", 3451);
    const Lock l = InitialLock(c);
    Endpoint wire;
    CHECK(Outbound(l, {A("127.0.0.1"), 3450}, wire) && wire == (Endpoint{A("127.0.0.1"), 3450}));
    // A joiner on 4000 talking to a host on 4000: the game names 3450, the wire uses 4000.
    const Config d = Parsed("join:192.168.1.20", 4000);
    const Lock m = InitialLock(d);
    CHECK(Outbound(m, {A("192.168.1.20"), 3450}, wire) && wire == (Endpoint{A("192.168.1.20"), 4000}));
    CHECK(Outbound(m, {A("192.168.1.20"), 4000}, wire) && wire == (Endpoint{A("192.168.1.20"), 4000}));
    CHECK(!Outbound(m, {A("192.168.1.20"), 4001}, wire));
    CHECK(Inbound(d, m, {A("192.168.1.20"), 4000}, keep_alive, 2) == In::Accept);
    CHECK(Inbound(d, m, {A("192.168.1.20"), 3450}, keep_alive, 2) == In::Drop);
    CHECK(GuestView(Lock{}, {A("192.168.1.20"), 4000}) == (Endpoint{A("192.168.1.20"), 3450}));
}

static void HostWithoutPeer() {
    const Config c = Parsed("host");
    Lock l = InitialLock(c);
    CHECK(!l.locked);
    CHECK(BindFor(c) == Bind::Wildcard);
    Endpoint wire;
    // Nothing leaves before a peer is locked.
    CHECK(!Outbound(l, {A("127.0.0.2"), 3450}, wire));
    // Before the lock only a connection request is let in; keep-alives, data and accepts are not.
    const Endpoint joiner{A("192.168.1.30"), 3450};
    CHECK(Inbound(c, l, joiner, keep_alive, 2) == In::Drop);
    CHECK(Inbound(c, l, joiner, data_packet, 29) == In::Drop);
    CHECK(Inbound(c, l, joiner, accept_reply, 8) == In::Drop);
    CHECK(Inbound(c, l, joiner, connect_request, 4) == In::Drop); // too short
    // Nor from an address that cannot be a peer.
    CHECK(Inbound(c, l, {A("0.0.0.0"), 3450}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("224.0.0.1"), 3450}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("192.168.1.30"), 0}, connect_request, 13) == In::Drop);
    // The first valid request locks (address and port) ...
    CHECK(Inbound(c, l, joiner, connect_request, 13) == In::AcceptAndLock);
    l.locked = true;
    l.peer = joiner;
    // ... and from then on only that endpoint gets in, even with a valid request.
    CHECK(Inbound(c, l, joiner, keep_alive, 2) == In::Accept);
    CHECK(Inbound(c, l, {A("192.168.1.31"), 3450}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("192.168.1.30"), 3451}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("127.0.0.3"), 50000}, data_packet, 29) == In::Drop);
    CHECK(Outbound(l, {A("192.168.1.30"), 3450}, wire) && wire == joiner);
    CHECK(!Outbound(l, {A("192.168.1.31"), 3450}, wire));
    CHECK(!Outbound(l, {A("127.0.0.1"), 3450}, wire));
}

static void HostWithPeer() {
    const Config c = Parsed("host:127.0.0.2");
    Lock l = InitialLock(c);
    CHECK(!l.locked && BindFor(c) == Bind::Instance);
    CHECK(BindFor(Parsed("host:192.168.1.30")) == Bind::Route);
    // A request from any other address is dropped and does not lock.
    CHECK(Inbound(c, l, {A("127.0.0.3"), 3450}, connect_request, 13) == In::Drop);
    CHECK(Inbound(c, l, {A("127.0.0.2"), 3450}, keep_alive, 2) == In::Drop);
    // The peer's first request locks its port too (a NAT may have changed it).
    CHECK(Inbound(c, l, {A("127.0.0.2"), 61000}, connect_request, 13) == In::AcceptAndLock);
    l.locked = true;
    l.peer = {A("127.0.0.2"), 61000};
    CHECK(Inbound(c, l, {A("127.0.0.2"), 3450}, keep_alive, 2) == In::Drop);
    CHECK(Inbound(c, l, {A("127.0.0.2"), 61000}, keep_alive, 2) == In::Accept);
    Endpoint wire;
    // The game was told the peer is on 3450; the reply goes to the locked port.
    CHECK(Outbound(l, {A("127.0.0.2"), 3450}, wire) && wire == (Endpoint{A("127.0.0.2"), 61000}));
    // A host given the peer's port as well accepts only that port.
    const Config d = Parsed("host:127.0.0.2:3450");
    const Lock m = InitialLock(d);
    CHECK(Inbound(d, m, {A("127.0.0.2"), 61000}, connect_request, 13) == In::Drop);
    CHECK(Inbound(d, m, {A("127.0.0.2"), 3450}, connect_request, 13) == In::AcceptAndLock);
}

static void Markers() {
    CHECK(IsConnectRequest(connect_request, 13));
    CHECK(!IsConnectRequest(accept_reply, 8));
    CHECK(!IsConnectRequest(keep_alive, 2));
    CHECK(!IsConnectRequest(nullptr, 13));
    uint8_t big[40] = {0x01, 0x00, 0x01};
    CHECK(!IsConnectRequest(big, sizeof(big)));
    CHECK(IsConnectAccept(accept_reply, 8));
    CHECK(!IsConnectAccept(connect_request, 13));
    CHECK(!IsConnectAccept(data_packet, 29));
    CHECK(EndpointText({A("127.0.0.2"), 3450}) == "127.0.0.2:3450");
}

static Show23Pvp::Fixture PvpFixture(const char* id, const char* role, const char* peer,
                                     long long port = 3450, double expires_in = 300) {
    Show23Pvp::Fixture f;
    std::string why;
    const bool ok = Show23Pvp::CheckFixture(id, role, peer, port, expires_in, f, why);
    if (!ok) {
        std::fprintf(stderr, "unexpected refusal of fixture %s: %s\n", id, why.c_str());
    }
    assert(ok);
    return f;
}

static bool PvpRefused(const char* id, const char* role, const char* peer, long long port,
                       double expires_in) {
    Show23Pvp::Fixture f;
    std::string why;
    return !Show23Pvp::CheckFixture(id, role, peer, port, expires_in, f, why) && !why.empty();
}

static void PvpFixtures() {
    using namespace Show23Pvp;
    const char* id = "0123456789abcdef0123456789abcdef";
    const Fixture host = PvpFixture(id, "host", "127.0.0.2");
    CHECK(host.role == Role::Host && host.peer_addr == A("127.0.0.2") && host.port == 3450);
    const Fixture join = PvpFixture(id, "join", "127.0.0.1", 3451, 1);
    CHECK(join.role == Role::Join && join.port == 3451 && join.expires_in == 1);
    // Only hex ids up to 64 digits, known roles, a loopback unicast peer (TEST-ONLY address in
    // this stage), a port of 1024..65535 and a lifetime above 0 and up to 900 s.
    CHECK(PvpRefused("", "host", "127.0.0.2", 3450, 300));
    CHECK(PvpRefused("xyz", "host", "127.0.0.2", 3450, 300));
    CHECK(PvpRefused(std::string(65, 'a').c_str(), "host", "127.0.0.2", 3450, 300));
    CHECK(!PvpRefused(std::string(64, 'a').c_str(), "host", "127.0.0.2", 3450, 300));
    CHECK(PvpRefused(id, "Host", "127.0.0.2", 3450, 300));
    CHECK(PvpRefused(id, "spectator", "127.0.0.2", 3450, 300));
    CHECK(PvpRefused(id, "host", "192.168.1.250", 3450, 300));
    CHECK(PvpRefused(id, "host", "0.0.0.0", 3450, 300));
    CHECK(PvpRefused(id, "host", "localhost", 3450, 300));
    CHECK(PvpRefused(id, "host", "127.0.0.02", 3450, 300));
    CHECK(PvpRefused(id, "host", "127.0.0.2", 80, 300));
    CHECK(PvpRefused(id, "host", "127.0.0.2", 65536, 300));
    CHECK(PvpRefused(id, "host", "127.0.0.2", 3450, 0));
    CHECK(PvpRefused(id, "host", "127.0.0.2", 3450, 901));
    // The direct-mode rule for the fixture: host:<peer> (port learned), join:<peer>:<port>.
    const Show23Versus::Config hc = VersusConfig(host);
    CHECK(hc.role == Role::Host && hc.peer_given && hc.peer_addr == A("127.0.0.2") &&
          hc.peer_port == 0 && hc.local_port == Show23Versus::GamePort);
    CHECK(Show23Versus::BindFor(hc) == Show23Versus::Bind::Instance); // never the wildcard
    const Show23Versus::Config jc = VersusConfig(join);
    CHECK(jc.role == Role::Join && jc.peer_addr == A("127.0.0.1") && jc.peer_port == 3451);
    CHECK(Show23Versus::InitialLock(jc).locked);
    CHECK(DirectMode(Role::Host) == 1 && DirectMode(Role::Join) == 2);
}

static void PvpLifecycle() {
    using namespace Show23Pvp;
    const Fixture f = PvpFixture("aa11", "join", "127.0.0.1", 3450, 300);
    const Fixture other = PvpFixture("bb22", "host", "127.0.0.2", 3450, 300);
    const Fixture none;
    State s;
    // Nothing armed: every hook passes through; slot 19 (the attract demo, an offline game) too.
    CHECK(!ModuleDone(s) && OnJoinMatchBegin(s) == JoinAction::Pass &&
          OnSlot19(s) == Slot19Action::Pass);
    CHECK(OnPoll(s, false, none, 0) == PollAction::None && s.phase == Phase::Idle);
    // A fixture arrives: armed, but slot 19 still passes through until a JoinMatch begins
    // (the idle attract demo runs slot 19 without one and must not consume it).
    CHECK(OnPoll(s, true, f, 10) == PollAction::Armed && s.phase == Phase::Armed);
    CHECK(OnPoll(s, true, f, 11) == PollAction::None && s.phase == Phase::Armed);
    CHECK((OnSlot19(s) == Slot19Action::Pass) && s.phase == Phase::Armed);
    CHECK(!ModuleDone(s));
    // JoinMatch begins: bypassed; the network modules report done; a second JoinMatch is not.
    CHECK(OnJoinMatchBegin(s) == JoinAction::Bypass && s.phase == Phase::Bypassed);
    CHECK(ModuleDone(s));
    CHECK((OnJoinMatchBegin(s) == JoinAction::Pass));
    CHECK(OnPoll(s, true, f, 50) == PollAction::None && s.phase == Phase::Bypassed);
    // Slot 19 for the match: applied once; later slot 19 calls pass through.
    CHECK(OnSlot19(s) == Slot19Action::Direct && s.direct && s.phase == Phase::Applied);
    CHECK((OnSlot19(s) == Slot19Action::Pass) && !ModuleDone(s));
    // While the game runs, the server's view does not matter (even if it withdrew).
    CHECK(OnPoll(s, false, none, 60) == PollAction::None && s.phase == Phase::Applied);
    // The end: nothing while the end reason is 0; off EndGrace seconds after it turned non-zero.
    CHECK(!OnEndCheck(s, 0, 100));
    CHECK(!OnEndCheck(s, 2, 100));
    CHECK(!OnEndCheck(s, 2, 100 + EndGrace - 1));
    CHECK(OnEndCheck(s, 2, 100 + EndGrace) && s.phase == Phase::Idle);
    CHECK(!OnEndCheck(s, 2, 200));
    // The same match is never armed twice; a new one is.
    CHECK(OnPoll(s, true, f, 210) == PollAction::None && s.phase == Phase::Idle);
    CHECK(OnPoll(s, true, other, 211) == PollAction::Armed && s.fixture.match_id == "bb22");
    // Withdrawn by the server (cancel, a new search) or replaced: back to idle, never re-armed.
    CHECK(OnPoll(s, false, none, 212) == PollAction::Withdrawn && s.phase == Phase::Idle);
    CHECK(OnPoll(s, true, other, 213) == PollAction::None);
    State t;
    CHECK(OnPoll(t, true, f, 0) == PollAction::Armed);
    CHECK(OnJoinMatchBegin(t) == JoinAction::Bypass);
    CHECK(OnPoll(t, true, other, 1) == PollAction::Withdrawn && !ModuleDone(t));
    // Expiry: an armed or bypassed fixture that never reaches slot 19 runs out.
    State u;
    CHECK(OnPoll(u, true, f, 0) == PollAction::Armed);
    CHECK(OnPoll(u, true, f, 299) == PollAction::None);
    CHECK(OnPoll(u, true, f, 300) == PollAction::Expired && u.phase == Phase::Idle);
    CHECK((OnSlot19(u) == Slot19Action::Pass));
}

// C2: a stock fixture keeps the game's own match modules; only the GameSession leg and slot 19
// change.
static void PvpStock() {
    using namespace Show23Pvp;
    Fixture f;
    std::string why;
    CHECK(CheckFixture("cc33", "host", "127.0.0.2", 3450, 300, f, why, "stock") &&
          f.control == Control::Stock);
    Fixture g;
    CHECK(CheckFixture("cc33", "host", "127.0.0.2", 3450, 300, g, why) &&
          g.control == Control::Bypass); // no control field: bypass, as in S3
    CHECK(!CheckFixture("cc33", "host", "127.0.0.2", 3450, 300, g, why, "relay") && !why.empty());
    CHECK(!CheckFixture("cc33", "host", "127.0.0.2", 3450, 300, g, why, "Stock"));
    State s;
    // No GameSession leg without an armed stock fixture whose JoinMatch began.
    CHECK(!OnGameSession(s));
    CHECK(OnPoll(s, true, f, 0) == PollAction::Armed && s.phase == Phase::Armed);
    CHECK(!OnGameSession(s) && s.phase == Phase::Armed);
    CHECK(OnSlot19(s) == Slot19Action::Pass); // attract demo before the match
    // JoinMatch begins: the game's own code runs; the modules are never reported done.
    CHECK(OnJoinMatchBegin(s) == JoinAction::Stock && s.phase == Phase::Stock);
    CHECK(!ModuleDone(s));
    CHECK(OnJoinMatchBegin(s) == JoinAction::Pass);
    CHECK(OnSlot19(s) == Slot19Action::Pass && s.phase == Phase::Stock); // no leg yet
    CHECK(OnPoll(s, true, f, 10) == PollAction::None && s.phase == Phase::Stock);
    // The server's olGameSession: the leg is made once.
    CHECK(OnGameSession(s) && s.phase == Phase::Leg);
    CHECK(!OnGameSession(s) && !ModuleDone(s));
    // While the leg is up the server's view does not matter (the match is on), nor does time.
    CHECK(OnPoll(s, false, Fixture{}, 20) == PollAction::None && s.phase == Phase::Leg);
    CHECK(OnPoll(s, true, f, 10000) == PollAction::None && s.phase == Phase::Leg);
    // Slot 19: the game's own online ball game; nothing written.
    CHECK(OnSlot19(s) == Slot19Action::Stock && !s.direct && s.phase == Phase::Applied);
    CHECK(OnSlot19(s) == Slot19Action::Pass);
    // FINISHED: the leg stays up through the FINAL screens; only the stream-gone rule ends it.
    CHECK(!OnEndCheck(s, 1, 50));
    CHECK(!OnEndCheck(s, 1, 50 + EndGrace) && !OnEndCheck(s, 1, 500) && s.phase == Phase::Applied);
    CHECK(!OnLegCheck(s, true, 600));
    CHECK(!OnLegCheck(s, false, 601));
    CHECK(OnLegCheck(s, false, 601 + LegGoneGrace) && s.phase == Phase::Idle);
    // A stock fixture whose JoinMatch began but whose olGameSession never came runs out.
    State t;
    CHECK(OnPoll(t, true, f, 0) == PollAction::Armed);
    CHECK(OnJoinMatchBegin(t) == JoinAction::Stock);
    CHECK(OnPoll(t, true, f, 300) == PollAction::Expired && t.phase == Phase::Idle);
    CHECK(!OnGameSession(t));
    // Withdrawn before the leg.
    State u;
    CHECK(OnPoll(u, true, f, 0) == PollAction::Armed);
    CHECK(OnJoinMatchBegin(u) == JoinAction::Stock);
    CHECK(OnPoll(u, false, Fixture{}, 1) == PollAction::Withdrawn && !OnGameSession(u));
    CHECK(std::string{ControlText(Control::Stock)} == "stock");
    // The end of a stock match: once neither the game-control stream nor the connection exists
    // for LegGoneGrace seconds (a quit, a disconnect, an error dialog), it is over; a gap shorter
    // than that is not. Never for a bypassed (direct) match, never while idle.
    State v;
    CHECK(OnPoll(v, true, f, 0) == PollAction::Armed);
    CHECK(!OnLegCheck(v, false, 1)); // Armed: not a stock match yet
    CHECK(OnJoinMatchBegin(v) == JoinAction::Stock && OnGameSession(v));
    CHECK(!OnLegCheck(v, true, 2));
    CHECK(!OnLegCheck(v, false, 3));
    CHECK(!OnLegCheck(v, true, 4));               // back up: the gap is forgotten
    CHECK(!OnLegCheck(v, false, 5));
    CHECK(!OnLegCheck(v, false, 5 + LegGoneGrace - 1));
    CHECK(OnLegCheck(v, false, 5 + LegGoneGrace) && v.phase == Phase::Idle);
    CHECK(!OnLegCheck(v, false, 100));
    CHECK(OnPoll(v, true, f, 101) == PollAction::None); // the same match is never armed again
    // In the ball game too (stock Applied), and a new fixture then arms.
    Fixture n;
    CHECK(CheckFixture("dd44", "join", "127.0.0.1", 3450, 300, n, why, "stock"));
    CHECK(OnPoll(v, true, n, 102) == PollAction::Armed);
    CHECK(OnJoinMatchBegin(v) == JoinAction::Stock && OnGameSession(v));
    CHECK(OnSlot19(v) == Slot19Action::Stock);
    CHECK(!OnLegCheck(v, false, 110));
    CHECK(OnLegCheck(v, false, 110 + LegGoneGrace) && v.phase == Phase::Idle);
    // A bypassed match never ends this way (its end is the end reason).
    State w;
    const Fixture by = PvpFixture("ee55", "host", "127.0.0.2");
    CHECK(OnPoll(w, true, by, 0) == PollAction::Armed);
    CHECK(OnJoinMatchBegin(w) == JoinAction::Bypass);
    CHECK(OnSlot19(w) == Slot19Action::Direct);
    CHECK(!OnLegCheck(w, false, 1) && !OnLegCheck(w, false, 100) && w.phase == Phase::Applied);
}

// S5: the relay tunnel's wire format against vectors from tools/pvp-service/pvp_service/protocol.py
// (python, the same inputs), and the head-to-head socket rule through the relay.
static Show23Relay::Bytes Hex(const char* text) {
    Show23Relay::Bytes out;
    for (size_t i = 0; text[i] && text[i + 1]; i += 2) {
        const auto nib = [](char c) { return c <= '9' ? c - '0' : c - 'a' + 10; };
        out.push_back(static_cast<uint8_t>(nib(text[i]) << 4 | nib(text[i + 1])));
    }
    return out;
}

static void RelayWire() {
    using namespace Show23Relay;
    // RFC 4231 test case 2
    const std::string jefe = "Jefe", what = "what do ya want for nothing?";
    const auto mac = Hmac(reinterpret_cast<const uint8_t*>(jefe.data()), jefe.size(),
                          {{reinterpret_cast<const uint8_t*>(what.data()), what.size()}});
    CHECK(Bytes(mac.begin(), mac.end()) ==
          Hex("5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"));
    // credential: version 3, role 2 (join), game 00..0f, key 100..129
    Credential c;
    std::string why;
    CHECK(ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB", c, why));
    CHECK(c.role == 2 && c.game[15] == 15 && c.key[0] == 100 && c.key[29] == 129);
    CHECK(!ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4C", c, why));
    CHECK(!ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1+f4CB", c, why));
    Credential v2;
    CHECK(!ParseCredential("AgIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB", v2, why));
    // HELLO for attempt c8..cf
    std::array<uint8_t, NonceBytes> attempt{};
    for (size_t i = 0; i < attempt.size(); ++i) attempt[i] = static_cast<uint8_t>(200 + i);
    Client client;
    client.credential = c;
    const Bytes hello = Hello(c, attempt, client.offer);
    CHECK(hello == Hex("0003000102030405060708090a0b0c0d0e0f02c8c9cacbcccdcecf7cf589d213fa4646dcf196b5e318f916"));
    CHECK(hello.size() == HelloSize);
    // the relay's CHALLENGE (cookie 32..49 hex): only while handshaking, only with the right tag
    Bytes challenge = Hex("140332333435363738393a3b3c3d3e3f404142434445464748494e052e0ea46d1eecb1e35833b41a717e");
    size_t at = 0, size = 0;
    CHECK(client.Handle(challenge.data(), challenge.size(), at, size) == Received::Ignored);
    CHECK(!client.cookie.has_value()); // not handshaking yet
    client.handshaking = true;
    Bytes forged = challenge;
    forged.back() ^= 1;
    client.Handle(forged.data(), forged.size(), at, size);
    CHECK(!client.cookie.has_value());
    client.Handle(challenge.data(), challenge.size(), at, size);
    CHECK(client.cookie.has_value() && (*client.cookie)[0] == 0x32);
    // PROVE with nonce 50..57 hex, and the session keys it opens
    std::array<uint8_t, NonceBytes> nonce{};
    for (size_t i = 0; i < nonce.size(); ++i) nonce[i] = static_cast<uint8_t>(80 + i);
    Session pending;
    const Bytes prove = Prove(c, *client.cookie, nonce, pending);
    CHECK(prove == Hex("0403000102030405060708090a0b0c0d0e0f0232333435363738393a3b3c3d3e3f404142434445464748495051525354555657cd3d8bc737db73d5edc88a0f89cd2f8d"));
    CHECK(prove.size() == ProveSize);
    client.pending = pending;
    // the relay's first session datagram (READY, seq 1) confirms the PROVE
    const Bytes ready = Hex("11000000015373320c834f6bac");
    CHECK(client.Handle(ready.data(), ready.size(), at, size) == Received::Ready);
    CHECK(client.session.has_value() && !client.pending.has_value() && client.registered &&
          client.peer_present && !client.handshaking);
    CHECK(client.Handle(ready.data(), ready.size(), at, size) == Received::Ignored); // replay
    // DATA out, seq 1
    const std::string game = "hello game";
    const Bytes out = client.session->Seal(MsgData, reinterpret_cast<const uint8_t*>(game.data()),
                                           game.size());
    CHECK(out == Hex("010000000168656c6c6f2067616d65b70414c5e92a76b1"));
    // DATA in, seq 2: the payload is handed out; a changed byte or a replay is not
    Bytes in = Hex("010000000266726f6d2070656572c86ab0f4c5b53959");
    Bytes bad = in;
    bad[6] ^= 1;
    CHECK(client.Handle(bad.data(), bad.size(), at, size) == Received::Ignored);
    CHECK(client.Handle(in.data(), in.size(), at, size) == Received::Data);
    CHECK(std::string(reinterpret_cast<const char*>(in.data() + at), size) == "from peer");
    CHECK(client.Handle(in.data(), in.size(), at, size) == Received::Ignored);
    // a CHALLENGE now changes nothing
    client.Handle(challenge.data(), challenge.size(), at, size);
    CHECK(!client.cookie.has_value());
    // the session's replay window keeps 64 behind the newest
    Session w;
    w.recv_key = client.session->recv_key;
    CHECK(w.Accept(in.data(), in.size()) && !w.Accept(in.data(), in.size()));
}

static void RelayRule() {
    using namespace Show23Pvp;
    using Show23Versus::Endpoint;
    Fixture f;
    std::string why;
    const char* host_cred = "AwEAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB";
    CHECK(CheckRelayFixture("aa11", "host", "127.0.0.1", 34500, host_cred, 300, f, why, "stock"));
    CHECK(f.relay && f.relay_addr == A("127.0.0.1") && f.relay_port == 34500 && f.peer_addr == 0 &&
          f.control == Control::Stock);
    CHECK(!CheckRelayFixture("aa11", "join", "127.0.0.1", 34500, host_cred, 300, f, why) &&
          why.find("other role") != std::string::npos);
    // S6: a relay on the LAN (or a public address) is accepted; it needs the tunnel's own leg
    CHECK(CheckRelayFixture("aa11", "host", "192.168.1.236", 34500, host_cred, 300, f, why) &&
          f.relay_addr == A("192.168.1.236") && RelayNeedsOwnLeg(f.relay_addr));
    CHECK(CheckRelayFixture("aa11", "host", "108.198.194.70", 34500, host_cred, 300, f, why) &&
          RelayNeedsOwnLeg(f.relay_addr));
    CHECK(CheckRelayFixture("aa11", "host", "127.0.0.1", 34500, host_cred, 300, f, why) &&
          !RelayNeedsOwnLeg(f.relay_addr));
    CHECK(!CheckRelayFixture("aa11", "host", "127.77.77.77", 34500, host_cred, 300, f, why) &&
          why.find("virtual peer") != std::string::npos);
    for (const char* bad : {"0.0.0.0", "0.1.2.3", "224.0.0.1", "239.1.1.1", "255.255.255.255",
                            "240.0.0.1", "relay.example.org", "192.168.1", "192.168.01.236",
                            "192.168.1.236 ", ""}) {
        CHECK(!CheckRelayFixture("aa11", "host", bad, 34500, host_cred, 300, f, why));
    }
    CHECK(!CheckRelayFixture("aa11", "host", "127.0.0.1", 0, host_cred, 300, f, why));
    CHECK(!CheckRelayFixture("aa11", "host", "127.0.0.1", 34500, "short", 300, f, why));
    CHECK(CheckRelayFixture("aa11", "host", "127.0.0.1", 34500, host_cred, 300, f, why));
    // the socket rule: locked to the own tunnel in both roles, the peer shown as VirtualPeer
    for (const char* role : {"host", "join"}) {
        Fixture g;
        const char* cred = std::string{role} == "host"
                               ? host_cred
                               : "AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB";
        CHECK(CheckRelayFixture("bb22", role, "127.0.0.1", 34500, cred, 300, g, why));
        const auto c = RelayVersusConfig(g, A("127.0.0.2"), 50123);
        CHECK(Show23Versus::BindFor(c) == Show23Versus::Bind::Instance);
        const auto lock = Show23Versus::InitialLock(c);
        CHECK(lock.locked && lock.peer == (Endpoint{A("127.0.0.2"), 50123}) &&
              lock.shown_addr == Show23Versus::VirtualPeer);
        Endpoint wire;
        CHECK(Show23Versus::Outbound(lock, {Show23Versus::VirtualPeer, 3450}, wire) &&
              wire == (Endpoint{A("127.0.0.2"), 50123}));
        CHECK(!Show23Versus::Outbound(lock, {A("127.0.0.1"), 3450}, wire)); // never the other copy
        const uint8_t any[3] = {9, 9, 9};
        CHECK(Show23Versus::Inbound(c, lock, {A("127.0.0.2"), 50123}, any, 3) == Show23Versus::In::Accept);
        CHECK(Show23Versus::Inbound(c, lock, {A("127.0.0.1"), 3450}, any, 3) == Show23Versus::In::Drop);
        CHECK(Show23Versus::GuestView(lock, {A("127.0.0.2"), 50123}) ==
              (Endpoint{Show23Versus::VirtualPeer, 3450}));
    }
}

int main() {
    Addresses();
    Specs();
    Joiner();
    JoinerOtherPort();
    HostWithoutPeer();
    HostWithPeer();
    Markers();
    PvpFixtures();
    PvpLifecycle();
    PvpStock();
    RelayWire();
    RelayRule();
    std::printf("show23-versus-test: %d checks passed (protocol %d)\n", checks, Protocol);
    return 0;
}
