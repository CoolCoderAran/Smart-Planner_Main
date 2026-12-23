"""The pages for a forgotten password in headless Chromium (tests/e2e/password_reset.e2e.js)."""
import os
import uuid

import db
import password_reset
from support.node import E2E, checks_from, run_node


def test_a_student_sets_a_new_password(node, playwright_node, live_server, make_user, sql, caplog):
    caplog.set_level("INFO")
    sql("DELETE FROM auth_throttle")
    email = f"reset-{uuid.uuid4().hex[:8]}@e2e.test"
    make_user(email=email)
    with db.get_pool().connection() as conn:
        path = f"/reset-password/{password_reset.issue(conn, email)}"
    code, stdout, stderr = run_node(node, os.path.join(E2E, "password_reset.e2e.js"), [live_server, email, path, "Br4nd-New-Passw0rd#"],
                                    env=playwright_node, timeout=120)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 11, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"
    assert '"GET /reset-password/... HTTP/1.1" 200' in caplog.text and path not in caplog.text    # the server's own log
