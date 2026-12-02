# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this script.
"""A guided tour: two pretend players meet and exchange datagrams.

Run it with ``python demo.py``.  It starts the service on loopback with two
free ports, plays both launchers and both tunnels, prints every step and
stops.  Nothing leaves the machine.
"""

from __future__ import annotations

from pvp_service.api_client import ApiClient
from pvp_service.background import BackgroundService
from pvp_service.config import Config
from pvp_service.relay_client import RelayClient, RelayClosed

LOOPBACK = "127.0.0.1"

# What both PCs must have in common.  All four values are made up.
IDENTITY = {
    "title": "CUSA00000",
    "version": "1.23",
    "build": "runtime-2026.11",
    "data_hash": "0123456789abcdef0123456789abcdef",
}


def step(text: str) -> None:
    print(f"\n== {text}")


def show(who: str, text: str) -> None:
    print(f"   {who:<8} {text}")


def main() -> None:
    config = Config(bind_address=LOOPBACK, http_port=0, relay_port=0)
    with BackgroundService(config) as running:
        api = ApiClient(LOOPBACK, running.http_port)
        step("The service is up")
        show("service",
             f"pairing API on TCP {running.http_port}, relay on UDP {running.relay_port}")

        step("The host's launcher creates a friend game")
        status, created = api.create_game(
            IDENTITY, "friend",
            settings={"home": "T01", "away": "T02", "stadium": 7, "innings": 9},
            name="Host",
        )
        show("host", f"HTTP {status}: game {created['game_id'][:8]}..., code {created['code']}")
        show("host", f"relay port {created['relay']['port']}, expires in {created['expires_in']} s")

        step("A player on a different build tries the code and is refused")
        status, refused = api.join_game({**IDENTITY, "build": "runtime-2026.10"},
                                        code=created["code"], name="Old build")
        show("stranger", f"HTTP {status}: {refused['error']['code']} "
                         f"(field: {refused['error']['field']})")

        step("The guest's launcher joins with the code")
        status, joined = api.join_game(IDENTITY, code=created["code"], name="Guest")
        show("guest", f"HTTP {status}: joined game {joined['game_id'][:8]}... "
                      f"hosted by {joined['host_name']!r}")
        show("guest", f"relay protocol {joined['relay']['protocol']}, "
                      f"{joined['rendezvous_timeout']:g} s for both tunnels to register")
        show("guest", f"settings to use: {joined['settings']}")

        step("Each runtime's tunnel registers with the relay")
        with RelayClient(LOOPBACK, created["relay"]["port"]) as host, \
                RelayClient(LOOPBACK, joined["relay"]["port"]) as guest:
            # The tunnel gets the relay credential, never the API token.  The
            # handshake proves it holds the key inside without sending it.
            answer = host.hello(created["relay_credential"])
            show("host", f"handshake answered with status 0x{answer:02x} (waiting for the peer)")
            answer = guest.hello(joined["relay_credential"])
            show("guest", f"handshake answered with status 0x{answer:02x} (peer present)")
            host.wait_for_peer(timeout=5)
            show("host", f"peer present: {host.peer_present}")

            step("Game datagrams pass through the relay in both directions")
            for number in range(1, 4):
                pitch = f"pitch {number}".encode()
                host.send(pitch)
                show("host", f"sent     {pitch!r}")
                show("guest", f"received {guest.receive(timeout=2)!r}")
                swing = f"swing {number}".encode()
                guest.send(swing)
                show("guest", f"sent     {swing!r}")
                show("host", f"received {host.receive(timeout=2)!r}")

            step("The launchers see the match through their heartbeat")
            _, view = api.heartbeat(created["game_id"], created["host_token"])
            show("host", f"state {view['state']}, opponent {view['peer_name']!r}, "
                         f"opponent's tunnel registered: {view['peer_relay_registered']}")

            step("Both sides report the final score")
            _, first = api.report_result(created["game_id"], created["host_token"],
                                         home_score=5, away_score=3, innings=9,
                                         reason="completed")
            show("host", f"reports: {first['result']['reports']}, "
                         f"agreed: {first['result']['agreed']}")
            _, second = api.report_result(created["game_id"], joined["join_token"],
                                          home_score=5, away_score=3, innings=9,
                                          reason="completed")
            show("guest", f"reports: {second['result']['reports']}, "
                          f"agreed: {second['result']['agreed']}")

            step("The host ends the game; the relay tells the guest's tunnel")
            status, _ = api.delete_game(created["game_id"], created["host_token"])
            show("host", f"DELETE answered HTTP {status}")
            try:
                guest.receive(timeout=2)
            except RelayClosed:
                show("guest", "relay says: the game is closed")

        step("Afterwards")
        _, health = api.health()
        show("service", f"health: {health}")
    print("\nDone.")


if __name__ == "__main__":
    main()
