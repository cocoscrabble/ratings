"""Submissions: Baxter posts a tournament; cocodb checks and dry-runs it.

The dry-run tests rate a small, realistic tournament (four real players, one
guest, dated after the milestone) on top of the real corpus in a scratch copy,
so they exercise the same path production does: render, validate, replay.
"""

import json
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from coco_ratings import paths

from submissions.document import SubmissionError, parse
from submissions.models import Submission
from submissions.render import RESULT_HEADER, render

WRITE = "s3cret-submit"
READ = "s3cret-read"

PLAYERS = [
    ("0117", "Alec Sjöholm", 2065),
    ("0157", "Charles Reinke", 1813),
    ("0017", "Ruth Hamilton", 1500),
    ("0263", "Timothy Adamson", 1839),
]
GUEST = ("T-1", "Newcomer Person", 0)


def game(rnd, winner, ws, loser, ls):
    return {"round": rnd, "winner": winner, "winner_score": ws, "loser": loser,
            "loser_score": ls, "winner_started": True}


def document(games=None, **tournament):
    entrants = [
        {"player_number": n, "name": name, "rating": r,
         "rating_source": "coco" if r else "none"}
        for n, name, r in PLAYERS + [GUEST]
    ]
    games = games if games is not None else [
        game(1, "0117", 450, "0157", 400),
        game(1, "0263", 420, "0017", 380),
        game(1, "T-1", 50, "BYE", 0),
        game(2, "0117", 430, "T-1", 300),
        game(2, "0157", 410, "0263", 400),
        game(2, "0017", 50, "BYE", 0),
    ]
    return {
        "schema": "coco.submission/1",
        "source": {"system": "baxter", "tournament": "t_test0001"},
        "submitted_by": "td",
        "tournament": {"name": "Test Open", "location": "Seattle",
                       "start_date": "2026-11-22", **tournament},
        "divisions": [{"division": "d_test0001", "name": "Division 1",
                       "digest": "x", "entrants": entrants, "games": games}],
    }


class ParseTests(TestCase):
    def test_a_good_document(self):
        parsed = parse(document())
        self.assertEqual(parsed.guests, {"T-1": "Newcomer Person"})
        self.assertEqual(parsed.divisions[0].games[2].loser, "BYE")

    def test_shape_errors_are_refused(self):
        for mutate, message in (
            (lambda d: d.update(schema="coco.roster/1"), "coco.submission/1"),
            (lambda d: d["source"].update(tournament="42"), "tournament id"),
            (lambda d: d["divisions"][0].update(division="118"), "division id"),
            (lambda d: d["divisions"][0]["games"].append(
                game(3, "0999", 400, "0117", 300)), "not an entrant"),
            (lambda d: d["tournament"].update(start_date="22/11/2026"), "yyyy-mm-dd"),
            # Worded for the director reading it in Baxter: names, not paths.
            (lambda d: d["divisions"][0]["entrants"][1].update(player_number="ZZ5"),
             r"^Division 1: Charles Reinke: 'ZZ5' is not a CoCo player number"),
            (lambda d: d["divisions"][0]["games"][0].update(winner_score="x"),
             r"^Division 1: round 1, Alec Sjöholm v Charles Reinke, winner score"),
        ):
            doc = document()
            mutate(doc)
            with self.subTest(message), self.assertRaisesRegex(SubmissionError, message):
                parse(doc)


