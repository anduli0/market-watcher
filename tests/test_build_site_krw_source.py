"""KRW source resolution in scripts/build_site.py: GitHub Pages snapshot support."""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


def _build_site():
    spec = importlib.util.spec_from_file_location("build_site", ROOT / "scripts" / "build_site.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_krw_pages_url_maps_live_api_paths_to_flat_snapshot_files():
    bs = _build_site()
    base = "https://anduli0.github.io/krw-watcher"
    assert bs._krw_pages_url(base, "/api/forecast") == base + "/data/api_forecast.json"
    assert bs._krw_pages_url(base + "/data", "/health") == base + "/data/health.json"
    assert bs._krw_pages_url(base + "/data/", "/api/briefing/latest") == (
        base + "/data/api_briefing_latest.json"
    )
    assert bs._krw_pages_url(base, "/api/hierarchy") == base + "/data/api_hierarchy.json"
    assert bs._krw_pages_url(base, "/api/unknown") is None


def test_every_consumed_krw_path_has_a_pages_file():
    bs = _build_site()
    for path in bs.KRW_PATHS:
        assert bs._krw_pages_url(bs.KRW_PAGES_BASE_DEFAULT, path) is not None


class _FakeResponse:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_resolve_krw_base_falls_back_to_pages_snapshot(monkeypatch, tmp_path):
    bs = _build_site()
    forecast = json.loads((FIXTURES / "krw_forecast.json").read_text(encoding="utf-8"))
    health = json.loads((FIXTURES / "krw_health.json").read_text(encoding="utf-8"))
    pages = {
        bs.KRW_PAGES_BASE_DEFAULT + "/data/api_forecast.json": forecast,
        bs.KRW_PAGES_BASE_DEFAULT + "/data/health.json": health,
    }

    def fake_urlopen(url, timeout=45):
        if url in pages:
            return _FakeResponse(pages[url])
        # dead PC/Tailscale URL and any snapshot file not provided -> unreachable
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setenv("KRW_WATCHER_BASE_URL", "https://krw-watcher.tail3e31a9.ts.net")
    monkeypatch.delenv("KRW_WATCHER_PAGES_BASE_URL", raising=False)

    base = bs._resolve_krw_base(tmp_path)
    assert base == f"http://127.0.0.1:{bs._KRW_MIRROR_PORT}"

    # the fresh snapshot was cached for the next build
    cache = json.loads((tmp_path / "krw_mirror.json").read_text(encoding="utf-8"))
    assert set(cache) == {"/api/forecast", "/health"}
    assert cache["/health"]["data_last_collected"] == health["data_last_collected"]

    # and the localhost translator speaks the live API paths the adapters call
    assert httpx.get(base + "/api/forecast", timeout=5).json()["horizons"].keys() == (
        forecast["horizons"].keys()
    )
    assert httpx.get(base + "/health", timeout=5).json() == health
