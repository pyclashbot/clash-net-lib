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
  (typed `object`) and returns structurally validated, normalized values. Narrowing is
  `isinstance` only — no `Any`, no unvalidated `cast`.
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
type PlayableMask = tuple[bool, bool, bool, bool]

class ModelInfo(TypedDict, total=False):        # id: str; name: str; version: str
class _DecodedPlayBase(TypedDict):              # type: PlayKind (always present)
class DecodedPlay(_DecodedPlayBase, total=False):  # slot/card/xy_px/xy_norm/game_s/source/model
class DecodedPlayMessage(TypedDict):            # type: "play"; seq: int; play: DecodedPlay | None;
                                                # playable/model/timings: NotRequired
class DecodedErrorInfo(TypedDict, total=False): # code: str; message: str
class DecodedErrorMessage(TypedDict):           # type: "error"; error: DecodedErrorInfo;
                                                # seq: NotRequired[int]
class DecodedStateMessage(TypedDict):           # type: "state"; seq: int;
                                                # state: Mapping[str, object]  (vision-owned)
                                                # timings: NotRequired[Mapping[str, object]]
class DecodedHelloAck(TypedDict):               # type: "hello_ack"; capabilities: Capabilities

type DecodedServerMessage = (
    DecodedPlayMessage | DecodedErrorMessage | DecodedStateMessage | DecodedHelloAck
)
type QueuedServerMessage = (
    DecodedPlayMessage | DecodedErrorMessage | DecodedStateMessage
)                                       # DecodedServerMessage without the consumed hello_ack

SERVER_MESSAGE_TYPES: frozenset[str]            # the known `type` values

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
| Numbers | `int`/`float` only, booleans excluded, non-finite (`NaN`/`±inf`) omitted |
| Numbers too large for `float` | `10**400` and friends make the containing message malformed: dropped (lenient) / `DecodeError` (strict) — never `OverflowError` |
| `xy_px` / `xy_norm` | Exactly two finite numbers → `tuple[float, float]`, else field omitted |
| `playable` | Exactly four booleans → canonical `tuple[bool, bool, bool, bool]`; all non-bool ints in `0..3`, unique → canonical mask (`[]` → all `False`); anything else (wrong length, mixture, out-of-range, duplicates, non-list) → field omitted |
| `model` (play object and envelope) | Tolerant: keeps `id`/`name`/`version` strings that are present; empty → omitted; the two models are preserved independently, never merged |
| `timings` (play/state envelope) | Preserved only when it is a JSON object; otherwise omitted |
| `state` payload | Envelope validated; nested state stays `Mapping[str, object]` — use `clashnet.validate.validate_state` for schema checks |
| `hello_ack` | `capabilities` structurally validated: `vision`, `play`, `actions`, `state_schema` required; `frame`, `max_hz`, `models`, `retention` preserved when valid; unknown fields dropped |

Tolerant decoding is the default because the transport must not die on one bad frame;
`strict=True` exists for tests, conformance, and servers that want hard failures. The
client additionally treats an invalid `hello_ack` as fatal: `connect()` raises
`InvalidAckError` with the failing path instead of timing out.

`playable` is canonicalized at the boundary because the contract has four hand slots.
Consumers get one shape (a fixed four-bool tuple) and never re-run the bool-mask vs
index-list narrowing. A bool mask of the wrong length is rejected rather than silently
marking slots unplayable.

## Divergence from `clashnet.validate`

`decode` is **not** JSON-Schema validation. It answers "can this be represented as a
typed message without dying?", not "does this satisfy every contract rule?". The
divergences below are intentional and pinned by
[`tests/test_decode_vs_validate.py`](../tests/test_decode_vs_validate.py): each payload
decodes successfully *and* fails `clashnet.validate.errors(payload, "envelope")`.

| Divergence | Schema rule | Reason |
| --- | --- | --- |
| Missing or unknown `v` accepted | `v` is required and `const "0.1"` | Forward compatibility; the package version travels out of band |
| `playable` bool mask accepted and canonicalized | schema expects unique integer indices `0..3` | Both encodings are documented on the wire; the decoder normalizes them |
| `slot` (and `cell`/`confidence`) not range-checked | `slot` is `0..3`, `cell` `0..153`, `confidence` `0..1` | Range enforcement is game policy; the consumer clamps before clicking |
| `xy_norm` outside `0..1` accepted | schema bounds normalized coordinates | Same: clamping/geometry is the consumer's job |
| Partial `deploy` accepted (`slot` only) | deploy requires `xy_norm`, `game_s`, `source` | The game loop must not drop a frame it can partially use; consumers fill defaults |
| `error` without `message` accepted | `error.message` required | Tolerant error reporting; the code alone is actionable |
| Negative `seq` accepted | `seq` is `>= 0` | Correlation only needs equality; server policy owns numbering |

