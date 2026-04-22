#!/usr/bin/env python3
"""
Amazon Order History Scanner
Scans an Amazon account for orders in a given year and exports to CSV.

Output columns: Order ID;Order Date;Items;Total (EUR);Recipient;Status

Requirements:
    pip install playwright
    playwright install chromium

Usage:
    python amazon_orders.py --year 2024 --email user@example.com
    python amazon_orders.py --year 2024 --email user@example.com --password secret --domain amazon.de
    python amazon_orders.py --year 2024 --email user@example.com --headless --output my-orders.csv
"""

import argparse
import csv
import getpass
import re
import sys
import time
import unicodedata
from datetime import datetime

try:
    from playwright.sync_api import sync_playwright, Page, Locator, TimeoutError as PlaywrightTimeoutError
except ImportError:
    print("playwright is not installed. Run: pip install playwright && playwright install chromium")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]

# German month names mapped to English equivalents for parsing
DE_MONTH_MAP = {
    "januar": "January", "februar": "February", "maerz": "March",
    "märz": "March", "marz": "March", "april": "April", "mai": "May",
    "juni": "June", "juli": "July", "august": "August",
    "september": "September", "oktober": "October", "november": "November",
    "dezember": "December",
}

DE_MONTH_NAMES = list(DE_MONTH_MAP.keys())

# German labels for "Order placed"
DE_ORDER_PLACED_LABELS = [
    "Aufgegeben am", "Bestellt am", "Bestelldatum", "Auftragsdatum",
]

ORDER_CARD_SELECTORS = [
    '[data-component="orderCard"]',   # 2024+ primary
    ".js-order-card",
    ".order-card",
    "#orderCard",
    ".a-box-group.order",
    ".order-info",
    '[class*="order-card"]',
    ".order-row",
    '[data-testid="order-card"]',
]

CSV_FIELDNAMES = ["Order ID", "Order Date", "Items", "Total (EUR)", "Recipient", "Status"]

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

# Umlaut transliteration table
_UMLAUT_MAP = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue",
    "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",
    "ß": "ss",
})

def to_ascii(text: str) -> str:
    """Transliterate German umlauts and then convert remaining non-ASCII to ASCII."""
    if not text:
        return ""
    text = text.translate(_UMLAUT_MAP)
    normalized = unicodedata.normalize("NFKD", text)
    return normalized.encode("ascii", "ignore").decode("ascii").strip()


def clean(text: str) -> str:
    """Collapse all whitespace to single spaces and strip."""
    return re.sub(r"\s+", " ", text or "").strip()


# ---------------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------------

def _normalize_de_month(text: str) -> str:
    """Replace German month names in a date string with English equivalents."""
    for de, en in DE_MONTH_MAP.items():
        text = re.sub(de, en, text, flags=re.IGNORECASE)
    return text


def parse_order_date(text: str) -> str:
    """
    Extract and return an order date as dd.mm.yyyy from card text.
    Handles English (Month DD, YYYY / DD Month YYYY) and German
    (DD. Monat YYYY) formats with both English and German month names.
    Returns an empty string when no date is found.
    """
    months_en_pat = "|".join(MONTH_NAMES)
    months_de_pat = "|".join(DE_MONTH_NAMES)
    months_all_pat = months_en_pat + "|" + months_de_pat

    # Labels that precede the date
    placed_labels = (
        "Order placed|ORDER PLACED|"
        + "|".join(re.escape(l) for l in DE_ORDER_PLACED_LABELS)
    )

    patterns = [
        # After order-placed label — German format "DD. Monat YYYY"
        rf"(?:{placed_labels})\s*[\n\s]*?(\d{{1,2}}\.?\s+(?:{months_all_pat})\.?\s+\d{{4}})",
        # After order-placed label — US format
        rf"(?:{placed_labels})\s*[\n\s]*?((?:{months_all_pat})\s+\d{{1,2}},?\s+\d{{4}})",
        # Anywhere — German format "DD. Monat YYYY" (with dot after day)
        rf"(\d{{1,2}}\.\s+(?:{months_all_pat})\s+\d{{4}})",
        # Anywhere — UK/EN format "DD Month YYYY"
        rf"(\d{{1,2}}\s+(?:{months_en_pat})\s+\d{{4}})",
        # Anywhere — US format "Month DD, YYYY"
        rf"((?:{months_en_pat})\s+\d{{1,2}},?\s+\d{{4}})",
    ]

    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            date_str = _normalize_de_month(m.group(1))
            result = _format_date(date_str)
            if result:
                return result
    return ""


