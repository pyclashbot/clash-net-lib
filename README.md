# clash-net-lib

The public shape contract for the **Clash Net Protocol (CNP)**.

This repository defines the messages and domain types that a local bot, a remote
server, and a third-party model can all speak. It is a **shape library**, not an
inference runtime: no transport, no models, no auth, no game logic.

- Normative contract: [CONTRACT.md](CONTRACT.md)
- Protocol name: **Clash Net Protocol (CNP)**
- Version: `0.3.0`
- State schema: `1.2`
- License: MIT

## Status

`0.2.0` added the optional reference WebSocket client (`clashnet.client`); `0.3.0` adds
typed decoding at that boundary (`clashnet.decode`) and changes the client's Python
return types. The wire format does not change. The core is still shape-only: JSON
Schema, Python types, `Vision`/`Policy` Protocols, a fixture vocabulary, and a
conformance CLI. Consumer adapters live in consumer repositories.

## Install

`0.3.0` is not on PyPI yet. From this repository:

```bash
uv sync --extra test
uv run clashnet-conformance
```

When published:

```bash
pip install clash-net-lib             # types + Protocols only
pip install 'clash-net-lib[validate]' # + JSON Schema validation
pip install 'clash-net-lib[client]'   # + reference WebSocket client
```

Python 3.12+.

## Use

```python
from clashnet import State, Action, Vision, Policy
from clashnet.validate import validate_state, validate_action

validate_state(state)
validate_action(action)
```

Conformance over the bundled fixtures:

```bash
clashnet-conformance
clashnet-conformance --json
```

## Typed decoding

`clashnet.decode` turns the untrusted result of `json.loads` into structurally validated
messages. It is the boundary the client uses; consumers can use it directly for messages
they receive elsewhere.

```python
import json
from clashnet.decode import DecodeError, decode_server_message

raw = json.loads(text)  # object, not Any
message = decode_server_message(raw)  # DecodedServerMessage | None
if message is None:
    ...  # unknown type or malformed body: drop the frame
elif message["type"] == "play":
    play = message["play"]  # DecodedPlay | None
    mask = message.get("playable")  # tuple[bool, bool, bool, bool] | absent

# strict mode raises with a precise path ("play.seq", "hello_ack.capabilities", ...)
try:
    decode_server_message(raw, strict=True)
except DecodeError as error:
    print(error.path, error.message)
```

Decoded shapes:

- `DecodedPlayMessage` — `type`, `seq`, `play` (`DecodedPlay | None`), optional
  `playable`, envelope `model`, and `timings`.
- `DecodedErrorMessage` — `type`, `error` (`code`/`message` when present), optional
  `seq`.
- `DecodedStateMessage` — `type`, `seq`, `state` as `Mapping[str, object]`, optional
  `timings`; run `validate_state` when you need the state schema.
- `DecodedHelloAck` — `type`, validated `capabilities`. `decode_server_message` can
  return it, but the client handshake consumes it; queued streaming messages use the
  narrower `QueuedServerMessage` alias (the same union without the ack).

`DecodedPlay` always carries `type`; the rest (`slot`, `card`, coordinates, `game_s`,
`source`, `model`) are optional. Coordinate pairs normalize to `tuple[float, float]`;
booleans, `NaN`, and infinities are never numbers; an integer too large for `float` makes
the message malformed instead of raising `OverflowError`. `playable` is canonicalized to a
four-bool tuple (`[0, 2]` → `(True, False, True, False)`); a bool mask of any other length
is rejected. Other invalid optional fields are omitted rather than failing the message.

