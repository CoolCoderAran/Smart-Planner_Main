"""The cold start, as on a server: docker-compose.yml on half a processor with an empty database, and then everything that
can happen to it. Needs Docker and nothing else, touches no other containers, and cleans up after itself.

    python tests/smoke.py              builds the image first
    python tests/smoke.py --no-build   takes the image "syllabix" that is there
"""
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PORT = int(os.environ.get("SMOKE_PORT", 18000))
SECRETS = {"SECRET_KEY": secrets.token_hex(32), "POSTGRES_PASSWORD": secrets.token_hex(16)}
PASSWORD = f"Aa1-{secrets.token_urlsafe(12)}"
ROWS = """SELECT relname || ' ' || (xpath('/row/n/text()', query_to_xml('SELECT count(*) AS n FROM ' || relname, false, true, '')))[1]
           FROM pg_stat_user_tables ORDER BY relname"""
failed = []


def check(what, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + what + (f"  [{detail}]" if detail != "" else ""), flush=True)
    if not ok:
        failed.append(what)


def compose(*args, **env):
    done = subprocess.run(["docker", "compose", "-p", "syllabix-smoke", *args], cwd=folder, capture_output=True, text=True, env={**os.environ, **env})
    if done.returncode:
        raise SystemExit(f"docker compose {' '.join(args)}\n{done.stdout}{done.stderr}")
    return done.stdout


def example():
    """What is in .env after ``cp .env.example .env``: many blank lines."""
    with open(os.path.join(ROOT, ".env.example"), encoding="utf-8") as file:
        return dict(line.rstrip("\n").split("=", 1) for line in file if line[0] not in "#\n")


