"""Build and run the Go sidecar (``engine-go/``) for tests."""
import json
import os
import shutil
import subprocess
from http.client import HTTPConnection

import pytest

SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "engine-go")


def binary(target):
    """Path of an engine: GO_ENGINE_BIN, or built from source. Skips the test where neither is possible."""
    if os.environ.get("GO_ENGINE_BIN"):
        return os.environ["GO_ENGINE_BIN"]
    go = shutil.which("go") or shutil.which("go", path="/usr/local/go/bin")
    if go is None:
        pytest.skip("needs Go 1.25 or later on PATH (https://go.dev/dl), or GO_ENGINE_BIN=<built engine>")
    out = subprocess.run([go, "build", "-o", target, "./cmd/engine"], cwd=SOURCE, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, f"engine-go does not build:\n{out.stderr}"
    return target


class Sidecar:
    """A running engine. ``url`` is its GO_ENGINE_URL."""

    def __init__(self, path, url, **env):
        self.url = url
        self.process = subprocess.Popen([path, "-listen", url], env={"PATH": os.environ["PATH"], **env},
                                        stderr=subprocess.PIPE, text=True)
        self.log = self.process.stderr.readline()         # "... listening on <address>", or why it can't
        assert "listening on" in self.log, self.log
        self.address = self.log.rsplit(" ", 1)[1].strip()

    def stop(self):
        self.process.terminate()
        _out, rest = self.process.communicate(timeout=20)
        return self.process.returncode, self.log + rest


def request(address, method, path, body=None, **headers):
    """``(status, reply)`` of one plain request to a sidecar on TCP; the reply is text unless it is JSON."""
    host, port = address.rsplit(":", 1)
    conn = HTTPConnection(host, int(port), timeout=30)
    try:
        data = body if isinstance(body, (bytes, str, type(None))) else json.dumps(body)
        conn.request(method, path, data, {k.replace("_", "-"): v for k, v in headers.items()})
        response = conn.getresponse()
        text = response.read().decode()
        return response.status, json.loads(text) if response.getheader("Content-Type") == "application/json" else text
    finally:
        conn.close()
