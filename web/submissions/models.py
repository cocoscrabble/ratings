"""Tournaments Baxter has submitted for rating, and what staff decided.

**Persistent, hand-decided data**, like ``players.PlayerDetails``: no file
reproduces a staff member's sign-off, so ``build_db`` never touches this and a
deploy never rebuilds it. That is why it lives in its own app rather than in
``ratings``, whose tables are a rebuildable projection of ``results/``.

See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §1–§2 and §5.
"""

from django.conf import settings
from django.db import models


class Submission(models.Model):
    AWAITING_SIGNOFF = "awaiting_signoff"
    REJECTED = "rejected"
    APPROVED = "approved"
    RATED = "rated"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"
    STATUSES = [
        (AWAITING_SIGNOFF, "Awaiting sign-off"),
        (REJECTED, "Returned to the director"),
        (APPROVED, "Approved"),
        (RATED, "Rated"),
        (WITHDRAWN, "Withdrawn"),
        (SUPERSEDED, "Superseded by a resubmission"),
    ]
    # A submission in one of these is finished with; Baxter stops polling it.
    FINAL = {REJECTED, RATED, WITHDRAWN, SUPERSEDED}

    received_at = models.DateTimeField(auto_now_add=True)
    # The Baxter tournament's public id (t_…), and who pressed Submit there.
    source_tournament = models.CharField(max_length=16, db_index=True)
    submitted_by = models.CharField(max_length=150, blank=True)
    # The coco.submission/1 document exactly as received.
    document = models.JSONField()
    # sha256 of the canonical document: re-posting the same thing returns the
    # existing submission instead of queueing a duplicate.
    document_sha256 = models.CharField(max_length=64, unique=True)
    # An earlier submission of the same tournament this one corrects.
    supersedes = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="superseded_by",
    )

    status = models.CharField(max_length=20, choices=STATUSES, default=AWAITING_SIGNOFF)

    # Staff decisions, filled in on the sign-off page:
    #   {"guests": {"T-7": "new" | "0123"},
    #    "filenames": {"d_…": "nacc2026-d1"},
    #    "order": {"d_…": "1"}}
    decisions = models.JSONField(default=dict, blank=True)
    # The numbers given to guests decided "new", reserved when approved so two
    # submissions in flight cannot both take the next number: {"T-7": "0266"}.
    reserved_numbers = models.JSONField(default=dict, blank=True)

    # The latest dry run (dryrun.py): {"ok", "problems", "director_problems",
    # "preview", "questions", "ran_at"}. Rerun whenever decisions change.
    dry_run = models.JSONField(default=dict, blank=True)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # Why staff returned it, shown to the director in Baxter.
    reject_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-received_at"]

    def __str__(self):
        name = (self.document.get("tournament") or {}).get("name", "?")
        return f"{name} ({self.get_status_display()})"

    @property
    def id_map(self):
        """``{"T-7": "0266"}``: each guest's final number, once approved.

        Only from approval on: before that a decision is a draft, and Baxter
        renumbers its guests the moment it sees a mapping.
        """
        if self.status not in (self.APPROVED, self.RATED):
            return {}
        guests = self.decisions.get("guests", {})
        return {
            guest: self.reserved_numbers.get(guest) if choice == "new" else choice
            for guest, choice in guests.items()
        }
