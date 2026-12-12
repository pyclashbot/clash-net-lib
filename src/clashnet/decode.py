"""Typed decoding for CNP server messages.

The wire is untrusted JSON. This module accepts the result of ``json.loads`` (an
``object``) and returns structurally validated, normalized values. This is *not*
JSON-Schema validation: tolerance is deliberate, and several payloads that
``clashnet.validate`` rejects (missing ``v``, bool ``playable``, out-of-range slots,
partial deploy actions, ...) still decode here. See "Divergence from
``clashnet.validate``" in ``docs/typed-decoding.md`` for the pinned difference.

Unknown fields are ignored; malformed messages are dropped (``None``) by default, or
raise :class:`DecodeError` when ``strict=True``.

Narrowing is ``isinstance`` only: no ``Any`` and no unvalidated ``cast`` escapes into
callers. The public ``decode_*`` helpers are lenient; the private ``_decode_*`` helpers
raise :class:`DecodeError` with a precise path so ``decode_server_message`` can report
where structural validation failed.
"""

import math
from collections.abc import Callable, Mapping
from typing import Final, Literal, NotRequired, TypedDict

from .types import ActionType, Capabilities, FrameCaps, ImageFormat, ModelRef, Retention

__all__ = [
    "SERVER_MESSAGE_TYPES",
    "CoordKey",
    "DecodeError",
    "DecodedErrorInfo",
    "DecodedErrorMessage",
    "DecodedHelloAck",
    "DecodedPlay",
    "DecodedPlayMessage",
    "DecodedServerMessage",
    "DecodedStateMessage",
    "ModelInfo",
    "PlayKind",
    "PlayableMask",
    "QueuedServerMessage",
    "decode_error_message",
    "decode_hello_ack",
    "decode_play_message",
    "decode_server_message",
    "decode_state_message",
    "parse_capabilities",
    "parse_coord_pair",
    "parse_model_info",
    "parse_play",
    "parse_playable",
]

type CoordKey = Literal["xy_px", "xy_norm"]
type PlayKind = ActionType
type PlayableMask = tuple[bool, bool, bool, bool]

_PLAYABLE_SLOTS = 4


class DecodeError(ValueError):
    """A recognized CNP message failed validation.

    ``path`` is a dotted/indexed location inside the message, e.g. ``"play.seq"`` or
    ``"hello_ack.capabilities.actions[1]"``. Raised only by ``strict=True`` decoding.
    """

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        self.message = message
        super().__init__(f"{path}: {message}")


class ModelInfo(TypedDict, total=False):
    """Tolerant model identity used by decoded plays."""

    id: str
    name: str
    version: str


class _DecodedPlayBase(TypedDict):
    """Required part of a decoded play: the kind is always validated and present."""

    type: PlayKind


class DecodedPlay(_DecodedPlayBase, total=False):
    """A normalized play action; permissive where consumers tolerate missing fields."""

    slot: int
    card: str
    xy_px: tuple[float, float]
    xy_norm: tuple[float, float]
    game_s: float
    source: str
    model: ModelInfo


class DecodedPlayMessage(TypedDict):
    """A structurally validated ``play`` envelope. ``play`` may be ``null`` (§4.2)."""

    type: Literal["play"]
    seq: int
    play: DecodedPlay | None
    playable: NotRequired[PlayableMask]
    model: NotRequired[ModelInfo]
    timings: NotRequired[Mapping[str, object]]


class DecodedErrorInfo(TypedDict, total=False):
    """The tolerant ``error`` object inside a decoded error envelope."""

    code: str
    message: str


class DecodedErrorMessage(TypedDict):
    """A structurally validated ``error`` envelope."""

    type: Literal["error"]
    error: DecodedErrorInfo
    seq: NotRequired[int]


class DecodedStateMessage(TypedDict):
    """A structurally validated ``state`` envelope.

    ``state`` stays an opaque mapping here: vision-state schema normalization belongs to
    the vision layer, not the transport/decision decoder. Use
    ``clashnet.validate.validate_state`` for schema checks.
    """

    type: Literal["state"]
    seq: int
    state: Mapping[str, object]
    timings: NotRequired[Mapping[str, object]]


class DecodedHelloAck(TypedDict):
    """A structurally validated ``hello_ack`` envelope."""

    type: Literal["hello_ack"]
    capabilities: Capabilities


type DecodedServerMessage = (
    DecodedPlayMessage | DecodedErrorMessage | DecodedStateMessage | DecodedHelloAck
)

