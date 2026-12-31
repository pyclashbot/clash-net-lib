from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from typing import cast

import pytest
from websockets.sync.server import ServerConnection, serve

from clashnet.client import (
    Client,
    ClientError,
    ClientNotConnected,
    ClientTimeout,
    InvalidAckError,
    ServerError,
    build_binary_frame,
    build_bye,
    build_frame,
    build_hello,
    chunk_text,
    connect,
    decide,
    infer,
)
from clashnet.decode import DecodedServerMessage
from clashnet.validate import validate_envelope

CAPABILITIES: dict[str, object] = {
    "vision": True,
    "play": True,
    "actions": ["deploy", "none", "ability"],
    "state_schema": "1.2",
    "retention": {"requires_consent": True},
}

HELLO_ACK: dict[str, object] = {"v": "0.1", "type": "hello_ack", "capabilities": CAPABILITIES}

PLAY: dict[str, object] = {
    "type": "deploy",
    "slot": 0,
    "xy_norm": [0.5, 0.5],
    "xy_px": [208, 267],
    "game_s": 1.0,
    "source": "test",
}

STATE: dict[str, object] = {
    "schema_version": "1.2",
    "in_fight": True,
    "image_size": [419, 633],
    "units": [],
    "hand_cards": [],
    "towers": {
        "enemy_left": {"status": "unknown"},
        "enemy_right": {"status": "unknown"},
        "enemy_main": {"status": "unknown"},
        "friendly_left": {"status": "unknown"},
        "friendly_right": {"status": "unknown"},
        "friendly_main": {"status": "unknown"},
    },
}

type ServerScript = Callable[[dict[str, object]], Sequence[dict[str, object] | str]]


def responder(message: dict[str, object]) -> list[dict[str, object] | str]:
    if message.get("type") == "hello":
        return [HELLO_ACK]
    if message.get("type") != "frame":
        return []
    responses: list[dict[str, object] | str] = []
    want = message.get("want", [])
    if isinstance(want, list) and "state" in want:
        responses.append({"v": "0.1", "type": "state", "seq": message["seq"], "state": STATE})
    if isinstance(want, list) and "play" in want:
        responses.append(
            {
                "v": "0.1",
                "type": "play",
                "seq": message["seq"],
                "play": PLAY,
                "playable": [0],
            }
        )
    return responses


@contextmanager
def serve_script(
    script: ServerScript = responder,
) -> Generator[tuple[str, list[dict[str, object]]], None, None]:
    received: list[dict[str, object]] = []

    def handler(connection: ServerConnection) -> None:
        try:
            for raw in connection:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    continue
                received.append(payload)
                for response in script(payload):
                    connection.send(response if isinstance(response, str) else json.dumps(response))
        except Exception:
            pass

    server = serve(handler, host="127.0.0.1", port=0)
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"ws://127.0.0.1:{port}", received
    finally:
        server.shutdown()
        thread.join(timeout=2)


class FakeConnection:
    """Minimal stand-in for ``websockets.sync.client.Connection``."""

    def __init__(self, incoming: Sequence[str]) -> None:
        self.sent: list[str | bytes | list[str]] = []
        self._incoming: deque[str] = deque(incoming)
        self._closed = threading.Event()
        self._cv = threading.Condition()

    def send(self, message: str | bytes | list[str]) -> None:
        self.sent.append(message)

    def recv(self, timeout: float | None = None) -> str | bytes:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while not self._incoming:
                if self._closed.is_set():
                    raise ConnectionError("closed")
                if deadline is None:
                    self._cv.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    self._cv.wait(remaining)
            return self._incoming.popleft()

    def close(self) -> None:
        self._closed.set()
        with self._cv:
            self._cv.notify_all()


def decode_binary_frame_mirror(data: bytes) -> dict[str, object]:
    """Mirror the edge ``decodeBinaryFrame`` expectations for test assertions."""
    assert len(data) >= 5
    header_length = int.from_bytes(data[:4], "big")
    assert header_length >= 2
    assert 4 + header_length < len(data)
    header = json.loads(data[4 : 4 + header_length].decode("utf-8"))
    assert isinstance(header, dict)
    assert header["type"] == "frame"
    image_meta = header.get("image")
    assert isinstance(image_meta, dict)
    assert "b64" not in image_meta
    raw = data[4 + header_length :]
    header["image"] = {
        **image_meta,
        "b64": base64.b64encode(raw).decode("ascii"),
    }
    return header


