"""Cross-process scan lock: Streamlit's scheduler and the REST API must never scan at the same time."""

from __future__ import annotations

from pathlib import Path

import pytest

import database
from services import scanner

pytestmark = pytest.mark.usefixtures("db")


def test_second_lock_instance_cannot_acquire_while_held():
    first = scanner.try_acquire_scan_lock()
    assert first is not None

    assert scanner.try_acquire_scan_lock() is None  # a new instance, as another process would create

    first.release()
    again = scanner.try_acquire_scan_lock()
    assert again is not None
    again.release()


def test_lock_file_sits_next_to_active_db(tmp_path):
    lock = scanner.try_acquire_scan_lock()
    assert lock is not None
    try:
        assert Path(lock.lock_file) == tmp_path / "test.db.scan.lock"
        assert database.db_path() == tmp_path / "test.db"
    finally:
        lock.release()


def test_is_scan_locked_reflects_holder():
    assert scanner.is_scan_locked() is False
    lock = scanner.try_acquire_scan_lock()
    assert lock is not None
    assert scanner.is_scan_locked() is True
    lock.release()
    assert scanner.is_scan_locked() is False


def test_run_scan_exclusive_skips_when_locked(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(scanner, "run_scan_once", lambda: calls.append("scan"))
    lock = scanner.try_acquire_scan_lock()
    assert lock is not None
    try:
        assert scanner.run_scan_exclusive() is None
    finally:
        lock.release()
    assert calls == []


def test_run_scan_exclusive_runs_when_free(monkeypatch):
    stats = scanner.ScanStats(found=3)
    monkeypatch.setattr(scanner, "run_scan_once", lambda: stats)

    assert scanner.run_scan_exclusive() is stats
    assert scanner.is_scan_locked() is False


def test_run_scan_holding_releases_lock_on_error(monkeypatch):
    def failing_scan() -> scanner.ScanStats:
        raise RuntimeError("boom")

    monkeypatch.setattr(scanner, "run_scan_once", failing_scan)
    lock = scanner.try_acquire_scan_lock()
    assert lock is not None

    with pytest.raises(RuntimeError):
        scanner.run_scan_holding(lock)
    assert scanner.is_scan_locked() is False


def test_close_interrupted_scans_if_idle_skips_while_scanning():
    running = database.start_scan()
    lock = scanner.try_acquire_scan_lock()
    assert lock is not None

    assert scanner.close_interrupted_scans_if_idle() is False
    assert database.last_finished_scan() is None  # the other process's scan stays open

    lock.release()
    assert scanner.close_interrupted_scans_if_idle() is True
    last = database.last_finished_scan()
    assert last is not None and last.id == running


def test_db_path_requires_init(monkeypatch):
    monkeypatch.setattr(database, "_engine", None)
    with pytest.raises(RuntimeError):
        database.db_path()