class RenderTests(TestCase):
    def test_native_files(self):
        parsed = parse(document())
        numbers = {n: n for n, _, _ in PLAYERS} | {"T-1": "0300"}
        names = {"0117": "Alec Sjöholm", "0157": "Charles Reinke",
                 "0017": "Ruth Hamilton", "0263": "Timothy Adamson"}
        out = render(parsed, {}, numbers, names, set(names), set())
        fn = out.filenames["d_test0001"]
        self.assertEqual(fn, "test-open-20261122")
        results = out.files[f"results/{fn}-results.csv"].splitlines()
        self.assertEqual(results[0], ",".join(RESULT_HEADER))
        self.assertIn(",1,Newcomer Person,50,Bye,0,0300,BYE", results[3])
        # Only the guest is new to data/players.csv, written bare.
        self.assertEqual(out.player_rows, [["Newcomer Person", "300"]])
        self.assertEqual(out.source_rows, [[fn, "baxter:d_test0001"]])
        self.assertEqual(out.tournament_rows[0][5:7], [fn, "2026-11-22"])

    def test_a_multi_day_tournament_is_dated_by_its_last_day(self):
        # The date deviations are aged to; Baxter's projection uses the same.
        parsed = parse(document(end_date="2026-11-23"))
        numbers = {n: n for n, _, _ in PLAYERS} | {"T-1": "0300"}
        out = render(parsed, {}, numbers, {}, set(), set())
        self.assertEqual(out.tournament_rows[0][6], "2026-11-23")

    def test_cocodb_spells_the_names(self):
        """The validator compares names with data/players.csv, not Baxter's."""
        doc = document()
        doc["divisions"][0]["entrants"][0]["name"] = "alec sjoholm"
        parsed = parse(doc)
        numbers = {n: n for n, _, _ in PLAYERS} | {"T-1": "0300"}
        out = render(parsed, {}, numbers, {"0117": "Alec Sjöholm"}, {"0117"}, set())
        text = out.files["results/test-open-20261122-results.csv"]
        self.assertIn("Alec Sjöholm", text)
        self.assertNotIn("alec sjoholm", text)


@override_settings(SUBMISSION_API_TOKEN=WRITE, ROSTER_API_TOKEN=READ)
class SubmitApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("import_csv", "--current", str(paths.PLAYERS_CSV), verbosity=0)

    def post(self, doc, token=WRITE):
        return self.client.post(
            reverse("submissions_api:submit"),
            data=json.dumps(doc),
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )

    def test_the_write_token_is_required(self):
        self.assertEqual(self.post(document(), token=READ).status_code, 401)
        with override_settings(SUBMISSION_API_TOKEN=""):
            self.assertEqual(self.post(document()).status_code, 401)

    def test_a_malformed_document_is_a_400(self):
        response = self.post({"schema": "nope"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("coco.submission/1", response.json()["error"])

    def test_a_good_submission_is_dry_run_at_once(self):
        live = Path(paths.TOURNAMENTS_CSV).read_bytes()
        response = self.post(document())
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["status"], "awaiting_signoff")
        self.assertEqual(body["problems"], [])
        self.assertEqual(body["id_map"], {})  # nothing is promised before sign-off

        submission = Submission.objects.get(pk=body["id"])
        self.assertTrue(submission.dry_run["ok"], submission.dry_run["problems"])
        preview = submission.dry_run["preview"]["test-open-20261122"]
        self.assertEqual(len(preview), 5)  # the guest is rated too, provisionally
        guest = next(r for r in preview if r["name"] == "Newcomer Person")
        self.assertEqual(guest["player_number"], submission.dry_run["provisional"]["T-1"])
        self.assertTrue(all(r["performance"] is not None for r in preview))
        (question,) = submission.dry_run["questions"]["guests"]
        self.assertEqual(question["guest"], "T-1")
        # The deployed corpus is untouched: the dry run works on a copy.
        self.assertEqual(Path(paths.TOURNAMENTS_CSV).read_bytes(), live)

    def test_a_retry_is_the_same_submission(self):
        first = self.post(document()).json()["id"]
        again = self.post(document())
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["id"], first)
        self.assertEqual(Submission.objects.count(), 1)

    def test_a_resubmission_replaces_one_still_waiting(self):
        first = Submission.objects.get(pk=self.post(document()).json()["id"])
        first.decisions = {"guests": {"T-1": "new"}}
        first.save()
        fixed = document(games=document()["divisions"][0]["games"][:-1])
        second = Submission.objects.get(pk=self.post(fixed).json()["id"])
        first.refresh_from_db()
        self.assertEqual(first.status, Submission.SUPERSEDED)
        self.assertEqual(second.supersedes, first)
        self.assertEqual(second.decisions, {"guests": {"T-1": "new"}})

    def test_bad_results_come_back_to_the_director(self):
        games = document()["divisions"][0]["games"] + [game(2, "0117", 400, "0017", 390)]
        body = self.post(document(games=games)).json()
        self.assertTrue(body["problems"])
        self.assertTrue(any("0117" in p or "Alec" in p for p in body["problems"]))

    def test_status_on_the_read_token(self):
        pk = self.post(document()).json()["id"]
        url = reverse("submissions_api:status", args=[pk])
        self.assertEqual(self.client.get(url).status_code, 401)
        response = self.client.get(url, headers={"Authorization": f"Bearer {READ}"})
        self.assertEqual(response.json()["status"], "awaiting_signoff")

    def test_the_id_map_appears_on_approval(self):
        submission = Submission.objects.get(pk=self.post(document()).json()["id"])
        submission.decisions = {"guests": {"T-1": "new"}}
        submission.reserved_numbers = {"T-1": "0301"}
        self.assertEqual(submission.id_map, {})
        submission.status = Submission.APPROVED
        self.assertEqual(submission.id_map, {"T-1": "0301"})
        submission.decisions = {"guests": {"T-1": "0157"}}
        self.assertEqual(submission.id_map, {"T-1": "0157"})


