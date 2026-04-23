#!/usr/bin/env python3
"""
Mbox Order/Invoice Scanner
Scans a local mbox file for orders and invoices from any vendor. Exports to CSV.
Same extraction logic (including LLM) as gmail_orders_scan.py.

Output columns: Order ID;Order Date;Items;Total (EUR);Vendor;Status

Usage:
    python mbox_orders_scan.py --mbox Amazon2025.mbox/mbox
    python mbox_orders_scan.py --mbox mymail.mbox --year 2025 --output orders.csv
    python mbox_orders_scan.py --mbox mymail.mbox --llm-model gemma3:4b --concurrency 4
    python mbox_orders_scan.py --mbox mymail.mbox --grok-api-key <key> --grok-model grok-3-mini
"""

import argparse
import csv
import email
import io
import json
import mailbox
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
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

_CURRENCY_RE = re.compile(
    r"(?:EUR|USD|GBP|CHF|JPY|CAD|AUD)[\s\xa0]?[\d,.]|[€$£¥][\s\xa0]?\d|\d[\s\xa0]?(?:EUR|USD|GBP|CHF)",
    re.IGNORECASE,
)

_ATTACHMENT_RE = re.compile(
    r"\battach|\banhang\b|\banlage\b|\bim anhang\b|\bpdf\b|\brechnung.*\.pdf|invoice.*\.pdf"
    r"|\[attachment|\(attachment|see attached|siehe anhang|als anhang",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------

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
    ("Flixbus",         r"flixbus\."),
    ("BahnCard",        r"bahn\.de"),
    ("Lufthansa",       r"lufthansa\."),
    ("Ryanair",         r"ryanair\."),
    ("Eurowings",       r"eurowings\."),
    ("Booking",         r"booking\."),
    ("Expedia",         r"expedia\."),
    ("Lieferando",      r"lieferando\."),
    ("HelloFresh",      r"hellofresh\."),
    ("Tibber",          r"tibber\."),
    ("Vodafone",        r"vodafone\."),
    ("Tesla",           r"tesla\.(com|de)"),
    ("EnBW",            r"enbw\."),
    ("MAINGAU",         r"maingau\."),
    ("GLS",             r"gls-pakete\.|gls-group\."),
    ("buyZOXS",         r"buyzoxs\."),
    ("heizungsdiscount24", r"heizungsdiscount24\."),
    ("Hanf.com",        r"hanf\.com"),
    ("United Airlines", r"united\.com|unitedairlines\."),
    ("AutoCamp",        r"autocamp\."),
    ("Qskinz",          r"qskinz\."),
    ("Walmart",         r"walmart\."),
    ("NHMLAC",          r"nhm\.org|nhmlac\."),
    ("Stadtwerke Heidelberg", r"swhd\.de|stadtwerke.heidelberg"),
    ("EWE Go",          r"ewe-go\.|ewego\."),
    ("Deutsche Post",   r"deutschepost\.|post\.de"),
    ("Kesenci",         r"kesenci\."),
    ("MLM",             r"mlm-mannheim\.|mlm\.de"),
    ("Luisenpark Mannheim", r"luisenpark\."),
    ("Technik Museum",  r"technikmuseum\."),
    ("Airport Express Drive", r"airportexpressdrive\."),
    ("MuseScore",       r"musescore\."),
    ("Shelly",          r"shelly\.cloud|shelly\.com"),
    ("ELV",             r"elv\.(de|com)"),
    ("IEEE",            r"ieee\.org"),
    ("Fever",           r"feverup\."),
    ("California State Parks", r"parks\.ca\.gov"),
    ("Marstek",         r"marstek\."),
    ("Mini Power",      r"miniminipower\.|minipower\."),
    ("Kurpfalz Pellets", r"kurpfalz.pellets\."),
]

VENDOR_COMPILED = [(name, re.compile(pat, re.IGNORECASE)) for name, pat in VENDOR_PATTERNS]

