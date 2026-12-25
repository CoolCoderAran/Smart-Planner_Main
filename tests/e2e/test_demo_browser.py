"""The guest demo in a real headless browser (tests/e2e/demo.e2e.js): one click in, the banner in all four themes, one click out."""
import os

import pytest

from support.node import E2E, checks_from, run_node


@pytest.mark.slow
def test_into_the_demo_and_out_again(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    sql("DELETE FROM users WHERE is_demo")
    code, stdout, stderr = run_node(node, os.path.join(E2E, "demo.e2e.js"), [live_server], env=playwright_node)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 88, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"
    assert sql.scalar("SELECT count(*) FROM users WHERE is_demo") == 0                  # all of them left, and no double click made two
