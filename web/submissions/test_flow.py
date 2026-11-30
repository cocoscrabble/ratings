"""Phase 4: approved submissions committed as auto-merging PRs, one at a time.

``FakeRepo`` stands in for the host behind the ``RepoWriter`` seam, holding a
tiny repository and a set of PRs whose state each test sets. The GitHub
adapter itself is tested separately, against canned API answers.
"""

import base64
import time
from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from coco_ratings import paths
from ratings.models import Tournament
from submissions.dryrun import dry_run
from submissions.flow import advance, files_for, retry, withdraw
from submissions.models import Submission
from submissions.repo import (
    CLOSED,
    DIRTY,
    FAILING,
    MERGED,
    OPEN,
    Change,
    ChangeState,
    GitHubAppWriter,
    RepoError,
)
from submissions.tests import document
from submissions.views import document_sha256


class FakeRepo:
    """A RepoWriter over a dict of files, recording what it was asked."""

    def __init__(self):
        self.files = {
            f"data/{name}": (paths.DATA_DIR / name).read_text(encoding="utf-8")
            for name in ("tournaments.csv", "sources.csv", "players.csv")
        }
        self.proposals = []
        self.states = {}
        self.closed = []

    def read_file(self, path, ref=None):
        return self.files.get(path)

    def propose_change(self, branch, files, title, body, auto_merge=True):
        assert auto_merge
        existing = [p for p in self.proposals if p["branch"] == branch]
        number = existing[0]["number"] if existing else 100 + len(self.proposals)
        self.proposals.append(
            {"branch": branch, "files": files, "title": title, "body": body, "number": number}
        )
        self.states.setdefault(number, ChangeState(OPEN))
        return Change(number=number, url=f"https://github.example/pull/{number}")

    def change_state(self, number):
        return self.states[number]

    def close_change(self, number):
        self.closed.append(number)


class FlowFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.core.management import call_command

        call_command("import_csv", "--current", str(paths.PLAYERS_CSV), verbosity=0)
        cls.staff = User.objects.create_user(username="staff", password="pw", is_staff=True)

    def approved(self, tournament_id="t_test0001", name="Test Open"):
        doc = document(name=name)
        doc["source"]["tournament"] = tournament_id
        doc["divisions"][0]["division"] = "d_" + tournament_id[2:]
        s = Submission(
            source_tournament=tournament_id, document=doc,
            document_sha256=document_sha256(doc),
            decisions={"guests": {"T-1": "new"}},
        )
        s.reserved_numbers = {"T-1": "0300"}
        dry_run(s)
        s.status = Submission.APPROVED
        s.reviewed_by = self.staff
        s.reviewed_at = timezone.now()
        s.save()
        return s


class QueueTests(FlowFixture):
    def setUp(self):
        self.repo = FakeRepo()

    def test_the_oldest_approved_is_proposed(self):
        s = self.approved()
        advance(self.repo)
        s.refresh_from_db()
        (p,) = self.repo.proposals
        self.assertEqual(p["branch"], f"submission/{s.pk}")
        self.assertEqual(s.pr_number, p["number"])
        self.assertIn("Rate Test Open (2026-11-22)", p["title"])
        self.assertIn(reverse("manage_submission", args=[s.pk]), p["body"])
        self.assertIn("results/test-open-20261122-results.csv", p["files"])

    def test_one_at_a_time(self):
        first = self.approved()
        second = self.approved("t_test0002", "Second Open")
        advance(self.repo)
        advance(self.repo)
        self.assertEqual(len(self.repo.proposals), 1)
        self.repo.states[first.__class__.objects.get(pk=first.pk).pr_number] = ChangeState(
            MERGED, merged_sha="abc"
        )
        advance(self.repo)
        second.refresh_from_db()
        self.assertIsNotNone(second.pr_number)
        first.refresh_from_db()
        self.assertEqual(first.merged_sha, "abc")

    def test_a_dirty_change_is_rebuilt_on_the_new_main(self):
        s = self.approved()
        advance(self.repo)
        s.refresh_from_db()
        self.repo.states[s.pr_number] = ChangeState(DIRTY)
        self.repo.files["data/tournaments.csv"] += "Hand Edit,,X,,,hand-2026,2026-11-23,\n"
        advance(self.repo)
        rebuilt = self.repo.proposals[-1]
        self.assertEqual(rebuilt["branch"], f"submission/{s.pk}")
        self.assertIn("hand-2026", rebuilt["files"]["data/tournaments.csv"])

    def test_a_failing_check_needs_attention(self):
        s = self.approved()
        advance(self.repo)
        s.refresh_from_db()
        self.repo.states[s.pr_number] = ChangeState(FAILING, detail="The test check failure.")
        advance(self.repo)
        s.refresh_from_db()
        self.assertEqual(s.status, Submission.NEEDS_ATTENTION)
        self.assertIn("test check failure", s.attention)
        # And the queue moves on to the next one.
        nxt = self.approved("t_test0002", "Second Open")
        advance(self.repo)
        nxt.refresh_from_db()
        self.assertIsNotNone(nxt.pr_number)

    def test_closed_on_github_needs_attention(self):
        s = self.approved()
        advance(self.repo)
        s.refresh_from_db()
        self.repo.states[s.pr_number] = ChangeState(CLOSED)
        advance(self.repo)
        s.refresh_from_db()
        self.assertEqual(s.status, Submission.NEEDS_ATTENTION)

    def test_retry_rebuilds_and_clears_the_attention(self):
        s = self.approved()
        advance(self.repo)
        s.refresh_from_db()
        s.status, s.attention = Submission.NEEDS_ATTENTION, "failed"
        s.save()
        retry(s, self.repo)
        s.refresh_from_db()
        self.assertEqual((s.status, s.attention), (Submission.APPROVED, ""))
        self.assertEqual(len(self.repo.proposals), 2)

    def test_no_writer_means_nothing_happens(self):
        self.approved()
        with override_settings(GITHUB_APP_ID=""):
            self.assertEqual(advance(), [])


