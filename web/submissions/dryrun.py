"""Rate a submission in a scratch copy of the corpus, before anyone commits it.

Every mistake that used to surface as a failed CI run after a hand-made commit
surfaces here instead, at submission time: the rendered files are dropped into a
temporary copy of ``data/``, ``results/`` and ``milestone/``, the corpus checks
run, and the history is rated with this tournament appended. The result is the
problems and the official ratings it *would* produce.

The replay runs in a **subprocess** (``dryrun_worker``) pointed at the scratch
corpus by the ``COCO_*_DIR`` variables. ``coco_ratings`` binds its paths at
import time, so a subprocess is the one way to rate a different corpus without
touching the deployed one, and it keeps a broken submission's exception out of
the web process.

Guests are numbered here for the preview: a decided guest gets their decision
(or reservation), and an undecided one a *provisional* next number, flagged as
such, so the preview always shows the whole division.
"""

import csv
import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from coco_ratings import paths
from coco_ratings.identity import canonical_player_number
from coco_ratings.tournaments import TournamentDB

from players.models import Player
from submissions.document import parse
from submissions.render import render

# Name similarity at or above which an existing player is offered as a match
# for a guest. Generous on purpose: offering a wrong candidate costs a glance;
# missing a right one splits a career.
MATCH_CUTOFF = 0.6
WORKER_TIMEOUT = 120


def players_csv_numbers():
    """{canonical number: name} from data/players.csv: the engine's identity."""
    from coco_ratings.players import PlayerDB

    db = PlayerDB.read_csv(paths.PLAYERS_CSV)
    return {
        canonical_player_number(number): name for number, name in db.id_to_name.items()
    }


def identity():
    """{canonical number: name}: data/players.csv, then the players table.

    The file wins where both know a number, because it is what the validator
    compares results files against.
    """
    names = {p.player_number: p.name for p in Player.objects.all()}
    names.update(players_csv_numbers())
    return names


def numbers_in_use(exclude=None):
    """Every number taken or promised: identity plus outstanding reservations."""
    from submissions.models import Submission

    used = {n for n in identity() if n.isdigit()}
    open_ = Submission.objects.filter(status=Submission.APPROVED)
    if exclude is not None:
        open_ = open_.exclude(pk=exclude.pk)
    for s in open_:
        used.update(s.reserved_numbers.values())
    return used


def next_numbers(count, used):
    """``count`` fresh canonical numbers above everything in ``used``."""
    top = max((int(n) for n in used if n.isdigit()), default=0)
    return [f"{top + i:04d}" for i in range(1, count + 1)]


def assign_numbers(submission, parsed):
    """(entrant number -> final number, {guest: provisional number})."""
    guests = submission.decisions.get("guests", {})
    numbers, provisional = {}, {}
    undecided = []
    for d in parsed.divisions:
        for e in d.entrants:
            if not e.is_guest:
                numbers[e.number] = e.number
                continue
            choice = guests.get(e.number)
            if choice == "new" and e.number in submission.reserved_numbers:
                numbers[e.number] = submission.reserved_numbers[e.number]
            elif choice and choice != "new":
                numbers[e.number] = choice
            elif e.number not in undecided:
                undecided.append(e.number)
    for guest, number in zip(
        undecided, next_numbers(len(undecided), numbers_in_use(exclude=submission))
    ):
        numbers[guest] = number
        provisional[guest] = number
    return numbers, provisional


def guest_candidates(name, names, limit=5):
    """Existing players whose names resemble ``name``, best first."""
    scored = [
        (difflib.SequenceMatcher(None, name.casefold(), other.casefold()).ratio(),
         number, other)
        for number, other in names.items()
        if number.isdigit()
    ]
    scored = [s for s in scored if s[0] >= MATCH_CUTOFF]
    scored.sort(key=lambda s: (-s[0], s[2]))
    return [
        {"number": number, "name": other, "similarity": round(score, 2)}
        for score, number, other in scored[:limit]
    ]


