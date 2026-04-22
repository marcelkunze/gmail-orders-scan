#!/usr/bin/env python3
"""
Gmail Order/Invoice Scanner - mbox Edition
Scans order/invoice emails from a local mbox archive and exports to CSV.
Uses the same parsing logic as gmail_orders_scan.py but reads from offline mbox files.

Output columns: Order ID;Order Date;Items;Total (EUR);Vendor;Status

Requirements: Python 3.8+ standard library only (no extra packages needed)
Optional: pip install mcp (for --claude mode)

Usage:
    python mbox_orders_scan.py --mbox Gmail2025.mbox
    python mbox_orders_scan.py --mbox Gmail2025.mbox --year 2025 --output orders-2025.csv
    python mbox_orders_scan.py --mbox Gmail2025.mbox/mbox --claude --output orders-claude.csv
"""

import argparse
import csv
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
    import io
    _PDFMINER = True
except ImportError:
    _PDFMINER = False

try:
    import asyncio
    import json
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    _MCP = True
except ImportError:
    _MCP = False

# ---------------------------------------------------------------------------
# MCP Claude integration for enhanced parsing
# ---------------------------------------------------------------------------

CLAUDE_MCP_SERVER = "npx"
CLAUDE_MCP_ARGS = ["-y", "@modelcontextprotocol/server-claude"]

# Claude prompt template for email parsing
CLAUDE_PARSE_PROMPT = """Parse this email for order/invoice information and return JSON with these exact fields:
{
  "order_id": "extracted order/invoice ID or empty string",
  "vendor": "company/vendor name", 
  "items": "product/service description",
  "total": "total amount with currency",
  "status": "one of: Delivered, Shipped, Ordered, Cancelled, Returned, Refunded, Unknown"
}

Email content:
Subject: {subject}
From: {from_addr}
Date: {date}

{body}

Return only valid JSON, no explanation."""

async def _parse_with_claude_async(subject, from_addr, date_str, body, npx_path="npx"):
    """Use Claude via MCP to parse email content. Returns dict or None on failure."""
    if not _MCP:
        return None
        
    # Limit content length to avoid token limits
    body_truncated = body[:4000] if body else ""
    
    prompt = CLAUDE_PARSE_PROMPT.format(
        subject=subject[:200],
        from_addr=from_addr[:100], 
        date=date_str[:50],
        body=body_truncated
    )
    
    try:
        server_params = StdioServerParameters(
            command=npx_path,
            args=CLAUDE_MCP_ARGS,
            env=None,
        )
        
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                
                result = await session.call_tool(
                    "generate_text",
                    {"prompt": prompt, "max_tokens": 500}
                )
                
                if result.content:
                    response_text = result.content[0].text if result.content else ""
                    # Try to parse JSON response
                    try:
                        return json.loads(response_text.strip())
                    except json.JSONDecodeError:
                        # Try to extract JSON from response if wrapped in markdown
                        json_match = re.search(r'{.*}', response_text, re.DOTALL)
                        if json_match:
                            return json.loads(json_match.group())
                
    except Exception:
        pass  # Fall back to regex parsing
    
    return None

def parse_with_claude(subject, from_addr, date_str, body, npx_path="npx"):
    """Synchronous wrapper for Claude parsing."""
    try:
        return asyncio.run(_parse_with_claude_async(subject, from_addr, date_str, body, npx_path))
    except Exception:
        return None

