from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from pipeline.schemas import (
    AIExtraction,
    Anomaly,
    Category,
    ProductRecord,
    ReviewStatus,
    Severity,
    SourceType,
    StockStatus,
)


def base(**overrides):
    data = {
        "item_key": "mock-catalog:/product/a",
        "source_type": SourceType.WEB,
        "source_locator": "http://example.test/product/a",
        "sku": "VM-DD20",
        "title": "Cordless Drill",
        "category": Category.POWER_TOOLS,
        "category_confidence": 0.9,
        "price": Decimal("189"),
        "currency": "USD",
        "extracted_at": datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
        "extraction_mode": "mock",
    }
    data.update(overrides)
    return data


def test_valid_record_is_normalized():
    rec = ProductRecord(
        **base(
            sku=" vm_dd20 ",
            title="  Cordless   Drill \n 20V ",
            price=Decimal("189.005"),
            currency="usd",
            extracted_at=datetime(2026, 11, 30, 8, 0, tzinfo=timezone(timedelta(hours=-4))),
        )
    )
    assert rec.sku == "VM-DD20"
    assert rec.title == "Cordless Drill 20V"
    assert rec.price == Decimal("189.01")
    assert rec.currency == "USD"
    assert rec.extracted_at == datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    assert rec.stock_status == StockStatus.UNKNOWN
    assert rec.review_status == ReviewStatus.OK


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"sku": "BAD SKU!!"}, "sku"),
        ({"sku": "AB"}, "sku"),
        ({"currency": None}, "a price needs a currency"),
        ({"currency": "US"}, "currency"),
        ({"price": Decimal("-1")}, "price"),
        ({"category_confidence": 1.4}, "category_confidence"),
        ({"category": "gardening"}, "category"),
        ({"stock_qty": -3}, "stock_qty"),
        ({"title": "ab"}, "title"),
        ({"extracted_at": datetime(2026, 11, 30, 12, 0)}, "timezone-aware"),
        ({"unexpected": "field"}, "unexpected"),
    ],
)
def test_invalid_records_are_rejected(overrides, field):
    with pytest.raises(ValidationError) as exc:
        ProductRecord(**base(**overrides))
    assert field in str(exc.value)


def test_record_without_price_needs_no_currency():
    rec = ProductRecord(**base(price=None, currency=None))
    assert rec.price is None


def test_review_status_follows_severity():
    info = Anomaly(code="ASSUMED_CURRENCY", severity=Severity.INFO, message="assumed USD")
    warn = Anomaly(code="STALE_LISTING", severity=Severity.WARNING, message="old")
    assert ProductRecord(**base(anomalies=[info])).review_status == ReviewStatus.OK
    assert ProductRecord(**base(anomalies=[info, warn])).review_status == ReviewStatus.NEEDS_REVIEW


def test_assignment_is_validated_too():
    rec = ProductRecord(**base())
    with pytest.raises(ValidationError):
        rec.sku = "not valid!"


def test_record_survives_json_round_trip():
    rec = ProductRecord(**base(anomalies=[Anomaly(code="ZERO_PRICE", severity=Severity.CRITICAL, message="0")]))
    again = ProductRecord.model_validate_json(rec.model_dump_json())
    assert again == rec


def test_anomaly_code_format():
    with pytest.raises(ValidationError):
        Anomaly(code="lowercase", severity=Severity.INFO, message="x")


def test_ai_extraction_contract():
    ok = AIExtraction(category="plumbing", category_confidence=0.8, entities=[{"type": "material", "value": "brass"}])
    assert ok.category == Category.PLUMBING
    with pytest.raises(ValidationError):
        AIExtraction(category="plumbing", category_confidence=0.8, entities=[{"type": "price", "value": "9"}])
    with pytest.raises(ValidationError):
        AIExtraction(category="plumbing", category_confidence=-0.1)
    with pytest.raises(ValidationError):
        AIExtraction(category="plumbing", category_confidence=0.5, sneaky="x")
