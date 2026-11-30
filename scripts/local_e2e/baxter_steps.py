"""Baxter's side of `make local-e2e`, run inside Baxter's `manage.py shell`.

Run by run.py with the stack's Baxter environment; E2E_STEP names the step and
E2E_ARGS (JSON) its arguments. Prints one ``E2E: {json}`` line with the result.
Writes go to the stack's copy of Baxter's database only.
"""

import json
import os
import random

from django.test import Client, override_settings
from django.urls import reverse

from tournaments import fake_tournament as ft
from tournaments.models import (
    BYE_PLAYER_NUMBER,
    Entrant,
    Player,
    RatingSubmission,
    ResultSlip,
    RosterSync,
    Tournament,
)
from users.models import User

NAME = "Interchange E2E Open"
GUEST = ("Lou Calguest", "T-990")
DIRECTOR = "local-director"


def tournament():
    return Tournament.objects.get(name=NAME)


def event():
    """A finished, rateable tournament: nine roster players and one guest."""
    Tournament.objects.filter(name=NAME).delete()
    Player.objects.filter(player_number=GUEST[1]).delete()
    # The dev database this is a copy of may hold non-provisional players with
    # no CoCo number (old fixtures); keep them out of the sample.
    Player.objects.filter(is_provisional=False).exclude(
        player_number__regex=r"^[0-9]+$"
    ).exclude(player_number=BYE_PLAYER_NUMBER).update(is_provisional=True)
    random.seed(7)
    user = User.objects.get(username=DIRECTOR)
    division = ft.create_fake_tournament(user, 9, 0, name=NAME)
    guest = Player.objects.create(
        name=GUEST[0], player_number=GUEST[1], rating=1500, is_provisional=True
    )
    Entrant.enter(division, guest, 10)
    blocks = [{"pairing": str(ft.RP.KotH), "rounds": 6, "pair_from": 1}]
    ft.DivisionSettings.objects.create(
        division=division,
        pairing_blocks=blocks,
        round_pairings=[rp.to_dict() for rp in ft.blocks_to_round_pairings(blocks)],
    )
    for r in range(1, 7):
        ft.regenerate_pairings(division)
        ft.publish_rounds(division, [r])
        ft.simulate_round(division, r)
    t = division.tournament
    t.is_fake = False
    t.save(update_fields=["is_fake"])
    return {"tournament": t.public_id, "division": division.public_id}


def submit():
    """Press Submit for rating, through the view, as the director."""
    t = tournament()
    client = Client()
    client.force_login(User.objects.get(username=DIRECTOR))
    with override_settings(ALLOWED_HOSTS=["testserver"]):
        client.post(reverse("tournament_submit_rating", kwargs=t.slug_kwargs()))
    s = t.rating_submissions.order_by("-created_at").first()
    return {"status": s.status, "remote_id": s.remote_id, "error": s.error}


def renumber(old, new):
    """Give a player another number (the refusal case, and undoing it)."""
    p = Player.objects.get(player_number=old)
    p.player_number = new
    p.save(update_fields=["player_number"])
    return {"name": p.name}


def entrant(rank):
    """The number of the player at a seed, to break and mend."""
    e = tournament().divisions.get().entrants.select_related("player").get(number=rank)
    return {"number": e.player.player_number, "name": e.player.name}


def correct():
    """Re-key one final-round score, as a director fixing a typo would."""
    slip = ResultSlip.objects.filter(division__tournament=tournament(), round=6).first()
    ResultSlip.objects.filter(pk=slip.pk).update(winner_score=slip.winner_score + 150)
    return {"winner": slip.winner.player.name}


def state():
    """What Baxter now says about the tournament and the last sync."""
    t = tournament()
    guest = Player.objects.get(name=GUEST[0])
    sync = RosterSync.latest_successful()
    latest = t.rating_submissions.order_by("-created_at").first()
    return {
        "guest": [guest.player_number, guest.is_provisional, guest.rating],
        "pending": sync.pending if sync else None,
        "submissions": list(
            RatingSubmission.objects.filter(tournament=t)
            .order_by("created_at")
            .values_list("status", flat=True)
        ),
        "latest_error": latest.error if latest else "",
    }


STEPS = {f.__name__: f for f in (event, submit, renumber, entrant, correct, state)}
result = STEPS[os.environ["E2E_STEP"]](*json.loads(os.environ.get("E2E_ARGS", "[]")))
print("E2E: " + json.dumps(result))
