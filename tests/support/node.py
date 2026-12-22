"""Running the Node-based browser suites (Playwright and jsdom) from pytest."""
import os
import subprocess

E2E = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "e2e")


def run_node(node, script, args=(), env=None, timeout=240):
    """Run a Node script; returns (returncode, stdout, stderr)."""
    out = subprocess.run([node, script, *map(str, args)], env=env, capture_output=True, text=True, timeout=timeout, cwd=E2E)
    return out.returncode, out.stdout, out.stderr


def checks_from(stdout):
    """PASS/FAIL lines printed by the Node suites -> (passed names, failed lines)."""
    passed = [line[5:] for line in stdout.splitlines() if line.startswith("PASS ")]
    failed = [line for line in stdout.splitlines() if line.startswith("FAIL ")]
    return passed, failed
