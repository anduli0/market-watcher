"""Contract tests for the KRW WATCHER adapter: data-time anchoring and honest staleness."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from autopilot.adapters import base as base_mod
from autopilot.adapters.krw import KrwWatcherAdapter
from autopilot.domain.enums import Horizon, SignalDirection

FIXTURES = Path(__file__).parent / "fixtures"
TTL = 36000
MAX_AGE = 86400
# /health.data_last_collected of the captured snapshot (naive UTC in the payload)
DATA_LAST_COLLECTED = datetime(2026, 12, 28, 2, 21, 28, 368219, tzinfo=UTC)
FETCHED_AT = datetime(2026, 12, 28, 4, 30, tzinfo=UTC)


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_source_time_comes_from_resolved_health_timestamp():
    sigs = KrwWatcherAdapter.parse(
        _load("krw_forecast.json"), FETCHED_AT, TTL, source_at=DATA_LAST_COLLECTED
    )
    assert [s.horizon for s in sigs] == [Horizon.W1, Horizon.M1, Horizon.M3, Horizon.M12]
    for s in sigs:
        assert s.source_data_at == DATA_LAST_COLLECTED
        assert not s.is_stale(FETCHED_AT)
        assert s.data_quality.source_health_score == 1.0
        assert s.data_quality.overall > 0.0
        assert s.data_age_seconds(FETCHED_AT) == pytest.approx(7711.6, abs=60)
    by_h = {s.horizon: s for s in sigs}
    assert by_h[Horizon.M3].direction is SignalDirection.DOWN  # krw_strong
    assert by_h[Horizon.W1].direction is SignalDirection.NEUTRAL


def test_old_source_time_is_stale_not_fresh():
    # The 2026-12-09 mirror cache replayed on 2026-12-28 must read as old.
    old = datetime(2026, 12, 9, 13, 4, 22, 274045, tzinfo=UTC)
    sigs = KrwWatcherAdapter.parse(
        _load("krw_forecast.json"), FETCHED_AT, TTL, source_at=old
    )
    for s in sigs:
        assert s.source_data_at == old
        assert s.is_stale(FETCHED_AT)
        assert s.data_quality.freshness_score == 0.0


def test_target_date_is_the_fallback_anchor_when_health_is_missing():
    sigs = KrwWatcherAdapter.parse(_load("krw_forecast.json"), FETCHED_AT, TTL)
    # newest target_date = 2026-12-28 (KST date) -> KST midnight = 2026-12-27T15:00Z
    expected = datetime(2026, 12, 27, 15, 0, tzinfo=UTC)
    assert all(s.source_data_at == expected for s in sigs)


def test_unverifiable_freshness_falls_back_to_fetch_time():
    body = {"horizons": {"1w": {"signal": "neutral", "confidence": 0.5, "published_delta_krw": 1.0}}}
    sigs = KrwWatcherAdapter.parse(body, FETCHED_AT, TTL)
    assert sigs[0].source_data_at == FETCHED_AT
    assert sigs[0].data_quality.source_health_score == 0.6


def test_parse_rejects_malformed_body():
    with pytest.raises(ValueError):
        KrwWatcherAdapter.parse({"nope": 1}, FETCHED_AT, TTL)
    with pytest.raises(ValueError):
        KrwWatcherAdapter.parse({"horizons": {}}, FETCHED_AT, TTL)
    with pytest.raises(ValueError):
        KrwWatcherAdapter.parse({"horizons": []}, FETCHED_AT, TTL)


def _adapter(monkeypatch, forecast, health, now):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=health)
        if request.url.path == "/api/forecast":
            return httpx.Response(200, json=forecast)
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(base_mod, "now_utc", lambda: now)
    return KrwWatcherAdapter(
        "http://krw.test",
        ttl_seconds=TTL,
        max_age_seconds=MAX_AGE,
        client=client,
        retries=0,
    )


def test_fetch_latest_anchors_to_health_and_keeps_fresh_payload(monkeypatch):
    adapter = _adapter(monkeypatch, _load("krw_forecast.json"), _load("krw_health.json"), FETCHED_AT)
    res = asyncio.run(adapter.fetch_latest())
    assert res.ok
    assert len(res.signals) == 4
    assert all(s.source_data_at == DATA_LAST_COLLECTED for s in res.signals)
    assert res.dropped_stale == 0


def test_fetch_latest_drops_replayed_mirror_cache(monkeypatch):
    # A stale /health timestamp makes the replayed payload visibly old -> rejected.
    health = {"status": "ok", "data_last_collected": "2026-12-09T13:04:22.274045"}
    adapter = _adapter(monkeypatch, _load("krw_forecast.json"), health, FETCHED_AT)
    res = asyncio.run(adapter.fetch_latest())
    assert not res.ok
    assert res.signals == []
    assert res.dropped_stale == 4
    assert res.errors == ["all signals older than max_age_seconds"]


def test_watcher_config_krw_ttl_covers_observed_cron_cadence():
    """config/watchers.yml must cover krw-watcher's real sweep gaps (median 3.9h, max 8.4h)."""
    import yaml

    root = Path(__file__).resolve().parents[1]
    cfg = yaml.safe_load((root / "config" / "watchers.yml").read_text(encoding="utf-8"))["krw_watcher"]
    assert cfg["ttl_seconds"] >= 8.4 * 3600  # longest observed gap over the last week
    assert cfg["max_age_seconds"] > cfg["ttl_seconds"]
    assert (cfg["ttl_seconds"], cfg["max_age_seconds"]) == (TTL, MAX_AGE)
