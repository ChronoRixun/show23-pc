# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Strict parsing and validation of everything a client sends.

Nothing from a request reaches the registry without passing through one of
these functions.  Each raises ``ApiError`` with status 400 and, where it
applies, the name of the offending field.
"""

from __future__ import annotations

import json
import base64
import hashlib
import math
import re
from typing import Any, NamedTuple

from .errors import ApiError

DEFAULT_NAME = "Player"
NAME_MAX_CHARS = 24

#: Characters used in friend codes.  No 0/O, 1/I/L, so a code read aloud or
#: copied from a screenshot cannot be mistyped into a different valid code.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6

MODES = ("friend", "open")

_TITLE_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
_VERSION_RE = re.compile(r"[A-Za-z0-9._+-]{1,32}")
_BUILD_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_HASH_RE = re.compile(r"[0-9a-fA-F]{8,128}")
_REASON_RE = re.compile(r"[a-z0-9_]{1,24}")
_CODE_RE = re.compile(f"[{CODE_ALPHABET}]{{{CODE_LENGTH}}}")
GAME_ID_RE = re.compile(r"[0-9a-f]{32}")

_JSON_MAX_DEPTH = 8
_SETTINGS_MAX_DEPTH = 4
_SETTINGS_MAX_KEY = 32
_SETTINGS_MAX_STRING = 128
_SAFE_INTEGER = 2**53
DD_SQUAD_TITLE = "CUSA35521.dd_casual"
DD_SQUAD_TITLES = frozenset((DD_SQUAD_TITLE, "CUSA35521.dd_friend", "CUSA35521.ranked_seasons", "CUSA35521.events",
                            "CUSA35521.battle_royale", "CUSA43942.dd_casual", "CUSA43942.dd_friend",
                            "CUSA43942.ranked_seasons", "CUSA43942.events", "CUSA43942.battle_royale"))
DD_SQUAD_MAX_BYTES = 4096
_DD_ROSTER_SIZES = {"lineup": 9, "bench": 4, "starters": 5, "relief": 8}
_DD_VIEW_HASH = re.compile(r"[a-f0-9]{64}")
# This versioned wire schema is also enforced in the standalone olserver.
_DD_TEAM_LABELS = {"name": 40, "location": 40, "abbreviation": 8}
_DD_TEAM_RECORDS = {"mini_wins", "mini_losses", "casual_wins", "casual_losses", "ranked_rating"}
_DD_TEAM_NUMBERS = frozenset(
    f"{colour}_{part}" for colour in ("primary", "secondary", "tertiary")
    for part in ("hue", "saturation", "brightness")
) | {"audio_comm_location", "audio_comm_name"}
_DD_UNIFORM_IDS = frozenset(("home_uniform_id", "away_uniform_id"))
_DD_UNIFORM_PALETTES = frozenset(
    f"uniform_{part}_{side}" for side in ("home", "away")
    for part in ("cap", "jersey", "sleeve", "namenum", "pants", "helmet", "sockshoes",
                 "batting_gloves", "jacket", "catcher_gear")
) | {"uniform_favorite_colors"}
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


class Identity(NamedTuple):
    """What must be equal on both PCs for a game to stay in sync."""

    title: str
    version: str
    build: str
    data_hash: str

    def differing(self, other: "Identity") -> list[str]:
        """Names of the fields in which ``other`` differs from this one."""
        return [name for name in self._fields if getattr(self, name) != getattr(other, name)]


IDENTITY_FIELDS = Identity._fields


def invalid(field: str, message: str) -> ApiError:
    return ApiError(400, "invalid_field", f"{field}: {message}", field=field)


# ----------------------------------------------------------------------
# JSON
# ----------------------------------------------------------------------
def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _too_deep(text: str, limit: int) -> bool:
    """Whether arrays and objects in ``text`` nest more than ``limit`` deep.

    Checked before parsing, so that a body of nothing but opening brackets
    cannot drive the parser into deep recursion.
    """
    depth = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def parse_json_object(raw: bytes) -> dict[str, Any]:
    """Decode a request body that must be one JSON object.

    Stricter than ``json.loads`` alone: the text must be UTF-8, repeated
    keys are refused, so are ``NaN`` and ``Infinity``, and nesting is
    limited.
    """
    try:
        text = raw.decode("utf-8")
        if _too_deep(text, _JSON_MAX_DEPTH):
            raise ValueError("nested too deeply")
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise ApiError(400, "invalid_json", "the body is not valid JSON") from None
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_json", "the body must be a JSON object")
    return value


def check_fields(
    body: dict[str, Any], required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> None:
    """Refuse a body with a missing required field or any unknown field."""
    for name in required:
        if name not in body:
            raise ApiError(400, "missing_field", f"{name} is required", field=name)
    allowed = set(required) | set(optional)
    for name in body:
        if name not in allowed:
            raise ApiError(400, "unknown_field", f"{name} is not accepted here", field=name)


# ----------------------------------------------------------------------
# Scalars
# ----------------------------------------------------------------------
def _pattern(field: str, value: Any, pattern: re.Pattern[str], hint: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise invalid(field, hint)
    return value


def parse_identity(source: dict[str, Any]) -> Identity:
    """Read the four identity fields out of a body or a query."""
    for name in IDENTITY_FIELDS:
        if name not in source:
            raise ApiError(400, "missing_field", f"{name} is required", field=name)
    return Identity(
        title=_pattern("title", source["title"], _TITLE_RE,
                       "1-32 letters, digits, '.', '_' or '-'"),
        version=_pattern("version", source["version"], _VERSION_RE,
                         "1-32 letters, digits, '.', '_', '+' or '-'"),
        build=_pattern("build", source["build"], _BUILD_RE,
                       "1-64 letters, digits, '.', '_', '+' or '-'"),
        data_hash=_pattern("data_hash", source["data_hash"], _HASH_RE,
                           "8-128 hexadecimal digits").lower(),
    )


def parse_name(value: Any) -> str:
    """Clean a display name; an absent or empty one becomes ``Player``.

    Control and formatting characters (including bidirectional overrides)
    become spaces, runs of white space collapse, and the result is cut to
    24 characters.  The name is still untrusted text: whoever displays it
    must escape it for their own output format.
    """
    if value is None:
        return DEFAULT_NAME
    if not isinstance(value, str):
        raise invalid("name", "must be a string")
    printable = "".join(ch if ch.isprintable() else " " for ch in value)
    cleaned = " ".join(printable.split())[:NAME_MAX_CHARS].strip()
    return cleaned or DEFAULT_NAME


def parse_test(value: Any) -> bool:
    """The optional "test" flag of a new game: a test run's game, left out of /v1/stats."""
    if not isinstance(value, bool):
        raise ApiError(400, "invalid_field", "test: must be true or false", field="test")
    return value


