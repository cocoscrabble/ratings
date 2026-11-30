"""Lay a rendered submission over a copy of the repository.

One function for the three places a submission becomes repository files, so
they can never disagree: the dry run (a scratch copy of the deployed corpus),
the pull request (GitHub's current main) and the zip for a hand commit (the
deployed copy). Each passes ``read(path)``, returning a repo file's text or
None.

What it produces:

- the division's results and ratings files, new or replacing (a correction);
- ``data/tournaments.csv``, ``data/sources.csv`` and ``data/players.csv`` with
  this submission's rows appended, **unless already there**: a correction's
  rows are, and so are a rebuilt PR's after a partial earlier attempt;
- for a correction of a **frozen** tournament, ``milestone/manifest.json`` with
  an amendment recording the new results file's sha256, the date and the
  reason. Without it the milestone refuses the changed file. Ratings of a
  frozen tournament never move; its record (W/L, spread) follows the file.
"""

import csv
import hashlib
import io
import json

from django.utils import timezone

DATA_FILES = ("tournaments.csv", "sources.csv", "players.csv")
MANIFEST = "milestone/manifest.json"
PLACEHOLDER_REASON = "(the reason is given at sign-off)"


def _rows(text):
    return list(csv.reader(io.StringIO(text or "")))


def _append(text, rows, header=None):
    """``text`` with ``rows`` added, in the file's own line ending.

    tournaments.csv is CRLF (GitHub's web editor keeps it so); appending LF
    rows would leave it mixed.
    """
    if not text and header:
        text = header + "\n"
    if not rows:
        return text
    ending = "\r\n" if "\r\n" in (text or "") else "\n"
    out = io.StringIO(newline="")
    out.write(text)
    if text and not text.endswith("\n"):
        out.write(ending)
    csv.writer(out, lineterminator=ending).writerows(rows)
    return out.getvalue()


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def results_files(rendered):
    """{filename: results file text} for the rendered divisions."""
    return {
        fn: rendered.files[f"results/{fn}-results.csv"]
        for fn in rendered.filenames.values()
    }


def directory_reader(data, results, milestone):
    """``read`` over a corpus on disk, each top-level directory where it lives
    (the deployed corpus may have them at env-configured paths)."""
    roots = {"data": data, "results": results, "milestone": milestone}

    def read(path):
        top, _, rest = path.partition("/")
        target = roots[top] / rest
        return target.read_text(encoding="utf-8") if target.exists() else None

    return read


def deployed_reader():
    from coco_ratings import paths

    return directory_reader(paths.DATA_DIR, paths.RESULTS_DIR, paths.MILESTONE_DIR)


def frozen_filenames(read):
    manifest = read(MANIFEST)
    if not manifest:
        return set()
    return {f["filename"] for f in json.loads(manifest).get("frozen", [])}


def overlay(read, rendered, amendment_reason=None):
    """{repo path: new text} for the submission laid over ``read``'s repo."""
    files = dict(rendered.files)
    current = {name: read(f"data/{name}") or "" for name in DATA_FILES}
    listed = {r[5].strip() for r in _rows(current["tournaments.csv"])[1:] if len(r) > 5}
    linked = {r[0].strip() for r in _rows(current["sources.csv"])[1:] if r}
    numbers = {r[1].strip() for r in _rows(current["players.csv"])[1:] if len(r) > 1}

    files["data/tournaments.csv"] = _append(
        current["tournaments.csv"],
        [r for r in rendered.tournament_rows if r[5] not in listed],
    )
    files["data/sources.csv"] = _append(
        current["sources.csv"],
        [r for r in rendered.source_rows if r[0] not in linked],
        header="Filename,Source",
    )
    files["data/players.csv"] = _append(
        current["players.csv"],
        [r for r in rendered.player_rows if r[1] not in numbers],
    )

    frozen = frozen_filenames(read) & set(rendered.filenames.values())
    if frozen:
        manifest = json.loads(read(MANIFEST))
        # Already acceptable: the pinned hash, or one amended before.
        on_record = {
            (f["filename"], f["results_sha256"]) for f in manifest.get("frozen", [])
        } | {
            (a["filename"], a["results_sha256"]) for a in manifest.get("amendments", [])
        }
        for fn in sorted(frozen):
            digest = sha256(results_files(rendered)[fn])
            if (fn, digest) in on_record:
                continue
            manifest.setdefault("amendments", []).append({
                "filename": fn,
                "results_sha256": digest,
                "date": timezone.now().date().isoformat(),
                "reason": amendment_reason or PLACEHOLDER_REASON,
            })
        # The milestone's own serialisation (milestone.cut), so the diff is
        # only the new entry.
        files[MANIFEST] = json.dumps(manifest, indent=1) + "\n"
    return files