Tolerance is not an accident: the transport must be total for a game loop, and the bot
already clamps/validates action ranges. Callers that want the full contract run
`clashnet.validate` (the `[validate]` extra) on the decoded values; the core client does
not take that dependency.

## Why `decode` is a submodule

`clashnet.decode` is deliberately not re-exported from `clashnet/__init__.py`. The package
root stays shape-only (`types`, `protocols`, `vocab`, version constants), matching the
established `clashnet.validate` / `clashnet.client` submodule pattern. Decoding has one
internal consumer (the reference client) and roughly twenty public names; importing a
submodule is an explicit opt-in, keeps `from clashnet import *` small, and avoids making
decoder policy look like part of the wire shape. `clashnet.decode.__all__` is the
documented public surface.

## `clashnet.client` changes (breaking → `0.3.0`)

- `_handle()` decodes: `payload: object = json.loads(raw)` → `decode_server_message(payload)`.
  The decode call is defensive (any decoder exception is a counted drop), so a bad message
  can never reach the transport loop and trigger a reconnect cycle.
- Queue, `poll()`, `drain()`, `request()` carry `QueuedServerMessage` —
  `DecodedServerMessage` without `DecodedHelloAck`, because the handshake consumes acks
  and never queues them. `infer()` returns `DecodedStateMessage`, `decide()` returns
  `DecodedPlayMessage`; `connect()` returns validated `Capabilities`. No `cast` at the
  boundary.
- New `Client.dropped: int` — count of genuinely malformed inbound messages (bad JSON,
  non-object, known type with an invalid body).
- New `Client.last_drop_reason: str | None` — the most recent drop's static
  `DecodeError` path and reason (or `"message: invalid JSON"` / `"message: must be a JSON
  object"`). It contains no payload values, so it is safe to log. Unknown types do not
  update it.
- New `Client.unknown_types: int` — count of messages whose `type` is not a known CNP
  server type. These are forward-compatible extensions, not garbage, so they are not
  counted as drops.
- New `InvalidAckError(ClientError)` — `connect()` raises it when a `hello_ack` fails
  capability validation (e.g. an older server omits a required key), instead of waiting
  for `connect_timeout` and raising an opaque `ClientTimeout`.
- New constructor kwargs (additive): `headers: Mapping[str, str] | None`,
  `hello_metadata: Mapping[str, object] | None`, `model_version: str | None`.
  `_open()` passes `additional_headers`; `_send()` merges `hello_metadata` into `hello`
  without overwriting `v`, `type`, `session_id`, or `client`, and sets
  `client.model_version`. This lets consumers stop subclassing `_open`/`_send`.
- `Client.capabilities` (and `connect()`) return a deep copy of the cached capabilities;
  mutating the result cannot corrupt the client.
- Decoded messages alias the freshly parsed dict. `_handle` discards that payload right
  after enqueueing, so there is no shared mutable state and no defensive copy is needed.
- `infer()` returns a structurally decoded state payload, **not** a schema-validated
  `State`. Consumers that need the typed state call `clashnet.validate.validate_state`
  (the `[validate]` extra).

## Compatibility

- Wire format: unchanged. No new required fields, no renames.
- Python API: `client` return types change from unvalidated wire dicts to decoded messages
  (`state` becomes `Mapping[str, object]`; `play` may be `None`; `playable` is a canonical
  four-bool tuple). Breaking for Python consumers, therefore a minor bump under D-051
  (`0.2.0` → `0.3.0`).
- The handshake is stricter than in `0.2.0`: an invalid `hello_ack` is a distinct fatal
  error (`InvalidAckError`), not a timeout and not accepted raw.
- Additive for everything else: new module, new kwargs, new `dropped` and `unknown_types`
  counters.
- Consumers that only need decisions can ignore `state`; consumers that need typed state
  validate it explicitly with `validate_state`.
