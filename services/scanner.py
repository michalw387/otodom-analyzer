"""One scan: new Otodom listings, price changes, duplicates, AI scoring and notifications.

Used by the background scheduler and by scripts/reevaluate.py, so both share the same
token limit, error handling and notification rules.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from filelock import FileLock, Timeout

import config
import database
from ai.evaluator import EvaluationError, Evaluator, FatalEvaluationError
from formatting import thousands
from notifications import webhook
from scraper import otodom
from scraper.utils import ScraperError, create_client
from services import duplicates

if TYPE_CHECKING:
    from curl_cffi import requests as curl_requests

    from database import Listing

log = logging.getLogger(__name__)

# Price changes below this are rounding noise, not a real change.
MIN_PRICE_CHANGE_PLN = 1.0


@dataclass
class ScanStats:
    found: int = 0
    new: int = 0
    evaluated: int = 0
    price_drops: int = 0
    problems: list[str] = field(default_factory=list)


# --- One scan at a time across processes (Streamlit scheduler and REST API) -----------------
# An OS file lock next to the database: every process sees it and the OS frees it when a process dies,
# so a crash never leaves a stale lock behind.


def try_acquire_scan_lock() -> FileLock | None:
    """Take the scan lock without waiting; None when another thread or process is scanning."""
    # A new instance per call: instances never share state, exactly like two separate processes.
    # thread_local=False lets the API take the lock in a request thread and release it in the scan thread.
    lock = FileLock(f"{database.db_path()}.scan.lock", thread_local=False)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return None
    return lock


def is_scan_locked() -> bool:
    lock = try_acquire_scan_lock()
    if lock is None:
        return True
    lock.release()
    return False


def run_scan_holding(lock: FileLock) -> ScanStats:
    """Run one scan with an already acquired lock and release it afterwards, whatever happens."""
    try:
        return run_scan_once()
    finally:
        lock.release()


def run_scan_exclusive() -> ScanStats | None:
    """Run one scan unless another one is in progress (then return None)."""
    lock = try_acquire_scan_lock()
    if lock is None:
        return None
    return run_scan_holding(lock)


def close_interrupted_scans_if_idle() -> bool:
    """Close scans left open by a crash – only while nobody scans, so another process's scan stays open."""
    lock = try_acquire_scan_lock()
    if lock is None:
        return False
    try:
        database.close_interrupted_scans()
    finally:
        lock.release()
    return True


def run_scan_once() -> ScanStats:
    settings = database.get_settings()
    scan_id = database.start_scan()
    stats = ScanStats()
    try:
        notifier = build_notifier(settings, stats)
        retry_undelivered_alerts(settings, stats, notifier)
        try:
            fetch_new_listings(settings, stats, notifier)
        except ScraperError as exc:
            log.warning("Otodom search failed: %s", exc)
            stats.problems.append(f"Otodom: {exc}")
        duplicates.refresh_duplicates()
        # Evaluate even if Otodom failed – listings queued earlier may still be waiting.
        pending = database.listings_to_evaluate(config.MAX_EVALUATIONS_PER_SCAN)
        evaluate_listings(pending, settings, stats, notifier)
    except Exception as exc:  # a background scan must always end up recorded
        log.exception("Unexpected scan failure")
        stats.problems.append(f"Nieoczekiwany błąd: {exc}")
    finally:
        database.finish_scan(
            scan_id,
            found=stats.found,
            new=stats.new,
            evaluated=stats.evaluated,
            price_drops=stats.price_drops,
            error="; ".join(stats.problems) or None,
        )
        log.info("Scan finished: %s", stats)
    return stats


def build_notifier(settings: dict[str, Any], stats: ScanStats) -> webhook.Notifier | None:
    notification_settings = settings["notifications"]
    if not notification_settings.get("enabled"):
        return None
    try:
        return webhook.Notifier.from_settings(notification_settings)
    except webhook.NotificationError as exc:
        stats.problems.append(f"Powiadomienia: {exc}")
        return None


def retry_undelivered_alerts(settings: dict[str, Any], stats: ScanStats, notifier: webhook.Notifier | None) -> None:
    """Send alerts that earlier scans queued but could not deliver (service down, app killed)."""
    database.drop_stale_alerts()
    if notifier is None:
        return
    for listing in database.pending_new_listing_alerts(_min_score(settings)):
        _announce_new_listing(listing.id, stats, notifier)
    if settings["notifications"].get("price_drops"):
        for listing in database.pending_price_alerts():
            _announce_price_drop(listing.id, stats, notifier)


def fetch_new_listings(settings: dict[str, Any], stats: ScanStats, notifier: webhook.Notifier | None = None) -> None:
    attempted = failed = 0
    with create_client() as client:
        for page in range(1, config.MAX_SEARCH_PAGES + 1):
            summaries, total_pages = otodom.search_page(client, settings["filters"], page)
            stats.found += len(summaries)
            known = database.known_prices([s["id"] for s in summaries])
            for summary in summaries:
                if summary["id"] in known:
                    _apply_price(summary["id"], known[summary["id"]], summary["price"], summary["price_per_m2"],
                                 settings, stats, notifier)
            database.mark_price_checked(list(known))
            # Only listings unknown to the database are fetched and later sent to the AI.
            fresh = [s for s in summaries if s["id"] not in known]
            for summary in fresh[: config.MAX_NEW_LISTINGS_PER_SCAN - attempted]:
                attempted += 1
                try:
                    if database.add_listing(otodom.fetch_listing(client, summary["url"])):
                        stats.new += 1
                except ScraperError as exc:
                    log.warning("Could not fetch %s: %s", summary["url"], exc)
                    failed += 1
                except Exception:  # one broken listing must never stop the others
                    log.exception("Unexpected error while adding %s", summary["url"])
                    failed += 1
            # A page with nothing new is no reason to stop: the next one may still hold listings that
            # an earlier scan left behind (per-scan limit, failed download).
            if attempted >= config.MAX_NEW_LISTINGS_PER_SCAN or page >= total_pages:
                break
        _recheck_watched_prices(client, settings, stats, notifier)
    if failed:
        stats.problems.append(f"Nie pobrano ogłoszeń: {failed} – ponowię przy następnym skanowaniu")


