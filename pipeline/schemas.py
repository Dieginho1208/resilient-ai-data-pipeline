"""Pydantic v2 contracts for every stage of the pipeline.

Three layers, from loose to strict:

* `RawDocument` / `ParsedFields`: whatever came off the page, as text.
* `AIExtraction`: what the model is allowed to return (enforced through
  structured outputs, then validated again here).
* `ProductRecord`: the clean, normalized row that lands in the report. It is
  strict on purpose: unknown fields, a malformed SKU, a price without a
  currency or a naive timestamp are rejected instead of silently stored.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SKU_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,31}$")
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")


class ItemStatus(StrEnum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class SourceType(StrEnum):
    WEB = "web"
    DOCUMENT = "document"


class Category(StrEnum):
    POWER_TOOLS = "power_tools"
    HAND_TOOLS = "hand_tools"
    SAFETY_EQUIPMENT = "safety_equipment"
    ELECTRICAL = "electrical"
    PLUMBING = "plumbing"
    FASTENERS = "fasteners"
    OTHER = "other"


class StockStatus(StrEnum):
    IN_STOCK = "in_stock"
    LOW_STOCK = "low_stock"
    OUT_OF_STOCK = "out_of_stock"
    PREORDER = "preorder"
    UNKNOWN = "unknown"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class ReviewStatus(StrEnum):
    OK = "ok"
    NEEDS_REVIEW = "needs_review"


ExtractionMode = Literal["claude", "mock", "rules_only"]
EntityType = Literal[
    "brand", "model_number", "material", "voltage", "power", "dimension", "weight", "standard", "other"
]


# ---------------------------------------------------------------------------
# Raw input
# ---------------------------------------------------------------------------
class RawDocument(BaseModel):
    """One fetched page or file, before any cleaning."""

    model_config = ConfigDict(extra="forbid")

    item_key: str
    source_type: SourceType
    locator: str  # absolute URL or file path, for humans
    content: str
    content_type: str = "text/html"
    http_status: int | None = None
    fetched_at: datetime
    fetch_ms: int = 0
    rendered_with: Literal["http", "browser", "file"] = "http"


class ParsedFields(BaseModel):
    """Deterministic parse of a document. Every value is still raw text."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    sku: str | None = None
    price_text: str | None = None
    currency_hint: str | None = None
    stock_text: str | None = None
    brand: str | None = None
    description: str = ""
    updated_text: str | None = None
    specs: dict[str, str] = Field(default_factory=dict)
    visible_text: str = ""
    js_rendered_hint: bool = False
    parse_strategy: str = "none"


# ---------------------------------------------------------------------------
# AI contract
# ---------------------------------------------------------------------------
class Entity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EntityType
    value: str = Field(min_length=1, max_length=120)


# Kept flat and simple so it maps cleanly onto a JSON schema for structured outputs.
# The docstring below is sent to the model as the schema description.
class AIExtraction(BaseModel):
    """Catalog enrichment for one product listing."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    category_confidence: float = Field(ge=0.0, le=1.0)
    brand: str | None = None
    model_number: str | None = None
    entities: list[Entity] = Field(default_factory=list)
    suspected_issues: list[str] = Field(default_factory=list)
    summary: str = Field(default="", max_length=400)


# ---------------------------------------------------------------------------
# Clean output
# ---------------------------------------------------------------------------
class Anomaly(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    severity: Severity
    message: str = Field(min_length=1, max_length=500)
    field: str | None = None
    origin: Literal["rule", "ai", "dataset"] = "rule"


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class ProductRecord(BaseModel):
    """A validated, normalized product row."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True)

    item_key: str = Field(min_length=3)
    source_type: SourceType
    source_locator: str = Field(min_length=1)
    sku: str
    title: str = Field(min_length=3, max_length=200)
    brand: str | None = Field(default=None, max_length=80)
    model_number: str | None = Field(default=None, max_length=80)
    category: Category
    category_confidence: float = Field(ge=0.0, le=1.0)
    price: Decimal | None = Field(default=None, ge=0)
    currency: str | None = None
    price_usd: Decimal | None = Field(default=None, ge=0)
    stock_status: StockStatus = StockStatus.UNKNOWN
    stock_qty: int | None = Field(default=None, ge=0)
    specs: dict[str, str] = Field(default_factory=dict)
    entities: list[Entity] = Field(default_factory=list)
    description: str = Field(default="", max_length=2000)
    source_updated_at: date | None = None
    extracted_at: datetime
    extraction_mode: ExtractionMode
    anomalies: list[Anomaly] = Field(default_factory=list)

    @field_validator("sku", mode="before")
    @classmethod
    def _normalize_sku(cls, value: object) -> object:
        if isinstance(value, str):
            value = re.sub(r"[\s_/]+", "-", value.strip().upper()).strip("-")
        return value

    @field_validator("sku")
    @classmethod
    def _check_sku(cls, value: str) -> str:
        if not SKU_PATTERN.fullmatch(value):
            raise ValueError("SKU must be 3-32 chars, letters, digits and dashes only")
        return value

    @field_validator("title", "brand", "model_number", mode="before")
    @classmethod
    def _collapse_whitespace(cls, value: object) -> object:
        if isinstance(value, str):
            value = re.sub(r"\s+", " ", value).strip()
            return value or None
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def _upper_currency(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, value: str | None) -> str | None:
        if value is not None and not CURRENCY_PATTERN.fullmatch(value):
            raise ValueError("currency must be a 3-letter ISO 4217 code")
        return value

    @field_validator("price", "price_usd")
    @classmethod
    def _two_decimals(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else _quantize(value)

    @field_validator("extracted_at")
    @classmethod
    def _utc_only(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("extracted_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _price_needs_currency(self) -> ProductRecord:
        if self.price is not None and self.currency is None:
            raise ValueError("a price needs a currency")
        return self

    @property
    def review_status(self) -> ReviewStatus:
        if any(a.severity in (Severity.WARNING, Severity.CRITICAL) for a in self.anomalies):
            return ReviewStatus.NEEDS_REVIEW
        return ReviewStatus.OK

    @property
    def anomaly_codes(self) -> list[str]:
        return [a.code for a in self.anomalies]


class DatasetAnomaly(BaseModel):
    """An issue that only shows up when comparing records with each other."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_key: str
    sku: str
    anomaly: Anomaly
