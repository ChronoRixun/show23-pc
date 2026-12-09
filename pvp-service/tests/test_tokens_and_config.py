# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Unit tests for tokens, configuration, rate limiting and validation."""

from __future__ import annotations

import base64
import os
import stat
import unittest
from unittest import mock

from support import temp_path

from pvp_service import config as config_module
from pvp_service import protocol, relay_client
from pvp_service.config import Config, ConfigError, load_invite_codes, load_secret
from pvp_service.errors import ApiError
from pvp_service.ratelimit import CapNotice, KeyedRateLimiter, TokenBucket, address_key
from pvp_service.registry import Registry
from pvp_service.tokens import ROLE_HOST, ROLE_JOIN, TokenSigner
from pvp_service.validation import (
    CODE_ALPHABET,
    Identity,
    parse_code,
    parse_name,
    parse_settings,
)

GAME_A = "00112233445566778899aabbccddeeff"
GAME_B = "ffeeddccbbaa99887766554433221100"


class TokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.signer = TokenSigner(b"k" * 32)

    def test_round_trip_keeps_game_and_role(self) -> None:
        for role in (ROLE_HOST, ROLE_JOIN):
            token = self.signer.issue(GAME_A, role)
            self.assertEqual(self.signer.verify(token), (GAME_A, role))
            self.assertEqual(self.signer.verify(token.encode()), (GAME_A, role))

    def test_tokens_differ_by_game_and_role(self) -> None:
        tokens = {
            self.signer.issue(game, role)
            for game in (GAME_A, GAME_B)
            for role in (ROLE_HOST, ROLE_JOIN)
        }
        self.assertEqual(len(tokens), 4)

    def test_any_altered_character_is_refused(self) -> None:
        token = self.signer.issue(GAME_A, ROLE_HOST)
        for index in range(len(token)):
            replacement = "A" if token[index] != "A" else "B"
            altered = token[:index] + replacement + token[index + 1:]
            self.assertIsNone(self.signer.verify(altered), index)

    def test_token_from_another_secret_is_refused(self) -> None:
        foreign = TokenSigner(b"x" * 32).issue(GAME_A, ROLE_HOST)
        self.assertIsNone(self.signer.verify(foreign))

    def test_garbage_is_refused(self) -> None:
        for junk in ("", "x", "!" * 48, "A" * 47, "A" * 49, "\xe9" * 48, b"\x00" * 48):
            self.assertIsNone(self.signer.verify(junk), junk)

    def test_token_does_not_contain_the_secret(self) -> None:
        self.assertNotIn("k" * 8, self.signer.issue(GAME_A, ROLE_HOST))

    def test_only_the_canonical_spelling_is_accepted(self) -> None:
        # Find tokens that use the two URL-safe symbols.
        tokens = [
            self.signer.issue(f"{n:032x}", role)
            for n in range(200) for role in (ROLE_HOST, ROLE_JOIN)
        ]
        tested = 0
        for token in tokens:
            for safe, standard in (("-", "+"), ("_", "/")):
                if safe in token:
                    self.assertIsNotNone(self.signer.verify(token))
                    self.assertIsNone(self.signer.verify(token.replace(safe, standard)))
                    tested += 1
        self.assertGreater(tested, 10)

    def test_every_single_character_change_is_refused(self) -> None:
        token = self.signer.issue(GAME_A, ROLE_HOST)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_+/="
        for index in range(len(token)):
            for replacement in alphabet:
                if replacement != token[index]:
                    altered = token[:index] + replacement + token[index + 1:]
                    self.assertIsNone(self.signer.verify(altered), (index, replacement))

    def test_relay_credentials_are_separate_from_tokens(self) -> None:
        credential = self.signer.relay_credential(GAME_A, ROLE_HOST)
        self.assertEqual(len(credential), 64)
        raw = base64.urlsafe_b64decode(credential)
        self.assertEqual((raw[0], raw[1], raw[2:18].hex()), (protocol.PROTOCOL_VERSION, 1, GAME_A))
        self.assertEqual(raw[18:], self.signer.relay_key(GAME_A, ROLE_HOST))
        self.assertIsNone(self.signer.verify(credential))
        keys = {
            self.signer.relay_key(game, role)
            for game in (GAME_A, GAME_B) for role in (ROLE_HOST, ROLE_JOIN)
        }
        self.assertEqual(len(keys), 4)
        token_raw = base64.urlsafe_b64decode(self.signer.issue(GAME_A, ROLE_HOST))
        self.assertNotIn(raw[18:26], token_raw)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_loopback_and_documented_ports(self) -> None:
        config = Config.from_env({})
        self.assertEqual(config.bind_address, "127.0.0.1")
        self.assertEqual((config.http_port, config.relay_port), (10030, 34500))
        self.assertFalse(config.tls_enabled)

    def test_environment_overrides(self) -> None:
        config = Config.from_env({
            "PVP_BIND_ADDRESS": "0.0.0.0",
            "PVP_HTTP_PORT": "8080",
            "PVP_IDLE_TIMEOUT": "12.5",
            "PVP_LOG_LEVEL": "debug",
        })
        self.assertEqual(config.bind_address, "0.0.0.0")
        self.assertEqual(config.http_port, 8080)
        self.assertEqual(config.idle_timeout, 12.5)

    def test_bad_values_name_the_variable(self) -> None:
        with self.assertRaisesRegex(ConfigError, "PVP_HTTP_PORT"):
            Config.from_env({"PVP_HTTP_PORT": "eighty"})
        with self.assertRaisesRegex(ConfigError, "relay_port"):
            Config.from_env({"PVP_RELAY_PORT": "70000"})
        with self.assertRaisesRegex(ConfigError, "tls_cert and tls_key"):
            Config.from_env({"PVP_TLS_CERT": "cert.pem"})

    def test_new_settings_have_variables_and_defaults(self) -> None:
        config = Config.from_env({
            "PVP_RENDEZVOUS_TIMEOUT": "30",
            "PVP_MAX_MATCHES_PER_ADDRESS": "2",
            "PVP_MAX_CONNECTIONS": "50",
            "PVP_MAX_CONNECTIONS_PER_ADDRESS": "5",
            "PVP_ALLOWED_ORIGINS": " https://a.example ,https://b.example,",
        })
        self.assertEqual(
            (config.rendezvous_timeout, config.max_matches_per_address,
             config.max_connections, config.max_connections_per_address),
            (30, 2, 50, 5),
        )
        self.assertEqual(config.origins, {"https://a.example", "https://b.example"})
        defaults = Config()
        self.assertEqual(
            (defaults.rendezvous_timeout, defaults.max_matches_per_address,
             defaults.max_connections, defaults.max_connections_per_address,
             defaults.origins),
            (180, 4, 256, 16, frozenset()),
        )

    def test_advertised_intervals_fit_inside_the_idle_timeout(self) -> None:
        for idle in (1, 1.5, 1.99, 2):
            with self.assertRaisesRegex(ConfigError, "idle_timeout"):
                Config(idle_timeout=idle)
        for idle in (2.01, 3, 60, 3600):
            config = Config(idle_timeout=idle)
            self.assertLess(2 * config.heartbeat_interval, idle)
            self.assertLess(2 * config.keepalive_interval, idle)

    def test_byte_allowance_must_admit_the_largest_datagram(self) -> None:
        largest = protocol.SESSION_OVERHEAD + protocol.MAX_PAYLOAD
        with self.assertRaisesRegex(ConfigError, "relay_bytes_per_sec"):
            Config(relay_bytes_per_sec=largest - 1)
        Config(relay_bytes_per_sec=largest)
        # A small payload limit still needs room for the handshake.
        with self.assertRaisesRegex(ConfigError, "relay_bytes_per_sec"):
            Config(max_payload=10, relay_bytes_per_sec=protocol.PROVE_SIZE - 1)
        Config(max_payload=10, relay_bytes_per_sec=protocol.PROVE_SIZE)

    def test_secret_is_generated_when_no_file_is_given(self) -> None:
        # v7 review F6: a deployment without PVP_SECRET_FILE is warned in the log.
        with self.assertLogs("pvp_service.config", "WARNING") as logs:
            first, second = load_secret(""), load_secret("")
        self.assertGreaterEqual(len(first), 32)
        self.assertNotEqual(first, second)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("PVP_SECRET_FILE is not set", logs.output[0])
        self.assertIn("change at every restart", logs.output[0])
        self.assertNotIn(first.hex(), "".join(logs.output))

    def test_secret_file_is_read_and_must_be_long_enough(self) -> None:
        path = temp_path(self.addCleanup, ".key")
        path.write_bytes(b"s" * 40 + b"\n")
        self.assertEqual(load_secret(str(path)), b"s" * 40)
        path.write_bytes(b"tiny\n")
        with self.assertRaises(ConfigError):
            load_secret(str(path))
        path.unlink()
        with self.assertRaises(ConfigError):
            load_secret(str(path))
        path.write_bytes(b"s" * (config_module.MAX_SECRET_FILE_BYTES + 1))
        with self.assertRaisesRegex(ConfigError, "at most"):
            load_secret(str(path))
        with self.assertRaises(ConfigError):            # a folder is not a secret file
            load_secret(str(path.parent))

    def test_secret_file_must_be_owner_only_on_posix(self) -> None:
        """v7 review F6: on POSIX a secret file open to its group or others stops the start;
        on Windows the mode bits say nothing about readers (the ACL does), so it is not checked."""
        path = temp_path(self.addCleanup, ".key")
        path.write_bytes(b"s" * 40)
        real_fstat = os.fstat

        def with_mode(mode):
            def fstat(descriptor):
                fields = list(real_fstat(descriptor))
                fields[0] = stat.S_IFREG | mode
                return os.stat_result(fields)
            return fstat
        with mock.patch.object(config_module.os, "name", "posix"):
            for mode in (0o644, 0o640, 0o604, 0o660, 0o606, 0o610):
                with self.subTest(mode=oct(mode)), mock.patch.object(config_module.os, "fstat", with_mode(mode)):
                    with self.assertRaisesRegex(ConfigError, "chmod 600") as caught:
                        load_secret(str(path))
                    self.assertIn(f"{mode:04o}", str(caught.exception))
            for mode in (0o600, 0o400):
                with self.subTest(mode=oct(mode)), mock.patch.object(config_module.os, "fstat", with_mode(mode)):
                    self.assertEqual(load_secret(str(path)), b"s" * 40)
        with (mock.patch.object(config_module.os, "name", "nt"),
              mock.patch.object(config_module.os, "fstat", with_mode(0o666))):
            self.assertEqual(load_secret(str(path)), b"s" * 40)
        if os.name == "posix":                        # the real thing, where it can be run
            os.chmod(path, 0o644)
            with self.assertRaisesRegex(ConfigError, "chmod 600"):
                load_secret(str(path))
            os.chmod(path, 0o600)
            self.assertEqual(load_secret(str(path)), b"s" * 40)

    def test_windows_start_names_the_acl_step(self) -> None:
        """v8 review N3: the service cannot check a secret file's ACL on Windows, so every start
        there logs the icacls step (service account, SYSTEM and Administrators only); POSIX hosts
        are checked by mode instead and log nothing."""
        path = temp_path(self.addCleanup, ".key")
        path.write_bytes(b"s" * 40)
        with mock.patch.object(config_module.os, "name", "nt"),                 self.assertLogs("pvp_service.config", "WARNING") as logs:
            self.assertEqual(load_secret(str(path)), b"s" * 40)
        line, = logs.output
        self.assertIn("ACL is not checked on Windows", line)
        self.assertIn(f'icacls "{path}" /inheritance:r /grant:r', line)
        self.assertIn("*S-1-5-18:(F)", line)
        self.assertIn("*S-1-5-32-544:(F)", line)
        self.assertNotIn("s" * 40, line)
        real_fstat = os.fstat

        def owner_only(descriptor):
            fields = list(real_fstat(descriptor))
            fields[0] = stat.S_IFREG | 0o600
            return os.stat_result(fields)
        with (mock.patch.object(config_module.os, "name", "posix"),
              mock.patch.object(config_module.os, "fstat", owner_only),
              self.assertNoLogs("pvp_service.config", "WARNING")):
            self.assertEqual(load_secret(str(path)), b"s" * 40)