def _recheck_watched_prices(
    client: curl_requests.Session, settings: dict[str, Any], stats: ScanStats, notifier: webhook.Notifier | None
) -> None:
    watched = database.listings_to_recheck(
        min_score=_min_score(settings), limit=config.MAX_PRICE_RECHECKS_PER_SCAN
    )
    for listing in watched:
        try:
            current = otodom.fetch_listing(client, listing.url)
        except ScraperError as exc:
            # Possibly removed from Otodom – try again after the next recheck interval.
            log.info("Price recheck of %s failed: %s", listing.url, exc)
        else:
            _apply_price(
                listing.id, listing.price, current["price"], current["price_per_m2"], settings, stats, notifier
            )
        database.mark_price_checked([listing.id])


def _apply_price(
    listing_id: int,
    old_price: float | None,
    new_price: float | None,
    new_price_per_m2: float | None,
    settings: dict[str, Any],
    stats: ScanStats,
    notifier: webhook.Notifier | None,
) -> None:
    if not old_price or not new_price or abs(new_price - old_price) < MIN_PRICE_CHANGE_PLN:
        return
    dropped = new_price < old_price
    listing = database.get_listing(listing_id)
    alert = bool(
        dropped
        and notifier
        and settings["notifications"].get("price_drops")
        and listing
        and not listing.rejected
    )
    database.update_price(listing_id, price=new_price, price_per_m2=new_price_per_m2, alert=alert)
    if dropped:
        stats.price_drops += 1
    if alert and notifier:
        _announce_price_drop(listing_id, stats, notifier)


def evaluate_listings(
    listings: Sequence[Listing],
    settings: dict[str, Any],
    stats: ScanStats,
    notifier: webhook.Notifier | None = None,
    *,
    enforce_token_limit: bool = True,
) -> None:
    if not listings:
        return
    evaluator = Evaluator(
        model=settings["ai_model"],
        criteria=settings["criteria"],
        filters=settings["filters"],
        target=settings["target"],
    )
    token_limit = int(settings.get("daily_token_limit") or 0) if enforce_token_limit else 0
    failed = 0
    for listing in listings:
        # Checked before every request, so a limit can be exceeded by at most one evaluation.
        if token_limit and database.tokens_used_today() >= token_limit:
            stats.problems.append(
                f"Osiągnięto dzienny limit tokenów AI ({thousands(token_limit)}) – pozostałe oferty ocenię jutro"
            )
            break
        try:
            result = evaluator.evaluate(listing)
        except FatalEvaluationError as exc:
            # Not the listing's fault – keep its attempts intact and retry on the next scan.
            log.warning("AI evaluation stopped: %s", exc)
            stats.problems.append(f"AI: {exc}")
            break
        except EvaluationError as exc:
            log.warning("Could not evaluate listing %s: %s", listing.id, exc)
            if exc.tokens:
                database.record_token_usage(evaluator.model, exc.tokens, listing.id)
            database.save_evaluation_error(listing.id, str(exc))
            failed += 1
            continue
        database.record_token_usage(evaluator.model, result.tokens, listing.id)
        alert = (
            notifier is not None
            and result.evaluation.score >= _min_score(settings)
            # One alert per flat: re-evaluations and the same flat from another agency stay silent.
            and not database.group_already_notified(listing.id)
        )
        database.save_evaluation(
            listing.id,
            score=result.evaluation.score,
            analysis=result.evaluation.model_dump(exclude={"score"}),
            model=evaluator.model,
            alert=alert,
        )
        stats.evaluated += 1
        if alert and notifier:
            _announce_new_listing(listing.id, stats, notifier)
    if failed:
        stats.problems.append(f"Nieudane oceny AI: {failed}")


def _min_score(settings: dict[str, Any]) -> int:
    return int(settings["notifications"].get("min_score", 80))


# Both alerts are queued in the database first and leave the queue only after a successful send.


def _announce_new_listing(listing_id: int, stats: ScanStats, notifier: webhook.Notifier) -> None:
    listing = database.get_listing(listing_id)
    if listing is None or listing.score is None or listing.rejected or database.group_already_notified(listing_id):
        return
    if _send(notifier, webhook.new_listing_message(listing, listing.analysis or {}, listing.score), stats):
        database.mark_notified(listing_id)


def _announce_price_drop(listing_id: int, stats: ScanStats, notifier: webhook.Notifier) -> None:
    listing = database.get_listing(listing_id)
    if listing is None or listing.price is None or listing.price_alert_from is None:
        return
    if _send(notifier, webhook.price_drop_message(listing, listing.price_alert_from, listing.price), stats):
        database.clear_price_alert(listing_id)


def _send(notifier: webhook.Notifier, notification: webhook.Notification, stats: ScanStats) -> bool:
    try:
        notifier.send(notification)
    except webhook.NotificationError as exc:
        log.warning("Notification failed: %s", exc)
        stats.problems.append(f"Powiadomienie nie zostało wysłane: {exc}")
        return False
    return True
