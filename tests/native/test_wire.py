"""Frames of the engine protocol: the shared examples, limits, errors and channels."""

import json
import os
import random
import re
import socket
import threading
from pathlib import Path

import pytest

from sqlery.native import wire

FRAMES = Path(__file__).parent / "frames"
EXAMPLES = sorted(p for p in FRAMES.glob("*.json") if p.name != "wire.json")
STREAMS = json.loads((FRAMES / "wire.json").read_text())
TO = {
    ("host", "parent"): wire.HOST_TO_PARENT,
    ("parent", "host"): wire.PARENT_TO_HOST,
    ("parent", "child"): wire.PARENT_TO_CHILD,
    ("child", "parent"): wire.CHILD_TO_PARENT,
}
ANY = frozenset(wire.FRAMES)


def frame(kind: int, body: bytes) -> bytes:
    return wire._HEADER.pack(len(body), kind) + body


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_example_survives_the_wire(path):
    example = json.loads(path.read_text())
    assert wire.name_of(example["code"]) == example["type"]
    data = b"".join(wire.Encoder().encode(example["code"], example["body"]))
    decoder = wire.Decoder(TO[example["from"], example["to"]])
    assert decoder.feed(data) == [(example["code"], example["body"])]


def test_every_type_has_an_example_and_is_in_the_protocol():
    seen = {json.loads(p.read_text())["code"] for p in EXAMPLES}
    assert seen == set(wire.FRAMES)
    text = (Path(wire.__file__).parent / "PROTOCOL.md").read_text()
    listed = {int(code): name for code, name in re.findall(r"^\| (\d+) \| `(\w+)` \|", text, re.M)}
    assert listed == {code: name for code, (name, _) in wire.FRAMES.items()}


@pytest.mark.parametrize("stream", STREAMS, ids=lambda s: s["about"])
def test_wire_stream(stream):
    accepts = wire.CHILD_TO_PARENT if stream["to"] == "parent" else wire.PARENT_TO_HOST
    data = bytes.fromhex(stream["hex"])
    if stream.get("error"):
        with pytest.raises(wire.ProtocolError):
            wire.Decoder(accepts).feed(data)
        return
    expected = [(f["code"], f["body"]) for f in stream["frames"]]
    assert wire.Decoder(accepts).feed(data) == expected
    decoder = wire.Decoder(accepts)
    assert [f for byte in data for f in decoder.feed(bytes([byte]))] == expected


def test_truncated_frame_yields_nothing():
    data = b"".join(wire.Encoder().encode(wire.DONE, {"exit": 0, "recycle": False}))
    assert wire.Decoder(ANY).feed(data[:-1]) == []


def test_long_strings_become_blobs_and_come_back():
    texts = ["x" * wire.BLOB_THRESHOLD, "é" * wire.BLOB_THRESHOLD, "ab" * wire.BLOB_PIECE]
    body = {"ok": False, "error": texts[0], "traceback": texts[1], "x": [texts[2]], "seconds": 1}
    chunks = wire.Encoder().encode(wire.OUTCOME, body)
    assert len(chunks) == 1 + 1 + 2  # one piece, two pieces, the frame
    assert max(map(len, chunks)) <= wire._HEADER.size + 5 + wire.BLOB_PIECE
    data, decoder, got = b"".join(chunks), wire.Decoder(ANY), []
    rng = random.Random(1)
    while data:
        n = rng.randint(1, 300_000)
        got += decoder.feed(data[:n])
        data = data[n:]
    assert got == [(wire.OUTCOME, body)]


def test_blob_ids_are_not_reused():
    encoder, decoder = wire.Encoder(), wire.Decoder(ANY)
    for _ in range(3):
        body = {"ok": True, "output": "y" * 70_000, "seconds": 0}
        assert decoder.feed(b"".join(encoder.encode(wire.OUTCOME, body))) == [(wire.OUTCOME, body)]


def test_user_text_that_looks_like_a_blob_reference_is_text():
    body = {"ok": True, "output": '{"$blob": 1}', "seconds": 0}
    data = b"".join(wire.Encoder().encode(wire.OUTCOME, body))
    assert wire.Decoder(ANY).feed(data) == [(wire.OUTCOME, body)]