@contextmanager
def serve_mixed_script(
    script: ServerScript = responder,
) -> Generator[tuple[str, list[dict[str, object]], list[str | None], list[str | None]], None, None]:
    """Serve JSON text and additive binary frames, recording handshake headers."""
    received: list[dict[str, object]] = []
    offers: list[str | None] = []
    negotiated: list[str | None] = []

    def handler(connection: ServerConnection) -> None:
        try:
            for raw in connection:
                if isinstance(raw, bytes):
                    payload = decode_binary_frame_mirror(raw)
                else:
                    payload = json.loads(raw)
                if not isinstance(payload, dict):
                    continue
                received.append(payload)
                for response in script(payload):
                    connection.send(response if isinstance(response, str) else json.dumps(response))
        except Exception:
            pass

    def process_request(connection: ServerConnection, request: object) -> None:
        del connection
        headers = getattr(request, "headers", {})
        offers.append(headers.get("Sec-WebSocket-Extensions"))

    def process_response(connection: ServerConnection, request: object, response: object) -> None:
        del connection, request
        headers = getattr(response, "headers", {})
        negotiated.append(headers.get("Sec-WebSocket-Extensions"))

    server = serve(
        handler,
        host="127.0.0.1",
        port=0,
        compression="deflate",
        process_request=process_request,
        process_response=process_response,
    )
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"ws://127.0.0.1:{port}", received, offers, negotiated
    finally:
        server.shutdown()
        thread.join(timeout=2)


@contextmanager
def serve_http_status(status: int, reason: str) -> Generator[tuple[str, list[int]], None, None]:
    """A real TCP server that rejects every WebSocket upgrade with an HTTP status."""
    attempts: list[int] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.05)
    port = listener.getsockname()[1]
    stop = threading.Event()

    def serve_upgrades() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            attempts.append(status)
            with connection:
                connection.settimeout(2.0)
                with suppress(OSError):
                    connection.recv(65536)
                    connection.sendall(
                        (
                            f"HTTP/1.1 {status} {reason}\r\n"
                            "Content-Type: text/plain\r\n"
                            "Content-Length: 0\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii")
                    )

    thread = threading.Thread(target=serve_upgrades, daemon=True)
    thread.start()
    try:
        yield f"ws://127.0.0.1:{port}", attempts
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=2.0)


@contextmanager
def serve_until_released() -> Generator[tuple[str, threading.Event], None, None]:
    """A real server that completes ``hello`` and holds the socket until released."""
    release = threading.Event()

    def handler(connection: ServerConnection) -> None:
        try:
            for raw in connection:
                payload = json.loads(raw)
                if isinstance(payload, dict) and payload.get("type") == "hello":
                    connection.send(json.dumps(HELLO_ACK))
                    release.wait(timeout=10.0)
                    return
        finally:
            connection.close()

    server = serve(handler, host="127.0.0.1", port=0)
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"ws://127.0.0.1:{port}", release
    finally:
        release.set()
        server.shutdown()
        thread.join(timeout=2)


def unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def collect(client: Client, count: int, timeout: float = 2.0) -> list[DecodedServerMessage]:
    deadline = time.monotonic() + timeout
    messages: list[DecodedServerMessage] = []
    while len(messages) < count and time.monotonic() < deadline:
        messages.extend(client.drain())
        if len(messages) < count:
            time.sleep(0.01)
    return messages


def hello_ack_text() -> str:
    return json.dumps({"v": "0.1", "type": "hello_ack", "capabilities": CAPABILITIES})


def test_build_hello_and_frame_validate() -> None:
    hello = build_hello(session_id="session")
    validate_envelope(hello)

    frame = build_frame(
        session_id="session",
        seq=1,
        image=b"jpeg",
        w=419,
        h=633,
        consent_training=True,
    )
    validate_envelope(frame)
    assert frame["image"]["b64"] == base64.b64encode(b"jpeg").decode("ascii")
    assert frame["consent"] == {"training": True}


def test_build_frame_rejects_empty_image() -> None:
    with pytest.raises(ValueError):
        build_frame(session_id="s", seq=1, image=b"", w=1, h=1)


def test_build_bye_validates() -> None:
    bye = build_bye(session_id="session")
    validate_envelope(bye)
    assert bye == {"v": "0.1", "type": "bye", "session_id": "session"}
    with pytest.raises(ValueError):
        build_bye(session_id="")


