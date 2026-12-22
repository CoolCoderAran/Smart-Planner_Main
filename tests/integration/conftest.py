"""Integration layer: every test runs against the real Flask app on the session's fresh,
fully-migrated PostgreSQL database (see tests/conftest.py)."""
import pytest

from support.dbtools import pool_in_use, wait_for_idle_pool


@pytest.fixture(autouse=True)
def _real_database(app):
    """Fail the test that leaks a pooled connection (a request path that forgets to give one
    back would exhaust the pool in production)."""
    before = pool_in_use()
    yield
    leaked = wait_for_idle_pool()
    assert leaked <= before, f"{leaked} PostgreSQL connection(s) left checked out of the pool"


@pytest.fixture(autouse=True)
def _no_hidden_500s(request, caplog):
    """The app turns any unexpected exception into a generic 500 (so users never see a trace).
    That would also hide crashes from tests, so every integration test fails if the app logged
    one, unless it is marked ``allows_500`` (tests that inject a failure on purpose)."""
    yield
    if request.node.get_closest_marker("allows_500"):
        return
    crashes = [r for r in caplog.get_records("call") if r.name == "app" and r.getMessage() == "Unexpected error"]
    assert not crashes, "the app answered 500 UNEXPECTED_ERROR:\n" + "\n\n".join(
        (r.exc_text or "") for r in crashes)
