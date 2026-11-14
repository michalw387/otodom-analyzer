"""REST API for Otodom Analyzer – a thin HTTP layer over database.py and services/scanner.py.

Run next to Streamlit (localhost only):  uvicorn api:app --host 127.0.0.1 --port 8000
Interactive docs:                       http://127.0.0.1:8000/docs
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query
from pydantic import BaseModel, ConfigDict

import database
from services import scanner

# Must match database.SORT_OPTIONS (checked by a test); a Literal lets FastAPI reject other values with 422.
SortOption = Literal["score", "price", "price_per_m2", "newest"]


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Runs once when the server starts (before the first request) – not on every request."""
    database.init_db()
    scanner.close_interrupted_scans_if_idle()
    yield


app = FastAPI(title="Otodom Analyzer API", lifespan=lifespan)


# --- Response models ----------------------------------------------------------------
# They define the exact JSON shape of a response (and the docs at /docs).
# from_attributes=True lets Pydantic read fields straight from a SQLAlchemy object.


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    title: str
    price: float | None
    price_per_m2: float | None
    area: float | None
    rooms: int | None
    floor: str | None
    location: str | None
    district: str | None
    street: str | None
    market: str | None
    build_year: int | None
    rent: float | None
    description: str
    score: int | None
    analysis: dict[str, Any] | None
    ai_model: str | None
    evaluated_at: datetime | None
    favorite: bool
    rejected: bool
    contacted: bool
    duplicate_of: int | None
    previous_price: float | None
    price_changed_at: datetime | None
    created_at: datetime | None
    first_seen_at: datetime


# --- Listings -----------------------------------------------------------------------


@app.get("/listings", response_model=list[ListingOut])
def list_listings(
    sort: SortOption = "score",
    min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
    only_favorites: bool = False,
    rejected: Annotated[bool | None, Query(description="true – tylko odrzucone, false – bez odrzuconych")] = None,
    include_duplicates: bool = True,
) -> list[database.Listing]:
    """Listings with the same filters as the Streamlit list; `rejected` omitted returns all of them."""
    return database.query_listings(
        sort=sort,
        min_score=min_score,
        only_favorites=only_favorites,
        rejected=rejected,
        include_duplicates=include_duplicates,
    )