Decoding is structural, not JSON-Schema validation: it deliberately tolerates payloads
`clashnet.validate` rejects (missing `v`, bool `playable`, out-of-range slots, partial
deploy actions, ...). See the divergence table in
[docs/typed-decoding.md](docs/typed-decoding.md#divergence-from-clashnetvalidate).

## Client

The reference client is a thin synchronous WebSocket binding: `hello`/`hello_ack`,
framing, base64, 30 KB fragmentation, `seq` correlation, and reconnect. It contains no
capture, game logic, or model code. Every inbound message is decoded before it is
queued, so streaming calls only return validated messages.

```python
from clashnet.client import Client

with Client(
    "wss://example/ws",
    consent_training=False,
    headers={"Authorization": "Bearer ..."},  # -> additional_headers
    hello_metadata={"region": "eu"},  # merged into hello (reserved keys win)
    model_version="policy-2026-07",  # -> hello.client.model_version
) as client:
    play_message = client.decide(jpeg_bytes, w=419, h=633)  # DecodedPlayMessage
    play = play_message["play"]  # DecodedPlay | None (null is valid)

# streaming (inline send + blocking receive; no polling loop)
client = Client("wss://example/ws", consent_training=False)
client.connect()  # -> Capabilities
client.send_frame(jpeg_bytes, w=419, h=633, seq=1, want=("state", "play"))
message = client.wait_for_message(timeout=0.5)  # DecodedServerMessage | None
client.close()

print(client.dropped)          # malformed inbound messages (never queued)
print(client.unknown_types)    # forward-compatible message types we do not know
print(client.last_drop_reason)  # static path/reason for the latest drop (no payload data)

# one-shot helpers
from clashnet.client import decide, infer

play = decide("wss://example/ws", jpeg_bytes, w=419, h=633, consent_training=False)
state = infer("wss://example/ws", jpeg_bytes, w=419, h=633)
```

`hello_metadata` never overwrites `v`, `type`, `session_id`, or `client`.
`headers` must map `str` keys to `str` values (otherwise `ValueError`).

By default frames are JSON text messages (base64 image, fragmented at `max_frame_bytes`)
and the client offers `permessage-deflate`. Pass `binary_frames=True` to send the
additive binary frame format (`uint32 BE header length | UTF-8 JSON header without
`image.b64` | raw image bytes`); that option pairs with `compression=None` so the
handshake does not offer deflate. `build_binary_frame()` builds the same bytes for
tests/tools, and JSON text frames remain the fallback when `binary_frames=False`.
Malformed inbound messages are dropped and counted by `dropped`; message types this
client does not know are counted separately by `unknown_types`. Neither ever appears in
`poll()` / `drain()` / `request()`. `last_drop_reason` reports the latest drop as a static
`DecodeError` path/reason (or `"message: invalid JSON"`), never with payload values, so it
is safe to log. An invalid `hello_ack` is fatal: `connect()` raises
`clashnet.client.InvalidAckError` (with the failing path) instead of timing out.

`client.capabilities` and `connect()` return a deep copy, so mutating them cannot corrupt
the client. `infer()` returns a structurally decoded state envelope, not a schema-validated
`State`; call `clashnet.validate.validate_state` (the `[validate]` extra) when the state
schema matters.

## Layout

```
CONTRACT.md                  normative contract
src/clashnet/types.py        TypedDicts for messages, state, action
src/clashnet/decode.py       typed decoding for inbound server messages
src/clashnet/protocols.py    Vision and Policy Protocols
src/clashnet/vocab.py        fixture vocabulary + stable hash
src/clashnet/schema/         JSON Schema (source of truth)
src/clashnet/fixtures/       golden / degenerate / action / envelope fixtures
src/clashnet/validate.py     lazy jsonschema validation
src/clashnet/conformance.py  fixture conformance CLI
src/clashnet/client.py       optional reference WebSocket client
tests/                       schema + fixture + client tests
```

## Compatibility

- Required core: `v`, `type`, `seq` (plus `session_id` for stateful messages).
- Everything else is optional and may be `null`/`unknown`.
- Unknown fields are ignored; unknown cards and unit classes pass through as strings.
- Additive changes within a minor; breaking changes bump the major.
- Servers fill defaults; clients must tolerate missing optional fields.
- `0.3.0` changes the Python return types of `clashnet.client` (decoded messages,
  `state` as `Mapping[str, object]`, `play` possibly `None`, `playable` as a four-bool
  tuple) and validates the handshake: an invalid `hello_ack` raises `InvalidAckError`.
  The wire format and the `clashnet` type names are unchanged.

## License

MIT. See [LICENSE](LICENSE).
