"""Frames of the engine protocol (PROTOCOL.md, section 2): encoding, decoding and channels."""

from __future__ import annotations

import array
import json
import os
import socket
import struct
from collections import deque
from typing import Any

PROTOCOL = (1, 0)

HELLO, WELCOME, CONFIG, REFUSE, SPAWN, SPAWNED, EXITED, KILL = range(1, 9)
POLICY, POLICY_IS, CALL, RETURNED, LOG = range(9, 14)
JOB, OUTCOME, STORED, RETRY, DONE = range(32, 37)
BLOB = 127

#: What each side may send on each channel.
HOST_TO_PARENT = frozenset({HELLO, CONFIG, REFUSE, SPAWNED, EXITED, POLICY_IS, RETURNED})
PARENT_TO_HOST = frozenset({WELCOME, SPAWN, KILL, POLICY, CALL, LOG})
PARENT_TO_CHILD = frozenset({JOB, STORED})
CHILD_TO_PARENT = frozenset({OUTCOME, RETRY, DONE})

BLOB_THRESHOLD = 65536
BLOB_PIECE = 1 << 20
MAX_JSON = 16 << 20
MAX_BLOB = 1 << 30

_HEADER = struct.Struct("!IB")
_PIECE = struct.Struct("!IB")
_NULL = type(None)
_NUMBER = (int, float)

#: Type -> (name, fields that must be there and their JSON types). A bool is never an int.
FRAMES: dict[int, tuple[str, dict[str, tuple[type, ...]]]] = {
    HELLO: ("hello", {"protocol": (list,), "sqlery": (str,), "python": (str,), "pid": (int,)}),
    WELCOME: ("welcome", {"protocol": (list,), "pid": (int,)}),
    CONFIG: (
        "config",
        {
            "mode": (str,),
            "node_id": (str,),
            "hostname": (str,),
            "database": (dict,),
            "times": (dict,),
            "log_levels": (dict,),
            "settings": (dict,),
        },
    ),
    REFUSE: ("refuse", {"reason": (str,)}),
    SPAWN: ("spawn", {"id": (int,), "kind": (str,)}),
    SPAWNED: ("spawned", {"id": (int,)}),
    EXITED: ("exited", {"pid": (int,), "status": (int,), "code": (int,)}),
    KILL: ("kill", {"pid": (int,), "signal": (int,)}),
    POLICY: ("policy", {"id": (int,), "task_path": (str,)}),
    POLICY_IS: (
        "policy_is",
        {
            "id": (int,),
            "acks_late": (bool,),
            "reject_on_worker_lost": (bool,),
            "max_crash_requeues": (int,),
            "may_retry": (bool,),
        },
    ),
    CALL: ("call", {"id": (int,), "name": (str,)}),
    RETURNED: ("returned", {"id": (int,)}),
    LOG: ("log", {"logger": (str,), "level": (int,), "message": (str,), "time": _NUMBER}),
    JOB: ("job", {"row": (dict,), "attempt": (dict,)}),
    OUTCOME: ("outcome", {"ok": (bool,), "seconds": _NUMBER}),
    STORED: ("stored", {"result": (str,)}),
    RETRY: ("retry", {"delay": _NUMBER}),
    DONE: ("done", {"exit": (int,), "recycle": (bool,)}),
}


class ProtocolError(Exception):
    """The other side sent something the protocol does not allow. The channel is unusable."""


class ChannelClosed(Exception):
    """The other side is gone (end-of-file, broken pipe), or this process lost its descriptor."""


def name_of(kind: int) -> str:
    return FRAMES[kind][0] if kind in FRAMES else "blob" if kind == BLOB else f"type {kind}"


def _has_type(value: Any, types: tuple[type, ...]) -> bool:
    return isinstance(value, types) and (not isinstance(value, bool) or bool in types)


def _check(kind: int, body: Any) -> dict:
    name, fields = FRAMES[kind]
    if not isinstance(body, dict):
        raise ProtocolError(f"{name}: the body is not an object")
    for field, types in fields.items():
        if not _has_type(body.get(field), types):
            raise ProtocolError(f"{name}: field {field!r} is missing or has the wrong type")
    return body


