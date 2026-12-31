"""Reference WebSocket binding for the Clash Net Protocol.

The core ``clashnet`` package is shape-only. This module is the optional reference
transport: install ``clash-net-lib[client]`` to use it. It requires ``websockets`` only
when a connection is opened, so ``import clashnet`` never pulls in a transport.

Every inbound message is decoded by :func:`clashnet.decode.decode_server_message` before
it reaches a queue, so callers only ever see structurally validated, typed messages.
Malformed input is dropped and counted by :attr:`Client.dropped`, with the latest static
path/reason in :attr:`Client.last_drop_reason`; message types this client does not know
are ignored and counted by :attr:`Client.unknown_types`. An invalid ``hello_ack`` is
fatal: :meth:`Client.connect` raises :class:`InvalidAckError` instead of timing out.

Decoded messages alias the freshly parsed payload dict; ``_handle`` discards that payload
immediately, so no defensive copy is needed.

The client is synchronous and built for a game loop:

- ``send_frame()`` sends inline from the calling thread (no polling delay). A small
  bounded drop-oldest queue absorbs concurrent callers while one send is in flight;
  the queue holds at most two frames and is drained by whichever caller owns the
  send, so a single caller blocks only for its own ``send()``.
- ``binary_frames=True`` sends frames as the additive binary format
  (``uint32 BE header length | UTF-8 JSON header | raw image bytes``) and pairs with
  ``compression=None`` (no permessage-deflate). JSON text frames remain the default
  and keep the deflate default.
- ``wait_for_message()`` / ``poll()`` block on the receive condition until a decoded
  message arrives (or the connection closes); ``drain()`` returns queued messages
  (``QueuedServerMessage``, never ``hello_ack``) without blocking.
- ``request()`` / ``infer()`` / ``decide()`` are blocking conveniences for scripts/tests.
- A single worker thread owns the connection, hello handshake, and receives.
- Reconnects with backoff and re-sends ``hello``.
- ``connected`` reports the live socket: it is ``False`` as soon as a socket that
  completed ``hello_ack`` is gone, and ``capabilities`` is cleared with it.
- A handshake rejection that cannot succeed on retry (any 4xx, a malformed upgrade
  response) is fatal on the first attempt; only connection failures, timeouts, and 5xx
  responses retry, within ``connect_timeout``.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import itertools
import json
import ssl
import struct
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Literal, Protocol, TypedDict, Unpack, cast

from .decode import (
    SERVER_MESSAGE_TYPES,
    DecodedPlayMessage,
    DecodedStateMessage,
    DecodeError,
    QueuedServerMessage,
    decode_server_message,
)
from .types import (
    ByeMessage,
    Capabilities,
    ClientMessage,
    FrameMessage,
    HelloMessage,
    ImageFormat,
)
from .version import CONTRACT_VERSION, PROTOCOL_VERSION

__all__ = [
    "Client",
    "ClientError",
    "ClientNotConnected",
    "ClientTimeout",
    "InvalidAckError",
    "ServerError",
    "build_binary_frame",
    "build_bye",
    "build_frame",
    "build_hello",
    "chunk_text",
    "connect",
    "decide",
    "infer",
]

_RESERVED_HELLO_KEYS = frozenset(("v", "type", "session_id", "client"))


class ClientError(RuntimeError):
    """Base client error."""


class ClientNotConnected(ClientError):
    """Raised when a streaming operation is used before ``connect()``."""


class ClientTimeout(ClientError):
    """Raised when a handshake or response does not arrive in time."""


class ServerError(ClientError):
    """Raised when the server returns an ``error`` message for a request."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class InvalidAckError(ClientError):
    """Raised when the server's ``hello_ack`` fails capability validation."""


class _Connection(Protocol):
    """The subset of the ``websockets`` connection API the worker uses."""

    def send(self, message: str | bytes | list[str]) -> None: ...

    def recv(self, timeout: float | None = None) -> str | bytes: ...

    def close(self) -> None: ...