class BlockCapSettingTests(unittest.TestCase):
    """v7 review F2: the per-/48 cap is a setting, larger by default, and its refusals are logged
    at most once a minute per kind with the count since the last notice."""

    def test_block48_cap_is_a_setting(self) -> None:
        self.assertEqual(Config().block48_cap, 16)
        self.assertEqual(Config.from_env({"PVP_BLOCK48_CAP": "64"}).block48_cap, 64)
        for bad in ("0", "100001"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "block48_cap"):
                Config.from_env({"PVP_BLOCK48_CAP": bad})
        with self.assertRaisesRegex(ConfigError, "PVP_BLOCK48_CAP"):
            Config.from_env({"PVP_BLOCK48_CAP": "many"})

    def test_cap_notice_is_throttled_per_kind(self) -> None:
        logger = mock.Mock()
        notice = CapNotice(logger, interval=60.0)
        notice.hit("presences", 16, 0.0)
        notice.hit("presences", 16, 10.0)
        notice.hit("presences", 16, 59.0)
        notice.hit("matches", 16, 59.0)             # another kind has its own minute
        self.assertEqual(logger.warning.call_count, 2)
        notice.hit("presences", 16, 60.0)
        self.assertEqual(logger.warning.call_count, 3)
        self.assertEqual(logger.warning.call_args.args[1:], (16, "presences", 3))    # the two held back + this one


