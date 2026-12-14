"""The ``coco.submission/1`` document: a tournament Baxter wants rated.

Baxter sends structure, never files: who played, who beat whom and by how much,
and what the division was seeded on. This repo owns its file formats
(``render.py`` turns a submission into them), so Baxter never has to learn a
ratings file layout. See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §1.

``parse`` checks the *shape*. A malformed document is a bug in the sender, so
it is refused outright (400) with a reason. Whether the *results* make sense
(two opponents in one round, a winner who scored less) is the validator's
question, answered by the dry run, and reported back as a problem the director
can fix.
"""

import re
from dataclasses import dataclass
from datetime import date

from coco_ratings.identity import canonical_player_number

SCHEMA = "coco.submission/1"
TOURNAMENT_ID = re.compile(r"^t_[0-9a-z]{8}$")
DIVISION_ID = re.compile(r"^d_[0-9a-z]{8}$")
# The bye's number on both sides of the boundary (PLAN_UNPLAYED_GAMES.md).
BYE = "BYE"
# A Baxter guest: a player cocodb has not numbered yet. Resolved at sign-off.
GUEST = re.compile(r"^T-\d+$")


class SubmissionError(ValueError):
    """The document is not a well-formed ``coco.submission/1``."""


@dataclass(frozen=True)
class Entrant:
    number: str  # canonical, or a T- guest
    name: str
    rating: int
    rating_source: str

    @property
    def is_guest(self):
        return bool(GUEST.match(self.number))


@dataclass(frozen=True)
class Game:
    round: int
    winner: str  # number, or BYE
    winner_score: int
    loser: str
    loser_score: int
    winner_started: bool


@dataclass(frozen=True)
class Division:
    public_id: str
    name: str
    digest: str
    entrants: tuple
    games: tuple


@dataclass(frozen=True)
class Submission:
    tournament_id: str
    name: str
    location: str
    start_date: date
    end_date: date | None
    director: str
    divisions: tuple

    @property
    def rating_date(self):
        """The date the tournament is rated on: its **last day**.

        It is the ``Date`` column of data/tournaments.csv, which is also the
        date deviations are aged to, so Baxter's live projection ages to the
        same day (its ``end_date``, else ``start_date``) and the two agree.
        """
        return self.end_date or self.start_date

    @property
    def guests(self):
        """Every distinct guest, by number, with the name Baxter knows."""
        seen = {}
        for d in self.divisions:
            for e in d.entrants:
                if e.is_guest:
                    seen.setdefault(e.number, e.name)
        return seen


def _number(value, where):
    if not isinstance(value, str) or not value.strip():
        raise SubmissionError(f"{where}: a player number is required")
    value = value.strip()
    if value.upper() == BYE:
        return BYE
    if GUEST.match(value):
        return value
    if not value.isdigit():
        raise SubmissionError(
            f"{where}: {value!r} is not a CoCo player number (digits) or a guest "
            f"number (T- and digits)"
        )
    return canonical_player_number(value)


def _int(value, where):
    if isinstance(value, bool) or not isinstance(value, int):
        raise SubmissionError(f"{where}: expected a whole number, got {value!r}")
    return value


def _date(value, where):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise SubmissionError(f"{where}: {value!r} is not a yyyy-mm-dd date") from None


def parse(doc) -> Submission:
    """A validated :class:`Submission`, or :class:`SubmissionError`."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise SubmissionError(f"expected a {SCHEMA} document")
    source = doc.get("source") or {}
    if source.get("system") != "baxter":
        raise SubmissionError("source.system must be 'baxter'")
    tid = source.get("tournament")
    if not isinstance(tid, str) or not TOURNAMENT_ID.match(tid):
        raise SubmissionError(f"source.tournament {tid!r} is not a Baxter tournament id")

    t = doc.get("tournament")
    if not isinstance(t, dict):
        raise SubmissionError("tournament is required")
    name = (t.get("name") or "").strip()
    if not name:
        raise SubmissionError("tournament.name is required")
    start = _date(t.get("start_date"), "tournament.start_date")
    end = _date(t["end_date"], "tournament.end_date") if t.get("end_date") else None

    raw_divisions = doc.get("divisions")
    if not isinstance(raw_divisions, list) or not raw_divisions:
        raise SubmissionError("at least one division is required")
    divisions, ids = [], set()
    for i, d in enumerate(raw_divisions):
        # Worded for the director, who reads these in Baxter: names, not paths.
        where = f"division {i + 1}"
        if not isinstance(d, dict):
            raise SubmissionError(f"{where}: expected an object")
        where = (d.get("name") or "").strip() or where
        pid = d.get("division")
        if not isinstance(pid, str) or not DIVISION_ID.match(pid):
            raise SubmissionError(f"{where}: {pid!r} is not a Baxter division id")
        if pid in ids:
            raise SubmissionError(f"{where}: division {pid} appears twice")
        ids.add(pid)
        divisions.append(_division(d, pid, where))

    return Submission(
        tournament_id=tid,
        name=name,
        location=(t.get("location") or "").strip(),
        start_date=start,
        end_date=end,
        director=(t.get("director") or "").strip(),
        divisions=tuple(divisions),
    )


def _division(d, pid, where):
    entrants, numbers = [], set()
    for j, e in enumerate(d.get("entrants") or []):
        w = f"{where}: {(e.get('name') or '').strip() or f'entrant {j + 1}'}"
        number = _number(e.get("player_number"), w)
        if number == BYE:
            raise SubmissionError(f"{w}: the bye is not an entrant")
        if number in numbers:
            raise SubmissionError(f"{w}: {number} is entered twice")
        numbers.add(number)
        player_name = (e.get("name") or "").strip()
        if not player_name:
            raise SubmissionError(f"{w}: name is required")
        entrants.append(
            Entrant(
                number=number,
                name=player_name,
                rating=_int(e.get("rating", 0), f"{w}, rating"),
                rating_source=e.get("rating_source") or "",
            )
        )
    if not entrants:
        raise SubmissionError(f"{where}: no entrants")

    names = {e.number: e.name for e in entrants} | {BYE: "the bye"}
    games = []
    for g in d.get("games") or []:
        sides = " v ".join(
            names.get(str(g.get(k)).strip(), str(g.get(k))) for k in ("winner", "loser")
        )
        w = f"{where}: round {g.get('round', '?')}, {sides}"
        game = Game(
            round=_int(g.get("round"), f"{w}, round"),
            winner=_number(g.get("winner"), f"{w}, winner"),
            winner_score=_int(g.get("winner_score"), f"{w}, winner score"),
            loser=_number(g.get("loser"), f"{w}, loser"),
            loser_score=_int(g.get("loser_score"), f"{w}, loser score"),
            winner_started=bool(g.get("winner_started")),
        )
        for side in (game.winner, game.loser):
            if side != BYE and side not in numbers:
                raise SubmissionError(f"{w}: {side} is not an entrant of this division")
        if game.winner == BYE and game.loser == BYE:
            raise SubmissionError(f"{w}: the bye cannot play itself")
        games.append(game)
    if not games:
        raise SubmissionError(f"{where}: no games")

    return Division(
        public_id=pid,
        name=(d.get("name") or "").strip(),
        digest=d.get("digest") or "",
        entrants=tuple(entrants),
        games=tuple(games),
    )