def test_build_binary_frame_matches_edge_layout() -> None:
    raw = b"\xff\xd8raw-jpeg\xff\xd9"
    encoded = build_binary_frame(
        session_id="session",
        seq=7,
        image=raw,
        w=419,
        h=633,
        frame_ts=1234,
        fight_id="fight-1",
        want=("play",),
        consent_training=True,
    )
    header_length = int.from_bytes(encoded[:4], "big")
    assert 4 + header_length < len(encoded)
    header = json.loads(encoded[4 : 4 + header_length].decode("utf-8"))
    assert header == {
        "v": "0.1",
        "type": "frame",
        "session_id": "session",
        "seq": 7,
        "image": {"format": "jpeg", "w": 419, "h": 633},
        "want": ["play"],
        "frame_ts": 1234,
        "fight_id": "fight-1",
        "consent": {"training": True},
    }
    assert encoded[4 + header_length :] == raw
    assert decode_binary_frame_mirror(encoded) == build_frame(
        session_id="session",
        seq=7,
        image=raw,
        w=419,
        h=633,
        frame_ts=1234,
        fight_id="fight-1",
        want=("play",),
        consent_training=True,
    )


def test_build_binary_frame_rejects_empty_image_and_bad_dimensions() -> None:
    with pytest.raises(ValueError):
        build_binary_frame(session_id="s", seq=1, image=b"", w=1, h=1)
    with pytest.raises(ValueError):
        build_binary_frame(session_id="s", seq=1, image=b"jpeg", w=0, h=1)
    with pytest.raises(ValueError):
        build_binary_frame(session_id="s", seq=1, image=b"jpeg", w=1, h=-1)


def test_chunk_text() -> None:
    assert [len(part) for part in chunk_text("a" * 70_000, 30_000)] == [
        30_000,
        30_000,
        10_000,
    ]
    with pytest.raises(ValueError):
        chunk_text("x", 0)


def test_core_import_does_not_load_websockets() -> None:
    subprocess.run(
        [sys.executable, "-c", "import sys, clashnet; assert 'websockets' not in sys.modules"],
        check=True,
    )


def test_client_handshake() -> None:
    with serve_script() as (url, _), Client(url) as client:
        assert client.connected
        assert client.capabilities == CAPABILITIES
        assert client.dropped == 0
        assert client.unknown_types == 0
        assert client.drain() == []
        assert client.poll() is None


def test_client_binary_frame_loopback_roundtrip_without_deflate() -> None:
    raw = b"\xff\xd8raw-jpeg\xff\xd9"
    with serve_mixed_script() as (url, received, offers, negotiated):
        with Client(url, binary_frames=True, consent_training=True) as client:
            message = client.decide(raw, w=419, h=633)
            assert message["type"] == "play"
            play = message["play"]
            assert play is not None
            assert play["type"] == "deploy"
        frame = [item for item in received if item["type"] == "frame"][-1]
        image = frame["image"]
        assert isinstance(image, dict)
        assert image["b64"] == base64.b64encode(raw).decode("ascii")
        assert image["format"] == "jpeg"
        assert image["w"] == 419
        assert image["h"] == 633
        assert frame["want"] == ["play"]
        assert frame["consent"] == {"training": True}
        assert offers == [None]
        assert negotiated == [None]


def test_client_json_frames_remain_default_and_negotiate_deflate() -> None:
    raw = b"\xff\xd8raw-jpeg\xff\xd9"
    with serve_mixed_script() as (url, received, offers, negotiated):
        with Client(url) as client:
            assert client.binary_frames is False
            assert client.compression == "deflate"
            message = client.decide(raw, w=419, h=633)
            assert message["type"] == "play"
        frame = [item for item in received if item["type"] == "frame"][-1]
        image = frame["image"]
        assert isinstance(image, dict)
        assert image["b64"] == base64.b64encode(raw).decode("ascii")
        assert offers and offers[0] is not None
        assert "permessage-deflate" in offers[0]
        assert negotiated and negotiated[0] is not None
        assert "permessage-deflate" in negotiated[0]


def test_capabilities_property_returns_a_copy() -> None:
    with serve_script() as (url, _), Client(url) as client:
        first = client.capabilities
        assert first is not None
        first["vision"] = False
        first["actions"].append("ability")
        second = client.capabilities
        assert second is not None
        assert second["vision"] is True
        assert second["actions"] == CAPABILITIES["actions"]


def test_connect_returns_a_copy_of_capabilities() -> None:
    with serve_script() as (url, _):
        client = Client(url)
        try:
            capabilities = client.connect()
            capabilities["play"] = False
            assert client.capabilities is not None
            assert client.capabilities["play"] is True
        finally:
            client.close()


def test_client_infer() -> None:
    with serve_script() as (url, received):
        with Client(url) as client:
            message = client.infer(b"jpeg", w=419, h=633)
            assert message["type"] == "state"
            assert isinstance(message["state"], dict)
            assert message["state"]["schema_version"] == "1.2"
        frame = [item for item in received if item["type"] == "frame"][-1]
        assert frame["want"] == ["state"]
        assert "consent" not in frame


