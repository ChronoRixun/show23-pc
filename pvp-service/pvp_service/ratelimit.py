# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Token buckets: one primitive for the API limits and the relay caps."""

from __future__ import annotations

import ipaddress
import logging


class TokenBucket:
    """A classic token bucket.

    The bucket holds up to ``capacity`` tokens and gains ``rate`` tokens per
    second.  ``take`` removes tokens when enough are present and reports
    whether it did.  Time is always passed in, so the bucket works with any
    clock.
    """

    __slots__ = ("rate", "capacity", "tokens", "stamp")

    def __init__(self, rate: float, capacity: float, now: float) -> None:
        self.rate = float(rate)
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.stamp = now

    def _refill(self, now: float) -> None:
        elapsed = now - self.stamp
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            self.stamp = now

    def take(self, now: float, amount: float = 1.0) -> bool:
        self._refill(now)
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False

    def wait_time(self, now: float, amount: float = 1.0) -> float:
        """Seconds until ``amount`` tokens will be available."""
        self._refill(now)
        missing = amount - self.tokens
        return 0.0 if missing <= 0 else missing / self.rate

    def is_full(self, now: float) -> bool:
        self._refill(now)
        return self.tokens >= self.capacity


class KeyedRateLimiter:
    """Allows ``per_minute`` events per key, with a burst of the same size.

    Keys are source addresses (see ``address_key``).  The table is bounded:
    while it is full, new keys share one overflow bucket, so memory use stays
    flat under a flood of distinct sources.  A full table is never scanned
    on the request path; the periodic ``prune`` reclaims idle entries.
    """

    _OVERFLOW = "*"

    def __init__(self, per_minute: int, max_keys: int = 20_000) -> None:
        self._rate = per_minute / 60.0
        self._burst = float(per_minute)
        self._max_keys = max_keys
        self._buckets: dict[str, TokenBucket] = {}

    def check(self, key: str, now: float) -> float:
        """Record one event; return 0 if allowed, else seconds to wait."""
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                key = self._OVERFLOW
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = self._buckets[key] = TokenBucket(self._rate, self._burst, now)
        if bucket.take(now):
            return 0.0
        return bucket.wait_time(now)

    def prune(self, now: float) -> None:
        """Forget keys whose bucket has refilled completely."""
        for key in [k for k, b in self._buckets.items() if b.is_full(now)]:
            del self._buckets[key]

    def __len__(self) -> int:
        return len(self._buckets)


def block_key(source: str) -> str:
    """The wider block a source key belongs to: an IPv4 address stays itself, an IPv6 /64 key is
    widened to its /48, the block a subscriber usually holds. Knock blocks and caps use it, and
    presences, waiting games and matches are also counted per /48 (v6 combined review N1), so
    rotating /64s (or /56s) inside one /48 escapes neither a dismissal nor a cap."""
    if source.endswith("/64"):
        try:
            network = ipaddress.ip_network(source[:-3] + "/48", strict=False)
        except ValueError:
            return source
        return f"{network.network_address}/48"
    return source


class CapNotice:
    """Logs that a per-/48 cap (``PVP_BLOCK48_CAP``) refused something, at most once per
    ``interval`` seconds for each kind, with the number of refusals since the last notice. The
    block itself is not logged: player addresses stay out of the log (v7 review F2)."""

    def __init__(self, logger: logging.Logger, interval: float = 60.0) -> None:
        self._log = logger
        self._interval = interval
        self._last: dict[str, float] = {}
        self._refused: dict[str, int] = {}

    def hit(self, kind: str, cap: int, now: float) -> None:
        self._refused[kind] = self._refused.get(kind, 0) + 1
        last = self._last.get(kind)
        if last is not None and now - last < self._interval:
            return
        self._last[kind] = now
        self._log.warning(
            "an IPv6 /48 reached its cap of %d %s (PVP_BLOCK48_CAP); %d refused since the last notice",
            cap, kind, self._refused.pop(kind),
        )


def address_key(host: str) -> str:
    """Reduce a source address to the key it is rate-limited under.

    IPv4 addresses are used whole.  IPv6 addresses are cut to their /64
    prefix, because a single subscriber usually controls a whole /64.
    IPv4-mapped IPv6 addresses count as the IPv4 address they carry.
    """
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        network = ipaddress.ip_network((address, 64), strict=False)
        return str(network.network_address) + "/64"
    return str(address)
