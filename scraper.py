"""Playwright-based UK retailer scraper for Woolrich Fair Isle Zip-Up Cardigan (Size L)."""

from __future__ import annotations

import json
import logging
import random
import re
from typing import Any
from urllib.parse import unquote

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from state_manager import MonitorTarget, ScrapeResult

logger = logging.getLogger(__name__)

# Standard UK desktop viewport sizes
VIEWPORTS: list[dict[str, int]] = [
    {"width": 1440, "height": 900},
    {"width": 1366, "height": 768},
    {"width": 1280, "height": 800},
    {"width": 1536, "height": 864},
]

# Phrases indicating an anti-bot challenge or access-denied screen.
# When encountered, we log and report "blocked" without attempting to bypass.
BLOCK_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "verify you are human",
    "human verification",
    "bot verification",
    "are you a robot",
    "px-captcha",
    "pardon our interruption",
)

BLOCK_BODY_MARKERS = (
    "verify you are human",
    "checking your browser before accessing",
    "press & hold",
    "press and hold to confirm",
    "cloudflare ray id",
    "cf-turnstile",
    "perimeterx",
    "px-captcha",
    "access to this page has been denied",
    "please complete the security check",
)


def parse_gbp_price(text: str | None) -> float | None:
    """Extract a GBP numeric price from strings like '£438', '£320.50', or '£1,299.00'."""
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").strip()
    match = re.search(r"£\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", cleaned)
    if not match:
        return None
    try:
        return round(float(match.group(1).replace(",", "")), 2)
    except ValueError:
        return None


