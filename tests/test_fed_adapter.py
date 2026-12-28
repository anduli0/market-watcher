"""Contract tests for the FED WATCHER adapter against real captured payloads."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from autopilot.adapters.fed import FedWatcherAdapter
from autopilot.domain.enums import Horizon, MoveUnit, SignalDirection

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED_AT = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)
TTL = 64800


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_parses_per_meeting_items_payload():
    sigs = FedWatcherAdapter.parse(_load("fed_horizons.json"), FETCHED_AT, TTL)
    by_h = {s.horizon: s for s in sigs}
    assert set(by_h) == {Horizon.M6, Horizon.M12, Horizon.Y3, Horizon.Y10}

    # 6M -> meeting nearest 6 months ahead (Jun 2027 FOMC, +5.4 mo): hawkish +50bps
    m6 = by_h[Horizon.M6]
    assert m6.direction is SignalDirection.UP
    assert m6.regime == "hawkish"
    assert m6.confidence == pytest.approx(0.971)
    assert m6.expected_move == Decimal("50.0")
    assert m6.expected_move_unit is MoveUnit.BPS
    assert m6.drivers == ("FOMC 결정 반영",)

    # 12M -> the meeting nearest 12 months ahead (Dec 2027 FOMC, +11.3 mo, primary)
    assert by_h[Horizon.M12].direction is SignalDirection.UP
    assert by_h[Horizon.M12].confidence == pytest.approx(0.957)

    # source time = the selected item's published_at (naive UTC in the payload)
    assert m6.source_data_at == datetime(2026, 12, 27, 23, 40, 8, 616412, tzinfo=UTC)
    assert m6.data_quality.source_health_score == 1.0
    age = (FETCHED_AT - m6.source_data_at).total_seconds()
    assert m6.data_quality.freshness_score == pytest.approx(1 - age / TTL)

    # conformal band becomes invalidation conditions
    bands = [(c.operator.value, c.value) for c in m6.invalidation_conditions]
    assert bands == [("LT", Decimal("24.0")), ("GT", Decimal("76.0"))]

    # the synthetic "today" anchor (confidence 0.99) is not emitted as a signal
    assert all(s.confidence < 0.99 for s in sigs)
    # every signal gets a distinct id
    assert len({s.signal_id for s in sigs}) == 4


def test_legacy_horizon_keyed_payload_still_parses():
    published = "2026-12-27T23:40:08.500000"
    body = {
        "6m": {
            "signal": "dovish",
            "confidence": 0.6,
            "published_delta_bps": -25,
            "published_at": published,
            "band_low_bps": -50,
            "band_high_bps": 0,
            "trigger_event": "FOMC",
        },
        "12m": {
            "signal": "neutral",
            "confidence": 0.4,
            "published_delta_bps": 0,
            "published_at": published,
        },
        "3y": {
            "signal": "hawkish",
            "confidence": 0.55,
            "published_delta_bps": 25,
            "published_at": published,
        },
        "10y": {
            "signal": "neutral",
            "confidence": 0.3,
            "published_delta_bps": 0,
            "published_at": None,
        },
    }
    sigs = FedWatcherAdapter.parse(body, FETCHED_AT, TTL)
    by_h = {s.horizon: s for s in sigs}
    assert set(by_h) == {Horizon.M6, Horizon.M12, Horizon.Y3, Horizon.Y10}
    assert by_h[Horizon.M6].direction is SignalDirection.DOWN
    assert by_h[Horizon.Y3].direction is SignalDirection.UP
    assert by_h[Horizon.M6].drivers == ("FOMC",)
    assert by_h[Horizon.M6].source_data_at == datetime(2026, 12, 27, 23, 40, 8, 500000, tzinfo=UTC)
    # no published_at -> freshness unverifiable
    assert by_h[Horizon.Y10].source_data_at == FETCHED_AT
    assert by_h[Horizon.Y10].data_quality.source_health_score == 0.6


def test_missing_horizon_is_tolerated_in_legacy_payload():
    body = {
        "6m": {
            "signal": "hawkish",
            "confidence": 0.5,
            "published_delta_bps": 25,
            "published_at": "2026-12-27T23:40:08",
        }
    }
    sigs = FedWatcherAdapter.parse(body, FETCHED_AT, TTL)
    assert [s.horizon for s in sigs] == [Horizon.M6]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"items": []},
        {"items": [{"kind": "today", "months_ahead": 0, "signal": "neutral", "synthetic": True}]},
        {"items": "nope"},
        [],
        "nope",
    ],
)
def test_unrecognizable_payload_raises(body):
    with pytest.raises(ValueError):
        FedWatcherAdapter.parse(body, FETCHED_AT, TTL)
