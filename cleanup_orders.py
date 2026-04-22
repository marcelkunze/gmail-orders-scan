#!/usr/bin/env python3
"""
Post-process orders-gmail-2025.csv:
- Normalise vendor names
- Drop rows that are clearly NOT purchases (marketing, tracking-only, surveys)
- Clean up false-positive order IDs
- Deduplicate Kesenci invoice+order pairs

Usage:
    python cleanup_orders.py orders-gmail-2025.csv orders-gmail-2025-clean.csv
"""

import csv
import re
import sys

# ---------------------------------------------------------------------------
# Vendor name normalisation map  (raw -> display)
# ---------------------------------------------------------------------------
VENDOR_NORM = {
    "Zoxs":                 "buyZOXS",
    "Buyzoxs":              "buyZOXS",
    "Shopifyemail":         "Qskinz",       # Qskinz ships via Shopify
    "Technik-museum":       "Technik Museum",
    "Stadtpark-mannheim":   "Luisenpark Mannheim",
    "Fahrdienstpro":        "Airport Express Drive",
    "Deutschepost":         "Deutsche Post",
    "Musescore":            "MuseScore",
    "Homedepot":            "Home Depot",
    "Upngopay":             "The Broken Yolk (restaurant)",
    "Cdsreg":               "IEEE/CDS Workshop",
    "Messe-ticket":         "Oberrhein Messe",
    "Estaregistrierung":    "ESTA Registration",
    "Miniminipower":        "Minimini Power",
    "Swhd":                 "Stadtwerke Heidelberg",
    "Powerfulform":         "Anker (product reg.)",
    "Feverup":              "Fever (event tickets)",
    "Usedirect":            "UseDirectAmerica",
    "Vanmoof":              "VanMoof",
    "Dbschenker":           "DB Schenker",
    "Googlemail":           "Google",
    "Kurpfalzpellets":      "Kurpfalz Pellets",
    "Gmx":                  None,           # None = drop row
    "Squarespace":          "Squarespace (MLM tickets)",
    "Spielzeug-meiners":    "Spielzeug Meiners",
    "Heizungsdiscount24":   "Heizungsdiscount 24",
}

# ---------------------------------------------------------------------------
# Rows to drop: subject substrings that indicate marketing / pure-tracking
# ---------------------------------------------------------------------------
DROP_SUBJECT_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in [
        r"kostenloser versand für",         # Thalia member promotion
        r"last chance to review",           # Qskinz review request
        r"don.t forget to leave a review",  # Qskinz review request
        r"wie bewertest du deine",          # buyZOXS review request
        r"save on delivery fees",           # Walmart promo
        r"save more \$\$\$",               # Walmart promo
        r"marketing email option",          # opt-out confirmation
        r"weiter zu verbessern.*umfrage",   # survey
        r"zahlung für premium-konnektivität.*fehlgeschlagen",  # Tesla failed payment (not a purchase)
        r"letzte chance für eine august-lieferung",  # VanMoof marketing
        r"update zu deiner smart meter",    # Tibber smart meter notification
        r"einlieferungsbeleg.*packstation", # DHL drop-off receipts (no purchase)
        r"dhl on demand delivery",          # DHL delivery change notification
        r"your change request for delivery",# GLS delivery change
        r"tracking stt no\.",               # DB Schenker tracking-only
        r"information has been recorded in our system",  # Anker product registration
    ]
]

DROP_VENDOR_IF_NO_TOTAL = {"DHL", "DB Schenker", "GLS"}  # pure logistics rows without amount

# ---------------------------------------------------------------------------
# Order ID cleanup: discard clearly bogus values
# ---------------------------------------------------------------------------
BOGUS_ORDER_ID = re.compile(
    r"^(?:0+|1+|2+|3+|4+|5+|6+|7+|8+|9+)$"  # all-same digits
)

def clean_order_id(oid):
    if not oid:
        return ""
    if BOGUS_ORDER_ID.match(oid):
        return ""
    return oid


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def should_drop(row):
    subj = row.get("Items", "")
    vendor_raw = row.get("Vendor", "")
    total = row.get("Total (EUR)", "").strip()

    # Drop only when explicitly mapped to None in VENDOR_NORM
    if vendor_raw in VENDOR_NORM and VENDOR_NORM[vendor_raw] is None:
        return True

    # Drop matching subject patterns
    for pat in DROP_SUBJECT_PATTERNS:
        if pat.search(subj):
            return True

    # Drop pure-logistics rows with no monetary value
    display_vendor = VENDOR_NORM.get(vendor_raw, vendor_raw) or vendor_raw
    if display_vendor in DROP_VENDOR_IF_NO_TOTAL and not total:
        return True

    return False


# ---------------------------------------------------------------------------
# Items column post-cleaning
# ---------------------------------------------------------------------------

