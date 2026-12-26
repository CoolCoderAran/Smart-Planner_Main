"""The pages that everybody can open, in a real headless browser at three sizes (tests/e2e/public.e2e.js)."""
import os

import pytest

from support.node import E2E, checks_from, run_node


@pytest.mark.slow
def test_the_pages_that_everybody_can_open(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    code, stdout, stderr = run_node(node, os.path.join(E2E, "public.e2e.js"), [live_server], env=playwright_node)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 149, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"
    assert sql.scalar("SELECT count(*) FROM newsletter_subscribers WHERE email LIKE 'public-%%@e2e.test'") == 3
