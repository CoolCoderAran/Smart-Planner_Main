"""pytest setup: backend modules are imported as top-level modules (as app.py does).

Only the pure-Python suites (tests/test_*.py) are collected by pytest; the PostgreSQL suites
(tests/intel_*.py, mc1_*.py, part*.py) are standalone scripts run by tests/run_*.sh."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
