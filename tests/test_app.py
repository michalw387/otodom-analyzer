"""Streamlit UI (app.py) run in memory by AppTest - a temporary database and no real scheduler."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import database
import scheduler
from services import geo

APP = Path(__file__).resolve().parent.parent / "app.py"


@pytest.fixture
def app(db, monkeypatch) -> AppTest:
    # app.py calls init_db() without a path, which would open the real data/otodom.db.
    monkeypatch.setattr(database, "init_db", lambda: None)
    monkeypatch.setattr(scheduler, "ensure_started", lambda: None)
    monkeypatch.setattr(scheduler, "is_scan_running", lambda: False)
    monkeypatch.setattr(scheduler, "next_scan_time", lambda: None)
    return AppTest.from_file(str(APP), default_timeout=30)


def _finish_scan() -> None:
    database.finish_scan(database.start_scan(), found=0, new=0, evaluated=0, error=None)


def _by_label(elements, text: str):
    return next(element for element in elements if text in element.label)


def _save_max_price(app: AppTest, price: int) -> None:
    _by_label(app.number_input, "Cena max").set_value(price)
    _by_label(app.button, "Zapisz ustawienia").click()
    app.run()


def test_settings_are_saved(app):
    app.run()

    _save_max_price(app, 500_000)

    assert not app.exception
    assert database.get_settings()["filters"]["price_max"] == 500_000


def test_settings_are_saved_when_a_scan_has_just_finished(app):
    _finish_scan()
    app.run()
    _finish_scan()  # the page has not refreshed since

    _save_max_price(app, 600_000)

    assert not app.exception
    assert database.get_settings()["filters"]["price_max"] == 600_000
    assert any("Zapisano" in message.value for message in app.success)


def test_settings_can_be_saved_twice_in_a_row(app):
    app.run()
    _save_max_price(app, 500_000)

    _save_max_price(app, 600_000)

    assert not app.exception
    assert database.get_settings()["filters"]["price_max"] == 600_000
    assert any("Zapisano" in message.value for message in app.success)


def test_unrecognised_address_is_reported_after_saving(app, monkeypatch):
    def geocode(_address: str) -> None:
        raise geo.GeocodingError("Nie znaleziono adresu")

    monkeypatch.setattr(geo, "geocode", geocode)
    app.run()

    next(field for field in app.text_input if field.label == "Adres").set_value("Nieznana 1")
    _by_label(app.button, "Zapisz ustawienia").click()
    app.run()

    assert not app.exception
    assert database.get_settings()["target"]["address"] == "Nieznana 1"
    assert any("Nie znaleziono adresu" in message.value for message in app.warning)
    assert any("Zapisano" in message.value for message in app.success)
