"""Entry point and scheduler for the Woolrich Fair Isle Zip-Up Cardigan monitor."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import schedule
from dotenv import load_dotenv

from notifier import Notifier
from scraper import RetailerScraper
from state_manager import AlertEvent, MonitorTarget, StateManager

BASE_DIR = Path(__file__).resolve().parent

TARGETS: list[MonitorTarget] = [
    MonitorTarget(
        key="farfetch",
        retailer_name="Farfetch UK",
        url=(
            "https://www.farfetch.com/uk/shopping/men/"
            "woolrich-fair-isle-zip-up-cardigan-item-38032402.aspx"
        ),
        monitor_type="price_drop",
        target_size="L",
        currency="GBP",
    ),
    MonitorTarget(
        key="cettire",
        retailer_name="Cettire UK",
        url=(
            "https://www.cettire.com/uk/products/"
            "woolrich-fair-isle-intarsia-zip-up-cardigan-969226194/"
            "cmVhY3Rpb24vcHJvZHVjdDpMYnV2amhtd291cm53R1R4dg%3D%3D"
        ),
        monitor_type="back_in_stock",
        target_size="L",
        currency="GBP",
    ),
    MonitorTarget(
        key="miinto",
        retailer_name="Miinto UK",
        url=(
            "https://www.miinto.co.uk/p-collared-cardigan-"
            "66231082-9d6d-421b-b756-6320d80a2d75"
        ),
        monitor_type="back_in_stock",
        target_size="L",
        currency="GBP",
    ),
    MonitorTarget(
        key="woolrich",
        retailer_name="Woolrich UK",
        url=(
            "https://www.woolrich.com/gb/en/"
            "fair-isle-wool-and-alpaca-full-zip-cardigan-"
            "CFWOKN2083MRUF5099_8330.html?size=L&utm_source=google_shopping"
            "&utm_medium=organic&utm_content=CFWOKN2083MRUF5099_8330_3XL"
        ),
        monitor_type="price_change",
        target_size="L",
        currency="GBP",
    ),
]


def setup_logging(log_file: Path, log_level: str) -> None:
    """Configure console + rotating file logging."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def run_check_cycle(
    targets: list[MonitorTarget],
    state_manager: StateManager,
    notifier: Notifier,
    headless: bool,
    timeout_ms: int,
) -> int:
    """
    Check all target URLs once, update state.json, and send notifications.
    Returns the number of failed/blocked checks.
    """
    logger = logging.getLogger("monitor")
    logger.info("=== Starting check cycle (%d retailer(s)) ===", len(targets))
    issues = 0

    with RetailerScraper(headless=headless, timeout_ms=timeout_ms) as scraper:
        for target in targets:
            result = scraper.scrape(target)
            if result.status != "ok":
                issues += 1
                logger.warning(
                    "[%s] Check %s: %s",
                    target.retailer_name,
                    result.status.upper(),
                    result.error,
                )
            else:
                price_str = (
                    f"£{result.current_price:,.2f}"
                    if result.current_price is not None
                    else "N/A"
                )
                stock_str = "IN STOCK" if result.in_stock else "OUT OF STOCK"
                sizes_str = (
                    ", ".join(result.available_sizes)
                    if result.available_sizes
                    else "none detected"
                )
                logger.info(
                    "[%s] Size %s: %s | Price: %s | Method: %s | In-stock sizes: [%s]",
                    target.retailer_name,
                    target.target_size,
                    stock_str,
                    price_str,
                    result.extraction_method,
                    sizes_str,
                )

            alert = state_manager.evaluate_and_update(result)
            if alert is not None:
                logger.info(
                    "[%s] ALERT TRIGGERED: %s (old=%s, new=%s)",
                    alert.retailer_name,
                    alert.status_text,
                    alert.old_price,
                    alert.new_price,
                )
                delivery = notifier.send(alert)
                if any(delivery.values()):
                    state_manager.mark_notified(alert.retailer_key, alert.timestamp)

    logger.info("=== Check cycle complete (issues=%d) ===", issues)
    return issues