# Patterns that flag a segment as noise (drop that pipe-segment)
_ITEMS_NOISE_SEG = re.compile(
    r"^(?:"
    # pure German invoice/payment table headers
    r"fällig(?:er betrag)?|dein bonus|strom-börsenpreis|strom nev umlage"
    r"|tibber gebühr|messstellengebühr|kosten stromverbrauch"
    r"|rechnungsbetrag|rechnungsdatum|zahlbetrag|zahlbar bis"
    r"|nettopreis|bruttopreis|brutto-?betrag|netto-summe"
    r"|einzelpreis|rechnungs(?:datum|nr\.?|nummer)"
    r"|fälligkeit|leistungsdatum|auftragsdatum"
    r"|raten(?:aufpreis|schutz)|zahlpause"
    r"|offener betrag|überfälligen betrag"
    r"|wir werden den betrag|wir bitten sie"
    r"|der betrag von|zahlung am"
    r"|mwst|ust|inkl\.|excl\.|steuer|umsatzsteuer"
    r"|versand(?:kosten)?|shipping|or shipping expenses"
    r"|nachsendeservice|schloßgartenstr\."
    r"|in dieser lieferung"
    # IBAN / bank details
    r"|[a-z]{2}\d{2}[\s\d]{15,}"
    # generic noise
    r"|und link\.|availability is limited"
    r"|des/der verbraucher"
    r"|auf der karte"
    # German body-text noise phrases (never product names)
    r"|über den webshop"
    r"|customer account"
    r"|erfolgreich$"
    r"|oder shipping"
    r"|authority, llc"
    r")$",
    re.IGNORECASE,
)

# Partial-match noise: if ANY of these appear inside a segment it is noise
_ITEMS_NOISE_PARTIAL = re.compile(
    r"über den webshop|angenommen haben|senden wir"
    r"|authority,\s*llc|all rights? reserved"
    r"|customer account|or shipping expenses"
    r"|auf der karte \w+|des/der verbraucher",
    re.IGNORECASE,
)

# Known-vendor item summaries (replace noisy items with a clean label)
_VENDOR_ITEM_OVERRIDE = {
    "Tibber":      lambda items, total: f"Tibber Stromrechnung ({total})" if total else "Tibber Stromrechnung",
    "Deutsche Post": lambda items, total: "Nachsendeservice / Briefmarken",
}


def clean_items(items_str, vendor, total):
    if not items_str:
        return items_str
    # Apply per-vendor override first
    if vendor in _VENDOR_ITEM_OVERRIDE:
        return _VENDOR_ITEM_OVERRIDE[vendor](items_str, total)
    # Filter pipe-separated segments
    segments = [s.strip() for s in items_str.split("|")]
    good = [s for s in segments if s and not _ITEMS_NOISE_SEG.match(s) and not _ITEMS_NOISE_PARTIAL.search(s)]
    # Remove any segment that is just a number or short garbage
    good = [s for s in good if len(s) >= 5 and not re.match(r"^[\d\s.,€$%]+$", s)]
    return " | ".join(good) if good else ""


def normalise_vendor(vendor_raw):
    return VENDOR_NORM.get(vendor_raw, vendor_raw)


def process(src, dst):
    with open(src, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter=";"))

    cleaned = []
    for row in rows:
        if should_drop(row):
            continue
        row["Vendor"] = normalise_vendor(row.get("Vendor", ""))
        row["Order ID"] = clean_order_id(row.get("Order ID", ""))
        row["Items"] = clean_items(row.get("Items", ""), row["Vendor"], row.get("Total (EUR)", ""))
        cleaned.append(row)

    # Deduplicate Kesenci: if same vendor+date+total appears as both
    # an order (ID like 1000XXXXXX) and an invoice (ID like 2025XXXXXXRE),
    # keep the invoice ID row (more specific) and drop the order-number row.
    final = []
    skip_keys = set()
    kesenci_by_key = {}
    for r in cleaned:
        if r["Vendor"] == "Kesenci":
            key = (r["Order Date"], r["Total (EUR)"])
            oid = r["Order ID"]
            if key not in kesenci_by_key:
                kesenci_by_key[key] = []
            kesenci_by_key[key].append(r)

    for key, group in kesenci_by_key.items():
        if len(group) > 1:
            # Prefer the invoice-number row (contains "RE")
            invoice_rows = [r for r in group if "RE" in r.get("Order ID", "")]
            keep = invoice_rows[0] if invoice_rows else group[0]
            for r in group:
                if r is not keep:
                    skip_keys.add(id(r))

    for r in cleaned:
        if id(r) not in skip_keys:
            final.append(r)

    fieldnames = ["Order ID", "Order Date", "Items", "Total (EUR)", "Vendor", "Status"]
    with open(dst, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(final)

    print(f"Input rows : {len(rows)}")
    print(f"After clean: {len(final)}")
    print(f"Written to : {dst}")


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "orders-gmail-2025.csv"
    dst = sys.argv[2] if len(sys.argv) > 2 else "orders-gmail-2025-clean.csv"
    process(src, dst)
