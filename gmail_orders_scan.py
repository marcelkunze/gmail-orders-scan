#!/usr/bin/env python3
"""
Gmail Order/Invoice Scanner
Connects to Gmail via IMAP (app password) or via the Gmail MCP server (OAuth)
and scans emails for orders and invoices from any vendor. Exports to CSV.

Output columns: Order ID;Order Date;Items;Total (EUR);Vendor;Status

IMAP mode (app password):
    python gmail_orders_scan.py --mode imap --email you@gmail.com --password "xxxx xxxx xxxx xxxx"
    python gmail_orders_scan.py --mode imap --email you@gmail.com --password "xxxx xxxx xxxx xxxx" --year 2025 --output orders-2025.csv

MCP mode (Gmail OAuth via @gongrzhe/server-gmail-autoauth-mcp):
    python gmail_orders_scan.py --mode mcp
    python gmail_orders_scan.py --mode mcp --year 2025 --output orders-2025.csv
    python gmail_orders_scan.py --mode mcp --npx /usr/local/bin/npx --year 2025

    Prerequisites: pip install mcp  (and npx + prior OAuth via the MCP server)
"""

import argparse
import csv
import email
import imaplib
import io
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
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

try:
    import asyncio
    import json
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    _MCP = True
except ImportError:
    _MCP = False

try:
    import ollama as _ollama_mod
    _OLLAMA_AVAILABLE = True
except ImportError:
    _OLLAMA_AVAILABLE = False

# Module-level settings; overridden by CLI args in main()
_LLM_ENABLED = True
_LLM_MODEL = "gemma3:4b"
_GROK_API_KEY = os.environ.get("XAI_API_KEY", "")
_GROK_MODEL = "grok-3-mini"

# ---------------------------------------------------------------------------
# Pre-filters: subject keywords and currency detection
# Derived from gold-standard email analysis — only emails matching BOTH
# filters (relevant subject + currency in body) are passed to the LLM.
# ---------------------------------------------------------------------------
_SUBJECT_FILTER_RE = re.compile(
    r"rechnung|invoice|bestellung|bestellbest[a\xe4]tigung|zahlung|payment"
    r"|receipt|quittung|ticket|eintrittskarte|abrechnung|ankauf"
    r"|buchung|reservierung|reservation|booking|gep[a\xe4]ck"
    r"|nachsendeservice|ladekosten|admission|registration"
    r"|subscription|\babo\b|mitgliedschaft"
    r"|\border\b|shipped|shipment|delivery|lieferung|versand"
    r"|confirmation|best[a\xe4]tigung|your purchase|\bkauf\b"
    r"|stromrechnung|gasrechnung|gasabrechnung|transaktion",
    re.IGNORECASE,
)

# Matches any monetary amount: currency symbol or code adjacent to digits
_CURRENCY_RE = re.compile(
    r"(?:EUR|USD|GBP|CHF|JPY|CAD|AUD)[\s\xa0]?[\d,.]|[€$£¥][\s\xa0]?\d|\d[\s\xa0]?(?:EUR|USD|GBP|CHF)",
    re.IGNORECASE,
)

# Detects a reference to an attachment (PDF/invoice file) in the email body.
# When matched, Stage 2 and Stage 3 are relaxed because the amount may only
# appear inside the attached file which the MCP server does not return.
_ATTACHMENT_RE = re.compile(
    r"\battach|\banhang\b|\banlage\b|\bim anhang\b|\bpdf\b|\brechnung.*\.pdf|invoice.*\.pdf"
    r"|\[attachment|\(attachment|see attached|siehe anhang|als anhang",
    re.IGNORECASE,
)

_LLM_SYSTEM = """\
You extract order/invoice data from a German or English email.
Return ONLY a valid JSON object with exactly these keys — no extra text, no markdown:

- "order_id": invoice, order, booking, or reference number (digits/letters/hyphens); "" if absent
- "items": concise description of what was bought/invoiced, max 120 chars.
  Examples: "Tibber Stromrechnung März 2025" | "Amazon: Laptop-Ständer, USB-Hub" |
  "Booking.com: Hotel Lottental 2 Nächte" | "Stadtwerke Jahresabrechnung Strom 2025" |
  "Vodafone Rechnungsbetrag April 2025" | "Luisenpark Mannheim 2x Eintrittskarte"
- "total": the total amount charged. SCAN THE ENTIRE EMAIL for these keywords:
  Gesamtbetrag, Rechnungsbetrag, Betrag, Summe, Total, zu zahlen, zu zahlender Betrag,
  Grand Total, Amount due, charged, Gesamtkosten, Kosten, inkl. MwSt., fällig, Endbetrag,
  Gesamtsumme, Auftragssumme, Zahlbetrag, Ihr Beitrag, Jahresbeitrag, Monatsbeitrag.
  Return the amount with currency, e.g. "12,99 EUR" or "€49,00" or "1.039,00 EUR".
  If a negative/refund amount is the only one present, include it (e.g. "-15,00 EUR").
  Return "" ONLY if absolutely no monetary amount appears anywhere in the email.
- "vendor": short company/sender name, e.g. "Tibber", "Amazon", "Booking.com", "Vodafone"
- "status": exactly one of: Ordered Shipped Delivered Cancelled Returned Invoice Unknown

IMPORTANT: Be aggressive — invoices and order confirmations almost always contain a total.
Search through the full text including headers, footers, and tables.
"""