def send_test_notification(notifier: Notifier) -> int:
    """Fire a test alert across all configured notification channels."""
    logger = logging.getLogger("monitor")
    channels = notifier.configured_channels()
    if not channels:
        logger.error(
            "No notification channels configured. Set NTFY_TOPIC (or Discord/Slack/SMTP) in .env."
        )
        return 1

    sample = AlertEvent(
        retailer_key="farfetch",
        retailer_name="Farfetch UK",
        url=TARGETS[0].url,
        monitor_type="price_drop",
        alert_type="test",
        target_size="L",
        status_text="Test Notification — Monitor Connected",
        old_price=438.0,
        new_price=399.0,
        currency="GBP",
    )
    results = notifier.send(sample)
    logger.info("Test notification results: %s", results)
    return 0 if all(results.values()) else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor Woolrich Fair Isle Zip-Up Cardigan (Size L) across UK retailers."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single monitoring cycle and exit (ideal for testing or cron).",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test notification to all configured channels and exit.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run Chromium with a visible browser window (overrides HEADLESS=true).",
    )
    parser.add_argument(
        "--retailer",
        choices=["farfetch", "cettire", "miinto", "woolrich"],
        default=None,
        help="Check only a single retailer instead of all four.",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Exit with code 0 even if some retailers are temporarily blocked (for GitHub Actions).",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv(BASE_DIR / ".env")
    args = parse_args()

    state_file = Path(os.getenv("STATE_FILE", str(BASE_DIR / "state.json")))
    if not state_file.is_absolute():
        state_file = BASE_DIR / state_file

    log_file = Path(os.getenv("LOG_FILE", str(BASE_DIR / "monitor.log")))
    if not log_file.is_absolute():
        log_file = BASE_DIR / log_file

    log_level = os.getenv("LOG_LEVEL", "INFO")
    setup_logging(log_file, log_level)
    logger = logging.getLogger("monitor")

    notifier = Notifier()
    if args.test_notify:
        return send_test_notification(notifier)

    headless = (
        False
        if args.headed
        else os.getenv("HEADLESS", "true").strip().lower() != "false"
    )
    timeout_ms = int(os.getenv("PAGE_TIMEOUT_MS", "45000") or "45000")
    interval_min = max(1, int(os.getenv("CHECK_INTERVAL_MINUTES", "15") or "15"))
    jitter_min = max(0, int(os.getenv("JITTER_MINUTES", "2") or "2"))

    selected_targets = (
        [t for t in TARGETS if t.key == args.retailer] if args.retailer else TARGETS
    )
    state_manager = StateManager(state_file)

    if args.once:
        issues = run_check_cycle(
            selected_targets, state_manager, notifier, headless, timeout_ms
        )
        if args.ci:
            return 0
        return 0 if issues == 0 else 2

    # Continuous scheduled loop: 15 minutes +/- 2 minutes randomized jitter
    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        logger.info("Received signal %s; shutting down gracefully...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    min_wait = max(1, interval_min - jitter_min)
    max_wait = max(min_wait, interval_min + jitter_min)

    logger.info(
        "Starting continuous monitor (interval=%d +/- %d min -> %d-%d min jitter, channels=%s)",
        interval_min,
        jitter_min,
        min_wait,
        max_wait,
        notifier.configured_channels() or ["none"],
    )

    # Run immediately on startup, then schedule with randomized jitter
    run_check_cycle(selected_targets, state_manager, notifier, headless, timeout_ms)

    schedule.every(min_wait).to(max_wait).minutes.do(
        run_check_cycle,
        targets=selected_targets,
        state_manager=state_manager,
        notifier=notifier,
        headless=headless,
        timeout_ms=timeout_ms,
    )

    while not stop_requested:
        schedule.run_pending()
        time.sleep(1)

    logger.info("Monitor stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