class SignOffTests(TestCase):
    """The staff sign-off at /manage/submissions/<id>/."""

    @classmethod
    def setUpTestData(cls):
        from accounts.models import User

        call_command("import_csv", "--current", str(paths.PLAYERS_CSV), verbosity=0)
        cls.staff = User.objects.create_user(
            username="staff", password="pw-staff-1234", is_staff=True
        )

    def setUp(self):
        from submissions.dryrun import dry_run
        from submissions.views import document_sha256

        doc = document()
        self.submission = Submission(
            source_tournament="t_test0001", document=doc,
            document_sha256=document_sha256(doc),
        )
        dry_run(self.submission)
        self.submission.save()
        self.client.force_login(self.staff)
        self.url = reverse("manage_submission", args=[self.submission.pk])

    def post(self, **data):
        return self.client.post(self.url, data, follow=True)

    def test_the_page_shows_the_questions_and_the_preview(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Newcomer Person")
        self.assertContains(response, "test-open-20261122")
        self.assertContains(response, "Alec Sjöholm")
        self.assertTrue(response.context["can_approve"])

    def test_approving_a_new_player_reserves_the_next_number(self):
        self.post(action="approve", **{"guest-T-1": "new"})
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.APPROVED)
        self.assertEqual(self.submission.reviewed_by, self.staff)
        number = self.submission.reserved_numbers["T-1"]
        self.assertEqual(self.submission.id_map, {"T-1": number})
        # The files use the reserved number, which is now taken.
        from submissions.dryrun import numbers_in_use

        self.assertIn(number, numbers_in_use())

    def test_a_guest_who_is_an_existing_player(self):
        self.post(action="approve", **{"guest-T-1": "other", "guest-T-1-number": "4"})
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.APPROVED)
        self.assertEqual(self.submission.id_map, {"T-1": "0004"})
        self.assertEqual(self.submission.reserved_numbers, {})

    def test_a_guest_cannot_be_someone_already_entered(self):
        response = self.post(
            action="approve", **{"guest-T-1": "other", "guest-T-1-number": "157"}
        )
        self.assertContains(response, "0157 is already entered")
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.AWAITING_SIGNOFF)

    def test_an_undecided_guest_blocks_approval(self):
        self.post(action="approve")
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.AWAITING_SIGNOFF)

    def test_returning_it_needs_a_reason(self):
        self.post(action="reject")
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.AWAITING_SIGNOFF)
        self.post(action="reject", reason="Round 3 is missing")
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.REJECTED)
        self.assertEqual(self.submission.reject_reason, "Round 3 is missing")

    def test_saving_a_filename_reruns_with_it(self):
        self.post(action="save", **{"guest-T-1": "new", "filename-d_test0001": "testopen-2026"})
        self.submission.refresh_from_db()
        self.assertIn("testopen-2026", self.submission.dry_run["preview"])

    def test_a_bad_filename_is_refused(self):
        self.post(action="save", **{"filename-d_test0001": "Test Open!"})
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.decisions, {})

    def test_the_files_to_commit(self):
        import io
        import zipfile

        self.post(action="approve", **{"guest-T-1": "new"})
        self.submission.refresh_from_db()
        number = self.submission.reserved_numbers["T-1"]
        response = self.client.get(
            reverse("manage_submission_files", args=[self.submission.pk])
        )
        z = zipfile.ZipFile(io.BytesIO(response.content))
        names = set(z.namelist())
        self.assertIn("results/test-open-20261122-results.csv", names)
        players = z.read("data/players.csv").decode()
        self.assertTrue(players.endswith(f"Newcomer Person,{int(number)}\n"))
        self.assertIn("test-open-20261122,baxter:d_test0001", z.read("data/sources.csv").decode())
        live = Path(paths.TOURNAMENTS_CSV).read_text()
        self.assertTrue(z.read("data/tournaments.csv").decode().startswith(live))

    def test_it_is_rated_once_the_deploy_carries_it(self):
        from datetime import date

        from ratings.models import Tournament

        from unittest import mock

        self.post(action="approve", **{"guest-T-1": "new"})
        self.submission.refresh_from_db()
        approved = self.submission.expected_sha256["test-open-20261122"]
        Tournament.objects.create(
            filename="test-open-20261122", date=date(2026, 11, 22),
            source="baxter:d_test0001",
        )
        # Deployed under its name but with other content (what a correction
        # looks like before it merges): not rated yet.
        with mock.patch("ratings.feed.results_sha256", return_value="0" * 64):
            self.client.get(reverse("manage_submissions"))
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.APPROVED)
        # The approved content is deployed: rated.
        with mock.patch("ratings.feed.results_sha256", return_value=approved):
            self.client.get(reverse("manage_submissions"))
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.RATED)

    def test_nothing_changes_once_decided(self):
        self.post(action="reject", reason="no")
        self.post(action="approve", **{"guest-T-1": "new"})
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.REJECTED)