class FilesTests(FlowFixture):
    def test_rows_go_on_the_current_main_once(self):
        repo = FakeRepo()
        s = self.approved()
        files = files_for(repo, s)
        self.assertTrue(files["data/tournaments.csv"].startswith(repo.files["data/tournaments.csv"]))
        self.assertIn("test-open-20261122,baxter:d_test0001", files["data/sources.csv"])
        self.assertTrue(files["data/players.csv"].endswith("Newcomer Person,300\n"))
        # Already on main (a partial earlier attempt): not added twice.
        repo.files.update({k: v for k, v in files.items() if k.startswith("data/")})
        again = files_for(repo, s)
        self.assertEqual(again["data/tournaments.csv"].count("test-open-20261122"), 1)
        self.assertEqual(again["data/players.csv"].count("Newcomer Person"), 1)


class WithdrawTests(FlowFixture):
    def test_withdrawing_removes_its_rows_and_files_only(self):
        repo = FakeRepo()
        s = self.approved()
        files = files_for(repo, s)
        repo.files.update(files)
        s.status = Submission.RATED
        s.save()
        withdraw(s, repo)
        p = repo.proposals[-1]
        self.assertEqual(p["branch"], f"withdraw/{s.pk}")
        self.assertIsNone(p["files"]["results/test-open-20261122-results.csv"])
        self.assertNotIn("test-open-20261122", p["files"]["data/tournaments.csv"])
        # Every other line is untouched, byte for byte.
        original = (paths.DATA_DIR / "tournaments.csv").read_text(encoding="utf-8")
        self.assertEqual(p["files"]["data/tournaments.csv"], original)

    def test_a_frozen_tournament_cannot_be_withdrawn_this_way(self):
        s = self.approved()
        s.dry_run = {**s.dry_run, "filenames": {"d_test0001": "loco-2021"}}
        with self.assertRaisesRegex(RepoError, "frozen"):
            withdraw(s, FakeRepo())

    def test_withdrawn_once_the_deploy_drops_it(self):
        from submissions.manage_views import refresh_rated

        s = self.approved()
        s.status = Submission.RATED
        s.withdraw_pr_number = 5
        s.save()
        Tournament.objects.create(filename="test-open-20261122", date=date(2026, 11, 22))
        refresh_rated([s])
        self.assertEqual(s.status, Submission.RATED)
        Tournament.objects.all().delete()
        refresh_rated([s])
        self.assertEqual(s.status, Submission.WITHDRAWN)


