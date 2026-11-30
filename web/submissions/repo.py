"""How cocodb writes to the ratings repository: one seam, one GitHub adapter.

Only this module knows a git host exists. Everything else proposes a change
(files to write or delete, a title, a body) and later asks what became of it;
whether a submission was *rated* is read from cocodb's own deployed data, never
from the host. So moving off GitHub costs one new adapter (Forgejo, GitLab),
not a rewrite. See ../baxter/plans/PLAN_RATINGS_INTERCHANGE.md §2a.

``GitHubAppWriter`` authenticates as the ``coco-ratings`` GitHub App: a JWT
signed with the App's private key buys an installation token that lasts an hour
and reaches only the installed repository. It commits all of a change as **one
commit** (Git Data API), opens a PR, and turns on **squash auto-merge**, so the
PR merges itself once the required ``test`` check passes and never before.
"""

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from django.conf import settings

API = "https://api.github.com"
TIMEOUT = 30
LOG_TAIL = 40  # lines of a failing job's log shown to staff

# A change's state, as the queue needs to know it.
OPEN = "open"  # waiting on checks or the merge
MERGED = "merged"
FAILING = "failing"  # a required check failed; it will not merge
DIRTY = "dirty"  # conflicts with main: rebuild on the new head
CLOSED = "closed"  # closed without merging, by someone on GitHub

FAILED_CONCLUSIONS = {"failure", "cancelled", "timed_out", "action_required"}


class RepoError(Exception):
    """The host refused or could not be reached. Worded for staff."""


@dataclass(frozen=True)
class Change:
    number: int
    url: str


@dataclass(frozen=True)
class ChangeState:
    kind: str
    merged_sha: str = ""
    # For FAILING: which check, what it said, the tail of its log, a link.
    detail: str = ""


