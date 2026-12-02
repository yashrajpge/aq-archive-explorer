"""Month fetches are cached briefly so UI toggles do not re-read the archive."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web


@pytest.fixture
def client(monkeypatch):
    web._MONTH_CACHE.clear()
    return web.app.test_client(), monkeypatch


def counting_stub(monkeypatch, rows=None):
    calls = []
    def fake(lid, y, m, workers=None):
        calls.append((lid, y, m))
        return list(rows or []), 0
    monkeypatch.setattr(web.s3archive, "fetch_month_counted", fake)
    return calls


def test_repeat_request_serves_from_cache(client):
    app_client, monkeypatch = client
    calls = counting_stub(monkeypatch)
    url = "/api/station/7/month/2024/3?parameter=pm25&standard=us_24h"
    first = app_client.get(url)
    second = app_client.get(url)
    assert first.status_code == second.status_code == 200
    assert first.json == second.json
    assert calls == [(7, 2024, 3)]


def test_parameter_and_standard_toggles_hit_the_same_entry(client):
    app_client, monkeypatch = client
    calls = counting_stub(monkeypatch)
    app_client.get("/api/station/7/month/2024/3?parameter=pm25&standard=us_24h")
    app_client.get("/api/station/7/month/2024/3?parameter=pm10&standard=us_24h_pm10")
    app_client.get("/api/station/7/month/2024/3?parameter=no2")
    assert calls == [(7, 2024, 3)]


def test_distinct_months_are_cached_separately(client):
    app_client, monkeypatch = client
    calls = counting_stub(monkeypatch)
    app_client.get("/api/station/7/month/2024/3?parameter=pm25")
    app_client.get("/api/station/8/month/2024/3?parameter=pm25")
    app_client.get("/api/station/7/month/2024/4?parameter=pm25")
    assert calls == [(7, 2024, 3), (8, 2024, 3), (7, 2024, 4)]


def test_expired_entry_is_refetched(client, monkeypatch):
    app_client, _ = client
    calls = counting_stub(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(web.time, "monotonic", lambda: now[0])
    url = "/api/station/7/month/2024/3?parameter=pm25"
    app_client.get(url)
    now[0] += web.MONTH_CACHE_TTL - 1
    app_client.get(url)
    assert len(calls) == 1          # still fresh
    now[0] += 2
    app_client.get(url)
    assert len(calls) == 2          # expired: re-read the archive


def test_failures_are_never_cached(client, monkeypatch):
    app_client, _ = client
    calls = []
    def broken(lid, y, m, workers=None):
        calls.append(1)
        raise OSError("archive down")
    monkeypatch.setattr(web.s3archive, "fetch_month_counted", broken)
    url = "/api/station/7/month/2024/3?parameter=pm25"
    assert app_client.get(url).status_code == 502
    assert app_client.get(url).status_code == 502   # retried, not a cached failure
    assert len(calls) == 2


def test_cache_is_bounded_and_evicts_oldest(client, monkeypatch):
    app_client, _ = client
    monkeypatch.setattr(web, "MONTH_CACHE_MAX", 3)
    now = [1000.0]
    monkeypatch.setattr(web.time, "monotonic", lambda: now[0])
    counting_stub(monkeypatch)
    for i, month in enumerate((1, 2, 3)):
        now[0] += 1
        app_client.get(f"/api/station/7/month/2024/{month}?parameter=pm25")
    assert len(web._MONTH_CACHE) == 3
    now[0] += 1
    app_client.get("/api/station/7/month/2024/4?parameter=pm25")   # evicts month 1
    assert len(web._MONTH_CACHE) == 3
    assert (7, 2024, 1) not in web._MONTH_CACHE
    assert (7, 2024, 4) in web._MONTH_CACHE
