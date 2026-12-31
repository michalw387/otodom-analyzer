"""Streamlit and the REST API may open a new database at the same moment - checked with real processes."""

from __future__ import annotations

import multiprocessing
from pathlib import Path
from typing import Any

import database

PROCESSES = 4
ROUNDS = 5


def _open_databases(folder: Path, barrier: Any, errors: Any) -> None:
    for number in range(ROUNDS):
        barrier.wait(timeout=30)
        try:
            database.init_db(folder / f"{number}.db")
        except Exception as exc:
            errors.put(repr(exc))


def test_processes_starting_together_can_create_the_database(tmp_path):
    context = multiprocessing.get_context("spawn")
    barrier, errors = context.Barrier(PROCESSES), context.Queue()
    workers = [
        context.Process(target=_open_databases, args=(tmp_path, barrier, errors)) for _ in range(PROCESSES)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)

    assert [worker.exitcode for worker in workers] == [0] * PROCESSES
    assert errors.empty(), errors.get()