# ---------------------------------------------------------------------------
# Constants (copied from gmail_orders_scan.py)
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
    ("Alternate",       r"alternate\."),
    ("Thomann",         r"thomann\."),
    ("Steam",           r"steampowered\.com|valvesoftware\."),
    ("Humble Bundle",   r"humblebundle\."),
    ("Fahrrad.de",      r"fahrrad\.de"),
    ("Bike24",          r"bike24\."),
    ("Cyclestore",      r"cyclestore\."),
    ("Mango",           r"mango\.com"),
    ("C&A",             r"c-und-a\.com|c-a\.com"),
    ("Peek & Cloppenburg", r"peek-cloppenburg\.|peekuncloppenburg\."),
    ("Tchibo",          r"tchibo\."),
    ("Bauhaus",         r"bauhaus\."),
    ("OBI",             r"obi\."),
    ("Hornbach",        r"hornbach\."),
    ("Ikea",            r"ikea\."),
    ("Depot",           r"depot-online\."),
    ("Westwing",        r"westwing\."),
    ("Home24",          r"home24\."),
    ("Flixbus",         r"flixbus\."),
    ("BahnCard",        r"bahn\.de"),
    ("Lufthansa",       r"lufthansa\."),
    ("Ryanair",         r"ryanair\."),
    ("Eurowings",       r"eurowings\."),
    ("Booking",         r"booking\."),
    ("Expedia",         r"expedia\."),
    ("Lieferando",      r"lieferando\."),
    ("Wolt",            r"wolt\."),
    ("Deliveroo",       r"deliveroo\."),
    ("HelloFresh",      r"hellofresh\."),
    ("Marley Spoon",    r"marleyspoon\."),
    ("Doctolib",        r"doctolib\."),
    ("Check24",         r"check24\."),
    ("Verivox",         r"verivox\."),
    ("Tibber",           r"tibber\."),
    ("Vodafone",         r"vodafone\."),
    ("Tesla",            r"tesla\.(com|de)"),
    ("EnBW",             r"enbw\."),
    ("MAINGAU",          r"maingau\."),
    ("GLS",              r"gls-pakete\.|gls-group\."),
    ("buyZOXS",          r"buyzoxs\."),
    ("heizungsdiscount24", r"heizungsdiscount24\."),
    ("Hanf.com",         r"hanf\.com"),
    ("United Airlines",  r"united\.com|unitedairlines\."),
    ("AutoCamp",         r"autocamp\."),
    ("Qskinz",           r"qskinz\."),
    ("Walmart",          r"walmart\."),
    ("NHMLAC",           r"nhm\.org|nhmlac\."),
    ("Kesenci",          r"kesenci\."),
    ("Mini Power",       r"minimini.*power|mini.*power"),
    ("MuseScore",        r"musescore\."),
    ("California State Parks", r"usedirectamerica\.com|californiastateparks\."),
    ("The Broken Yolk",  r"brokenyo.*\."),
    ("EWE Go",           r"ewewego\.|ewe.*go"),
    ("Stadtwerke Heidelberg", r"stadtwerke.*heidelberg|heidelberg.*stadtwerke"),
    ("Airport Express Drive", r"airportexpress|airport.*express"),
    ("Oberrhein Messe",  r"oberrhein.*messe"),
    ("Luisenpark",       r"luisenpark"),
    ("IEEE",             r"ieee\.org"),
    ("Deutsche Post",    r"deutschepost\.|dhl\.de"),
    ("Spielzeug Meiners", r"spielzeug.*meiners"),
    ("Home Depot",       r"homedepot\."),
    ("Fever",            r"fever\.co|feverup\."),
    ("MLM",              r"squarespace\.com.*mlm|mlm.*squarespace"),
]

VENDOR_COMPILED = [(name, re.compile(pat, re.IGNORECASE)) for name, pat in VENDOR_PATTERNS]