def test_client_decide_sends_consent() -> None:
    with serve_script() as (url, received):
        with Client(url, consent_training=True) as client:
            message = client.decide(b"jpeg", w=419, h=633)
            assert message["type"] == "play"
            assert message["play"] == {
                "type": "deploy",
                "slot": 0,
                "xy_norm": (0.5, 0.5),
                "xy_px": (208.0, 267.0),
                "game_s": 1.0,
                "source": "test",
            }
            assert message["playable"] == (True, False, False, False)
        frame = [item for item in received if item["type"] == "frame"][-1]
        assert frame["want"] == ["play"]
        assert frame["consent"] == {"training": True}


def test_client_decide_accepts_null_play() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        return [
            {
                "v": "0.1",
                "type": "play",
                "seq": message["seq"],
                "play": None,
                "playable": [0, 1],
            }
        ]

    with serve_script(script) as (url, _), Client(url) as client:
        message = client.decide(b"jpeg", w=419, h=633)
        assert message == {
            "type": "play",
            "seq": 1,
            "play": None,
            "playable": (True, True, False, False),
        }


def test_client_poll_returns_newest() -> None:
    with serve_script() as (url, _), Client(url) as client:
        client.send_frame(b"jpeg", w=419, h=633, seq=7)
        messages = collect(client, 2)
        assert [item["type"] for item in messages] == ["state", "play"]

        client.send_frame(b"jpeg", w=419, h=633, seq=8)
        deadline = time.monotonic() + 2.0
        while client.pending < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        newest = client.poll()
        assert newest is not None
        assert newest["type"] == "play"
        assert newest["seq"] == 8


def test_drain_only_returns_decoded_messages_and_counts_drops() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        return [
            {"v": "0.1", "type": "state", "seq": message["seq"], "state": STATE},
            "{not json",
            "123",
            {"v": "0.1", "type": "play", "seq": "8", "play": PLAY},
            {"type": "mystery"},
        ]

    with serve_script(script) as (url, _), Client(url) as client:
        client.send_frame(b"jpeg", w=419, h=633, seq=7)
        messages = collect(client, 1)
        assert [item["type"] for item in messages] == ["state"]
        deadline = time.monotonic() + 2.0
        while (client.dropped < 3 or client.unknown_types < 1) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.dropped == 3
        assert client.unknown_types == 1
        time.sleep(0.05)
        assert client.drain() == []


def test_unknown_types_are_not_counted_as_drops() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        return [
            {"type": "mystery", "seq": message["seq"]},
            {"type": "future_extension"},
            {"type": "state", "seq": "bad", "state": STATE},
        ]

    with serve_script(script) as (url, _), Client(url) as client:
        client.send_frame(b"jpeg", w=419, h=633, seq=7)
        deadline = time.monotonic() + 2.0
        while (client.unknown_types < 2 or client.dropped < 1) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.unknown_types == 2
        assert client.dropped == 1
        assert client.drain() == []


def test_client_fragmented_frame() -> None:
    with serve_script() as (url, received):
        with Client(url, max_frame_bytes=30_000) as client:
            client.decide(b"x" * 40_000, w=419, h=633)
        frame = [item for item in received if item["type"] == "frame"][-1]
        image = frame["image"]
        assert isinstance(image, dict)
        b64 = image.get("b64")
        assert isinstance(b64, str)
        assert len(b64) > 50_000


def test_client_server_error() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        return [
            {
                "v": "0.1",
                "type": "error",
                "seq": message.get("seq"),
                "error": {"code": "bad_frame", "message": "nope"},
            }
        ]

    with serve_script(script) as (url, _), Client(url) as client:
        with pytest.raises(ServerError) as caught:
            client.decide(b"jpeg", w=419, h=633, timeout=2.0)
        assert caught.value.code == "bad_frame"


def test_client_request_timeout() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        return []

    with serve_script(script) as (url, _), Client(url) as client, pytest.raises(ClientTimeout):
        client.decide(b"jpeg", w=419, h=633, timeout=0.2)


def test_malformed_hello_ack_is_fatal() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [{"v": "0.1", "type": "hello_ack", "capabilities": {"vision": True}}]
        return []

    with serve_script(script) as (url, _):
        client = Client(url, connect_timeout=5.0)
        with pytest.raises(InvalidAckError) as caught:
            client.connect()
        assert "hello_ack.capabilities" in str(caught.value)
        assert not client.connected
        assert client.capabilities is None
        assert client.dropped >= 1
        assert client.last_drop_reason is not None
        assert "hello_ack.capabilities" in client.last_drop_reason
        client.close()