def _format_date(raw: str) -> str:
    """Parse a date string into dd.mm.yyyy, or return empty string on failure."""
    # Remove dots used as ordinal markers ("15. März" → "15 März")
    raw = re.sub(r"(\d)\.\s+", r"\1 ", raw.strip().rstrip(","))
    for fmt in ("%B %d %Y", "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%d.%m.%Y")
        except ValueError:
            continue
    return ""
    return raw


# ---------------------------------------------------------------------------
# Field extractors (card-level, no extra page loads)
# ---------------------------------------------------------------------------

def extract_order_id(text: str) -> str:
    """Extract order ID from card text content."""
    # Standard 3-7-7 format
    m = re.search(r"(\d{3}-\d{7}-\d{7})", text)
    if m:
        return m.group(1)
    # UUID format (Amazon Fresh 2025+)
    m = re.search(r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})", text, re.IGNORECASE)
    if m:
        return m.group(1)
    return ""


def extract_total(text: str) -> str:
    """
    Extract the order grand total from card text.
    Handles €, $, £ prefixes and EUR/USD/GBP suffixes in both
    English (1,234.56) and German (1.234,56) number formats.
    """
    currency_pat = r"(?:EUR|USD|GBP|AUD|CAD|JPY|CHF|[$£€])"

    # Grand total label followed by amount
    patterns = [
        # "Grand total: €49,99" or "Grand Total EUR 49.99"
        rf"(?:Grand\s*total|Gesamtbetrag)\s*[:\s]*({currency_pat}\s*[\d.,]+(?:[\d])?)",
        rf"(?:Grand\s*total|Gesamtbetrag)\s*[:\s]*([\d.,]+\s*{currency_pat})",
        # "Total: €49,99"
        rf"(?<!\w)Total\s*[:\s]*({currency_pat}\s*[\d.,]+)",
        rf"(?<!\w)Total\s*[:\s]*([\d.,]+\s*{currency_pat})",
        # Bare currency amounts (last resort)
        rf"({currency_pat}\s*[\d.,]{{4,}})",
        rf"([\d.,]{{4,}}\s*{currency_pat})",
    ]

    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return clean(m.group(1))
    return ""


def extract_total_from_charge_summary(card: Locator) -> str:
    """
    Extract grand total from the structured [data-component='chargeSummary'] widget.
    Returns empty string when the component is absent.
    """
    try:
        summary = card.locator('[data-component="chargeSummary"]').first
        if summary.count() == 0:
            return ""

        rows = summary.locator(".od-line-item-row").all()
        for row in rows:
            label = clean(row.locator(".od-line-item-row-label").text_content(timeout=300) or "")
            if "grand total" in label.lower() or "gesamtbetrag" in label.lower():
                value = clean(row.locator(".od-line-item-row-content").text_content(timeout=300) or "")
                return value
    except Exception:
        pass
    return ""