class GitHubAppWriterTests(TestCase):
    """The adapter's API sequence, against canned answers."""

    def writer(self, answers):
        w = GitHubAppWriter(1, 2, "unused", "cocoscrabble/ratings")
        calls = []

        def fake(method, path, body=None, auth=None, raw=False):
            calls.append((method, path.split("?")[0], body))
            for (m, p), answer in answers.items():
                if m == method and path.split("?")[0].endswith(p):
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            raise AssertionError(f"unexpected {method} {path}")

        w._call = fake
        return w, calls

    def test_propose_is_one_commit_a_pr_and_auto_merge(self):
        w, calls = self.writer({
            ("GET", "/git/ref/heads/main"): {"object": {"sha": "base"}},
            ("GET", "/git/commits/base"): {"tree": {"sha": "basetree"}},
            ("POST", "/git/trees"): {"sha": "newtree"},
            ("POST", "/git/commits"): {"sha": "newcommit"},
            ("POST", "/git/refs"): {},
            ("GET", "/pulls"): [],
            ("POST", "/pulls"): {"number": 9, "html_url": "https://gh/pull/9", "node_id": "N9"},
            ("POST", "/graphql"): {"data": {}},
        })
        change = w.propose_change(
            "submission/1", {"a.csv": "x", "gone.csv": None}, "Rate X", "body"
        )
        self.assertEqual(change, Change(9, "https://gh/pull/9"))
        tree = next(b for m, p, b in calls if p.endswith("/git/trees"))
        self.assertEqual(tree["base_tree"], "basetree")
        self.assertIn({"path": "gone.csv", "mode": "100644", "type": "blob", "sha": None},
                      tree["tree"])
        commit = next(b for m, p, b in calls if p.endswith("/git/commits"))
        self.assertEqual(commit["parents"], ["base"])
        gql = next(b for m, p, b in calls if p == "/graphql")
        self.assertIn("SQUASH", gql["query"])
        self.assertEqual(gql["variables"], {"id": "N9"})

    def test_an_existing_branch_is_force_updated_and_its_pr_reused(self):
        w, calls = self.writer({
            ("GET", "/git/ref/heads/main"): {"object": {"sha": "base"}},
            ("GET", "/git/commits/base"): {"tree": {"sha": "t"}},
            ("POST", "/git/trees"): {"sha": "t2"},
            ("POST", "/git/commits"): {"sha": "c2"},
            ("POST", "/git/refs"): RepoError("422 Reference already exists"),
            ("PATCH", "/git/refs/heads/submission/1"): {},
            ("GET", "/pulls"): [{"number": 9, "html_url": "u", "node_id": "N9"}],
            ("POST", "/graphql"): {"data": {}},
        })
        w.propose_change("submission/1", {"a": "x"}, "t", "b")
        patch = next(b for m, p, b in calls if m == "PATCH")
        self.assertEqual(patch, {"sha": "c2", "force": True})
        self.assertFalse(any(m == "POST" and p.endswith("/pulls") for m, p, b in calls))

    def test_already_mergeable_is_merged_directly(self):
        w, calls = self.writer({
            ("POST", "/graphql"): {"errors": [{"message": "Pull request is in clean status"}]},
            ("PUT", "/pulls/9/merge"): {},
        })
        w._auto_merge({"number": 9, "node_id": "N9"})
        self.assertEqual(calls[-1][2], {"merge_method": "squash"})

    def test_states(self):
        cases = [
            ({"merged": True, "merge_commit_sha": "m"}, [], MERGED),
            ({"merged": False, "state": "closed"}, [], CLOSED),
            ({"merged": False, "state": "open", "mergeable_state": "dirty"}, [], DIRTY),
            ({"merged": False, "state": "open", "head": {"sha": "h"}},
             [{"status": "completed", "conclusion": "failure", "name": "test", "id": 3,
               "output": {"title": "2 failed"}, "html_url": "https://gh/run/3"}], FAILING),
            ({"merged": False, "state": "open", "head": {"sha": "h"}},
             [{"status": "in_progress", "conclusion": None, "name": "test"}], OPEN),
        ]
        for pr, runs, kind in cases:
            with self.subTest(kind):
                w, _ = self.writer({
                    ("GET", "/pulls/9"): pr,
                    ("GET", "/commits/h/check-runs"): {"check_runs": runs},
                    ("GET", "/actions/jobs/3/logs"): b"line 1\nFAILED test_x\n",
                })
                state = w.change_state(9)
                self.assertEqual(state.kind, kind)
                if kind == FAILING:
                    self.assertTrue(state.detail.startswith("The test check failed."))
                    self.assertIn("2 failed", state.detail)
                    self.assertIn("FAILED test_x", state.detail)
                    self.assertIn("https://gh/run/3", state.detail)

    def test_the_app_jwt(self):
        import jwt
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        token = GitHubAppWriter(123, 2, pem, "o/r")._app_jwt()
        claims = jwt.decode(token, key.public_key(), algorithms=["RS256"])
        self.assertEqual(claims["iss"], "123")
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)
        self.assertLess(claims["iat"], time.time())

    def test_read_file_decodes_and_404_is_none(self):
        w, _ = self.writer({
            ("GET", "/contents/data/x.csv"): {"content": base64.b64encode(b"a,b\n").decode()},
            ("GET", "/contents/data/missing.csv"): RepoError("GitHub refused GET: 404 Not Found"),
        })
        self.assertEqual(w.read_file("data/x.csv"), "a,b\n")
        self.assertIsNone(w.read_file("data/missing.csv"))


