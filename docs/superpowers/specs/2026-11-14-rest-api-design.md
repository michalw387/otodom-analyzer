# REST API for Otodom Analyzer – design

## Intent

The owner has never built an API and wants to learn by adding a small REST API to this project. Learning is
the main goal; the API should still be real and useful (read listings, mark them, start a scan) and follow
the project's rules (strict typing, tests without network, localhost only).

Teaching mode ("variant 3"): Claude builds the skeleton, the first endpoint and the tricky scan-locking part,
explaining each step; the owner then writes the remaining endpoints and their tests, with Claude reviewing.

## Goals

- `api.py`: a FastAPI app run as a separate process next to Streamlit (`uvicorn api:app --host 127.0.0.1 --port 8000`),
  using the existing functions in `database.py` and `services/scanner.py`.
- Automatic interactive docs at `/docs`.
- Starting a scan from the API **and** from Streamlit is safe: at most one scan runs at a time across both
  processes.
- Tests for every endpoint and for the cross-process lock.

## Non-goals

- No authentication: the server binds to `127.0.0.1` only, like the Streamlit UI.
- No settings endpoint (settings contain webhook URLs and bot tokens – secrets rule in CLAUDE.md).
- No scheduler in the API process: scheduling stays in Streamlit; the API only starts one-off scans.
- No deployment, Docker or CORS setup.

## Anti-goals

- Two scans running at once (double Claude token usage, double notifications) – the main thing the lock prevents.
- One process marking the other's running scan as "interrupted".
- Business logic in `api.py`: it stays a thin HTTP layer over `database` / `services`.

## Approaches considered

- **A. FastAPI as a separate process (chosen).** The standard way to build APIs, independent of the UI,
  auto-docs, easy testing. Its weak spot – scans started from two processes – is fixed by the lock below.
- B. FastAPI in a thread inside Streamlit. Shares the in-process lock, but is tied to the UI's lifecycle and
  Streamlit's reruns; atypical and hard to debug, so poor for learning.
- C. `http.server` / Flask. Raw HTTP means hand-written routing, JSON and validation; Flask lacks Pydantic
  validation and auto-docs. Both teach less about APIs in a typed project.

## Scan lock across processes

Problem today: `scheduler._scan_lock` is a `threading.Lock`, visible only inside the Streamlit process.
`close_interrupted_scans()` runs at Streamlit start-up and would close a scan the API is running.

Design:

- An OS file lock (`filelock.FileLock`, `thread_local=False`, non-blocking acquire with `timeout=0`) on a
  file next to the active database (`<db file>.scan.lock`). The OS releases it when a process dies, so a
  crash never leaves a stale lock. Because it sits next to the active database, tests using a `tmp_path`
  database automatically get their own lock file.
- The lock is owned by `services/scanner.py` (scan logic lives there): a non-blocking
  "try to acquire" that returns a lock handle or `None`, and a helper that runs one scan while holding it
  and returns `None` when another scan is running. `database` exposes the active database path.
- `scheduler.py` drops `_scan_lock` and uses the scanner helper. `is_scan_running()` = a manual scan is
  queued locally **or** the file lock is currently held (probe: try to acquire, release immediately) – so
  the Streamlit UI also shows scans started from the API.
- `close_interrupted_scans()` is only called while holding the lock (nobody can be scanning then); if the
  lock is busy, skip it.
- `filelock` is added to `requirements.txt` (already installed transitively; it is cross-platform, which
  matters because the README covers Windows; `fcntl` would be Unix-only).

## Endpoints

| Method & path | Behaviour | Written by |
|---|---|---|
| `GET /listings` | Query params mirror `query_listings()`: `sort` (one of the sort keys), `min_score`, `only_favorites`, `rejected` (true/false/omitted = all), `include_duplicates`. Returns a list of listings. | Claude |
| `POST /scans` | Acquire the lock in the request; busy → `409 Conflict`; otherwise start the scan in a background thread that releases the lock when done, return `202 Accepted`. | Claude |
| `GET /scans/status` | `{"running": bool}` from the lock probe. | Claude |
| `GET /listings/{id}` | One listing; unknown id → `404`. | Owner |
| `PATCH /listings/{id}` | Partial update of `favorite` / `rejected` / `contacted` via `set_flag()`; returns the updated listing; unknown id → `404`, invalid body → `422` (FastAPI). | Owner |
| `GET /scans/last` | Last finished scan (`last_finished_scan()`); none yet → `404`. | Owner |

Responses use Pydantic models (`from_attributes=True`) built from the ORM objects, so the JSON shape is
explicit and typed. App start-up (lifespan) calls `database.init_db()`. Listing text in JSON needs no
escaping (no HTML rendering here); untrusted-content rules for Streamlit/exports are unchanged.

## Testing

- Endpoint tests use the `db` / `make_listing` fixtures and FastAPI's `TestClient` (owner's decision) –
  in-process, no network, no real scans (`scanner.run_scan_once` is monkeypatched). `TestClient` needs the
  `httpx` package, so `httpx` is added to the test dependencies in `requirements.txt` (the app itself keeps
  using `httpx2`).
- Lock tests: second acquire fails while the first is held (including from a second lock instance, as a
  second process would); `POST /scans` returns 409 while held; `close_interrupted_scans` is skipped while
  held; existing scheduler/scanner tests keep passing.
- `python -m pytest` and `mypy` must pass.

## Left to the builder

- Exact names of the lock helpers and Pydantic models; thread vs. FastAPI `BackgroundTasks` for the scan
  (a plain daemon thread is the suggested default, since a scan runs for minutes).
- README / CLAUDE.md: a short "REST API" section with the run command.