def parse_mode(value: Any) -> str:
    if value not in MODES:
        raise invalid("mode", "must be 'friend' or 'open'")
    return value


def parse_code(value: Any) -> str:
    """Normalise a friend code: spaces and dashes are ignored, case too."""
    if not isinstance(value, str) or len(value) > 16:
        raise invalid("code", "must be a 6-character code")
    code = value.replace(" ", "").replace("-", "").upper()
    if not _CODE_RE.fullmatch(code):
        raise invalid("code", "must be a 6-character code")
    return code


def parse_game_id(value: Any) -> str:
    return _pattern("game_id", value, GAME_ID_RE, "must be 32 hexadecimal digits")


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
def _check_settings_value(value: Any, depth: int) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > _SAFE_INTEGER:
            raise invalid("settings", "integers must fit in 53 bits")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise invalid("settings", "numbers must be finite")
        return
    if isinstance(value, str):
        if len(value) > _SETTINGS_MAX_STRING or not value.isprintable():
            raise invalid("settings", "strings must be printable and at most 128 characters")
        return
    if depth >= _SETTINGS_MAX_DEPTH:
        raise invalid("settings", "nested too deeply")
    if isinstance(value, list):
        for item in value:
            _check_settings_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not 1 <= len(key) <= _SETTINGS_MAX_KEY or not key.isprintable():
                raise invalid("settings", "keys must be 1-32 printable characters")
            _check_settings_value(item, depth + 1)
        return
    raise invalid("settings", "unsupported value")  # pragma: no cover - JSON has no other types