VENDOR_SUBJECT_HINTS = [
    ("Tibber",          re.compile(r"tibber", re.IGNORECASE)),
    ("Vodafone",        re.compile(r"vodafone", re.IGNORECASE)),
    ("Tesla",           re.compile(r"tesla", re.IGNORECASE)),
    ("EnBW",            re.compile(r"enbw", re.IGNORECASE)),
    ("MAINGAU",         re.compile(r"maingau", re.IGNORECASE)),
    ("GLS",             re.compile(r"\bgls\b", re.IGNORECASE)),
    ("DHL",             re.compile(r"\bdhl\b", re.IGNORECASE)),
    ("buyZOXS",         re.compile(r"buyzoxs", re.IGNORECASE)),
    ("heizungsdiscount24", re.compile(r"heizungsdiscount", re.IGNORECASE)),
    ("Hanf.com",        re.compile(r"hanf\.com", re.IGNORECASE)),
    ("United Airlines", re.compile(r"united", re.IGNORECASE)),
    ("Booking.com",     re.compile(r"booking\.com", re.IGNORECASE)),
    ("AutoCamp",        re.compile(r"autocamp", re.IGNORECASE)),
    ("Qskinz",          re.compile(r"qskinz", re.IGNORECASE)),
    ("Apple",           re.compile(r"\bapple\b", re.IGNORECASE)),
    ("Otto",            re.compile(r"\botto\b", re.IGNORECASE)),
    ("Amazon",          re.compile(r"amazon", re.IGNORECASE)),
    ("PayPal",          re.compile(r"paypal", re.IGNORECASE)),
    ("Lufthansa",       re.compile(r"lufthansa", re.IGNORECASE)),
    ("Ryanair",         re.compile(r"ryanair", re.IGNORECASE)),
    ("Eurowings",       re.compile(r"eurowings", re.IGNORECASE)),
    ("Flixbus",         re.compile(r"flixbus", re.IGNORECASE)),
    ("Thalia",          re.compile(r"thalia", re.IGNORECASE)),
    ("Walmart",         re.compile(r"walmart", re.IGNORECASE)),
    ("NHMLAC",          re.compile(r"nhmlac|natural history museum", re.IGNORECASE)),
    ("Stadtwerke Heidelberg", re.compile(r"stadtwerke.heidelberg|swhd\.de|heidelberg.*emobil|emobil.*heidelberg", re.IGNORECASE)),
    ("EWE Go",          re.compile(r"ewe.go|ewego", re.IGNORECASE)),
    ("Deutsche Post",   re.compile(r"deutsche.post|nachsendeservice", re.IGNORECASE)),
    ("Kesenci",         re.compile(r"kesenci", re.IGNORECASE)),
    ("MLM",             re.compile(r"\bmlm\b", re.IGNORECASE)),
    ("Luisenpark Mannheim", re.compile(r"luisenpark", re.IGNORECASE)),
    ("Technik Museum",  re.compile(r"technik.?museum|sinsheim", re.IGNORECASE)),
    ("Airport Express Drive", re.compile(r"airport.express", re.IGNORECASE)),
    ("MuseScore",       re.compile(r"musescore", re.IGNORECASE)),
    ("Shelly",          re.compile(r"\bshelly\b", re.IGNORECASE)),
    ("ELV",             re.compile(r"\belv\b", re.IGNORECASE)),
    ("IEEE",            re.compile(r"\bieee\b", re.IGNORECASE)),
    ("Fever",           re.compile(r"\bfever\b", re.IGNORECASE)),
    ("Marstek",         re.compile(r"marstek", re.IGNORECASE)),
    ("Mini Power",      re.compile(r"minipower|mini.power", re.IGNORECASE)),
    ("Kurpfalz Pellets", re.compile(r"kurpfalz.pellets", re.IGNORECASE)),
]

