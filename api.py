"""REST API for Otodom Analyzer – a thin HTTP layer over database.py and services/scanner.py.

Run next to Streamlit (localhost only):  uvicorn api:app --host 127.0.0.1 --port 8000
Interactive docs:                       http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import RedirectResponse
from filelock import FileLock
from pydantic import BaseModel, ConfigDict

import database
from services import scanner

log = logging.getLogger(__name__)

# Must match database.SORT_OPTIONS (checked by a test); a Literal lets FastAPI reject other values with 422.
SortOption = Literal["score", "price", "price_per_m2", "newest"]


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Runs once when the server starts (before the first request) – not on every request."""
    database.init_db()
    scanner.close_interrupted_scans_if_idle()
    yield


def reject_cross_origin(request: Request) -> None:
    """Browsers send Origin with cross-site POSTs, so another website can't start scans; scripts send none."""
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.headers.get('host')}":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Żądanie z innej strony jest niedozwolone")


app = FastAPI(title="Otodom Analyzer API", lifespan=lifespan, dependencies=[Depends(reject_cross_origin)])
# The API has no login: accept only local addresses, so a foreign domain pointed at 127.0.0.1 can't read it.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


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


class ScanStartedOut(BaseModel):
    status: Literal["started"] = "started"


class ScanStatusOut(BaseModel):
    running: bool


@app.get("/", include_in_schema=False)  # hidden from /docs – it's only a shortcut for people
def root() -> RedirectResponse:
    """Opening the bare address in a browser shows the interactive docs (307 Temporary Redirect)."""
    return RedirectResponse(url="/docs")


# --- Listings -----------------------------------------------------------------------


@app.get("/listings", response_model=list[ListingOut])
def list_listings(
    sort: SortOption = "score",
    min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
    only_favorites: bool = False,
    rejected: Annotated[
        bool | None,
        Query(description="true – tylko odrzucone, false – bez odrzuconych"),
    ] = None,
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


# --- Scans --------------------------------------------------------------------------


@app.post("/scans", status_code=status.HTTP_202_ACCEPTED, response_model=ScanStartedOut)
def start_scan() -> ScanStartedOut:
    """Start one scan in the background; 409 while a scan runs here or in Streamlit."""
    # The lock is taken here, in the request – not in the thread – so two quick requests can't both start a scan.
    lock = scanner.try_acquire_scan_lock()
    if lock is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Skanowanie już trwa")
    # A scan takes minutes: answer at once (202 Accepted) and scan in a daemon thread that releases the lock.
    threading.Thread(target=_scan_in_background, args=(lock,), name="api-scan", daemon=True).start()
    return ScanStartedOut()


@app.get("/scans/status", response_model=ScanStatusOut)
def scan_status() -> ScanStatusOut:
    return ScanStatusOut(running=scanner.is_scan_locked())


def _scan_in_background(lock: FileLock) -> None:
    try:
        scanner.run_scan_holding(lock)  # releases the lock whatever happens
    except Exception:
        log.exception("Scan started from the REST API failed")
