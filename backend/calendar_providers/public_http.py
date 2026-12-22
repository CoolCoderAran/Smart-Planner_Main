"""HTTP for links that people type in: only to public addresses, and only for so long."""
import contextlib
import ipaddress
import os
import socket
import threading

import urllib3
from requests.adapters import HTTPAdapter


def private_allowed() -> bool:
    """Test-only escape hatch (never set in production): lets the suite use a local server."""
    return os.environ.get("ICS_ALLOW_PRIVATE_HOSTS") == "1"


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour or ip.is_site_local:      # Python calls these global
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


class PublicAdapter(HTTPAdapter):
    """For one download of at most ``seconds``: ``with PublicAdapter(25) as adapter: ...``

    It looks at the address each open connection really has. A name that was public when its link was
    checked can resolve to 127.0.0.1 a moment later (DNS rebinding); then nothing is sent. And it hangs
    up in the end: a timeout only limits the wait for the next byte, and a server can send one every
    few seconds for days."""

    def __init__(self, seconds):
        self._open, self.late = [], False
        self._timer = threading.Timer(seconds, self._too_late)
        self._timer.daemon = True
        super().__init__()

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        self._hang_up()
        for spare in self._open:
            spare.close()

    def _too_late(self):
        self.late = True
        self._hang_up()

    def _hang_up(self):
        for spare in self._open:
            with contextlib.suppress(OSError):
                spare.shutdown(socket.SHUT_RDWR)

    def _admit(self, sock, to_proxy):
        if not (to_proxy or private_allowed() or is_public(sock.getpeername()[0])):
            sock.close()
            raise OSError("not a public address")
        self._open.append(sock.dup())
        if self.late:
            sock.close()
            raise OSError("too late")
        return sock

    def _guarded(adapter, pool):
        class Connection(pool.ConnectionCls):
            def _new_conn(self):
                return adapter._admit(super()._new_conn(), to_proxy=self.proxy is not None)

        return type(pool.__name__, (pool,), {"ConnectionCls": Connection})

    def _guard(self, manager):
        manager.pool_classes_by_scheme = {"http": self._guarded(urllib3.HTTPConnectionPool),
                                          "https": self._guarded(urllib3.HTTPSConnectionPool)}
        return manager

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._guard(self.poolmanager)

    def proxy_manager_for(self, *args, **kwargs):
        return self._guard(super().proxy_manager_for(*args, **kwargs))