def test_handle_overflow_message_is_a_counted_drop() -> None:
    client = Client("ws://127.0.0.1:1")
    message = {
        "type": "play",
        "seq": 1,
        "play": {"type": "deploy", "game_s": 10**400, "xy_px": [10**400, 0]},
    }
    try:
        client._handle(json.dumps(message))
        assert client.dropped == 1
        assert client.unknown_types == 0
        assert client.pending == 0
        assert (
            client.last_drop_reason
            == "play.play.game_s: number is too large to represent as a float"
        )
    finally:
        client.close()


def test_handle_decoder_bug_is_a_counted_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client("ws://127.0.0.1:1")

    def boom(payload: object) -> object:
        raise RuntimeError("decoder bug")

    monkeypatch.setattr("clashnet.client.decode_server_message", boom)
    try:
        client._handle(json.dumps({"type": "state", "seq": 1, "state": {}}))
        assert client.dropped == 1
        assert client.pending == 0
        assert client.last_drop_reason == "message: decoder failure"
    finally:
        client.close()


def test_last_drop_reason_for_invalid_json() -> None:
    client = Client("ws://127.0.0.1:1")
    try:
        client._handle("{not json")
        assert client.dropped == 1
        assert client.last_drop_reason == "message: invalid JSON"
    finally:
        client.close()


def test_last_drop_reason_for_non_object() -> None:
    client = Client("ws://127.0.0.1:1")
    try:
        client._handle("123")
        assert client.dropped == 1
        assert client.last_drop_reason == "message: must be a JSON object"
    finally:
        client.close()


def test_last_drop_reason_never_echoes_payload_values() -> None:
    token = "SECRET-TOKEN-abc123"
    number = 987654321012345
    client = Client("ws://127.0.0.1:1")
    try:
        client._handle(
            json.dumps(
                {
                    "type": "play",
                    "seq": number,
                    "play": {
                        "type": "deploy",
                        "game_s": 10**400,
                        "source": token,
                        "card": token,
                    },
                }
            )
        )
        reason = client.last_drop_reason
        assert reason == "play.play.game_s: number is too large to represent as a float"
        assert reason is not None
        assert token not in reason
        assert str(number) not in reason
    finally:
        client.close()


def test_unknown_types_do_not_set_last_drop_reason() -> None:
    token = "SECRET-TOKEN-abc123"
    client = Client("ws://127.0.0.1:1")
    try:
        client._handle("{not json")
        previous = client.last_drop_reason
        client._handle(json.dumps({"type": "mystery", "token": token}))
        assert client.unknown_types == 1
        assert client.dropped == 1
        assert client.last_drop_reason == previous
        assert token not in (client.last_drop_reason or "")
    finally:
        client.close()


def test_open_passes_transport_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets.sync.client as ws_client

    captured: list[dict[str, object]] = []

    def fake_connect(url: str, **kwargs: object) -> FakeConnection:
        captured.append(kwargs)
        return FakeConnection([])

    monkeypatch.setattr(ws_client, "connect", fake_connect)

    client = Client("ws://fake", connect_timeout=7.0)
    try:
        client._open()
        assert captured[0]["max_size"] == 1 << 20
        assert captured[0]["open_timeout"] == 7.0
        assert captured[0]["compression"] == "deflate"
        assert captured[0]["ping_interval"] == 20.0
        assert "additional_headers" not in captured[0]
        assert "ssl" not in captured[0]
    finally:
        client.close()

    with_headers = Client("ws://fake", connect_timeout=7.0, headers={"X-Token": "secret"})
    try:
        with_headers._open()
        assert captured[1]["open_timeout"] == 7.0
        assert captured[1]["additional_headers"] == {"X-Token": "secret"}
    finally:
        with_headers.close()

    tuned = Client(
        "ws://fake",
        connect_timeout=7.0,
        compression=None,
        ping_interval=0.15,
    )
    try:
        tuned._open()
        assert captured[2]["compression"] is None
        assert captured[2]["ping_interval"] == 0.15
    finally:
        tuned.close()

    binary = Client("ws://fake", connect_timeout=7.0, binary_frames=True)
    try:
        assert binary.compression is None
        binary._open()
        assert captured[3]["compression"] is None
        assert captured[3]["ping_interval"] == 20.0
    finally:
        binary.close()

    binary_headers = Client(
        "ws://fake",
        connect_timeout=7.0,
        headers={"X-Token": "secret"},
        binary_frames=True,
    )
    try:
        binary_headers._open()
        assert captured[4]["compression"] is None
        assert captured[4]["additional_headers"] == {"X-Token": "secret"}
    finally:
        binary_headers.close()


