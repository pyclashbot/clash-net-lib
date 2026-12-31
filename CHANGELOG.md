# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Wire-format changes are
called out separately from Python API changes.

## [Unreleased]

### Fixed

- `clashnet.client.Client.connect()` fails fast when the server rejects the handshake.
  A 4xx upgrade response (for example `401` or `403`) or a malformed upgrade is fatal on
  the first attempt and raises `ClientError` with the status in its message. Previously
  such a rejection was retried with backoff until `connect_timeout` expired and the caller
  only saw a bare `ClientTimeout`. Only connection failures, open timeouts, and 5xx
  responses retry, and each attempt is clamped to what is left of `connect_timeout`, so the
  whole handshake stays bounded by it. The wire format is unchanged.
- `Client.connected` tracks the live socket again. A connection that is dropped, closed,
  or reconnecting reports `False` promptly, `Client.capabilities` is cleared with it, and
  `send_frame()` raises `ClientNotConnected` instead of queueing frames on a dead socket.
  Previously `connected` stayed `True` after a mid-battle disconnect until `close()` was
  called.
- `Client.connect()` no longer stalls until `connect_timeout` when the worker stops with
  `reconnect=False`. Every exit path from the worker now records the reason and wakes the
  caller, so a connection that cannot be opened fails immediately.

### Added

- `Client.fatal` exposes the `ClientError` that stopped the worker for good (a rejected
  handshake, a lost connection with `reconnect=False`, or an invalid `hello_ack`), or
  `None` while the client is healthy. It is cleared by the next call to `connect()`.
- Optional additive binary frames (`Client(..., binary_frames=True)` and
  `build_binary_frame`): `uint32 BE header length | UTF-8 JSON header without image.b64 |
  raw image bytes`. Enabling binary frames pairs with `compression=None` (no
  permessage-deflate), since raw JPEG does not benefit from deflate. JSON text frames
  remain the default and keep the deflate default. The wire format is additive and
  backward compatible.
