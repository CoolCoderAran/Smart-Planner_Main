"""What a server has to cope with: a database that is away for a while, a health check every few seconds, a start before
the database is there, an engine that crashes. tests/smoke.py does the same with the real containers."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection

import psycopg
import pytest

import db
import engine_client
import health
from support.sidecar import Sidecar
from support.wire import Wire

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")


@pytest.fixture(autouse=True)
def fresh_look(monkeypatch):
    """The health check doesn't remember the last test."""
    monkeypatch.setattr(health, "KEEP_SECONDS", 0)
    monkeypatch.setattr(health, "_last", (0.0, None))


@pytest.fixture
def wire(app, monkeypatch):
    """The app reaches the database through this line."""
    line = Wire(os.environ["DATABASE_URL"])
    monkeypatch.setenv("DATABASE_URL", line.url)
    monkeypatch.setattr(db, "_pool", None)
    for name, seconds in (("WAIT_SECONDS", 1.0), ("WAIT_WHILE_DOWN", 0.1), ("RECONNECT_SECONDS", 0.5)):
        monkeypatch.setattr(db, name, seconds)
    yield line
    db.close_pool()
    line.cut()


def until(ask, seconds=20):
    """Ask until the answer is true, and return it."""
    end, pause = time.monotonic() + seconds, threading.Event()
    while not (answer := ask()):
        assert time.monotonic() < end, "waited in vain"
        pause.wait(0.05)
    return answer


# --------------------------------------------------------------------------- the database is away
def test_an_outage_is_a_quick_and_clean_503_and_ends_by_itself(make_client, wire, caplog):
    student = make_client()
    assert student.raw.get("/dashboard").status_code == 200
    wire.cut()
    student.raw.get("/dashboard")                                       # this one finds out
    started = time.monotonic()
    page, script, public = student.raw.get("/planner"), student.get("/planner/view"), student.app.test_client().get("/login")
    assert time.monotonic() - started < 2.0                             # nobody waits long for what isn't there
    text = page.get_data(as_text=True)
    assert page.status_code == 503 and page.headers["Retry-After"] == "5" and "Back in a moment" in text and "Your work is safe" in text
    assert (script.status_code, script.get_json()["code"]) == (503, "DATABASE_UNAVAILABLE")
    assert public.status_code == 200                                    # needs nothing from it
    assert "The database can't be reached" in caplog.text and not any(r.exc_info for r in caplog.records)        # one line each: there may be thousands
    wire.mend()
    until(lambda: student.raw.get("/dashboard").status_code == 200)


def test_a_site_that_starts_during_an_outage_recovers_with_it(anon, wire, monkeypatch):
    """The first request has to look at the schema."""
    parts = [name for name in vars(db) if name.endswith("_ready")]
    assert len(parts) == 6
    for name in parts:
        monkeypatch.setattr(db, name, False)
    wire.cut()
    assert anon.get("/login").status_code == 503 and not any(getattr(db, name) for name in parts)
    wire.mend()
    until(lambda: anon.get("/login").status_code == 200)
    assert all(getattr(db, name) for name in parts)


def test_a_connection_that_breaks_in_the_middle_is_an_outage_too(make_client, wire, monkeypatch):
    import planner_view
    student, real = make_client(), planner_view.build_view

    def build_view(*args, **kw):
        wire.cut()
        return real(*args, **kw)
    monkeypatch.setattr(planner_view, "build_view", build_view)
    assert student.get("/planner/view").status_code == 503


@pytest.mark.parametrize("error, away", [
    (psycopg.OperationalError("server closed the connection unexpectedly"), True), (db.PoolTimeout("couldn't get a connection"), True),
    (psycopg.errors.AdminShutdown(), True), (psycopg.errors.CannotConnectNow(), True), (psycopg.errors.TooManyConnections(), True),
    (psycopg.errors.QueryCanceled(), False), (psycopg.errors.LockNotAvailable(), False), (psycopg.errors.DiskFull(), False),
    (psycopg.errors.UniqueViolation(), False), (RuntimeError("bug"), False)], ids=lambda x: type(x).__name__)
def test_what_counts_as_an_outage(error, away):
    assert db.unreachable(error) is away


# --------------------------------------------------------------------------- the health check
def test_the_health_check(anon, monkeypatch):
    r = anon.get("/healthz")
    assert (r.status_code, r.get_json()) == (200, {"status": "ok", "database": "up", "engine": "off"})
    assert "Set-Cookie" not in r.headers and r.headers["Cache-Control"] == "no-store"
    monkeypatch.setenv("DATABASE_URL", "postgresql://ada:hunter2@127.0.0.1:1/none")
    r = anon.get("/healthz")
    assert (r.status_code, r.get_json()) == (503, {"status": "unavailable", "database": "down", "engine": "off"})


def test_a_busy_site_is_healthy(anon, wire):
    with db.get_pool().connection():
        db.get_pool().resize(1, 1)
        assert anon.get("/healthz").status_code == 200


def test_asking_often_costs_nothing(anon, monkeypatch):
    asked = []
    monkeypatch.setattr(health, "KEEP_SECONDS", 60)
    monkeypatch.setattr(db, "ping", lambda: asked.append(1))
    assert [anon.get("/healthz").status_code for _ in range(5)] == [200] * 5 and len(asked) == 1