def test_send_frame_before_connect() -> None:
    client = Client("ws://127.0.0.1:1")
    with pytest.raises(ClientNotConnected):
        client.send_frame(b"jpeg", w=419, h=633, seq=1)
    client.close()


def test_connect_helper() -> None:
    with serve_script() as (url, _):
        client = connect(url)
        try:
            assert client.connected
            assert client.capabilities == CAPABILITIES
        finally:
            client.close()


def test_close_sends_bye_before_closing_socket() -> None:
    with serve_script() as (url, received):
        client = Client(url, reconnect=False)
        client.connect()
        try:
            assert client.connected
        finally:
            client.close()
        deadline = time.monotonic() + 2.0
        while not any(item.get("type") == "bye" for item in received):
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert [item.get("type") for item in received] == ["hello", "bye"]
    assert received[-1] == {
        "v": "0.1",
        "type": "bye",
        "session_id": client.session_id,
    }


def test_close_sends_bye_then_closes_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import websockets.sync.client as ws_client

    class RecordingConnection(FakeConnection):
        def __init__(self, incoming: Sequence[str]) -> None:
            super().__init__(incoming)
            self.events: list[str] = []

        def send(self, message: str | bytes | list[str]) -> None:
            self.events.append("send")
            super().send(message)

        def close(self) -> None:
            self.events.append("close")
            super().close()

    fake = RecordingConnection([hello_ack_text()])

    def fake_connect(url: str, **kwargs: object) -> RecordingConnection:
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("ws://fake", reconnect=False)
    try:
        client.connect()
        client.close()
        assert fake.events.index("close") > max(
            index for index, event in enumerate(fake.events) if event == "send"
        )
        byes = [
            message
            for message in fake.sent
            if isinstance(message, str) and json.loads(message).get("type") == "bye"
        ]
        assert len(byes) == 1
        assert json.loads(byes[0]) == {
            "v": "0.1",
            "type": "bye",
            "session_id": client.session_id,
        }
        assert fake._closed.is_set()
        events_before_second_close = len(fake.events)
        client.close()
        client.close()
        assert len(fake.events) == events_before_second_close
        assert not client.connected
    finally:
        client.close()


def test_close_is_safe_when_never_connected() -> None:
    client = Client("ws://127.0.0.1:1", reconnect=False)
    client.close()
    client.close()
    assert not client.connected


def test_close_still_closes_when_bye_send_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import websockets.sync.client as ws_client

    class FailingByeConnection(FakeConnection):
        def send(self, message: str | bytes | list[str]) -> None:
            if isinstance(message, str) and json.loads(message).get("type") == "bye":
                raise ConnectionError("send failed")
            super().send(message)

    fake = FailingByeConnection([hello_ack_text()])

    def fake_connect(url: str, **kwargs: object) -> FailingByeConnection:
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("ws://fake", reconnect=False)
    try:
        client.connect()
        client.close()
        assert fake._closed.is_set()
        assert not client.connected
    finally:
        client.close()


def test_close_bounds_bye_send_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import websockets.sync.client as ws_client

    release = threading.Event()

    class BlockingByeConnection(FakeConnection):
        def send(self, message: str | bytes | list[str]) -> None:
            if isinstance(message, str) and json.loads(message).get("type") == "bye":
                release.wait(timeout=5.0)
                return
            super().send(message)

    fake = BlockingByeConnection([hello_ack_text()])

    def fake_connect(url: str, **kwargs: object) -> BlockingByeConnection:
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("ws://fake", reconnect=False)
    try:
        client.connect()
        started = time.monotonic()
        client.close()
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert fake._closed.is_set()
        assert not client.connected
    finally:
        release.set()
        client.close()


def test_infer_helper() -> None:
    with serve_script() as (url, received):
        message = infer(url, b"jpeg", w=419, h=633)
        assert message["type"] == "state"
        frame = [item for item in received if item["type"] == "frame"][-1]
        assert frame["want"] == ["state"]


def test_decide_helper_with_consent() -> None:
    with serve_script() as (url, received):
        message = decide(url, b"jpeg", w=419, h=633, consent_training=True)
        assert message["type"] == "play"
        frame = [item for item in received if item["type"] == "frame"][-1]
        assert frame["want"] == ["play"]
        assert frame["consent"] == {"training": True}


def test_client_headers_reach_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets.sync.client as ws_client

    fake = FakeConnection([hello_ack_text()])
    captured: dict[str, object] = {}

    def fake_connect(url: str, **kwargs: object) -> FakeConnection:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("ws://fake", headers={"X-Token": "secret"})
    try:
        assert client.connect() == CAPABILITIES
        assert captured["url"] == "ws://fake"
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        assert kwargs["additional_headers"] == {"X-Token": "secret"}
    finally:
        client.close()


