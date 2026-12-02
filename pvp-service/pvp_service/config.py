# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Configuration: defaults, environment variables and the signing secret."""

from __future__ import annotations

import dataclasses
import os
import secrets
from collections.abc import Mapping

from .protocol import MAX_PAYLOAD, PROVE_SIZE, SESSION_OVERHEAD

#: Shortest signing secret accepted from a secret file, in bytes.
MIN_SECRET_BYTES = 32


class ConfigError(ValueError):
    """Raised when a setting is missing, malformed or out of range."""


@dataclasses.dataclass(frozen=True)
class Config:
    """All tunables of the service.

    Every field can be set through the environment variable listed in
    ``ENVIRONMENT`` below.  The defaults are safe for a first run: the
    service listens on loopback only and keeps modest limits.
    """

    # --- listeners -------------------------------------------------------
    bind_address: str = "127.0.0.1"
    http_port: int = 10030
    relay_port: int = 34500
    #: Host and port that launchers are told to send relay datagrams to.
    #: Empty / 0 means "the host you reached the API on" and "the port the
    #: relay is bound to".  Only needed behind port forwarding.
    relay_public_host: str = ""
    relay_public_port: int = 0

    # --- secrets and TLS -------------------------------------------------
    secret_file: str = ""
    tls_cert: str = ""
    tls_key: str = ""
    #: File with one invite code per line.  When set, creating or joining a
    #: game needs a matching ``invite`` field; blank and ``#`` lines are
    #: ignored.  Empty means no invite is required.
    invite_codes_file: str = ""

    # --- lifetimes (seconds) ---------------------------------------------
    unjoined_ttl: float = 600.0
    match_ttl: float = 4 * 3600.0
    idle_timeout: float = 60.0
    #: Time a new match has to get both tunnels verified at the relay.
    rendezvous_timeout: float = 180.0
    sweep_interval: float = 1.0

    # --- capacity --------------------------------------------------------
    max_waiting_games: int = 500
    max_matches: int = 100
    max_games_per_address: int = 4
    max_matches_per_address: int = 4

    # --- connections to the pairing API ------------------------------------
    max_connections: int = 256
    max_connections_per_address: int = 16
    #: Comma-separated accepted Origin header values.  Empty means
    #: that any request carrying an ``Origin`` header is refused.
    allowed_origins: str = ""

    # --- pairing API limits ----------------------------------------------
    rate_create_per_min: int = 10
    rate_join_per_min: int = 30
    rate_requests_per_min: int = 300
    max_body_bytes: int = 4096
    max_settings_bytes: int = 1024

    # --- relay limits (per side of a match) ------------------------------
    max_payload: int = MAX_PAYLOAD
    relay_packets_per_sec: int = 300
    relay_bytes_per_sec: int = 200_000

    # --- logging ---------------------------------------------------------
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        self.validate()

    # ------------------------------------------------------------------
    def validate(self) -> None:
        """Check ranges and combinations; raise ``ConfigError`` on a problem."""
        for name, low, high in _RANGES:
            value = getattr(self, name)
            if not low <= value <= high:
                raise ConfigError(
                    f"{name} must be between {low} and {high}, got {value!r}"
                )
        if not self.bind_address:
            raise ConfigError("bind_address must not be empty")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ConfigError("tls_cert and tls_key must be set together")
        if self.log_level.upper() not in _LOG_LEVELS:
            raise ConfigError(f"log_level must be one of {sorted(_LOG_LEVELS)}")
        # The intervals launchers and tunnels are told to use must leave
        # room for at least one lost message before the idle timeout.
        for name in ("heartbeat_interval", "keepalive_interval"):
            if 2 * getattr(self, name) >= self.idle_timeout:
                raise ConfigError(
                    f"idle_timeout must be greater than twice the {name} "
                    f"({getattr(self, name)} s); use more than 2 seconds"
                )
        # A byte allowance smaller than a datagram would never admit it.
        largest = max(PROVE_SIZE, SESSION_OVERHEAD + self.max_payload)
        if self.relay_bytes_per_sec < largest:
            raise ConfigError(
                f"relay_bytes_per_sec must be at least {largest}, the largest "
                "datagram the relay accepts with this max_payload"
            )

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    @property
    def origins(self) -> frozenset[str]:
        """``allowed_origins`` as a set of exact origin strings."""
        return frozenset(o.strip() for o in self.allowed_origins.split(",") if o.strip())

    @property
    def heartbeat_interval(self) -> float:
        """How often a launcher should call the heartbeat endpoint."""
        return max(1.0, round(self.idle_timeout / 3.0, 1))

    @property
    def keepalive_interval(self) -> float:
        """How often a tunnel should send KEEPALIVE when it has no DATA."""
        return max(1.0, round(min(10.0, self.idle_timeout / 4.0), 1))

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        """Build a configuration from environment variables.

        Unset or empty variables keep their default.  A value that cannot
        be parsed raises ``ConfigError`` naming the variable.
        """
        env = os.environ if env is None else env
        fields = {f.name: f for f in dataclasses.fields(cls)}
        values: dict[str, object] = {}
        for variable, name in ENVIRONMENT.items():
            raw = env.get(variable, "").strip()
            if not raw:
                continue
            kind = fields[name].type
            try:
                if kind == "int":
                    values[name] = int(raw, 10)
                elif kind == "float":
                    values[name] = float(raw)
                else:
                    values[name] = raw
            except ValueError:
                raise ConfigError(f"{variable} is not a valid {kind}: {raw!r}") from None
        return cls(**values)  # type: ignore[arg-type]