def test_the_state_of_the_engine(anon, monkeypatch, engine_binary, tmp_path):
    def state():
        r = anon.get("/healthz")
        assert r.status_code == 200                                     # whatever it is, Python can do its work
        return r.get_json()["engine"]
    engine = Sidecar(engine_binary, f"unix://{tmp_path}/engine.sock")
    monkeypatch.setenv("GO_ENGINE_URL", engine.url)
    monkeypatch.setenv("USE_GO_ENGINE", "1")
    assert state() == "up"
    monkeypatch.setattr(engine_client, "ENGINE_VERSION", "another")
    assert state() == "down"
    engine.stop()
    assert state() == "down"
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    assert state() == "off"


# --------------------------------------------------------------------------- start.sh
class Site:
    """``start.sh`` in a folder of its own: this checkout with an engine, and without anybody's .env."""

    def __init__(self, folder, engine, url, **env):
        for name in ("backend", "templates", "static", "gunicorn.conf.py"):
            (folder / name).symlink_to(os.path.join(ROOT, name))
        (folder / "start.sh").write_bytes(open(os.path.join(ROOT, "start.sh"), "rb").read())
        (folder / "start.sh").chmod(0o755)
        if engine:
            (folder / "bin").mkdir()
            (folder / "bin" / "engine").symlink_to(engine)
        self.port, self.engine_port, self.log = Wire(url, connected=False).port, Wire(url, connected=False).port, folder / "log"
        with open(os.path.join(ROOT, ".env.example"), encoding="utf-8") as file:        # as docker compose passes them on: blank is "", not missing
            example = dict(line.rstrip("\n").split("=", 1) for line in file if line[0] not in "#\n")
        self.process = subprocess.Popen(["./start.sh"], cwd=folder, stdout=open(self.log, "w"), stderr=subprocess.STDOUT, env={
            **example, "PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin", "SECRET_KEY": "k", "DATABASE_URL": url, "PORT": str(self.port),
            "GO_ENGINE_URL": f"http://127.0.0.1:{self.engine_port}", "PYTHONDONTWRITEBYTECODE": "1", **env})

    def ask(self, path, port=None):
        conn = HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, response.read().decode()
        except OSError:
            return 0, ""
        finally:
            conn.close()

    def health(self):
        status, body = self.ask("/healthz")
        return status and {"code": status, **json.loads(body)}

    def engine(self):
        """The process id of the engine, if there is one."""
        out = subprocess.run(["pgrep", "-f", "^bin/engine$"], capture_output=True, text=True).stdout.split()
        return [int(pid) for pid in out if os.readlink(f"/proc/{pid}/cwd") == os.path.realpath(self.log.parent)]


@pytest.fixture
def start(tmp_path, engine_binary):
    if not sys.platform.startswith("linux"):
        pytest.skip("start.sh is for servers, and this looks at /proc")
    sites = []

    def begin(url, engine=True, **env):
        sites.append(Site(tmp_path, engine and engine_binary, url, **env))
        return sites[-1]
    yield begin
    for site in sites:
        site.process.terminate()
        site.process.wait(30)


def test_a_start_before_the_database_an_engine_that_crashes_and_a_stop(start, scratch_database):
    line = Wire(scratch_database("cold"), connected=False)
    site = start(line.url)
    down = until(site.health)
    assert {**down, "engine": ""} == {"code": 503, "status": "unavailable", "database": "down", "engine": ""}
    assert site.ask("/planner")[0] == 503 and "Starting without the database" in site.log.read_text()
    line.mend()                                                         # it is there, and empty
    until(lambda: site.ask("/planner")[0] == 302)                       # to the sign-in page: the tables have been made
    with psycopg.connect(line.url) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == len(db._migration_files())
        assert conn.execute("SELECT count(*) FROM achievements").fetchone()[0] > 40

    until(lambda: site.health()["engine"] == "up")
    (pid,) = site.engine()
    os.kill(pid, signal.SIGKILL)
    until(lambda: site.engine() not in ([], [pid]) and site.health()["engine"] == "up")
    site.process.send_signal(signal.SIGTERM)
    assert site.process.wait(20) == 0 and site.ask("/healthz")[0] == 0
    until(lambda: site.engine() == [])                                  # nothing is left behind
    line.cut()


@pytest.mark.parametrize("engine, env", [(True, {"USE_GO_ENGINE": "0", "WEB_CONCURRENCY": "3"}), (False, {})], ids=["switched off, three processes", "not built"])
def test_without_the_engine(start, scratch_database, engine, env):
    site = start(scratch_database("plain"), engine=engine, **env)
    assert until(site.health) == {"code": 200, "status": "ok", "database": "up", "engine": "off"} and site.engine() == []
    assert ("There is no bin/engine" in site.log.read_text()) is not engine


def test_a_schema_that_cannot_be_applied_stops_the_start(start, scratch_database):
    """The host keeps the version that works, then."""
    url = scratch_database("broken")
    with psycopg.connect(url) as conn:
        conn.execute("CREATE VIEW users AS SELECT 1 AS id")
    site = start(url)
    assert site.process.wait(30) not in (0, 75) and site.engine() == [] and "WrongObjectType" in site.log.read_text()


def test_init_db_says_when_there_is_no_database(app, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://ada:hunter2@127.0.0.1:1/none")
    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "WAIT_SECONDS", 0.3)
    result = app.test_cli_runner().invoke(args=["init-db"])
    db.close_pool()
    assert result.exit_code == 75 and "can't be reached" in result.output and "hunter2" not in result.output


def test_init_db_passes_other_errors_on(app, monkeypatch):
    def broken():
        raise psycopg.errors.UndefinedTable("relation does not exist")
    monkeypatch.setattr(db, "init_db", broken)
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code == 1 and isinstance(result.exception, psycopg.errors.UndefinedTable)