def test_client_without_headers_omits_additional_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets.sync.client as ws_client

    fake = FakeConnection([hello_ack_text()])
    captured: dict[str, object] = {}

    def fake_connect(url: str, **kwargs: object) -> FakeConnection:
        captured["kwargs"] = kwargs
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("ws://fake")
    try:
        client.connect()
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        assert "additional_headers" not in kwargs
    finally:
        client.close()


def test_client_hello_metadata_and_model_version(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets.sync.client as ws_client

    fake = FakeConnection([hello_ack_text()])

    def fake_connect(url: str, **kwargs: object) -> FakeConnection:
        return fake

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client(
        "ws://fake",
        hello_metadata={
            "region": "eu",
            "v": "9.9",
            "type": "bogus",
            "session_id": "evil",
            "client": {"name": "evil"},
        },
        model_version="policy-7",
    )
    try:
        assert client.connect() == CAPABILITIES
        hello_raw = fake.sent[0]
        assert isinstance(hello_raw, str)
        hello = json.loads(hello_raw)
        assert hello["type"] == "hello"
        assert hello["v"] == "0.1"
        assert hello["session_id"] == client.session_id
        assert hello["region"] == "eu"
        assert hello["client"] == {
            "name": "clashnet-client",
            "version": client.client_version,
            "model_version": "policy-7",
        }

        client.send_frame(b"jpeg", w=419, h=633, seq=1)
        deadline = time.monotonic() + 2.0
        while len(fake.sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        frame_raw = fake.sent[1]
        assert isinstance(frame_raw, str)
        frame = json.loads(frame_raw)
        assert frame["type"] == "frame"
        assert "region" not in frame
        assert "model_version" not in frame
    finally:
        client.close()


def test_invalid_headers_are_rejected() -> None:
    with pytest.raises(ValueError):
        Client("ws://fake", headers=cast(Mapping[str, str], {"X-Token": 1}))
    with pytest.raises(ValueError):
        Client("ws://fake", headers=cast(Mapping[str, str], {"X-Token": None}))


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "Unauthorized"), (403, "Forbidden"), (404, "Not Found")],
)
def test_rejected_handshake_fails_fast_without_retrying(status: int, reason: str) -> None:
    """A rejected upgrade cannot succeed on retry, so it is fatal on the first attempt."""
    with serve_http_status(status, reason) as (url, attempts):
        client = Client(url, connect_timeout=5.0)
        started = time.monotonic()
        with pytest.raises(ClientError) as caught:
            client.connect()
        elapsed = time.monotonic() - started
        try:
            assert not isinstance(caught.value, ClientTimeout)
            assert f"HTTP {status}" in str(caught.value)
            assert client.fatal is not None
            assert str(client.fatal) == str(caught.value)
            assert len(attempts) == 1
            assert elapsed < 1.0
            assert not client.connected
            assert client.capabilities is None
        finally:
            client.close()


def test_transient_handshake_failure_retries_within_connect_timeout() -> None:
    """A 5xx upgrade rejection is worth retrying, but the handshake stays bounded."""
    connect_timeout = 1.2
    with serve_http_status(503, "Service Unavailable") as (url, attempts):
        client = Client(url, connect_timeout=connect_timeout)
        started = time.monotonic()
        with pytest.raises(ClientTimeout):
            client.connect()
        elapsed = time.monotonic() - started
        try:
            assert len(attempts) >= 2
            assert elapsed < connect_timeout + 1.0
            assert not client.connected
            assert client.capabilities is None
        finally:
            client.close()


def test_connection_loss_clears_connected_and_capabilities() -> None:
    """A socket that dies after ``hello_ack`` must not keep reporting a connection."""
    with serve_until_released() as (url, release):
        client = Client(url, reconnect=False, connect_timeout=5.0)
        try:
            assert client.connect() == CAPABILITIES
            assert client.connected

            release.set()
            deadline = time.monotonic() + 2.0
            while client.connected and time.monotonic() < deadline:
                time.sleep(0.01)

            assert not client.connected
            assert client.capabilities is None
            assert client.fatal is not None
            with pytest.raises(ClientNotConnected):
                client.send_frame(b"jpeg", w=419, h=633, seq=1)
        finally:
            client.close()


