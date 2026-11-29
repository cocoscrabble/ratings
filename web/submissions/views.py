"""The submission API: Baxter posts a tournament, then polls its status.

``POST /api/submissions/`` takes a ``coco.submission/1`` document on the write
token (``SUBMISSION_API_TOKEN``), dry-runs it, and answers at once with the
problems the director can fix and a preview of the official ratings.
``GET /api/submissions/<id>/`` is polled by Baxter's hourly sync, on the
roster's read token, for the outcome and, once approved, the guest id map.

Like the roster endpoint: csrf_exempt because these are token-authenticated
machine calls, 401 with ``WWW-Authenticate`` for a bad token, and an unset
token disables the endpoint rather than opening it.
"""

import hashlib
import json
import secrets

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from submissions.document import SubmissionError, parse
from submissions.dryrun import dry_run
from submissions.models import Submission


def _token_ok(request, expected) -> bool:
    if not expected:
        return False
    header = request.headers.get("Authorization", "")
    presented = header[len("Bearer "):] if header.startswith("Bearer ") else ""
    return bool(presented) and secrets.compare_digest(presented, expected)


def _unauthorized():
    return JsonResponse(
        {"error": "A valid token is required."},
        status=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def document_sha256(doc) -> str:
    """The identity of a document's content, key order aside."""
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def status_document(submission) -> dict:
    """What Baxter is told. Never PR urls or check output: those are staff's."""
    return {
        "id": submission.pk,
        "status": submission.status,
        "problems": submission.dry_run.get("director_problems", []),
        "reject_reason": submission.reject_reason,
        "id_map": submission.id_map,
    }


@csrf_exempt
@require_POST
def submit(request):
    if not _token_ok(request, settings.SUBMISSION_API_TOKEN):
        return _unauthorized()
    try:
        doc = json.loads(request.body)
        parsed = parse(doc)
    except (ValueError, SubmissionError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    sha = document_sha256(doc)
    existing = Submission.objects.filter(document_sha256=sha).first()
    if existing is not None:
        # The same document again (a retry after a timeout, say): the same
        # submission, not a second one in the queue.
        return JsonResponse(status_document(existing), status=200)

    with transaction.atomic():
        submission = Submission(
            source_tournament=parsed.tournament_id,
            submitted_by=str(doc.get("submitted_by") or "")[:150],
            document=doc,
            document_sha256=sha,
        )
        previous = (
            Submission.objects.select_for_update()
            .filter(
                source_tournament=parsed.tournament_id,
                status__in=(
                    Submission.AWAITING_SIGNOFF,
                    Submission.APPROVED,
                    Submission.NEEDS_ATTENTION,
                    Submission.RATED,
                ),
            )
            .order_by("-received_at")
            .first()
        )
        if previous is not None and previous.status == Submission.AWAITING_SIGNOFF:
            # Not yet signed off: simply replaced, so staff are only ever asked
            # about the latest version. Their draft decisions carry over.
            submission.supersedes = previous
            submission.decisions = previous.decisions
            submission.is_correction = previous.is_correction
            previous.status = Submission.SUPERSEDED
            previous.save(update_fields=["status"])
        elif previous is not None:
            # Already approved or rated: this is a *correction*. It keeps the
            # predecessor's filenames and order (its files are replaced, never
            # added a second time) and its guests' numbers. The predecessor is
            # superseded only once the correction is rated.
            submission.supersedes = previous
            submission.is_correction = True
            submission.decisions = {
                **previous.decisions,
                "filenames": previous.dry_run.get("filenames", {}),
                "amendment": str(doc.get("note") or "").strip(),
            }
            submission.reserved_numbers = previous.reserved_numbers
        dry_run(submission)
        submission.save()

    body = status_document(submission)
    body["preview"] = submission.dry_run.get("preview", {})
    return JsonResponse(body, status=201)


@csrf_exempt
@require_GET
def status(request, pk):
    if not _token_ok(request, settings.ROSTER_API_TOKEN):
        return _unauthorized()
    return JsonResponse(status_document(get_object_or_404(Submission, pk=pk)))