class GitHubAppWriter:
    """The ``RepoWriter`` for GitHub, authenticated as a GitHub App."""

    def __init__(self, app_id, installation_id, private_key, repo, base="main"):
        self.app_id = str(app_id)
        self.installation_id = str(installation_id)
        self.private_key = private_key
        self.repo = repo
        self.base = base
        self._token = None
        self._token_until = 0

    # -- auth ---------------------------------------------------------------

    def _app_jwt(self):
        import jwt

        now = int(time.time())
        # Backdated a minute for clock skew; GitHub allows at most ten.
        claims = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(claims, self.private_key, algorithm="RS256")

    def _installation_token(self):
        if self._token and time.time() < self._token_until - 60:
            return self._token
        answer = self._call(
            "POST",
            f"/app/installations/{self.installation_id}/access_tokens",
            auth=f"Bearer {self._app_jwt()}",
        )
        self._token = answer["token"]
        self._token_until = time.time() + 3000  # tokens last an hour
        return self._token

    # -- transport ----------------------------------------------------------

    def _call(self, method, path, body=None, auth=None, raw=False):
        url = path if path.startswith("http") else API + path
        request = urllib.request.Request(url, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        # Unredirected: a job log redirects to a pre-signed storage URL that
        # must not be sent our token.
        request.add_unredirected_header(
            "Authorization", auth or f"token {self._installation_token()}"
        )
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                data = response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read()).get("message", "")
            except ValueError:
                pass
            raise RepoError(
                f"GitHub refused {method} {path.split('?')[0]}: {exc.code} {detail}".strip()
            ) from None
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RepoError(f"Could not reach GitHub: {getattr(exc, 'reason', exc)}") from None
        if raw:
            return data
        return json.loads(data) if data else {}

    def _repo(self, path):
        return f"/repos/{self.repo}{path}"

    # -- reading ------------------------------------------------------------

    def head(self):
        """The sha ``base`` points at now."""
        return self._call("GET", self._repo(f"/git/ref/heads/{self.base}"))["object"]["sha"]

    def read_file(self, path, ref=None):
        """A file's text at ``ref`` (default: the current base), or None."""
        query = urllib.parse.urlencode({"ref": ref or self.base})
        try:
            answer = self._call("GET", self._repo(f"/contents/{path}?{query}"))
        except RepoError as exc:
            if " 404 " in f"{exc} ":
                return None
            raise
        return base64.b64decode(answer["content"]).decode("utf-8")

    # -- writing ------------------------------------------------------------

    def propose_change(self, branch, files, title, body, auto_merge=True):
        """Commit ``files`` on ``branch`` (from the current base) and open a PR.

        ``files`` maps a repo path to its new text, or to None to delete it.
        All of it is one commit. Re-proposing the same branch force-updates it
        onto the current base and reuses its open PR: that is how a PR that
        went dirty is rebuilt.
        """
        base_sha = self.head()
        base_tree = self._call("GET", self._repo(f"/git/commits/{base_sha}"))["tree"]["sha"]
        entries = [
            {"path": path, "mode": "100644", "type": "blob", "sha": None}
            if content is None
            else {"path": path, "mode": "100644", "type": "blob", "content": content}
            for path, content in sorted(files.items())
        ]
        tree = self._call(
            "POST", self._repo("/git/trees"), {"base_tree": base_tree, "tree": entries}
        )["sha"]
        commit = self._call(
            "POST",
            self._repo("/git/commits"),
            {"message": f"{title}\n\n{body}", "tree": tree, "parents": [base_sha]},
        )["sha"]
        try:
            self._call(
                "POST", self._repo("/git/refs"), {"ref": f"refs/heads/{branch}", "sha": commit}
            )
        except RepoError:
            self._call(
                "PATCH",
                self._repo(f"/git/refs/heads/{branch}"),
                {"sha": commit, "force": True},
            )

        owner = self.repo.split("/")[0]
        query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
        existing = self._call("GET", self._repo(f"/pulls?{query}"))
        if existing:
            pr = existing[0]
        else:
            pr = self._call(
                "POST",
                self._repo("/pulls"),
                {"title": title, "body": body, "head": branch, "base": self.base},
            )
        if auto_merge:
            self._auto_merge(pr)
        return Change(number=pr["number"], url=pr["html_url"])

    def _auto_merge(self, pr):
        mutation = (
            "mutation($id: ID!) { enablePullRequestAutoMerge("
            "input: {pullRequestId: $id, mergeMethod: SQUASH}) { clientMutationId } }"
        )
        answer = self._call(
            "POST", "/graphql", {"query": mutation, "variables": {"id": pr["node_id"]}}
        )
        errors = answer.get("errors") or []
        if not errors:
            return
        message = "; ".join(e.get("message", "") for e in errors)
        # Already mergeable (checks done before we asked): just merge it.
        if "clean status" in message:
            self._call(
                "PUT", self._repo(f"/pulls/{pr['number']}/merge"), {"merge_method": "squash"}
            )
            return
        raise RepoError(f"GitHub would not enable auto-merge: {message}")

    def close_change(self, number):
        self._call("PATCH", self._repo(f"/pulls/{number}"), {"state": "closed"})

    # -- watching -----------------------------------------------------------

    def change_state(self, number):
        pr = self._call("GET", self._repo(f"/pulls/{number}"))
        if pr.get("merged"):
            return ChangeState(MERGED, merged_sha=pr.get("merge_commit_sha") or "")
        if pr.get("state") == "closed":
            return ChangeState(CLOSED)
        if pr.get("mergeable_state") == "dirty":
            return ChangeState(DIRTY)
        runs = self._call("GET", self._repo(f"/commits/{pr['head']['sha']}/check-runs"))
        for run in runs.get("check_runs", []):
            if run.get("status") == "completed" and run.get("conclusion") in FAILED_CONCLUSIONS:
                return ChangeState(FAILING, detail=self._describe_failure(run))
        return ChangeState(OPEN)

    def _describe_failure(self, run):
        said = {
            "failure": "failed",
            "cancelled": "was cancelled",
            "timed_out": "timed out",
            "action_required": "needs action on GitHub",
        }.get(run.get("conclusion"), run.get("conclusion"))
        lines = [f"The {run.get('name')} check {said}."]
        output = run.get("output") or {}
        for part in (output.get("title"), output.get("summary")):
            if part:
                lines.append(part.strip())
        try:
            log = self._call(
                "GET", self._repo(f"/actions/jobs/{run['id']}/logs"), raw=True
            ).decode("utf-8", "replace")
            tail = [line for line in log.splitlines() if line.strip()][-LOG_TAIL:]
            lines.append("\n".join(tail))
        except RepoError:
            pass  # not an Actions job, or no logs yet: the link still works
        if run.get("html_url"):
            lines.append(run["html_url"])
        return "\n".join(lines)


def configured_writer():
    """The GitHub App writer if all three App settings are present, else None.

    ``LOCAL_RATINGS_REPO`` (a bare clone, for local end-to-end runs) takes
    precedence. None means approval falls back to the download (phase 3).
    """
    if settings.LOCAL_RATINGS_REPO:
        from submissions.local_repo import LocalGitWriter

        return LocalGitWriter(settings.LOCAL_RATINGS_REPO)
    if not (
        settings.GITHUB_APP_ID
        and settings.GITHUB_APP_INSTALLATION_ID
        and settings.GITHUB_APP_PRIVATE_KEY
    ):
        return None
    return GitHubAppWriter(
        settings.GITHUB_APP_ID,
        settings.GITHUB_APP_INSTALLATION_ID,
        settings.GITHUB_APP_PRIVATE_KEY,
        settings.RATINGS_REPO,
    )
