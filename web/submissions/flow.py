"""Approved submissions on their way into the repository, one at a time.

After sign-off nothing is manual (../baxter/plans/PLAN_RATINGS_INTERCHANGE.md
§2): ``advance`` takes the oldest approved submission without a change, builds
its files **against the repository's current main** (never this image's copy,
which may be behind a hand commit), and proposes them as one auto-merging PR.
Then it watches:

- **merged**: noted; the submission becomes *rated* once the deployed build
  carries it (``manage_views.refresh_rated``), exactly as before;
- **dirty** (main moved under it): rebuilt on the new head, automatically;
- **failing** (a required check failed) or **closed** on GitHub: *needs
  attention*, with the check's output, for staff to retry or withdraw.

**One open change at a time.** Two PRs would both edit tournaments.csv and
conflict; at a handful of tournaments a month, serialising costs nothing. A
lock on every approved submission keeps two runs (the cron, a page view, an
approval) from proposing at once.

Run by ``manage.py advance_submissions`` (a cron entry in app.json), and after
each approval and on the sign-off pages so staff see progress without waiting.
"""

import csv
import io

from django.conf import settings
from django.db import transaction
from django.urls import reverse

from coco_ratings import paths
from coco_ratings.milestone import Milestone

from submissions.dryrun import prepare
from submissions.models import Submission
from submissions.repo import CLOSED, DIRTY, FAILING, MERGED, RepoError, configured_writer

DATA_FILES = ("tournaments.csv", "sources.csv", "players.csv")


def _append(text, rows, header=None):
    if not text and header:
        text = header + "\n"
    if not rows:
        return text
    out = io.StringIO()
    out.write(text)
    if text and not text.endswith("\n"):
        out.write("\n")
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def _rows(text):
    return list(csv.reader(io.StringIO(text or "")))


def files_for(writer, submission):
    """The submission's files, laid over the repository's current main.

    Rows already on main (this is a rebuild after a partial earlier attempt,
    or someone committed part of it by hand) are not added twice.
    """
    _, _, _, _, rendered = prepare(submission)
    files = dict(rendered.files)

    current = {name: writer.read_file(f"data/{name}") or "" for name in DATA_FILES}
    listed = {r[5] for r in _rows(current["tournaments.csv"])[1:] if len(r) > 5}
    linked = {r[0] for r in _rows(current["sources.csv"])[1:] if r}
    numbers = {r[1].strip() for r in _rows(current["players.csv"])[1:] if len(r) > 1}

    files["data/tournaments.csv"] = _append(
        current["tournaments.csv"], [r for r in rendered.tournament_rows if r[5] not in listed]
    )
    files["data/sources.csv"] = _append(
        current["sources.csv"],
        [r for r in rendered.source_rows if r[0] not in linked],
        header="Filename,Source",
    )
    files["data/players.csv"] = _append(
        current["players.csv"], [r for r in rendered.player_rows if r[1] not in numbers]
    )
    return files


def _link(submission):
    return f"{settings.SITE_URL}{reverse('manage_submission', args=[submission.pk])}"


def _title(submission, verb="Rate"):
    t = submission.document.get("tournament", {})
    return f"{verb} {t.get('name', '?')} ({t.get('start_date', '?')})"


def _body(submission):
    who = submission.reviewed_by.username if submission.reviewed_by else "staff"
    names = ", ".join(submission.dry_run.get("filenames", {}).values())
    return (
        f"Submitted from Baxter by {submission.submitted_by or 'a director'}; "
        f"signed off in cocodb by {who}.\n\n"
        f"Tournaments: {names}\n\n"
        f"Sign-off page: {_link(submission)}\n\n"
        "Opened by the coco-ratings app; it merges itself when the test check "
        "passes. Problems are handled on the sign-off page."
    )


def _propose(writer, submission):
    change = writer.propose_change(
        branch=f"submission/{submission.pk}",
        files=files_for(writer, submission),
        title=_title(submission),
        body=_body(submission),
        auto_merge=True,
    )
    submission.pr_number = change.number
    submission.pr_url = change.url
    submission.attention = ""
    submission.status = Submission.APPROVED
    submission.save()


def _needs_attention(submission, why):
    submission.status = Submission.NEEDS_ATTENTION
    submission.attention = why
    submission.save()