def _llm_extract(subject: str, body_text: str, from_addr: str, order_date: str) -> dict | None:
    """Call the configured LLM (Grok or Ollama) to extract order fields from an email."""
    if not _LLM_ENABLED:
        return None
    user_msg = (
        f"From: {from_addr}\nDate: {order_date}\nSubject: {subject}\n\nBody:\n"
        + body_text[:4000]
    )
    if _GROK_API_KEY:
        return _grok_extract(user_msg)
    if _OLLAMA_AVAILABLE:
        return _ollama_extract(user_msg)
    return None


def _grok_extract(user_msg: str) -> dict | None:
    """Call the x.ai Grok API to extract order fields. Returns dict or None."""
    import urllib.request
    import urllib.error
    payload = json.dumps({
        "model": _GROK_MODEL,
        "messages": [
            {"role": "system", "content": _LLM_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }).encode()
    req = urllib.request.Request(
        "https://api.x.ai/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_GROK_API_KEY}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        content = data["choices"][0]["message"]["content"]
        result = json.loads(content)
        return result if isinstance(result, dict) else None
    except Exception as exc:
        print(f"  [Grok] extraction failed: {exc}", file=sys.stderr)
        return None


def _ollama_extract(user_msg: str) -> dict | None:
    """Call the local Ollama model to extract order fields. Returns dict or None."""
    try:
        resp = _ollama_mod.chat(
            model=_LLM_MODEL,
            messages=[
                {"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": user_msg},
            ],
            format="json",
            options={"temperature": 0},
        )
        data = json.loads(resp.message.content)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        print(f"  [LLM] extraction failed: {exc}", file=sys.stderr)
        return None

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CSV_FIELDNAMES = ["Order ID", "Order Date", "Items", "Total (EUR)", "Vendor", "Status"]

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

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
    ("Stadtwerke Heidelberg", r"swhd\.de|stadtwerke.heidelberg"),
    ("EWE Go",           r"ewe-go\.|ewego\."),
    ("MAINGAU",          r"maingau\."),
    ("Deutsche Post",    r"deutschepost\.|post\.de"),
    ("Kesenci",          r"kesenci\."),
    ("MLM",              r"mlm-mannheim\.|mlm\.de"),
    ("Luisenpark Mannheim", r"luisenpark\."),
    ("Technik Museum",   r"technikmuseum\."),
    ("Airport Express Drive", r"airportexpressdrive\."),
    ("MuseScore",        r"musescore\."),
    ("Shelly",           r"shelly\.cloud|shelly\.com"),
    ("ELV",              r"elv\.(de|com)"),
    ("IEEE",             r"ieee\.org"),
    ("Spielzeug Meiners", r"meiners\.de|spielzeugmeiners\."),
    ("Fever",            r"feverup\."),
    ("California State Parks", r"parks\.ca\.gov"),
    ("Lufthansa",        r"lufthansa\."),
    ("Oberrhein Messe",  r"oberrheinmesse\."),
    ("Home Depot",       r"homedepot\."),
    ("Marstek",          r"marstek\."),
    ("Mini Power",       r"miniminipower\.|minipower\."),
    ("Kurpfalz Pellets", r"kurpfalz.pellets\."),
    ("Apple",            r"apple\.com"),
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
    ("Stadtwerke Heidelberg", re.compile(r"stadtwerke.heidelberg|swhd\.de|heidelberg.*emobil|emobil.*heidelberg", re.IGNORECASE)),
    ("EWE Go",           re.compile(r"ewe.go|ewego", re.IGNORECASE)),
    ("MAINGAU",          re.compile(r"maingau", re.IGNORECASE)),
    ("Deutsche Post",    re.compile(r"deutsche.post|nachsendeservice", re.IGNORECASE)),
    ("Kesenci",          re.compile(r"kesenci", re.IGNORECASE)),
    ("MLM",              re.compile(r"\bmlm\b", re.IGNORECASE)),
    ("Luisenpark Mannheim", re.compile(r"luisenpark", re.IGNORECASE)),
    ("Technik Museum",   re.compile(r"technik.?museum|sinsheim", re.IGNORECASE)),
    ("Airport Express Drive", re.compile(r"airport.express", re.IGNORECASE)),
    ("MuseScore",        re.compile(r"musescore", re.IGNORECASE)),
    ("Shelly",           re.compile(r"\bshelly\b", re.IGNORECASE)),
    ("ELV",              re.compile(r"\belv\b", re.IGNORECASE)),
    ("IEEE",             re.compile(r"\bieee\b", re.IGNORECASE)),
    ("Spielzeug Meiners", re.compile(r"meiners", re.IGNORECASE)),
    ("Fever",            re.compile(r"\bfever\b", re.IGNORECASE)),
    ("Marstek",          re.compile(r"marstek", re.IGNORECASE)),
    ("Mini Power",       re.compile(r"minipower|mini.power", re.IGNORECASE)),
    ("Kurpfalz Pellets", re.compile(r"kurpfalz.pellets", re.IGNORECASE)),
]

# ---------------------------------------------------------------------------
# Regex patterns for extraction
# ---------------------------------------------------------------------------

# Order ID patterns across vendors
# IMPORTANT: captured group must be validated to contain digits (see extract_order_id)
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
# Each pattern must capture a product/article name in group 1.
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


# ---------------------------------------------------------------------------
# Text helpers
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
    return re.sub(r"\s+", " ", text or "").strip()


def to_ascii(text):
    """Convert Unicode text to ASCII, replacing accented chars with closest ASCII equivalents."""
    if not text:
        return text
    # Normalize to decomposed form, then encode to ASCII with ignore
    normalized = unicodedata.normalize('NFKD', text)
    # Replace common German chars before ASCII encoding
    replacements = {
        'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'Ä': 'Ae', 'Ö': 'Oe', 'Ü': 'Ue', 'ß': 'ss'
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


# Noise lines to skip in item extraction
_ITEM_NOISE = re.compile(
    r"^(?:menge|anzahl|qty|quantity|pos\.?|position|summe|preis|price|total|gesamt"
    r"|betrag|versand|shipping|subtotal|zwischensumme|ust|mwst|tax|inkl\.|excl\."
    r"|lieferdatum|delivery date|bestelldatum|order date|datum|date"
    r"|sehr geehrte|dear|hallo|hello|vielen dank|thank you|regards|mit freundlichen"
    r"|copyright|impressum|datenschutz|privacy|agb|terms)",
    re.IGNORECASE,
)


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
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\s#0-9-]*",
            "", subject, flags=re.IGNORECASE
        ).strip()
        subj_clean = re.sub(r"[\(\[].*?[\)\]]", "", subj_clean).strip()
        if len(subj_clean) >= 4:
            items = [subj_clean[:120]]

    return " | ".join(items) if items else ""


def is_order_email(subject, from_addr, body_snippet):
    """Return True if the email looks like an order/invoice."""
    haystack = (subject + " " + from_addr + " " + body_snippet[:500]).lower()
    return any(kw in haystack for kw in ORDER_KEYWORDS_SUBJECT)


# ---------------------------------------------------------------------------
# IMAP fetching
# ---------------------------------------------------------------------------

# Subject keywords used for server-side IMAP SEARCH (OR-combined in batches)
SEARCH_SUBJECTS = [
    "order", "bestellung", "invoice", "rechnung", "receipt", "shipment",
    "versand", "shipped", "lieferung", "delivery", "confirmation",
    "tracking", "payment", "zahlung", "purchase", "quittung",
]


def _imap_search_by_subjects(mail, since, before):
    """
    Use server-side SUBJECT searches to collect matching message numbers.
    Returns a set of message number bytestrings.
    """
    found = set()
    date_criteria = f'SINCE "{since}" BEFORE "{before}"'
    for kw in SEARCH_SUBJECTS:
        # IMAP SEARCH SUBJECT is case-insensitive per RFC 3501
        criteria = f'({date_criteria} SUBJECT "{kw}")'
        try:
            status, data = mail.search(None, criteria)
            if status == "OK" and data[0]:
                found.update(data[0].split())
        except imaplib.IMAP4.error:
            pass
    return found


def fetch_emails_imap(email_addr, app_password, year):
    """Yield raw email bytes for order/invoice emails in the given year."""
    print(f"Connecting to {IMAP_HOST}:{IMAP_PORT} …", flush=True)
    mail = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    mail.login(email_addr, app_password)

    since = f"01-Jan-{year}"
    before = f"01-Jan-{year + 1}"

    # Try All Mail first (covers every folder); fall back to INBOX
    folders_to_check = ['"[Gmail]/All Mail"', "INBOX"]
    seen_ids = set()

    for folder in folders_to_check:
        try:
            status, _ = mail.select(folder, readonly=True)
            if status != "OK":
                print(f"  Skipping {folder} (select failed)", flush=True)
                continue
        except imaplib.IMAP4.error as e:
            print(f"  Skipping {folder}: {e}", flush=True)
            continue

        print(f"  Server-side subject search in {folder} for {year} …", flush=True)
        msg_nums = _imap_search_by_subjects(mail, since, before)
        print(f"  → {len(msg_nums)} candidate messages matched", flush=True)

        if not msg_nums:
            continue

        for i, num in enumerate(sorted(msg_nums, key=int), 1):
            if i % 100 == 0:
                print(f"  … fetched {i}/{len(msg_nums)}", flush=True)

            status, full_data = mail.fetch(num, "(RFC822)")
            if status != "OK" or not full_data or not full_data[0]:
                continue
            raw_bytes = full_data[0][1]

            # Deduplicate via Message-ID
            try:
                hdr = email.message_from_bytes(raw_bytes[:2048])
                msg_id = hdr.get("Message-ID", "")
            except Exception:
                msg_id = ""
            key = msg_id or str(num)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            yield raw_bytes

        # All Mail covers everything; no need to also scan INBOX
        if folder == '"[Gmail]/All Mail"' and seen_ids:
            break

    mail.logout()


# ---------------------------------------------------------------------------
# MCP / Gmail OAuth integration
# ---------------------------------------------------------------------------

MCP_NPX_PACKAGE = "@gongrzhe/server-gmail-autoauth-mcp"

# Gmail search keyword groups (each run as a separate query, results deduplicated)
_MCP_KEYWORD_GROUPS = [
    "order OR bestellung OR bestellbestätigung",
    "invoice OR rechnung OR rechnungsnummer",
    "receipt OR quittung OR kaufbeleg",
    "shipment OR versand OR shipped",
    "confirmation OR bestätigung",
    "zahlung OR payment",
    "delivery OR lieferung",
    "tracking",
    # Utility bills
    "stromrechnung OR gasrechnung OR abrechnung",
    # Travel / accommodation
    "hotel OR booking OR reservation OR buchung",
    "ticket OR eintrittskarte OR flug",
    # Services
    "abo OR subscription OR mitgliedschaft",
]


def _mcp_date_range(year):
    """Return Gmail date filter string for a given year."""
    return f"after:{year - 1}/12/31 before:{year + 1}/01/01"


def _mcp_month_ranges(year):
    """Return list of (label, date_filter) tuples, one per month of the given year."""
    ranges = []
    for month in range(1, 13):
        # Gmail date filter: after:YYYY/MM/DD before:YYYY/MM/DD (exclusive)
        after_y, after_m, after_d = (year, month - 1, 31) if month > 1 else (year - 1, 12, 31)
        if month == 12:
            before_y, before_m, before_d = year + 1, 1, 1
        else:
            before_y, before_m, before_d = year, month + 1, 1
        label = f"{year}-{month:02d}"
        date_filter = f"after:{after_y}/{after_m:02d}/{after_d} before:{before_y}/{before_m:02d}/{before_d}"
        ranges.append((label, date_filter))
    return ranges


def _parse_mcp_email_text(email_text):
    """Parse the header block returned by MCP read_email into component fields."""
    lines = email_text.splitlines()
    subject = ""
    from_addr = ""
    date_str = ""
    body_start = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("Subject:"):
            subject = line[len("Subject:"):].strip()
        elif line.startswith("From:"):
            from_addr = line[len("From:"):].strip()
        elif line.startswith("Date:"):
            date_str = line[len("Date:"):].strip()
        elif line.strip() == "" and i < 15:
            body_start = i + 1
            break
    body = "\n".join(lines[body_start:])
    # Remove the HTML-format notice that the MCP server inserts
    body = re.sub(r"\[Note: This email is HTML-formatted[^\]]*\]\s*", "", body)
    return {"subject": subject, "from_addr": from_addr, "date_str": date_str, "body": body}


# Matches lines like:  - Rechnung.pdf (application/pdf, 245 KB, ID: ANGjdJ9abc...)
# from the enhanced attachment display in read_email responses.
_PDF_ATT_RE = re.compile(
    r"^-\s+(\S+\.pdf)\s+\([^)]*ID:\s+([A-Za-z0-9_\-]+)",
    re.IGNORECASE | re.MULTILINE,
)


async def _mcp_extract_pdf_text(session, message_id: str, email_text: str) -> str:
    """Download PDF attachments listed in the email text and return extracted text.

    Only runs when pdfminer is available. Returns empty string on failure or
    when there are no PDF attachments.
    """
    if not _PDFMINER:
        return ""
    matches = _PDF_ATT_RE.findall(email_text)
    if not matches:
        return ""
    tmpdir = tempfile.mkdtemp(prefix="gmail_pdf_")
    texts = []
    try:
        for filename, att_id in matches:
            try:
                await session.call_tool(
                    "download_attachment",
                    {
                        "messageId": message_id,
                        "attachmentId": att_id,
                        "savePath": tmpdir,
                        "filename": filename,
                    },
                )
                pdf_path = os.path.join(tmpdir, filename)
                if os.path.exists(pdf_path):
                    with open(pdf_path, "rb") as fh:
                        pdf_text = _pdf_extract_text(io.BytesIO(fh.read()))
                    if pdf_text and pdf_text.strip():
                        texts.append(pdf_text[:4000])
            except Exception as exc:
                print(f"  [PDF] download/extract failed for {filename}: {exc}", file=sys.stderr)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return "\n\n".join(texts)


async def _mcp_fetch_emails_async(year, npx_path):
    """Connect to Gmail MCP server via stdio and return list of email text strings."""
    server_params = StdioServerParameters(
        command=npx_path,
        args=["-y", MCP_NPX_PACKAGE],
        env=None,
    )
    found_ids = {}  # id -> metadata dict

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # Search month-by-month so each query fits within the server's result cap
            month_ranges = _mcp_month_ranges(year)
            for month_label, date_filter in month_ranges:
                for keywords in _MCP_KEYWORD_GROUPS:
                    query = f"{date_filter} ({keywords})"
                    print(f"  MCP search [{month_label}]: ({keywords})", flush=True)
                    try:
                        result = await session.call_tool(
                            "search_emails",
                            {"query": query, "max_results": 500},
                        )
                        raw = result.content[0].text if result.content else ""
                        if not raw.strip():
                            continue
                        try:
                            data = json.loads(raw)
                            email_list = data if isinstance(data, list) else data.get("emails", [])
                            for em in email_list:
                                eid = em.get("id", "")
                                if eid and eid not in found_ids:
                                    found_ids[eid] = em
                        except json.JSONDecodeError:
                            for block in re.split(r"\n\n+", raw.strip()):
                                m = re.search(r"^ID:\s*(\S+)", block, re.MULTILINE)
                                if m:
                                    eid = m.group(1)
                                    if eid not in found_ids:
                                        found_ids[eid] = {"id": eid}
                    except Exception as exc:
                        print(f"  Warning: search failed ({keywords}): {exc}", flush=True)

            total = len(found_ids)
            print(f"\n  Found {total} unique candidate emails. Reading …", flush=True)

            emails_out = []
            for i, eid in enumerate(found_ids, 1):
                if i % 50 == 0:
                    print(f"  … read {i}/{total}", flush=True)
                try:
                    result = await session.call_tool("read_email", {"messageId": eid})
                    text = result.content[0].text if result.content else ""
                    if text:
                        # Download and extract any PDF attachments referenced in the
                        # email; append extracted text so the parser can find totals.
                        pdf_text = await _mcp_extract_pdf_text(session, eid, text)
                        if pdf_text:
                            text += "\n\n[PDF Attachment Text]\n" + pdf_text
                        emails_out.append(text)
                except Exception as exc:
                    print(f"  Warning: could not read {eid}: {exc}", flush=True)

            return emails_out


def fetch_emails_mcp(year, npx_path="npx"):
    """Fetch order emails via Gmail MCP server. Returns list of email text strings."""
    if not _MCP:
        print("ERROR: 'mcp' package not installed. Run: pip install mcp", file=sys.stderr)
        sys.exit(1)
    return asyncio.run(_mcp_fetch_emails_async(year, npx_path))


# ---------------------------------------------------------------------------
# Vendor-specific item synthesis (produces gold-standard quality descriptions)
# ---------------------------------------------------------------------------

# German month names used for utility-bill descriptions
_DE_MONTHS = [
    "Januar", "Februar", "März", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Dezember",
]


def _month_name_de(date_str):
    """Return German month name for a YYYY-MM-DD date string, or empty string."""
    try:
        m = int(date_str[5:7])
        return _DE_MONTHS[m - 1]
    except Exception:
        return ""


def _year_of(date_str):
    """Return year integer from YYYY-MM-DD string."""
    try:
        return int(date_str[:4])
    except Exception:
        return 0


# Map from vendor name to a synthesis function:
#   fn(vendor, subject, order_id, order_date, body_text) -> str | None
# Return None to fall through to generic extraction.
_VENDOR_SYNTHESIZERS = {}


def _reg(vendor_name):
    """Decorator to register a vendor synthesizer."""
    def decorator(fn):
        _VENDOR_SYNTHESIZERS[vendor_name] = fn
        return fn
    return decorator


@_reg("Tibber")
def _synth_tibber(vendor, subject, order_id, order_date, body):
    month = _month_name_de(order_date)
    year = _year_of(order_date)
    if month and year:
        return f"Tibber Stromrechnung {month} {year}"
    return None


@_reg("Stadtwerke Heidelberg")
def _synth_swhd(vendor, subject, order_id, order_date, body):
    month = _month_name_de(order_date)
    year = _year_of(order_date)
    label = "EMOBIL Abrechnung"
    if re.search(r"emobil|elektromobilit", subject + body, re.IGNORECASE):
        label = "EMOBIL-Rechnung"
    if month and year:
        return f"Stadtwerke Heidelberg {label} {month} {year}"
    return f"Stadtwerke Heidelberg {label}"


@_reg("EWE Go")
def _synth_ewego(vendor, subject, order_id, order_date, body):
    month = _month_name_de(order_date)
    year = _year_of(order_date)
    label = "Stromrechnung"
    if month and year:
        return f"EWE Go {label} {month} {year} (Betrag nur in PDF)"
    return "EWE Go Stromrechnung (Betrag nur in PDF)"


@_reg("MAINGAU")
def _synth_maingau(vendor, subject, order_id, order_date, body):
    # Try to identify gas vs electricity from subject
    if re.search(r"gas", subject, re.IGNORECASE):
        return "MAINGAU Gasrechnung"
    if re.search(r"strom", subject, re.IGNORECASE):
        return "MAINGAU Stromrechnung"
    return "MAINGAU Rechnung"


@_reg("Vodafone")
def _synth_vodafone(vendor, subject, order_id, order_date, body):
    # Check if it's an invoice or an order confirmation
    if re.search(r"rechnung|invoice|bill", subject, re.IGNORECASE):
        return "Vodafone Rechnungsbetrag"
    if re.search(r"bestellung|order|bestätigung", subject, re.IGNORECASE):
        cnum = re.search(r"\b(\d{8,12})\b", subject + "\n" + body[:500])
        if cnum:
            return f"Vodafone Bestellbestätigung Kundennummer {cnum.group(1)}"
        return "Vodafone Bestellbestätigung"
    return None


@_reg("EnBW")
def _synth_enbw(vendor, subject, order_id, order_date, body):
    if re.search(r"mobility", subject, re.IGNORECASE):
        return "EnBW mobility+ Ladekosten"
    return "EnBW Rechnung"


@_reg("Deutsche Post")
def _synth_deutschepost(vendor, subject, order_id, order_date, body):
    if re.search(r"nachsende", subject + body[:200], re.IGNORECASE):
        return "Deutsche Post Nachsendeservice/Briefmarken"
    return None


@_reg("Amazon")
def _synth_amazon(vendor, subject, order_id, order_date, body):
    # Amazon: prefer item extraction from body — return None to fall through
    return None


@_reg("Tesla")
def _synth_tesla(vendor, subject, order_id, order_date, body):
    # Try to extract the product from the subject/body
    # Common pattern: "Ihre Tesla Bestellung: Model Y …"
    m = re.search(r"(?:Bestellung|order)[:\s#]+([A-Z0-9]+)[^\n]*\n(.*?)(?:\n|$)", subject + "\n" + body[:800], re.IGNORECASE)
    if m:
        product_line = m.group(2).strip()
        if len(product_line) > 10:
            return f"Tesla Bestellung: {product_line[:120]}"
    return None


@_reg("Booking.com")
def _synth_booking(vendor, subject, order_id, order_date, body):
    # Extract hotel/property name and stay info from subject
    # Subject examples: "Booking confirmation – Hotel Name (2 nights)"
    m = re.search(r"(?:confirmation|bestätigung|confirmed)[^\n–-]*[–\-]\s*([^\n(]{5,80})", subject, re.IGNORECASE)
    if m:
        hotel = m.group(1).strip().rstrip(".")
        return f"{hotel}"
    return None


@_reg("Lufthansa")
def _synth_lufthansa(vendor, subject, order_id, order_date, body):
    if re.search(r"gepäck|baggage|additional", subject + body[:300], re.IGNORECASE):
        m = re.search(r"([A-Z]{3})[- ]([A-Z]{3})", subject + "\n" + body[:500])
        if m:
            return f"Lufthansa Gepäckgebühr {m.group(1)}-{m.group(2)}"
        return "Lufthansa Gepäckgebühr"
    return None


@_reg("United Airlines")
def _synth_united(vendor, subject, order_id, order_date, body):
    if re.search(r"gepäck|baggage|bag", subject + body[:300], re.IGNORECASE):
        return "United Airlines Gepäck/Extras"
    return None


@_reg("buyZOXS")
def _synth_buyzoxs(vendor, subject, order_id, order_date, body):
    if order_id:
        return f"buyZOXS Ankauf #{order_id}"
    return "buyZOXS Ankauf"


@_reg("MLM")
def _synth_mlm(vendor, subject, order_id, order_date, body):
    if order_id:
        return f"MLM Ticket-Bestellung #{order_id}"
    # Try to get a number from the subject
    m = re.search(r"#?(\d{4,6})", subject)
    if m:
        return f"MLM Ticket-Bestellung #{m.group(1)}"
    return "MLM Ticket-Bestellung"


@_reg("Kesenci")
def _synth_kesenci(vendor, subject, order_id, order_date, body):
    # Try to extract product name from subject or body
    m = re.search(r"(?:Rechnung-Nr\.|Bestellung)[:\s#]*\S+\s+[-–]\s+(.+)", subject)
    if m:
        return m.group(1).strip()[:120]
    # Try extracting from body
    m = re.search(r"(?:Produktname|Bezeichnung|Artikel)[:\s]+([^\n]{10,100})", body[:2000], re.IGNORECASE)
    if m:
        return m.group(1).strip()[:120]
    return None


@_reg("Apple")
def _synth_apple(vendor, subject, order_id, order_date, body):
    # Apple receipts often have "Your receipt from Apple" with items listed
    m = re.search(r"(?:receipt from Apple\.?\s*\n)(.*?)(?:\n\n|\Z)", subject + "\n" + body[:1000], re.IGNORECASE | re.DOTALL)
    if m:
        line = clean(m.group(1))[:120]
        if len(line) > 5:
            return f"Apple Bestellung: {line}"
    return "Apple Bestellung"


@_reg("Luisenpark Mannheim")
def _synth_luisenpark(vendor, subject, order_id, order_date, body):
    return "Luisenpark Mannheim Eintrittskarte"


@_reg("Technik Museum")
def _synth_technikmuseum(vendor, subject, order_id, order_date, body):
    return "Technik Museum Sinsheim Ticket"


@_reg("Airport Express Drive")
def _synth_aed(vendor, subject, order_id, order_date, body):
    if order_id:
        return f"Airport Express Drive Rechnung #{order_id}"
    return "Airport Express Drive Transfer"


@_reg("MuseScore")
def _synth_musescore(vendor, subject, order_id, order_date, body):
    m = re.search(r"(MuseScore[^\n]{0,60})", subject + "\n" + body[:500], re.IGNORECASE)
    if m:
        return clean(m.group(1))
    return "MuseScore Abonnement"


@_reg("MLM")
def _synth_mlm2(vendor, subject, order_id, order_date, body):  # duplicate guard; first wins
    pass


@_reg("NHMLAC")
def _synth_nhmlac(vendor, subject, order_id, order_date, body):
    return "Admission Natural History Museum (NHM LA)"


@_reg("Fever")
def _synth_fever(vendor, subject, order_id, order_date, body):
    m = re.search(r"(?:Ticket|Eintrittskarte|event)[:\s]+([^\n]{5,80})", body[:500], re.IGNORECASE)
    if m:
        return f"Fever Tickets: {m.group(1).strip()}"
    return "Fever Tickets"


@_reg("California State Parks")
def _synth_caparks(vendor, subject, order_id, order_date, body):
    m = re.search(r"(Hearst Castle[^\n]{0,60})", subject + "\n" + body[:500], re.IGNORECASE)
    if m:
        return clean(m.group(1))
    return "California State Parks Ticket"


@_reg("heizungsdiscount24")
def _synth_hzd(vendor, subject, order_id, order_date, body):
    return "heizungsdiscount24 Bestellung"


@_reg("Hanf.com")
def _synth_hanfcom(vendor, subject, order_id, order_date, body):
    return "Hanf.com Bestellung"


@_reg("IEEE")
def _synth_ieee(vendor, subject, order_id, order_date, body):
    m = re.search(r"(IEEE[^\n]{0,80})", subject, re.IGNORECASE)
    if m:
        return clean(m.group(1))
    return "IEEE Rechnung"


@_reg("Deutsche Post")
def _synth_deutschepost2(vendor, subject, order_id, order_date, body):  # duplicate guard
    pass


def synthesize_items_for_vendor(vendor, subject, order_id, order_date, body_text):
    """
    Return a human-readable Items description for known vendors using
    vendor-specific logic. Falls back to None when no synthesis is available,
    signalling the caller to use generic extraction instead.
    """
    fn = _VENDOR_SYNTHESIZERS.get(vendor)
    if fn:
        result = fn(vendor, subject, order_id, order_date, body_text)
        if result:
            return result
    return None


# Patterns that look like order IDs but are actually company registration numbers
# or tax numbers embedded in email footers (e.g. Stadtwerke HRB 335087)
_COMPANY_REG_BLOCKLIST = re.compile(
    r"\b(?:hrb|hra|hrn|amtsgericht|steuernummer|ust-?id|vat)\b.*?(\d{4,10})",
    re.IGNORECASE | re.DOTALL,
)


def _blocked_company_numbers(text):
    """Return a set of numeric strings that appear as company/tax reg numbers in the text."""
    blocked = set()
    for m in _COMPANY_REG_BLOCKLIST.finditer(text):
        blocked.add(m.group(1))
    return blocked


def parse_mcp_message(email_text):
    """Parse an MCP email text string into a CSV record dict.

    Returns None if the email is filtered out by:
      1. Subject contains no financial keyword
      2. Body contains no currency amount
      3. Neither regex nor LLM could find a total amount
    """
    parsed = _parse_mcp_email_text(email_text)
    subject = parsed["subject"]
    from_addr = parsed["from_addr"]
    date_str = parsed["date_str"]
    body = parsed["body"]

    # --- Stage 1: subject keyword filter ---
    if not _SUBJECT_FILTER_RE.search(subject):
        return None

    try:
        dt = parsedate_to_datetime(date_str)
        order_date = dt.strftime("%Y-%m-%d")
    except Exception:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", date_str)
        order_date = m.group(1) if m else date_str[:10]

    # The MCP server returns HTML bodies — convert to plain text before extracting
    if body.lstrip().startswith("<") or "<!doctype" in body[:200].lower():
        body_text = _html_to_text(body)
    else:
        body_text = body

    # --- Stage 2: currency check in body (or attachment reference) ---
    has_attachment_ref = bool(_ATTACHMENT_RE.search(body_text))
    if not _CURRENCY_RE.search(body_text) and not has_attachment_ref:
        return None

    combined = subject + "\n" + body_text

    # Detect vendor first so we can use it for ID extraction and synthesis
    vendor = detect_vendor(from_addr, subject, body_text[:300])

    # Identify company/tax reg numbers to exclude from order ID extraction
    blocked_nums = _blocked_company_numbers(combined)

    # Extract order ID, rejecting any number that is a known company reg number
    order_id = ""
    for pat in ORDER_ID_PATTERNS:
        m = pat.search(combined)
        if m:
            candidate = m.group(1).strip()
            if _valid_order_id(candidate) and candidate not in blocked_nums:
                order_id = candidate
                break

    total = extract_total(combined)
    status = detect_status(combined)

    # --- Item synthesis: LLM only when needed, then vendor-specific, then generic fallback ---
    # Call LLM only when regex couldn't find a total (or body references an attachment where
    # the amount lives in a PDF).  This keeps the LLM phase to ~invoice-only emails (<100).
    need_llm = _LLM_ENABLED and (not total or has_attachment_ref)
    llm = _llm_extract(subject, body_text, from_addr, order_date) if need_llm else None
    if llm:
        items = llm.get("items", "").strip()
        # Prefer LLM order_id only if pattern matching found nothing
        if not order_id:
            candidate = llm.get("order_id", "").strip()
            if candidate and candidate not in blocked_nums and _valid_order_id(candidate):
                order_id = candidate
        # Prefer LLM total if pattern matching returned nothing
        llm_total = llm.get("total", "").strip()
        if not total and llm_total and llm_total not in ("N/A", "n/a", "-"):
            total = llm_total
        # Prefer LLM vendor if we couldn't detect one
        if vendor in ("Unknown", "") and llm.get("vendor"):
            vendor = llm["vendor"]
        llm_status = llm.get("status", "").strip()
        if llm_status:
            status = llm_status
    else:
        items = synthesize_items_for_vendor(vendor, subject, order_id, order_date, body_text)
        if not items:
            items = extract_items(subject, body_text)
    # Final fallback: clean subject
    if not items:
        items = re.sub(
            r"(?:re:|fwd:|aw:|wg:|ihre?|your|bestellung|order|invoice|rechnung"
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\s#0-9-]*",
            "", subject, flags=re.IGNORECASE,
        ).strip()

    # --- Stage 3: require a total amount (relax if body references an attachment) ---
    if not total and not has_attachment_ref:
        return None

    return {
        "Order ID": order_id or "(no-id)",
        "Order Date": order_date,
        "Items": to_ascii(clean(items))[:300],
        "Total (EUR)": total,
        "Vendor": vendor,
        "Status": status,
        "_from": from_addr,
        "_subject": subject,
    }


# ---------------------------------------------------------------------------
# Main parsing logic
# ---------------------------------------------------------------------------

def parse_message(raw_bytes):
    """Parse a raw email and return a dict of extracted fields (or None)."""
    try:
        msg = email.message_from_bytes(raw_bytes)
    except Exception:
        return None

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

    order_id = extract_order_id(combined)
    total = extract_total(combined)
    vendor = detect_vendor(from_addr, subject, body[:300])
    status = detect_status(combined)
    items = extract_items(subject, body, pdf_texts)

    return {
        "Order ID": order_id or f"(no-id)",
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
    STATUS_PRIORITY = {
        "Cancelled": 10, "Returned": 10, "Refunded": 10,
        "Delivered": 7, "Out for delivery": 5,
        "Shipped": 3, "Ordered": 1, "Unknown": 0,
    }
    best = {}
    for r in records:
        key = r["Order ID"]
        if key == "(no-id)":
            key = f"noid:{r['Order Date']}:{r['Vendor']}:{r['_subject'][:40]}"
            r = dict(r)
            r["Order ID"] = ""

        priority = STATUS_PRIORITY.get(r["Status"], 0)
        if key not in best or priority > STATUS_PRIORITY.get(best[key]["Status"], 0):
            best[key] = r

    return sorted(best.values(), key=lambda x: x.get("Order Date", ""))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Scan Gmail for order/invoice emails and export to CSV.")
    parser.add_argument("--email", default="", help="Gmail address (required for --mode imap)")
    parser.add_argument("--password", default="", help="Google App Password (required for --mode imap)")
    parser.add_argument("--year", type=int, default=2025, help="Year to scan (default: 2025)")
    parser.add_argument("--output", default="", help="Output CSV file (default: orders-gmail-YEAR.csv)")
    parser.add_argument(
        "--mode",
        choices=["imap", "mcp"],
        default="imap",
        help="Fetch mode: 'imap' (app password) or 'mcp' (Gmail OAuth via MCP server, default: imap)",
    )
    parser.add_argument(
        "--npx",
        default="npx",
        help="Path to npx binary used in MCP mode (default: npx)",
    )
    parser.add_argument(
        "--llm-model",
        default="gemma3:4b",
        metavar="MODEL",
        help="Ollama model used for email extraction (default: gemma3:4b). "
             "Requires Ollama running locally. Try 'llama3.1:8b' for better quality.",
    )
    parser.add_argument(
        "--grok-api-key",
        default="",
        metavar="KEY",
        help="x.ai Grok API key. When set, Grok is used instead of Ollama. "
             "Can also be set via the XAI_API_KEY environment variable.",
    )
    parser.add_argument(
        "--grok-model",
        default="grok-3-mini",
        metavar="MODEL",
        help="Grok model name to use (default: grok-3-mini).",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Disable LLM extraction and fall back to pattern-matching only.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        metavar="N",
        help="Number of parallel LLM calls during parsing (default: 4).",
    )
    args = parser.parse_args()

    # Configure LLM globals before parsing begins
    global _LLM_ENABLED, _LLM_MODEL, _GROK_API_KEY, _GROK_MODEL
    _LLM_ENABLED = not args.no_llm
    _LLM_MODEL = args.llm_model
    if args.grok_api_key:
        _GROK_API_KEY = args.grok_api_key
    _GROK_MODEL = args.grok_model
    if _LLM_ENABLED:
        if _GROK_API_KEY:
            print(f"LLM extraction enabled (Grok model: {_GROK_MODEL})", flush=True)
        elif _OLLAMA_AVAILABLE:
            print(f"LLM extraction enabled (model: {_LLM_MODEL})", flush=True)
        else:
            print("Warning: no LLM available (Grok key not set, ollama not installed); "
                  "falling back to pattern matching.", file=sys.stderr)
            _LLM_ENABLED = False

    output = args.output or f"orders-gmail-{args.year}.csv"

    if args.mode == "mcp":
        print(f"Fetching via Gmail MCP server ({MCP_NPX_PACKAGE}) …", flush=True)
        email_texts = fetch_emails_mcp(args.year, args.npx)
        total_emails = len(email_texts)
        concurrency = args.concurrency if _LLM_ENABLED else 1
        print(f"\nFetched {total_emails} order/invoice emails. Parsing (concurrency={concurrency}) …", flush=True)
        done_count = 0
        records_unsorted = []
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            future_to_idx = {pool.submit(parse_mcp_message, text): i for i, text in enumerate(email_texts)}
            for fut in as_completed(future_to_idx):
                done_count += 1
                print(f"  Parsing {done_count}/{total_emails} …", end="\r", flush=True)
                rec = fut.result()
                if rec:
                    records_unsorted.append((future_to_idx[fut], rec))
        # Restore original order
        records = [r for _, r in sorted(records_unsorted)]
        print(f"  Parsed {total_emails}/{total_emails} — done.   ", flush=True)
    else:
        if not args.email or not args.password:
            print("ERROR: --email and --password are required for IMAP mode.", file=sys.stderr)
            sys.exit(1)
        raw_emails = list(fetch_emails_imap(args.email, args.password.replace(" ", ""), args.year))
        print(f"\nFetched {len(raw_emails)} order/invoice emails. Parsing …", flush=True)
        records = []
        for raw in raw_emails:
            rec = parse_message(raw)
            if rec:
                records.append(rec)

    records = deduplicate(records)
    print(f"After deduplication: {len(records)} unique records.", flush=True)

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