class CorrectionTests(FlowFixture):
    """A tournament corrected after it was signed off (phase 5)."""

    WRITE = "w"

    def post(self, doc):
        import json

        from django.test import override_settings

        with override_settings(SUBMISSION_API_TOKEN=self.WRITE):
            return self.client.post(
                reverse("submissions_api:submit"), data=json.dumps(doc),
                content_type="application/json",
                headers={"Authorization": f"Bearer {self.WRITE}"},
            ).json()

    def corrected_document(self):
        doc = document(name="Test Open")
        doc["source"]["tournament"] = "t_test0001"
        doc["divisions"][0]["division"] = "d_test0001"
        doc["divisions"][0]["games"][0]["winner_score"] = 470  # was 450
        doc["note"] = "Round 1 score was mistyped: 470, not 450."
        return doc

    def test_a_resubmission_after_rating_is_a_correction(self):
        original = self.approved()
        original.status = Submission.RATED
        original.save()
        body = self.post(self.corrected_document())
        fix = Submission.objects.get(pk=body["id"])
        self.assertTrue(fix.is_correction)
        self.assertEqual(fix.supersedes, original)
        self.assertEqual(fix.status, Submission.AWAITING_SIGNOFF)
        # Same filenames: its files replace the original's.
        self.assertEqual(fix.decisions["filenames"], original.dry_run["filenames"])
        self.assertEqual(fix.dry_run["filenames"], original.dry_run["filenames"])
        self.assertEqual(fix.decisions["amendment"], "Round 1 score was mistyped: 470, not 450.")
        self.assertEqual(fix.reserved_numbers, original.reserved_numbers)
        # The original stays rated until the correction is.
        original.refresh_from_db()
        self.assertEqual(original.status, Submission.RATED)

    def test_the_change_list(self):
        from submissions.manage_views import game_changes

        before = document(name="Test Open")
        after = self.corrected_document()
        after["divisions"][0]["games"].pop()  # a bye removed
        changes = game_changes(before, after)
        (lines,) = changes.values()
        self.assertIn("changed round 1: Alec Sjöholm 450 – 400 Charles Reinke → "
                      "Alec Sjöholm 470 – 400 Charles Reinke", lines)
        self.assertTrue(any(line.startswith("removed round 2") for line in lines))

    def test_a_guest_renumbered_since_is_the_same_player(self):
        # Baxter resubmits after applying the id map, so the guest comes back
        # under the number they were given. Their games are not new games.
        import json

        from submissions.manage_views import game_changes

        before = document(name="Test Open")
        after = json.loads(json.dumps(self.corrected_document()).replace('"T-1"', '"0266"'))
        (lines,) = game_changes(before, after, {"T-1": "0266"}).values()
        self.assertEqual(lines, ["changed round 1: Alec Sjöholm 450 – 400 Charles Reinke → "
                                 "Alec Sjöholm 470 – 400 Charles Reinke"])

    def test_approving_a_correction_keeps_the_guests_numbers(self):
        original = self.approved()
        original.status = Submission.RATED
        original.save()
        fix = Submission.objects.get(pk=self.post(self.corrected_document())["id"])
        self.client.force_login(self.staff)
        self.client.post(
            reverse("manage_submission", args=[fix.pk]),
            {"action": "approve", "guest-T-1": "new"},
        )
        fix.refresh_from_db()
        self.assertEqual(fix.status, Submission.APPROVED)
        self.assertEqual(fix.reserved_numbers, original.reserved_numbers)
        self.assertEqual(fix.id_map, original.id_map)

    def test_a_rated_correction_supersedes_the_original(self):
        from unittest import mock

        from submissions.manage_views import refresh_rated

        original = self.approved()
        original.status = Submission.RATED
        original.save()
        fix = Submission.objects.get(pk=self.post(self.corrected_document())["id"])
        fix.status = Submission.APPROVED
        fix.expected_sha256 = {"test-open-20261122": "f" * 64}
        fix.save()
        Tournament.objects.create(
            filename="test-open-20261122", date=date(2026, 11, 22),
            source="baxter:d_test0001",
        )
        with mock.patch("ratings.feed.results_sha256", return_value="f" * 64):
            refresh_rated([fix])
        original.refresh_from_db()
        self.assertEqual((fix.status, original.status), (Submission.RATED, Submission.SUPERSEDED))


