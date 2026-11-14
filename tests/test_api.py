"""REST API (api.py) – requests go through FastAPI's TestClient, in memory, without a network."""

from __future__ import annotations

from typing import get_args

import pytest
from fastapi.testclient import TestClient

import api
import database


@pytest.fixture
def client(db) -> TestClient:
    # No `with TestClient(...)`: that would run the app's lifespan, which opens the real data/otodom.db.
    return TestClient(api.app)


def _scored(make_listing, listing_id: int, score: int, **overrides) -> None:
    database.add_listing(make_listing(listing_id, **overrides))
    database.save_evaluation(listing_id, score=score, analysis={"summary": "ok"}, model="claude-haiku-5-5")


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
