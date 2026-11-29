"""Tell Baxter the official ratings changed, so it syncs now, not within the hour.

Run after every cocodb deploy (``app.json`` postdeploy → ``notify_baxter``):
that is when a newly committed tournament, or a re-rating, becomes visible in
the ``coco.ratings/1`` feed. Postdeploy rather than the release phase because
the release phase runs *before* the new container takes traffic, and Baxter,
told then, would fetch the old feed.

Baxter is pinged only when the feed differs from what it was last told about
(compared by the feed's own ETag), so a deploy that changed no rating does not
ping. A failure never fails the deploy: it is recorded, and Baxter's hourly
sync catches up anyway. See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §4.
"""

import json
import urllib.error
import urllib.request

from django.conf import settings

from ratings.documents import etag
from ratings.feed import build_ratings_feed
from submissions.models import BaxterNotification

TIMEOUT = 60  # Baxter runs the whole sync before answering


def notify_baxter(force=False):
    """Ping Baxter if the feed changed. Returns a one-line account."""
    if not (settings.BAXTER_SYNC_URL and settings.SYNC_TRIGGER_TOKEN):
        return "Not configured (BAXTER_SYNC_URL, SYNC_TRIGGER_TOKEN); Baxter syncs hourly."
    current = etag(build_ratings_feed())
    last = BaxterNotification.objects.filter(ok=True).first()
    if last is not None and last.feed_etag == current and not force:
        return "The ratings feed is unchanged since Baxter was last told; not pinging."

    request = urllib.request.Request(
        settings.BAXTER_SYNC_URL,
        data=json.dumps({"reason": "ratings feed changed", "feed_etag": current}).encode(),
        headers={
            "Authorization": f"Bearer {settings.SYNC_TRIGGER_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    record = BaxterNotification(feed_etag=current)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            answer = json.loads(response.read() or b"{}")
        record.ok = True
        record.detail = answer.get("summary", "")
    except urllib.error.HTTPError as exc:
        record.detail = f"Baxter answered {exc.code} {exc.reason}."
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        record.detail = f"Could not reach Baxter: {getattr(exc, 'reason', exc)}."
    record.save()
    return ("Told Baxter: " if record.ok else "Failed: ") + record.detail