def extract_items(card: Locator) -> str:
    """
    Extract product title(s) from an order card.
    Multiple items are joined with ' | '.
    """
    try:
        # Modern layout 2024+
        title_els = card.locator('[data-component="itemTitle"]').all()
        if title_els:
            titles = [clean(el.text_content() or "") for el in title_els]
            titles = [t for t in titles if t]
            if titles:
                return " | ".join(titles)

        # Fallback: product-page links
        links = card.locator('a[href*="/gp/product/"], a[href*="/dp/"]').all()
        if links:
            texts = list(dict.fromkeys(
                clean(lnk.text_content() or "") for lnk in links
            ))
            texts = [
                t for t in texts
                if len(t) > 3 and not re.search(
                    r"Bestelldetails|Order details|Rechnung|Invoice|Feedback|Problem|Zurück|View order",
                    t, re.IGNORECASE,
                )
            ]
            if texts:
                return " | ".join(texts)
    except Exception:
        pass
    return ""


def extract_recipient(card: Locator) -> str:
    """
    Extract the recipient / first shipping-address line from an order card.
    Returns ASCII text.
    """
    try:
        # Strategy 1: hidden script template with full address HTML
        script_els = card.locator(
            'script[type="text/template"][id^="shipToData-shippingAddress-"]'
        ).all()
        for script in script_els:
            content = ""
            try:
                content = script.inner_html()
            except Exception:
                pass
            if not content:
                content = script.text_content() or ""

            if content:
                # Decode HTML entities
                content = (
                    content
                    .replace("&lt;", "<")
                    .replace("&gt;", ">")
                    .replace("&amp;", "&")
                    .replace("&nbsp;", " ")
                    .replace("&#xa0;", " ")
                )
                # First <span> usually holds the name
                m = re.search(r"<span[^>]*>([^<]+)</span>", content)
                if m:
                    return to_ascii(clean(m.group(1)))
                # Split on <br> tags and take the first non-empty line
                lines = re.split(r"<br\s*/?>", content)
                lines = [to_ascii(clean(re.sub(r"<[^>]+>", "", ln))) for ln in lines]
                lines = [ln for ln in lines if ln]
                if lines:
                    return lines[0]

        # Strategy 2: data-component="shippingAddress"
        addr_comp = card.locator('[data-component="shippingAddress"]')
        if addr_comp.count() > 0:
            # displayAddressFullName class
            name_el = addr_comp.locator(".displayAddressFullName").first
            if name_el.count() > 0:
                text = clean(name_el.text_content() or "")
                if text:
                    return to_ascii(text)
            # First list item
            first_li = addr_comp.locator("ul li:first-child, li:first-child").first
            if first_li.count() > 0:
                text = clean(first_li.text_content() or "")
                if text:
                    return to_ascii(text)
    except Exception:
        pass
    return ""


def extract_status(card: Locator, card_text: str) -> str:
    """
    Extract delivery/order status from an order card.
    Prefers the structured .delivery-box__primary-text element,
    then falls back to keyword matching in the full card text.
    """
    try:
        delivery_el = card.locator(".delivery-box__primary-text").first
        if delivery_el.count() > 0:
            text = clean(delivery_el.text_content() or "")
            if text:
                return to_ascii(text)
    except Exception:
        pass

    # Keyword-based fallback (multi-locale)
    tl = card_text.lower()
    if any(w in tl for w in ("cancelled", "canceled", "storniert", "annulé")):
        return "Cancelled"
    if any(w in tl for w in ("returned", "zurückgegeben", "retourné")):
        return "Returned"
    if any(w in tl for w in ("refunded", "refund issued", "erstattet", "remboursé")):
        return "Refunded"
    if any(w in tl for w in ("delivered", "geliefert", "zugestellt", "livré")):
        return "Delivered"
    if any(w in tl for w in ("out for delivery", "zur auslieferung", "en cours de livraison")):
        return "Out for delivery"
    if any(w in tl for w in ("shipped", "dispatched", "versandt", "expédié", "unterwegs", "on the way")):
        return "Shipped"
    if any(w in tl for w in ("arriving", "arrives", "erwartet")):
        return "Arriving"
    if any(w in tl for w in ("preparing", "processing", "ordered", "in bearbeitung")):
        return "Processing"
    return "Unknown"


# ---------------------------------------------------------------------------
# Browser login
# ---------------------------------------------------------------------------

