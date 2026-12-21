#!/usr/bin/env bash
# Syllabix Intelligence v2 verification. Needs a THROWAWAY PostgreSQL:  DATABASE_URL=postgresql://user:pw@host/db
# Every suite is expected to finish well inside 20 s (the migration-lock suite starts fresh processes).
set -u
cd "$(dirname "$0")/.."
PY=${PYTHON:-python}
fail=0
for t in intel_scheduler intel_ingest intel_chat intel_terra_upgrades intel_revisions intel_sync intel_rules; do
  echo "== $t"; timeout 30 $PY tests/$t.py || fail=1
done
echo "== pytest: Lisp engine + symbolic MCTS (no database)"; timeout 120 $PY -m pytest -q tests/test_lisp_engine.py tests/test_symbolic_mcts.py || fail=1
echo "== intel_migration_lock (fresh processes)"; timeout 90 $PY tests/intel_migration_lock.py || fail=1
exit $fail
