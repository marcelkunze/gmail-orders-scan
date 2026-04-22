#!/usr/bin/env python3
"""
Enhanced mbox Order/Invoice Scanner - Uses exact same logic as gmail_orders_scan.py
Processes mbox files with the same high-quality extraction that produced orders-gmail-2025-mcp.csv
"""

import argparse
import csv
import io
import mailbox
import os
import re
import sys
import unicodedata
from datetime import datetime
from email.header import decode_header as _decode_header
from email.utils import parsedate_to_datetime

try:
    from bs4 import BeautifulSoup
    _BS4 = True
except ImportError:
    _BS4 = False

try:
    from pdfminer.high_level import extract_text as _pdf_extract_text
    _PDFMINER = True
except ImportError:
    _PDFMINER = False

# ---------------------------------------------------------------------------
# Copy EXACT patterns from gmail_orders_scan.py
# ---------------------------------------------------------------------------

CSV_FIELDNAMES = ["Order ID", "Order Date", "Items", "Total (EUR)", "Vendor", "Status"]

# Keywords that indicate an order/invoice email (subject or body)
ORDER_KEYWORDS_SUBJECT = [
    "order", "bestellung", "bestellbestätigung", "rechnung", "invoice",
    "receipt", "quittung", "kaufbeleg", "shipment", "versand", "shipped",
    "lieferung", "delivery", "tracking", "zahlung", "payment confirmation",
    "your purchase", "dein kauf", "confirmation",
]

# Vendor detection patterns: (display_name, domain_pattern)
VENDOR_PATTERNS = [
    ("Amazon",          r"amazon\.|amazonses\.com"),
    ("eBay",            r"ebay\."),
    ("Zalando",         r"zalando\."),
    ("Otto",            r"otto\.de"),
    ("MediaMarkt",      r"mediamarkt\."),
    ("Saturn",          r"saturn\.de"),
    ("Apple",           r"apple\.com"),
    ("Google",          r"google\.(com|de)"),
    ("PayPal",          r"paypal\."),
    ("Booking.com",     r"booking\.com"),
    ("Airbnb",          r"airbnb\."),
    ("Spotify",         r"spotify\."),
    ("Netflix",         r"netflix\."),
    ("Lidl",            r"lidl\."),
    ("REWE",            r"rewe\.de"),
    ("DHL",             r"dhl\.(de|com)"),
    ("Hermes",          r"myhermes\.|hermesworld\."),
    ("UPS",             r"ups\.com"),
    ("FedEx",           r"fedex\."),
    ("Decathlon",       r"decathlon\."),
    ("Thalia",          r"thalia\.de"),
    ("Bonprix",         r"bonprix\."),
    ("H&M",             r"hm\.com"),
    ("Zara",            r"zara\.com"),
    ("About You",       r"aboutyou\."),
    ("Notebooksbilliger", r"notebooksbilliger\."),
    ("Conrad",          r"conrad\."),
    ("Voelkner",        r"voelkner\."),
    ("Alternate",       r"alternate\."),
    ("Mindfactory",     r"mindfactory\."),
    ("Cyberport",       r"cyberport\."),
    ("Tesla",           r"tesla\.com"),
    ("BMW",             r"bmw\."),
    ("Mercedes",        r"mercedes-benz\."),
    ("Audi",            r"audi\."),
    ("Volkswagen",      r"volkswagen\."),
    ("Tibber",          r"tibber\."),
    ("Vattenfall",      r"vattenfall\."),
    ("EON",             r"eon\."),
    ("EnBW",            r"enbw\."),
    ("Vodafone",        r"vodafone\."),
    ("Telekom",         r"telekom\.de"),
    ("O2",              r"o2online\.de"),
]

# Compile vendor patterns for performance
VENDOR_COMPILED = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in VENDOR_PATTERNS]