class _SendFrameOptions(TypedDict, total=False):
    """Optional ``send_frame()`` arguments forwarded through ``request()``."""

    image_format: ImageFormat
    frame_ts: int | None
    fight_id: str | None
    consent_training: bool | None


class _ClientOptions(TypedDict, total=False):
    """Optional ``Client`` constructor arguments forwarded by module helpers."""

    session_id: str | None
    consent_training: bool | None
    client_name: str
    client_version: str
    connect_timeout: float
    request_timeout: float
    max_frame_bytes: int
    reconnect: bool
    headers: Mapping[str, str] | None
    hello_metadata: Mapping[str, object] | None
    model_version: str | None
    compression: str | None
    binary_frames: bool
    ping_interval: float | None
    ssl_context: ssl.SSLContext | None


class _ClientHelperOptions(TypedDict, total=False):
    """``Client`` options for helpers that pass ``consent_training`` explicitly.

    TypedDict inheritance cannot remove keys, so this repeats ``_ClientOptions``
    without ``consent_training`` to avoid a duplicate-keyword overlap under ``Unpack``.
    """

    session_id: str | None
    client_name: str
    client_version: str
    connect_timeout: float
    request_timeout: float
    max_frame_bytes: int
    reconnect: bool
    headers: Mapping[str, str] | None
    hello_metadata: Mapping[str, object] | None
    model_version: str | None
    compression: str | None
    binary_frames: bool
    ping_interval: float | None
    ssl_context: ssl.SSLContext | None


def build_hello(
    *,
    session_id: str,
    client_name: str = "clashnet-client",
    client_version: str = CONTRACT_VERSION,
) -> HelloMessage:
    """Build a valid ``hello`` message."""
    return {
        "v": PROTOCOL_VERSION,
        "type": "hello",
        "session_id": session_id,
        "client": {"name": client_name, "version": client_version},
    }


def build_bye(*, session_id: str) -> ByeMessage:
    """Build a valid ``bye`` message."""
    if not session_id:
        raise ValueError("session_id is required")
    return {"v": PROTOCOL_VERSION, "type": "bye", "session_id": session_id}


def _frame_header(
    *,
    session_id: str,
    seq: int,
    w: int,
    h: int,
    image_format: ImageFormat,
    frame_ts: int | None,
    fight_id: str | None,
    want: Sequence[Literal["state", "play"]],
    consent_training: bool | None,
) -> dict[str, object]:
    """Build the frame envelope without ``image.b64`` (shared JSON/binary fields)."""
    message: dict[str, object] = {
        "v": PROTOCOL_VERSION,
        "type": "frame",
        "session_id": session_id,
        "seq": int(seq),
        "image": {"format": image_format, "w": int(w), "h": int(h)},
        "want": list(want),
    }
    if frame_ts is not None:
        message["frame_ts"] = int(frame_ts)
    if fight_id is not None:
        message["fight_id"] = fight_id
    if consent_training is not None:
        message["consent"] = {"training": bool(consent_training)}
    return message


def _validate_frame(image: bytes, w: int, h: int) -> None:
    if not image:
        raise ValueError("image is empty")
    if w <= 0 or h <= 0:
        raise ValueError("image dimensions must be positive")


def build_frame(
    *,
    session_id: str,
    seq: int,
    image: bytes,
    w: int,
    h: int,
    image_format: ImageFormat = "jpeg",
    frame_ts: int | None = None,
    fight_id: str | None = None,
    want: Sequence[Literal["state", "play"]] = ("state", "play"),
    consent_training: bool | None = None,
) -> FrameMessage:
    """Build a valid ``frame`` message. ``image`` is already encoded bytes."""
    _validate_frame(image, w, h)
    header = _frame_header(
        session_id=session_id,
        seq=seq,
        w=w,
        h=h,
        image_format=image_format,
        frame_ts=frame_ts,
        fight_id=fight_id,
        want=want,
        consent_training=consent_training,
    )
    image_meta = header["image"]
    assert isinstance(image_meta, dict)
    image_meta["b64"] = base64.b64encode(image).decode("ascii")
    return cast(FrameMessage, header)