def extract_size_token(label: str) -> str:
    """
    Extract the primary clothing size token from a dropdown option label.
    Examples:
      'L\\n£438' -> 'L'
      'L  Sold out' -> 'L'
      'XL  Low Stock' -> 'XL'
      '3XL  Last 1 left  £480' -> '3XL'
    """
    if not label:
        return ""
    text = label.replace("\xa0", " ").strip()
    first_line = text.splitlines()[0].strip()
    # Split on price, availability suffixes, or punctuation delimiters
    first_line = re.split(
        r"(?:£|\bsold\s*out\b|\bout\s*of\s*stock\b|\blow\s*stock\b|\blast\s+\d+\s+left\b|\bfew\s*left\b|\bonly\b|\||-)",
        first_line,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip()
    # Strip trailing parentheticals like 'L (UK)' -> 'L'
    first_line = re.sub(r"\s*\([^)]*\)\s*$", "", first_line).strip()
    parts = first_line.split()
    if not parts:
        return ""
    if parts[0].upper() in {"SIZE", "UK", "EU", "US", "IT"} and len(parts) > 1:
        return parts[1].upper()
    return parts[0].upper()


def is_size_l(label: str) -> bool:
    """Return True strictly for Size L / Large (never XL, XXL, 2XL, 3XL, etc.)."""
    token = extract_size_token(label)
    return token in {"L", "LARGE"}


def detect_block_reason(
    status_code: int | None,
    title: str,
    body_text: str,
) -> str | None:
    """Detect HTTP 403/429 or anti-bot/CAPTCHA interstitial pages."""
    if status_code in (403, 429):
        return f"HTTP {status_code} response (access restricted or rate-limited)"

    title_lower = (title or "").lower()
    for marker in BLOCK_TITLE_MARKERS:
        if marker in title_lower:
            return f"Anti-bot/verification interstitial detected (title: {title!r})"

    # Only scan the leading snippet of short/challenge pages to avoid false
    # positives on full product pages that mention Cloudflare/security in footers.
    snippet = (body_text or "").strip()
    snippet_lower = snippet[:2500].lower()
    if len(snippet) < 4000:
        for marker in BLOCK_BODY_MARKERS:
            if marker in snippet_lower:
                return f"Anti-bot/verification challenge detected ({marker!r})"

    return None


def parse_farfetch_jsonld(
    scripts: list[str], target_size: str = "L"
) -> tuple[bool | None, float | None, list[str]]:
    """
    Parse Farfetch ProductGroup JSON-LD blocks for target size stock and GBP price.
    Returns (in_stock, gbp_price, available_sizes).
    """
    available_sizes: list[str] = []
    target_in_stock: bool | None = None
    target_price: float | None = None
    found_product_group = False

    for raw in scripts:
        if not raw or not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if node.get("@type") != "ProductGroup":
                continue

            variants = node.get("hasVariant")
            if not isinstance(variants, list):
                continue

            found_product_group = True
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                size_val = str(variant.get("size") or "").strip()
                offers = variant.get("offers")
                if isinstance(offers, list) and offers:
                    offers = offers[0]
                if not isinstance(offers, dict):
                    continue

                avail_str = str(offers.get("availability") or "")
                avail_lower = avail_str.lower()
                is_avail = ("instock" in avail_lower) or (
                    "limitedavailability" in avail_lower
                )

                size_token = extract_size_token(size_val)
                if is_avail and size_token and size_token not in available_sizes:
                    available_sizes.append(size_token)

                matches_target = (
                    is_size_l(size_val)
                    if target_size.upper() == "L"
                    else size_token == target_size.upper()
                )
                if matches_target:
                    target_in_stock = is_avail
                    target_price = _extract_jsonld_gbp_price(offers)

    if found_product_group and target_in_stock is None:
        # ProductGroup was present with variants, and Size L was absent -> out of stock
        target_in_stock = False

    return target_in_stock, target_price, available_sizes


def _extract_jsonld_gbp_price(offers: dict[str, Any]) -> float | None:
    """Extract active (non-strikethrough) GBP price from a schema.org Offer."""
    price_specs = offers.get("priceSpecification")
    if isinstance(price_specs, dict):
        price_specs = [price_specs]

    if isinstance(price_specs, list):
        # Prefer the active UnitPriceSpecification (exclude StrikethroughPrice)
        for spec in price_specs:
            if not isinstance(spec, dict):
                continue
            currency = str(spec.get("priceCurrency") or "").upper()
            price_type = str(spec.get("priceType") or "").lower()
            if currency == "GBP" and "strikethrough" not in price_type:
                val = spec.get("price")
                if val is not None:
                    try:
                        return round(float(val), 2)
                    except (TypeError, ValueError):
                        pass

    if str(offers.get("priceCurrency") or "").upper() == "GBP":
        val = offers.get("price")
        if val is not None:
            try:
                return round(float(val), 2)
            except (TypeError, ValueError):
                pass

    return None


class RetailerScraper:
    """Manages a Playwright Chromium instance configured for UK browsing."""

    def __init__(
        self,
        headless: bool = True,
        timeout_ms: int = 45_000,
    ) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    def __enter__(self) -> "RetailerScraper":
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=self.headless)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    def _new_uk_context(self) -> BrowserContext:
        assert self._browser is not None, "RetailerScraper must be used as a context manager"
        viewport = random.choice(VIEWPORTS)
        return self._browser.new_context(
            locale="en-GB",
            timezone_id="Europe/London",
            viewport=viewport,
            extra_http_headers={
                "Accept-Language": "en-GB,en;q=0.9",
            },
        )

    def _dismiss_cookie_banner(self, page: Page) -> None:
        """Best-effort dismissal of standard cookie consent dialogs that may block clicks."""
        candidates = [
            "button#onetrust-accept-btn-handler",
            "button[data-testid='cookie-accept-all']",
            "button:has-text('Accept all')",
            "button:has-text('Accept All')",
            "button:has-text('Accept cookies')",
            "button:has-text('Allow all')",
        ]
        for selector in candidates:
            try:
                locator = page.locator(selector).first
                if locator.is_visible(timeout=800):
                    locator.click(timeout=1500)
                    page.wait_for_timeout(300)
                    return
            except Exception:  # noqa: BLE001
                continue

    def scrape(self, target: MonitorTarget) -> ScrapeResult:
        """Check a single retailer target and return a normalized ScrapeResult."""
        context = self._new_uk_context()
        page = context.new_page()
        page.set_default_timeout(self.timeout_ms)

        try:
            logger.info("Checking [%s] %s", target.retailer_name, target.url)
            response = page.goto(
                target.url, wait_until="domcontentloaded", timeout=self.timeout_ms
            )
            status_code = response.status if response is not None else None

            # Allow client-side hydration to settle briefly
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except PlaywrightTimeoutError:
                pass

            title = page.title()
            body_text = ""
            try:
                body_text = page.locator("body").inner_text(timeout=3000)
            except Exception:  # noqa: BLE001
                pass

            block_reason = detect_block_reason(status_code, title, body_text)
            if block_reason:
                logger.warning("[%s] Blocked: %s", target.retailer_name, block_reason)
                return ScrapeResult(
                    retailer_key=target.key,
                    retailer_name=target.retailer_name,
                    url=target.url,
                    monitor_type=target.monitor_type,
                    target_size=target.target_size,
                    status="blocked",
                    error=block_reason,
                )

            self._dismiss_cookie_banner(page)

            if target.key == "farfetch":
                return self._scrape_farfetch(page, target)
            if target.key == "cettire":
                return self._scrape_cettire(page, target)
            if target.key == "miinto":
                return self._scrape_miinto(page, target)
            if target.key == "woolrich":
                return self._scrape_woolrich(page, target)

            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                status="error",
                error=f"Unsupported retailer key: {target.key}",
            )

        except PlaywrightTimeoutError as exc:
            logger.error("[%s] Timeout while loading page: %s", target.retailer_name, exc)
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                status="error",
                error=f"Page timeout: {exc}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[%s] Unexpected scrape error: %s", target.retailer_name, exc)
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                status="error",
                error=str(exc),
            )
        finally:
            context.close()

    def _scrape_farfetch(self, page: Page, target: MonitorTarget) -> ScrapeResult:
        """
        Extract Size L availability and GBP price from Farfetch UK.
        Layer 1: ProductGroup JSON-LD hasVariant data.
        Layer 2: Live DOM size selector combobox fallback / verification.
        """
        # Wait for either JSON-LD or the size selector to appear
        try:
            page.wait_for_selector(
                "script[type='application/ld+json'], [data-testid='ScaledSizeSelector'], [data-component='PriceFinal']",
                timeout=15_000,
            )
        except PlaywrightTimeoutError:
            pass

        scripts = page.locator("script[type='application/ld+json']").all_inner_texts()
        jl_stock, jl_price, jl_sizes = parse_farfetch_jsonld(
            scripts, target_size=target.target_size
        )

        if jl_stock is True and jl_price is not None:
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                in_stock=True,
                current_price=jl_price,
                currency="GBP",
                status="ok",
                extraction_method="json-ld",
                available_sizes=jl_sizes,
            )

        # Layer 2: DOM size selector inspection
        dom_sizes: list[str] = []
        combobox = page.locator(
            "[data-component='SizeSelectorLabel'][role='combobox'], "
            "[data-testid='ScaledSizeSelector'] [role='combobox']"
        ).first

        if combobox.count() > 0:
            try:
                combobox.click(timeout=5000)
                page.wait_for_selector(
                    "[role='listbox'] [data-component='SizeSelectorOption'], "
                    "[role='listbox'] [role='option']",
                    timeout=5000,
                )
                options = page.locator(
                    "[role='listbox'] [data-component='SizeSelectorOption'], "
                    "[role='listbox'] [role='option']"
                )
                count = options.count()
                matched_index: int | None = None
                option_price: float | None = None

                for idx in range(count):
                    opt = options.nth(idx)
                    text = opt.inner_text().strip()
                    token = extract_size_token(text)
                    if token and token not in dom_sizes:
                        dom_sizes.append(token)
                    if is_size_l(text):
                        matched_index = idx
                        option_price = parse_gbp_price(text)

                if matched_index is not None:
                    options.nth(matched_index).click(timeout=5000)
                    page.wait_for_timeout(800)

                    price_loc = page.locator("[data-component='PriceFinal']").first
                    dom_price = (
                        parse_gbp_price(price_loc.inner_text())
                        if price_loc.count() > 0
                        else None
                    ) or option_price

                    add_btn = page.locator(
                        "button[data-testid='addToBag'], [data-component='AddToBag'] button"
                    ).first
                    can_buy = (
                        add_btn.is_enabled() if add_btn.count() > 0 else True
                    )

                    return ScrapeResult(
                        retailer_key=target.key,
                        retailer_name=target.retailer_name,
                        url=target.url,
                        monitor_type=target.monitor_type,
                        target_size=target.target_size,
                        in_stock=can_buy,
                        current_price=dom_price or jl_price,
                        currency="GBP",
                        status="ok",
                        extraction_method="dom",
                        available_sizes=dom_sizes or jl_sizes,
                    )

                if dom_sizes:
                    # Other sizes are listed, Size L is absent -> out of stock
                    return ScrapeResult(
                        retailer_key=target.key,
                        retailer_name=target.retailer_name,
                        url=target.url,
                        monitor_type=target.monitor_type,
                        target_size=target.target_size,
                        in_stock=False,
                        current_price=jl_price,
                        currency="GBP",
                        status="ok",
                        extraction_method="dom",
                        available_sizes=dom_sizes,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] DOM fallback error: %s", target.retailer_name, exc)

        # Fall back to JSON-LD out-of-stock result if ProductGroup was parsed
        if jl_stock is False:
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                in_stock=False,
                current_price=jl_price,
                currency="GBP",
                status="ok",
                extraction_method="json-ld",
                available_sizes=jl_sizes,
            )

        return ScrapeResult(
            retailer_key=target.key,
            retailer_name=target.retailer_name,
            url=target.url,
            monitor_type=target.monitor_type,
            target_size=target.target_size,
            status="error",
            error="Could not locate Farfetch JSON-LD ProductGroup or SizeSelector DOM",
        )

    def _scrape_cettire(self, page: Page, target: MonitorTarget) -> ScrapeResult:
        """
        Extract Size L availability and GBP price from Cettire UK.
        Note: Cettire JSON-LD only lists the lowest product price, not per-size
        variants, so we inspect the live size selector DOM directly.
        """
        page.wait_for_selector(
            "#product-detail--size-list, #product-detail--price",
            timeout=20_000,
        )

        # Extract the variant ID encoded at the end of the product URL (if present)
        url_variant_id = unquote(target.url.rstrip("/").split("/")[-1])

        size_items = page.locator("#product-detail--size-list ul li")
        if size_items.count() == 0:
            size_input = page.locator(
                "#product-detail--size-list input[aria-label='Select a size']"
            ).first
            if size_input.count() > 0:
                size_input.click(timeout=5000)
                page.wait_for_timeout(500)
                size_items = page.locator("#product-detail--size-list ul li")

        count = size_items.count()
        available_sizes: list[str] = []
        size_l_index: int | None = None
        size_l_marked_oos = False

        for idx in range(count):
            item = size_items.nth(idx)
            item_id = (item.get_attribute("id") or "").strip()
            item_text = item.inner_text().strip()
            token = extract_size_token(item_text)
            text_lower = item_text.lower()
            is_sold_out = ("sold out" in text_lower) or ("out of stock" in text_lower)

            if token and not is_sold_out and token not in available_sizes:
                available_sizes.append(token)

            if (item_id and item_id == url_variant_id) or is_size_l(item_text):
                size_l_index = idx
                size_l_marked_oos = is_sold_out

        # Ensure Size L is selected before reading #product-detail--price
        if size_l_index is not None:
            size_input = page.locator(
                "#product-detail--size-list input[aria-label='Select a size']"
            ).first
            current_val = (
                size_input.input_value().strip() if size_input.count() > 0 else ""
            )
            if not is_size_l(current_val):
                try:
                    if size_input.count() > 0 and not size_items.nth(size_l_index).is_visible():
                        size_input.click(timeout=4000)
                        page.wait_for_timeout(300)
                    size_items.nth(size_l_index).click(timeout=4000)
                    page.wait_for_timeout(700)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[Cettire UK] Could not click Size L item: %s", exc)

        price_loc = page.locator("#product-detail--price").first
        current_price = (
            parse_gbp_price(price_loc.inner_text())
            if price_loc.count() > 0
            else None
        )

        # Verify action button state ("Add to bag" enabled vs "Out of stock" disabled)
        action_btn = page.locator("#product-detail--size-list ~ div button").first
        btn_text = ""
        btn_disabled = True
        if action_btn.count() > 0:
            btn_text = action_btn.inner_text().strip().lower()
            btn_disabled = action_btn.is_disabled()

        if size_l_index is None:
            in_stock = False
        elif size_l_marked_oos:
            in_stock = False
        elif btn_disabled or "out of stock" in btn_text or "sold out" in btn_text:
            in_stock = False
        elif "add to bag" in btn_text or "add to cart" in btn_text:
            in_stock = True
        else:
            in_stock = not size_l_marked_oos and not btn_disabled

        return ScrapeResult(
            retailer_key=target.key,
            retailer_name=target.retailer_name,
            url=target.url,
            monitor_type=target.monitor_type,
            target_size=target.target_size,
            in_stock=in_stock,
            current_price=current_price,
            currency="GBP",
            status="ok",
            extraction_method="dom",
            available_sizes=available_sizes,
        )

    def _scrape_miinto(self, page: Page, target: MonitorTarget) -> ScrapeResult:
        """
        Extract Size L availability and GBP price from Miinto UK.
        Miinto renders sizes in a Radix dropdown menu with no JSON-LD schema.
        """
        page.wait_for_selector(
            "[data-testid='size-dropdown-trigger'], [data-testid='product-price']",
            timeout=20_000,
        )

        price_loc = page.locator("[data-testid='product-price']").first
        current_price = (
            parse_gbp_price(price_loc.inner_text())
            if price_loc.count() > 0
            else None
        )

        trigger = page.locator("button[data-testid='size-dropdown-trigger']").first
        if trigger.count() == 0:
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                status="error",
                error="Could not find Miinto size dropdown trigger",
            )

        trigger.click(timeout=5000)
        page.wait_for_selector(
            "[data-testid='size-dropdown-items'] [role='menuitem'], [role='menu'] [role='menuitem']",
            timeout=8000,
        )

        items = page.locator(
            "[data-testid='size-dropdown-items'] [role='menuitem'], [role='menu'] [role='menuitem']"
        )
        count = items.count()
        available_sizes: list[str] = []
        size_l_index: int | None = None
        size_l_disabled = False

        for idx in range(count):
            item = items.nth(idx)
            # Miinto renders both producer-size and market-size spans inside each menuitem
            producer_loc = item.locator("[data-testid^='producer-size-']").first
            market_loc = item.locator("[data-testid^='market-size-']").first
            raw_text = item.inner_text().strip()
            producer_text = (
                producer_loc.inner_text().strip() if producer_loc.count() > 0 else ""
            )
            market_text = (
                market_loc.inner_text().strip() if market_loc.count() > 0 else ""
            )

            size_label = market_text or producer_text or raw_text
            token = extract_size_token(size_label)
            raw_lower = raw_text.lower()
            is_disabled = (
                item.get_attribute("aria-disabled") == "true"
                or item.get_attribute("data-disabled") is not None
                or "sold out" in raw_lower
                or "out of stock" in raw_lower
            )

            if token and not is_disabled and token not in available_sizes:
                available_sizes.append(token)

            if is_size_l(market_text) or is_size_l(producer_text) or is_size_l(raw_text):
                size_l_index = idx
                size_l_disabled = is_disabled

        if size_l_index is not None and not size_l_disabled:
            items.nth(size_l_index).click(timeout=5000)
            page.wait_for_timeout(700)

            # Re-read price in case Miinto updates price per selected size
            updated_price = (
                parse_gbp_price(price_loc.inner_text())
                if price_loc.count() > 0
                else None
            )
            if updated_price is not None:
                current_price = updated_price

            add_btn = page.locator("button[data-testid='add-to-cart-button']").first
            can_buy = add_btn.is_enabled() if add_btn.count() > 0 else True

            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                in_stock=can_buy,
                current_price=current_price,
                currency="GBP",
                status="ok",
                extraction_method="dom",
                available_sizes=available_sizes,
            )

        return ScrapeResult(
            retailer_key=target.key,
            retailer_name=target.retailer_name,
            url=target.url,
            monitor_type=target.monitor_type,
            target_size=target.target_size,
            in_stock=False,
            current_price=current_price,
            currency="GBP",
            status="ok",
            extraction_method="dom",
            available_sizes=available_sizes,
        )

    def _scrape_woolrich(self, page: Page, target: MonitorTarget) -> ScrapeResult:
        """
        Extract Size L availability and GBP price from Woolrich UK (woolrich.com/gb/en).
        Combines live DOM radiogroup/price inspection with Product JSON-LD fallback.
        """
        try:
            page.wait_for_selector(
                "main [role='radiogroup'], main h1, script[type='application/ld+json']",
                timeout=20_000,
            )
        except PlaywrightTimeoutError:
            pass

        # Parse Product JSON-LD as fallback / cross-check
        jl_price: float | None = None
        jl_in_stock: bool | None = None
        for raw in page.locator("script[type='application/ld+json']").all_inner_texts():
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict) or node.get("@type") != "Product":
                    continue
                offers = node.get("offers")
                if isinstance(offers, list) and offers:
                    offers = offers[0]
                if isinstance(offers, dict):
                    jl_price = _extract_jsonld_gbp_price(offers)
                    avail = str(offers.get("availability") or "").lower()
                    if "instock" in avail or "limitedavailability" in avail:
                        jl_in_stock = True
                    elif "outofstock" in avail or "soldout" in avail:
                        jl_in_stock = False

        available_sizes: list[str] = []
        size_l_found = False
        size_l_enabled = False

        size_options = page.locator("main [role='radiogroup'] .size-option")
        count = size_options.count()
        for idx in range(count):
            opt = size_options.nth(idx)
            label_text = opt.inner_text().strip()
            token = extract_size_token(label_text)
            radio = opt.locator("input[type='radio']").first
            cls = (opt.get_attribute("class") or "").lower()
            is_disabled = (
                (radio.count() > 0 and radio.is_disabled())
                or "disabled" in cls
                or "sold-out" in cls
                or "out-of-stock" in cls
                or "unavailable" in cls
            )

            if token and not is_disabled and token not in available_sizes:
                available_sizes.append(token)

            if is_size_l(label_text):
                size_l_found = True
                size_l_enabled = not is_disabled
                if not is_disabled:
                    is_checked = radio.count() > 0 and radio.is_checked()
                    if not is_checked:
                        try:
                            opt.click(timeout=4000)
                            page.wait_for_timeout(600)
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("[Woolrich UK] Could not click Size L: %s", exc)

        # Read live GBP price from DOM (sale or regular price)
        dom_price: float | None = None
        price_selectors = [
            "main div.text-body > span.bg-transparent.text-black",
            "main div.text-body span",
            "main [data-testid*='price']",
        ]
        for selector in price_selectors:
            loc = page.locator(selector)
            for i in range(min(loc.count(), 6)):
                candidate = loc.nth(i)
                cls = (candidate.get_attribute("class") or "").lower()
                if "line-through" in cls:
                    continue
                parsed = parse_gbp_price(candidate.inner_text())
                if parsed is not None:
                    dom_price = parsed
                    break
            if dom_price is not None:
                break

        add_btn = page.locator(
            "main button.button-primary:has-text('Add to cart'), "
            "main button:has-text('Add to cart'), "
            "main button:has-text('Add to bag')"
        ).first
        can_add = add_btn.is_enabled() if add_btn.count() > 0 else None

        current_price = dom_price if dom_price is not None else jl_price
        if size_l_found:
            in_stock = size_l_enabled and (can_add is not False)
            method = "dom+json-ld" if jl_price is not None else "dom"
        elif jl_in_stock is not None:
            in_stock = jl_in_stock
            method = "json-ld"
        else:
            return ScrapeResult(
                retailer_key=target.key,
                retailer_name=target.retailer_name,
                url=target.url,
                monitor_type=target.monitor_type,
                target_size=target.target_size,
                status="error",
                error="Could not locate Woolrich size selector or Product JSON-LD",
            )

        return ScrapeResult(
            retailer_key=target.key,
            retailer_name=target.retailer_name,
            url=target.url,
            monitor_type=target.monitor_type,
            target_size=target.target_size,
            in_stock=in_stock,
            current_price=current_price,
            currency="GBP",
            status="ok",
            extraction_method=method,
            available_sizes=available_sizes,
        )