class OverlayTests(FlowFixture):
    """overlay(): the one place a submission meets a repository."""

    def reader(self, files):
        return lambda path: files.get(path)

    def test_rows_already_there_are_not_added_again(self):
        from submissions.dryrun import prepare
        from submissions.overlay import overlay

        s = self.approved()
        _, _, _, _, rendered = prepare(s)
        repo = FakeRepo().files
        first = overlay(self.reader(repo), rendered)
        again = overlay(self.reader({**repo, **first}), rendered)
        for name in ("tournaments.csv", "sources.csv", "players.csv"):
            self.assertEqual(again[f"data/{name}"], first[f"data/{name}"], name)

    def test_a_crlf_file_stays_crlf(self):
        # tournaments.csv is CRLF on GitHub (its web editor keeps it so).
        from submissions.dryrun import prepare
        from submissions.overlay import overlay

        s = self.approved()
        _, _, _, _, rendered = prepare(s)
        repo = FakeRepo().files
        crlf = repo["data/tournaments.csv"].replace("\n", "\r\n")
        out = overlay(self.reader({**repo, "data/tournaments.csv": crlf}), rendered)
        written = out["data/tournaments.csv"]
        self.assertTrue(written.startswith(crlf))
        self.assertIn("test-open-20261122", written[len(crlf):])
        self.assertEqual(written.count("\n"), written.count("\r\n"))

    def test_a_frozen_correction_carries_an_amendment(self):
        import json

        from submissions.dryrun import prepare
        from submissions.overlay import MANIFEST, overlay, sha256

        s = self.approved()
        _, _, _, _, rendered = prepare(s)
        fn = "test-open-20261122"
        manifest = {"through": fn, "frozen": [{"filename": fn, "results_sha256": "0" * 64}],
                    "amendments": [], "late_additions": []}
        repo = {**FakeRepo().files, MANIFEST: json.dumps(manifest, indent=1) + "\n"}
        files = overlay(self.reader(repo), rendered, "Score mistyped")
        written = json.loads(files[MANIFEST])
        (amendment,) = written["amendments"]
        self.assertEqual(amendment["filename"], fn)
        self.assertEqual(amendment["results_sha256"],
                         sha256(rendered.files[f"results/{fn}-results.csv"]))
        self.assertEqual(amendment["reason"], "Score mistyped")
        # The milestone's own format, so the diff is only the new entry.
        self.assertEqual(files[MANIFEST], json.dumps(written, indent=1) + "\n")

    def test_no_amendment_when_the_file_is_what_was_frozen(self):
        import json

        from submissions.dryrun import prepare
        from submissions.overlay import MANIFEST, overlay, sha256

        s = self.approved()
        _, _, _, _, rendered = prepare(s)
        fn = "test-open-20261122"
        digest = sha256(rendered.files[f"results/{fn}-results.csv"])
        manifest = {"frozen": [{"filename": fn, "results_sha256": digest}], "amendments": []}
        repo = {**FakeRepo().files, MANIFEST: json.dumps(manifest, indent=1) + "\n"}
        files = overlay(self.reader(repo), rendered, "x")
        self.assertEqual(json.loads(files[MANIFEST])["amendments"], [])

    def test_not_frozen_leaves_the_manifest_alone(self):
        from submissions.dryrun import prepare
        from submissions.overlay import MANIFEST, overlay

        s = self.approved()
        _, _, _, _, rendered = prepare(s)
        self.assertNotIn(MANIFEST, overlay(self.reader(FakeRepo().files), rendered))