class Encoder:
    """Turns bodies into bytes; numbers the blobs of one direction of one channel."""

    def __init__(self):
        self._next_blob = 1

    def encode(self, kind: int, body: dict) -> list[bytes]:
        """The frame and, before it, the blobs of its long strings.

        Raises:
            UnicodeEncodeError: a string holds a lone surrogate; the text of the error is what
                Python's database drivers raise for the same string.
            ValueError: a string is larger than any database takes.
        """
        out: list[bytes] = []
        text = json.dumps(self._strings(body, out), ensure_ascii=False, separators=(",", ":"))
        data = text.encode("utf-8")
        if len(data) > MAX_JSON:
            raise ValueError(f"{name_of(kind)} frame of {len(data)} bytes")
        out.append(_HEADER.pack(len(data), kind) + data)
        return out

    def _strings(self, value: Any, out: list[bytes]) -> Any:
        if isinstance(value, str):
            data = value.encode("utf-8")
            if len(data) <= BLOB_THRESHOLD:
                return value
            if len(data) > MAX_BLOB:
                raise ValueError(f"a text of {len(data)} bytes is too large to store")
            return {"$blob": self._blob(data, out)}
        if isinstance(value, dict):
            return {key: self._strings(item, out) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._strings(item, out) for item in value]
        return value

    def _blob(self, data: bytes, out: list[bytes]) -> int:
        number, self._next_blob = self._next_blob, self._next_blob + 1
        for start in range(0, len(data), BLOB_PIECE):
            piece = data[start : start + BLOB_PIECE]
            last = start + BLOB_PIECE >= len(data)
            head = _HEADER.pack(_PIECE.size + len(piece), BLOB) + _PIECE.pack(number, last)
            out.append(head + piece)
        return number


class Decoder:
    """Turns bytes, in pieces of any size, into ``(type, body)``; reads one direction."""

    def __init__(self, accepts: frozenset[int]):
        self._accepts = accepts
        self._buffer = bytearray()
        self._partial: dict[int, bytearray] = {}
        self._blobs: dict[int, str] = {}

    def feed(self, data: bytes) -> list[tuple[int, dict]]:
        """The frames completed by ``data``.

        Raises:
            ProtocolError: see PROTOCOL.md, "Errors".
        """
        self._buffer += data
        frames = []
        while len(self._buffer) >= _HEADER.size:
            size, kind = _HEADER.unpack_from(self._buffer)
            if kind != BLOB and kind not in self._accepts:
                raise ProtocolError(f"unexpected frame: {name_of(kind)}")
            if size > (BLOB_PIECE + _PIECE.size if kind == BLOB else MAX_JSON):
                raise ProtocolError(f"{name_of(kind)} frame of {size} bytes is over the limit")
            end = _HEADER.size + size
            if len(self._buffer) < end:
                break
            body = bytes(self._buffer[_HEADER.size : end])
            del self._buffer[:end]
            if kind == BLOB:
                self._add_piece(body)
            else:
                frames.append((kind, self._decode(kind, body)))
        return frames

    def _add_piece(self, body: bytes) -> None:
        if len(body) < _PIECE.size:
            raise ProtocolError("blob: too short")
        number, last = _PIECE.unpack_from(body)
        if last > 1 or number in self._blobs:
            raise ProtocolError("blob: bad piece")
        joined = self._partial.setdefault(number, bytearray())
        joined += body[_PIECE.size :]
        if len(joined) > MAX_BLOB:
            raise ProtocolError("blob: over the limit")
        if last:
            del self._partial[number]
            try:
                self._blobs[number] = joined.decode("utf-8")
            except UnicodeDecodeError as e:
                raise ProtocolError(f"blob: {e}") from None

    def _decode(self, kind: int, data: bytes) -> dict:
        try:
            body = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError) as e:
            raise ProtocolError(f"{name_of(kind)}: invalid JSON ({type(e).__name__})") from None
        if self._partial:
            raise ProtocolError(f"{name_of(kind)}: a blob is not finished")
        body = self._resolve(body)
        if self._blobs:
            raise ProtocolError(f"{name_of(kind)}: a blob is not used")
        return _check(kind, body)

    def _resolve(self, value: Any) -> Any:
        if isinstance(value, dict):
            if len(value) == 1 and "$blob" in value:
                number = value["$blob"]
                if not _has_type(number, (int,)) or number not in self._blobs:
                    raise ProtocolError("unknown blob")
                return self._blobs.pop(number)
            return {key: self._resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._resolve(item) for item in value]
        return value


