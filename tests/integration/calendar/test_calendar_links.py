"""Calendar links that students type in, against a real server on this machine: a name that changes
its address after the check (DNS rebinding), servers that keep us waiting, odd links, and how much
of the site one account can keep busy with them."""
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from flask import g

import calendar_engine as engine
from calendar_providers import base, ics
from calendar_providers.base import ProviderError, PullResult
from calendar_providers.public_http import PublicAdapter
from support.calendar_fakes import vcal, vevent
from support.fakes import FakeResp

FEED = vcal(vevent("a@x", "Seminar", "20300603T100000Z", "20300603T110000Z"))
PUBLIC = "93.184.216.34"


@pytest.fixture
def server(monkeypatch):
    """A calendar server on this machine. Its answers are named after the path; ``server.seen`` has the requests."""
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            server.seen.append(self.path)
            body = FEED.encode()
            endless = {"/trickle": [("Content-Length", "100000")], "/chunks": [("Transfer-Encoding", "chunked")],
                       "/open-end": [("Connection", "close")]}
            if self.path == "/headers":
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            elif self.path in endless:
                self.send_response(200)
                for header in endless[self.path]:
                    self.send_header(*header)
                self.end_headers()
                self.wfile.write(b"FFFF\r\n" if self.path == "/chunks" else b"")
            else:
                self.send_response(302 if self.path == "/moved" else 200)
                self.send_header("Location", "http://[::1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                while not stop.wait(0.02):          # one more byte, for ever
                    self.wfile.write(b"x")
                    self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads, server.seen = True, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    yield server
    stop.set()
    server.shutdown()
    server.server_close()


def resolve(monkeypatch, *addresses):
    """Every lookup of a name gives the next address; the last one stays."""
    left = list(addresses)

    def getaddrinfo(host, port, *args, **kwargs):
        ip, to_port = left.pop(0) if len(left) > 1 else left[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, to_port or port))]
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def test_a_name_that_turns_private_after_the_check_gets_no_request(server, monkeypatch):
    resolve(monkeypatch, (PUBLIC, None), ("127.0.0.1", server.server_port))
    with pytest.raises(ProviderError) as info:
        ics.safe_fetch("http://rebind.example/latest/meta-data")
    assert info.value.code == "network" and server.seen == []


def test_a_proxy_in_the_own_network_is_no_private_address(server, monkeypatch):
    """Many servers reach the internet only through one. The address it is asked for has been checked before."""
    monkeypatch.delenv("no_proxy")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{server.server_port}")
    resolve(monkeypatch, (PUBLIC, None), ("127.0.0.1", server.server_port))
    assert ics.safe_fetch("http://school.example/feed.ics") == FEED and server.seen == ["http://school.example/feed.ics"]


def test_no_new_connection_is_opened_once_the_time_is_up(server, monkeypatch):
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    with PublicAdapter(60) as adapter:
        adapter._too_late()
        with pytest.raises(requests.ConnectionError):
            base.http.request("GET", f"http://127.0.0.1:{server.server_port}/feed.ics", adapter=adapter)
    assert server.seen == []


def test_an_ordinary_server_is_read_and_a_broken_redirect_is_a_clean_error(server, monkeypatch):
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    resolve(monkeypatch, ("127.0.0.1", server.server_port))
    assert ics.safe_fetch("http://calendar.example/feed.ics") == FEED
    with pytest.raises(ProviderError):
        ics.safe_fetch("http://calendar.example/moved")
    assert server.seen == ["/feed.ics", "/moved"]


@pytest.mark.parametrize("path", ["headers", "trickle", "chunks", "open-end"])
def test_a_server_that_sends_a_byte_now_and_then_is_hung_up_on(server, monkeypatch, path):
    """Each byte used to restart the timeout, so one link could keep a worker for days."""
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    monkeypatch.setattr(ics, "FETCH_DEADLINE", 0.3)
    resolve(monkeypatch, ("127.0.0.1", server.server_port))
    answer = []

    def fetch():
        try:
            answer.append(ics.safe_fetch(f"http://calendar.example/{path}"))
        except ProviderError as exc:
            answer.append(exc)
    thread = threading.Thread(target=fetch, daemon=True)
    thread.start()
    thread.join(10)
    assert answer and isinstance(answer[0], ProviderError) and answer[0].retryable


@pytest.mark.parametrize("url", ["http://example.com:99999/x", "http://[::1", "https://\u2100.com/", f"https://{'a' * 71}.example/",
                                 "http://100.64.0.1/"])
@pytest.mark.parametrize("subscribe", [False, True])
def test_odd_links_are_explained_not_a_crash(client, monkeypatch, url, subscribe):
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    r = client.post("/api/calendar/ics/import", {"url": url, "subscribe": subscribe})
    assert r.status_code == 400 and r.get_json()["code"] == "ICS_BAD_URL"


