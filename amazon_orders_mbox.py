#!/usr/bin/env python3
"""
Amazon Order History Parser - mbox Edition
Scans Amazon order/shipment emails from a local mbox archive and exports to CSV.

Output columns: Order ID;Order Date;Items;Total (EUR);Recipient;Status

Requirements: Python 3.8+ standard library only (no extra packages needed)

Usage:
    python amazon_orders_mbox.py --mbox Amazon2025.mbox
    python amazon_orders_mbox.py --mbox Amazon2025.mbox --year 2025
    python amazon_orders_mbox.py --mbox Amazon2025.mbox/mbox --output orders-2025.csv
"""

import argparse
import csv
import mailbox
import os
import re
import sys
import unicodedata
from datetime import datetime
from email.header import decode_header
from email.utils import parsedate_to_datetime

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CSV_FIELDNAMES = ["Order ID", "Order Date", "Items", "Total (EUR)", "Recipient", "Status"]

# Higher value = preferred when deduplicating by order ID
STATUS_PRIORITY = {
    "Cancelled":        10,
    "Returned":         10,
    "Refunded":         10,
    "Delivered":         7,
    "Out for delivery":  5,
    "Shipped":           3,
    "Ordered":           1,
    "Unknown":           0,
}

# Regex to identify Amazon sender domains
AMAZON_DOMAIN_RE = re.compile(
    r"@(?:amazon\.[a-z.]{2,6}|amazonses\.com)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

_UMLAUT_MAP = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue",
    "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",
    "ß": "ss",
    "\u2013": "-",  # en-dash
    "\u2014": "-",  # em-dash
})


def to_ascii(text):
    """Transliterate German umlauts then strip remaining non-ASCII characters."""
    if not text:
        return ""
    text = text.translate(_UMLAUT_MAP)
    normalized = unicodedata.normalize("NFKD", text)
    return normalized.encode("ascii", "ignore").decode("ascii").strip()


def clean(text):
    """Collapse all whitespace to single spaces and strip."""
    return re.sub(r"\s+", " ", text or "").strip()


def normalize_german_currency(text):
    """
    Convert an extracted currency string to German notation: 1.234,56 EUR
    Handles English (1,234.56) and German (1.234,56) input formats.
    """
    if not text:
        return ""
    # Strip currency symbols and whitespace
    cleaned = re.sub(r"[€$£EUR\s]", "", text).strip()
    if not cleaned:
        return text
    last_comma = cleaned.rfind(",")
    last_period = cleaned.rfind(".")
    try:
        if last_comma > last_period:
            # German format: 1.234,56  (comma = decimal separator)
            int_part = cleaned[:last_comma].replace(".", "").replace(",", "")
            frac_part = cleaned[last_comma + 1:]
            value = float(f"{int_part}.{frac_part}")
        elif last_period > last_comma:
            # English format or 1.234.56 artefact (rightmost period = decimal)
            int_part = cleaned[:last_period].replace(",", "").replace(".", "")
            frac_part = cleaned[last_period + 1:]
            value = float(f"{int_part}.{frac_part}")
        else:
            value = float(cleaned)
    except ValueError:
        return text
    # Render as German: period for thousands, comma for decimal
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return formatted


# ---------------------------------------------------------------------------
# Email utilities
# ---------------------------------------------------------------------------

def decode_header_str(raw):
    """Decode a potentially RFC 2047-encoded header value to a plain string."""
    if not raw:
        return ""
    parts = decode_header(raw)
    result = []
    for part, enc in parts:
        if isinstance(part, bytes):
            result.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            result.append(part)
    return "".join(result)