NOTE_MAX_CHARS = 1400
_NOTE = re.compile(r"[A-Za-z0-9_-]{1,%d}" % NOTE_MAX_CHARS)
_TAG_KEY = re.compile(r"[0-9a-f]{32,64}")
#: A presence tag is the fingerprint of a key only its player holds (16 hex digits).
TAG_CONTEXT = b"pvp-presence-tag:"
_PRESENCE_NAME = re.compile(r"[A-Za-z0-9_ -]{1,%d}" % NAME_MAX_CHARS)


def parse_note(body: dict[str, Any]) -> str:
    """An opaque note for the other player: base64url text, never interpreted."""
    check_fields(body, ("note",), ())
    note = _pattern("note", body["note"], _NOTE, f"1-{NOTE_MAX_CHARS} unpadded base64url characters")
    try:
        decoded = base64.b64decode(note + "=" * (-len(note) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise ApiError(400, "invalid_note", "note must be unpadded base64url") from None
    if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != note:
        raise ApiError(400, "invalid_note", "note must be canonical base64url")
    return note


def parse_presence_name(value: Any) -> str:
    """A display name safe for the game's friend list."""
    if value is None:
        return DEFAULT_NAME
    name = _pattern("name", value, _PRESENCE_NAME, f"1-{NAME_MAX_CHARS} of A-Z a-z 0-9 _ - and space")
    if not name.strip():
        raise ApiError(400, "invalid_name", "name must not be blank")
    return name


def presence_tag(key: str) -> str:
    """The public tag a presence key proves: the first 16 hex digits of SHA-256(context | key)."""
    return hashlib.sha256(TAG_CONTEXT + key.encode("ascii")).hexdigest()[:16]


def parse_tag_key(value: Any) -> str:
    """A presence's public tag, derived from the secret ``tag_key`` it sent; empty when absent.

    The key never leaves the service and is not stored; only its fingerprint is listed. A
    player who copies another player's tag cannot list or knock under it without the key.
    Players send a key made for this service alone (the Show 24 server sends
    HMAC-SHA256(its own key, "pvp-presence:" + service host), 64 hex digits), so one service
    never learns what proves the player's tag on another.
    """
    if value is None:
        return ""
    return presence_tag(_pattern("tag_key", value, _TAG_KEY, "32-64 lower-case hex digits"))


def parse_after(query: str) -> int:
    """The ``after`` cursor of a notes request (default 0)."""
    if not query:
        return 0
    name, _, value = query.partition("=")
    if name != "after" or not value.isascii() or not value.isdigit() or len(value) > 6:
        raise invalid("after", "must be a small non-negative integer")
    return int(value)


def parse_settings(value: Any, max_bytes: int) -> dict[str, Any]:
    """Validate the free-form settings object both players must use.

    The service does not interpret it; it only bounds its size and shape so
    it can be stored and shown to other players safely.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise invalid("settings", "must be an object")
    _check_settings_value(value, 0)
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ApiError(
            400, "settings_too_large",
            f"settings must encode to at most {max_bytes} bytes", field="settings",
        )
    return value


def parse_squad(body: dict[str, Any]) -> dict[str, Any]:
    """Validate the compact DD snapshot before storing it on the match."""
    check_fields(body, ("version", "roster", "team", "captains", "levels", "view_sha256"), ("equipment",))
    version = body["version"]
    if type(version) is not int or version != 1:
        raise invalid("version", "must be 1")
    _pattern("view_sha256", body["view_sha256"], _DD_VIEW_HASH, "must be a lowercase SHA-256 digest")
    roster = body["roster"]
    if not isinstance(roster, dict) or roster.keys() != _DD_ROSTER_SIZES.keys():
        raise invalid("roster", "must contain lineup, bench, starters and relief")
    for group, size in _DD_ROSTER_SIZES.items():
        if not isinstance(roster[group], list) or len(roster[group]) != size:
            raise invalid("roster", f"{group} must have {size} entries")
    if any(not isinstance(row, list) or len(row) != 2 or type(row[1]) is not int
           for row in roster["lineup"]):
        raise invalid("roster", "lineup entries need a card ID and field position")
    if {row[1] for row in roster["lineup"]} != set(range(1, 10)):
        raise invalid("roster", "lineup needs one of each field position")
    card_ids = [row[0] for row in roster["lineup"]] + roster["bench"] + roster["starters"] + roster["relief"]
    if any(type(card) is not int or not 1 <= card <= 0xffffffff for card in card_ids) or len(set(card_ids)) != 26:
        raise invalid("roster", "must contain 26 distinct unsigned card IDs")
    for field, count, highest in (("captains", 2, 0xffffffff), ("levels", 26, 5)):
        values = body[field]
        if (not isinstance(values, list) or len(values) != count
                or any(type(value) is not int or not 0 <= value <= highest for value in values)):
            raise invalid(field, f"must contain {count} integers from 0 to {highest}")
    if "equipment" in body:
        equipment = body["equipment"]
        if (not isinstance(equipment, list) or len(equipment) != 15
                or any(type(item) is not int or not (item == -1 or 1 <= item <= 0x7fffffff)
                       for item in equipment)):
            raise invalid("equipment", "must contain 15 signed item IDs or empty slots (-1)")
    team = body["team"]
    if not isinstance(team, dict) or team.keys() - _DD_TEAM_FIELDS:
        raise invalid("team", "must contain only supported presentation fields")
    for key, value in team.items():
        if key in _DD_TEAM_LABELS:
            valid = isinstance(value, str) and len(value) <= _DD_TEAM_LABELS[key] and (not value or value.isprintable())
        elif key in _DD_UNIFORM_IDS:
            valid = _dd_uniform_id_ok(value)
        elif key in _DD_TEAM_RECORDS:
            valid = type(value) is int and 0 <= value <= 0xffffffff
        elif key in _DD_TEAM_NUMBERS:
            valid = (type(value) is int or isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value))
            valid = valid and -(2**31) <= int(value) <= 0xffffffff
        else:
            valid = (isinstance(value, str) and len(value) <= 512
                     and re.fullmatch(r"(?:-?[0-9]{1,5},)*", value)
                     and all(-1 <= int(part) <= 255 for part in value.split(",")[:-1]))
        if not valid:
            raise invalid("team", "invalid presentation value")
    return body


# ----------------------------------------------------------------------
# Results
# ----------------------------------------------------------------------
class ResultReport(NamedTuple):
    """One side's account of how the game ended."""

    home_score: int
    away_score: int
    innings: int
    reason: str


def _bounded_int(field: str, value: Any, high: int) -> int:
    # bool is a subclass of int in Python; a score of ``true`` is nonsense.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        raise invalid(field, f"must be an integer from 0 to {high}")
    return value


#: The sides a result report may name for its reporter (``side``, optional).
RESULT_SIDES = ("home", "away")


def parse_result_side(body: dict[str, Any]) -> str | None:
    """The optional ``side`` of a result report (the side the reporter played)."""
    if "side" not in body:
        return None
    side = body["side"]
    if side not in RESULT_SIDES:
        raise invalid("side", "must be home or away")
    return side


def parse_result(body: dict[str, Any]) -> ResultReport:
    check_fields(body, ResultReport._fields, ("side",))
    return ResultReport(
        home_score=_bounded_int("home_score", body["home_score"], 999),
        away_score=_bounded_int("away_score", body["away_score"], 999),
        innings=_bounded_int("innings", body["innings"], 99),
        reason=_pattern("reason", body["reason"], _REASON_RE,
                        "1-24 characters from a-z, 0-9 and '_'"),
    )