def advance(writer=None):
    """Move the queue along. Returns a line per thing it did."""
    writer = writer or configured_writer()
    if writer is None:
        return []
    done = []
    with transaction.atomic():
        active = list(
            Submission.objects.select_for_update()
            .filter(status__in=(Submission.APPROVED, Submission.RATED))
            .order_by("reviewed_at", "pk")
        )
        try:
            # 1. Watch the change in flight, if any.
            in_flight = [s for s in active if s.pr_number and not s.merged_sha
                         and s.status == Submission.APPROVED]
            for s in in_flight:
                state = writer.change_state(s.pr_number)
                if state.kind == MERGED:
                    s.merged_sha = state.merged_sha
                    s.save()
                    done.append(f"#{s.pk} merged")
                elif state.kind == DIRTY:
                    _propose(writer, s)
                    done.append(f"#{s.pk} rebuilt on the new main")
                elif state.kind == FAILING:
                    _needs_attention(s, state.detail)
                    done.append(f"#{s.pk} needs attention: a check failed")
                elif state.kind == CLOSED:
                    _needs_attention(s, "The pull request was closed without merging.")
                    done.append(f"#{s.pk} needs attention: closed on GitHub")

            # 2. Withdrawals in flight.
            for s in active:
                if s.withdraw_pr_number and s.status == Submission.RATED:
                    state = writer.change_state(s.withdraw_pr_number)
                    if state.kind in (FAILING, CLOSED):
                        _needs_attention(s, "Withdrawing it did not merge.\n" + state.detail)
                        done.append(f"#{s.pk} withdrawal needs attention")

            # 3. Start the next one, if nothing is in flight.
            if not any(
                s.pr_number and not s.merged_sha and s.status == Submission.APPROVED
                for s in active
            ):
                waiting = [s for s in active
                           if s.status == Submission.APPROVED and not s.pr_number]
                if waiting:
                    _propose(writer, waiting[0])
                    done.append(f"#{waiting[0].pk} proposed: {waiting[0].pr_url}")
        except RepoError as exc:
            done.append(f"GitHub: {exc}")
    return done


def retry(submission, writer=None):
    """Rebuild a submission that needs attention on the current main."""
    writer = writer or configured_writer()
    if writer is None:
        raise RepoError("No GitHub App is configured.")
    with transaction.atomic():
        _propose(writer, submission)


def withdraw(submission, writer=None):
    """Propose taking a rated submission out of the corpus again.

    Its results and ratings files go, and its rows in tournaments.csv and
    sources.csv. New players keep their numbers: an identity once given is not
    taken back. Refused for a frozen tournament, whose removal is a milestone
    amendment (phase 5), not a revert.
    """
    writer = writer or configured_writer()
    if writer is None:
        raise RepoError("No GitHub App is configured.")
    filenames = set(submission.dry_run.get("filenames", {}).values())
    milestone = Milestone.load(paths.MILESTONE_DIR)
    frozen = filenames & set(milestone.frozen_filenames if milestone else [])
    if frozen:
        raise RepoError(
            f"{', '.join(sorted(frozen))} is frozen in the rating milestone, so it "
            f"cannot simply be removed; that takes a milestone amendment."
        )
    files = {}
    for fn in filenames:
        for kind in ("results", "ratings"):
            if writer.read_file(f"results/{fn}-{kind}.csv") is not None:
                files[f"results/{fn}-{kind}.csv"] = None
    for name, column in (("tournaments.csv", 5), ("sources.csv", 0)):
        # Line by line, keeping every other line byte for byte: re-writing the
        # file through csv would re-quote rows nobody meant to touch.
        text = writer.read_file(f"data/{name}") or ""
        kept = []
        for line in text.splitlines(keepends=True):
            row = next(csv.reader([line]), [])
            if len(row) > column and row[column].strip() in filenames:
                continue
            kept.append(line)
        files[f"data/{name}"] = "".join(kept)
    change = writer.propose_change(
        branch=f"withdraw/{submission.pk}",
        files=files,
        title=_title(submission, verb="Withdraw"),
        body=f"Withdrawn by staff in cocodb.\n\nSign-off page: {_link(submission)}",
        auto_merge=True,
    )
    submission.withdraw_pr_number = change.number
    submission.withdraw_pr_url = change.url
    submission.save()
    return change
