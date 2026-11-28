"""The ``coco.ratings/1`` feed, ``GET /api/ratings/``, and the source link.

What Baxter mirrors to show official ratings for its divisions. Like the
roster, it is a bulk document of every player's results, so the shape is pinned
and private details are kept out.
"""

import json
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from players.models import Player, PlayerDetails

from ratings.documents import etag
from ratings.feed import RESULT_FIELDS, SCHEMA, build_ratings_feed, results_sha256
from ratings.models import Tournament, TournamentResult

TOKEN = "s3cret-roster-token"


def _feed_fixture():
    alec = Player.objects.create(player_number="233", name="Alec")
    bea = Player.objects.create(player_number="12", name="Bea")
    t = Tournament.objects.create(
        filename="nacc2026-d1", fancy_name="NACC", division="D1",
        city="Seattle", date=date(2026, 11, 8), order=1,
        source="baxter:d_3hf7wa1c",
    )
    for player, old, new in ((alec, 1702, 1731), (bea, 1500, 1488)):
        TournamentResult.objects.create(
            player=player, tournament=t, old_rating=old, new_rating=new,
            old_deviation=81.2, new_deviation=79.9, games=14, wins=9,
            losses=5, spread=812, performance=new + 40,
        )
    return alec, t


class RatingsFeedDocumentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alec, cls.tournament = _feed_fixture()

    def test_shape(self):
        doc = build_ratings_feed()
        self.assertEqual(doc["schema"], SCHEMA)
        self.assertEqual(set(doc), {"schema", "generated_at", "tournaments"})
        (t,) = doc["tournaments"]
        self.assertEqual(
            set(t),
            {"filename", "name", "division", "city", "date", "order", "source",
             "results_sha256", "results"},
        )
        self.assertEqual(t["source"], "baxter:d_3hf7wa1c")
        self.assertEqual(t["date"], "2026-11-08")

    def test_result_rows_are_exactly_the_whitelist(self):
        """Adding a field is a deliberate act: this test has to change too."""
        for row in build_ratings_feed()["tournaments"][0]["results"]:
            self.assertEqual(tuple(row), RESULT_FIELDS)

    def test_results_are_in_player_number_order(self):
        """So two builds of one corpus are identical, and diffs are readable."""
        numbers = [
            r["player_number"]
            for r in build_ratings_feed()["tournaments"][0]["results"]
        ]
        self.assertEqual(numbers, ["0012", "0233"])

    def test_results_sha256_hashes_the_deployed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nacc2026-d1-results.csv"
            path.write_bytes(b"Submitted On,Round\n")
            sha = results_sha256("nacc2026-d1", Path(tmp))
            self.assertEqual(len(sha), 64)
            path.write_bytes(b"Submitted On,Round\nchanged\n")
            self.assertNotEqual(results_sha256("nacc2026-d1", Path(tmp)), sha)
            self.assertIsNone(results_sha256("absent", Path(tmp)))

    def test_it_leaks_no_private_details(self):
        PlayerDetails.objects.create(
            player=self.alec, email="alec@example.com", city="Portland"
        )
        body = json.dumps(build_ratings_feed())
        self.assertNotIn("alec@example.com", body)
        self.assertNotIn("Portland", body)


@override_settings(ROSTER_API_TOKEN=TOKEN)
class RatingsApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        _feed_fixture()

    def _get(self, **headers):
        return self.client.get(
            reverse("api:ratings"),
            headers={"Authorization": f"Bearer {TOKEN}", **headers},
        )

    def test_a_valid_token_gets_the_feed(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(json.loads(response.content)["schema"], SCHEMA)

    def test_no_token_is_401(self):
        response = self.client.get(reverse("api:ratings"))
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("Alec", response.content.decode())

    @override_settings(ROSTER_API_TOKEN="")
    def test_an_unset_token_disables_it(self):
        self.assertEqual(self._get().status_code, 401)

    def test_it_is_read_only(self):
        response = self.client.post(
            reverse("api:ratings"), headers={"Authorization": f"Bearer {TOKEN}"}
        )
        self.assertEqual(response.status_code, 405)

    def test_an_unchanged_feed_is_a_304(self):
        tag = self._get()["ETag"]
        response = self._get(**{"If-None-Match": tag})
        self.assertEqual(response.status_code, 304)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["ETag"], tag)

    def test_a_weakened_tag_still_matches(self):
        """A compressing proxy may turn the tag weak on the way back."""
        tag = self._get()["ETag"]
        self.assertEqual(self._get(**{"If-None-Match": f"W/{tag}"}).status_code, 304)

    def test_the_tag_ignores_generated_at(self):
        """Otherwise every poll would look like a change."""
        first = build_ratings_feed()
        later = build_ratings_feed(generated_at=datetime(2030, 1, 1, tzinfo=UTC))
        self.assertNotEqual(first["generated_at"], later["generated_at"])
        self.assertEqual(etag(first), etag(later))

    def test_a_rerating_changes_the_tag(self):
        tag = self._get()["ETag"]
        TournamentResult.objects.filter(new_rating=1731).update(new_rating=1735)
        response = self._get(**{"If-None-Match": tag})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response["ETag"], tag)


@override_settings(ROSTER_API_TOKEN=TOKEN)
class RosterConditionalGetTests(TestCase):
    """The roster is polled on the same timer, so it gets the same 304."""

    def test_an_unchanged_roster_is_a_304(self):
        Player.objects.create(player_number="233", name="Alec")
        url = reverse("api:roster")
        auth = {"Authorization": f"Bearer {TOKEN}"}
        tag = self.client.get(url, headers=auth)["ETag"]
        response = self.client.get(url, headers={**auth, "If-None-Match": tag})
        self.assertEqual(response.status_code, 304)

        Player.objects.create(player_number="12", name="Bea")
        response = self.client.get(url, headers={**auth, "If-None-Match": tag})
        self.assertEqual(response.status_code, 200)


class BuildDbSourceTests(TestCase):
    """``build_db`` copies each tournament's source from data/sources.csv."""

    def test_sources_land_on_the_tournament(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = Path(tmp) / "sources.csv"
            sources.write_text("Filename,Source\nloco-2021,baxter:d_0000abcd\n")
            with mock.patch("coco_ratings.validate.SOURCES_CSV", sources):
                call_command("build_db", verbosity=0)
        self.assertEqual(
            Tournament.objects.get(filename="loco-2021").source, "baxter:d_0000abcd"
        )
        self.assertEqual(
            set(Tournament.objects.exclude(filename="loco-2021")
                .values_list("source", flat=True)),
            {""},
        )


class BuildDbPerformanceTests(TestCase):
    """``build_db`` publishes every result's performance, frozen ones included."""

    def test_every_result_has_a_performance(self):
        from coco_ratings import paths

        # The release phase's order: seed identity, then build.
        call_command("import_csv", "--current", str(paths.PLAYERS_CSV), verbosity=0)
        call_command("build_db", verbosity=0)
        results = TournamentResult.objects.all()
        self.assertTrue(results.exists())
        self.assertFalse(results.filter(performance__isnull=True).exists())