def test_lone_surrogate_fails_like_the_drivers():
    with pytest.raises(UnicodeEncodeError) as failure:
        wire.Encoder().encode(wire.OUTCOME, {"ok": True, "output": "a\ud800b", "seconds": 0})
    with pytest.raises(UnicodeEncodeError) as driver:
        "a\ud800b".encode()
    assert str(failure.value) == str(driver.value)


def test_a_bool_is_not_an_int():
    with pytest.raises(wire.ProtocolError):
        wire.Decoder(ANY).feed(frame(wire.DONE, b'{"exit": true, "recycle": false}'))


@pytest.mark.parametrize(
    "data",
    [
        frame(wire.BLOB, b"\0\0"),
        frame(wire.BLOB, b"\0\0\0\1\2"),
        frame(wire.BLOB, b"\0\0\0\1\1\xff"),
        frame(wire.BLOB, b"\0\0\0\1\0x") + frame(wire.DONE, b'{"exit":0,"recycle":true}'),
        frame(wire.DONE, b"[" * 100_000),
    ],
    ids=["short", "bad flag", "not utf-8", "unfinished", "too deep"],
)
def test_more_broken_streams(data):
    with pytest.raises(wire.ProtocolError):
        wire.Decoder(ANY).feed(data)


def pair():
    a_read, b_write = os.pipe()
    b_read, a_write = os.pipe()
    return (
        wire.Channel(a_read, a_write, wire.CHILD_TO_PARENT),
        wire.Channel(b_read, b_write, wire.PARENT_TO_CHILD),
    )


def test_channel_waits_for_a_slow_reader():
    parent, child = pair()
    body = {"ok": True, "output": "z" * 5_000_000, "seconds": 0}
    writer = threading.Thread(target=child.send, args=(wire.OUTCOME, body))
    writer.start()
    writer.join(0.2)
    assert writer.is_alive()  # the pipe is full and nobody reads
    assert parent.receive() == (wire.OUTCOME, body)
    writer.join(5)
    assert not writer.is_alive()


def test_channel_reports_the_end():
    parent, child = pair()
    parent.close()
    with pytest.raises(wire.ChannelClosed):
        child.receive()
    with pytest.raises(wire.ChannelClosed):
        child.send(wire.DONE, {"exit": 0, "recycle": False})


def test_channel_reports_the_end_inside_a_frame():
    read, write = os.pipe()
    channel = wire.Channel(read, write, ANY)
    other = os.dup(write)
    os.write(other, frame(wire.DONE, b'{"exit":0,"recycle":true}')[:-3])
    os.close(other)
    os.close(write)
    with pytest.raises(wire.ChannelClosed):
        channel.receive()


def test_channel_never_writes_into_a_file_that_took_its_number(tmp_path):
    parent, child = pair()
    number = child._write_fd
    os.close(number)
    mine = os.open(tmp_path / "mine", os.O_WRONLY | os.O_CREAT)
    assert mine == number  # the lowest free descriptor
    with pytest.raises(wire.ChannelClosed):
        child.send(wire.DONE, {"exit": 0, "recycle": False})
    child.close()
    os.close(mine)  # still open: the channel did not close it either
    assert (tmp_path / "mine").read_bytes() == b""
    with pytest.raises(wire.ChannelClosed):
        parent.receive()


def test_descriptors_are_not_inherited():
    _, child = pair()
    assert not os.get_inheritable(child._read_fd)
    assert not os.get_inheritable(child._write_fd)


def test_descriptors_arrive_with_their_spawn():
    ours, theirs = socket.socketpair()
    host = wire.HostChannel(theirs.detach())
    pipes = [os.pipe() for _ in range(4)]
    encoder = wire.Encoder()
    ours.sendall(b"".join(encoder.encode(wire.KILL, {"pid": 1, "signal": 15})))
    for number in (0, 1):
        data = b"".join(encoder.encode(wire.SPAWN, {"id": number, "kind": "fork"}))
        socket.send_fds(ours, [data], [pipes[2 * number][0], pipes[2 * number + 1][1]])
    assert host.receive()[0] == wire.KILL
    for number in (0, 1):
        assert host.receive()[1]["id"] == number
        read, write = host.take_descriptors()
        assert os.fstat(read).st_ino == os.fstat(pipes[2 * number][0]).st_ino
        assert os.fstat(write).st_ino == os.fstat(pipes[2 * number + 1][1]).st_ino
        assert not os.get_inheritable(read) and not os.get_inheritable(write)
    with pytest.raises(wire.ProtocolError):
        host.take_descriptors()
