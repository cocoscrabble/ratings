"""Render a submission into this repo's native files.

This is where a ratings file layout is known, so Baxter never has to (principle
7 of ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md). The output is exactly what a
person used to assemble by hand:

- ``results/<filename>-results.csv``: the number-bearing results form, with
  byes and forfeits as rows against ``Bye`` / ``BYE``;
- ``results/<filename>-ratings.csv``: the rating each entrant was seeded on,
  with the number appended (it only seeds first-timers; ratingsdb carries
  everyone else forward);
- a ``data/tournaments.csv`` row and a ``data/sources.csv`` row per division;
- ``data/players.csv`` lines for every number the files use that the file does
  not list yet: new players, and anyone added through /manage since.

Names come from the identity tables, never from the submission, for every
number cocodb already knows: the validator rejects a file that calls a numbered
player something other than data/players.csv does, and Baxter's spelling may
have drifted.
"""

import csv
import io
from dataclasses import dataclass, field
from datetime import date

from django.utils.text import slugify

from submissions.document import BYE

RESULT_HEADER = [
    "Submitted On", "Round", "Winner", "Winners Score", "Opponent",
    "Opponents Score", "Winner Number", "Opponent Number",
]
RATINGS_HEADER = ["Name", "Rating", "Number"]
_EXCEL_EPOCH = date(1899, 12, 30)


@dataclass
class Rendered:
    # Path relative to the repo root -> file content.
    files: dict = field(default_factory=dict)
    # Rows to append, without headers.
    tournament_rows: list = field(default_factory=list)
    source_rows: list = field(default_factory=list)
    player_rows: list = field(default_factory=list)
    # division public id -> filename
    filenames: dict = field(default_factory=dict)


def bare(number):
    """data/players.csv writes numbers bare (233, not 0233)."""
    return str(int(number))


def suggest_filename(submission, division, taken):
    """``<tournament>-<yyyymmdd>[-<division>]``, unique against ``taken``."""
    base = f"{slugify(submission.name)[:40]}-{submission.start_date:%Y%m%d}"
    if len(submission.divisions) > 1:
        base += f"-{slugify(division.name) or division.public_id}"
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _csv(rows):
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def render(submission, decisions, numbers, names, listed_numbers, taken_filenames):
    """Everything the PR (or the hand commit) needs.

    ``numbers`` maps every entrant number in the submission to its final CoCo
    number (identity for known players, the decision or reservation for a
    guest). ``names`` maps a canonical number to cocodb's name for it.
    ``listed_numbers`` is what data/players.csv already lists.
    ``taken_filenames`` is every filename already in tournaments.csv.
    """
    out = Rendered()
    serial = f"{(submission.start_date - _EXCEL_EPOCH).days:.5f}"
    chosen = dict(decisions.get("filenames", {}))
    order = decisions.get("order", {})
    taken = set(taken_filenames)
    added_players = set()

    for division in submission.divisions:
        filename = chosen.get(division.public_id) or suggest_filename(
            submission, division, taken
        )
        taken.add(filename)
        out.filenames[division.public_id] = filename

        by_number = {e.number: e for e in division.entrants}

        def person(number):
            if number == BYE:
                return "Bye", BYE
            final = numbers[number]
            return names.get(final) or by_number[number].name, final

        rows = [RESULT_HEADER]
        for g in sorted(division.games, key=lambda g: g.round):
            winner, winner_number = person(g.winner)
            loser, loser_number = person(g.loser)
            rows.append([
                serial, g.round, winner, g.winner_score, loser, g.loser_score,
                winner_number, loser_number,
            ])
        out.files[f"results/{filename}-results.csv"] = _csv(rows)

        ratings = [RATINGS_HEADER]
        for e in division.entrants:
            name, final = person(e.number)
            ratings.append([name, e.rating, final])
            if final not in listed_numbers and final not in added_players:
                out.player_rows.append([name, bare(final)])
                added_players.add(final)
        out.files[f"results/{filename}-ratings.csv"] = _csv(ratings)

        out.tournament_rows.append([
            submission.name,
            division.name if len(submission.divisions) > 1 else "",
            submission.location,
            "",
            "",
            filename,
            submission.rating_date.isoformat(),
            order.get(division.public_id, ""),
        ])
        out.source_rows.append([filename, f"baxter:{division.public_id}"])
    return out