def _same_day(parsed, rendered_filenames):
    """Already-listed tournaments on this submission's date: the order question."""
    day = parsed.start_date.isoformat()
    return [
        {"filename": t.filename, "name": t.fancy_name, "division": t.division}
        for t in TournamentDB.read_csv().tournaments
        if t.filename and t.date == day and t.filename not in rendered_filenames
    ]


def _scratch_corpus(root, rendered):
    """Copy the live corpus under ``root`` and lay the submission over it."""
    for name, source in (
        ("data", paths.DATA_DIR),
        ("results", paths.RESULTS_DIR),
        ("milestone", paths.MILESTONE_DIR),
    ):
        shutil.copytree(source, root / name)
    for rel, content in rendered.files.items():
        (root / rel).write_text(content, encoding="utf-8")
    _append(root / "data" / "tournaments.csv", rendered.tournament_rows)
    sources = root / "data" / "sources.csv"
    if not sources.exists():
        sources.write_text("Filename,Source\n")
    _append(sources, rendered.source_rows)
    _append(root / "data" / "players.csv", rendered.player_rows)


def _append(path, rows):
    if not rows:
        return
    text = path.read_text(encoding="utf-8")
    with open(path, "a", newline="", encoding="utf-8") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        csv.writer(f, lineterminator="\n").writerows(rows)


def _run_worker(root, filenames):
    env = {
        **os.environ,
        "COCO_DATA_DIR": str(root / "data"),
        "COCO_RESULTS_DIR": str(root / "results"),
        "COCO_MILESTONE_DIR": str(root / "milestone"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "submissions.dryrun_worker", json.dumps(filenames)],
        cwd=settings.BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=WORKER_TIMEOUT,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["no output"]
        return {"problems": [f"the dry run crashed: {tail[0]}"], "preview": {}}
    return json.loads(proc.stdout.strip().splitlines()[-1])


def prepare(submission):
    """``(parsed, names, numbers, provisional, rendered)`` for ``submission``.

    The one place a submission becomes files, so the dry run and the download
    staff commit can never render it differently.
    """
    parsed = parse(submission.document)
    names = identity()
    numbers, provisional = assign_numbers(submission, parsed)
    listed = set(players_csv_numbers())
    taken = {t.filename for t in TournamentDB.read_csv().tournaments if t.filename}
    rendered = render(parsed, submission.decisions, numbers, names, listed, taken)
    return parsed, names, numbers, provisional, rendered


def dry_run(submission):
    """Render, check and rate ``submission``; store and return the outcome."""
    parsed, names, numbers, provisional, rendered = prepare(submission)

    unknown = sorted(
        {n for n in numbers.values() if n.isdigit() and n not in names}
        - set(provisional.values())
        - set(submission.reserved_numbers.values())
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _scratch_corpus(root, rendered)
        outcome = _run_worker(root, list(rendered.filenames.values()))

    problems = list(outcome["problems"])
    problems += [f"player number {n} is not a CoCo player" for n in unknown]
    new_files = tuple(f"{fn}-results" for fn in rendered.filenames.values())
    director = [p for p in problems if any(f in p for f in new_files)]

    submission.dry_run = {
        "ok": not problems,
        "problems": problems,
        # The subset that is about the games themselves: the director's to fix.
        "director_problems": director,
        "preview": outcome["preview"],
        "filenames": rendered.filenames,
        "provisional": provisional,
        "questions": {
            "guests": [
                {
                    "guest": guest,
                    "name": guest_name,
                    "candidates": guest_candidates(guest_name, names),
                }
                for guest, guest_name in parsed.guests.items()
            ],
            "same_day": _same_day(parsed, set(rendered.filenames.values())),
        },
        "ran_at": timezone.now().isoformat(),
    }
    return submission.dry_run, rendered
