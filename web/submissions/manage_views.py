"""The sign-off: one staff decision per submission, in cocodb, never GitHub.

``/manage/submissions/<id>/`` puts every decision on one page: is this a real
event, who each guest is (an existing player or a new number), the filename,
the order against other tournaments that day, and a preview of the official
ratings recomputed with those choices. **Approve** is offered only when every
guest is decided and the dry run with the decisions passes the same checks CI
runs. See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §2.

In this phase approval hands staff the files to commit (``submission_files``);
phase 4 replaces that with a pull request the bot opens and merges.
"""

import io
import re
import zipfile

from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.decorators import staff_required
from coco_ratings.identity import canonical_player_number

from submissions.document import parse
from submissions.dryrun import dry_run, next_numbers, numbers_in_use, prepare
from submissions.flow import advance, retry, withdraw
from submissions.models import Submission
from submissions.overlay import deployed_reader, overlay, results_files, sha256
from submissions.repo import RepoError, configured_writer

FILENAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def refresh_rated(submissions):
    """Mark approved submissions rated once the deployed build carries them.

    Rated means every division's filename is in the ratings projection, linked
    to that division (its ``source``), and, when the approval recorded them,
    that each deployed results file has the content approved
    (``expected_sha256``). The content test is what a correction needs: its
    filename was deployed all along. Deployed state is the only evidence:
    nothing tells cocodb when a commit merged, and it does not need telling.

    A rated correction supersedes what it corrected.
    """
    from ratings.feed import results_sha256
    from ratings.models import Tournament

    for s in submissions:
        if s.status == Submission.RATED and s.withdraw_pr_number:
            # Withdrawn once the deployed build no longer carries any of it.
            names = list(s.dry_run.get("filenames", {}).values())
            if not Tournament.objects.filter(filename__in=names).exists():
                s.status = Submission.WITHDRAWN
                s.save(update_fields=["status"])
            continue
        if s.status != Submission.APPROVED:
            continue
        wanted = {
            filename: f"baxter:{division}"
            for division, filename in s.dry_run.get("filenames", {}).items()
        }
        found = dict(
            Tournament.objects.filter(filename__in=wanted).values_list(
                "filename", "source"
            )
        )
        if not wanted or found != wanted:
            continue
        if s.expected_sha256 and any(
            results_sha256(fn) != digest for fn, digest in s.expected_sha256.items()
        ):
            continue
        s.status = Submission.RATED
        s.save(update_fields=["status"])
        earlier = s.supersedes
        while earlier is not None:
            if earlier.status in (
                Submission.APPROVED, Submission.RATED, Submission.NEEDS_ATTENTION
            ):
                earlier.status = Submission.SUPERSEDED
                earlier.save(update_fields=["status"])
            earlier = earlier.supersedes


@staff_required
def manage_submissions(request):
    submissions = list(Submission.objects.all()[:200])
    refresh_rated(submissions)
    return render(
        request,
        "submissions/manage_submissions.html",
        {
            "submissions": submissions,
            "waiting": sum(s.status == Submission.AWAITING_SIGNOFF for s in submissions),
        },
    )


def _decisions_from(request, submission):
    """The decisions in the posted form, validated. Returns (decisions, errors)."""
    parsed = parse(submission.document)
    errors = []
    guests = {}
    for guest in parsed.guests:
        choice = request.POST.get(f"guest-{guest}", "").strip()
        if choice == "other":
            choice = request.POST.get(f"guest-{guest}-number", "").strip()
        if not choice:
            continue
        if choice != "new":
            if not choice.isdigit():
                errors.append(f"{guest}: {choice!r} is not a player number")
                continue
            choice = canonical_player_number(choice)
            # One person cannot be two entrants: a guest mapped onto someone
            # already entered in the same division would play themselves.
            for d in parsed.divisions:
                numbers = {e.number for e in d.entrants}
                if guest in numbers and choice in numbers:
                    errors.append(
                        f"{guest} ({parsed.guests[guest]}) cannot be {choice}: "
                        f"{choice} is already entered in {d.name or 'this division'}"
                    )
        guests[guest] = choice

    filenames, order = {}, {}
    if submission.is_correction:
        # A correction replaces the files it corrects: same names, always.
        filenames = dict(submission.decisions.get("filenames", {}))
    for division in parsed.divisions:
        fn = request.POST.get(f"filename-{division.public_id}", "").strip()
        if fn and not submission.is_correction:
            if not FILENAME.match(fn):
                errors.append(
                    f"{division.name}: filename {fn!r} may only use lowercase letters, "
                    f"digits and hyphens"
                )
            filenames[division.public_id] = fn
        o = request.POST.get(f"order-{division.public_id}", "").strip()
        if o:
            if not o.isdigit():
                errors.append(f"{division.name}: order {o!r} is not a whole number")
            order[division.public_id] = o
    decisions = {"guests": guests, "filenames": filenames, "order": order}
    amendment = request.POST.get("amendment", "").strip()
    if amendment or submission.decisions.get("amendment"):
        decisions["amendment"] = amendment
    return decisions, errors