def build_binary_frame(
    *,
    session_id: str,
    seq: int,
    image: bytes,
    w: int,
    h: int,
    image_format: ImageFormat = "jpeg",
    frame_ts: int | None = None,
    fight_id: str | None = None,
    want: Sequence[Literal["state", "play"]] = ("state", "play"),
    consent_training: bool | None = None,
) -> bytes:
    """Build an additive binary frame: header length | JSON header | raw image bytes.

    The layout matches the edge ``decodeBinaryFrame``: a uint32 big-endian header
    length, the UTF-8 JSON envelope without ``image.b64``, then the raw encoded image
    bytes (for example JPEG).
    """
    _validate_frame(image, w, h)
    header = _frame_header(
        session_id=session_id,
        seq=seq,
        w=w,
        h=h,
        image_format=image_format,
        frame_ts=frame_ts,
        fight_id=fight_id,
        want=want,
        consent_training=consent_training,
    )
    header_bytes = json.dumps(header, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return struct.pack(">I", len(header_bytes)) + header_bytes + image


def chunk_text(text: str, size: int) -> list[str]:
    """Split a JSON string into WebSocket fragments of at most ``size`` characters.

    ``json.dumps(..., ensure_ascii=True)`` keeps the payload ASCII, so splitting at any
    character boundary is safe.
    """
    if size <= 0:
        raise ValueError("size must be positive")
    return [text[index : index + size] for index in range(0, len(text), size)]


class Client:
    """Synchronous CNP WebSocket client with a streaming and a request API."""

    def __init__(
        self,
        url: str,
        *,
        session_id: str | None = None,
        consent_training: bool | None = None,
        client_name: str = "clashnet-client",
        client_version: str = CONTRACT_VERSION,
        connect_timeout: float = 10.0,
        request_timeout: float = 10.0,
        max_frame_bytes: int = 30_000,
        reconnect: bool = True,
        headers: Mapping[str, str] | None = None,
        hello_metadata: Mapping[str, object] | None = None,
        model_version: str | None = None,
        compression: str | None = "deflate",
        binary_frames: bool = False,
        ping_interval: float | None = 20.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if not url:
            raise ValueError("url is required")
        if max_frame_bytes < 1024:
            raise ValueError("max_frame_bytes must be at least 1024")
        self.url = url
        self.session_id = session_id or uuid.uuid4().hex
        self.consent_training = consent_training
        self.client_name = client_name
        self.client_version = client_version
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.max_frame_bytes = max_frame_bytes
        self.reconnect = reconnect
        self.headers = _validate_headers(headers)
        self.hello_metadata: dict[str, object] = dict(hello_metadata or {})
        self.model_version = model_version
        self.binary_frames = bool(binary_frames)
        # Binary raw-image frames pair with no permessage-deflate: deflate costs
        # client CPU and saves no wire bytes over raw JPEG. JSON frames keep the
        # deflate default unless the caller overrides ``compression``.
        self.compression = None if self.binary_frames else compression
        self.ping_interval = ping_interval

        self._stop = threading.Event()
        self._close_lock = threading.Lock()
        self._cv = threading.Condition()
        self._tx: deque[ClientMessage | bytes] = deque(maxlen=2)
        self._rx: deque[QueuedServerMessage] = deque(maxlen=64)
        self._sending = False
        self._send_lock = threading.Lock()
        self._ssl_context = ssl_context
        self._ssl_context_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._conn: _Connection | None = None
        self._capabilities: Capabilities | None = None
        self._fatal: ClientError | None = None
        self._handshake_deadline: float | None = None
        self._last_error: str | None = None
        self._seq = itertools.count(1)
        self._dropped = 0
        self._unknown_types = 0
        self._last_drop_reason: str | None = None

    def __enter__(self) -> Client:
        if not self.connected:
            self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def capabilities(self) -> Capabilities | None:
        """Capabilities from the latest valid ``hello_ack``.

        Returns a deep copy: mutating the result cannot corrupt the client's cached
        capabilities.
        """
        capabilities = self._capabilities
        return None if capabilities is None else copy.deepcopy(capabilities)

    @property
    def connected(self) -> bool:
        """Whether a live socket has completed ``hello_ack``.

        This tracks the socket, not just the worker thread: a dropped or closed
        connection reports ``False`` immediately, even while a reconnect is pending.
        """
        thread = self._thread
        return thread is not None and thread.is_alive() and self._capabilities is not None

    @property
    def fatal(self) -> ClientError | None:
        """The typed error that stopped the worker for good, or ``None`` while healthy.

        It is set whenever :meth:`connect` fails and whenever :attr:`reconnect` is
        ``False`` and the connection is lost; it is cleared by the next
        :meth:`connect`.
        """
        return self._fatal

    @property
    def last_error(self) -> str | None:
        """Last transport error observed by the worker (for status messages)."""
        return self._last_error

    @property
    def dropped(self) -> int:
        """Number of inbound messages that were malformed and rejected (never queued)."""
        with self._cv:
            return self._dropped

    @property
    def unknown_types(self) -> int:
        """Number of inbound messages with a ``type`` this client does not know.

        Unknown types are a forward-compatibility signal, not garbage: they are kept
        separate from :attr:`dropped`.
        """
        with self._cv:
            return self._unknown_types

    @property
    def last_drop_reason(self) -> str | None:
        """Static path/reason for the most recent :attr:`dropped` message, if any.

        The value is a ``DecodeError`` path plus its static reason (for example
        ``"play.play.xy_px[0]: number is too large to represent as a float"``) or a
        fixed string for unparseable JSON. It never contains a value from the payload,
        so it is safe to log. Unknown message types do not update it.
        """
        with self._cv:
            return self._last_drop_reason

    @property
    def pending(self) -> int:
        """Number of queued decoded server messages."""
        with self._cv:
            return len(self._rx)

    def connect(self) -> Capabilities:
        """Open the socket and wait for a valid ``hello_ack``."""
        thread = self._thread
        if thread is not None and thread.is_alive() and self._capabilities is not None:
            raise ClientError("client is already connected")
        if thread is None or not thread.is_alive():
            self._stop.clear()
            self._fatal = None
            self._capabilities = None
            self._handshake_deadline = time.monotonic() + self.connect_timeout
            thread = threading.Thread(target=self._run, name="clashnet-client", daemon=True)
            self._thread = thread
            thread.start()

        deadline = time.monotonic() + self.connect_timeout
        timed_out = False
        fatal: ClientError | None = None
        with self._cv:
            while self._capabilities is None:
                if self._fatal is not None:
                    fatal = self._fatal
                    break
                if not thread.is_alive():
                    # The worker stopped without a handshake (for example close()).
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self._cv.wait(remaining)
            if self._capabilities is not None:
                return copy.deepcopy(self._capabilities)

        self.close()
        if fatal is not None:
            raise fatal
        if timed_out:
            raise ClientTimeout("timed out waiting for hello_ack")
        raise ClientError("connection closed before hello_ack")

    def close(self) -> None:
        """Send a best-effort ``bye``, stop the worker, and close the socket.

        Idempotent and safe when the socket is already closed or was never opened.
        The ``bye`` lets a metering server flush the session on its message path
        before the WebSocket close; it is bounded by a short timeout and never
        prevents or delays closing the socket for long.
        """
        with self._close_lock:
            connection = self._conn
            if connection is not None:
                self._send_bye(connection)
            self._stop.set()
            with self._cv:
                self._capabilities = None
                self._handshake_deadline = None
                self._cv.notify_all()
            if connection is not None:
                with contextlib.suppress(Exception):
                    connection.close()
            thread = self._thread
            if thread is not None:
                thread.join(timeout=5.0)
                self._thread = None
            self._conn = None

    def _send_bye(self, connection: _Connection) -> None:
        """Send ``bye`` before close, suppressing errors and bounding the wait."""
        try:
            bye = build_bye(session_id=self.session_id)
        except Exception:
            return

        def send() -> None:
            with contextlib.suppress(Exception):
                self._send(connection, bye)

        sender = threading.Thread(target=send, name="clashnet-bye", daemon=True)
        sender.start()
        sender.join(timeout=0.5)

    def send_frame(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int,
        image_format: ImageFormat = "jpeg",
        frame_ts: int | None = None,
        fight_id: str | None = None,
        want: Sequence[Literal["state", "play"]] = ("state", "play"),
        consent_training: bool | None = None,
    ) -> None:
        """Send a frame inline from the calling thread.

        A single caller blocks only for its own ``send()``. If other callers submit
        frames while a send is in flight, the oldest pending frame is dropped once
        more than two are queued; the caller owning the send flushes the queue.
        """
        if not self.connected:
            raise ClientNotConnected("call connect() before send_frame()")
        consent = self.consent_training if consent_training is None else consent_training
        payload: ClientMessage | bytes
        if self.binary_frames:
            payload = build_binary_frame(
                session_id=self.session_id,
                seq=seq,
                image=image,
                w=w,
                h=h,
                image_format=image_format,
                frame_ts=frame_ts,
                fight_id=fight_id,
                want=want,
                consent_training=consent,
            )
        else:
            payload = build_frame(
                session_id=self.session_id,
                seq=seq,
                image=image,
                w=w,
                h=h,
                image_format=image_format,
                frame_ts=frame_ts,
                fight_id=fight_id,
                want=want,
                consent_training=consent,
            )
        with self._cv:
            if len(self._tx) == self._tx.maxlen:
                self._tx.popleft()
            self._tx.append(payload)
            self._cv.notify_all()
        self._flush_tx()

    def poll(self, timeout: float = 0.0) -> QueuedServerMessage | None:
        """Return the newest queued decoded message, discarding older ones.

        Waits up to ``timeout`` on the receive condition; returns ``None`` early if
        the connection closes or the worker stops.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        with self._cv:
            if not self._wait_for_message_locked(deadline):
                return None
            newest = self._rx.pop()
            self._rx.clear()
            return newest

    def wait_for_message(self, timeout: float | None = None) -> QueuedServerMessage | None:
        """Block until a decoded message is queued and return the oldest one.

        Waits on the receive condition (no polling). ``timeout=None`` waits until a
        message arrives or the connection closes. Returns ``None`` on timeout or when
        the worker stops / the socket is disconnected.
        """
        deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
        with self._cv:
            if not self._wait_for_message_locked(deadline):
                return None
            return self._rx.popleft()

    def drain(self) -> list[QueuedServerMessage]:
        """Return and clear all queued decoded messages in arrival order."""
        with self._cv:
            messages = list(self._rx)
            self._rx.clear()
            return messages

    def request(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int | None = None,
        want: Sequence[Literal["state", "play"]] = ("state",),
        timeout: float | None = None,
        **kwargs: Unpack[_SendFrameOptions],
    ) -> QueuedServerMessage:
        """Send one frame and wait for the matching decoded response."""
        if not self.connected:
            self.connect()
        request_seq = next(self._seq) if seq is None else int(seq)
        self.send_frame(image, w=w, h=h, seq=request_seq, want=want, **kwargs)
        return self._wait_for(
            request_seq,
            set(want),
            self.request_timeout if timeout is None else timeout,
        )

    def infer(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int | None = None,
        timeout: float | None = None,
        **kwargs: Unpack[_SendFrameOptions],
    ) -> DecodedStateMessage:
        """Blocking convenience: one frame in, one decoded ``state`` message out.

        The ``state`` payload is structurally decoded, not schema-validated: the client
        cannot promise a typed ``State``. Call ``clashnet.validate.validate_state`` (the
        ``[validate]`` extra) when the state schema matters.
        """
        result = self.request(
            image,
            w=w,
            h=h,
            seq=seq,
            want=("state",),
            timeout=timeout,
            **kwargs,
        )
        if result["type"] != "state":
            raise ClientError(f"expected state message, got {result['type']!r}")
        return result

    def decide(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int | None = None,
        timeout: float | None = None,
        **kwargs: Unpack[_SendFrameOptions],
    ) -> DecodedPlayMessage:
        """Blocking convenience: one frame in, one decoded ``play`` message out."""
        result = self.request(
            image,
            w=w,
            h=h,
            seq=seq,
            want=("play",),
            timeout=timeout,
            **kwargs,
        )
        if result["type"] != "play":
            raise ClientError(f"expected play message, got {result['type']!r}")
        return result

    def _wait_for(self, seq: int, types: set[str], timeout: float) -> QueuedServerMessage:
        deadline = time.monotonic() + max(timeout, 0.0)
        with self._cv:
            while True:
                for index, message in enumerate(self._rx):
                    if message.get("seq") != seq:
                        continue
                    if message["type"] == "error":
                        del self._rx[index]
                        error = message["error"]
                        raise ServerError(
                            error.get("code", "error"),
                            error.get("message", ""),
                        )
                    if message["type"] in types:
                        del self._rx[index]
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ClientTimeout(f"timed out waiting for {sorted(types)} seq={seq}")
                self._cv.wait(remaining)

    def _wait_for_message_locked(self, deadline: float | None) -> bool:
        """Wait until ``_rx`` is non-empty; caller holds ``_cv``.

        Returns ``False`` when the deadline passes or the worker can no longer
        deliver messages (disconnected, fatal, closed, or stopped).
        """
        while not self._rx:
            thread = self._thread
            if self._stop.is_set() or self._fatal is not None:
                return False
            if thread is not None and (not thread.is_alive() or self._capabilities is None):
                return False
            if deadline is None:
                self._cv.wait()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cv.wait(remaining)
        return True

    # ---- worker ---------------------------------------------------------

    def _run(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            connection = None
            try:
                connection = self._open()
                self._conn = connection
                self._send(
                    connection,
                    build_hello(
                        session_id=self.session_id,
                        client_name=self.client_name,
                        client_version=self.client_version,
                    ),
                )
                backoff = 0.5
                while not self._stop.is_set():
                    # websockets' sync connection already reads the socket in its own
                    # event thread; recv() is a queue-get, so block with no timeout
                    # instead of polling. Frames are sent inline by send_frame().
                    try:
                        raw = connection.recv(timeout=None)
                    except TimeoutError:
                        continue
                    self._handle(raw)
            except ClientError as exc:
                self._last_error = str(exc)
                self._record_fatal(exc)
                return
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
            finally:
                if connection is not None:
                    with contextlib.suppress(Exception):
                        connection.close()
                self._conn = None
                # No socket can be trusted after this point, so ``connected`` and
                # ``capabilities`` must not describe the connection that just died.
                self._mark_disconnected()
            if self._stop.is_set():
                return
            if not self.reconnect:
                self._record_fatal(ClientError(f"connection lost: {self._last_error}"))
                return
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 10.0)

    def _record_fatal(self, exc: ClientError) -> None:
        """Record why the worker stopped and wake anything waiting on the handshake."""
        with self._cv:
            self._fatal = exc
            self._cv.notify_all()

    def _mark_disconnected(self) -> None:
        """Forget the handshake of a dead socket so ``connected`` reports ``False``."""
        with self._cv:
            self._capabilities = None
            self._cv.notify_all()

    def _open(self) -> _Connection:
        try:
            from websockets.exceptions import InvalidStatus
            from websockets.sync.client import connect
        except ImportError as exc:
            raise ClientError("install 'clash-net-lib[client]' for the WebSocket binding") from exc
        open_timeout = self._open_timeout()
        ssl_context = self._ssl_context_for_url()
        try:
            if self.headers:
                headers = dict(self.headers)
                if ssl_context is not None:
                    return connect(
                        self.url,
                        max_size=1 << 20,
                        open_timeout=open_timeout,
                        additional_headers=headers,
                        compression=self.compression,
                        ping_interval=self.ping_interval,
                        ssl=ssl_context,
                    )
                return connect(
                    self.url,
                    max_size=1 << 20,
                    open_timeout=open_timeout,
                    additional_headers=headers,
                    compression=self.compression,
                    ping_interval=self.ping_interval,
                )
            if ssl_context is not None:
                return connect(
                    self.url,
                    max_size=1 << 20,
                    open_timeout=open_timeout,
                    compression=self.compression,
                    ping_interval=self.ping_interval,
                    ssl=ssl_context,
                )
            return connect(
                self.url,
                max_size=1 << 20,
                open_timeout=open_timeout,
                compression=self.compression,
                ping_interval=self.ping_interval,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            if 500 <= status <= 599:
                # The server is healthy but unavailable; a retry can succeed.
                raise
            # A rejected upgrade (401/403/404, ...) will not succeed on retry.
            raise ClientError(f"handshake rejected: HTTP {status}") from None
        except OSError:
            # Connection refused, reset, DNS, or an open timeout: transient.
            raise
        except Exception as exc:
            raise ClientError(f"handshake failed: {type(exc).__name__}") from None

    def _open_timeout(self) -> float:
        """Per-attempt open timeout, clamped to what is left of the handshake budget."""
        timeout = self.connect_timeout
        deadline = self._handshake_deadline
        if deadline is None:
            return timeout
        return max(0.05, min(timeout, deadline - time.monotonic()))

    def _ssl_context_for_url(self) -> ssl.SSLContext | None:
        """Return the shared TLS context for ``wss://`` URLs (reused across connects)."""
        if not self.url.lower().startswith("wss://"):
            return None
        with self._ssl_context_lock:
            if self._ssl_context is None:
                self._ssl_context = ssl.create_default_context()
            return self._ssl_context

    def _send(self, connection: _Connection, message: ClientMessage | bytes) -> None:
        if isinstance(message, bytes):
            # Binary frames are already complete; never fragment or re-encode them.
            with self._send_lock:
                connection.send(message)
            return
        payload = self._prepare(message)
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        chunks = chunk_text(text, self.max_frame_bytes)
        with self._send_lock:
            if len(chunks) == 1:
                connection.send(text)
            else:
                connection.send(chunks)

    def _flush_tx(self) -> None:
        """Send queued frames on the calling thread; only one caller flushes."""
        with self._cv:
            if self._sending:
                return
            self._sending = True
        try:
            while True:
                with self._cv:
                    if not self._tx:
                        self._sending = False
                        return
                    message = self._tx.popleft()
                    connection = self._conn
                if connection is None:
                    raise ClientNotConnected("connection lost before frame could be sent")
                self._send(connection, message)
        except BaseException:
            with self._cv:
                self._sending = False
                self._cv.notify_all()
            raise

    def _prepare(self, message: ClientMessage) -> Mapping[str, object]:
        if message["type"] != "hello":
            return message
        payload: dict[str, object] = {
            key: value
            for key, value in self.hello_metadata.items()
            if key not in _RESERVED_HELLO_KEYS
        }
        payload.update(message)
        if self.model_version is not None:
            client = dict(message.get("client", {}))
            client["model_version"] = self.model_version
            payload["client"] = client
        return payload

    def _handle(self, raw: str | bytes) -> None:
        try:
            payload: object = json.loads(raw)
        except (TypeError, ValueError):
            self._record_drop("message: invalid JSON")
            return
        try:
            message = decode_server_message(payload)
        except Exception:
            # No decoder bug may escape into the transport loop and recycle the socket.
            self._record_drop("message: decoder failure")
            return
        if message is None:
            self._handle_undecodable(payload)
            return
        if message["type"] == "hello_ack":
            capabilities = message["capabilities"]
            with self._cv:
                self._capabilities = capabilities
                # The handshake is done; a later reconnect gets a fresh budget.
                self._handshake_deadline = None
                self._cv.notify_all()
            return
        with self._cv:
            self._rx.append(message)
            self._cv.notify_all()

    def _handle_undecodable(self, payload: object) -> None:
        kind = _payload_type(payload)
        if kind == "hello_ack":
            reason = _strict_drop_reason(payload)
            self._record_drop(reason)
            raise InvalidAckError(reason)
        if kind is not None and kind not in SERVER_MESSAGE_TYPES:
            self._record_unknown_type()
            return
        self._record_drop(_strict_drop_reason(payload))

    def _record_drop(self, reason: str) -> None:
        with self._cv:
            self._dropped += 1
            self._last_drop_reason = reason

    def _record_unknown_type(self) -> None:
        with self._cv:
            self._unknown_types += 1


def _payload_type(payload: object) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    kind = payload.get("type")
    return kind if isinstance(kind, str) else None


def _strict_drop_reason(payload: object) -> str:
    """Path + static reason from a strict re-decode; never includes payload values."""
    try:
        decode_server_message(payload, strict=True)
    except DecodeError as error:
        return f"{error.path}: {error.message}"
    except Exception:
        return "message: failed to decode"
    return "message: failed to decode"


def _validate_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if headers is None:
        return {}
    validated: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError("headers must map str keys to str values")
        validated[key] = value
    return validated


def connect(url: str, **client_kwargs: Unpack[_ClientOptions]) -> Client:
    """Create a client and complete the ``hello`` handshake."""
    client = Client(url, **client_kwargs)
    client.connect()
    return client


def infer(
    url: str,
    image: bytes,
    *,
    w: int,
    h: int,
    seq: int | None = None,
    timeout: float | None = None,
    image_format: ImageFormat = "jpeg",
    frame_ts: int | None = None,
    fight_id: str | None = None,
    consent_training: bool | None = None,
    **client_kwargs: Unpack[_ClientHelperOptions],
) -> DecodedStateMessage:
    """One-shot convenience: connect, send one frame, return the decoded ``state``."""
    with connect(url, consent_training=consent_training, **client_kwargs) as client:
        return client.infer(
            image,
            w=w,
            h=h,
            seq=seq,
            timeout=timeout,
            image_format=image_format,
            frame_ts=frame_ts,
            fight_id=fight_id,
        )


def decide(
    url: str,
    image: bytes,
    *,
    w: int,
    h: int,
    seq: int | None = None,
    timeout: float | None = None,
    image_format: ImageFormat = "jpeg",
    frame_ts: int | None = None,
    fight_id: str | None = None,
    consent_training: bool | None = None,
    **client_kwargs: Unpack[_ClientHelperOptions],
) -> DecodedPlayMessage:
    """One-shot convenience: connect, send one frame, return the decoded ``play``."""
    with connect(url, consent_training=consent_training, **client_kwargs) as client:
        return client.decide(
            image,
            w=w,
            h=h,
            seq=seq,
            timeout=timeout,
            image_format=image_format,
            frame_ts=frame_ts,
            fight_id=fight_id,
        )
