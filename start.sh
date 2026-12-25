#!/bin/sh
# Syllabix in production: brings the database up to date, then runs Gunicorn with the Go engine beside it. The same for
# Docker, Docker Compose, Render and a plain server. Settings: .env.example, gunicorn.conf.py
#
#   USE_GO_ENGINE=0 ./start.sh      everything in Python (the way back if anything is wrong with the engine)
set -u
cd "$(dirname "$0")" || exit 1
if [ -f .env ] && [ -z "${ENV_FILE_READ:-}" ]; then     # what is set already counts more than the file
    ENV_FILE_READ=1 exec python -m dotenv run --no-override -- "./$(basename "$0")"
fi
export FLASK_ENV="${FLASK_ENV:-production}" USE_GO_ENGINE="${USE_GO_ENGINE:-1}" GO_ENGINE_TIMEOUT_MS="${GO_ENGINE_TIMEOUT_MS:-400}"

[ -n "${WEB_CONCURRENCY:-}" ] || unset WEB_CONCURRENCY  # Gunicorn reads it, too, and can't cope with a blank one

on() { case "$(printf %s "$1" | tr -d ' ' | tr '[:upper:]' '[:lower:]')" in 1 | true | yes | on) ;; *) return 1 ;; esac; }

web="" engine="" stopping=""
trap 'stopping=1; [ -z "$web" ] || kill -TERM "$web"' TERM
trap 'stopping=1; [ -z "$web" ] || kill -INT "$web"' INT

python -m flask --app backend/app.py init-db            # deletes old demo accounts, too: nothing else has to clean up
code=$?
if [ "$code" = 75 ]; then
    echo "Starting without the database: pages say so, and the schema is checked when it is back." >&2
elif [ "$code" != 0 ]; then                             # the host keeps the last version that works
    exit "$code"
fi
[ -z "$stopping" ] || exit 0

run_engine() {                                          # and start it again whenever it stops
    trap 'kill "$running" 2>/dev/null; exit 0' TERM
    while :; do
        GOMAXPROCS="${GOMAXPROCS:-1}" GOMEMLIMIT="${GOMEMLIMIT:-64MiB}" bin/engine &
        running=$!
        wait "$running"
        echo "The Go engine has stopped ($?). Python does its work until it is back in a second." >&2
        sleep 1 &
        running=$!
        wait "$running"
    done
}
if on "$USE_GO_ENGINE" || on "${USE_GO_AI_STREAM:-}"; then
    if [ -x bin/engine ]; then
        run_engine &
        engine=$!
    else
        echo "There is no bin/engine: everything runs in Python." >&2
        export USE_GO_ENGINE=0 USE_GO_AI_STREAM=0
    fi
fi

python -m gunicorn -c gunicorn.conf.py &
web=$!
while :; do
    wait "$web"
    code=$?
    kill -0 "$web" 2>/dev/null || break                 # otherwise it was only a signal, and it still has work to finish
done
[ -z "$engine" ] || kill "$engine" 2>/dev/null
exit "$code"