@pytest.fixture
def follow(client, monkeypatch):
    """``follow(n)`` -> the ids of n subscribed links. Their server answers with ``follow.feed``."""
    monkeypatch.setenv("CALENDAR_SYNC_INLINE", "1")
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    monkeypatch.setattr(base.http, "request", lambda *a, **kw: FakeResp(200, content=follow.feed.encode()))

    def follow(count):
        for n in range(count):
            r = client.post("/api/calendar/ics/import", {"url": f"https://calendar.example/{n}.ics", "subscribe": True})
            assert r.status_code == 201, r.get_json()
        return [c["id"] for c in r.get_json()["connections"]]
    follow.feed = FEED
    return follow


def test_the_number_of_links_is_limited(client, follow, monkeypatch):
    monkeypatch.setattr(engine, "MAX_LINKS", 2)
    follow(2)
    r = client.post("/api/calendar/ics/import", {"url": "https://calendar.example/third.ics", "subscribe": True})
    assert r.status_code == 400 and r.get_json()["code"] == "ICS_TOO_MANY"
    assert client.post("/api/calendar/ics/import", {"url": "https://calendar.example/0.ics", "subscribe": True}).status_code == 201


def test_a_second_manual_sync_waits_for_nobody(client, login, follow, monkeypatch):
    """Each one keeps a request thread and a database connection until the other server answers."""
    connection = follow(1)[0]
    answering, statuses = threading.Event(), []

    def slow(self, conn, window):
        for path in ("/api/calendar/sync", f"/api/calendar/connections/{connection}/sync", "/api/calendar/google/sync"):
            r = login(client.user_id).post(path)
            statuses.append((r.status_code, r.get_json()["code"]))
        answering.set()
        return PullResult(events=[], full=False)
    monkeypatch.setattr(ics.IcsProvider, "pull", slow)
    assert client.post("/api/calendar/sync").status_code == 200 and answering.is_set()
    assert statuses == [(409, "SYNC_RUNNING")] * 3
    monkeypatch.setattr(ics.IcsProvider, "pull", lambda self, conn, window: PullResult(events=[], full=False))
    assert client.post("/api/calendar/sync").status_code == 200            # and the turn is given back


def test_every_manual_sync_is_rate_limited(client, follow):
    connection = follow(1)[0]
    for path in ("/api/calendar/sync", f"/api/calendar/connections/{connection}/sync", "/api/calendar/google/sync"):
        assert client.post(path).status_code != 429
    for _ in range(17):
        assert client.post("/api/calendar/google/sync").status_code != 429
    assert {client.post(path).status_code for path in ("/api/calendar/sync", "/api/calendar/google/sync")} == {429}


def test_a_long_manual_sync_goes_on_in_the_background(client, follow, monkeypatch, sql):
    ids = follow(3)
    monkeypatch.setattr(engine, "MANUAL_SYNC_SECONDS", -1)
    assert client.post("/api/calendar/sync").get_json()["results"] == []
    assert [r["connection_id"] for r in sql("SELECT connection_id FROM sync_history WHERE user_id = %s AND trigger = 'auto' ORDER BY id",
                                            client.user_id)] == ids


def test_background_syncs_leave_database_connections_for_the_site(client, follow, monkeypatch):
    ids, everyone_came = follow(4), threading.Barrier(5)

    class Slots(threading.BoundedSemaphore):
        def __enter__(self):
            threading.Thread(target=everyone_came.wait, args=(10,), daemon=True).start()
            return super().__enter__()
    monkeypatch.setattr(engine, "_background", Slots(2))
    monkeypatch.delenv("CALENDAR_SYNC_INLINE")
    running, most, lock, come = [], [], threading.Lock(), threading.Event()

    def pull(self, conn, window):
        with lock:
            running.append(conn.source_url)
            most.append(len(running))
        come.wait(10)                       # until all four have asked for a slot
        with lock:
            running.remove(conn.source_url)
        return PullResult(events=[], full=False)
    monkeypatch.setattr(ics.IcsProvider, "pull", pull)
    for connection in ids:
        engine.sync_in_background(client.user_id, [connection])
    everyone_came.wait(10)
    come.set()
    engine.wait_for_pending(20)
    assert len(most) == 4 and max(most) <= 2


def test_no_database_connection_is_kept_while_a_link_is_downloaded(client, monkeypatch):
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    held = []

    def request(*args, **kwargs):
        held.append("db" in g)
        return FakeResp(200, content=FEED.encode())
    monkeypatch.setattr(base.http, "request", request)
    assert client.post("/api/calendar/ics/import", {"url": "https://calendar.example/feed.ics"}).status_code == 201
    assert held == [False]