#: Environment variable -> ``Config`` field.
ENVIRONMENT: dict[str, str] = {
    "PVP_BIND_ADDRESS": "bind_address",
    "PVP_HTTP_PORT": "http_port",
    "PVP_RELAY_PORT": "relay_port",
    "PVP_RELAY_PUBLIC_HOST": "relay_public_host",
    "PVP_RELAY_PUBLIC_PORT": "relay_public_port",
    "PVP_SECRET_FILE": "secret_file",
    "PVP_INVITE_CODES_FILE": "invite_codes_file",
    "PVP_TLS_CERT": "tls_cert",
    "PVP_TLS_KEY": "tls_key",
    "PVP_UNJOINED_TTL": "unjoined_ttl",
    "PVP_MATCH_TTL": "match_ttl",
    "PVP_IDLE_TIMEOUT": "idle_timeout",
    "PVP_RENDEZVOUS_TIMEOUT": "rendezvous_timeout",
    "PVP_SWEEP_INTERVAL": "sweep_interval",
    "PVP_MAX_WAITING_GAMES": "max_waiting_games",
    "PVP_MAX_MATCHES": "max_matches",
    "PVP_MAX_GAMES_PER_ADDRESS": "max_games_per_address",
    "PVP_MAX_MATCHES_PER_ADDRESS": "max_matches_per_address",
    "PVP_MAX_CONNECTIONS": "max_connections",
    "PVP_MAX_CONNECTIONS_PER_ADDRESS": "max_connections_per_address",
    "PVP_ALLOWED_ORIGINS": "allowed_origins",
    "PVP_RATE_CREATE_PER_MIN": "rate_create_per_min",
    "PVP_RATE_JOIN_PER_MIN": "rate_join_per_min",
    "PVP_RATE_REQUESTS_PER_MIN": "rate_requests_per_min",
    "PVP_MAX_BODY_BYTES": "max_body_bytes",
    "PVP_MAX_SETTINGS_BYTES": "max_settings_bytes",
    "PVP_MAX_PAYLOAD": "max_payload",
    "PVP_RELAY_PACKETS_PER_SEC": "relay_packets_per_sec",
    "PVP_RELAY_BYTES_PER_SEC": "relay_bytes_per_sec",
    "PVP_LOG_LEVEL": "log_level",
}

# (field, lowest, highest).  Port 0 asks the system for a free port, which
# the tests rely on.
_RANGES: tuple[tuple[str, float, float], ...] = (
    ("http_port", 0, 65535),
    ("relay_port", 0, 65535),
    ("relay_public_port", 0, 65535),
    ("unjoined_ttl", 1, 86400),
    ("match_ttl", 1, 7 * 86400),
    ("idle_timeout", 1, 3600),
    ("rendezvous_timeout", 1, 86400),
    ("sweep_interval", 0.01, 60),
    ("max_waiting_games", 1, 100_000),
    ("max_matches", 1, 100_000),
    ("max_games_per_address", 1, 100_000),
    ("max_matches_per_address", 1, 100_000),
    ("max_connections", 1, 100_000),
    ("max_connections_per_address", 1, 100_000),
    ("rate_create_per_min", 1, 1_000_000),
    ("rate_join_per_min", 1, 1_000_000),
    ("rate_requests_per_min", 1, 1_000_000),
    ("max_body_bytes", 256, 65536),
    ("max_settings_bytes", 2, 32768),
    ("max_payload", 1, MAX_PAYLOAD),
    ("relay_packets_per_sec", 1, 1_000_000),
    ("relay_bytes_per_sec", 1, 1_000_000_000),
)

_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def load_secret(path: str) -> bytes:
    """Return the secret that API tokens and relay keys are derived from.

    With a path, the secret is the content of that file (surrounding
    whitespace removed) and must be at least ``MIN_SECRET_BYTES`` long.
    Without one, a random secret is generated; it lives only in memory, so
    every token dies with the process - which is fine because the games do
    too.  The secret is never written to a log.
    """
    if not path:
        return secrets.token_bytes(MIN_SECRET_BYTES)
    try:
        with open(path, "rb") as handle:
            secret = handle.read().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the secret file: {exc.strerror}") from None
    if len(secret) < MIN_SECRET_BYTES:
        raise ConfigError(
            f"the secret file must hold at least {MIN_SECRET_BYTES} bytes"
        )
    return secret


def load_invite_codes(path: str) -> frozenset[str]:
    """Return the invite codes from a text file, one per line.

    Blank lines and lines whose first non-space character is ``#`` are
    ignored, and surrounding whitespace is removed.  Without a path the
    result is empty.  The codes are never written to a log.
    """
    if not path:
        return frozenset()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ConfigError(f"cannot read the invite codes file: {exc.strerror}") from None
    codes = set()
    for line in text.splitlines():
        code = line.strip()
        if code and not code.startswith("#"):
            codes.add(code)
    return frozenset(codes)
