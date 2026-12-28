"""FED WATCHER adapter. Source: GET /api/forecast/horizons (public).

The Fed forecast is the cumulative bps change in the US policy-rate path from the
current DFF, quantized to 25bps. `signal` is the hawkish/neutral/dovish label.
Timestamps are serialized NAIVE and are documented to be UTC (see REPOSITORY_AUDIT §3),
so we attach UTC explicitly.

Two payload shapes are supported (the watcher switched on 2026-10-29):
  * legacy — an object keyed by fixed horizon: {"6m": {...}, "12m": {...}, ...}
  * current — {"as_of", "current_rate_pct", "primary", "items": [...]}, one row per
    FOMC meeting (`horizon` = decision date, plus "today"/"5y"/"10y"/"30y", each
    with `months_ahead`). For each of the four fixed horizons the regime engine
    weights (6M/12M/3Y/10Y) we take the meeting nearest that many months ahead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from autopilot.adapters.base import WatcherAdapter, make_signal_id, quality
from autopilot.domain.enums import (
    ComparisonOperator,
    Horizon,
    MoveUnit,
    SignalDirection,
    Watcher,
)
from autopilot.domain.signals.schemas import InvalidationCondition, NormalizedSignal
from autopilot.domain.time import parse_iso_utc

_HORIZON = {"6m": Horizon.M6, "12m": Horizon.M12, "3y": Horizon.Y3, "10y": Horizon.Y10}
# Target months ahead for the fixed horizons the regime engine weights
# (_FED_HORIZON_WEIGHT in domain/regime/engine.py).
_HORIZON_MONTHS = {Horizon.M6: 6.0, Horizon.M12: 12.0, Horizon.Y3: 36.0, Horizon.Y10: 120.0}
_DIRECTION = {
    "hawkish": SignalDirection.UP,
    "dovish": SignalDirection.DOWN,
    "neutral": SignalDirection.NEUTRAL,
}
_TARGET = "US_POLICY_RATE_PATH"


class FedWatcherAdapter(WatcherAdapter):
    watcher = Watcher.FED_WATCHER

    @property
    def latest_path(self) -> str:
        return "/api/forecast/horizons"

    @property
    def health_path(self) -> str:
        return "/health"

    @classmethod
    def parse(
        cls,
        body: Any,
        fetched_at: datetime,
        ttl_seconds: int,
        *,
        source_at: datetime | None = None,
    ) -> list[NormalizedSignal]:
        if not isinstance(body, dict):
            raise ValueError("expected a forecast object")
        rows = cls._select_horizons(body)
        signals: list[NormalizedSignal] = []
        for h, row in rows.items():
            signal_label = row["signal"]
            direction = _DIRECTION.get(signal_label, SignalDirection.NEUTRAL)
            published_at = row.get("published_at")
            if published_at:
                data_at = parse_iso_utc(published_at, naive_is_utc=True)
                source_health = 1.0
            else:
                data_at = fetched_at
                source_health = 0.6  # no publish time -> freshness unverifiable
            invalidations = cls._bands(row)
            signals.append(
                NormalizedSignal(
                    signal_id=make_signal_id(cls.watcher, _TARGET, h.value, data_at),
                    watcher=cls.watcher,
                    generated_at=fetched_at,
                    source_data_at=data_at,
                    model_version="fed-v0",
                    target=_TARGET,
                    regime=signal_label,
                    horizon=h,
                    direction=direction,
                    confidence=_clamp01(row.get("confidence", 0.0)),
                    expected_move=str(row["published_delta_bps"]),
                    expected_move_unit=MoveUnit.BPS,
                    drivers=((row["trigger_event"],) if row.get("trigger_event") else ()),
                    invalidation_conditions=invalidations,
                    ttl_seconds=ttl_seconds,
                    data_quality=quality(
                        data_at, fetched_at, ttl_seconds, source_health=source_health
                    ),
                )
            )
        if not signals:
            raise ValueError("no recognizable horizons in body")
        return signals

    @classmethod
    def _select_horizons(cls, body: dict[str, Any]) -> dict[Horizon, dict[str, Any]]:
        """Pick the row for each fixed horizon from either payload shape."""
        # Legacy: {"6m": {...}, "12m": {...}, "3y": {...}, "10y": {...}}
        legacy = {h: body[key] for key, h in _HORIZON.items() if isinstance(body.get(key), dict)}
        if legacy:
            return legacy
        # Current: {"items": [{horizon: "2027-06-09", kind: "fomc", months_ahead: 5.4, ...}]}
        items = body.get("items")
        if not isinstance(items, list):
            return {}
        meetings = [
            it
            for it in items
            if isinstance(it, dict)
            and not it.get("synthetic")
            and it.get("kind") != "today"
            and isinstance(it.get("months_ahead"), (int, float))
            and isinstance(it.get("signal"), str)
        ]
        if not meetings:
            return {}
        return {
            h: min(meetings, key=lambda it: abs(float(it["months_ahead"]) - months))
            for h, months in _HORIZON_MONTHS.items()
        }

    @staticmethod
    def _bands(row: dict[str, Any]) -> tuple[InvalidationCondition, ...]:
        low, high = row.get("band_low_bps"), row.get("band_high_bps")
        conds: list[InvalidationCondition] = []
        if low is not None:
            conds.append(
                InvalidationCondition(
                    metric="US_POLICY_RATE_DELTA_BPS",
                    operator=ComparisonOperator.LT,
                    value=str(low),
                )
            )
        if high is not None:
            conds.append(
                InvalidationCondition(
                    metric="US_POLICY_RATE_DELTA_BPS",
                    operator=ComparisonOperator.GT,
                    value=str(high),
                )
            )
        return tuple(conds)


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))
