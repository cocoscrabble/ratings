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

import csv
import io
import re
import zipfile

from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.decorators import staff_required
from coco_ratings import paths
from coco_ratings.identity import canonical_player_number

from submissions.document import parse
from submissions.dryrun import dry_run, next_numbers, numbers_in_use, prepare
from submissions.models import Submission

FILENAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def refresh_rated(submissions):
    """Mark approved submissions rated once the deployed build carries them.

    Rated means every division's filename is in the ratings projection, linked
    to that division (its ``source``). Deployed state is the only evidence:
    nothing tells cocodb when a commit merged, and it does not need telling.
    """
    from ratings.models import Tournament

    for s in submissions:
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
        if wanted and found == wanted:
            s.status = Submission.RATED
            s.save(update_fields=["status"])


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
    for division in parsed.divisions:
        fn = request.POST.get(f"filename-{division.public_id}", "").strip()
        if fn:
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
    return {"guests": guests, "filenames": filenames, "order": order}, errors


def _all_guests_decided(submission):
    parsed = parse(submission.document)
    return set(parsed.guests) <= set(submission.decisions.get("guests", {}))


@staff_required
def manage_submission(request, pk):
    submission = get_object_or_404(Submission, pk=pk)
    refresh_rated([submission])
    waiting = submission.status == Submission.AWAITING_SIGNOFF

    if request.method == "POST":
        if not waiting:
            messages.error(request, "This submission is no longer awaiting sign-off.")
            return redirect("manage_submission", pk=pk)
        action = request.POST.get("action")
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
        new = [g for g, c in submission.decisions["guests"].items() if c == "new"]
        reserved = dict(
            zip(new, next_numbers(len(new), numbers_in_use(exclude=submission)))
        )
        submission.reserved_numbers = reserved
        outcome, _ = dry_run(submission)
        if not outcome["ok"]:
            submission.reserved_numbers = {}
            submission.save()
            messages.error(request, "The dry run with these choices has problems; not approved.")
            return redirect("manage_submission", pk=submission.pk)
        submission.status = Submission.APPROVED
        submission.reviewed_by = request.user
        submission.reviewed_at = timezone.now()
        submission.save()
    messages.success(
        request,
        "Approved. Download the files and commit them to the ratings repository.",
    )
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

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, content in rendered.files.items():
            z.writestr(rel, content)
        for name, rows in (
            ("tournaments.csv", rendered.tournament_rows),
            ("sources.csv", rendered.source_rows),
            ("players.csv", rendered.player_rows),
        ):
            path = paths.DATA_DIR / name
            text = path.read_text(encoding="utf-8") if path.exists() else "Filename,Source\n"
            out = io.StringIO()
            out.write(text)
            if rows:
                _append_to(out, rows)
            z.writestr(f"data/{name}", out.getvalue())
    response = HttpResponse(buffer.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = (
        f'attachment; filename="submission-{submission.pk}.zip"'
    )
    return response


def _append_to(out, rows):
    text = out.getvalue()
    if text and not text.endswith("\n"):
        out.write("\n")
    csv.writer(out, lineterminator="\n").writerows(rows)

