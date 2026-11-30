"""`make local-e2e`: the ratings interchange end to end, Baxter and cocodb live.

On a fresh local stack (scripts/local-interchange.sh), drives what a director
and the ratings staff do and checks what each side then says:

1. a document cocodb cannot read is refused, finally, with a reason naming
   the player, and is not retried;
2. submit → sign off (a guest becomes a new player) → one commit, checked and
   merged → deploy → rated; Baxter serves official ratings, the guest has
   their new number, and no roster match is left waiting for confirmation;
3. a correction lists exactly the game that changed, replaces the results
   file, and supersedes the original;
4. a withdrawal takes it out again, and Baxter goes back to projected.

Exits non-zero on the first failed check. The servers are stopped at the end
unless --keep is given (then the stack stays up to look at).
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
RATINGS = HERE.parents[1]
SCRIPT = RATINGS / "scripts" / "local-interchange.sh"
BAXTER = Path(os.environ.get("BAXTER_DIR", RATINGS.parent / "baxter")).resolve()
STACK = Path(os.environ.get("STACK", RATINGS / ".local-interchange"))
BAXTER_PORT = int(os.environ.get("BAXTER_PORT", 8010))
COCODB_PORT = int(os.environ.get("COCODB_PORT", 8011))


def say(line):
    print(f"\n== {line}", flush=True)


def check(ok, what, detail=None):
    print(f"   {'ok  ' if ok else 'FAIL'} {what}", flush=True)
    if not ok:
        if detail is not None:
            print(f"        got: {detail}")
        raise SystemExit(1)


def sh(*args):
    subprocess.run([str(SCRIPT), *args], check=True)


def environment(side):
    out = subprocess.run(
        [str(SCRIPT), "env", side], check=True, capture_output=True, text=True
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def manage(side, *args):
    if side == "baxter":
        cmd, cwd = [str(BAXTER / ".venv/bin/python"), "manage.py", *args], BAXTER
    else:
        cmd, cwd = [str(RATINGS / ".venv/bin/python"), "web/manage.py", *args], RATINGS
    env = {**os.environ, **environment(side)}
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)


def step(side, name, *args):
    path = HERE / f"{side}_steps.py"
    result = subprocess.run(
        [
            str((BAXTER if side == "baxter" else RATINGS) / ".venv/bin/python"),
            "manage.py",
            "shell",
            "-c",
            f"import runpy; runpy.run_path({str(path)!r})",
        ],
        cwd=BAXTER if side == "baxter" else RATINGS / "web",
        env={
            **os.environ,
            **environment(side),
            "E2E_STEP": name,
            "E2E_ARGS": json.dumps(args),
        },
        capture_output=True,
        text=True,
    )
    for line in result.stdout.splitlines():
        if line.startswith("E2E: "):
            return json.loads(line[5:])
    print(result.stdout[-3000:], result.stderr[-3000:], sep="\n")
    raise SystemExit(f"{side} step {name} failed")


def deploy():
    out = subprocess.run(
        [str(SCRIPT), "deploy"], check=True, capture_output=True, text=True
    ).stdout
    told = [
        line for line in out.splitlines() if line.startswith(("Told Baxter", "Failed"))
    ]
    return told[0] if told else out[-500:]


def api(public_id):
    url = f"http://127.0.0.1:{BAXTER_PORT}/api/v1/tournaments/{public_id}/"
    return json.load(urllib.request.urlopen(url, timeout=30))


def git(*args):
    return subprocess.run(
        ["git", "--git-dir", str(STACK / "repo.git"), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def wait_for(port):
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit(f"nothing listening on :{port}")


def main():
    keep = "--keep" in sys.argv
    say("A fresh stack")
    sh("setup")
    sh("start")
    wait_for(BAXTER_PORT)
    wait_for(COCODB_PORT)
    try:
        run()
    finally:
        if not keep:
            sh("stop")
    say("All checks passed")


def run():
    pulled = manage("baxter", "pull_roster")
    check(
        pulled.returncode == 0,
        "Baxter pulls the roster from the local cocodb",
        pulled.stderr,
    )
    ids = step("baxter", "event")
    tid = ids["tournament"]

    say("1. A document cocodb cannot read is refused, finally")
    player = step("baxter", "entrant", 3)
    step("baxter", "renumber", player["number"], "ZZ55")
    s = step("baxter", "submit")
    check(s["status"] == "refused", "the submission is refused", s)
    check(
        player["name"] in s["error"] and "'ZZ55'" in s["error"],
        "the reason names the player and the bad number",
        s["error"],
    )
    # Mended before the sync: with the player renamed, the roster would bring
    # their real number back as a new player.
    step("baxter", "renumber", "ZZ55", player["number"])
    sync = manage("baxter", "pull_roster")
    st = step("baxter", "state")
    check(
        sync.returncode == 0 and st["submissions"] == ["refused"],
        "the hourly sync does not resend it",
        st,
    )

    say("2. Submit, sign off, merge, deploy: rated")
    s = step("baxter", "submit")
    check(
        s["status"] == "awaiting_signoff",
        "resubmitted after the fix, awaiting sign-off",
        s,
    )
    base = git("rev-parse", "main").strip()
    a = step("cocodb", "approve")
    check(a["status"] == "approved", "staff approve it", a)
    commits = git("rev-list", f"{base}..main").split()
    check(len(commits) == 1, "one commit, checked and merged onto main", commits)
    stat = git("diff", "--numstat", f"{base}", "main", "--", "data/tournaments.csv")
    check(
        stat.split()[:2] == ["1", "0"],
        "tournaments.csv gains one line, nothing rewritten",
        stat,
    )
    print(f"   {deploy()}")
    check(step("cocodb", "statuses")["statuses"] == ["rated"], "cocodb marks it rated")
    doc = api(tid)
    check(
        doc["ratings"] == "official", "Baxter serves official ratings", doc["ratings"]
    )
    st = step("baxter", "state")
    number, provisional, _ = st["guest"]
    check(
        number.isdigit() and not provisional,
        "the guest has their CoCo number",
        st["guest"],
    )
    check(
        st["pending"] == [],
        "no roster match is left waiting for confirmation",
        st["pending"],
    )

    say("3. A correction")
    before = {p["name"]: p["spread"] for p in doc["divisions"][0]["players"]}
    fixed = step("baxter", "correct")
    s = step("baxter", "submit")
    check(
        s["status"] == "awaiting_signoff", "the corrected tournament is resubmitted", s
    )
    ch = step("cocodb", "changes")
    lines = [line for div in ch["changes"].values() for line in div]
    check(
        ch["correction"] and len(lines) == 1 and lines[0].startswith("changed round 6"),
        "cocodb sees a correction of exactly one game",
        ch,
    )
    base = git("rev-parse", "main").strip()
    step("cocodb", "approve")
    files = git("diff", "--name-only", base, "main").split()
    check(
        len(files) == 1 and files[0].endswith("-results.csv"),
        "the commit replaces only the results file",
        files,
    )
    print(f"   {deploy()}")
    check(
        step("cocodb", "statuses")["statuses"] == ["superseded", "rated"],
        "the original is superseded, the correction rated",
    )
    after = {p["name"]: p["spread"] for p in api(tid)["divisions"][0]["players"]}
    w = fixed["winner"]
    check(
        after[w] == before[w] + 150,
        f"Baxter's official spread for {w} moves by 150",
        (before[w], after[w]),
    )

    say("4. A withdrawal")
    step("cocodb", "withdraw")
    print(f"   {deploy()}")
    check(
        step("cocodb", "statuses")["statuses"] == ["superseded", "withdrawn"],
        "cocodb marks it withdrawn",
    )
    check(api(tid)["ratings"] == "projected", "Baxter goes back to projected ratings")


if __name__ == "__main__":
    main()