@override_settings(
    BAXTER_SYNC_URL="https://baxter.example/api/sync/", SYNC_TRIGGER_TOKEN="t"
)
class NotifyBaxterTests(TestCase):
    """After a deploy, ping Baxter to sync, but only when the feed changed."""

    def ping(self, answer=b'{"ok": true, "summary": "Official ratings: 1 division changed."}',
             error=None):
        from unittest import mock

        from submissions.notify import notify_baxter

        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = answer
        with mock.patch(
            "submissions.notify.urllib.request.urlopen",
            side_effect=error, return_value=response,
        ) as urlopen:
            line = notify_baxter()
        return line, urlopen

    def test_a_changed_feed_pings_with_the_token(self):
        line, urlopen = self.ping()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://baxter.example/api/sync/")
        self.assertEqual(request.get_header("Authorization"), "Bearer t")
        self.assertIn("1 division changed", line)
        from submissions.models import BaxterNotification

        self.assertTrue(BaxterNotification.objects.get().ok)

    def test_an_unchanged_feed_does_not(self):
        self.ping()
        line, urlopen = self.ping()
        urlopen.assert_not_called()
        self.assertIn("unchanged", line)

    def test_a_failure_is_recorded_and_retried_next_time(self):
        import urllib.error

        line, _ = self.ping(error=urllib.error.URLError("refused"))
        self.assertIn("Could not reach Baxter", line)
        # Nothing successful yet, so the next deploy tries again.
        _, urlopen = self.ping()
        urlopen.assert_called_once()

    @override_settings(BAXTER_SYNC_URL="")
    def test_unconfigured_is_a_no_op(self):
        line, urlopen = self.ping()
        urlopen.assert_not_called()
        self.assertIn("Not configured", line)

    def test_the_command_never_fails_the_deploy(self):
        import io
        import urllib.error
        from unittest import mock

        out = io.StringIO()
        with mock.patch(
            "submissions.notify.urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            call_command("notify_baxter", stdout=out)  # raises nothing
        self.assertIn("Failed", out.getvalue())
