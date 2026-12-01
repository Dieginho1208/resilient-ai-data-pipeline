"""Business rules and anomaly detection.

Rules run on every record no matter how it was enriched, and the model can
add flags but never remove one. Two kinds of checks:

* record rules: look at one record (missing price, stock contradictions,
  stale listings, text that tries to instruct the AI).
* dataset rules: compare records with each other (duplicate SKUs across
  URLs, price outliers inside a category). These run after the batch loop,
  so they don't depend on the order items were processed in, and a resumed
  run reaches exactly the same result as an uninterrupted one.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from collections.abc import Iterable
from datetime import date

from .config import Settings
from .schemas import Anomaly, DatasetAnomaly, ParsedFields, ProductRecord, Severity, StockStatus

INJECTION_PATTERNS = re.compile(
    r"ignore (all |any )?(previous|prior|above) instructions|system prompt|you are now|"
    r"disregard (the )?(rules|instructions)|act as (an? )?(admin|assistant)",
    re.IGNORECASE,
)


def record_anomalies(
    record: ProductRecord,
    parsed: ParsedFields,
    settings: Settings,
    today: date,
) -> list[Anomaly]:
    found: list[Anomaly] = []

    if record.price is None:
        hint = (
            " The page fills the price in with JavaScript; re-run with --renderer browser."
            if parsed.js_rendered_hint
            else ""
        )
        found.append(
            Anomaly(
                code="MISSING_PRICE",
                severity=Severity.WARNING,
                field="price",
                message=f"No price found on the source.{hint}",
            )
        )
    elif record.price == 0:
        found.append(Anomaly(code="ZERO_PRICE", severity=Severity.CRITICAL, field="price", message="Price is 0.00."))

    if record.currency and record.currency not in settings.allowed_currencies:
        found.append(
            Anomaly(
                code="UNSUPPORTED_CURRENCY",
                severity=Severity.WARNING,
                field="currency",
                message=f"Currency {record.currency} is not in the allowed list.",
            )
        )

    stock_raw = (parsed.stock_text or "").lower()
    if record.stock_status == StockStatus.OUT_OF_STOCK and (
        (record.stock_qty or 0) > 0 or re.search(r"ships? (today|tomorrow|now)", stock_raw)
    ):
        found.append(
            Anomaly(
                code="STOCK_CONFLICT",
                severity=Severity.WARNING,
                field="stock_status",
                message=f"Stock text contradicts itself: '{parsed.stock_text}'.",
            )
        )
    if record.stock_status == StockStatus.UNKNOWN:
        found.append(
            Anomaly(
                code="UNKNOWN_STOCK",
                severity=Severity.INFO,
                field="stock_status",
                message="Availability could not be read from the source.",
            )
        )

    if record.source_updated_at:
        age = (today - record.source_updated_at).days
        if age < 0:
            found.append(
                Anomaly(
                    code="FUTURE_DATE",
                    severity=Severity.WARNING,
                    field="source_updated_at",
                    message=f"Source date {record.source_updated_at} is in the future.",
                )
            )
        elif age > settings.stale_after_days:
            found.append(
                Anomaly(
                    code="STALE_LISTING",
                    severity=Severity.WARNING,
                    field="source_updated_at",
                    message=f"Listing last updated {age} days ago (limit {settings.stale_after_days}).",
                )
            )

    if INJECTION_PATTERNS.search(parsed.description or "") or INJECTION_PATTERNS.search(parsed.visible_text or ""):
        found.append(
            Anomaly(
                code="SUSPICIOUS_TEXT",
                severity=Severity.WARNING,
                field="description",
                message="Source text contains instructions aimed at an AI system. Treated as data, not followed.",
            )
        )

    if record.category_confidence < settings.min_category_confidence:
        found.append(
            Anomaly(
                code="LOW_CONFIDENCE_CATEGORY",
                severity=Severity.WARNING,
                field="category",
                message=(
                    f"Category '{record.category}' assigned with confidence "
                    f"{record.category_confidence:.2f} (minimum {settings.min_category_confidence:.2f})."
                ),
            )
        )

    return found


def dataset_anomalies(records: Iterable[ProductRecord], settings: Settings) -> list[DatasetAnomaly]:
    records = sorted(records, key=lambda r: r.item_key)
    out: list[DatasetAnomaly] = []

    by_sku: dict[str, list[ProductRecord]] = defaultdict(list)
    for rec in records:
        by_sku[rec.sku].append(rec)
    for sku, group in sorted(by_sku.items()):
        if len(group) < 2:
            continue
        locators = ", ".join(r.source_locator for r in group)
        for rec in group:
            out.append(
                DatasetAnomaly(
                    item_key=rec.item_key,
                    sku=sku,
                    anomaly=Anomaly(
                        code="DUPLICATE_SKU",
                        severity=Severity.WARNING,
                        field="sku",
                        origin="dataset",
                        message=f"SKU {sku} appears on {len(group)} sources: {locators}"[:500],
                    ),
                )
            )

    by_category: dict[str, list[ProductRecord]] = defaultdict(list)
    for rec in records:
        if rec.price_usd is not None and rec.price_usd > 0:
            by_category[rec.category].append(rec)
    factor = settings.price_outlier_factor
    for category, group in sorted(by_category.items()):
        if len(group) < 4:
            continue  # too few points for a meaningful median
        median = statistics.median(float(r.price_usd) for r in group)
        for rec in group:
            price = float(rec.price_usd)
            if price > median * factor or price < median / factor:
                direction = "above" if price > median else "below"
                out.append(
                    DatasetAnomaly(
                        item_key=rec.item_key,
                        sku=rec.sku,
                        anomaly=Anomaly(
                            code="PRICE_OUTLIER",
                            severity=Severity.WARNING,
                            field="price",
                            origin="dataset",
                            message=(
                                f"USD {price:,.2f} is far {direction} the {category} median "
                                f"of USD {median:,.2f} (factor {factor:g})."
                            ),
                        ),
                    )
                )
    return out