class RateLimitTests(unittest.TestCase):
    def test_bucket_allows_a_burst_then_refills(self) -> None:
        bucket = TokenBucket(rate=10, capacity=10, now=0.0)
        self.assertEqual(sum(bucket.take(0.0) for _ in range(25)), 10)
        self.assertFalse(bucket.take(0.05))
        self.assertTrue(bucket.take(0.1))
        self.assertAlmostEqual(bucket.wait_time(0.1), 0.1)

    def test_keys_are_limited_separately(self) -> None:
        limiter = KeyedRateLimiter(per_minute=2)
        self.assertEqual(limiter.check("a", 0.0), 0.0)
        self.assertEqual(limiter.check("a", 0.0), 0.0)
        self.assertGreater(limiter.check("a", 0.0), 0.0)
        self.assertEqual(limiter.check("b", 0.0), 0.0)

    def test_table_stays_bounded(self) -> None:
        limiter = KeyedRateLimiter(per_minute=1, max_keys=10)
        for index in range(100):
            limiter.check(f"key{index}", 0.0)
        self.assertLessEqual(len(limiter), 11)
        limiter.prune(1000.0)
        self.assertEqual(len(limiter), 0)

    def test_full_table_is_never_scanned_on_the_request_path(self) -> None:
        limiter = KeyedRateLimiter(per_minute=1, max_keys=10)
        for index in range(10):
            limiter.check(f"key{index}", 0.0)   # every bucket now empty
        with mock.patch.object(limiter, "prune", wraps=limiter.prune) as prune, \
                mock.patch.object(TokenBucket, "is_full", autospec=True,
                                  side_effect=TokenBucket.is_full) as is_full:
            results = [limiter.check(f"new{index}", 0.0) for index in range(1000)]
        self.assertEqual(prune.call_count, 0)
        self.assertEqual(is_full.call_count, 0)
        # The newcomers share one overflow bucket: one passes, the rest wait.
        self.assertEqual(results.count(0.0), 1)
        self.assertLessEqual(len(limiter), 11)

    def test_address_key_groups_ipv6_by_prefix(self) -> None:
        self.assertEqual(address_key("192.0.2.7"), "192.0.2.7")
        self.assertEqual(address_key("::ffff:192.0.2.7"), "192.0.2.7")
        self.assertEqual(
            address_key("2001:db8:1:2:aaaa::1"), address_key("2001:db8:1:2:bbbb::2")
        )
        self.assertNotEqual(
            address_key("2001:db8:1:2::1"), address_key("2001:db8:1:3::1")
        )