# ``hello_ack`` is consumed by the client handshake and never queued, so streaming and
# request callers see this narrower union.
type QueuedServerMessage = DecodedPlayMessage | DecodedErrorMessage | DecodedStateMessage


# ---- narrowing helpers --------------------------------------------------


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return value if isinstance(value, Mapping) else None


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class _Unrepresentable:
    """Marker for an ``int`` whose magnitude overflows ``float``."""


_UNREPRESENTABLE = _Unrepresentable()


def _as_number(value: object) -> float | _Unrepresentable | None:
    """Return a finite float, ``None`` for non-numbers, or the overflow marker.

    Never raises: an integer too large for ``float`` becomes ``_UNREPRESENTABLE`` so
    callers can decide between omitting the field and rejecting the message.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return _UNREPRESENTABLE
    return number if math.isfinite(number) else None


def _number(value: object, path: str) -> float | None:
    """Like ``_as_number``, but an unrepresentable integer is a validation error."""
    number = _as_number(value)
    if isinstance(number, _Unrepresentable):
        raise DecodeError(path, "number is too large to represent as a float")
    return number


def _as_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _as_action_type(value: object) -> ActionType | None:
    if value == "deploy":
        return "deploy"
    if value == "none":
        return "none"
    if value == "ability":
        return "ability"
    return None


def _as_image_format(value: object) -> ImageFormat | None:
    if value == "jpeg":
        return "jpeg"
    if value == "webp":
        return "webp"
    if value == "png":
        return "png"
    return None


def _require_mapping(value: object, path: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise DecodeError(path, "must be a JSON object")
    return value


def _require_str(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise DecodeError(path, "must be a string")
    return value


def _require_int(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DecodeError(path, "must be an integer")
    return value


def _require_bool(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise DecodeError(path, "must be a boolean")
    return value


def _require_list(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise DecodeError(path, "must be a list")
    return value


# ---- field parsers ------------------------------------------------------


def _coord_pair(
    raw: Mapping[str, object], key: CoordKey, path: str
) -> tuple[float, float] | None:
    value = raw.get(key)
    if not isinstance(value, list | tuple) or len(value) != 2:
        return None
    first = _number(value[0], f"{path}[0]")
    second = _number(value[1], f"{path}[1]")
    if first is None or second is None:
        return None
    return first, second


def parse_coord_pair(raw: Mapping[str, object], key: CoordKey) -> tuple[float, float] | None:
    """Parse an untrusted two-number coordinate pair.

    Excludes booleans, NaN/inf, and integers too large for a float; any failure yields
    ``None`` so a lenient caller can omit the field.
    """
    try:
        return _coord_pair(raw, key, key)
    except DecodeError:
        return None


def parse_model_info(raw: object) -> ModelInfo | None:
    """Normalize an untrusted model object without assuming required fields."""
    data = _as_mapping(raw)
    if data is None:
        return None
    info: ModelInfo = {}
    model_id = _as_str(data.get("id"))
    if model_id is not None:
        info["id"] = model_id
    name = _as_str(data.get("name"))
    if name is not None:
        info["name"] = name
    version = _as_str(data.get("version"))
    if version is not None:
        info["version"] = version
    return info or None


def _parse_model_ref(raw: object) -> ModelRef | None:
    data = _as_mapping(raw)
    if data is None:
        return None
    model_id = _as_str(data.get("id"))
    version = _as_str(data.get("version"))
    if model_id is None or version is None:
        return None
    ref: ModelRef = {"id": model_id, "version": version}
    featurizer = _as_str(data.get("featurizer"))
    if featurizer is not None:
        ref["featurizer"] = featurizer
    return ref


def _parse_models(raw: object) -> list[ModelRef] | None:
    if not isinstance(raw, list):
        return None
    models: list[ModelRef] = []
    for entry in raw:
        model = _parse_model_ref(entry)
        if model is None:
            return None
        models.append(model)
    return models


def _parse_play(raw: object, path: str) -> DecodedPlay:
    data = _require_mapping(raw, path)
    kind = _as_action_type(data.get("type"))
    if kind is None:
        raise DecodeError(f"{path}.type", "must be one of 'deploy', 'none', 'ability'")

    play: DecodedPlay = {"type": kind}
    slot = _as_int(data.get("slot"))
    if slot is not None:
        play["slot"] = slot
    card = _as_str(data.get("card"))
    if card is not None:
        play["card"] = card
    source = _as_str(data.get("source"))
    if source is not None:
        play["source"] = source
    game_s = _number(data.get("game_s"), f"{path}.game_s")
    if game_s is not None:
        play["game_s"] = game_s
    xy_px = _coord_pair(data, "xy_px", f"{path}.xy_px")
    if xy_px is not None:
        play["xy_px"] = xy_px
    xy_norm = _coord_pair(data, "xy_norm", f"{path}.xy_norm")
    if xy_norm is not None:
        play["xy_norm"] = xy_norm
    model = parse_model_info(data.get("model"))
    if model is not None:
        play["model"] = model
    return play


def parse_play(raw: object) -> DecodedPlay | None:
    """Normalize one untrusted play object, or return None if its kind is invalid."""
    try:
        return _parse_play(raw, "play")
    except DecodeError:
        return None


def parse_playable(raw: Mapping[str, object]) -> PlayableMask | None:
    """Parse ``playable`` as a canonical four-slot deployability mask.

    Accepts either exactly four booleans or a list of unique slot indices in ``0..3``;
    an index list is converted to the mask, including ``[]`` -> all ``False``. Anything
    else (wrong length, mixed types, out-of-range, duplicates, non-list) yields ``None``.
    """
    value = raw.get("playable")
    if not isinstance(value, list):
        return None
    if not value:
        return (False, False, False, False)
    if all(isinstance(entry, bool) for entry in value):
        mask = [entry for entry in value if isinstance(entry, bool)]
        if len(mask) != _PLAYABLE_SLOTS:
            return None
        return (mask[0], mask[1], mask[2], mask[3])
    slots = [entry for entry in value if isinstance(entry, int) and not isinstance(entry, bool)]
    if len(slots) != len(value) or any(slot < 0 or slot > 3 for slot in slots):
        return None
    if len(set(slots)) != len(slots):
        return None
    return (0 in slots, 1 in slots, 2 in slots, 3 in slots)


def _parse_error_info(raw: Mapping[str, object]) -> DecodedErrorInfo:
    info: DecodedErrorInfo = {}
    code = _as_str(raw.get("code"))
    if code is not None:
        info["code"] = code
    message = _as_str(raw.get("message"))
    if message is not None:
        info["message"] = message
    return info


def _parse_frame_caps(raw: object) -> FrameCaps | None:
    data = _as_mapping(raw)
    if data is None:
        return None
    caps: FrameCaps = {}
    formats_raw = data.get("formats")
    if isinstance(formats_raw, list):
        formats = [fmt for entry in formats_raw if (fmt := _as_image_format(entry)) is not None]
        if len(formats) == len(formats_raw):
            caps["formats"] = formats
    max_bytes = _as_int(data.get("max_bytes"))
    if max_bytes is not None and max_bytes > 0:
        caps["max_bytes"] = max_bytes
    return caps or None


def _parse_retention(raw: object) -> Retention | None:
    data = _as_mapping(raw)
    if data is None:
        return None
    requires_consent = _as_bool(data.get("requires_consent"))
    if requires_consent is None:
        return None
    return {"requires_consent": requires_consent}


def _parse_capabilities(raw: object, path: str) -> Capabilities:
    data = _require_mapping(raw, path)
    vision = _require_bool(data.get("vision"), f"{path}.vision")
    play = _require_bool(data.get("play"), f"{path}.play")
    state_schema = _require_str(data.get("state_schema"), f"{path}.state_schema")
    actions_raw = _require_list(data.get("actions"), f"{path}.actions")

    actions: list[ActionType] = []
    for index, entry in enumerate(actions_raw):
        action = _as_action_type(entry)
        if action is None:
            raise DecodeError(
                f"{path}.actions[{index}]", "must be one of 'deploy', 'none', 'ability'"
            )
        if action in actions:
            raise DecodeError(f"{path}.actions[{index}]", "must be unique")
        actions.append(action)

    caps: Capabilities = {
        "vision": vision,
        "play": play,
        "actions": actions,
        "state_schema": state_schema,
    }
    frame = _parse_frame_caps(data.get("frame"))
    if frame is not None:
        caps["frame"] = frame
    max_hz = _number(data.get("max_hz"), f"{path}.max_hz")
    if max_hz is not None and max_hz > 0:
        caps["max_hz"] = max_hz
    models = _parse_models(data.get("models"))
    if models is not None:
        caps["models"] = models
    retention = _parse_retention(data.get("retention"))
    if retention is not None:
        caps["retention"] = retention
    return caps


def parse_capabilities(raw: object) -> Capabilities | None:
    """Validate the required capability keys and preserve known optional fields."""
    try:
        return _parse_capabilities(raw, "capabilities")
    except DecodeError:
        return None


# ---- message decoders ---------------------------------------------------


def _decode_play_message(raw: object) -> DecodedPlayMessage:
    data = _require_mapping(raw, "play")
    if data.get("type") != "play":
        raise DecodeError("play.type", "message type must be 'play'")
    seq = _require_int(data.get("seq"), "play.seq")
    if "play" not in data:
        raise DecodeError("play.play", "is required (use null for 'no play')")
    play_raw = data["play"]
    play = None if play_raw is None else _parse_play(play_raw, "play.play")
    message: DecodedPlayMessage = {"type": "play", "seq": seq, "play": play}
    playable = parse_playable(data)
    if playable is not None:
        message["playable"] = playable
    model = parse_model_info(data.get("model"))
    if model is not None:
        message["model"] = model
    timings = _as_mapping(data.get("timings"))
    if timings is not None:
        message["timings"] = timings
    return message


def _decode_error_message(raw: object) -> DecodedErrorMessage:
    data = _require_mapping(raw, "error")
    if data.get("type") != "error":
        raise DecodeError("error.type", "message type must be 'error'")
    error = _require_mapping(data.get("error"), "error.error")
    message: DecodedErrorMessage = {"type": "error", "error": _parse_error_info(error)}
    seq = _as_int(data.get("seq"))
    if seq is not None:
        message["seq"] = seq
    return message


def _decode_state_message(raw: object) -> DecodedStateMessage:
    data = _require_mapping(raw, "state")
    if data.get("type") != "state":
        raise DecodeError("state.type", "message type must be 'state'")
    seq = _require_int(data.get("seq"), "state.seq")
    state = _require_mapping(data.get("state"), "state.state")
    message: DecodedStateMessage = {"type": "state", "seq": seq, "state": state}
    timings = _as_mapping(data.get("timings"))
    if timings is not None:
        message["timings"] = timings
    return message


def _decode_hello_ack(raw: object) -> DecodedHelloAck:
    data = _require_mapping(raw, "hello_ack")
    if data.get("type") != "hello_ack":
        raise DecodeError("hello_ack.type", "message type must be 'hello_ack'")
    capabilities = _parse_capabilities(data.get("capabilities"), "hello_ack.capabilities")
    return {"type": "hello_ack", "capabilities": capabilities}


def decode_play_message(raw: object) -> DecodedPlayMessage | None:
    """Decode a ``play`` envelope structurally, or return None if malformed."""
    try:
        return _decode_play_message(raw)
    except DecodeError:
        return None


def decode_error_message(raw: object) -> DecodedErrorMessage | None:
    """Decode an ``error`` envelope structurally, or return None if malformed."""
    try:
        return _decode_error_message(raw)
    except DecodeError:
        return None


def decode_state_message(raw: object) -> DecodedStateMessage | None:
    """Decode a ``state`` envelope structurally; the nested state stays vision-owned."""
    try:
        return _decode_state_message(raw)
    except DecodeError:
        return None


def decode_hello_ack(raw: object) -> DecodedHelloAck | None:
    """Decode a ``hello_ack`` envelope and structurally validate its capabilities."""
    try:
        return _decode_hello_ack(raw)
    except DecodeError:
        return None


_DECODERS: dict[str, Callable[[object], DecodedServerMessage]] = {
    "play": _decode_play_message,
    "error": _decode_error_message,
    "state": _decode_state_message,
    "hello_ack": _decode_hello_ack,
}

SERVER_MESSAGE_TYPES: Final[frozenset[str]] = frozenset(_DECODERS)


def decode_server_message(raw: object, *, strict: bool = False) -> DecodedServerMessage | None:
    """Decode one server message.

    Known-but-malformed messages produce ``None`` unless ``strict=True``, in which case
    they raise :class:`DecodeError` with a precise ``path``. Unknown message types always
    return ``None``, even in strict mode: clients must ignore types they do not know.
    """
    try:
        data = _require_mapping(raw, "message")
        kind = data.get("type")
        if not isinstance(kind, str):
            return None
        decoder = _DECODERS.get(kind)
        if decoder is None:
            return None
        return decoder(data)
    except DecodeError:
        if strict:
            raise
        return None
