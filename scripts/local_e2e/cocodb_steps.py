"""cocodb's side of `make local-e2e`, run inside cocodb's `manage.py shell`.

Run by run.py with the stack's cocodb environment; E2E_STEP names the step and
E2E_ARGS (JSON) its arguments. Prints one ``E2E: {json}`` line with the result.
Staff actions post the sign-off form through its own view, as the browser does.
"""

import json
import os

from django.test import Client, override_settings
from django.urls import reverse

from accounts.models import User
from submissions.document import parse
from submissions.manage_views import game_changes
from submissions.models import Submission

STAFF = "local-staff"


def _post(submission, data):
    client = Client()
    client.force_login(User.objects.get(username=STAFF))
    with override_settings(ALLOWED_HOSTS=["testserver"]):
        response = client.post(
            reverse("manage_submission", kwargs={"pk": submission.pk}),
            data,
            follow=True,
        )
    return [str(m) for m in response.context["messages"]] if response.context else []


def latest():
    return Submission.objects.order_by("-pk").first()


def approve():
    """Sign off the newest submission: every guest a new player."""
    s = latest()
    data = {"action": "approve"}
    for guest in parse(s.document).guests:
        data[f"guest-{guest}"] = "new"
    for division, filename in s.dry_run.get("filenames", {}).items():
        data[f"filename-{division}"] = filename
    messages = _post(s, data)
    s.refresh_from_db()
    return {"pk": s.pk, "status": s.status, "pr": s.pr_url, "messages": messages}


def withdraw():
    """Withdraw the rated submission."""
    s = Submission.objects.get(status=Submission.RATED)
    messages = _post(s, {"action": "withdraw"})
    return {"pk": s.pk, "messages": messages}


def changes():
    """What the newest submission's page lists under "What changed"."""
    s = latest()
    if not (s.is_correction and s.supersedes):
        return {"correction": False, "changes": {}}
    return {
        "correction": True,
        "changes": game_changes(s.supersedes.document, s.document, s.supersedes.id_map),
    }


def statuses():
    return {
        "statuses": list(
            Submission.objects.order_by("pk").values_list("status", flat=True)
        )
    }


STEPS = {f.__name__: f for f in (approve, withdraw, changes, statuses)}
result = STEPS[os.environ["E2E_STEP"]](*json.loads(os.environ.get("E2E_ARGS", "[]")))
print("E2E: " + json.dumps(result))
