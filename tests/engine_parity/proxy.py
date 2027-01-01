"""A PostgreSQL proxy that loses the answer to one COMMIT."""

from __future__ import annotations

import socket
import threading
from urllib.parse import urlparse

IDLE = b"Z\0\0\0\5I"  # ReadyForQuery outside a transaction: the COMMIT is done


class LostAnswer:
    """Passes everything on until the transaction with the first ``INSERT INTO <table>`` has
    committed; then it drops that answer and the connection. Later connections are left alone."""

    def __init__(self, url: str, table: bytes):
        p = urlparse(url)
        self._server = (p.hostname, p.port or 5432)
        self._marks = (b"INSERT INTO " + table, b'INSERT INTO "' + table)
        self.lost = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            server = socket.create_connection(self._server)
            self._open += [client, server]
            seen = threading.Event()  # this connection has sent the INSERT
            for pump in (self._requests, self._answers):
                threading.Thread(target=pump, args=(client, server, seen), daemon=True).start()

    def _requests(self, client, server, seen) -> None:
        tail = b""
        try:
            while data := client.recv(65536):
                tail = tail[-64:] + data
                if any(mark in tail for mark in self._marks):
                    seen.set()
                server.sendall(data)
        except OSError:
            pass
        self._drop(client, server)

    def _answers(self, client, server, seen) -> None:
        tail = b""
        try:
            while data := server.recv(65536):
                tail = (tail + data)[-len(IDLE) :]
                if seen.is_set() and tail == IDLE and not self.lost.is_set():
                    self.lost.set()
                    break
                client.sendall(data)
        except OSError:
            pass
        self._drop(client, server)

    @staticmethod
    def _drop(*ends: socket.socket) -> None:
        for end in ends:
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self._listener.close()
        self._drop(*self._open)
        for end in self._open:
            end.close()