def test_connect_fails_fast_when_reconnect_is_disabled() -> None:
    """With ``reconnect=False`` the worker must wake ``connect()`` instead of stalling."""
    client = Client(
        f"ws://127.0.0.1:{unused_port()}",
        reconnect=False,
        connect_timeout=5.0,
    )
    started = time.monotonic()
    with pytest.raises(ClientError) as caught:
        client.connect()
    elapsed = time.monotonic() - started
    try:
        assert not isinstance(caught.value, ClientTimeout)
        assert "connection lost" in str(caught.value)
        assert client.fatal is not None
        assert str(client.fatal) == str(caught.value)
        assert elapsed < 1.0
        assert not client.connected
    finally:
        client.close()


def test_wss_reuses_one_ssl_context(monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl

    import websockets.sync.client as ws_client

    captured: list[dict[str, object]] = []

    def fake_connect(url: str, **kwargs: object) -> FakeConnection:
        captured.append(kwargs)
        return FakeConnection([])

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    client = Client("wss://fake")
    try:
        client._open()
        client._open()
        assert captured[0]["ssl"] is captured[1]["ssl"]
        assert isinstance(captured[0]["ssl"], ssl.SSLContext)
    finally:
        client.close()


def test_wait_for_message_blocks_until_reply_then_times_out() -> None:
    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        time.sleep(0.03)
        return [
            {
                "v": "0.1",
                "type": "play",
                "seq": message["seq"],
                "play": PLAY,
                "playable": [0],
            }
        ]

    with serve_script(script) as (url, _), Client(url) as client:
        started = time.perf_counter()
        client.send_frame(b"jpeg", w=419, h=633, seq=1, want=("play",))
        message = client.wait_for_message(timeout=1.0)
        elapsed = time.perf_counter() - started
        assert message is not None
        assert message["seq"] == 1
        assert 0.02 <= elapsed < 0.25

        started = time.perf_counter()
        assert client.wait_for_message(timeout=0.05) is None
        elapsed = time.perf_counter() - started
        assert 0.04 <= elapsed < 0.2


def test_local_loopback_send_to_reply_latency_is_event_driven() -> None:
    """Real client + loopback server with 3 ms fake compute: no polling stall."""

    def script(message: dict[str, object]) -> list[dict[str, object] | str]:
        if message.get("type") == "hello":
            return [HELLO_ACK]
        time.sleep(0.003)
        return [
            {
                "v": "0.1",
                "type": "play",
                "seq": message["seq"],
                "play": PLAY,
                "playable": [0],
            }
        ]

    delays: list[float] = []
    with serve_script(script) as (url, _), Client(url) as client:
        for seq in range(1, 16):
            started = time.perf_counter()
            client.send_frame(b"jpeg", w=419, h=633, seq=seq, want=("play",))
            message = client.wait_for_message(timeout=1.0)
            delays.append(time.perf_counter() - started)
            assert message is not None
            assert message["seq"] == seq
    delays.sort()
    p50 = delays[len(delays) // 2]
    assert p50 < 0.015, f"send->reply p50={p50 * 1000:.1f} ms"


def test_bounded_queue_drops_oldest_under_concurrent_send(monkeypatch: pytest.MonkeyPatch) -> None:
    import websockets.sync.client as ws_client

    class GatedConnection(FakeConnection):
        def __init__(self, incoming: Sequence[str]) -> None:
            super().__init__(incoming)
            self.frame_send_started = threading.Event()
            self.release_frame_send = threading.Event()
            self.frame_seqs: list[int] = []

        def send(self, message: str | bytes | list[str]) -> None:
            if isinstance(message, str):
                payload = json.loads(message)
                if payload.get("type") == "frame":
                    self.frame_seqs.append(int(payload["seq"]))
                    self.frame_send_started.set()
                    assert self.release_frame_send.wait(timeout=2.0)
            super().send(message)

    fake = GatedConnection([hello_ack_text()])
    monkeypatch.setattr(ws_client, "connect", lambda url, **kwargs: fake)
    client = Client("ws://fake")
    try:
        client.connect()
        first = threading.Thread(
            target=lambda: client.send_frame(b"jpeg", w=419, h=633, seq=1, want=("play",)),
        )
        first.start()
        assert fake.frame_send_started.wait(timeout=1.0)

        started = time.monotonic()
        for seq in (2, 3, 4):
            client.send_frame(b"jpeg", w=419, h=633, seq=seq, want=("play",))
        assert time.monotonic() - started < 0.1
        assert list(client._tx)  # queue bounded, frames pending behind the in-flight send
        assert len(client._tx) == 2

        fake.release_frame_send.set()
        first.join(timeout=2.0)
        assert not first.is_alive()
        assert fake.frame_seqs == [1, 3, 4]
    finally:
        fake.release_frame_send.set()
        client.close()
