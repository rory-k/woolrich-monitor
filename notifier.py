"""Multi-channel notification handlers (ntfy.sh, Discord, Slack, SMTP)."""

from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage
from typing import Any

import requests

from state_manager import AlertEvent

logger = logging.getLogger(__name__)


def _format_gbp(amount: float | None) -> str:
    if amount is None:
        return "N/A"
    if float(amount).is_integer():
        return f"£{int(amount):,}"
    return f"£{amount:,.2f}"


def format_alert_message(alert: AlertEvent) -> tuple[str, str]:
    """Build a concise notification title and body containing all required fields."""
    if alert.alert_type == "price_drop":
        title = (
            f"Price Drop: {alert.retailer_name} (Size {alert.target_size}) "
            f"- {_format_gbp(alert.new_price)}"
        )
    elif alert.alert_type == "price_change":
        title = (
            f"Price Change: {alert.retailer_name} (Size {alert.target_size}) "
            f"- {_format_gbp(alert.new_price)}"
        )
    elif alert.alert_type == "back_in_stock":
        title = (
            f"Back in Stock: {alert.retailer_name} (Size {alert.target_size}) "
            f"- {_format_gbp(alert.new_price)}"
        )
    else:
        title = f"Test Alert: Woolrich Monitor ({alert.retailer_name})"

    price_line: str
    if alert.old_price is not None and alert.new_price is not None:
        diff = alert.old_price - alert.new_price
        if alert.alert_type in ("price_drop", "price_change") and diff > 0:
            price_line = (
                f"Price: {_format_gbp(alert.old_price)} -> "
                f"{_format_gbp(alert.new_price)} (save {_format_gbp(diff)})"
            )
        elif alert.alert_type == "price_change" and diff < 0:
            price_line = (
                f"Price: {_format_gbp(alert.old_price)} -> "
                f"{_format_gbp(alert.new_price)} (+{_format_gbp(abs(diff))})"
            )
        else:
            price_line = (
                f"Price: {_format_gbp(alert.old_price)} -> "
                f"{_format_gbp(alert.new_price)}"
            )
    elif alert.new_price is not None:
        price_line = f"Current Price: {_format_gbp(alert.new_price)}"
    elif alert.old_price is not None:
        price_line = f"Previous Price: {_format_gbp(alert.old_price)} -> Current: N/A"
    else:
        price_line = "Price: N/A"

    lines = [
        "Woolrich Fair Isle Zip-Up Cardigan",
        f"Retailer: {alert.retailer_name}",
        f"Size {alert.target_size} Status: {alert.status_text}",
        price_line,
        f"Link: {alert.url}",
    ]
    return title, "\n".join(lines)