class LocalGitWriterTests(TestCase):
    """The local stand-in for GitHub, over a real bare repository."""

    def setUp(self):
        import subprocess
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        work, self.bare = f"{self.tmp.name}/work", f"{self.tmp.name}/repo.git"

        def git(*args, cwd=work):
            subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

        subprocess.run(["git", "init", "-b", "main", work], check=True, capture_output=True)
        with open(f"{work}/data.csv", "w") as f:
            f.write("a,b\n  1,2\n\n")
        with open(f"{work}/old.csv", "w") as f:
            f.write("x\n")
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "start")
        git("clone", "--bare", work, self.bare, cwd=self.tmp.name)

    def writer(self, check=("true",)):
        from submissions.local_repo import LocalGitWriter

        return LocalGitWriter(self.bare, check=list(check))

    def test_a_passing_change_is_one_commit_merged_onto_main(self):
        w = self.writer()
        start = w.head()
        change = w.propose_change(
            "submission/1", {"new.csv": "n\n", "old.csv": None}, "Rate it", "body"
        )
        self.assertEqual(change.number, 1)
        state = w.change_state(1)
        self.assertEqual(state.kind, MERGED)
        self.assertEqual(w.head(), state.merged_sha)
        self.assertEqual(w._git("rev-parse", f"{w.head()}^"), start)
        self.assertEqual(w.read_file("new.csv"), "n\n")
        self.assertIsNone(w.read_file("old.csv"))
        # Untouched files come back byte for byte, whitespace and all.
        self.assertEqual(w.read_file("data.csv"), "a,b\n  1,2\n\n")
        self.assertEqual(w.read_file("old.csv", ref=start), "x\n")

    def test_files_are_read_byte_for_byte(self):
        w = self.writer()
        w.propose_change("submission/1", {"crlf.csv": "a,b\r\n1,2\r\n"}, "t", "b")
        self.assertEqual(w.read_file("crlf.csv"), "a,b\r\n1,2\r\n")

    def test_a_failing_check_leaves_main_alone_and_says_why(self):
        w = self.writer(check=("sh", "-c", "echo 'row 3: bad date'; exit 1"))
        start = w.head()
        w.propose_change("submission/1", {"new.csv": "n\n"}, "Rate it", "body")
        state = w.change_state(1)
        self.assertEqual(state.kind, FAILING)
        self.assertIn("row 3: bad date", state.detail)
        self.assertEqual(w.head(), start)

    def test_the_check_sees_the_changes_files(self):
        w = self.writer(check=("sh", "-c", 'test -f "${COCO_DATA_DIR%/data}/new.csv"'))
        w.propose_change("submission/1", {"new.csv": "n\n"}, "Rate it", "body")
        self.assertEqual(w.change_state(1).kind, MERGED)

    def test_a_retry_keeps_the_number_and_a_new_branch_gets_the_next(self):
        w = self.writer(check=("false",))
        w.propose_change("submission/1", {"new.csv": "n\n"}, "Rate it", "body")
        w.check = ["true"]
        self.assertEqual(w.propose_change("submission/1", {"new.csv": "m\n"}, "t", "b").number, 1)
        self.assertEqual(w.change_state(1).kind, MERGED)
        self.assertEqual(w.propose_change("submission/2", {"z.csv": "z\n"}, "t", "b").number, 2)

    def test_main_moving_under_an_open_change_makes_it_dirty(self):
        w = self.writer()
        w.propose_change("submission/1", {"new.csv": "n\n"}, "t", "b", auto_merge=False)
        self.assertEqual(w.change_state(1).kind, OPEN)
        w.propose_change("hand-fix", {"data.csv": "a,b\n"}, "t", "b")
        self.assertEqual(w.change_state(1).kind, DIRTY)

    def test_closing_a_change(self):
        w = self.writer()
        w.propose_change("withdraw/1", {"new.csv": "n\n"}, "t", "b", auto_merge=False)
        w.close_change(1)
        self.assertEqual(w.change_state(1).kind, CLOSED)

    @override_settings(LOCAL_RATINGS_REPO="/somewhere/repo.git")
    def test_configured_by_its_setting(self):
        from submissions.local_repo import LocalGitWriter
        from submissions.repo import configured_writer

        self.assertIsInstance(configured_writer(), LocalGitWriter)