# EXACT ORDER_ID_PATTERNS from gmail_orders_scan.py + Booking.com specific
ORDER_ID_PATTERNS = [
    # Amazon: 3-digit-7-digit-7-digit
    re.compile(r"\b(\d{3}-\d{7}-\d{7})\b"),
    # Booking.com: 10-digit reservation numbers
    re.compile(r"(?:reservation|booking|buchung)[^\d]{0,20}(\d{10})\b", re.IGNORECASE),
    re.compile(r"\b(\d{10})\b(?=.*booking)", re.IGNORECASE),
    # Alphanumeric with required digits: "Order #ABC-1234", "Bestellung #12345"
    re.compile(r"(?:order\s*(?:id|no\.?|number|#|:)\s*)([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:bestellnummer|bestell-?nr\.?)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:invoice\s*(?:no\.?|number|#|:)\s*)([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:rechnungsnummer|rechnungs-?nr\.?)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:auftrags-?nr\.?|auftragsnummer)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    # Subject-embedded: "Ihre Bestellung #12345", "#ABC123"
    re.compile(r"\bNr\.?\s+([A-Z]{0,4}[0-9][A-Z0-9\-]{2,28})\b", re.IGNORECASE),
    re.compile(r"#([A-Z]{0,4}[0-9][A-Z0-9]{2,28})\b"),
    # Pure-uppercase codes: Tesla "Bestellung #HGVWFFVDXF" (6-20 uppercase letters)
    re.compile(r"(?:bestellung|order)\s*#([A-Z]{6,20})\b"),
    re.compile(r"#([A-Z]{6,20})\b"),
    # eBay/ticket long numeric
    re.compile(r"(?:article\s*number|artikelnummer)[:\s]*([0-9]{10,13})", re.IGNORECASE),
    # Standalone 6-12 digit numbers in order context
    re.compile(r"(?:your\s+order|confirmation)\D{0,20}\b([0-9]{6,12})\b", re.IGNORECASE),
]

_ORDER_ID_JUNK = re.compile(
    r"^(?:sehr|geliefert|versandt|erhalten|findest|sdatum|noch|artikel|herunterladen|"
    r"sadresse|finden|guten|liegt|snummer|none|null)$",
    re.IGNORECASE,
)

# EXACT TOTAL_PATTERNS from gmail_orders_scan.py + USD support
TOTAL_PATTERNS = [
    re.compile(r"(?:gesamt(?:betrag)?|total|summe|betrag|amount|grand\s*total)[:\s]*(?:EUR|€|USD|\$)?\s*([\d.,]+)\s*(?:EUR|€|USD|\$)?", re.IGNORECASE),
    re.compile(r"(?:EUR|€|USD|\$)\s*([\d.,]+)\s*(?:gesamt|total)", re.IGNORECASE),
    re.compile(r"([\d.,]+)\s*(?:EUR|€|USD|\$)\s*$", re.MULTILINE),
    re.compile(r"(?:EUR|€|USD|\$)\s*([\d]{1,5}[.,]\d{2})\b"),
    # Booking.com specific patterns 
    re.compile(r"(?:total|gesamt|summe)[:\s]*([\d.,]+)\s*(?:eur|usd)", re.IGNORECASE),
    re.compile(r"\b([\d]{1,4}[.,]\d{2})\s*(?:eur|usd|€|\$)\b", re.IGNORECASE),
]

# EXACT ITEM_PATTERNS from gmail_orders_scan.py
ITEM_PATTERNS = [
    # Explicit label before item name
    re.compile(r"(?:artikel|item|product|produkt|description|bezeichnung|name|title)[:\s]+([^\n;|]{10,120})", re.IGNORECASE),
    # German invoice line: quantity × description (e.g. "1 x Shelly Pro 4PM")
    re.compile(r"^\s*\d+\s*[x×]\s+([A-ZÄÖÜ][^\n;|]{5,100})", re.MULTILINE),
    # Ordered / You ordered / Ihre Bestellung enthält
    re.compile(r"(?:you ordered|you purchased|ordered item|bestellung enthält|gekauft)[:\s]+([^\n;|]{5,100})", re.IGNORECASE),
    # Year-range compatibility prefix: "2020-2024 | Model Y 19-Zoll Gemini-Felgen..."
    re.compile(r"^\s*\d{4}[-\u2013]\d{4}\s*\|?\s*([A-ZÄÖÜ][^\n;]{8,120})\s*$", re.MULTILINE),
    # Year-range followed directly by product (no pipe, after BeautifulSoup table parsing)
    re.compile(r"^\s*\d{4}[-\u2013]\d{4}\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./()]{8,100})", re.MULTILINE),
    # Product name after pipe separator (table cells): "| Model Y 19-Zoll..."
    re.compile(r"\|\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./()]{10,100})\s*(?:$|\n)", re.MULTILINE),
    # HTML table row remnants: newline-separated cells that look like product names
    re.compile(r"^([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./]{8,80})\s+(?:€|EUR|\d+[,.]\d{2})", re.MULTILINE),
]

# Noise lines to skip in item extraction (EXACT from gmail_orders_scan.py)
_ITEM_NOISE = re.compile(
    r"^(?:menge|anzahl|qty|quantity|pos\.?|position|summe|preis|price|total|gesamt"
    r"|betrag|versand|shipping|subtotal|zwischensumme|ust|mwst|tax|inkl\.|excl\."
    r"|lieferdatum|delivery date|bestelldatum|order date|datum|date"
    r"|sehr geehrte|dear|hallo|hello|vielen dank|thank you|regards|mit freundlichen"
    r"|copyright|impressum|datenschutz|privacy|agb|terms)",
    re.IGNORECASE,
)

# Status keywords (EXACT from gmail_orders_scan.py)
STATUS_MAP = [
    ("Cancelled",       re.compile(r"storniert|cancelled|canceled|abgebrochen", re.IGNORECASE)),
    ("Returned",        re.compile(r"zurückgegeben|returned|retoure", re.IGNORECASE)),
    ("Refunded",        re.compile(r"erstattet|refunded|gutschrift", re.IGNORECASE)),
    ("Delivered",       re.compile(r"geliefert|zugestellt|delivered|angekommen", re.IGNORECASE)),
    ("Out for delivery",re.compile(r"wird\s+geliefert|out for delivery|unterwegs", re.IGNORECASE)),
    ("Shipped",         re.compile(r"versandt|shipped|versendet|on its way", re.IGNORECASE)),
    ("Ordered",         re.compile(r"bestellt|ordered|order confirmed|bestellbestätigung|order\s+confirmation", re.IGNORECASE)),
]

# ---------------------------------------------------------------------------
# EXACT helper functions from gmail_orders_scan.py
# ---------------------------------------------------------------------------

def decode_header(header_val):
    """Decode an email header value to a plain string."""
    if not header_val:
        return ""
    parts = []
    for raw, charset in _decode_header(header_val):
        if isinstance(raw, bytes):
            try:
                parts.append(raw.decode(charset or "utf-8", errors="replace"))
            except (LookupError, UnicodeDecodeError):
                parts.append(raw.decode("latin-1", errors="replace"))
        else:
            parts.append(raw)
    return "".join(parts).strip()

def _html_to_text(html_bytes_or_str):
    """Convert HTML to readable plain text, preserving table cell boundaries and Booking.com structures."""
    if _BS4:
        if isinstance(html_bytes_or_str, bytes):
            soup = BeautifulSoup(html_bytes_or_str, "lxml")
        else:
            soup = BeautifulSoup(html_bytes_or_str, "lxml")
        
        # Enhanced extraction for Booking.com receipts
        # Replace table rows with clear separators 
        for tr in soup.find_all("tr"):
            tr.insert_after("\n---\n")
        
        # Replace table cells with pipe separators
        for td in soup.find_all(["td", "th"]):
            td.insert_after(" | ")
        
        # Replace line breaks with newlines
        for br in soup.find_all("br"):
            br.replace_with("\n")
        
        # Extract divs and spans that might contain booking data
        for div in soup.find_all(["div", "span"]):
            if div.get("class") or div.get("id"):
                div.insert_before("\n[" + str(div.get("class", "")) + "]\n")
        
        return soup.get_text(separator="\n")
    else:
        # Enhanced fallback: preserve more structure
        text = re.sub(r"<tr[^>]*>", "\n---\n", str(html_bytes_or_str))
        text = re.sub(r"<td[^>]*>", " | ", text)
        text = re.sub(r"<br[^>]*>", "\n", text)
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", text)

def get_pdf_texts(msg):
    """Extract text from all PDF attachments in the message. Returns list of strings."""
    if not _PDFMINER:
        return []
    texts = []
    for part in msg.walk():
        ct = part.get_content_type()
        fn = part.get_filename("") or ""
        is_pdf = ct == "application/pdf" or fn.lower().endswith(".pdf")
        if not is_pdf:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        try:
            text = _pdf_extract_text(io.BytesIO(payload))
            if text and text.strip():
                texts.append(text)
        except Exception:
            pass
    return texts

def get_text_body(msg):
    """Extract plain-text body from an email. Prefers text/plain, falls back to HTML."""
    plain_parts = []
    html_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = part.get("Content-Disposition", "")
            if "attachment" in cd:
                continue
            charset = part.get_content_charset() or "utf-8"
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            if ct == "text/plain":
                try:
                    plain_parts.append(payload.decode(charset, errors="replace"))
                except Exception:
                    pass
            elif ct == "text/html":
                try:
                    html_parts.append(_html_to_text(payload.decode(charset, errors="replace")))
                except Exception:
                    pass
    else:
        charset = msg.get_content_charset() or "utf-8"
        payload = msg.get_payload(decode=True)
        if payload:
            try:
                if msg.get_content_type() == "text/html":
                    return _html_to_text(payload.decode(charset, errors="replace"))
                else:
                    return payload.decode(charset, errors="replace")
            except Exception:
                pass
    
    # Prefer plain text, fall back to HTML
    if plain_parts:
        return "\n".join(plain_parts)
    elif html_parts:
        return "\n".join(html_parts)
    return ""

def to_ascii(text):
    """Convert text to ASCII-compatible representation."""
    if not text:
        return ""
    # Normalize Unicode characters
    normalized = unicodedata.normalize("NFD", text)
    # Remove non-ASCII characters
    ascii_text = "".join(c for c in normalized if ord(c) < 128)
    return ascii_text

def clean(text):
    """Clean up extracted text."""
    if not text:
        return ""
    # Remove excessive whitespace
    text = re.sub(r"\s+", " ", text.strip())
    # Remove common email artifacts
    text = re.sub(r"\[.*?\]|\(.*?\)", "", text)
    return text.strip()

def _valid_order_id(candidate):
    """Check if a candidate order ID looks valid."""
    if len(candidate) < 3 or len(candidate) > 30:
        return False
    if _ORDER_ID_JUNK.match(candidate):
        return False
    # Must contain at least one digit
    if not re.search(r"\d", candidate):
        return False
    return True

# ---------------------------------------------------------------------------
# EXACT extraction functions from gmail_orders_scan.py
# ---------------------------------------------------------------------------

def extract_order_id(text):
    for pat in ORDER_ID_PATTERNS:
        m = pat.search(text)
        if m:
            candidate = m.group(1).strip()
            if _valid_order_id(candidate):
                return candidate
    return ""

def extract_total(text):
    """Return best-guess total as a normalized string like '29,99 EUR' or '250.52 USD'."""
    candidates = []
    for pat in TOTAL_PATTERNS:
        for m in pat.finditer(text):
            raw = m.group(1).replace(" ", "")
            # Accept only plausible price values
            try:
                # Normalize: if dot is thousands separator and comma is decimal
                if re.match(r"^\d{1,3}\.\d{3},\d{2}$", raw):
                    normalized = raw.replace(".", "").replace(",", ".")
                elif re.match(r"^\d{1,3},\d{3}\.\d{2}$", raw):
                    normalized = raw.replace(",", "")
                elif "," in raw and "." not in raw:
                    normalized = raw.replace(",", ".")
                else:
                    normalized = raw
                val = float(normalized)
                if 0.01 <= val <= 99999:
                    candidates.append((val, raw))
            except ValueError:
                pass
    if not candidates:
        return ""
    # Return the highest plausible value (likely to be the grand total)
    candidates.sort(key=lambda x: x[0], reverse=True)
    raw = candidates[0][1]
    
    # Detect currency from surrounding context
    currency = "EUR"  # default
    if re.search(r"usd|\$", text.lower()):
        currency = "USD"
    
    # Format as German notation for EUR, US notation for USD
    try:
        val = candidates[0][0]
        if currency == "USD":
            return f"{val:.2f} USD"  # 250.52 USD
        else:
            return f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " EUR"  # 250,52 EUR
    except Exception:
        return raw + " " + currency

def extract_items(subject, body, pdf_texts=None):
    """Extract product/item descriptions from body text and PDF attachments."""
    # Search body + PDF text, body first
    sources = [body]
    if pdf_texts:
        sources.extend(pdf_texts)

    items = []
    seen = set()

    for src in sources:
        # Limit to first 6000 chars of each source for speed
        for pat in ITEM_PATTERNS:
            for m in pat.finditer(src[:6000]):
                item = clean(m.group(1))
                # Skip noise and duplicates
                if len(item) < 6:
                    continue
                if _ITEM_NOISE.match(item):
                    continue
                key = item.lower()[:40]
                if key in seen:
                    continue
                seen.add(key)
                items.append(item[:120])
                if len(items) >= 5:
                    break
            if len(items) >= 5:
                break
        if len(items) >= 5:
            break

    if not items:
        # Fall back: clean up subject line (EXACT logic from gmail_orders_scan.py)
        subj_clean = re.sub(
            r"(?:re:|fwd:|aw:|wg:|ihre?|your|bestellung|order|invoice|rechnung"
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\s#0-9-]*",
            "", subject, flags=re.IGNORECASE
        ).strip()
        subj_clean = re.sub(r"[\(\[].*?[\)\]]", "", subj_clean).strip()
        if len(subj_clean) >= 4:
            items = [subj_clean[:120]]

    return " | ".join(items) if items else ""

def detect_vendor(from_addr, subject, body_snippet):
    """Detect vendor from email metadata using patterns."""
    # Check sender domain first
    for name, pat in VENDOR_COMPILED:
        if pat.search(from_addr):
            return name
    
    # Check subject and body for vendor mentions
    text = (subject + " " + body_snippet).lower()
    for name, pat in VENDOR_COMPILED:
        if name.lower() in text:
            return name
    
    # Extract domain from sender
    domain_match = re.search(r"@([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", from_addr)
    if domain_match:
        domain = domain_match.group(1).lower()
        # Clean up common email domains
        domain = re.sub(r"^(mail\.|email\.|noreply\.|no-reply\.)", "", domain)
        return domain.replace(".", "").title()[:20]
    
    return "Unknown"

def detect_status(text):
    """Detect order status from text."""
    for status, pat in STATUS_MAP:
        if pat.search(text):
            return status
    return "Unknown"

# ---------------------------------------------------------------------------
# Gmail MCP-style keyword filtering
# ---------------------------------------------------------------------------

def passes_order_filter(subject, from_addr, body_snippet):
    """Apply same filtering logic as Gmail MCP keyword groups, but filter out promotional emails."""
    text = (subject + " " + from_addr + " " + body_snippet[:500]).lower()
    
    # Skip promotional/feedback emails that aren't actual orders
    skip_patterns = [
        "wie war ihr aufenthalt", "how was your stay", "rate your stay",
        "abmelden", "unsubscribe", "newsletter", "angebot", "offer",
        "feedback", "bewertung", "review", "survey", "umfrage"
    ]
    if any(skip in text for skip in skip_patterns):
        return False
    
    # Same keyword groups as Gmail MCP
    keyword_groups = [
        ["order", "bestellung", "bestellbestätigung"],
        ["invoice", "rechnung", "rechnungsnummer", "zahlungsbeleg"],  # Added zahlungsbeleg!
        ["receipt", "quittung", "kaufbeleg"],
        ["reservation", "reservierung", "buchung"],  # Added for Booking.com
        ["shipment", "versand", "shipped"],
        ["confirmation", "bestätigung"],
        ["zahlung", "payment"],
        ["delivery", "lieferung"],
        ["tracking"],
    ]
    
    # Check if matches any keyword group
    for group in keyword_groups:
        if any(kw in text for kw in group):
            return True
    
    # Check for currency amounts (strong indicator)
    if re.search(r"\b\d+[.,]\d{2}\s*(?:eur|€|usd|\$)", text):
        return True
    
    # Check vendor domains
    for name, pat in VENDOR_COMPILED[:30]:
        if pat.search(from_addr):
            return True
    
    return False

# ---------------------------------------------------------------------------
# Main parsing logic (EXACT from gmail_orders_scan.py)
# ---------------------------------------------------------------------------

def parse_message(msg):
    """Parse mbox message with EXACT same logic as gmail_orders_scan.py (including PDF extraction)"""
    subject = decode_header(msg.get("Subject", ""))
    from_addr = decode_header(msg.get("From", ""))
    date_str = msg.get("Date", "")

    try:
        dt = parsedate_to_datetime(date_str)
        order_date = dt.strftime("%Y-%m-%d")
    except Exception:
        order_date = date_str[:10]

    body = get_text_body(msg)
    pdf_texts = get_pdf_texts(msg)  # ← KEY MISSING FEATURE!
    
    # Apply Gmail MCP-style filtering
    if not passes_order_filter(subject, from_addr, body[:500]):
        return None
    
    # Include PDF content in extraction (like Gmail MCP does)
    combined = subject + "\n" + body + "\n" + "\n".join(pdf_texts)
    order_id = extract_order_id(combined)
    total = extract_total(combined)
    vendor = detect_vendor(from_addr, subject, body[:300])
    status = detect_status(combined)
    items = extract_items(subject, body, pdf_texts)  # ← Pass PDF texts!

    return {
        "Order ID": order_id or "",
        "Order Date": order_date,
        "Items": to_ascii(clean(items))[:300],
        "Total (EUR)": total,
        "Vendor": vendor,
        "Status": status,
        "_from": from_addr,
        "_subject": subject,
    }

def scan_mbox(mbox_path, year=None):
    """Scan mbox file using Gmail-quality extraction logic."""
    print(f"Opening mbox: {mbox_path}", flush=True)
    
    try:
        mbox = mailbox.mbox(mbox_path)
    except Exception as e:
        print(f"Error opening mbox: {e}", file=sys.stderr)
        return []

    records = []
    total_messages = len(mbox)
    print(f"Scanning {total_messages} messages with Gmail-quality extraction…", flush=True)
    
    processed = 0
    found = 0

    for i, msg in enumerate(mbox, 1):
        if i % 200 == 0:
            print(f"  … processed {i}/{total_messages}, found {found} orders", flush=True)

        # Year filtering if specified
        if year:
            try:
                date_str = msg.get("Date", "")
                dt = parsedate_to_datetime(date_str)
                if dt and dt.year != year:
                    continue
            except Exception:
                pass

        try:
            rec = parse_message(msg)
            if rec:
                records.append(rec)
                found += 1
        except Exception:
            # Skip individual message errors
            continue
        
        processed += 1

    print(f"Found {found} high-quality order/invoice emails from {processed} processed messages.", flush=True)
    return records

def deduplicate(records):
    """Remove duplicate records based on multiple criteria."""
    seen = set()
    unique = []
    
    for rec in records:
        # Create key from multiple fields
        key_parts = [
            rec.get("Order Date", ""),
            rec.get("Vendor", ""),
            rec.get("Total (EUR)", ""),
            rec.get("Order ID", "")[:10],  # First 10 chars of order ID
        ]
        key = "|".join(str(p) for p in key_parts)
        
        if key not in seen:
            seen.add(key)
            unique.append(rec)
    
    return unique

def write_csv(records, output_file):
    """Write records to CSV file."""
    with open(output_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, delimiter=";")
        writer.writeheader()
        for rec in records:
            writer.writerow({k: rec.get(k, "") for k in CSV_FIELDNAMES})

def print_summary(records):
    """Print a summary table of results."""
    print(f"\nOrder ID                  Date         Vendor               Total           Status")
    print("-" * 90)
    
    for rec in records[:10]:
        oid = rec.get("Order ID", "")[:25]
        date = rec.get("Order Date", "")
        vendor = rec.get("Vendor", "")[:20]
        total = rec.get("Total (EUR)", "")[:15]
        status = rec.get("Status", "")
        print(f"{oid:<25} {date:<12} {vendor:<20} {total:<15} {status}")
    
    if len(records) > 10:
        print(f"... and {len(records) - 10} more records")

def main():
    parser = argparse.ArgumentParser(description="Enhanced mbox scanner with Gmail-quality extraction")
    parser.add_argument("--mbox", required=True, help="Path to mbox file")
    parser.add_argument("--year", type=int, help="Filter emails by year (e.g., 2025)")
    parser.add_argument("--output", required=True, help="Output CSV file")
    
    args = parser.parse_args()
    
    # Check if mbox file exists
    if not os.path.exists(args.mbox):
        mbox_with_subpath = os.path.join(args.mbox, "mbox")
        if os.path.exists(mbox_with_subpath):
            args.mbox = mbox_with_subpath
        else:
            print(f"Error: mbox file not found: {args.mbox}", file=sys.stderr)
            sys.exit(1)
    
    # Scan mbox file
    records = scan_mbox(args.mbox, args.year)
    
    if not records:
        print("No order/invoice emails found.")
        return
    
    # Deduplicate
    original_count = len(records)
    records = deduplicate(records)
    print(f"After deduplication: {len(records)} unique records.")
    
    # Write to CSV
    write_csv(records, args.output)
    print(f"\nDone. Written to: {args.output}")
    
    # Print summary
    print_summary(records)

if __name__ == "__main__":
    main()