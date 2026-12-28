"""KRW WATCHER adapter. Source: GET /api/forecast (+ GET /health for the data timestamp).

USD/KRW per-horizon forecast. `published_delta_krw` is the won move (>0 => USD/KRW up
=> KRW weak).

Freshness: /api/forecast exposes NO timestamp of its own (only `target_date`, a date).
The watcher's real data time is /health.data_last_collected (naive UTC, refreshed by
every data sweep), which `_resolve_source_data_at` fetches alongside the payload and
uses as `source_data_at`. An old payload (e.g. a replayed mirror cache) therefore
reports its true age and is rejected once past `max_age_seconds` instead of being
anchored to fetch time. Without any timestamp we fall back to the newest `target_date`
(its KST midnight — never fresher than the real data) and, failing that, to fetch time
with `source_health_score` down-weighted (0.6) so freshness reads as unverified.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from autopilot.adapters.base import RawResponse, WatcherAdapter, make_signal_id, quality
from autopilot.domain.enums import Horizon, MoveUnit, SignalDirection, Watcher
from autopilot.domain.signals.schemas import NormalizedSignal
from autopilot.domain.time import KST, parse_iso_utc

_HORIZON = {"1w": Horizon.W1, "1m": Horizon.M1, "3m": Horizon.M3, "12m": Horizon.M12}
_DIRECTION = {
    "krw_weak": SignalDirection.UP,  # USD/KRW rises
    "krw_strong": SignalDirection.DOWN,
    "neutral": SignalDirection.NEUTRAL,
}
_TARGET = "USD_KRW"
_SOURCE_HEALTH_UNVERIFIED = 0.6  # no usable timestamp -> freshness unverifiable


class KrwWatcherAdapter(WatcherAdapter):
    watcher = Watcher.KRW_WATCHER

    @property
    def latest_path(self) -> str:
        return "/api/forecast"

    @property
    def health_path(self) -> str:
        return "/health"

    async def _resolve_source_data_at(self, raw: RawResponse) -> datetime | None:
        """The forecast endpoint has no timestamp of its own — /health carries the
        watcher's `data_last_collected` (UTC). Best-effort: when /health is unavailable
        the payload's date-only `target_date` remains as the fallback anchor."""
        health = await self._get(self.health_path)
        if not health.ok or not isinstance(health.body, dict):
            return None
        return _parse_ts(health.body.get("data_last_collected"))

    @classmethod
    def parse(
        cls,
        body: Any,
        fetched_at: datetime,
        ttl_seconds: int,
        *,
        source_at: datetime | None = None,
    ) -> list[NormalizedSignal]:
        if not isinstance(body, dict) or "horizons" not in body:
            raise ValueError("expected an object with a 'horizons' map")
        horizons = body["horizons"]
        if not isinstance(horizons, dict):
            raise ValueError("'horizons' must be an object")
        completeness = len(horizons) / len(_HORIZON) if _HORIZON else 0.0
        data_at = (
            source_at
            or _parse_ts(body.get("as_of"))
            or _parse_ts(body.get("data_last_collected"))
            or _target_date_at(horizons)
        )
        if data_at is not None:
            source_health = 1.0
        else:
            data_at, source_health = fetched_at, _SOURCE_HEALTH_UNVERIFIED
        signals: list[NormalizedSignal] = []
        for key, h in _HORIZON.items():
            row = horizons.get(key)
            if row is None:
                continue
            label = row["signal"]
            signals.append(
                NormalizedSignal(
                    signal_id=make_signal_id(cls.watcher, _TARGET, h.value, data_at),
                    watcher=cls.watcher,
                    generated_at=fetched_at,
                    source_data_at=data_at,
                    model_version="krw-v0",
                    target=_TARGET,
                    regime=label,
                    horizon=h,
                    direction=_DIRECTION.get(label, SignalDirection.NEUTRAL),
                    confidence=_clamp01(row.get("confidence", 0.0)),
                    expected_move=str(row["published_delta_krw"]),
                    expected_move_unit=MoveUnit.KRW,
                    ttl_seconds=ttl_seconds,
                    data_quality=quality(
                        data_at,
                        fetched_at,
                        ttl_seconds,
                        completeness=min(1.0, completeness),
                        source_health=source_health,
                    ),
                )
            )
        if not signals:
            raise ValueError("no recognizable horizons in body")
        return signals


def _parse_ts(value: Any) -> datetime | None:
    """Parse a KRW watcher timestamp (it serializes naive UTC via datetime.utcnow)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso_utc(value.strip(), naive_is_utc=True)
    except ValueError:
        return None


def _target_date_at(horizons: dict[str, Any]) -> datetime | None:
    """Date-only last resort: the newest `target_date` is a KST calendar date. Anchor it
    to KST midnight — the OLDEST instant that date can denote — so age is never understated."""
    dates: list[date] = []
    for row in horizons.values():
        if isinstance(row, dict) and isinstance(row.get("target_date"), str):
            try:
                dates.append(date.fromisoformat(row["target_date"]))
            except ValueError:
                continue
    if not dates:
        return None
    return datetime.combine(max(dates), time.min, tzinfo=KST).astimezone(UTC)


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))
