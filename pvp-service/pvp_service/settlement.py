# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Settling a match from the players' result reports.

Each side may report how the game ended (``POST /v1/games/{id}/result``):
the score, the innings and a ``reason`` from its own point of view.  The
reasons that settle a match are the game's own end names in lower case:

* ``finished``: the game was played to its end; the score decides.
* ``quit``, ``forfeit``, ``concede``, ``surrendered``: the reporting side
  left the game; it loses.
* ``quit_on``, ``forfeit_on``, ``concede_on``, ``disconnected_on``: the
  other side left (or vanished); the reporting side wins.
* ``friendly_quit``, ``friendly_quit_on``, ``divergence``: no contest.

Any other reason is accepted as a report but never settles anything.

The service does not trust either report; it only compares them:

* two reports that tell the same story (the same score and innings for a
  finished game, or a leaver's ``quit`` and the other side's ``quit_on``,
  and so on) are ``agreed``;
* two reports that do not are ``disputed`` and name no winner;
* one report whose reason names a leaver (or no contest) yields a ``single``
  verdict. The registry determines whether a Show 23 single verdict can
  become final, using the accused player's activity for an accusation;
* one ``finished`` report (or an unknown reason) stays ``pending`` until the
  other side reports.

Winners are named by side, ``home`` or ``away`` (``tie`` for a finished
game with equal scores, ``none`` for no contest).  Ranking, trust and
rewards are the players' own business.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from .validation import ResultReport

SIDES = ("home", "away")

FINISHED = "finished"
#: The reporting side left: it loses.
LEAVER_REASONS = frozenset({"quit", "forfeit", "concede", "surrendered"})
#: The other side left or vanished: the reporting side wins.
LEFT_ON_REASONS = frozenset({"quit_on", "forfeit_on", "concede_on", "disconnected_on"})
#: Nobody wins.
NO_CONTEST_REASONS = frozenset({"friendly_quit", "friendly_quit_on", "divergence"})
#: Reasons the two sides of one ending report.
_PAIRS = (
    ("quit", "quit_on"), ("forfeit", "forfeit_on"), ("concede", "concede_on"),
    ("friendly_quit", "friendly_quit_on"),
)
_COUNTERPARTS = {left: right for left, right in _PAIRS} | {right: left for left, right in _PAIRS}


class SidedReport(NamedTuple):
    """A report together with the side the reporter played."""

    report: ResultReport
    side: str


def other_side(side: str) -> str:
    return "away" if side == "home" else "home"


def verdict(entry: SidedReport) -> str | None:
    """The winner one report implies: a side, ``tie``, ``none`` or ``None``
    (the reason settles nothing)."""
    report, side = entry
    if report.reason == FINISHED:
        if report.home_score == report.away_score:
            return "tie"
        return "home" if report.home_score > report.away_score else "away"
    if report.reason in LEAVER_REASONS:
        return other_side(side)
    if report.reason in LEFT_ON_REASONS:
        return side
    if report.reason in NO_CONTEST_REASONS:
        return "none"
    return None


def _consistent(first: SidedReport, second: SidedReport) -> bool:
    a, b = first.report, second.report
    if first.side == second.side:
        return False  # two players cannot both have been home (or away)
    if a.reason == FINISHED or b.reason == FINISHED:
        return a == b  # the same score, innings and reason
    if a.reason == "divergence" or b.reason == "divergence":
        return a.reason == b.reason
    return _COUNTERPARTS.get(a.reason) == b.reason


def settle(entries: list[SidedReport]) -> dict[str, Any]:
    """The settlement of a match from zero, one or two sided reports."""
    if not entries:
        return {"status": "pending", "winner": None, "decided_by": None}
    if len(entries) == 1:
        entry = entries[0]
        winner = verdict(entry)
        if entry.report.reason == FINISHED or winner is None:
            return {"status": "pending", "winner": None, "decided_by": None}
        return {"status": "single", "winner": winner, "decided_by": entry.report.reason}
    first, second = entries[0], entries[1]
    winners = {verdict(first), verdict(second)}
    if None in winners or len(winners) != 1 or not _consistent(first, second):
        return {"status": "disputed", "winner": None, "decided_by": None}
    winner = winners.pop()
    decided_by = "score" if first.report.reason == FINISHED else (
        first.report.reason if first.report.reason in LEAVER_REASONS | NO_CONTEST_REASONS
        else second.report.reason
    )
    return {"status": "agreed", "winner": winner, "decided_by": decided_by}