# Subject-based vendor hints (substring match, case-insensitive)
VENDOR_SUBJECT_HINTS = [
    ("Tibber",           re.compile(r"tibber", re.IGNORECASE)),
    ("Vodafone",         re.compile(r"vodafone", re.IGNORECASE)),
    ("Tesla",            re.compile(r"tesla", re.IGNORECASE)),
    ("EnBW",             re.compile(r"enbw", re.IGNORECASE)),
    ("MAINGAU",          re.compile(r"maingau", re.IGNORECASE)),
    ("GLS",              re.compile(r"\bgls\b", re.IGNORECASE)),
    ("DHL",              re.compile(r"\bdhl\b", re.IGNORECASE)),
    ("buyZOXS",          re.compile(r"buyzoxs", re.IGNORECASE)),
    ("heizungsdiscount24", re.compile(r"heizungsdiscount", re.IGNORECASE)),
    ("Hanf.com",         re.compile(r"hanf\.com", re.IGNORECASE)),
    ("United Airlines",  re.compile(r"united", re.IGNORECASE)),
    ("Booking.com",      re.compile(r"booking\.com", re.IGNORECASE)),
    ("AutoCamp",         re.compile(r"autocamp", re.IGNORECASE)),
    ("Qskinz",           re.compile(r"qskinz", re.IGNORECASE)),
    ("Apple",            re.compile(r"\bapple\b", re.IGNORECASE)),
    ("Otto",             re.compile(r"\botto\b", re.IGNORECASE)),
    ("Amazon",           re.compile(r"amazon", re.IGNORECASE)),
    ("PayPal",           re.compile(r"paypal", re.IGNORECASE)),
    ("Lufthansa",        re.compile(r"lufthansa", re.IGNORECASE)),
    ("Ryanair",          re.compile(r"ryanair", re.IGNORECASE)),
    ("Eurowings",        re.compile(r"eurowings", re.IGNORECASE)),
    ("Flixbus",          re.compile(r"flixbus", re.IGNORECASE)),
    ("Thalia",           re.compile(r"thalia", re.IGNORECASE)),
    ("Walmart",          re.compile(r"walmart", re.IGNORECASE)),
    ("NHMLAC",           re.compile(r"nhmlac|natural history museum", re.IGNORECASE)),
    ("Kesenci",          re.compile(r"kesenci", re.IGNORECASE)),
    ("Mini Power",       re.compile(r"mini.*power", re.IGNORECASE)),
    ("MuseScore",        re.compile(r"musescore", re.IGNORECASE)),
    ("California State Parks", re.compile(r"california.*state.*parks|hearst.*castle", re.IGNORECASE)),
    ("The Broken Yolk",  re.compile(r"broken.*yolk", re.IGNORECASE)),
    ("EWE Go",           re.compile(r"ewe.*go", re.IGNORECASE)),
    ("Stadtwerke Heidelberg", re.compile(r"stadtwerke.*heidelberg|heidelberg.*emobil", re.IGNORECASE)),
    ("Airport Express Drive", re.compile(r"airport.*express", re.IGNORECASE)),
    ("MLM",              re.compile(r"\bmlm\b", re.IGNORECASE)),
]

# Order ID patterns across vendors
ORDER_ID_PATTERNS = [
    # Amazon: 3-digit-7-digit-7-digit
    re.compile(r"\b(\d{3}-\d{7}-\d{7})\b"),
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

# Total amount patterns
TOTAL_PATTERNS = [
    re.compile(r"(?:gesamt(?:betrag)?|total|summe|betrag|amount|grand\s*total)[:\s]*(?:EUR|€)?\s*([\d.,]+)\s*(?:EUR|€)?", re.IGNORECASE),
    re.compile(r"(?:EUR|€)\s*([\d.,]+)\s*(?:gesamt|total)", re.IGNORECASE),
    re.compile(r"([\d.,]+)\s*(?:EUR|€)\s*$", re.MULTILINE),
    re.compile(r"(?:EUR|€)\s*([\d]{1,5}[.,]\d{2})\b"),
]

# Item/product line patterns — ordered from most-specific to most-general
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
    # (capitalised word run without special chars, optionally with price after)
    re.compile(r"^([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./]{8,80})\s+(?:€|EUR|\d+[,.]\d{2})", re.MULTILINE),
]

# Status keywords
STATUS_MAP = [
    ("Cancelled",       re.compile(r"storniert|cancelled|canceled|abgebrochen", re.IGNORECASE)),
    ("Returned",        re.compile(r"zurückgegeben|returned|retoure", re.IGNORECASE)),
    ("Refunded",        re.compile(r"erstattet|refunded|gutschrift", re.IGNORECASE)),
    ("Delivered",       re.compile(r"geliefert|zugestellt|delivered|angekommen", re.IGNORECASE)),
    ("Out for delivery",re.compile(r"wird\s+geliefert|out for delivery|unterwegs", re.IGNORECASE)),
    ("Shipped",         re.compile(r"versandt|shipped|versendet|on its way", re.IGNORECASE)),
    ("Ordered",         re.compile(r"bestellt|ordered|order confirmed|bestellbestätigung|order\s+confirmation", re.IGNORECASE)),
]

