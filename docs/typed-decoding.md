# Typed decoding of server messages (`0.3.0`)

Design note for the `0.3.0` contract change. Normative wire rules stay in
[CONTRACT.md](../CONTRACT.md); the CNP wire format does **not** change in this release.

## Problem

`clashnet.client` trusted the wire: `json.loads` output was queued and handed to callers
through `cast(ServerMessage, ...)`. Consumers (`py-clash-bot`) then re-implemented tolerant
parsing — coordinate pairs, model identity, `playable` masks — because the client gave them
no validated shape. Two parsers, one contract, no validation at the boundary.

## Split

- `clashnet.decode` owns the wire boundary: it takes the untrusted result of `json.loads`
  (typed `object`) and returns typed, normalized values. Narrowing is `isinstance` only —
  no `Any`, no unvalidated `cast`.
- `clashnet.client` decodes every inbound message with `decode_server_message` before it
  reaches a queue, so `poll()` / `drain()` / `request()` / `infer()` / `decide()` return
  decoded messages only.
- Consumers own mapping to their own domain (bot/policy/state/UI) and stop parsing protocol
  JSON.

## Public API — `clashnet.decode`

```python
class DecodeError(ValueError):        # .path: str, .message: str; strict mode only
    ...

type CoordKey = Literal["xy_px", "xy_norm"]
type PlayKind = ActionType            # Literal["deploy", "none", "ability"]
type PlayableMask = list[bool] | list[int]

class ModelInfo(TypedDict, total=False):        # id: str; name: str; version: str
class DecodedPlay(TypedDict, total=False):      # type/slot/card/xy_px/xy_norm/game_s/source/model
class DecodedPlayMessage(TypedDict):            # type: "play"; seq: int; play: DecodedPlay | None;
                                                # playable: NotRequired[PlayableMask]
class DecodedErrorInfo(TypedDict, total=False): # code: str; message: str
class DecodedErrorMessage(TypedDict):           # type: "error"; error: DecodedErrorInfo;
                                                # seq: NotRequired[int]
class DecodedStateMessage(TypedDict):           # type: "state"; seq: int;
                                                # state: Mapping[str, object]  (vision-owned)
class DecodedHelloAck(TypedDict):               # type: "hello_ack"; capabilities: Capabilities

type DecodedServerMessage = (
    DecodedPlayMessage | DecodedErrorMessage | DecodedStateMessage | DecodedHelloAck
)

parse_coord_pair(raw: Mapping[str, object], key: CoordKey) -> tuple[float, float] | None
parse_model_info(raw: object) -> ModelInfo | None
parse_play(raw: object) -> DecodedPlay | None
parse_playable(raw: Mapping[str, object]) -> PlayableMask | None
parse_capabilities(raw: object) -> Capabilities | None
decode_play_message(raw: object) -> DecodedPlayMessage | None
decode_error_message(raw: object) -> DecodedErrorMessage | None
decode_state_message(raw: object) -> DecodedStateMessage | None
decode_hello_ack(raw: object) -> DecodedHelloAck | None
decode_server_message(raw: object, *, strict: bool = False) -> DecodedServerMessage | None
```

### Semantics

| Input | Result |
| --- | --- |
| Not a JSON object | `None` (`DecodeError` when `strict`) |
| Unknown `type` | `None` always, even in `strict` (clients ignore unknown types) |
| Known `type`, malformed body | `None` (`DecodeError(path, message)` when `strict`) |
| Unknown fields, unknown `v` | Ignored / tolerated (forward compatible) |
| `play: null` | Valid message with `play: None` (contract §4.2) |
| `play` with unknown kind, or not an object | Message dropped |
| `seq` missing, boolean, or non-integer | `play`/`state` dropped; `error` omits `seq` |
| Numbers | `int`/`float` only, booleans excluded, non-finite (`NaN`/`±inf`) rejected |
| `xy_px` / `xy_norm` | Exactly two numbers → `tuple[float, float]`, else field omitted |
| `playable` | All-bool list → bool mask; all non-bool ints in `0..3`, unique → index list; anything else → field omitted |
| `model` (play) | Tolerant: keeps `id`/`name`/`version` strings that are present; empty → omitted |
| `state` payload | Envelope validated; nested state stays `Mapping[str, object]` — use `clashnet.validate.validate_state` for schema checks |
| `hello_ack` | `capabilities` validated: `vision`, `play`, `actions`, `state_schema` required; `frame`, `max_hz`, `models`, `retention` preserved when valid; unknown fields dropped |

Tolerant decoding is the default because the transport must not die on one bad frame;
`strict=True` exists for tests, conformance, and servers that want hard failures.

## `clashnet.client` changes (breaking → `0.3.0`)

- `_handle()` decodes: `payload: object = json.loads(raw)` → `decode_server_message(payload)`.
  Undecodable messages are dropped and counted; they never reach a queue.
- Queue, `poll()`, `drain()`, `request()` carry `DecodedServerMessage`; `infer()` returns
  `DecodedStateMessage`, `decide()` returns `DecodedPlayMessage`; `connect()` returns
  validated `Capabilities`. No `cast` at the boundary.
- New `Client.dropped: int` — count of inbound messages rejected by the decoder.
- New constructor kwargs (additive): `headers: Mapping[str, str] | None`,
  `hello_metadata: Mapping[str, object] | None`, `model_version: str | None`.
  `_open()` passes `additional_headers`; `_send()` merges `hello_metadata` into `hello`
  without overwriting `v`, `type`, `session_id`, or `client`, and sets
  `client.model_version`. This lets consumers stop subclassing `_open`/`_send`.

## Compatibility

- Wire format: unchanged. No new required fields, no renames.
- Python API: `client` return types change from unvalidated wire dicts to decoded messages
  (`state` becomes `Mapping[str, object]`; `play` may be `None`). Breaking for Python
  consumers, therefore a minor bump under D-051 (`0.2.0` → `0.3.0`).
- Additive for everything else: new module, new kwargs, new `dropped` property.
- Consumers that only need decisions can ignore `state`; consumers that need typed state
  validate it explicitly with `validate_state`.