def login(page: Page, email: str, password: str, domain: str) -> bool:
    """
    Navigate to Amazon, log in with email + password, and handle 2FA / CAPTCHA
    by pausing and prompting the user to interact with the browser window.
    Returns True when login is considered successful.
    """
    base_url = f"https://www.{domain}"
    sign_in_url = f"{base_url}/gp/sign-in.html"

    print(f"Opening Amazon ({domain})...")
    page.goto(sign_in_url, wait_until="domcontentloaded", timeout=30_000)

    # Already logged in?
    if "sign-in" not in page.url and "signin" not in page.url and "ap/signin" not in page.url:
        print("Session already active — skipping login.")
        return True

    # --- Email step ---
    try:
        page.wait_for_selector("#ap_email", timeout=10_000)
        page.fill("#ap_email", email)
        # Some pages show a "Continue" button; others go straight to password
        continue_btn = page.locator("#continue").first
        if continue_btn.count() > 0:
            continue_btn.click()
        else:
            page.locator("#signInSubmit").click()
    except PlaywrightTimeoutError:
        print("ERROR: Could not find the email input. The page layout may have changed.")
        return False

    # --- Password step ---
    try:
        page.wait_for_selector("#ap_password", timeout=10_000)
        page.fill("#ap_password", password)
        page.locator("#signInSubmit").click()
    except PlaywrightTimeoutError:
        # Password field may already be gone (e.g. passkey flow) — continue
        pass

    # Wait for navigation to settle
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except PlaywrightTimeoutError:
        pass

    # --- Handle 2FA / OTP / CAPTCHA ---
    for _ in range(60):   # poll for up to ~60 s
        url = page.url
        if any(kw in url for kw in ("auth-mfa", "auth/mfa", "ap/cvf", "ap/mfa")):
            print("\nTwo-factor authentication required.")
            print("Complete the verification in the browser, then press Enter to continue...")
            input()
            break
        if "captcha" in url.lower():
            print("\nCAPTCHA detected.")
            print("Solve it in the browser window, then press Enter to continue...")
            input()
            break
        try:
            captcha_input = page.locator("#captchacharacters")
            if captcha_input.count() > 0:
                print("\nCAPTCHA detected.")
                print("Solve it in the browser window, then press Enter to continue...")
                input()
                break
        except Exception:
            pass
        if "your-orders" in url or page.locator("#nav-link-accountList").count() > 0:
            break
        time.sleep(1)

    # Final confirmation
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except PlaywrightTimeoutError:
        pass

    if page.locator("#nav-link-accountList").count() > 0:
        print("Login successful.")
        return True

    # Navigate to homepage as a final check
    page.goto(base_url, wait_until="domcontentloaded", timeout=20_000)
    if page.locator("#nav-link-accountList").count() > 0:
        print("Login confirmed.")
        return True

    print("Warning: login status uncertain — proceeding anyway.")
    return True


# ---------------------------------------------------------------------------
# Order-page scraping
# ---------------------------------------------------------------------------

def find_order_cards(page: Page) -> list:
    """Return a list of Locator objects, one per order card on the current page."""
    for selector in ORDER_CARD_SELECTORS:
        try:
            count = page.locator(selector).count()
            if count > 0:
                return [page.locator(selector).nth(i) for i in range(count)]
        except Exception:
            continue
    return []


def scrape_current_page(page: Page, year: int) -> list[dict]:
    """Extract all orders from the currently loaded order-history page."""
    orders: list[dict] = []
    cards = find_order_cards(page)

    for card in cards:
        try:
            card_text = clean(card.text_content() or "")

            # Quick pre-filter: skip cards that don't mention the target year
            if str(year) not in card_text:
                continue

            order_id = extract_order_id(card_text)
            order_date = parse_order_date(card_text)

            # Skip if the parsed date belongs to a different year
            if order_date and not order_date.endswith(str(year)):
                continue

            # Total: prefer structured widget, fall back to regex on text
            total = extract_total_from_charge_summary(card) or extract_total(card_text)
            items = extract_items(card)
            recipient = extract_recipient(card)
            status = extract_status(card, card_text)

            orders.append({
                "Order ID":    order_id,
                "Order Date":  order_date,
                "Items":       to_ascii(items),
                "Total (EUR)": to_ascii(total),
                "Recipient":   to_ascii(recipient),
                "Status":      to_ascii(status),
            })
        except Exception as exc:
            print(f"  Warning: error processing a card — {exc}", file=sys.stderr)

    return orders