class Browser:
    """Keeps cookies, also those that are only for HTTPS: in production a proxy in front adds that."""
    cookies = {}

    def ask(self, method, path, body=None, timeout=30):
        """``(status, body, seconds)``; status 0 if there is no answer."""
        started, conn = time.monotonic(), http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items()), "X-Requested-With": "XMLHttpRequest"} if body is not None else {
            "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        if body is not None:
            headers.update({"Content-Type": "application/json", "X-CSRF-Token": self.token})
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            for line in response.headers.get_all("Set-Cookie") or ():
                name, value = line.split(";")[0].split("=", 1)
                self.cookies[name], self.flags = value, line
            text = response.read().decode()
            return response.status, json.loads(text) if "json" in response.headers.get("Content-Type", "") else text, time.monotonic() - started
        except (OSError, http.client.HTTPException) as exc:
            return 0, repr(exc), time.monotonic() - started
        finally:
            conn.close()

    def until(self, wanted, seconds, path="/healthz"):
        """Ask again and again; how long it took until ``wanted(status, body)``."""
        started = time.monotonic()
        while time.monotonic() < started + seconds:
            status, body, _took = self.ask("GET", path, timeout=5)
            if wanted(status, body):
                return time.monotonic() - started
            time.sleep(0.25)
        raise SystemExit(f"{path} is still {status} {str(body)[:300]} after {seconds} s\n" + compose("logs", "--tail", "60", "web"))


def health(**wanted):
    return lambda status, body: isinstance(body, dict) and {**body, "code": status}.items() >= wanted.items()


def plan(browser):
    """Rebalance and Rescue, and how long they take together."""
    a, one, first = browser.ask("POST", "/api/intelligence/rebalance", {})
    b, two, second = browser.ask("POST", "/api/rescue/propose", {})
    return a == b == 200 and bool(one.get("options")) and len(two.get("plans", ())) == 3, first + second


def run():
    browser = Browser()
    started = time.monotonic()
    compose("up", "-d", "--no-build")
    browser.until(health(code=200, status="ok", database="up", engine="up"), 120)
    check("a clean database and half a processor: healthy, with the engine", True, f"{time.monotonic() - started:.1f} s, PostgreSQL included")

    status, page, _took = browser.ask("GET", "/signup")
    browser.token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    status, reply, _took = browser.ask("POST", "/signup", {"email": "smoke@example.com", "password": PASSWORD})
    check("somebody signs up", status == 200 and reply.get("success"), status)
    browser.token = re.search(r'name="csrf-token" content="([^"]+)"', browser.ask("GET", "/dashboard")[1]).group(1)
    check("the cookie is for HTTPS only", "Secure" in browser.flags and "HttpOnly" in browser.flags)
    status, reply, _took = browser.ask("POST", "/api/onboarding/complete", {"study_mode": "balanced", "sample": "semester"})
    check("and gets a sample semester", status == 200 and reply["sample"]["seeded"], status)
    times = {path: browser.ask("GET", path) for path in ("/dashboard", "/planner", "/calendar", "/focus", "/analytics", "/ai", "/settings", "/docs")}
    check("every page opens", all(s == 200 for s, _body, _took in times.values()), ", ".join(f"{p} {t * 1000:.0f} ms" for p, (_s, _b, t) in times.items()))
    ok, with_engine = plan(browser)
    check("Rebalance and Rescue with the engine", ok, f"{with_engine:.2f} s")

    ports = compose("ps", "--format", "{{.Ports}}").split()
    check("only this machine reaches the site, and nobody the database", all("->" not in p or p.startswith("127.0.0.1:") for p in ports), " ".join(ports))
    outside = "import http.client as h, socket\nfor port in (8000, 8088):\n s = socket.socket(); s.settimeout(2); print(port, s.connect_ex((socket.gethostname(), port)))"
    seen = compose("exec", "-T", "web", "python", "-c", outside).split("\n")
    check("the engine listens on loopback only", seen[0] == "8000 0" and seen[1] != "8088 0", " | ".join(seen))

    compose("exec", "-T", "web", "sh", "-c", "for p in /proc/[0-9]*; do [ \"$(readlink $p/exe)\" != /srv/syllabix/bin/engine ] || kill -9 ${p#/proc/}; done")
    ok, without = plan(browser)
    check("the engine is killed: Python answers", ok, f"{without:.2f} s")
    started = time.monotonic()
    while subprocess.run(["docker", "exec", "syllabix-smoke-web-1", "bin/engine", "-healthcheck"], capture_output=True).returncode and time.monotonic() < started + 20:
        time.sleep(0.25)
    check("and the engine is back", "The Go engine has stopped (137)" in compose("logs", "web") and time.monotonic() < started + 20)

    before = compose("exec", "-T", "db", "psql", "-U", "syllabix", "-Atc", ROWS)
    compose("stop", "-t", "5", "db")
    browser.until(health(code=503, database="down"), 20)
    answers = [browser.ask("GET", path) for path in ("/dashboard", "/planner", "/dashboard")]
    check("the database is gone: a clean 503, soon", all(s == 503 and "Back in a moment" in body for s, body, _took in answers), ", ".join(f"{t:.1f} s" for _s, _b, t in answers))
    status, body, _took = browser.ask("POST", "/api/intelligence/rebalance", {})
    check("scripts get a code", status == 503 and body.get("code") == "DATABASE_UNAVAILABLE", body)
    compose("start", "db")
    check("the database is back: so is the site", True, f"{browser.until(lambda status, _body: status == 200, 40, '/dashboard'):.1f} s later")

    # the commands of RELEASE_CHECKLIST.md
    backup = os.path.join(folder, "syllabix.dump")
    base = ["docker", "compose", "-p", "syllabix-smoke", "exec", "-T", "db"]
    with open(backup, "wb") as file:
        subprocess.run([*base, "pg_dump", "-U", "syllabix", "-Fc", "syllabix"], cwd=folder, stdout=file, check=True)
    compose("exec", "-T", "db", "createdb", "-U", "syllabix", "restored")
    with open(backup, "rb") as file:
        subprocess.run([*base, "pg_restore", "-U", "syllabix", "--no-owner", "--exit-on-error", "-d", "restored"], cwd=folder, stdin=file, check=True)
    after = compose("exec", "-T", "db", "psql", "-U", "syllabix", "-d", "restored", "-Atc", ROWS)
    check("a backup is restored with every row", before == after and "users 1" in after.split("\n"),
          f"{os.path.getsize(backup) // 1024} KB, {len(after.splitlines())} tables, {sum(int(line.split()[1]) for line in after.splitlines())} rows")

    logs = compose("logs", "web", "db")                     # those of the first container go with it
    started = time.monotonic()
    compose("up", "-d", "--no-build", "web", USE_GO_ENGINE="0")
    browser.until(health(code=200, engine="off"), 60)
    check("USE_GO_ENGINE=0: back to Python", True, f"{time.monotonic() - started:.1f} s")
    ok, python = plan(browser)
    check("the student is still signed in, and plans are made", ok, f"{python:.2f} s")

    memory = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", "syllabix-smoke-web-1"], capture_output=True, text=True).stdout.strip()
    started = time.monotonic()
    compose("stop", "web")
    state = subprocess.run(["docker", "inspect", "-f", "{{.State.ExitCode}} {{.State.OOMKilled}}", "syllabix-smoke-web-1"], capture_output=True, text=True).stdout.strip()
    check("it stops when asked to", state == "0 false", f"{time.monotonic() - started:.1f} s; memory {memory}")
    logs += compose("logs", "web")
    check("no secret is in the logs", not any(s in logs for s in (*SECRETS.values(), PASSWORD, browser.token)), f"{len(logs.splitlines())} lines")
    crashes = re.findall(r"([^\n]*)\n[^\n]*Traceback[^\0]*?\n[^\n|]*\| (\w[\w.]*: [^\n]*)", logs)
    check("and no crash", not crashes, crashes[:3] or "")


if "--no-build" not in sys.argv:
    subprocess.run(["docker", "build", "-t", "syllabix", ROOT], check=True)
with tempfile.TemporaryDirectory() as folder:               # with a .env of its own; yours is not touched
    shutil.copy(os.path.join(ROOT, "docker-compose.yml"), folder)
    with open(os.path.join(folder, ".env"), "w", encoding="utf-8") as file:
        file.writelines(f"{name}={value}\n" for name, value in {**example(), **SECRETS, "WEB_PORT": PORT, "APP_BASE_URL": "https://smoke.example.com"}.items())
    try:
        run()
    finally:
        compose("down", "-v", "--timeout", "5")
print(f"\n{'FAILED: ' + ', '.join(failed) if failed else 'All good.'}")
sys.exit(bool(failed))
