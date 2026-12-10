"""Persistent state management and alert condition evaluation."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MonitorTarget:
    """Configuration for a single monitored retailer URL."""

    key: str
    retailer_name: str
    url: str
    monitor_type: str  # "price_drop" | "back_in_stock"
    target_size: str = "L"
    currency: str = "GBP"


@dataclass
class ScrapeResult:
    """Normalized outcome of checking a single retailer URL."""

    retailer_key: str
    retailer_name: str
    url: str
    monitor_type: str
    target_size: str = "L"
    in_stock: bool | None = None
    current_price: float | None = None
    currency: str = "GBP"
    status: str = "ok"  # "ok" | "blocked" | "error"
    error: str | None = None
    extraction_method: str = ""
    available_sizes: list[str] = field(default_factory=list)
    checked_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


@dataclass
class AlertEvent:
    """Notification payload generated when a monitoring condition triggers."""

    retailer_key: str
    retailer_name: str
    url: str
    monitor_type: str
    alert_type: str  # "price_drop" | "back_in_stock" | "test"
    target_size: str
    status_text: str
    old_price: float | None
    new_price: float | None
    currency: str = "GBP"
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StateManager:
    """Loads, updates, and atomically persists monitor state to JSON."""

    def __init__(self, state_path: str | Path = "state.json") -> None:
        self.state_path = Path(state_path)
        self.state: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.state_path.exists():
            return {}
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
            logger.warning(
                "State file %s did not contain a JSON object; resetting.",
                self.state_path,
            )
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Failed to load state file %s (%s); starting fresh.",
                self.state_path,
                exc,
            )
            return {}

    def save(self) -> None:
        """Atomically persist state to disk to prevent partial/corrupted files."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_name(f".{self.state_path.name}.tmp")
        payload = json.dumps(self.state, indent=2, sort_keys=False) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.state_path)

    def get(self, retailer_key: str) -> dict[str, Any]:
        return self.state.get(retailer_key, {})

    def mark_notified(self, retailer_key: str, timestamp: str | None = None) -> None:
        if retailer_key not in self.state:
            return
        self.state[retailer_key]["last_notified"] = (
            timestamp or datetime.now(timezone.utc).isoformat()
        )
        self.save()

    def evaluate_and_update(self, result: ScrapeResult) -> AlertEvent | None:
        """
        Evaluate monitoring conditions against previous state, update state.json,
        and return an AlertEvent if an alert should be sent.
        """
        prev = dict(self.state.get(result.retailer_key, {}))
        now = result.checked_at or datetime.now(timezone.utc).isoformat()

        # Preserve prior stock/price values when a check fails or is blocked so
        # transient failures cannot trigger false restock or price-drop alerts.
        if result.status != "ok":
            entry = {
                "retailer": result.retailer_name,
                "url": result.url,
                "monitor_type": result.monitor_type,
                "target_size": result.target_size,
                "in_stock": prev.get("in_stock"),
                "current_price": prev.get("current_price"),
                "lowest_price": prev.get("lowest_price"),
                "currency": prev.get("currency", result.currency),
                "available_sizes": prev.get("available_sizes", []),
                "extraction_method": prev.get("extraction_method", ""),
                "last_checked": now,
                "last_status": result.status,
                "last_error": result.error,
                "last_notified": prev.get("last_notified"),
            }
            self.state[result.retailer_key] = entry
            self.save()
            return None

        prev_in_stock: bool | None = prev.get("in_stock")
        prev_price: float | None = prev.get("current_price")
        prev_lowest: float | None = prev.get("lowest_price")

        # Round to 2 decimal places to avoid floating-point comparison quirks.
        current_price = (
            round(float(result.current_price), 2)
            if result.current_price is not None
            else None
        )
        prev_lowest_rounded = (
            round(float(prev_lowest), 2) if prev_lowest is not None else None
        )

        alert: AlertEvent | None = None
        new_lowest = prev_lowest_rounded

        if result.monitor_type == "price_drop":
            if result.in_stock is True and current_price is not None:
                if prev_lowest_rounded is None:
                    # First successful in-stock check establishes baseline price.
                    new_lowest = current_price
                    logger.info(
                        "[%s] Baseline Size %s price recorded: £%.2f",
                        result.retailer_name,
                        result.target_size,
                        current_price,
                    )
                elif current_price < prev_lowest_rounded:
                    new_lowest = current_price
                    alert = AlertEvent(
                        retailer_key=result.retailer_key,
                        retailer_name=result.retailer_name,
                        url=result.url,
                        monitor_type=result.monitor_type,
                        alert_type="price_drop",
                        target_size=result.target_size,
                        status_text=(
                            f"Size {result.target_size} In Stock — Price Drop!"
                        ),
                        old_price=prev_lowest_rounded,
                        new_price=current_price,
                        currency=result.currency,
                        timestamp=now,
                    )
        elif result.monitor_type == "price_change":
            if current_price is not None:
                if prev_lowest_rounded is None or current_price < prev_lowest_rounded:
                    new_lowest = current_price

            prev_price_rounded = (
                round(float(prev_price), 2) if prev_price is not None else None
            )
            if current_price is not None:
                if prev_price_rounded is None:
                    logger.info(
                        "[%s] Baseline Size %s price recorded: £%.2f",
                        result.retailer_name,
                        result.target_size,
                        current_price,
                    )
                elif current_price != prev_price_rounded:
                    direction = (
                        "Decreased" if current_price < prev_price_rounded else "Increased"
                    )
                    stock_label = "In Stock" if result.in_stock else "Out of Stock"
                    alert = AlertEvent(
                        retailer_key=result.retailer_key,
                        retailer_name=result.retailer_name,
                        url=result.url,
                        monitor_type=result.monitor_type,
                        alert_type="price_change",
                        target_size=result.target_size,
                        status_text=(
                            f"Size {result.target_size} {stock_label} — Price {direction}!"
                        ),
                        old_price=prev_price_rounded,
                        new_price=current_price,
                        currency=result.currency,
                        timestamp=now,
                    )
        elif result.monitor_type == "back_in_stock":
            if result.in_stock is True and current_price is not None:
                if prev_lowest_rounded is None or current_price < prev_lowest_rounded:
                    new_lowest = current_price

            if prev_in_stock is False and result.in_stock is True:
                alert = AlertEvent(
                    retailer_key=result.retailer_key,
                    retailer_name=result.retailer_name,
                    url=result.url,
                    monitor_type=result.monitor_type,
                    alert_type="back_in_stock",
                    target_size=result.target_size,
                    status_text=f"Size {result.target_size} Back in Stock!",
                    old_price=prev_price,
                    new_price=current_price,
                    currency=result.currency,
                    timestamp=now,
                )
        else:
            logger.warning("Unknown monitor_type: %s", result.monitor_type)

        entry = {
            "retailer": result.retailer_name,
            "url": result.url,
            "monitor_type": result.monitor_type,
            "target_size": result.target_size,
            "in_stock": result.in_stock,
            "current_price": current_price,
            "lowest_price": new_lowest,
            "currency": result.currency,
            "available_sizes": result.available_sizes,
            "extraction_method": result.extraction_method,
            "last_checked": now,
            "last_status": "ok",
            "last_error": None,
            "last_notified": prev.get("last_notified"),
        }
        self.state[result.retailer_key] = entry
        self.save()
        return alert