ORDER_ID_PATTERNS = [
    re.compile(r"\b(\d{3}-\d{7}-\d{7})\b"),
    re.compile(r"(?:order\s*(?:id|no\.?|number|#|:)\s*)([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:bestellnummer|bestell-?nr\.?)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:invoice\s*(?:no\.?|number|#|:)\s*)([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:rechnungsnummer|rechnungs-?nr\.?)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"(?:auftrags-?nr\.?|auftragsnummer)[:\s#]*([A-Z]{0,6}[0-9][A-Z0-9\-]{2,28})", re.IGNORECASE),
    re.compile(r"\bNr\.?\s+([A-Z]{0,4}[0-9][A-Z0-9\-]{2,28})\b", re.IGNORECASE),
    re.compile(r"#([A-Z]{0,4}[0-9][A-Z0-9]{2,28})\b"),
    re.compile(r"(?:bestellung|order)\s*#([A-Z]{6,20})\b"),
    re.compile(r"#([A-Z]{6,20})\b"),
    re.compile(r"(?:article\s*number|artikelnummer)[:\s]*([0-9]{10,13})", re.IGNORECASE),
    re.compile(r"(?:your\s+order|confirmation)\D{0,20}\b([0-9]{6,12})\b", re.IGNORECASE),
]

_ORDER_ID_JUNK = re.compile(
    r"^(?:sehr|geliefert|versandt|erhalten|findest|sdatum|noch|artikel|herunterladen|"
    r"sadresse|finden|guten|liegt|snummer|none|null)$",
    re.IGNORECASE,
)

_ANY_CCY = r"(?:EUR|€|USD|US\$|\$|GBP|£|CHF)"
# All patterns: group(1) = numeric amount string; currency detected from m.group(0)
TOTAL_PATTERNS = [
    # keyword … [ccy] amount [ccy]
    re.compile(r"(?:gesamt(?:betrag)?|total|summe|betrag|amount|grand\s*total)[:\s]*" + _ANY_CCY + r"?[\s\xa0]*([\d.,]+)[\s\xa0]*" + _ANY_CCY + r"?", re.IGNORECASE),
    # ccy amount … keyword
    re.compile(r"(?:" + _ANY_CCY + r")[\s\xa0]*([\d.,]+)[\s\xa0]*(?:gesamt|total)", re.IGNORECASE),
    # amount EUR/€ end-of-line
    re.compile(r"([\d.,]+)[\s\xa0]*(?:EUR|€)\s*$", re.MULTILINE),
    # amount USD/$ end-of-line
    re.compile(r"([\d.,]+)[\s\xa0]*(?:USD|US\$|\$)\s*$", re.MULTILINE),
    # EUR/€ amount (e.g. € 49,00 or EUR 1.234,56)
    re.compile(r"(?:EUR|€)[\s\xa0]*([\d][\d,.]*[.,]\d{2})\b"),
    # USD/$ amount  (e.g. $3,788.88 or USD 329.95)
    re.compile(r"(?:USD|US\$|\$)[\s\xa0]*([\d][\d,.]*[.,]\d{2})\b"),
    # GBP/£ amount
    re.compile(r"(?:GBP|£)[\s\xa0]*([\d][\d,.]*[.,]\d{2})\b"),
]

ITEM_PATTERNS = [
    re.compile(r"(?:artikel|item|product|produkt|description|bezeichnung|name|title)[:\s]+([^\n;|]{10,120})", re.IGNORECASE),
    re.compile(r"^\s*\d+\s*[x×]\s+([A-ZÄÖÜ][^\n;|]{5,100})", re.MULTILINE),
    re.compile(r"(?:you ordered|you purchased|ordered item|bestellung enthält|gekauft)[:\s]+([^\n;|]{5,100})", re.IGNORECASE),
    re.compile(r"^\s*\d{4}[-\u2013]\d{4}\s*\|?\s*([A-ZÄÖÜ][^\n;]{8,120})\s*$", re.MULTILINE),
    re.compile(r"^\s*\d{4}[-\u2013]\d{4}\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./()]{8,100})", re.MULTILINE),
    re.compile(r"\|\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./()]{10,100})\s*(?:$|\n)", re.MULTILINE),
    re.compile(r"^([A-ZÄÖÜ][A-Za-zÄÖÜäöüß0-9 \-,./]{8,80})\s+(?:€|EUR|\d+[,.]\d{2})", re.MULTILINE),
]

STATUS_MAP = [
    ("Cancelled",        re.compile(r"storniert|cancelled|canceled|abgebrochen", re.IGNORECASE)),
    ("Returned",         re.compile(r"zurückgegeben|returned|retoure", re.IGNORECASE)),
    ("Refunded",         re.compile(r"erstattet|refunded|gutschrift", re.IGNORECASE)),
    ("Delivered",        re.compile(r"geliefert|zugestellt|delivered|angekommen", re.IGNORECASE)),
    ("Out for delivery", re.compile(r"wird\s+geliefert|out for delivery|unterwegs", re.IGNORECASE)),
    ("Shipped",          re.compile(r"versandt|shipped|versendet|on its way", re.IGNORECASE)),
    ("Ordered",          re.compile(r"bestellt|ordered|order confirmed|bestellbestätigung|order\s+confirmation", re.IGNORECASE)),
]

_COMPANY_REG_BLOCKLIST = re.compile(
    r"\b(?:hrb|hra|hrn|amtsgericht|steuernummer|ust-?id|vat)\b.*?(\d{4,10})",
    re.IGNORECASE | re.DOTALL,
)

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def decode_header(header_val):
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
    if _BS4:
        soup = BeautifulSoup(html_bytes_or_str, "lxml")
        for tag in soup.find_all(["br", "tr", "p", "div", "li", "td", "th"]):
            tag.insert_before("\n")
        return soup.get_text(separator=" ", strip=True)
    if isinstance(html_bytes_or_str, bytes):
        html_bytes_or_str = html_bytes_or_str.decode("utf-8", errors="replace")
    return re.sub(r"<[^>]+>", " ", html_bytes_or_str)


def get_pdf_texts(msg):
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
    if not text:
        return text
    normalized = unicodedata.normalize("NFKD", text)
    for char, replacement in [("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")]:
        normalized = normalized.replace(char, replacement)
    try:
        return normalized.encode("ascii", "ignore").decode("ascii")
    except Exception:
        return text


def detect_vendor(from_addr, subject="", body_snippet=""):
    for name, pat in VENDOR_COMPILED:
        if pat.search(from_addr):
            return name
    haystack = subject + " " + body_snippet[:300]
    for name, pat in VENDOR_SUBJECT_HINTS:
        if pat.search(haystack):
            return name
    m = re.search(r"@([\w.-]+)", from_addr)
    if m:
        domain = m.group(1).lower()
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
    if not candidate or len(candidate) < 3:
        return False
    if _ORDER_ID_JUNK.match(candidate):
        return False
    if re.match(r"^[A-Z]{6,}$", candidate):
        return True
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


def _detect_currency(m):
    """Detect currency from the full match text."""
    text = m.group(0)
    if re.search(r'USD|US\$|\$', text):
        return 'USD'
    if re.search(r'GBP|£', text):
        return 'GBP'
    if re.search(r'CHF', text):
        return 'CHF'
    return 'EUR'


def extract_total(text):
    candidates = []
    for pat in TOTAL_PATTERNS:
        for m in pat.finditer(text):
            raw = m.group(1)
            if not raw:
                continue
            raw = raw.replace(" ", "")
            try:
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
                    ccy = _detect_currency(m)
                    candidates.append((val, ccy))
            except ValueError:
                pass
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    val, ccy = candidates[0]
    formatted = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{formatted} {ccy}"


_ITEM_NOISE = re.compile(
    r"^(?:menge|anzahl|qty|quantity|pos\.?|position|summe|preis|price|total|gesamt"
    r"|betrag|versand|shipping|subtotal|zwischensumme|ust|mwst|tax|inkl\.|excl\."
    r"|lieferdatum|delivery date|bestelldatum|order date|datum|date"
    r"|sehr geehrte|dear|hallo|hello|vielen dank|thank you|regards|mit freundlichen"
    r"|copyright|impressum|datenschutz|privacy|agb|terms)",
    re.IGNORECASE,
)


def extract_items(subject, body, pdf_texts=None):
    sources = [body]
    if pdf_texts:
        sources.extend(pdf_texts)
    items = []
    seen = set()
    for src in sources:
        for pat in ITEM_PATTERNS:
            for m in pat.finditer(src[:6000]):
                item = clean(m.group(1))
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
        subj_clean = re.sub(
            r"(?:re:|fwd:|aw:|wg:|ihre?|your|bestellung|order|invoice|rechnung"
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\s#0-9-]*",
            "", subject, flags=re.IGNORECASE,
        ).strip()
        subj_clean = re.sub(r"[\(\[].*?[\)\]]", "", subj_clean).strip()
        if len(subj_clean) >= 4:
            items = [subj_clean[:120]]
    return " | ".join(items) if items else ""


# ---------------------------------------------------------------------------
# Vendor-specific item synthesis
# ---------------------------------------------------------------------------

_DE_MONTHS = [
    "Januar", "Februar", "März", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Dezember",
]


def _month_name_de(date_str):
    try:
        return _DE_MONTHS[int(date_str[5:7]) - 1]
    except Exception:
        return ""


def _year_of(date_str):
    try:
        return int(date_str[:4])
    except Exception:
        return 0


_VENDOR_SYNTHESIZERS = {}


def _reg(vendor_name):
    def decorator(fn):
        _VENDOR_SYNTHESIZERS[vendor_name] = fn
        return fn
    return decorator


@_reg("Tibber")
def _synth_tibber(vendor, subject, order_id, order_date, body):
    month, year = _month_name_de(order_date), _year_of(order_date)
    return f"Tibber Stromrechnung {month} {year}" if month and year else None


@_reg("Stadtwerke Heidelberg")
def _synth_swhd(vendor, subject, order_id, order_date, body):
    month, year = _month_name_de(order_date), _year_of(order_date)
    label = "EMOBIL-Rechnung" if re.search(r"emobil|elektromobilit", subject + body, re.IGNORECASE) else "EMOBIL Abrechnung"
    return f"Stadtwerke Heidelberg {label} {month} {year}" if month and year else f"Stadtwerke Heidelberg {label}"


@_reg("EWE Go")
def _synth_ewego(vendor, subject, order_id, order_date, body):
    month, year = _month_name_de(order_date), _year_of(order_date)
    return f"EWE Go Stromrechnung {month} {year} (Betrag nur in PDF)" if month and year else "EWE Go Stromrechnung (Betrag nur in PDF)"


@_reg("MAINGAU")
def _synth_maingau(vendor, subject, order_id, order_date, body):
    if re.search(r"gas", subject, re.IGNORECASE):
        return "MAINGAU Gasrechnung"
    if re.search(r"strom", subject, re.IGNORECASE):
        return "MAINGAU Stromrechnung"
    return "MAINGAU Rechnung"


@_reg("Vodafone")
def _synth_vodafone(vendor, subject, order_id, order_date, body):
    if re.search(r"rechnung|invoice|bill", subject, re.IGNORECASE):
        return "Vodafone Rechnungsbetrag"
    if re.search(r"bestellung|order|bestätigung", subject, re.IGNORECASE):
        cnum = re.search(r"\b(\d{8,12})\b", subject + "\n" + body[:500])
        return f"Vodafone Bestellbestätigung Kundennummer {cnum.group(1)}" if cnum else "Vodafone Bestellbestätigung"
    return None


@_reg("EnBW")
def _synth_enbw(vendor, subject, order_id, order_date, body):
    return "EnBW mobility+ Ladekosten" if re.search(r"mobility", subject, re.IGNORECASE) else "EnBW Rechnung"


@_reg("Deutsche Post")
def _synth_deutschepost(vendor, subject, order_id, order_date, body):
    if re.search(r"nachsende", subject + body[:200], re.IGNORECASE):
        return "Deutsche Post Nachsendeservice/Briefmarken"
    return None


@_reg("Amazon")
def _synth_amazon(vendor, subject, order_id, order_date, body):
    return None


@_reg("Tesla")
def _synth_tesla(vendor, subject, order_id, order_date, body):
    m = re.search(r"(?:Bestellung|order)[:\s#]+([A-Z0-9]+)[^\n]*\n(.*?)(?:\n|$)", subject + "\n" + body[:800], re.IGNORECASE)
    if m and len(m.group(2).strip()) > 10:
        return f"Tesla Bestellung: {m.group(2).strip()[:120]}"
    return None


@_reg("Booking.com")
def _synth_booking(vendor, subject, order_id, order_date, body):
    m = re.search(r"(?:confirmation|bestätigung|confirmed)[^\n–-]*[–\-]\s*([^\n(]{5,80})", subject, re.IGNORECASE)
    return m.group(1).strip().rstrip(".") if m else None


@_reg("Lufthansa")
def _synth_lufthansa(vendor, subject, order_id, order_date, body):
    if re.search(r"gepäck|baggage|additional", subject + body[:300], re.IGNORECASE):
        m = re.search(r"([A-Z]{3})[- ]([A-Z]{3})", subject + "\n" + body[:500])
        return f"Lufthansa Gepäckgebühr {m.group(1)}-{m.group(2)}" if m else "Lufthansa Gepäckgebühr"
    return None


@_reg("United Airlines")
def _synth_united(vendor, subject, order_id, order_date, body):
    return "United Airlines Gepäck/Extras" if re.search(r"gepäck|baggage|bag", subject + body[:300], re.IGNORECASE) else None


@_reg("buyZOXS")
def _synth_buyzoxs(vendor, subject, order_id, order_date, body):
    return f"buyZOXS Ankauf #{order_id}" if order_id else "buyZOXS Ankauf"


@_reg("MLM")
def _synth_mlm(vendor, subject, order_id, order_date, body):
    if order_id:
        return f"MLM Ticket-Bestellung #{order_id}"
    m = re.search(r"#?(\d{4,6})", subject)
    return f"MLM Ticket-Bestellung #{m.group(1)}" if m else "MLM Ticket-Bestellung"


@_reg("Kesenci")
def _synth_kesenci(vendor, subject, order_id, order_date, body):
    m = re.search(r"(?:Rechnung-Nr\.|Bestellung)[:\s#]*\S+\s+[-–]\s+(.+)", subject)
    if m:
        return m.group(1).strip()[:120]
    m = re.search(r"(?:Produktname|Bezeichnung|Artikel)[:\s]+([^\n]{10,100})", body[:2000], re.IGNORECASE)
    return m.group(1).strip()[:120] if m else None


@_reg("Apple")
def _synth_apple(vendor, subject, order_id, order_date, body):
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
    return f"Airport Express Drive Rechnung #{order_id}" if order_id else "Airport Express Drive Transfer"


@_reg("MuseScore")
def _synth_musescore(vendor, subject, order_id, order_date, body):
    m = re.search(r"(MuseScore[^\n]{0,60})", subject + "\n" + body[:500], re.IGNORECASE)
    return clean(m.group(1)) if m else "MuseScore Abonnement"


@_reg("NHMLAC")
def _synth_nhmlac(vendor, subject, order_id, order_date, body):
    return "Admission Natural History Museum (NHM LA)"


@_reg("Fever")
def _synth_fever(vendor, subject, order_id, order_date, body):
    m = re.search(r"(?:Ticket|Eintrittskarte|event)[:\s]+([^\n]{5,80})", body[:500], re.IGNORECASE)
    return f"Fever Tickets: {m.group(1).strip()}" if m else "Fever Tickets"


@_reg("California State Parks")
def _synth_caparks(vendor, subject, order_id, order_date, body):
    m = re.search(r"(Hearst Castle[^\n]{0,60})", subject + "\n" + body[:500], re.IGNORECASE)
    return clean(m.group(1)) if m else "California State Parks Ticket"


@_reg("heizungsdiscount24")
def _synth_hzd(vendor, subject, order_id, order_date, body):
    return "heizungsdiscount24 Bestellung"


@_reg("Hanf.com")
def _synth_hanfcom(vendor, subject, order_id, order_date, body):
    return "Hanf.com Bestellung"


@_reg("IEEE")
def _synth_ieee(vendor, subject, order_id, order_date, body):
    m = re.search(r"(IEEE[^\n]{0,80})", subject, re.IGNORECASE)
    return clean(m.group(1)) if m else "IEEE Rechnung"


def synthesize_items_for_vendor(vendor, subject, order_id, order_date, body_text):
    fn = _VENDOR_SYNTHESIZERS.get(vendor)
    if fn:
        result = fn(vendor, subject, order_id, order_date, body_text)
        if result:
            return result
    return None


# ---------------------------------------------------------------------------
# Mbox fetching
# ---------------------------------------------------------------------------

def fetch_emails_mbox(mbox_path, year=None):
    """Yield raw email bytes from a local mbox file, optionally filtered by year."""
    # Support both a bare mbox file and a .mbox directory containing 'mbox'
    if os.path.isdir(mbox_path):
        candidate = os.path.join(mbox_path, "mbox")
        if os.path.isfile(candidate):
            mbox_path = candidate
        else:
            print(f"ERROR: No 'mbox' file found in directory: {mbox_path}", file=sys.stderr)
            sys.exit(1)

    try:
        mbox = mailbox.mbox(mbox_path, create=False)
    except Exception as exc:
        print(f"ERROR: could not open mbox '{mbox_path}': {exc}", file=sys.stderr)
        sys.exit(1)

    total = len(mbox)
    print(f"  Opened mbox: {mbox_path} ({total} messages)", flush=True)

    emitted = 0
    for i, msg in enumerate(mbox, 1):
        if i % 100 == 0:
            print(f"  … read {i}/{total}", flush=True)

        if year:
            date_str = msg.get("Date", "")
            try:
                dt = parsedate_to_datetime(date_str)
                if dt.year != year:
                    continue
            except Exception:
                # Unparseable date: include the email
                pass

        yield msg.as_bytes()
        emitted += 1

    print(f"  → {emitted} messages {'in ' + str(year) if year else 'total'}", flush=True)


# ---------------------------------------------------------------------------
# Parsing with LLM (same pipeline as gmail_orders_scan.py's parse_mcp_message)
# ---------------------------------------------------------------------------

def _blocked_company_numbers(text):
    blocked = set()
    for m in _COMPANY_REG_BLOCKLIST.finditer(text):
        blocked.add(m.group(1))
    return blocked


def parse_mbox_message(raw_bytes):
    """Parse a raw mbox email and return a CSV record dict (or None if filtered out).

    Three-stage filter + LLM pipeline:
      Stage 1 — subject keyword filter
      Stage 2 — currency / attachment check
      LLM     — called when regex cannot find a total
      Stage 3 — require a total (relaxed when body references an attachment)
    """
    try:
        msg = email.message_from_bytes(raw_bytes)
    except Exception:
        return None

    subject = decode_header(msg.get("Subject", ""))
    from_addr = decode_header(msg.get("From", ""))
    date_str = msg.get("Date", "")

    # --- Stage 1: subject keyword filter ---
    if not _SUBJECT_FILTER_RE.search(subject):
        return None

    try:
        dt = parsedate_to_datetime(date_str)
        order_date = dt.strftime("%Y-%m-%d")
    except Exception:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", date_str)
        order_date = m.group(1) if m else date_str[:10]

    body = get_text_body(msg)
    pdf_texts = get_pdf_texts(msg)
    combined = subject + "\n" + body + "\n" + "\n".join(pdf_texts)

    # --- Stage 2: currency check ---
    has_attachment_ref = bool(_ATTACHMENT_RE.search(combined))
    if not _CURRENCY_RE.search(combined) and not has_attachment_ref:
        return None

    vendor = detect_vendor(from_addr, subject, body[:300])
    blocked_nums = _blocked_company_numbers(combined)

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

    # --- Stage 3: require a total (relax for attachment-only emails) ---
    if not total and not has_attachment_ref:
        return None

    # Only call LLM for items on positively filtered mails (those that passed stage 3)
    llm = _llm_extract(subject, body, from_addr, order_date) if _LLM_ENABLED else None

    if llm:
        raw_items = llm.get("items", "")
        if isinstance(raw_items, list):
            raw_items = ", ".join(str(x) for x in raw_items)
        items = raw_items.strip()
        if not order_id:
            candidate = llm.get("order_id", "").strip()
            if candidate and candidate not in blocked_nums and _valid_order_id(candidate):
                order_id = candidate
        llm_total = llm.get("total", "").strip()
        if not total and llm_total and llm_total not in ("N/A", "n/a", "-"):
            total = llm_total
        if vendor in ("Unknown", "") and llm.get("vendor"):
            vendor = llm["vendor"]
        llm_status = llm.get("status", "").strip()
        if llm_status:
            status = llm_status
    else:
        items = synthesize_items_for_vendor(vendor, subject, order_id, order_date, body)
        if not items:
            items = extract_items(subject, body, pdf_texts)

    if not items:
        items = re.sub(
            r"(?:re:|fwd:|aw:|wg:|ihre?|your|bestellung|order|invoice|rechnung"
            r"|confirmation|bestätigung|shipment|versand|zahlung|payment)[:\s#0-9-]*",
            "", subject, flags=re.IGNORECASE,
        ).strip()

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
# Deduplication
# ---------------------------------------------------------------------------

def deduplicate(records):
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
    parser = argparse.ArgumentParser(
        description="Scan a local mbox file for order/invoice emails and export to CSV."
    )
    parser.add_argument(
        "--mbox", required=True, metavar="FILE",
        help="Path to the local mbox file or .mbox directory",
    )
    parser.add_argument(
        "--year", type=int, default=None,
        help="Filter to a specific year (default: all years)",
    )
    parser.add_argument(
        "--output", default="",
        help="Output CSV file (default: orders-mbox-YEAR.csv or orders-mbox.csv)",
    )
    parser.add_argument(
        "--llm-model", default="gemma3:4b", metavar="MODEL",
        help="Ollama model for extraction (default: gemma3:4b)",
    )
    parser.add_argument(
        "--grok-api-key", default="", metavar="KEY",
        help="x.ai Grok API key (overrides Ollama). Can also set XAI_API_KEY env var.",
    )
    parser.add_argument(
        "--grok-model", default="grok-3-mini", metavar="MODEL",
        help="Grok model name (default: grok-3-mini)",
    )
    parser.add_argument(
        "--no-llm", action="store_true",
        help="Disable LLM; use pattern matching only",
    )
    parser.add_argument(
        "--concurrency", type=int, default=4, metavar="N",
        help="Parallel LLM calls (default: 4)",
    )
    args = parser.parse_args()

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
            print(
                "Warning: no LLM available (Grok key not set, ollama not installed); "
                "falling back to pattern matching.",
                file=sys.stderr,
            )
            _LLM_ENABLED = False

    output = args.output or (f"orders-mbox-{args.year}.csv" if args.year else "orders-mbox.csv")

    print("Scanning mbox …", flush=True)
    raw_emails = list(fetch_emails_mbox(args.mbox, args.year))
    total_emails = len(raw_emails)
    concurrency = args.concurrency if _LLM_ENABLED else 1
    print(f"\nFetched {total_emails} candidate emails. Parsing (concurrency={concurrency}) …", flush=True)

    done_count = 0
    records_unsorted = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        future_to_idx = {pool.submit(parse_mbox_message, raw): i for i, raw in enumerate(raw_emails)}
        for fut in as_completed(future_to_idx):
            done_count += 1
            print(f"  Parsing {done_count}/{total_emails} …", end="\r", flush=True)
            rec = fut.result()
            if rec:
                records_unsorted.append((future_to_idx[fut], rec))

    records = [r for _, r in sorted(records_unsorted)]
    print(f"  Parsed {total_emails}/{total_emails} — done.   ", flush=True)

    records = deduplicate(records)
    print(f"After deduplication: {len(records)} unique records.", flush=True)

    with open(output, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)

    print(f"\nDone. Written to: {output}")
    print(f"\n{'Order ID':<25} {'Date':<12} {'Vendor':<20} {'Total':<15} Status")
    print("-" * 90)
    for r in records[:30]:
        print(f"{r['Order ID']:<25} {r['Order Date']:<12} {r['Vendor']:<20} {r['Total (EUR)']:<15} {r['Status']}")
    if len(records) > 30:
        print(f"  … and {len(records) - 30} more rows in {output}")


if __name__ == "__main__":
    main()