class ValidationTests(unittest.TestCase):
    def test_name_is_sanitised(self) -> None:
        messy = "  Ace\x00\tPitcher\N{RIGHT-TO-LEFT OVERRIDE}  "
        self.assertEqual(parse_name(messy), "Ace Pitcher")
        self.assertEqual(parse_name("x" * 100), "x" * 24)
        self.assertEqual(parse_name("\x07\x08"), "Player")
        self.assertEqual(parse_name(None), "Player")
        with self.assertRaises(ApiError):
            parse_name(42)

    def test_code_ignores_case_spaces_and_dashes(self) -> None:
        self.assertEqual(parse_code("abc-234"), "ABC234")
        self.assertEqual(parse_code(" abc 234 "), "ABC234")
        for bad in ("ABC12", "ABCDEFG", "ABC10O", 123456, None):
            with self.assertRaises(ApiError):
                parse_code(bad)

    def test_code_alphabet_has_no_lookalikes(self) -> None:
        self.assertFalse(set("01ILO") & set(CODE_ALPHABET))

    def test_settings_are_bounded(self) -> None:
        good = {"home": "T01", "away": "T02", "innings": 9, "dh": True, "tags": ["a", 1]}
        self.assertEqual(parse_settings(good, 1024), good)
        self.assertEqual(parse_settings(None, 1024), {})
        for bad in (
            [],
            {"k": "x" * 200},
            {"k": "line\nbreak"},
            {"k" * 40: 1},
            {"a": {"b": {"c": {"d": {"e": 1}}}}},
            {"n": 2**60},
        ):
            with self.assertRaises(ApiError):
                parse_settings(bad, 1024)
        with self.assertRaises(ApiError) as caught:
            parse_settings({f"key{i}": "v" * 100 for i in range(20)}, 1024)
        self.assertEqual(caught.exception.code, "settings_too_large")


