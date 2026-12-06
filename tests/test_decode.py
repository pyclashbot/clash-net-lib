"""Adversarial tests for typed decoding at the wire boundary."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

from clashnet.decode import (
    DecodedErrorMessage,
    DecodedHelloAck,
    DecodedPlay,
    DecodedPlayMessage,
    DecodedServerMessage,
    DecodedStateMessage,
    DecodeError,
    PlayKind,
    QueuedServerMessage,
    decode_error_message,
    decode_hello_ack,
    decode_play_message,
    decode_server_message,
    decode_state_message,
    parse_capabilities,
    parse_coord_pair,
    parse_model_info,
    parse_play,
    parse_playable,
)
from clashnet.types import ActionType, Capabilities

FIXTURES = Path(__file__).parent / "fixtures" / "adversarial_server_messages.json"

CAPABILITIES: Capabilities = {
    "vision": True,
    "play": True,
    "actions": ["deploy", "none", "ability"],
    "state_schema": "1.2",
}

FULL_PLAY = {
    "v": "9.9",
    "type": "play",
    "seq": 4,
    "play": {
        "type": "deploy",
        "slot": 2,
        "card": "Hog Rider",
        "xy_px": [212, 410],
        "xy_norm": [0.51, 0.84],
        "game_s": 118,
        "source": "remote-policy",
        "model": {"id": "policy", "version": "2026-07", "extra": True},
        "cell": 87,
        "confidence": 0.42,
    },
    "playable": [0, 2],
    "timings": {"server_ms": 410},
    "unknown": {"nested": True},
}

FULL_PLAY_DECODED = {
    "type": "play",
    "seq": 4,
    "play": {
        "type": "deploy",
        "slot": 2,
        "card": "Hog Rider",
        "xy_px": (212.0, 410.0),
        "xy_norm": (0.51, 0.84),
        "game_s": 118.0,
        "source": "remote-policy",
        "model": {"id": "policy", "version": "2026-07"},
    },
    "playable": (True, False, True, False),
    "timings": {"server_ms": 410},
}


# ---- error model and type aliases ---------------------------------------


def test_decode_error_is_value_error_with_path_and_message() -> None:
    error = DecodeError("play.seq", "must be an integer")
    assert isinstance(error, ValueError)
    assert error.path == "play.seq"
    assert error.message == "must be an integer"
    assert str(error) == "play.seq: must be an integer"


def test_play_kind_aliases_action_type() -> None:
    assert PlayKind.__value__ is ActionType


def test_queued_alias_excludes_hello_ack() -> None:
    assert QueuedServerMessage is not DecodedServerMessage
    queued = get_args(QueuedServerMessage.__value__)
    decoded = get_args(DecodedServerMessage.__value__)
    assert DecodedHelloAck in decoded
    assert DecodedHelloAck not in queued
    assert set(queued) == set(decoded) - {DecodedHelloAck}


def test_typed_dict_shapes_match_the_design() -> None:
    assert DecodedPlayMessage.__required_keys__ == frozenset({"type", "seq", "play"})
    assert DecodedStateMessage.__required_keys__ == frozenset({"type", "seq", "state"})
    assert DecodedHelloAck.__required_keys__ == frozenset({"type", "capabilities"})
    assert DecodedErrorMessage.__required_keys__ == frozenset({"type", "error"})
    assert DecodedPlay.__required_keys__ == frozenset({"type"})
    assert DecodedPlay.__optional_keys__ == frozenset(
        {"slot", "card", "xy_px", "xy_norm", "game_s", "source", "model"}
    )
    hints = get_type_hints(DecodedPlayMessage)
    assert hints["play"] == DecodedPlay | None
    assert get_type_hints(DecodedStateMessage)["state"] == Mapping[str, object]


# ---- envelope-level tolerance ------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [None, [], [1], "state", 1, 1.5, True],
    ids=["none", "list", "list-int", "str", "int", "float", "bool"],
)
def test_non_object_input_is_dropped(raw: object) -> None:
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == "message"
    assert caught.value.message == "must be a JSON object"


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "mystery"},
        {"type": "mystery", "seq": 1, "play": None},
        {"type": 7, "seq": 1},
        {"type": None},
        {"seq": 1},
        {},
    ],
    ids=["unknown", "unknown-payload", "type-int", "type-null", "no-type", "empty"],
)
def test_unknown_or_missing_type_is_none_even_in_strict_mode(raw: dict[str, object]) -> None:
    assert decode_server_message(raw) is None
    assert decode_server_message(raw, strict=True) is None


def test_unknown_type_is_not_queued_but_valid_type_is() -> None:
    assert decode_server_message({"type": "bye", "session_id": "s"}) is None
    assert decode_server_message({"type": "play", "seq": 1, "play": None}) is not None


# ---- play ---------------------------------------------------------------


def test_full_play_message_normalizes_and_drops_unknown_fields() -> None:
    message = decode_server_message(FULL_PLAY)
    assert message == FULL_PLAY_DECODED
    assert decode_server_message(FULL_PLAY, strict=True) == FULL_PLAY_DECODED


CONTRACT_PLAY = {
    "v": "0.1",
    "type": "play",
    "seq": 42,
    "play": {
        "type": "deploy",
        "slot": 2,
        "card": "Hog Rider",
        "xy_px": [212, 410],
        "xy_norm": [0.51, 0.84],
        "cell": 87,
        "game_s": 118.4,
        "source": "remote-policy",
        "model": {"id": "policy", "version": "2026-07"},
        "confidence": 0.42,
    },
    "playable": [0, 1, 3],
    "model": {"id": "policy", "version": "2026-07"},
    "timings": {"server_ms": 410},
}


def test_contract_play_example_preserves_envelope_model_and_timings() -> None:
    message = decode_server_message(CONTRACT_PLAY)
    assert message is not None
    assert message["type"] == "play"
    assert message["model"] == {"id": "policy", "version": "2026-07"}
    assert message["timings"] == {"server_ms": 410}
    assert message["playable"] == (True, True, False, True)
    assert message["play"] is not None
    assert message["play"]["model"] == {"id": "policy", "version": "2026-07"}


def test_envelope_model_and_play_model_are_independent() -> None:
    raw = {
        "type": "play",
        "seq": 1,
        "play": {"type": "none", "model": {"id": "play-model", "version": "1"}},
        "model": {"id": "envelope-model", "version": "2"},
    }
    message = decode_play_message(raw)
    assert message is not None
    assert message["model"] == {"id": "envelope-model", "version": "2"}
    assert message["play"] is not None
    assert message["play"]["model"] == {"id": "play-model", "version": "1"}


@pytest.mark.parametrize(
    "timings",
    [None, [], "slow", 7, True],
    ids=["null", "list", "string", "int", "bool"],
)
def test_play_timings_must_be_an_object(timings: object) -> None:
    raw = {"type": "play", "seq": 1, "play": None, "timings": timings}
    assert decode_play_message(raw) == {"type": "play", "seq": 1, "play": None}


@pytest.mark.parametrize(
    "timings",
    [None, [], "slow", 7, True],
    ids=["null", "list", "string", "int", "bool"],
)
def test_state_timings_must_be_an_object(timings: object) -> None:
    raw = {"type": "state", "seq": 1, "state": {}, "timings": timings}
    assert decode_state_message(raw) == {"type": "state", "seq": 1, "state": {}}


def test_envelope_model_is_tolerant_and_optional() -> None:
    base = {"type": "play", "seq": 1, "play": None}
    assert decode_play_message({**base, "model": {"id": "p", "version": 7}}) == {
        **base,
        "model": {"id": "p"},
    }
    assert decode_play_message({**base, "model": "policy"}) == base


def test_play_null_is_a_valid_message() -> None:
    raw = {"type": "play", "seq": 5, "play": None}
    message = decode_server_message(raw)
    assert message == {"type": "play", "seq": 5, "play": None}
    assert message is not None
    assert message["type"] == "play"
    assert message["play"] is None
    assert decode_server_message(raw, strict=True) == message


def test_play_key_is_required() -> None:
    raw = {"type": "play", "seq": 5}
    assert decode_play_message(raw) is None
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == "play.play"


@pytest.mark.parametrize(
    "play",
    ["deploy", [], 7, True, {"type": "dance"}, {"type": 1}, {"type": None}, {}],
    ids=[
        "string",
        "list",
        "int",
        "bool",
        "unknown-kind",
        "kind-int",
        "kind-null",
        "no-kind",
    ],
)
def test_play_must_be_an_object_with_a_known_kind(play: object) -> None:
    raw = {"type": "play", "seq": 1, "play": play}
    assert parse_play(play) is None
    assert decode_play_message(raw) is None
    assert decode_server_message(raw) is None


@pytest.mark.parametrize(
    "seq",
    [None, True, False, 1.5, 1.0, "1", [], {}],
    ids=["null", "true", "false", "float", "integral-float", "string", "list", "object"],
)
@pytest.mark.parametrize("kind", ["play", "state"])
def test_non_integer_seq_drops_play_and_state(kind: str, seq: object) -> None:
    raw = {"type": kind, "seq": seq}
    raw["play" if kind == "play" else "state"] = None if kind == "play" else {}
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == f"{kind}.seq"


def test_error_seq_is_optional_and_only_kept_when_integer() -> None:
    base = {"type": "error", "error": {"code": "bad_image", "message": "nope"}}
    assert decode_error_message(base) == {
        "type": "error",
        "error": {"code": "bad_image", "message": "nope"},
    }
    for seq in (True, 1.5, "1", None, []):
        raw = {**base, "seq": seq}
        message = decode_error_message(raw)
        assert message == {"type": "error", "error": {"code": "bad_image", "message": "nope"}}
        assert "seq" not in message
    assert decode_error_message({**base, "seq": 42}) == {
        "type": "error",
        "error": {"code": "bad_image", "message": "nope"},
        "seq": 42,
    }


@pytest.mark.parametrize(
    "error",
    [None, "bad", [], 7, True],
    ids=["null", "string", "list", "int", "bool"],
)
def test_error_object_is_required(error: object) -> None:
    raw = {"type": "error", "seq": 1, "error": error}
    assert decode_error_message(raw) is None
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == "error.error"


def test_error_fields_are_tolerantly_dropped() -> None:
    message = decode_error_message(
        {"type": "error", "error": {"code": 7, "message": None, "extra": "x"}}
    )
    assert message == {"type": "error", "error": {}}


# ---- numbers and coordinates -------------------------------------------


def test_booleans_are_not_numbers() -> None:
    message = decode_server_message(
        {
            "type": "play",
            "seq": 1,
            "play": {"type": "deploy", "game_s": True, "xy_px": [True, 1.0], "slot": True},
        }
    )
    assert message == {"type": "play", "seq": 1, "play": {"type": "deploy"}}
    assert parse_capabilities({**CAPABILITIES, "max_hz": True}) == CAPABILITIES


def test_nan_and_infinity_are_rejected_through_the_real_json_path() -> None:
    raw = json.loads(
        '{"type": "play", "seq": 1, "play": '
        '{"type": "deploy", "game_s": NaN, "xy_px": [Infinity, -Infinity], "xy_norm": [NaN, 0.5]}}'
    )
    assert math.isnan(raw["play"]["game_s"])  # proves the real parser path is exercised
    message = decode_server_message(raw)
    assert message == {"type": "play", "seq": 1, "play": {"type": "deploy"}}

    hello_ack = decode_server_message(
        json.loads(
            '{"type": "hello_ack", "capabilities": '
            '{"vision": true, "play": true, "actions": [], "state_schema": "1.2", '
            '"max_hz": Infinity}}'
        )
    )
    assert hello_ack == {"type": "hello_ack", "capabilities": {**CAPABILITIES, "actions": []}}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([1, 2], (1.0, 2.0)),
        ((1, 2), (1.0, 2.0)),
        ([1.5, -2], (1.5, -2.0)),
        ([1], None),
        ([1, 2, 3], None),
        ([], None),
        (["1", "2"], None),
        ([True, 1], None),
        ([1, False], None),
        ([[1, 2], [3, 4]], None),
        ([float("nan"), 1], None),
        ([float("inf"), 1], None),
        ([10**400, 1], None),
        ("1,2", None),
        (None, None),
    ],
    ids=[
        "ints",
        "tuple",
        "floats",
        "short",
        "long",
        "empty",
        "strings",
        "bool-first",
        "bool-second",
        "nested",
        "nan",
        "infinity",
        "overflow",
        "string",
        "null",
    ],
)
def test_parse_coord_pair(value: object, expected: tuple[float, float] | None) -> None:
    assert parse_coord_pair({"xy_px": value}, "xy_px") == expected
    assert parse_coord_pair({"other": value}, "xy_px") is None


def test_coordinate_pair_returns_a_float_tuple() -> None:
    assert parse_coord_pair({"xy_norm": [1, 2]}, "xy_norm") == (1.0, 2.0)
    result = parse_coord_pair({"xy_norm": [1, 2]}, "xy_norm")
    assert result is not None
    assert type(result) is tuple
    assert type(result[0]) is float


OVERFLOW = 10**400


def test_overflowing_numbers_are_malformed_not_overflow_errors() -> None:
    payloads: list[dict[str, object]] = [
        {"type": "play", "seq": 1, "play": {"type": "deploy", "game_s": OVERFLOW}},
        {"type": "play", "seq": 2, "play": {"type": "deploy", "xy_px": [OVERFLOW, 0]}},
        {"type": "play", "seq": 3, "play": {"type": "deploy", "xy_px": [0, OVERFLOW]}},
        {"type": "play", "seq": 4, "play": {"type": "deploy", "xy_norm": [0, OVERFLOW]}},
        {"type": "hello_ack", "capabilities": {**CAPABILITIES, "max_hz": OVERFLOW}},
    ]
    paths = [
        "play.play.game_s",
        "play.play.xy_px[0]",
        "play.play.xy_px[1]",
        "play.play.xy_norm[1]",
        "hello_ack.capabilities.max_hz",
    ]
    for payload, path in zip(payloads, paths, strict=True):
        assert decode_server_message(payload) is None
        with pytest.raises(DecodeError) as caught:
            decode_server_message(payload, strict=True)
        assert caught.value.path == path
        assert caught.value.message == "number is too large to represent as a float"


def test_overflow_is_dropped_by_field_parsers_without_raising() -> None:
    play = {"type": "deploy", "game_s": OVERFLOW, "xy_px": [OVERFLOW, OVERFLOW]}
    assert parse_play(play) is None
    assert parse_capabilities({**CAPABILITIES, "max_hz": OVERFLOW}) is None
    assert parse_coord_pair({"xy_px": [OVERFLOW, 0]}, "xy_px") is None


# ---- playable ------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([True, False, True, False], (True, False, True, False)),
        ([False, False, False, False], (False, False, False, False)),
        ([True, True, True, True], (True, True, True, True)),
        ([False], None),
        ([True], None),
        ([True, False], None),
        ([True] * 10, None),
        ([], (False, False, False, False)),
        ([0], (True, False, False, False)),
        ([0, 1, 3], (True, True, False, True)),
        ([3, 2, 1, 0], (True, True, True, True)),
        ([4], None),
        ([-1], None),
        ([0, 4], None),
        ([1, 1], None),
        ([True, 1], None),
        ([True, "0"], None),
        ([0, "1"], None),
        ([0, 1.0], None),
        ([None], None),
        ("01", None),
        (None, None),
        ({"mask": [True]}, None),
    ],
    ids=[
        "bool-mask",
        "bool-mask-all-false",
        "bool-mask-all-true",
        "bool-mask-1",
        "bool-mask-short",
        "bool-mask-2",
        "bool-mask-10",
        "empty",
        "single-index",
        "indices",
        "indices-unsorted",
        "out-of-range",
        "negative",
        "partly-out-of-range",
        "duplicates",
        "mixed-bool-int",
        "mixed-bool-string",
        "mixed-int-string",
        "float",
        "null",
        "string",
        "null-value",
        "object",
    ],
)
def test_parse_playable(value: object, expected: tuple[bool, bool, bool, bool] | None) -> None:
    assert parse_playable({"playable": value}) == expected
    assert parse_playable({}) is None


def test_parse_playable_canonicalizes_index_lists() -> None:
    assert parse_playable({"playable": [0, 2, 3]}) == (True, False, True, True)
    assert parse_playable({"playable": []}) == (False, False, False, False)


def test_invalid_playable_is_omitted_not_fatal() -> None:
    message = decode_server_message(
        {"type": "play", "seq": 1, "play": {"type": "none"}, "playable": [9]}
    )
    assert message == {"type": "play", "seq": 1, "play": {"type": "none"}}
    assert decode_server_message(message, strict=True) == message


# ---- model identity ------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"id": "policy", "version": "2026-07"}, {"id": "policy", "version": "2026-07"}),
        (
            {"id": "policy", "name": "Policy", "version": "1", "extra": 2},
            {"id": "policy", "name": "Policy", "version": "1"},
        ),
        ({"id": "policy"}, {"id": "policy"}),
        ({"name": "only-name"}, {"name": "only-name"}),
        ({"id": 1, "version": 2, "name": None}, None),
        ({"id": "", "version": ""}, {"id": "", "version": ""}),
        ({}, None),
        ([], None),
        ("policy", None),
        (None, None),
    ],
    ids=[
        "both",
        "extra",
        "id-only",
        "name-only",
        "non-str",
        "empty-strings",
        "empty",
        "list",
        "string",
        "null",
    ],
)
def test_parse_model_info_is_tolerant(raw: object, expected: dict[str, str] | None) -> None:
    assert parse_model_info(raw) == expected


def test_play_model_tolerates_partial_identity() -> None:
    message = decode_play_message(
        {"type": "play", "seq": 1, "play": {"type": "deploy", "model": {"id": "p", "version": 7}}}
    )
    assert message is not None
    assert message["play"] == {"type": "deploy", "model": {"id": "p"}}
    no_model = decode_play_message(
        {"type": "play", "seq": 1, "play": {"type": "deploy", "model": {"version": 7}}}
    )
    assert no_model == {"type": "play", "seq": 1, "play": {"type": "deploy"}}


# ---- state envelope ------------------------------------------------------


def test_state_envelope_keeps_nested_state_opaque() -> None:
    state = {"schema_version": "1.2", "in_fight": True, "units": [{"bbox": [1, 2, 3, 4]}]}
    raw = {"v": "1.9", "type": "state", "seq": 42, "state": state, "timings": {"x": 1}}
    message = decode_state_message(raw)
    assert message == {"type": "state", "seq": 42, "state": state, "timings": {"x": 1}}
    assert message is not None
    assert message["state"] is state
    assert message["timings"] == {"x": 1}
    assert type(message["state"]) is dict
    assert decode_server_message(raw, strict=True) == message


@pytest.mark.parametrize(
    "state",
    [None, [], "state", 7, True],
    ids=["null", "list", "string", "int", "bool"],
)
def test_state_payload_must_be_an_object(state: object) -> None:
    raw = {"type": "state", "seq": 1, "state": state}
    assert decode_state_message(raw) is None
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == "state.state"


# ---- capabilities and hello_ack -----------------------------------------


def test_capabilities_required_keys_only() -> None:
    assert parse_capabilities(CAPABILITIES) == CAPABILITIES


def test_capabilities_preserve_valid_optionals() -> None:
    raw = {
        "vision": True,
        "play": False,
        "actions": ["deploy"],
        "state_schema": "1.3",
        "frame": {"formats": ["jpeg", "webp"], "max_bytes": 32768},
        "max_hz": 3,
        "models": [
            {"id": "policy", "version": "2026-07", "featurizer": "f1", "extra": True},
            {"id": "vision", "version": "1"},
        ],
        "retention": {"requires_consent": False},
        "unknown": {"dropped": True},
    }
    assert parse_capabilities(raw) == {
        "vision": True,
        "play": False,
        "actions": ["deploy"],
        "state_schema": "1.3",
        "frame": {"formats": ["jpeg", "webp"], "max_bytes": 32768},
        "max_hz": 3.0,
        "models": [
            {"id": "policy", "version": "2026-07", "featurizer": "f1"},
            {"id": "vision", "version": "1"},
        ],
        "retention": {"requires_consent": False},
    }


@pytest.mark.parametrize(
    "capabilities",
    [
        None,
        [],
        {},
        {"vision": True, "play": True, "actions": []},
        {"vision": 1, "play": True, "actions": [], "state_schema": "1.2"},
        {"vision": True, "play": True, "actions": "deploy", "state_schema": "1.2"},
        {"vision": True, "play": True, "actions": ["fly"], "state_schema": "1.2"},
        {"vision": True, "play": True, "actions": ["deploy", "deploy"], "state_schema": "1.2"},
        {"vision": True, "play": True, "actions": [True], "state_schema": "1.2"},
        {"vision": True, "play": True, "actions": [], "state_schema": 1.2},
    ],
    ids=[
        "null",
        "list",
        "missing-all",
        "missing-state-schema",
        "vision-int",
        "actions-string",
        "bad-action",
        "duplicate-action",
        "bool-action",
        "state-schema-int",
    ],
)
def test_capabilities_required_fields_are_strict(capabilities: object) -> None:
    assert parse_capabilities(capabilities) is None
    raw = {"type": "hello_ack", "capabilities": capabilities}
    assert decode_hello_ack(raw) is None
    assert decode_server_message(raw) is None


def test_capabilities_drop_invalid_optional_fields() -> None:
    assert parse_capabilities(
        {
            "vision": True,
            "play": True,
            "actions": [],
            "state_schema": "1.2",
            "frame": {"formats": ["jpeg", "gif"], "max_bytes": 0},
            "max_hz": 0,
            "models": [{"id": "policy"}],
            "retention": {},
        }
    ) == {"vision": True, "play": True, "actions": [], "state_schema": "1.2"}


def test_capabilities_keep_partially_valid_frame() -> None:
    assert parse_capabilities(
        {
            "vision": True,
            "play": True,
            "actions": [],
            "state_schema": "1.2",
            "frame": {"formats": ["jpeg", "gif"], "max_bytes": 1024},
            "models": [],
        }
    ) == {
        "vision": True,
        "play": True,
        "actions": [],
        "state_schema": "1.2",
        "frame": {"max_bytes": 1024},
        "models": [],
    }


def test_hello_ack_validates_capabilities() -> None:
    raw = {"v": "0.1", "type": "hello_ack", "capabilities": CAPABILITIES, "extra": True}
    assert decode_hello_ack(raw) == {"type": "hello_ack", "capabilities": CAPABILITIES}
    assert decode_server_message(raw, strict=True) == {
        "type": "hello_ack",
        "capabilities": CAPABILITIES,
    }


def test_hello_ack_requires_capabilities() -> None:
    raw = {"type": "hello_ack"}
    assert decode_hello_ack(raw) is None
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == "hello_ack.capabilities"


# ---- strict paths --------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "path"),
    [
        ({"type": "play", "seq": "1", "play": None}, "play.seq"),
        ({"type": "play", "seq": 1}, "play.play"),
        ({"type": "play", "seq": 1, "play": []}, "play.play"),
        ({"type": "play", "seq": 1, "play": {"type": "jump"}}, "play.play.type"),
        ({"type": "state", "seq": 1, "state": []}, "state.state"),
        ({"type": "state", "state": {}}, "state.seq"),
        ({"type": "error", "error": "bad"}, "error.error"),
        ({"type": "hello_ack"}, "hello_ack.capabilities"),
        (
            {"type": "hello_ack", "capabilities": {"vision": True, "play": True, "actions": []}},
            "hello_ack.capabilities.state_schema",
        ),
        (
            {
                "type": "hello_ack",
                "capabilities": {
                    "vision": True,
                    "play": True,
                    "actions": ["deploy", "jump"],
                    "state_schema": "1.2",
                },
            },
            "hello_ack.capabilities.actions[1]",
        ),
    ],
    ids=[
        "play-seq",
        "play-required",
        "play-not-object",
        "play-kind",
        "state-payload",
        "state-seq",
        "error-object",
        "capabilities-missing",
        "capabilities-required",
        "capabilities-action",
    ],
)
def test_strict_mode_raises_with_a_precise_path(raw: object, path: str) -> None:
    assert decode_server_message(raw) is None
    with pytest.raises(DecodeError) as caught:
        decode_server_message(raw, strict=True)
    assert caught.value.path == path
    assert caught.value.message


# ---- runtime types -------------------------------------------------------


def test_decoded_values_have_concrete_builtin_types() -> None:
    message = decode_server_message(FULL_PLAY)
    assert message is not None
    assert message["type"] == "play"
    assert type(message) is dict
    assert type(message["type"]) is str
    assert type(message["seq"]) is int
    play = message["play"]
    assert type(play) is dict
    assert play is not None
    assert type(play["type"]) is str
    assert type(play["slot"]) is int
    assert type(play["card"]) is str
    assert type(play["game_s"]) is float
    assert type(play["xy_px"]) is tuple
    assert type(play["xy_px"][0]) is float
    assert type(play["xy_norm"][1]) is float
    assert type(play["model"]) is dict
    assert all(type(value) is str for value in play["model"].values())
    assert type(message["playable"]) is tuple
    assert all(type(value) is bool for value in message["playable"])


def test_decoded_capabilities_have_concrete_builtin_types() -> None:
    capabilities = parse_capabilities(
        {
            "vision": True,
            "play": True,
            "actions": ["deploy"],
            "state_schema": "1.2",
            "max_hz": 3,
            "retention": {"requires_consent": False},
        }
    )
    assert capabilities is not None
    assert type(capabilities) is dict
    assert type(capabilities["vision"]) is bool
    assert type(capabilities["actions"]) is list
    assert all(type(action) is str for action in capabilities["actions"])
    assert type(capabilities["max_hz"]) is float
    assert type(capabilities["retention"]) is dict


# ---- fixture-driven adversarial wire ------------------------------------


def _fixture_cases() -> list[dict[str, object]]:
    cases: list[dict[str, object]] = json.loads(FIXTURES.read_text(encoding="utf-8"))
    return cases


@pytest.mark.parametrize("case", _fixture_cases(), ids=lambda case: str(case["name"]))
def test_adversarial_wire_fixtures(case: dict[str, object]) -> None:
    raw = json.loads(str(case["wire"]))
    message = decode_server_message(raw)
    expected = case["expect"]
    if expected == "drop":
        assert message is None
    else:
        assert message is not None
        assert message["type"] == expected

    strict_path = case.get("strict_path")
    if strict_path is None:
        assert decode_server_message(raw, strict=True) == message
    else:
        with pytest.raises(DecodeError) as caught:
            decode_server_message(raw, strict=True)
        assert caught.value.path == strict_path