def game_changes(before_doc, after_doc, renumbered=None):
    """What a correction changes: {division name: [lines]}.

    Games are matched by round and the two players; a match with different
    scores is a change, an unmatched one an addition or a removal.
    ``renumbered`` is the earlier submission's id map: its guests come back
    under their new numbers, and are the same players.
    """
    def games(doc, renumbered):
        n = (renumbered or {}).get
        out = {}
        for d in doc.get("divisions", []):
            names = {n(e["player_number"], e["player_number"]): e["name"]
                     for e in d.get("entrants", [])}
            names["BYE"] = "Bye"
            for g in d.get("games", []):
                winner, loser = n(g["winner"], g["winner"]), n(g["loser"], g["loser"])
                key = (g["round"], frozenset((winner, loser)))
                scores = {winner: g["winner_score"], loser: g["loser_score"]}
                out.setdefault(d["division"], (d.get("name", ""), {}, names))[1][key] = scores
        return out

    def show(key, scores, names):
        rnd, pair = key
        a, b = sorted(pair)
        return f"round {rnd}: {names.get(a, a)} {scores[a]} – {scores[b]} {names.get(b, b)}"

    before, after = games(before_doc, renumbered), games(after_doc, None)
    changes = {}
    for pid, (name, now, names) in after.items():
        _, then, old_names = before.get(pid, (name, {}, names))
        lines = []
        for key in sorted(set(then) | set(now), key=lambda k: (k[0], sorted(k[1]))):
            if key not in then:
                lines.append("added " + show(key, now[key], names))
            elif key not in now:
                lines.append("removed " + show(key, then[key], old_names))
            elif then[key] != now[key]:
                lines.append(
                    f"changed {show(key, then[key], old_names)} → "
                    f"{show(key, now[key], names).split(': ', 1)[1]}"
                )
        if lines:
            changes[name or pid] = lines
    return changes


def _all_guests_decided(submission):
    parsed = parse(submission.document)
    return set(parsed.guests) <= set(submission.decisions.get("guests", {}))


@staff_required
def manage_submission(request, pk):
    submission = get_object_or_404(Submission, pk=pk)
    refresh_rated([submission])
    waiting = submission.status == Submission.AWAITING_SIGNOFF

    if request.method == "POST":
        action = request.POST.get("action")
        if action in ("retry", "withdraw"):
            return _after_approval(request, submission, action)
        if not waiting:
            messages.error(request, "This submission is no longer awaiting sign-off.")
            return redirect("manage_submission", pk=pk)
        if action == "reject":
            return _reject(request, submission)
        decisions, errors = _decisions_from(request, submission)
        if errors:
            for e in errors:
                messages.error(request, e)
            return redirect("manage_submission", pk=pk)
        submission.decisions = decisions
        if action == "approve":
            return _approve(request, submission)
        dry_run(submission)
        submission.save()
        messages.success(request, "Saved, and the dry run was repeated with these choices.")
        return redirect("manage_submission", pk=pk)

    parsed = parse(submission.document)
    run = submission.dry_run
    guests = submission.decisions.get("guests", {})
    questions = {q["guest"]: q for q in run.get("questions", {}).get("guests", [])}
    guest_rows = []
    for guest, name in parsed.guests.items():
        choice = guests.get(guest, "")
        candidates = questions.get(guest, {}).get("candidates", [])
        guest_rows.append({
            "guest": guest,
            "name": name,
            "choice": choice,
            "candidates": candidates,
            "other": choice if choice not in ("", "new") and choice not in
            {c["number"] for c in candidates} else "",
            "provisional": run.get("provisional", {}).get(guest),
            "reserved": submission.reserved_numbers.get(guest),
        })
    divisions = [
        {
            "division": d,
            "filename": run.get("filenames", {}).get(d.public_id, ""),
            "order": submission.decisions.get("order", {}).get(d.public_id, ""),
            "preview": run.get("preview", {}).get(
                run.get("filenames", {}).get(d.public_id, ""), []
            ),
            "games": len(d.games),
        }
        for d in parsed.divisions
    ]
    return render(
        request,
        "submissions/manage_submission.html",
        {
            "submission": submission,
            "parsed": parsed,
            "guest_rows": guest_rows,
            "divisions": divisions,
            "same_day": run.get("questions", {}).get("same_day", []),
            "problems": run.get("problems", []),
            "waiting": waiting,
            # Not "every guest decided": a guest with no plausible match has
            # "new player" preselected, and the posted form is what approval
            # reads (and checks), so a Save first would be busywork.
            "can_approve": waiting and run.get("ok"),
            "automatic": configured_writer() is not None,
            "changes": game_changes(
                submission.supersedes.document,
                submission.document,
                submission.supersedes.id_map,
            )
            if submission.is_correction and submission.supersedes
            else {},
            "frozen": run.get("frozen", []),
            "ahead": Submission.objects.filter(
                status=Submission.APPROVED, reviewed_at__lt=submission.reviewed_at
            ).exclude(merged_sha__gt="").count()
            if submission.reviewed_at and not submission.pr_number
            else 0,
        },
    )