class ProtocolTests(unittest.TestCase):
    def test_reference_client_uses_the_same_constants(self) -> None:
        for name in (
            "PROTOCOL_VERSION", "MSG_HELLO", "MSG_DATA", "MSG_KEEPALIVE", "MSG_BYE",
            "MSG_PROVE", "MSG_CHALLENGE", "STATUS_WAITING", "STATUS_READY",
            "STATUS_CLOSED", "STATUS_REJECTED", "MAX_PAYLOAD", "COOKIE_BYTES",
            "NONCE_BYTES", "SEQ_BYTES", "TAG_BYTES", "SESSION_OVERHEAD", "MAX_SEQ",
            "REPLAY_WINDOW", "_HELLO_LABEL", "HANDSHAKE_TAG_BYTES", "GENERATION_BYTES", "_PROVE_LABEL", "_C2R_LABEL", "_R2C_LABEL",
        ):
            self.assertEqual(getattr(relay_client, name), getattr(protocol, name), name)

    def test_datagram_types_and_sizes_match_the_published_format(self) -> None:
        self.assertEqual(protocol.PROTOCOL_VERSION, 3)
        self.assertEqual(
            (protocol.MSG_HELLO, protocol.MSG_DATA, protocol.MSG_KEEPALIVE, protocol.MSG_BYE,
             protocol.MSG_PROVE),
            (0, 1, 2, 3, 4),
        )
        self.assertEqual(
            (protocol.STATUS_WAITING, protocol.STATUS_READY, protocol.STATUS_CLOSED,
             protocol.STATUS_REJECTED, protocol.MSG_CHALLENGE),
            (0x10, 0x11, 0x12, 0x13, 0x14),
        )
        self.assertEqual(
            (protocol.HELLO_SIZE, protocol.CHALLENGE_SIZE, protocol.PROVE_SIZE,
             protocol.REJECTED_SIZE, protocol.SESSION_OVERHEAD),
            (43, 42, 67, 2, 13),
        )
        self.assertEqual(protocol.MAX_PAYLOAD, 1400)
        self.assertEqual(protocol.ROLE_CODES, {"host": 1, "join": 2})

    def test_replay_window(self) -> None:
        window = protocol.ReplayWindow()
        self.assertFalse(window.fresh(0))
        for seq in (5, 3, 4, 70):
            self.assertTrue(window.fresh(seq), seq)
            window.record(seq)
        for seq in (5, 3, 4, 70, 6):    # seen, or 64 or more behind 70
            self.assertFalse(window.fresh(seq), seq)
        self.assertTrue(window.fresh(7))
        self.assertTrue(window.fresh(69))
        self.assertTrue(window.fresh(1000))


