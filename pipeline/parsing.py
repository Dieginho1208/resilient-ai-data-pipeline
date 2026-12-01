"""Deterministic parsing and normalization.

Real product pages are inconsistent: some ship JSON-LD, some use microdata,
older ones are a table and a paragraph. The parser tries each strategy from
most to least structured and records which one worked, so a bad row can be
traced back to how it was read.

Nothing here calls a model. Prices, stock and dates are parsed by rules, so
the numbers in the report never depend on an LLM.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup

from .schemas import ParsedFields, StockStatus

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"))

CURRENCY_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "C$": "CAD", "MX$": "MXN"}
CURRENCY_CODES = ("USD", "EUR", "GBP", "CAD", "MXN", "JPY", "BRL", "ARS", "COP", "VES")

FIELD_ALIASES = {
    "title": ("title", "product", "product name", "name"),
    "sku": ("sku", "item no", "item number", "item #", "part number", "part no", "ref"),
    "price": ("price", "unit price", "list price", "precio"),
    "stock": ("availability", "stock", "in stock", "inventory"),
    "brand": ("brand", "manufacturer", "make"),
    "updated": ("updated", "last updated", "date", "revised", "price date"),
    "description": ("description", "details", "summary"),
}


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def clean_text(value: str | None) -> str:
    """Unescape entities, drop zero-width characters, collapse whitespace."""
    if not value:
        return ""
    value = html.unescape(value).translate(_ZERO_WIDTH)
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", " ", value).strip()


def _alias_for(label: str) -> str | None:
    label = clean_text(label).lower().rstrip(":").strip()
    for field_name, aliases in FIELD_ALIASES.items():
        if label in aliases:
            return field_name
    return None


# ---------------------------------------------------------------------------
# Normalizers
# ---------------------------------------------------------------------------
def parse_price(text: str | None, currency_hint: str | None = None) -> tuple[Decimal | None, str | None]:
    """'$1,299.00' -> (1299.00, USD); '1.249,90 €' -> (1249.90, EUR); 'Call for price' -> (None, None)."""
    if not text:
        return None, None
    raw = clean_text(text)
    currency = currency_hint.upper() if currency_hint else None

    for code in CURRENCY_CODES:
        if re.search(rf"\b{code}\b", raw, re.IGNORECASE):
            currency = code
            break
    else:
        # Longest symbol first so "US$" wins over "$".
        for symbol in sorted(CURRENCY_SYMBOLS, key=len, reverse=True):
            if symbol in raw:
                currency = CURRENCY_SYMBOLS[symbol]
                break

    match = re.search(r"\d[\d.,\s']*", raw)
    if not match:
        return None, None
    number = match.group(0).strip().replace(" ", "").replace("'", "")

    if "," in number and "." in number:
        # Whichever separator comes last is the decimal one.
        if number.rfind(",") > number.rfind("."):
            number = number.replace(".", "").replace(",", ".")
        else:
            number = number.replace(",", "")
    elif "," in number:
        head, _, tail = number.rpartition(",")
        number = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else number.replace(",", "")
    elif number.count(".") > 1:
        head, _, tail = number.rpartition(".")
        number = f"{head.replace('.', '')}.{tail}" if len(tail) in (1, 2) else number.replace(".", "")

    try:
        amount = Decimal(number.rstrip("."))
    except InvalidOperation:
        return None, None
    return amount, currency


def parse_stock(text: str | None) -> tuple[StockStatus, int | None]:
    """'In stock (23)' -> (in_stock, 23); 'Only 3 left' -> (low_stock, 3); 'Sold out' -> (out_of_stock, 0)."""
    if not text:
        return StockStatus.UNKNOWN, None
    raw = clean_text(text).lower()
    qty_match = re.search(r"(\d+)", raw)
    qty = int(qty_match.group(1)) if qty_match else None

    if re.search(r"out of stock|sold out|unavailable|agotado|discontinued", raw):
        return StockStatus.OUT_OF_STOCK, 0 if qty is None else qty
    if re.search(r"pre-?order|backorder", raw):
        return StockStatus.PREORDER, qty
    if re.search(r"only \d+ left|low stock|few left|last \d+", raw):
        return StockStatus.LOW_STOCK, qty
    if re.search(r"in stock|available|en stock|disponible", raw):
        if qty is not None and qty <= 5:
            return StockStatus.LOW_STOCK, qty
        return StockStatus.IN_STOCK, qty
    if qty is not None and re.fullmatch(r"\d+( units?| pcs?)?", raw):
        return (StockStatus.OUT_OF_STOCK if qty == 0 else StockStatus.IN_STOCK), qty
    return StockStatus.UNKNOWN, qty


_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d.%m.%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")


def parse_date(text: str | None) -> date | None:
    """Accepts ISO dates/datetimes and the common written formats. Returns None if unsure."""
    if not text:
        return None
    raw = clean_text(text)
    raw = re.sub(r"^(updated|last updated|revised)\s*[:\-]?\s*", "", raw, flags=re.IGNORECASE)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def normalize_sku(text: str | None) -> str | None:
    if not text:
        return None
    value = re.sub(r"[\s_/]+", "-", clean_text(text).upper()).strip("-")
    value = re.sub(r"^(SKU|ITEM|REF)[-:#]*", "", value).strip("-:# ")
    return value or None


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------
def _from_json_ld(soup: BeautifulSoup) -> ParsedFields | None:
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for node in candidates:
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            offers = node.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            brand = node.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            price = offers.get("price")
            availability = str(offers.get("availability") or "")
            availability = availability.rsplit("/", 1)[-1]
            availability = re.sub(r"(?<!^)(?=[A-Z])", " ", availability)
            if offers.get("inventoryLevel") is not None:
                availability = f"{availability} ({offers.get('inventoryLevel')})"
            return ParsedFields(
                title=clean_text(node.get("name")),
                sku=normalize_sku(node.get("sku")),
                price_text=None if price in (None, "") else str(price),
                currency_hint=offers.get("priceCurrency"),
                stock_text=availability or None,
                brand=clean_text(brand) or None,
                description=clean_text(node.get("description")),
                updated_text=offers.get("priceValidFrom") or node.get("dateModified"),
                parse_strategy="json-ld",
            )
    return None


def _from_microdata(soup: BeautifulSoup) -> ParsedFields | None:
    root = soup.find(attrs={"itemtype": re.compile(r"schema\.org/Product", re.IGNORECASE)})
    if root is None:
        return None

    def prop(name: str) -> str | None:
        tag = root.find(attrs={"itemprop": name})
        if tag is None:
            return None
        return clean_text(tag.get("content") or tag.get_text(" "))

    return ParsedFields(
        title=prop("name"),
        sku=normalize_sku(prop("sku")),
        price_text=prop("price"),
        currency_hint=prop("priceCurrency"),
        stock_text=prop("availability"),
        brand=prop("brand"),
        description=prop("description") or "",
        updated_text=prop("dateModified"),
        parse_strategy="microdata",
    )


def _from_css_and_text(soup: BeautifulSoup) -> ParsedFields:
    fields: dict[str, str] = {}
    specs: dict[str, str] = {}

    # Definition tables / lists: <tr><th>Label</th><td>Value</td></tr> and <dt>/<dd>.
    for row in soup.find_all("tr"):
        cells = row.find_all(["th", "td"])
        if len(cells) >= 2:
            label, value = clean_text(cells[0].get_text(" ")), clean_text(cells[1].get_text(" "))
            key = _alias_for(label)
            if key and key not in fields:
                fields[key] = value
            elif label and value:
                specs[label.rstrip(":")] = value
    for dt in soup.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd is None:
            continue
        label, value = clean_text(dt.get_text(" ")), clean_text(dd.get_text(" "))
        key = _alias_for(label)
        if key and key not in fields:
            fields[key] = value
        elif label and value:
            specs[label.rstrip(":")] = value

    def css(*selectors: str) -> str | None:
        for selector in selectors:
            tag = soup.select_one(selector)
            if tag is not None:
                text = clean_text(tag.get_text(" "))
                if text:
                    return text
        return None

    title = fields.get("title") or css("h1", ".product-title", "title")
    price_text = fields.get("price") or css(".price", "[data-price]", ".product-price")
    stock_text = fields.get("stock") or css(".stock", ".availability")
    sku = fields.get("sku") or css(".sku")
    brand = fields.get("brand") or css(".brand")
    updated = fields.get("updated") or css(".updated", "time")
    description = fields.get("description") or css(".description", "#description", "main p") or ""

    text = clean_text(soup.get_text(" "))
    if not sku:
        m = re.search(r"\b(?:SKU|Item\s*(?:No\.?|#)|Part\s*No\.?)\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_\-/]{2,31})", text)
        sku = m.group(1) if m else None
    if not price_text:
        m = re.search(r"(?:Price|Precio)\s*[:\-]?\s*([^\s].{0,24}?\d[\d.,]*\s*(?:€|EUR|USD|GBP)?)", text)
        price_text = m.group(1) if m else None
    if not stock_text:
        m = re.search(r"(in stock[^.|]{0,20}|only \d+ left|out of stock|sold out|pre-?order)", text, re.IGNORECASE)
        stock_text = m.group(1) if m else None

    return ParsedFields(
        title=title,
        sku=normalize_sku(sku),
        price_text=price_text,
        stock_text=stock_text,
        brand=brand,
        description=description,
        updated_text=updated,
        specs=specs,
        parse_strategy="css+regex",
    )


def parse_html(content: str) -> ParsedFields:
    soup = BeautifulSoup(content, "html.parser")

    # A price container that is filled in by JavaScript is a common reason a plain
    # HTTP scrape comes back empty. Remember it so the rule engine can say so.
    js_hint = bool(soup.select("[data-price-loader], [data-render='client']"))

    for script in soup(["style", "noscript"]):
        script.decompose()

    parsed = _from_json_ld(soup) or _from_microdata(soup)
    fallback = _from_css_and_text(soup)
    if parsed is None:
        parsed = fallback
    else:
        # Structured data rarely carries the spec table; merge it from the page body.
        merged = parsed.model_dump()
        for key in ("title", "sku", "price_text", "stock_text", "brand", "updated_text"):
            if not merged.get(key):
                merged[key] = getattr(fallback, key)
        if not merged.get("description"):
            merged["description"] = fallback.description
        merged["specs"] = {**fallback.specs, **parsed.specs}
        parsed = ParsedFields(**merged)

    for script in soup(["script"]):
        script.decompose()
    visible = clean_text(soup.get_text(" "))
    return parsed.model_copy(update={"visible_text": visible, "js_rendered_hint": js_hint})


# ---------------------------------------------------------------------------
# Document parsing (supplier spec sheets, exports)
# ---------------------------------------------------------------------------
def parse_key_value_text(content: str) -> ParsedFields:
    """Plain-text spec sheets: one `Label: value` per line, free text after a blank line."""
    fields: dict[str, str] = {}
    specs: dict[str, str] = {}
    free_text: list[str] = []
    for line in content.splitlines():
        if ":" in line and len(line.split(":", 1)[0]) <= 40:
            label, value = (part.strip() for part in line.split(":", 1))
            key = _alias_for(label)
            if key and key not in fields and value:
                fields[key] = value
            elif label and value:
                specs[clean_text(label)] = clean_text(value)
        elif line.strip() and not line.lstrip().startswith("#") and not set(line.strip()) <= set("-=_*"):
            free_text.append(line.strip())

    description = fields.get("description") or clean_text(" ".join(free_text))
    return ParsedFields(
        title=clean_text(fields.get("title")) or None,
        sku=normalize_sku(fields.get("sku")),
        price_text=fields.get("price"),
        stock_text=fields.get("stock"),
        brand=clean_text(fields.get("brand")) or None,
        description=description,
        updated_text=fields.get("updated"),
        specs=specs,
        visible_text=clean_text(content),
        parse_strategy="key-value",
    )


def parse_json_document(content: str) -> ParsedFields:
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("JSON document must be an object")
    lowered = {str(k).lower().replace("_", " "): v for k, v in data.items()}
    picked: dict[str, str] = {}
    specs: dict[str, str] = {}
    for label, value in lowered.items():
        key = _alias_for(label)
        if key and key not in picked and value not in (None, ""):
            picked[key] = str(value)
        elif isinstance(value, str | int | float) and label not in ("currency",):
            specs[label] = str(value)
    return ParsedFields(
        title=clean_text(picked.get("title")) or None,
        sku=normalize_sku(picked.get("sku")),
        price_text=picked.get("price"),
        currency_hint=str(lowered.get("currency") or "") or None,
        stock_text=picked.get("stock"),
        brand=clean_text(picked.get("brand")) or None,
        description=clean_text(picked.get("description")),
        updated_text=picked.get("updated"),
        specs=specs,
        visible_text=clean_text(json.dumps(data, ensure_ascii=False)),
        parse_strategy="json",
    )


def parse_document(content: str, content_type: str) -> ParsedFields:
    if "html" in content_type:
        return parse_html(content)
    if "json" in content_type:
        return parse_json_document(content)
    return parse_key_value_text(content)