def _reject(request, submission):
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "Say why, so the director knows what to fix.")
        return redirect("manage_submission", pk=submission.pk)
    submission.status = Submission.REJECTED
    submission.reject_reason = reason
    submission.reviewed_by = request.user
    submission.reviewed_at = timezone.now()
    submission.save()
    messages.success(request, "Returned to the director.")
    return redirect("manage_submission", pk=submission.pk)


def _approve(request, submission):
    """Reserve numbers for new players, re-run with them, and approve if clean.

    Every open submission is locked while numbers are reserved, so two staff
    approving at once are serialised and cannot hand out the same number.
    """
    with transaction.atomic():
        list(
            Submission.objects.select_for_update().filter(
                status__in=(Submission.AWAITING_SIGNOFF, Submission.APPROVED)
            )
        )
        if not _all_guests_decided(submission):
            messages.error(request, "Decide every guest before approving.")
            return redirect("manage_submission", pk=submission.pk)
        # A guest keeps a number once given (a correction carries its
        # predecessor's); only guests without one get the next.
        new = [g for g, c in submission.decisions["guests"].items() if c == "new"]
        kept = {g: n for g, n in submission.reserved_numbers.items() if g in new}
        fresh = [g for g in new if g not in kept]
        submission.reserved_numbers = {
            **kept,
            **dict(zip(fresh, next_numbers(len(fresh), numbers_in_use(exclude=submission)))),
        }
        outcome, rendered = dry_run(submission)
        if outcome.get("frozen") and not submission.decisions.get("amendment"):
            messages.error(
                request,
                f"{', '.join(outcome['frozen'])} is frozen in the rating milestone: "
                f"give the reason for the amendment before approving.",
            )
            submission.save()
            return redirect("manage_submission", pk=submission.pk)
        if not outcome["ok"]:
            submission.reserved_numbers = {}
            submission.save()
            messages.error(request, "The dry run with these choices has problems; not approved.")
            return redirect("manage_submission", pk=submission.pk)
        submission.status = Submission.APPROVED
        submission.reviewed_by = request.user
        submission.reviewed_at = timezone.now()
        submission.expected_sha256 = {
            fn: sha256(text) for fn, text in results_files(rendered).items()
        }
        submission.save()
    if configured_writer() is None:
        messages.success(
            request,
            "Approved. Download the files and commit them to the ratings repository.",
        )
    else:
        for line in advance():
            if line.startswith("GitHub:"):
                messages.error(request, f"{line} It will be retried shortly.")
        messages.success(
            request,
            "Approved. It is being committed automatically and merges itself once "
            "the checks pass; this page follows it.",
        )
    return redirect("manage_submission", pk=submission.pk)


def _after_approval(request, submission, action):
    """Retry a submission that needs attention, or withdraw a rated one."""
    try:
        if action == "retry" and submission.status == Submission.NEEDS_ATTENTION:
            retry(submission)
            messages.success(request, "Rebuilt on the current main; it will merge once the checks pass.")
        elif action == "withdraw" and submission.status in (
            Submission.RATED, Submission.NEEDS_ATTENTION
        ):
            if submission.status == Submission.NEEDS_ATTENTION and submission.pr_number:
                # Never merged: closing its change is the whole withdrawal.
                configured_writer().close_change(submission.pr_number)
                submission.status = Submission.WITHDRAWN
                submission.save()
                messages.success(request, "Withdrawn; its pull request is closed.")
            else:
                withdraw(submission)
                messages.success(
                    request,
                    "Withdrawal proposed; it merges itself once the checks pass, and "
                    "the tournament leaves the ratings when that deploys.",
                )
        else:
            messages.error(request, "That is not possible in this submission's state.")
    except RepoError as exc:
        messages.error(request, str(exc))
    return redirect("manage_submission", pk=submission.pk)


@staff_required
def submission_files(request, pk):
    """The approved submission as files, laid out as in the repository.

    Unzip at the repo root and commit: the results and ratings files, plus the
    three data files with this submission's rows appended to the deployed
    versions. Phase 4 commits the same files itself.
    """
    submission = get_object_or_404(Submission, pk=pk)
    if submission.status not in (Submission.APPROVED, Submission.RATED):
        raise Http404("Only an approved submission has files.")
    _, _, _, _, rendered = prepare(submission)
    files = overlay(
        deployed_reader(), rendered, submission.decisions.get("amendment")
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, content in sorted(files.items()):
            z.writestr(rel, content)
    response = HttpResponse(buffer.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = (
        f'attachment; filename="submission-{submission.pk}.zip"'
    )
    return response
