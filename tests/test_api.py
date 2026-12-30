"""REST API (api.py) – requests go through FastAPI's TestClient, in memory, without a network."""

from __future__ import annotations

import threading
import time
from typing import get_args

import pytest
from fastapi.testclient import TestClient

import api
import database
from services import scanner


@pytest.fixture
def client(db) -> TestClient:
    # No `with TestClient(...)`: that would run the app's lifespan, which opens the real data/otodom.db.
    return TestClient(api.app, base_url="http://127.0.0.1:8000")


def _scored(make_listing, listing_id: int, score: int, **overrides) -> None:
    database.add_listing(make_listing(listing_id, **overrides))
    database.save_evaluation(listing_id, score=score, analysis={"summary": "ok"}, model="claude-haiku-5-5")


def test_root_redirects_to_docs(client):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/docs"


# --- Requests from other websites ---------------------------------------------------


def test_foreign_host_is_rejected(client):
    """DNS rebinding: another site's domain that resolves to 127.0.0.1."""
    assert client.get("/listings", headers={"Host": "evil.example:8000"}).status_code == 400


@pytest.mark.parametrize("origin", ["https://evil.example", "http://127.0.0.1:9999", "null"])
def test_foreign_origin_cannot_start_a_scan(client, fake_scan, origin):
    fake_scan.finish.set()

    assert client.post("/scans", headers={"Origin": origin}).status_code == 403
    assert not fake_scan.started.is_set()


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000"])
def test_own_docs_page_can_start_a_scan(client, fake_scan, host):
    fake_scan.finish.set()

    assert client.post("/scans", headers={"Host": host, "Origin": f"http://{host}"}).status_code == 202
    _wait_until_idle()


# --- GET /listings ----------------------------------------------------------------


def test_list_listings_returns_saved_listings(client, make_listing):
    database.add_listing(make_listing(1))
    database.add_listing(make_listing(2))

    response = client.get("/listings")

    assert response.status_code == 200
    assert {item["id"] for item in response.json()} == {1, 2}


def test_list_listings_sorted_by_score_with_analysis(client, make_listing):
    _scored(make_listing, 1, 50)
    _scored(make_listing, 2, 90)

    body = client.get("/listings").json()

    assert [item["id"] for item in body] == [2, 1]
    assert body[0]["score"] == 90 and body[0]["analysis"] == {"summary": "ok"}


def test_list_listings_filters_min_score_and_rejected(client, make_listing):
    _scored(make_listing, 1, 50)
    _scored(make_listing, 2, 90)
    database.set_flag(1, "rejected", True)

    assert [item["id"] for item in client.get("/listings", params={"min_score": 80}).json()] == [2]
    assert [item["id"] for item in client.get("/listings", params={"rejected": "false"}).json()] == [2]
    assert [item["id"] for item in client.get("/listings", params={"rejected": "true"}).json()] == [1]
    assert {item["id"] for item in client.get("/listings").json()} == {1, 2}  # omitted = all


def test_sort_values_match_database_sort_options():
    assert set(get_args(api.SortOption)) == set(database.SORT_OPTIONS)


@pytest.mark.parametrize("params", [{"sort": "foo"}, {"min_score": 101}, {"min_score": "dużo"}])
def test_invalid_query_params_return_422(client, params):
    assert client.get("/listings", params=params).status_code == 422


# --- POST /scans, GET /scans/status -------------------------------------------------


class FakeScan:
    """Replaces scanner.run_scan_once: signals when it starts and waits until the test lets it finish."""

    def __init__(self, *, fail: bool = False) -> None:
        self.started = threading.Event()
        self.finish = threading.Event()
        self.fail = fail

    def __call__(self) -> scanner.ScanStats:
        self.started.set()
        assert self.finish.wait(timeout=5), "test never let the fake scan finish"
        if self.fail:
            raise RuntimeError("boom")
        return scanner.ScanStats()


def _wait_until_idle() -> None:
    deadline = time.monotonic() + 5
    while scanner.is_scan_locked():
        assert time.monotonic() < deadline, "scan lock was never released"
        time.sleep(0.01)


@pytest.fixture
def fake_scan(monkeypatch) -> FakeScan:
    fake = FakeScan()
    monkeypatch.setattr(scanner, "run_scan_once", fake)
    return fake


def test_start_scan_returns_202_and_runs_scan(client, fake_scan):
    response = client.post("/scans")

    assert response.status_code == 202
    assert response.json() == {"status": "started"}
    assert fake_scan.started.wait(timeout=5)
    fake_scan.finish.set()
    _wait_until_idle()


def test_second_start_while_running_returns_409(client, fake_scan):
    assert client.post("/scans").status_code == 202
    assert fake_scan.started.wait(timeout=5)

    second = client.post("/scans")

    assert second.status_code == 409
    assert second.json() == {"detail": "Skanowanie już trwa"}
    assert client.get("/scans/status").json() == {"running": True}
    fake_scan.finish.set()
    _wait_until_idle()
    assert client.get("/scans/status").json() == {"running": False}


def test_failed_scan_releases_lock(client, fake_scan):
    fake_scan.fail = True
    assert client.post("/scans").status_code == 202
    assert fake_scan.started.wait(timeout=5)

    fake_scan.finish.set()

    _wait_until_idle()
    assert client.get("/scans/status").json() == {"running": False}


def test_start_scan_returns_409_when_other_process_holds_lock(client, fake_scan):
    lock = scanner.try_acquire_scan_lock()  # e.g. the Streamlit scheduler is scanning
    assert lock is not None
    try:
        assert client.post("/scans").status_code == 409
        assert client.get("/scans/status").json() == {"running": True}
    finally:
        lock.release()
    assert not fake_scan.started.is_set()
