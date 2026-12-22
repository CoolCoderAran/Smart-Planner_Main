"""E2E layer: real browsers driven through Node.

* Playwright (headless Chromium) scripts in tests/e2e/*.e2e.js run against a LIVE Syllabix
  server started in-process on the session's fresh PostgreSQL database.
* jsdom suites in tests/e2e/jsdom/ run the real static JS against real rendered pages and
  recorded API payloads (written by tests/e2e/test_jsdom_suites.py).

Prerequisites (each missing one skips its tests with the fix in the reason):
    node                      on PATH
    playwright (Node)         global install or `npm i -g playwright && npx playwright install chromium`
    jsdom                     `npm ci --prefix tests/e2e`
"""
import json
import os
import shutil
import socket
import subprocess
import threading

import pytest

from support.node import E2E

ROOT = os.path.dirname(os.path.dirname(E2E))


def _global_node_root():
    npm = shutil.which("npm")
    if not npm:
        return ""
    try:
        return subprocess.run([npm, "root", "-g"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


@pytest.fixture(scope="session")
def node():
    path = shutil.which("node")
    if not path:
        pytest.skip("node is not installed")
    return path


@pytest.fixture(scope="session")
def node_env(node):
    roots = [os.path.join(E2E, "node_modules"), _global_node_root(), os.environ.get("NODE_PATH", "")]
    env = dict(os.environ, NODE_PATH=os.pathsep.join(r for r in roots if r))
    return env


def _resolvable(node, env, module):
    out = subprocess.run([node, "-e", f"require.resolve({json.dumps(module)})"], env=env, capture_output=True, timeout=30)
    return out.returncode == 0


@pytest.fixture(scope="session")
def playwright_node(node, node_env):
    if not _resolvable(node, node_env, "playwright"):
        pytest.skip("Node Playwright not found: npm i -g playwright && npx playwright install chromium")
    return node_env


@pytest.fixture(scope="session")
def jsdom_node(node, node_env):
    if not _resolvable(node, node_env, "jsdom"):
        pytest.skip("jsdom not installed: npm ci --prefix tests/e2e")
    return node_env


@pytest.fixture(scope="session")
def built_assets():
    """static/landing-tailwind.css is a build artifact (build.sh compiles it with the repo's pinned
    Tailwind). Build it the same way if it's missing, so pages load exactly what production serves."""
    css = os.path.join(ROOT, "static", "landing-tailwind.css")
    if os.path.isfile(css) and os.path.getsize(css) > 0:
        return css
    tailwind = os.path.join(ROOT, "node_modules", ".bin", "tailwindcss")
    if not os.path.isfile(tailwind):
        pytest.skip("static/landing-tailwind.css isn't built: run `npm ci` (or build.sh) at the repo root")
    out = subprocess.run([tailwind, "--config", "tailwind.config.js", "--input", "frontend/landing-tailwind.src.css",
                          "--output", "static/landing-tailwind.css", "--minify"], cwd=ROOT, capture_output=True, text=True,
                         timeout=180)
    assert out.returncode == 0 and os.path.getsize(css) > 0, out.stderr[-800:]
    return css


@pytest.fixture(scope="session")
def live_server(app, built_assets):
    """The real app served over HTTP on an ephemeral port (Chromium refuses some fixed ports)."""
    from werkzeug.serving import make_server
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = make_server("127.0.0.1", port, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, name="e2e-live-server", daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    thread.join(10)
