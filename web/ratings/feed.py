"""The ``coco.ratings/1`` document: every rated tournament's official results.

The other half of the roster. The roster says where each player stands *now*;
this says what each tournament did to them, which is what Baxter needs to show
the official before/after ratings of its own divisions instead of its
non-binding projection. See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §4.

The whole feed, every time, with no pagination and no per-row modified time.
It is a few thousand rows. More to the point, nothing here *has* a meaningful
modified time: ``build_db`` truncates and rebuilds the projection on every
deploy, and a late addition or an amendment can re-rate every tournament after
it. So the reader diffs what it holds against what arrives, and the view sends
an ETag so an unchanged poll costs a 304.

As with the roster, every field is named here on purpose rather than by
serializing a model, and **nothing from PlayerDetails may appear**.
"""

import hashlib
from datetime import UTC

from django.utils import timezone

from coco_ratings import paths

from ratings.documents import serialize
from ratings.models import Tournament

SCHEMA = "coco.ratings/1"

# The fields of one player's result, in order. A test pins this set, so adding
# a field is a deliberate act.
RESULT_FIELDS = (
    "player_number",
    "name",
    "old_rating",
    "new_rating",
    "old_deviation",
    "new_deviation",
    "games",
    "wins",
    "losses",
    "spread",
    "performance",
)


def results_sha256(filename, results_dir=None) -> str | None:
    """sha256 of the tournament's results file as deployed, or None if absent.

    This is how a submitter tells *its* version of a tournament from an older
    or hand-edited one: a submission is rated once the feed carries its
    filename at the sha256 of the file it produced.
    """
    results_dir = results_dir or paths.RESULTS_DIR
    for ext in ("csv", "tsv"):
        path = results_dir / f"{filename}-results.{ext}"
        if path.exists():
            return hashlib.sha256(path.read_bytes()).hexdigest()
    return None


def _result_row(result) -> dict:
    return {
        "player_number": result.player.player_number,
        "name": result.player.name,
        "old_rating": result.old_rating,
        "new_rating": result.new_rating,
        "old_deviation": result.old_deviation,
        "new_deviation": result.new_deviation,
        "games": result.games,
        "wins": result.wins,
        "losses": result.losses,
        "spread": result.spread,
        "performance": result.performance,
    }


def _tournament_row(tournament, results_dir=None) -> dict:
    results = sorted(
        tournament.results.all(), key=lambda r: r.player.player_number
    )
    return {
        "filename": tournament.filename,
        "name": tournament.fancy_name,
        "division": tournament.division,
        "city": tournament.city,
        "date": tournament.date.isoformat(),
        "order": tournament.order,
        "source": tournament.source,
        "results_sha256": results_sha256(tournament.filename, results_dir),
        "results": [_result_row(r) for r in results],
    }


def build_ratings_feed(generated_at=None, results_dir=None) -> dict:
    """Every tournament in rating order, each with its players' results.

    Ordered by rating order (the model's ``date, order, filename``) and, within
    a tournament, by player number, so two builds of the same corpus are
    byte-identical apart from ``generated_at``.
    """
    tournaments = Tournament.objects.prefetch_related("results__player")
    return {
        "schema": SCHEMA,
        "generated_at": (generated_at or timezone.now())
        .astimezone(UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tournaments": [_tournament_row(t, results_dir) for t in tournaments],
    }


def ratings_feed_json(generated_at=None) -> str:
    return serialize(build_ratings_feed(generated_at))
