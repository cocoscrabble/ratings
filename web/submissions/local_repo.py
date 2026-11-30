"""A ``RepoWriter`` over a local bare git repository, for end-to-end testing.

It stands in for GitHub when Baxter and cocodb both run on one machine
(``scripts/local-interchange.sh``), so a submission can travel the whole way:
approve → commit → check → merge → deploy → rated → Baxter syncs. Selected by
``LOCAL_RATINGS_REPO`` (the path of a bare clone of this repository); never
configured in production.

It keeps GitHub's shape where the queue can tell the difference:

- a change is **one commit** on its own branch, parented on the current base,
  with a number and a state, like a PR;
- **auto-merge** runs the required check (``coco-rate check`` over the
  branch's files, the corpus half of CI's ``test`` job) and, if it passes,
  moves the base onto that commit. That is a squash merge, since the change is
  already one commit. If the base moved since the change was built, the change
  is ``dirty`` instead, which the queue rebuilds;
- merging does not deploy. ``local-interchange.sh deploy`` does what Dokku
  does, as a separate step, because cocodb learns *rated* from its deployed
  data, never from the host.

Change records live in ``<repo>/cocodb-changes.json``, beside the refs.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from submissions.repo import (
    CLOSED,
    DIRTY,
    FAILING,
    MERGED,
    OPEN,
    Change,
    ChangeState,
    RepoError,
)

UNMERGED = (OPEN, DIRTY, FAILING)
LOG_TAIL = 40  # lines of a failing check's output shown to staff


class LocalGitWriter:
    """The ``RepoWriter`` for a bare git repository on this machine."""

    def __init__(self, path, base="main", check=None):
        self.path = Path(path)
        self.base = base
        # The required check, run with COCO_*_DIR pointed at the change's files.
        self.check = check or [sys.executable, "-m", "coco_ratings", "check"]

    # -- plumbing -----------------------------------------------------------

    def _git(self, *args, input=None, env=None, strip=True):
        result = subprocess.run(
            ["git", "--git-dir", str(self.path), *args],
            input=input,
            capture_output=True,
            text=True,
            env={**os.environ, **(env or {})},
        )
        if result.returncode != 0:
            raise RepoError(f"git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout.strip() if strip else result.stdout

    @property
    def _records_path(self):
        return self.path / "cocodb-changes.json"

    def _records(self):
        try:
            return json.loads(self._records_path.read_text())
        except FileNotFoundError:
            return {}

    def _save(self, records):
        self._records_path.write_text(json.dumps(records, indent=2) + "\n")

    def _url(self, number):
        return f"file://{self.path}#change-{number}"

    # -- reading ------------------------------------------------------------

    def head(self):
        """The sha ``base`` points at now."""
        return self._git("rev-parse", f"refs/heads/{self.base}")

    def read_file(self, path, ref=None):
        """A file's text at ``ref`` (default: the current base), or None."""
        # Bytes, not text=True: universal newlines would turn a CRLF file into
        # LF, which the GitHub adapter (base64 contents) never does.
        result = subprocess.run(
            ["git", "--git-dir", str(self.path), "show", f"{ref or self.base}:{path}"],
            capture_output=True,
        )
        return result.stdout.decode("utf-8") if result.returncode == 0 else None

    # -- writing ------------------------------------------------------------

    def propose_change(self, branch, files, title, body, auto_merge=True):
        """Commit ``files`` on ``branch`` from the current base, as one commit.

        ``files`` maps a repo path to its new text, or to None to delete it.
        Re-proposing a branch whose change is unmerged (open, dirty or failing)
        rebuilds it on the current base and keeps its number, as the GitHub
        adapter reuses the open PR.
        """
        base_sha = self.head()
        with tempfile.NamedTemporaryFile(prefix="cocodb-index-") as index:
            env = {"GIT_INDEX_FILE": index.name}
            self._git("read-tree", base_sha, env=env)
            for path, content in sorted(files.items()):
                if content is None:
                    # --index-info with mode 0 removes; --force-remove needs a work tree.
                    self._git(
                        "update-index",
                        "--index-info",
                        input=f"0 {'0' * 40}\t{path}\n",
                        env=env,
                    )
                    continue
                blob = self._git("hash-object", "-w", "--stdin", input=content)
                self._git(
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"100644,{blob},{path}",
                    env=env,
                )
            tree = self._git("write-tree", env=env)
        commit = self._git(
            "commit-tree",
            tree,
            "-p",
            base_sha,
            "-m",
            f"{title}\n\n{body}",
            env={
                "GIT_AUTHOR_NAME": "coco-ratings (local)",
                "GIT_AUTHOR_EMAIL": "coco-ratings@localhost",
                "GIT_COMMITTER_NAME": "coco-ratings (local)",
                "GIT_COMMITTER_EMAIL": "coco-ratings@localhost",
            },
        )
        self._git("update-ref", f"refs/heads/{branch}", commit)

        records = self._records()
        number = next(
            (
                n
                for n, r in records.items()
                if r["branch"] == branch and r["state"] in UNMERGED
            ),
            str(max(map(int, records), default=0) + 1),
        )
        records[number] = {
            "branch": branch,
            "title": title,
            "commit": commit,
            "parent": base_sha,
            "state": OPEN,
            "merged_sha": "",
            "detail": "",
        }
        if auto_merge:
            records[number].update(self._merge(commit, base_sha))
        self._save(records)
        return Change(number=int(number), url=self._url(number))

    def _merge(self, commit, parent):
        """Run the required check on ``commit``, then merge it if it passed."""
        with tempfile.TemporaryDirectory(prefix="cocodb-check-") as tree:
            archive = subprocess.run(
                ["git", "--git-dir", str(self.path), "archive", commit],
                capture_output=True,
                check=True,
            ).stdout
            subprocess.run(["tar", "-x", "-C", tree], input=archive, check=True)
            result = subprocess.run(
                self.check,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "COCO_DATA_DIR": f"{tree}/data",
                    "COCO_RESULTS_DIR": f"{tree}/results",
                    "COCO_MILESTONE_DIR": f"{tree}/milestone",
                },
            )
        if result.returncode != 0:
            output = (result.stdout + result.stderr).splitlines()
            tail = [line for line in output if line.strip()][-LOG_TAIL:]
            return {"state": FAILING, "detail": "The check failed.\n" + "\n".join(tail)}
        if self.head() != parent:
            return {"state": DIRTY}
        self._git("update-ref", f"refs/heads/{self.base}", commit, parent)
        return {"state": MERGED, "merged_sha": commit}

    def close_change(self, number):
        records = self._records()
        record = records[str(number)]
        record["state"] = CLOSED
        self._save(records)
        self._git("update-ref", "-d", f"refs/heads/{record['branch']}")

    # -- watching -----------------------------------------------------------

    def change_state(self, number):
        record = self._records().get(str(number))
        if record is None:
            return ChangeState(CLOSED)
        if record["state"] == OPEN and self.head() != record["parent"]:
            return ChangeState(DIRTY)
        return ChangeState(
            record["state"], merged_sha=record["merged_sha"], detail=record["detail"]
        )