def _identity(fd: int) -> tuple[int, int]:
    status = os.fstat(fd)
    return status.st_dev, status.st_ino


class Channel:
    """A blocking end of a channel: the host's socket or a child's two pipes.

    User code may close any descriptor, and the next file it opens then gets the number. So
    each use first checks that the descriptor is still ours.
    """

    def __init__(self, read_fd: int, write_fd: int, accepts: frozenset[int]):
        self._read_fd, self._write_fd = read_fd, write_fd
        self._ids = {fd: _identity(fd) for fd in (read_fd, write_fd)}
        for fd in self._ids:
            os.set_inheritable(fd, False)
        self._encoder = Encoder()
        self._decoder = Decoder(accepts)
        self._ready: deque[tuple[int, dict]] = deque()

    def _own(self, fd: int) -> int:
        try:
            if _identity(fd) == self._ids[fd]:
                return fd
        except OSError:
            pass
        raise ChannelClosed("descriptor closed by other code in this process")

    def send(self, kind: int, body: dict) -> None:
        """Send one frame, waiting for the reader as long as it takes.

        Raises:
            ChannelClosed: nobody reads any more; how much arrived is unknown.
            UnicodeEncodeError, ValueError: the body cannot be sent; nothing was.
        """
        for data in self._encoder.encode(kind, body):
            view = memoryview(data)
            while view:
                try:
                    view = view[os.write(self._own(self._write_fd), view) :]
                except OSError as e:
                    raise ChannelClosed(str(e)) from e

    def receive(self) -> tuple[int, dict]:
        """The next frame.

        Raises:
            ChannelClosed: end-of-file, also in the middle of a frame.
            ProtocolError: the other side broke the protocol.
        """
        while not self._ready:
            self.fill()
        return self._ready.popleft()

    def fill(self) -> None:
        """Read once and decode; blocks until something arrives."""
        try:
            data = self._read(self._own(self._read_fd))
        except OSError as e:
            raise ChannelClosed(str(e)) from e
        if not data:
            raise ChannelClosed("end of file")
        self._ready.extend(self._decoder.feed(data))

    def _read(self, fd: int) -> bytes:
        return os.read(fd, 65536)

    def pending(self) -> bool:
        """Whether :meth:`receive` would return without reading."""
        return bool(self._ready)

    def fileno(self) -> int:
        return self._read_fd

    def close(self) -> None:
        """Close what is still ours."""
        for fd in self._ids:
            try:
                os.close(self._own(fd))
            except (ChannelClosed, OSError):
                pass


class HostChannel(Channel):
    """The host's socket: like any channel, but descriptors arrive with ``spawn``."""

    def __init__(self, fd: int):
        super().__init__(fd, fd, PARENT_TO_HOST)
        self._received: deque[int] = deque()

    def _read(self, fd: int) -> bytes:
        sock = socket.socket(fileno=fd)
        try:
            space = socket.CMSG_SPACE(2 * array.array("i").itemsize)
            data, ancillary, _, _ = sock.recvmsg(65536, space, socket.MSG_CMSG_CLOEXEC)
        finally:
            sock.detach()
        for level, kind, content in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds = array.array("i")
                fds.frombytes(content[: len(content) - len(content) % fds.itemsize])
                self._received.extend(fds)
        return data

    def take_descriptors(self) -> tuple[int, int]:
        """The two descriptors that came with the ``spawn`` just received."""
        if len(self._received) < 2:
            raise ProtocolError("spawn: came without two descriptors")
        return self._received.popleft(), self._received.popleft()