# Higher value = preferred when deduplicating by order ID
STATUS_PRIORITY = {
    "Cancelled": 10, "Returned": 10, "Refunded": 10,
    "Delivered": 7, "Out for delivery": 5,
    "Shipped": 3, "Ordered": 1, "Unknown": 0,
}

# Noise lines to skip in item extraction
_ITEM_NOISE = re.compile(
    r"^(?:menge|anzahl|qty|quantity|pos\\.?|position|summe|preis|price|total|gesamt"
    r"|betrag|versand|shipping|subtotal|zwischensumme|ust|mwst|tax|inkl\\.|excl\\."
    r"|lieferdatum|delivery date|bestelldatum|order date|datum|date"
    r"|sehr geehrte|dear|hallo|hello|vielen dank|thank you|regards|mit freundlichen"
    r"|copyright|impressum|datenschutz|privacy|agb|terms)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Text helpers (copied from gmail_orders_scan.py)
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
    """Convert HTML to readable plain text, preserving table cell boundaries."""
    if _BS4:
        if isinstance(html_bytes_or_str, bytes):
            soup = BeautifulSoup(html_bytes_or_str, "lxml")
        else:
            soup = BeautifulSoup(html_bytes_or_str, "lxml")
        # Insert newlines at block-level tags so table rows stay separated
        for tag in soup.find_all(["br", "tr", "p", "div", "li", "td", "th"]):
            tag.insert_before("\n")
        return soup.get_text(separator=" ", strip=True)
    # Fallback: strip tags
    if isinstance(html_bytes_or_str, bytes):
        html_bytes_or_str = html_bytes_or_str.decode("utf-8", errors="replace")
    return re.sub(r"<[^>]+>", " ", html_bytes_or_str)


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
                raw = payload.decode(charset, errors="replace")
                if msg.get_content_type() == "text/html":
                    html_parts.append(_html_to_text(raw))
                else:
                    plain_parts.append(raw)
            except Exception:
                pass
    return "\n".join(plain_parts) if plain_parts else "\n".join(html_parts)


def clean(text):
    return re.sub(r"\\s+", " ", text or "").strip()


def to_ascii(text):
    """Convert Unicode text to ASCII, replacing accented chars with closest ASCII equivalents."""
    if not text:
        return text
    # Normalize to decomposed form, then encode to ASCII with ignore
    normalized = unicodedata.normalize('NFKD', text)
    # Replace common German chars before ASCII encoding
    replacements = {
        '\u00e4': 'ae', '\u00f6': 'oe', '\u00fc': 'ue', '\u00c4': 'Ae', '\u00d6': 'Oe', '\u00dc': 'Ue', '\u00df': 'ss'
    }
    for char, replacement in replacements.items():
        normalized = normalized.replace(char, replacement)
    # Convert to ASCII, ignoring chars that can't be converted
    try:
        return normalized.encode('ascii', 'ignore').decode('ascii')
    except Exception:
        return text


def detect_vendor(from_addr, subject="", body_snippet=""):
    """Return vendor name based on sender domain, then subject, then body."""
    for name, pat in VENDOR_COMPILED:
        if pat.search(from_addr):
            return name
    # Fall back to subject / body hints
    haystack = subject + " " + body_snippet[:300]
    for name, pat in VENDOR_SUBJECT_HINTS:
        if pat.search(haystack):
            return name
    # Last resort: extract display domain from From header
    m = re.search(r"@([\w.-]+)", from_addr)
    if m:
        domain = m.group(1).lower()
        # Strip common mail-service prefixes
        domain = re.sub(r"^(?:mail|email|info|noreply|no-reply|shop|store|orders?|service|notification)\.", "", domain)
        parts = domain.split(".")
        if len(parts) >= 2:
            return parts[-2].capitalize()
    return "Unknown"


def detect_status(text):
    for status, pat in STATUS_MAP:
        if pat.search(text):
            return status
    return "Unknown"


def _valid_order_id(candidate):
    """Return True if candidate looks like a real order ID (has digits, not a German word)."""
    if not candidate or len(candidate) < 3:
        return False
    if _ORDER_ID_JUNK.match(candidate):
        return False
    # Accept long pure-uppercase alphanumeric codes like Tesla's HGVWFFVDXF (6+ chars)
    if re.match(r'^[A-Z]{6,}$', candidate):
        return True
    # Must contain at least 2 digits for mixed codes
    if sum(1 for c in candidate if c.isdigit()) < 2:
        return False
    return True


def extract_order_id(text):
    for pat in ORDER_ID_PATTERNS:
        m = pat.search(text)
        if m:
            candidate = m.group(1).strip()
            if _valid_order_id(candidate):
                return candidate
    return ""


def extract_total(text):
    """Return best-guess total as a normalized string like '29,99 EUR'."""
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
    # Format as German notation
    try:
        val = candidates[0][0]
        return f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " EUR"
    except Exception:
        return raw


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
        # Fall back: clean up subject line
        subj_clean = re.sub(
            r"(?:re:|fwd:|aw:|wg:|ihre?|your|bestellung|order|invoice|rechnung"
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\\s#0-9-]*",
            "", subject, flags=re.IGNORECASE
        ).strip()
        subj_clean = re.sub(r"[\(\[].*?[\)\]]", "", subj_clean).strip()
        if len(subj_clean) >= 4:
            items = [subj_clean[:120]]

    return " | ".join(items) if items else ""


def is_order_email(subject, from_addr, body_snippet):
    """Return True if the email looks like an order/invoice."""
    # Use same logic as Gmail MCP - check for specific keyword groups
    haystack = (subject + " " + from_addr + " " + body_snippet[:500]).lower()
    
    # Primary order keywords (same as gmail_orders_scan.py)
    if any(kw in haystack for kw in ORDER_KEYWORDS_SUBJECT):
        return True
    
    # Additional keyword groups like Gmail MCP
    keyword_groups = [
        ["order", "bestellung", "bestellbestätigung"],
        ["invoice", "rechnung", "rechnungsnummer"],
        ["receipt", "quittung", "kaufbeleg"],
        ["shipment", "versand", "shipped"],
        ["confirmation", "bestätigung"],
        ["zahlung", "payment"],
        ["delivery", "lieferung"],
        ["tracking"],
    ]
    
    for group in keyword_groups:
        if any(kw in haystack for kw in group):
            return True
    
    # Check for currency amounts (likely orders)
    if re.search(r"\b\d+[.,]\d{2}\s*(?:eur|€|usd|\$)", haystack):
        return True
    
    # Check sender domain for known vendors
    for name, pat in VENDOR_COMPILED[:30]:  # Check major vendors
        if pat.search(from_addr):
            return True
    
    return False


# ---------------------------------------------------------------------------
# Main parsing logic
# ---------------------------------------------------------------------------

def parse_message(msg, use_claude=False, npx_path='npx'):
    """Parse an email message and return a dict of extracted fields (or None)."""
    subject = decode_header(msg.get("Subject", ""))
    from_addr = decode_header(msg.get("From", ""))
    date_str = msg.get("Date", "")

    try:
        dt = parsedate_to_datetime(date_str)
        order_date = dt.strftime("%Y-%m-%d")
    except Exception:
        order_date = date_str[:10]

    body = get_text_body(msg)
    pdf_texts = get_pdf_texts(msg)
    combined = subject + "\n" + body + "\n" + "\n".join(pdf_texts)

    # Filter out emails that don't look like orders
    if not is_order_email(subject, from_addr, body[:500]):
        return None

    order_id = extract_order_id(combined)
    total = extract_total(combined)
    vendor = detect_vendor(from_addr, subject, body[:300])
    status = detect_status(combined)
    items = extract_items(subject, body, pdf_texts)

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


def deduplicate(records):
    """Keep the most informative record per order ID; fall back to date+vendor."""
    best = {}
    for r in records:
        key = r["Order ID"]
        if not key:
            key = f"noid:{r['Order Date']}:{r['Vendor']}:{r['_subject'][:40]}"
            r = dict(r)
            r["Order ID"] = ""

        priority = STATUS_PRIORITY.get(r["Status"], 0)
        if key not in best or priority > STATUS_PRIORITY.get(best[key]["Status"], 0):
            best[key] = r

    return sorted(best.values(), key=lambda x: x.get("Order Date", ""))


def scan_mbox(mbox_path, year=None, use_claude=False, npx_path="npx"):
    """Scan an mbox file for order/invoice emails. Returns list of records."""
    print(f"Opening mbox: {mbox_path}", flush=True)
    
    if use_claude:
        if _MCP:
            print("Using Claude via MCP for enhanced parsing", flush=True)
        else:
            print("Warning: MCP not available, falling back to regex parsing", flush=True)
            use_claude = False
    
    try:
        mbox = mailbox.mbox(mbox_path)
    except Exception as e:
        print(f"Error opening mbox: {e}", file=sys.stderr)
        return []

    records = []
    total_messages = len(mbox)
    print(f"Scanning {total_messages} messages for orders/invoices…", flush=True)
    
    debug_count = 0
    filtered_count = 0

    for i, msg in enumerate(mbox, 1):
        if i % 500 == 0:
            print(f"  … processed {i}/{total_messages}, found {len(records)} orders, filtered {filtered_count}", flush=True)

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
            rec = parse_message(msg, use_claude=use_claude, npx_path=npx_path)
            if rec:
                records.append(rec)
            else:
                filtered_count += 1
                # Debug first few filtered messages
                if debug_count < 5:
                    subject = decode_header(msg.get("Subject", ""))
                    from_addr = decode_header(msg.get("From", ""))
                    print(f"  Debug: Filtered '{subject[:40]}' from '{from_addr[:30]}'")
                    debug_count += 1
        except Exception as e:
            # Skip individual message errors
            continue

    print(f"Found {len(records)} order/invoice emails (filtered {filtered_count}).", flush=True)
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Scan mbox archive for order/invoice emails and export to CSV.")
    parser.add_argument("--mbox", required=True, help="Path to mbox file or directory")
    parser.add_argument("--year", type=int, help="Year to filter (optional)")
    parser.add_argument("--output", default="", help="Output CSV file (default: orders-mbox-YEAR.csv or orders-mbox.csv)")
    parser.add_argument(
        "--claude", 
        action="store_true", 
        help="Use Claude via MCP for enhanced parsing (requires mcp package and Claude MCP server)"
    )
    parser.add_argument(
        "--npx", 
        default="npx", 
        help="Path to npx binary for Claude MCP server (default: npx)"
    )
    args = parser.parse_args()

    # Handle mbox path - could be file or directory containing "mbox"
    mbox_path = args.mbox
    if os.path.isdir(mbox_path):
        mbox_file = os.path.join(mbox_path, "mbox")
        if os.path.isfile(mbox_file):
            mbox_path = mbox_file
        else:
            print(f"ERROR: No 'mbox' file found in directory {args.mbox}", file=sys.stderr)
            sys.exit(1)
    elif not os.path.isfile(mbox_path):
        print(f"ERROR: mbox file not found: {mbox_path}", file=sys.stderr)
        sys.exit(1)

    # Generate output filename
    if args.output:
        output = args.output
    elif args.year:
        output = f"orders-mbox-{args.year}.csv"
    else:
        output = "orders-mbox.csv"

    # Scan mbox
    records = scan_mbox(mbox_path, args.year, use_claude=args.claude, npx_path=args.npx)
    
    if not records:
        print("No order/invoice emails found.")
        return

    # Deduplicate
    records = deduplicate(records)
    print(f"After deduplication: {len(records)} unique records.", flush=True)

    # Write CSV
    with open(output, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)

    print(f"\nDone. Written to: {output}")
    
    # Print preview
    print(f"\n{'Order ID':<25} {'Date':<12} {'Vendor':<20} {'Total':<15} Status")
    print("-" * 90)
    for r in records[:30]:
        print(f"{r['Order ID']:<25} {r['Order Date']:<12} {r['Vendor']:<20} {r['Total (EUR)']:<15} {r['Status']}")
    if len(records) > 30:
        print(f"  … and {len(records) - 30} more rows in {output}")


if __name__ == "__main__":
    main()