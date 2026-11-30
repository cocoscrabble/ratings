#!/usr/bin/env bash
# Run Baxter and cocodb together on this machine, to test the ratings
# interchange end to end: submit in Baxter, sign off in cocodb, commit, check,
# merge, deploy, rated, Baxter syncs the official ratings.
#
# GitHub is replaced by a bare clone of this repository
# (web/submissions/local_repo.py) and Dokku by `deploy` below. Everything lives
# in $STACK (default .local-interchange/, gitignored): the bare repo, the
# deployed checkout, both SQLite databases, logs and pids. Your working trees,
# both dev databases and any server on :8000 are never touched.
#
#   scripts/local-interchange.sh setup    # fresh stack: repo, DBs, users, first deploy
#   scripts/local-interchange.sh start    # both servers, in the background
#   scripts/local-interchange.sh deploy   # what Dokku does after a merge
#   scripts/local-interchange.sh stop
#   scripts/local-interchange.sh env baxter|cocodb   # the environment, for manage.py
#
# Baxter starts from a copy of its dev database (BAXTER_DB_SOURCE). Logins:
# cocodb local-staff / local-staff-pass, Baxter local-director / local-director-pass.
set -euo pipefail

RATINGS=$(cd "$(dirname "$0")/.." && pwd)
BAXTER=${BAXTER_DIR:-$RATINGS/../baxter}
STACK=${STACK:-$RATINGS/.local-interchange}
BAXTER_PORT=${BAXTER_PORT:-8010}
COCODB_PORT=${COCODB_PORT:-8011}
BAXTER_DB_SOURCE=${BAXTER_DB_SOURCE:-$BAXTER/db.sqlite3}

DEPLOY=$STACK/deploy
COCODB=http://127.0.0.1:$COCODB_PORT
BAXTER_URL=http://127.0.0.1:$BAXTER_PORT

cocodb_env() {
    cat <<EOF
COCO_DB_PATH=$STACK/cocodb.sqlite3
COCO_DATA_DIR=$DEPLOY/data
COCO_RESULTS_DIR=$DEPLOY/results
COCO_MILESTONE_DIR=$DEPLOY/milestone
LOCAL_RATINGS_REPO=$STACK/repo.git
SITE_URL=$COCODB
ALLOWED_HOSTS=127.0.0.1,localhost
ROSTER_API_TOKEN=local-roster-token
SUBMISSION_API_TOKEN=local-submission-token
BAXTER_SYNC_URL=$BAXTER_URL/api/sync/
SYNC_TRIGGER_TOKEN=local-sync-token
EOF
}

baxter_env() {
    cat <<EOF
DATABASE_URL=sqlite:///$STACK/baxter.sqlite3
ALLOWED_HOSTS=127.0.0.1,localhost
ROSTER_API_URL=$COCODB/api/roster/
ROSTER_API_TOKEN=local-roster-token
SUBMISSION_API_TOKEN=local-submission-token
SYNC_TRIGGER_TOKEN=local-sync-token
PLAYERDB_URL=$COCODB
EOF
}

# Run a command with one side's environment.
in_cocodb() { (cd "$RATINGS" && env $(cocodb_env) uv run --extra web python web/manage.py "$@"); }
in_baxter() { (cd "$BAXTER" && env $(baxter_env) uv run --no-sync python manage.py "$@"); }

deploy() {
    # The build: main's files, exactly, as Dokku would check them out.
    rm -rf "$DEPLOY"
    mkdir -p "$DEPLOY"
    git --git-dir "$STACK/repo.git" archive main | tar -x -C "$DEPLOY"
    # Release phase (Procfile), then postdeploy (app.json).
    in_cocodb migrate --noinput
    in_cocodb import_csv --current "$DEPLOY/data/players.csv"
    in_cocodb build_db
    in_cocodb advance_submissions
    in_cocodb notify_baxter
}

running() { [[ -f $STACK/$1.pid ]] && kill -0 "$(cat "$STACK/$1.pid")" 2>/dev/null; }

serve() {  # name port dir command...
    local name=$1 port=$2 dir=$3
    shift 3
    if running "$name"; then
        echo "$name already running (pid $(cat "$STACK/$name.pid"))"
        return
    fi
    if ss -ltn "sport = :$port" | grep -q LISTEN; then
        echo "port $port is taken by something else; set ${name^^}_PORT" >&2
        exit 1
    fi
    # exec, so the pid is the server itself and not a uv wrapper.
    (cd "$dir" && exec "$@" runserver "127.0.0.1:$port" --noreload) \
        >"$STACK/$name.log" 2>&1 &
    echo $! >"$STACK/$name.pid"
    echo "$name on http://127.0.0.1:$port (log: $STACK/$name.log)"
}

start() {
    serve cocodb "$COCODB_PORT" "$RATINGS/web" env $(cocodb_env) "$RATINGS/.venv/bin/python" manage.py
    serve baxter "$BAXTER_PORT" "$BAXTER" env $(baxter_env) "$BAXTER/.venv/bin/python" manage.py
}

stop() {
    for name in baxter cocodb; do
        if running "$name"; then
            kill "$(cat "$STACK/$name.pid")"
            echo "stopped $name"
        fi
        rm -f "$STACK/$name.pid"
    done
}

setup() {
    stop
    rm -rf "$STACK"
    mkdir -p "$STACK"
    # The repo: this checkout's HEAD, as if it were what GitHub's main holds.
    git clone --quiet --bare --single-branch --branch "$(git -C "$RATINGS" branch --show-current)" \
        "$RATINGS" "$STACK/repo.git"
    git --git-dir "$STACK/repo.git" symbolic-ref HEAD refs/heads/main 2>/dev/null || true
    if ! git --git-dir "$STACK/repo.git" rev-parse -q --verify refs/heads/main >/dev/null; then
        git --git-dir "$STACK/repo.git" branch main HEAD
    fi
    deploy
    in_cocodb shell -c "
from accounts.models import User
User.objects.create_superuser('local-staff', 'staff@localhost', 'local-staff-pass')"

    sqlite3 "$BAXTER_DB_SOURCE" ".backup '$STACK/baxter.sqlite3'"
    in_baxter migrate --noinput
    in_baxter shell -c "
from users.models import User
User.objects.filter(username='local-director').delete()
User.objects.create_superuser('local-director', 'director@localhost', 'local-director-pass')"
    echo "stack ready in $STACK; next: $0 start"
}

case ${1:-} in
    setup) setup ;;
    start) start ;;
    stop) stop ;;
    deploy) deploy ;;
    env)
        case ${2:-} in
            baxter) baxter_env ;;
            cocodb) cocodb_env ;;
            *) echo "usage: $0 env baxter|cocodb" >&2; exit 2 ;;
        esac
        ;;
    *) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