def next_page_url(page: Page) -> str | None:
    """Return the href of the 'Next' pagination button, or None on the last page."""
    try:
        nxt = page.locator("li.a-last a, .a-pagination .a-last a").first
        if nxt.count() > 0:
            href = nxt.get_attribute("href") or ""
            if href:
                if href.startswith("http"):
                    return href
                origin = "/".join(page.url.split("/")[:3])
                return origin + href
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export Amazon order history for a given year to CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--year",     type=int, required=True,
                        help="Year to scan, e.g. 2024")
    parser.add_argument("--email",    required=True,
                        help="Amazon account e-mail address")
    parser.add_argument("--password",
                        help="Account password (prompted securely if omitted)")
    parser.add_argument("--domain",   default="amazon.de",
                        help="Amazon domain, e.g. amazon.de, amazon.com, amazon.co.uk (default: amazon.de)")
    parser.add_argument("--output",
                        help="Output CSV file path (default: amazon-orders-YEAR.csv)")
    parser.add_argument("--headless", action="store_true",
                        help="Run the browser in headless mode (no visible window). "
                             "Not recommended when 2FA or CAPTCHA may appear.")
    args = parser.parse_args()

    password = args.password or getpass.getpass(f"Password for {args.email} on {args.domain}: ")
    output_file = args.output or f"amazon-orders-{args.year}.csv"

    all_orders: list[dict] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=args.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        page = context.new_page()

        # --- Login ---
        if not login(page, args.email, password, args.domain):
            print("Login failed. Exiting.")
            browser.close()
            sys.exit(1)

        # --- Navigate to order history for the target year ---
        orders_url = (
            f"https://www.{args.domain}/your-orders/orders"
            f"?timeFilter=year-{args.year}&startIndex=0"
        )
        print(f"\nFetching orders for {args.year}...")
        page.goto(orders_url, wait_until="domcontentloaded", timeout=30_000)

        page_num = 1
        while True:
            print(f"  Page {page_num} — waiting for order cards...")
            try:
                page.wait_for_selector(
                    ", ".join(ORDER_CARD_SELECTORS[:5]),
                    timeout=15_000,
                )
            except PlaywrightTimeoutError:
                print(f"  No order cards found on page {page_num}. Done.")
                break

            orders = scrape_current_page(page, args.year)
            print(f"  Page {page_num}: {len(orders)} order(s) found.")
            all_orders.extend(orders)

            nxt = next_page_url(page)
            if not nxt:
                break

            page_num += 1
            time.sleep(1)   # brief pause to avoid rate-limiting
            page.goto(nxt, wait_until="domcontentloaded", timeout=30_000)

        browser.close()

    if not all_orders:
        print("\nNo orders found for the specified year.")
        sys.exit(0)

    # --- Deduplicate by Order ID ---
    seen: set[str] = set()
    unique: list[dict] = []
    for order in all_orders:
        oid = order["Order ID"]
        if oid and oid in seen:
            continue
        if oid:
            seen.add(oid)
        unique.append(order)

    # --- Write CSV ---
    with open(output_file, "w", newline="", encoding="ascii", errors="replace") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=CSV_FIELDNAMES,
            delimiter=";",
            quoting=csv.QUOTE_MINIMAL,
        )
        writer.writeheader()
        writer.writerows(unique)

    print(f"\nExported {len(unique)} order(s) to '{output_file}'")


if __name__ == "__main__":
    main()
