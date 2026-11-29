"""Move approved submissions through the repository. Run by app.json's cron."""

from django.core.management.base import BaseCommand

from submissions.flow import advance
from submissions.manage_views import refresh_rated
from submissions.models import Submission


class Command(BaseCommand):
    help = "Propose, watch and rebuild the pull requests for approved submissions."

    def handle(self, *args, **options):
        refresh_rated(Submission.objects.filter(status__in=(Submission.APPROVED, Submission.RATED)))
        for line in advance() or ["Nothing to do."]:
            self.stdout.write(line)
