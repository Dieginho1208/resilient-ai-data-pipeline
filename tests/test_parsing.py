from datetime import date
from decimal import Decimal

import pytest

from pipeline.extractor import canonical_locator
from pipeline.mock_site import catalog
from pipeline.parsing import (
    clean_text,
    normalize_sku,
    parse_date,
    parse_html,
    parse_json_document,
    parse_key_value_text,
    parse_price,
    parse_stock,
)
from pipeline.schemas import StockStatus


@pytest.mark.parametrize(
    ("text", "hint", "expected"),
    [
        ("$1,299.00", None, (Decimal("1299.00"), "USD")),
        ("1.249,90 €", None, (Decimal("1249.90"), "EUR")),
        ("EUR 12,50", None, (Decimal("12.50"), "EUR")),
        ("£24.50", None, (Decimal("24.50"), "GBP")),
        ("1.120,00 MXN", None, (Decimal("1120.00"), "MXN")),
        ("189.00", "usd", (Decimal("189.00"), "USD")),
        ("149.00", None, (Decimal("149.00"), None)),
        ("Call for price", None, (None, None)),
        ("Loading price…", None, (None, None)),
        (None, None, (None, None)),
    ],
)
def test_parse_price(text, hint, expected):
    assert parse_price(text, hint) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("In stock (23)", (StockStatus.IN_STOCK, 23)),
        ("In Stock (2)", (StockStatus.LOW_STOCK, 2)),
        ("Only 3 left", (StockStatus.LOW_STOCK, 3)),
        ("Sold out", (StockStatus.OUT_OF_STOCK, 0)),
        ("Out of stock - ships today", (StockStatus.OUT_OF_STOCK, 0)),
        ("Pre-order", (StockStatus.PREORDER, None)),
        ("call us", (StockStatus.UNKNOWN, None)),
        (None, (StockStatus.UNKNOWN, None)),
    ],
)
def test_parse_stock(text, expected):
    assert parse_stock(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-02", date(2026, 11, 2)),
        ("2026-11-02T10:00:00Z", date(2026, 11, 2)),
        ("Nov 3, 2026", date(2026, 11, 3)),
        ("03/14/2024", date(2024, 3, 14)),
        ("Updated: 2026-01-05", date(2026, 1, 5)),
        ("next week", None),
    ],
)
def test_parse_date(text, expected):
    assert parse_date(text) == expected


def test_text_helpers():
    assert clean_text("  Brass&nbsp;valve​ \n 3/4  ") == "Brass valve 3/4"
    assert normalize_sku("sku: vm dd20") == "VM-DD20"
    assert normalize_sku("  ") is None


@pytest.mark.parametrize("template", ["jsonld", "microdata", "table", "legacy"])
def test_every_mock_template_parses_to_the_same_fields(template):
    product = catalog.MockProduct(
        pid="t",
        sku="TQ-1000",
        title="Torqline Test Bolt",
        brand="Torqline",
        price="$12.40",
        currency="USD",
        stock="In stock (40)",
        days_old=3,
        description="Zinc bolts.",
        specs={"Grade": "5"},
        template=template,
    )
    parsed = parse_html(catalog.render_product(product, date(2026, 11, 30)))
    assert parsed.sku == "TQ-1000"
    assert parsed.title == "Torqline Test Bolt"
    assert parse_price(parsed.price_text, parsed.currency_hint)[0] == Decimal("12.40")
    assert parse_stock(parsed.stock_text)[0] == StockStatus.IN_STOCK
    assert parse_date(parsed.updated_text) == date(2026, 11, 27)
    assert parsed.parse_strategy in {"json-ld", "microdata", "css+regex"}


def test_js_rendered_price_is_detected():
    product = catalog.product_by_pid("p23-impact-driver")
    parsed = parse_html(catalog.render_product(product, date(2026, 11, 30)))
    assert parsed.js_rendered_hint is True
    assert parse_price(parsed.price_text)[0] is None


def test_key_value_and_json_documents():
    txt = parse_key_value_text("Product: Lag Screws\nPart No: tq-ls516\nPrice: $16.80\n# heading\n\nHex head screws.")
    assert (txt.title, txt.sku, txt.price_text) == ("Lag Screws", "TQ-LS516", "$16.80")
    assert txt.description == "Hex head screws."
    doc = parse_json_document('{"sku": "np-1", "title": "Breaker", "price": "9.50", "currency": "usd", "poles": 2}')
    assert (doc.sku, doc.currency_hint, doc.specs["poles"]) == ("NP-1", "usd", "2")
    with pytest.raises(ValueError):
        parse_json_document("[1, 2]")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/product/a?utm_source=x&utm_medium=y#reviews", "/product/a"),
        ("http://SHOP.test/product/a/", "/product/a"),
        ("/product/a?b=2&a=1", "/product/a?a=1&b=2"),
        ("https://other.test/product/a", None),
        ("mailto:sales@shop.test", None),
    ],
)
def test_canonical_locator(url, expected):
    assert canonical_locator(url, "http://shop.test/") == expected