class Notifier:
    """Dispatches alerts to ntfy.sh and optional Discord, Slack, and SMTP channels."""

    def __init__(self, timeout_seconds: int = 15) -> None:
        self.timeout_seconds = timeout_seconds

        # Primary: ntfy.sh
        self.ntfy_server = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        self.ntfy_topic = os.getenv("NTFY_TOPIC", "").strip()
        self.ntfy_token = os.getenv("NTFY_TOKEN", "").strip()
        self.ntfy_priority = os.getenv("NTFY_PRIORITY", "high").strip() or "high"

        # Optional: Discord & Slack webhooks
        self.discord_webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
        self.slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

        # Optional: SMTP email
        self.smtp_host = os.getenv("SMTP_HOST", "").strip()
        self.smtp_port = int(os.getenv("SMTP_PORT", "587") or "587")
        self.smtp_user = os.getenv("SMTP_USER", "").strip()
        self.smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
        self.smtp_from = os.getenv("SMTP_FROM", "").strip() or self.smtp_user
        self.smtp_to = os.getenv("SMTP_TO", "").strip()
        self.smtp_use_tls = (
            os.getenv("SMTP_USE_TLS", "true").strip().lower() != "false"
        )

    def configured_channels(self) -> list[str]:
        channels: list[str] = []
        if self.ntfy_topic:
            channels.append("ntfy")
        if self.discord_webhook_url:
            channels.append("discord")
        if self.slack_webhook_url:
            channels.append("slack")
        if self.smtp_host and self.smtp_to:
            channels.append("smtp")
        return channels

    def send(self, alert: AlertEvent) -> dict[str, bool]:
        """Send an alert across all configured channels and return per-channel status."""
        title, body = format_alert_message(alert)
        results: dict[str, bool] = {}

        if not self.configured_channels():
            logger.warning(
                "No notification channels configured in .env. Alert would have been:\n%s\n%s",
                title,
                body,
            )
            return results

        if self.ntfy_topic:
            results["ntfy"] = self._send_ntfy(title, body, alert)
        if self.discord_webhook_url:
            results["discord"] = self._send_discord(title, body, alert)
        if self.slack_webhook_url:
            results["slack"] = self._send_slack(title, body, alert)
        if self.smtp_host and self.smtp_to:
            results["smtp"] = self._send_smtp(title, body)

        return results

    def _send_ntfy(self, title: str, body: str, alert: AlertEvent) -> bool:
        url = f"{self.ntfy_server}/{self.ntfy_topic}"
        tags = (
            "chart_with_downwards_trend,shopping"
            if alert.alert_type == "price_drop"
            else "money_with_wings,shopping"
            if alert.alert_type == "price_change"
            else "tada,shopping"
            if alert.alert_type == "back_in_stock"
            else "white_check_mark"
        )
        # HTTP headers must be ASCII/Latin-1 safe; replace £ with GBP in Title header
        ascii_title = title.replace("£", "GBP ")
        headers: dict[str, str] = {
            "Title": ascii_title,
            "Priority": self.ntfy_priority,
            "Tags": tags,
            "Click": alert.url,
        }
        if self.ntfy_token:
            headers["Authorization"] = f"Bearer {self.ntfy_token}"

        try:
            resp = requests.post(
                url,
                data=body.encode("utf-8"),
                headers=headers,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            logger.info("Sent ntfy notification to topic '%s'.", self.ntfy_topic)
            return True
        except requests.RequestException as exc:
            logger.error("Failed to send ntfy notification: %s", exc)
            return False

    def _send_discord(self, title: str, body: str, alert: AlertEvent) -> bool:
        color = (
            0x2ECC71
            if alert.alert_type == "price_drop"
            else 0xF39C12
            if alert.alert_type == "price_change"
            else 0x3498DB
            if alert.alert_type == "back_in_stock"
            else 0x95A5A6
        )
        payload: dict[str, Any] = {
            "embeds": [
                {
                    "title": title,
                    "url": alert.url,
                    "description": body,
                    "color": color,
                    "fields": [
                        {
                            "name": "Retailer",
                            "value": alert.retailer_name,
                            "inline": True,
                        },
                        {
                            "name": f"Size {alert.target_size} Status",
                            "value": alert.status_text,
                            "inline": True,
                        },
                        {
                            "name": "Price (GBP)",
                            "value": (
                                f"{_format_gbp(alert.old_price)} -> "
                                f"{_format_gbp(alert.new_price)}"
                                if alert.old_price is not None
                                else _format_gbp(alert.new_price)
                            ),
                            "inline": True,
                        },
                    ],
                }
            ]
        }
        try:
            resp = requests.post(
                self.discord_webhook_url,
                json=payload,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            logger.info("Sent Discord webhook notification.")
            return True
        except requests.RequestException as exc:
            logger.error("Failed to send Discord notification: %s", exc)
            return False

    def _send_slack(self, title: str, body: str, alert: AlertEvent) -> bool:
        payload = {
            "text": f"*{title}*\n{body}\n<{alert.url}|Open Product Page>",
        }
        try:
            resp = requests.post(
                self.slack_webhook_url,
                json=payload,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            logger.info("Sent Slack webhook notification.")
            return True
        except requests.RequestException as exc:
            logger.error("Failed to send Slack notification: %s", exc)
            return False

    def _send_smtp(self, title: str, body: str) -> bool:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = self.smtp_from
        msg["To"] = self.smtp_to
        msg.set_content(body)

        try:
            with smtplib.SMTP(
                self.smtp_host, self.smtp_port, timeout=self.timeout_seconds
            ) as server:
                if self.smtp_use_tls:
                    server.starttls()
                if self.smtp_user and self.smtp_password:
                    server.login(self.smtp_user, self.smtp_password)
                server.send_message(msg)
            logger.info("Sent SMTP email alert to %s.", self.smtp_to)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to send SMTP email alert: %s", exc)
            return False
