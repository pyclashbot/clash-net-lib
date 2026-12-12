"""Pin the deliberate gap between `clashnet.decode` and `clashnet.validate`.

The decoder must stay total for a game loop, so it does not enforce every JSON-Schema
invariant. These tests document and lock the divergence: anything the schema rejects but
the decoder accepts has to be listed here on purpose.
"""

from __future__ import annotations

import pytest

from clashnet.decode import decode_server_message
from clashnet.validate import errors

VALID_PLAY = {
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

VALID_HELLO_ACK = {
    "v": "0.1",
    "type": "hello_ack",
    "capabilities": {
        "vision": True,
        "play": True,
        "actions": ["deploy", "none", "ability"],
        "state_schema": "1.2",
    },
}

# Decoder accepts (structurally valid); the envelope schema rejects (policy/range/shape).
DIVERGENT: list[tuple[str, dict[str, object]]] = [
    (
        "no-v",
        {"type": "play", "seq": 1, "play": None},
    ),
    (
        "unknown-v",
        {"v": "9.9", "type": "play", "seq": 1, "play": None},
    ),
    (
        "playable-bool-mask",
        {
            "v": "0.1",
            "type": "play",
            "seq": 1,
            "play": None,
            "playable": [True, False, True, False],
        },
    ),
    (
        "slot-out-of-range",
        {
            "v": "0.1",
            "type": "play",
            "seq": 1,
            "play": {
                "type": "deploy",
                "slot": 99,
                "xy_norm": [0.5, 0.5],
                "game_s": 1.0,
                "source": "test",
            },
        },
    ),
    (
        "xy-norm-out-of-range",
        {
            "v": "0.1",
            "type": "play",
            "seq": 1,
            "play": {
                "type": "deploy",
                "slot": 0,
                "xy_norm": [1.5, 0.5],
                "game_s": 1.0,
                "source": "test",
            },
        },
    ),
    (
        "deploy-missing-required",
        {"v": "0.1", "type": "play", "seq": 1, "play": {"type": "deploy", "slot": 1}},
    ),
    (
        "error-without-message",
        {"v": "0.1", "type": "error", "error": {"code": "bad_image"}},
    ),
    (
        "negative-seq",
        {"v": "0.1", "type": "play", "seq": -1, "play": None},
    ),
]

AGREEMENT: list[tuple[str, dict[str, object]]] = [
    ("contract-play", VALID_PLAY),
    ("hello-ack", VALID_HELLO_ACK),
]


@pytest.mark.parametrize(("name", "payload"), DIVERGENT, ids=[name for name, _ in DIVERGENT])
def test_decoder_accepts_what_the_schema_rejects(name: str, payload: dict[str, object]) -> None:
    assert decode_server_message(payload) is not None
    assert errors(payload, "envelope"), f"{name} unexpectedly validates"


@pytest.mark.parametrize(("name", "payload"), AGREEMENT, ids=[name for name, _ in AGREEMENT])
def test_decoder_and_schema_agree_on_well_formed_messages(
    name: str, payload: dict[str, object]
) -> None:
    message = decode_server_message(payload)
    assert message is not None
    assert errors(payload, "envelope") == [], f"{name} should be schema-valid"
