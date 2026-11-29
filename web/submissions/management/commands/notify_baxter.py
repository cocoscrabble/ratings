"""Tell Baxter the official ratings changed. Run by app.json's postdeploy."""

from django.core.management.base import BaseCommand

from submissions.notify import notify_baxter


class Command(BaseCommand):
    help = "Ping Baxter to sync now if the official-ratings feed changed."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force", action="store_true", help="Ping even if the feed is unchanged."
        )

    def handle(self, *args, **options):
        # Never a non-zero exit: a deploy must not fail because Baxter was down.
        self.stdout.write(notify_baxter(force=options["force"]))
