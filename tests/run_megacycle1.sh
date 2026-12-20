#!/usr/bin/env bash
# MegaCycle 1 verification. Needs a THROWAWAY PostgreSQL:  DATABASE_URL=postgresql://user:pw@host/db
# Every Python suite is expected to finish well inside 20 s.  Browser suites need: npm i --no-save jsdom
set -u
cd "$(dirname "$0")/.."
PY=${PYTHON:-python}
fail=0
for t in mc1_google mc1_microsoft mc1_apple mc1_ics mc1_routes; do
  echo "== $t"; timeout 20 $PY tests/$t.py || fail=1
done
echo "== mc1_migration_lock (fresh processes)"; timeout 90 $PY tests/mc1_migration_lock.py || fail=1
echo "== browser: /calendar UI"
$PY tests/browser/dump_calendar.py >/dev/null && (cd tests/browser && timeout 90 node calendar.test.js) || fail=1
exit $fail