def get_html_body(msg):
    """Return the HTML body of an email message, or empty string if none."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
    else:
        if msg.get_content_type() == "text/html":
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
    return ""


# ---------------------------------------------------------------------------
# Field extractors
# ---------------------------------------------------------------------------

def extract_order_id(subject, body):
    """
    Extract order ID in XXX-XXXXXXX-XXXXXXX format.
    Checks the subject first (cleaner), then the HTML body.
    Also handles UUID format used by Amazon Fresh.
    """
    for text in (subject, body):
        m = re.search(r"(\d{3}-\d{7}-\d{7})", text)
        if m:
            return m.group(1)
    # UUID format (Amazon Fresh / digital orders)
    for text in (subject, body):
        m = re.search(
            r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})",
            text, re.IGNORECASE,
        )
        if m:
            return m.group(1)
    return ""


def determine_status(sender, subject):
    """Derive order status string from the sender address and subject line."""
    sender_l = sender.lower()
    subject_l = subject.lower()

    if any(w in subject_l for w in ("storniert", "cancelled", "canceled", "annulé")):
        return "Cancelled"
    if any(w in subject_l for w in ("retoure", "rückgabe", "returned", "retourné")):
        return "Returned"
    if any(w in subject_l for w in ("erstattung", "refund", "remboursé")):
        return "Refunded"
    if "zugestellt" in subject_l or "delivered" in subject_l or "order-update" in sender_l:
        return "Delivered"
    if (
        "in zustellung" in subject_l
        or "shipment-tracking" in sender_l
        or "out for delivery" in subject_l
        or "en cours de livraison" in subject_l
    ):
        return "Out for delivery"
    if (
        "versendet" in subject_l
        or "versandbestaetigung" in sender_l
        or "shipped" in subject_l
        or "expédié" in subject_l
    ):
        return "Shipped"
    if (
        "bestellt" in subject_l
        or "bestellbestaetigung" in sender_l
        or "order placed" in subject_l
        or "order confirmation" in subject_l
    ):
        return "Ordered"
    return "Unknown"


def extract_date_from_email(msg):
    """Parse the email Date header and return a dd.mm.yyyy string."""
    date_raw = msg.get("Date", "")
    if not date_raw:
        return ""
    try:
        dt = parsedate_to_datetime(date_raw)
        return dt.strftime("%d.%m.%Y")
    except Exception:
        return ""


def extract_items_from_html(html):
    """
    Extract product titles from Amazon order email HTML.
    Returns titles joined with ' | '.
    """
    # Strategy 1: product links tagged with fed_asin_title (with or without t_ prefix)
    titles = re.findall(
        r'ref_=pe_\d+_\d+_(?:t_)?fed_asin_title[^"]*"[^>]*>([^<]+)</a>',
        html,
    )
    if titles:
        cleaned = [clean(t) for t in titles if clean(t)]
        if cleaned:
            return " | ".join(cleaned)

    # Strategy 2: Amazon product page links (/dp/ or /gp/product/)
    titles2 = re.findall(
        r'href="https://www\.amazon\.[a-z.]+/[^"]*(?:/dp/|/gp/product/)[^"]*"[^>]*>([^<]{5,120})</a>',
        html,
    )
    if titles2:
        # Deduplicate while preserving order
        seen = set()
        unique = []
        for t in titles2:
            t = clean(t)
            if t and t not in seen:
                seen.add(t)
                unique.append(t)
        if unique:
            return " | ".join(unique)

    # Strategy 3: legacy plain-text email format — item title appears before
    # "Zustand: Neu" or "Zustand: Gebraucht" in the visible body text.
    body_text = re.sub(r'<[^>]+>', ' ', html)
    body_text = re.sub(r'&(?:quot|ldquo|rdquo|laquo|raquo);', '"', body_text)
    body_text = re.sub(r'&(?:amp);', '&', body_text)
    body_text = re.sub(r'&[a-z]{2,6};', ' ', body_text)  # strip remaining entities
    body_text = re.sub(r'\s+', ' ', body_text)
    legacy = re.findall(
        r'([\w][^|]{15,200?})\s+Zustand:\s*(?:Neu|Gebraucht)',
        body_text,
        re.IGNORECASE,
    )
    if legacy:
        seen = set()
        unique = []
        for t in legacy:
            t = clean(t)
            # drop very short or navigation-looking strings
            if len(t) < 10 or re.search(r'Bestellung|Mein Konto|Erneut|Menge', t, re.IGNORECASE):
                continue
            if t not in seen:
                seen.add(t)
                unique.append(t)
        if unique:
            return " | ".join(unique)

    return ""


def extract_total_from_html(html):
    """
    Extract the order grand total from Amazon email HTML.
    Handles German (Summe) and English (Grand total) labels,
    and both €49,99 and 49.99€ formats.
    """
    currency_pat = r"(?:€|EUR|\$|£)\s*[\d.,]+"
    amount_suffix = r"[\d.,]+\s*(?:€|EUR|\$|£)"

    patterns = [
        # "Summe   68.46€" — German order confirmation
        r'Summe\s*(?:<[^>]+>\s*)*?([\d.,]+\s*€)',
        # "Gesamtbetrag" German variant
        r'Gesamtbetrag\s*(?:<[^>]+>\s*)*?([\d.,]+\s*€|€\s*[\d.,]+)',
        # "Grand total" English
        r'Grand\s*total\s*(?:<[^>]+>\s*)*?(€\s*[\d.,]+|[\d.,]+\s*€)',
        # "Total" generic
        r'(?<!\w)Total\s*(?:<[^>]+>\s*)*?(€\s*[\d.,]+)',
    ]

    for pat in patterns:
        m = re.search(pat, html, re.DOTALL | re.IGNORECASE)
        if m:
            return clean(m.group(1))
    return ""


def extract_recipient_from_html(html):
    """
    Extract the recipient / delivery-address name from Amazon email HTML.
    Amazon puts the name in a bold element immediately before the order number.
    Examples: "Marcel – Neckargemünd", "Max Mustermann"
    """
    # Bold element right before "Bestellnr." or "Order #"
    m = re.search(
        r'<b>([^<]+)</b>(?:</span>)?(?:</div>)?'
        r'(?:\s*(?:<[^>]+>\s*)*)'
        r'(?:Bestellnr\.|Order\s*#|Bestellnummer)',
        html,
        re.DOTALL,
    )
    if m:
        return to_ascii(clean(m.group(1)))

    # Fallback: bold text with an em-dash (name – city pattern common in DE emails)
    m = re.search(r'<b>([^<]+[–\-][^<]+)</b>', html)
    if m:
        return to_ascii(clean(m.group(1)))

    return ""


# ---------------------------------------------------------------------------
# Email filtering
# ---------------------------------------------------------------------------

# Sender local-parts that imply order-related content
_ORDER_SENDERS = (
    "bestellbestaetigung",
    "versandbestaetigung",
    "order-update",
    "shipment-tracking",
)

# Subject keywords that indicate order-related content
_ORDER_SUBJECT_KEYWORDS = (
    "bestellt:",
    "versendet:",
    "zugestellt:",
    "in zustellung:",
    "ordered:",
    "shipped:",
    "delivered:",
    "out for delivery:",
    "bestellnummer",
    "order #",
    "order number",
    "storniert",
    "cancelled",
    "retoure",
    "refund",
)


def is_amazon_order_email(sender, subject):
    """
    Return True when the email is from an Amazon domain AND appears to be
    order-related (based on the sender local-part or subject keywords).
    """
    if not AMAZON_DOMAIN_RE.search(sender):
        return False
    sender_l = sender.lower()
    subject_l = subject.lower()
    if any(s in sender_l for s in _ORDER_SENDERS):
        return True
    if any(kw in subject_l for kw in _ORDER_SUBJECT_KEYWORDS):
        return True
    return False


# ---------------------------------------------------------------------------
# Main processing
# ---------------------------------------------------------------------------

def process_mbox(mbox_path, year):
    """
    Iterate over all messages in the mbox, extract Amazon order data,
    and return a list of deduplicated order records.
    """
    try:
        mb = mailbox.mbox(mbox_path)
    except Exception as exc:
        print(f"ERROR: Cannot open mbox file '{mbox_path}': {exc}", file=sys.stderr)
        sys.exit(1)

    # order_id → best record seen so far
    orders = {}
    total_msgs = 0
    order_msgs = 0

    for msg in mb:
        total_msgs += 1
        sender = decode_header_str(msg.get("from", ""))
        subject = decode_header_str(msg.get("subject", ""))

        if not is_amazon_order_email(sender, subject):
            continue

        order_date = extract_date_from_email(msg)

        # Year filter applied here (after date extraction)
        if year is not None and order_date and not order_date.endswith(str(year)):
            continue

        html = get_html_body(msg)

        order_id = extract_order_id(subject, html)
        if not order_id:
            continue  # no order ID → not a transactional email

        status = determine_status(sender, subject)
        items = extract_items_from_html(html)
        # Fallback: quoted title in subject (legacy email format)
        # "Deine Amazon.de Bestellung von \"TITLE\""
        # "Deine Amazon.de-Bestellung mit \"TITLE\" wurde versandt!"
        if not items:
            m = re.search(r'["\u201e\u201c\u201d\u00ab](.{8,200}?)["\u201c\u201d\u00bb]', subject)
            if m:
                items = clean(m.group(1))
        total = normalize_german_currency(extract_total_from_html(html))
        recipient = extract_recipient_from_html(html)

        record = {
            "Order ID":    order_id,
            "Order Date":  order_date,
            "Items":       to_ascii(items),
            "Total (EUR)": to_ascii(total),
            "Recipient":   to_ascii(recipient),
            "Status":      to_ascii(status),
        }

        order_msgs += 1

        if order_id not in orders:
            orders[order_id] = record
        else:
            existing = orders[order_id]
            existing_prio = STATUS_PRIORITY.get(existing["Status"], 0)
            new_prio = STATUS_PRIORITY.get(status, 0)

            if new_prio > existing_prio:
                # Higher-priority status wins, but keep richer data from old record
                if not record["Items"] and existing["Items"]:
                    record["Items"] = existing["Items"]
                if not record["Total (EUR)"] and existing["Total (EUR)"]:
                    record["Total (EUR)"] = existing["Total (EUR)"]
                if not record["Recipient"] and existing["Recipient"]:
                    record["Recipient"] = existing["Recipient"]
                orders[order_id] = record
            else:
                # Same or lower priority: fill in any missing fields
                if record["Items"] and not existing["Items"]:
                    existing["Items"] = record["Items"]
                if record["Total (EUR)"] and not existing["Total (EUR)"]:
                    existing["Total (EUR)"] = record["Total (EUR)"]
                if record["Recipient"] and not existing["Recipient"]:
                    existing["Recipient"] = record["Recipient"]

    print(
        f"  Scanned {total_msgs} emails, "
        f"found {order_msgs} order-related, "
        f"{len(orders)} unique orders."
    )
    return list(orders.values())


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Export Amazon order history from a local mbox archive to CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--mbox", required=True,
        help=(
            "Path to the mbox file or .mbox folder "
            "(e.g. Amazon2025.mbox or Amazon2025.mbox/mbox)"
        ),
    )
    parser.add_argument(
        "--year", type=int, default=None,
        help="Filter to a specific year, e.g. 2025 (default: all years in archive)",
    )
    parser.add_argument(
        "--output",
        help="Output CSV file path (default: amazon-orders-YEAR.csv or amazon-orders-all.csv)",
    )
    args = parser.parse_args()

    mbox_path = args.mbox

    # Accept either a bare mbox file or a .mbox directory (Apple Mail format)
    if os.path.isdir(mbox_path):
        candidate = os.path.join(mbox_path, "mbox")
        if os.path.isfile(candidate):
            mbox_path = candidate
        else:
            print(
                f"ERROR: '{mbox_path}' is a directory but contains no 'mbox' file.",
                file=sys.stderr,
            )
            sys.exit(1)

    if not os.path.isfile(mbox_path):
        print(f"ERROR: mbox file not found: '{mbox_path}'", file=sys.stderr)
        sys.exit(1)

    year_label = str(args.year) if args.year else "all"
    output_file = args.output or f"amazon-orders-{year_label}.csv"

    print(f"Reading mbox: {mbox_path}")
    if args.year:
        print(f"Filtering to year: {args.year}")

    records = process_mbox(mbox_path, args.year)

    if not records:
        print("No orders found.")
        sys.exit(0)

    # Sort newest first
    def sort_key(r):
        try:
            return datetime.strptime(r["Order Date"], "%d.%m.%Y")
        except ValueError:
            return datetime.min

    records.sort(key=sort_key, reverse=True)

    with open(output_file, "w", newline="", encoding="utf-8", errors="replace") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=CSV_FIELDNAMES,
            delimiter=";",
            quoting=csv.QUOTE_MINIMAL,
        )
        writer.writeheader()
        writer.writerows(records)

    print(f"Exported {len(records)} order(s) to '{output_file}'")


if __name__ == "__main__":
    main()