class RegistryTests(unittest.TestCase):
    IDENTITY = Identity("CUSA00000", "1", "b", "abcdef12")

    def setUp(self) -> None:
        self.now = 0.0
        self.registry = Registry(
            Config(max_matches_per_address=2, max_games_per_address=100), lambda: self.now
        )

    def match(self, host: str, guest: str):
        game = self.registry.create(self.IDENTITY, "friend", {}, "h", owner=host)
        return self.registry.join(self.IDENTITY, "g", code=game.code, source=guest)

    def test_ipv6_games_and_matches_are_also_counted_per_48(self) -> None:
        """v6 combined review N1: rotating /64s inside one /48 gets at most PVP_BLOCK48_CAP waiting
        games and matches (here 4; v7 review F2); IPv4 and other /48s are unaffected. A refusal by
        the /48 cap names the network and is logged (without the block)."""
        registry = Registry(Config(max_matches_per_address=2, max_games_per_address=2, block48_cap=4),
                            lambda: self.now)
        games = [registry.create(self.IDENTITY, "friend", {}, "h", owner=f"2001:db8:9:{i // 2 + 1}::/64")
                 for i in range(4)]
        with self.assertLogs("pvp_service.registry", "WARNING") as logs:
            with self.assertRaises(ApiError) as caught:
                registry.create(self.IDENTITY, "friend", {}, "h", owner="2001:db8:9:ff::/64")
        self.assertEqual(caught.exception.code, "too_many_games")
        self.assertIn("your network", caught.exception.message)
        self.assertTrue(any("cap of 4 waiting games (PVP_BLOCK48_CAP)" in line for line in logs.output), logs.output)
        self.assertNotIn("2001:db8", "".join(logs.output))
        registry.create(self.IDENTITY, "friend", {}, "h", owner="2001:db8:a:1::/64")
        registry.create(self.IDENTITY, "friend", {}, "h", owner="192.0.2.1")
        # Matches: the four waiting games of the /48 are joined from four other /64s of it.
        for index, game in enumerate(games):
            if index < 4:
                registry.join(self.IDENTITY, "g", code=game.code, source=f"2001:db8:9:{index + 10}::/64")
        self.assertEqual(registry.matches_of("2001:db8:9:1::/64"), 2)
        spare = registry.create(self.IDENTITY, "friend", {}, "h", owner="198.51.100.2")
        with self.assertLogs("pvp_service.registry", "WARNING") as logs:
            with self.assertRaises(ApiError) as caught:
                registry.join(self.IDENTITY, "g", code=spare.code, source="2001:db8:9:fe::/64")
        self.assertEqual(caught.exception.code, "too_many_matches")
        self.assertIn("your network", caught.exception.message)
        self.assertTrue(any("cap of 4 matches" in line for line in logs.output), logs.output)
        registry.join(self.IDENTITY, "g", code=spare.code, source="2001:db8:b:1::/64")
        registry.remove(games[0], "test")
        again = registry.create(self.IDENTITY, "friend", {}, "h", owner="198.51.100.3")
        registry.join(self.IDENTITY, "g", code=again.code, source="2001:db8:9:fe::/64")

    def test_matches_are_capped_per_source(self) -> None:
        self.match("a", "a")             # counts once for "a"
        self.match("b", "a")
        with self.assertRaises(ApiError) as caught:
            self.match("c", "a")
        self.assertEqual(caught.exception.code, "too_many_matches")
        with self.assertRaises(ApiError):
            self.match("a", "d")         # "a" as host is full too
        self.match("c", "d")             # others are unaffected
        self.assertEqual(
            (self.registry.matches_of("a"), self.registry.matches_of("b"),
             self.registry.matches_of("c"), self.registry.matches_of("d")),
            (2, 1, 1, 1),
        )

    def test_removing_a_match_frees_both_sources(self) -> None:
        game = self.match("a", "b")
        self.registry.remove(game, "deleted")
        self.assertEqual((self.registry.matches_of("a"), self.registry.matches_of("b")), (0, 0))

    def test_rendezvous_deadline(self) -> None:
        met, missed = self.match("a", "b"), self.match("c", "d")
        self.registry.mark_rendezvous(met)
        for now in (50.0, 100.0, 150.0, 179.0):    # heartbeats keep both from idling
            self.now = now
            for game in (met, missed):
                self.registry.heartbeat(game, ROLE_HOST)
        self.assertTrue(self.registry.alive(missed, self.now))
        self.now = 180.0
        self.assertFalse(self.registry.alive(missed, self.now))
        self.assertTrue(self.registry.alive(met, self.now))
        self.assertEqual(self.registry.match_count, 1)


class InviteCodeLoadingTests(unittest.TestCase):
    def test_no_path_means_no_codes(self) -> None:
        self.assertEqual(load_invite_codes(""), frozenset())

    def test_comments_blank_lines_and_whitespace_are_ignored(self) -> None:
        path = temp_path(self.addCleanup, ".txt")
        path.write_text("# comment\n\n  CODE-A  \nCODE-B\n   \n#CODE-C\n", encoding="utf-8")
        self.assertEqual(load_invite_codes(str(path)), frozenset({"CODE-A", "CODE-B"}))

    def test_an_unreadable_file_names_the_setting(self) -> None:
        path = temp_path(self.addCleanup, ".txt")
        path.unlink()
        with self.assertRaisesRegex(ConfigError, "invite codes file"):
            load_invite_codes(str(path))

    def test_setting_is_read_from_the_environment(self) -> None:
        self.assertEqual(Config.from_env({}).invite_codes_file, "")
        self.assertEqual(
            Config.from_env({"PVP_INVITE_CODES_FILE": "codes.txt"}).invite_codes_file, "codes.txt"
        )


if __name__ == "__main__":
    unittest.main()
