"""The line between the app and PostgreSQL, which can be cut and mended."""
import contextlib
import socket
import threading

from psycopg.conninfo import conninfo_to_dict, make_conninfo


class Wire:
    """``wire.url`` leads to the database of ``url``. ``cut()`` is what a crash or a restart of the database looks like: open
    connections break off, new ones are refused. ``mend()`` ends that."""

    def __init__(self, url, connected=True):
        there = conninfo_to_dict(url)
        self.target = there.get("host") or "localhost", int(there.get("port") or 5432)
        self.ends, self.listener = [], None
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.url = f"postgresql://?{'&'.join(f'{k}={v}' for k, v in {**there, 'host': '127.0.0.1', 'port': self.port}.items())}"
        assert conninfo_to_dict(self.url) == conninfo_to_dict(make_conninfo(url, host="127.0.0.1", port=self.port))
        if connected:
            self.mend()

    def mend(self):
        self.listener = socket.create_server(("127.0.0.1", self.port))
        threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def cut(self):
        for end in (self.listener, *self.ends):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
            end.close()
        self.ends.clear()

    def _accept(self, listener):
        with contextlib.suppress(OSError):
            while True:
                near, _address = listener.accept()
                far = socket.create_connection(self.target)
                self.ends += near, far
                for a, b in ((near, far), (far, near)):
                    threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(a, b):
        with contextlib.suppress(OSError):
            while data := a.recv(65536):
                b.sendall(data)
        with contextlib.suppress(OSError):
            b.shutdown(socket.SHUT_WR)
