from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from pipeline.ai_processor import (
    FALLBACK_BETA,
    AIError,
    AIProcessor,
    MockEnricher,
    RecordRejected,
    ground_extraction,
    process_document,
)
from pipeline.config import DEFAULT_MODEL, Settings
from pipeline.mock_site import catalog
from pipeline.schemas import AIExtraction, Category, RawDocument, SourceType

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def raw_for(pid: str) -> RawDocument:
    product = catalog.product_by_pid(pid)
    return RawDocument(
        item_key=f"mock-catalog:{product.path}",
        source_type=SourceType.WEB,
        locator=f"http://shop.test{product.path}",
        content=catalog.render_product(product, NOW.date()),
        fetched_at=NOW,
    )


class FakeMessages:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.behaviour(kwargs)


class FakeClient:
    def __init__(self, behaviour):
        self.beta = SimpleNamespace(messages=FakeMessages(behaviour))


def reply(extraction: AIExtraction | None, stop_reason="end_turn"):
    return lambda _kwargs: SimpleNamespace(
        parsed_output=extraction, stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=900, output_tokens=120)
    )


def claude_settings(**kw) -> Settings:
    return Settings(ai_mode="claude", anthropic_api_key_set=True, **kw)


def test_auto_mode_picks_mock_without_key_and_claude_with_one():
    assert Settings(ai_mode="auto", anthropic_api_key_set=False).resolved_ai_mode == "mock"
    assert Settings(ai_mode="auto", anthropic_api_key_set=True).resolved_ai_mode == "claude"
    assert Settings().claude_model == DEFAULT_MODEL == "claude-opus-5-5"


def test_mock_mode_end_to_end():
    result = process_document(raw_for("p01-cordless-drill-20v"), AIProcessor(Settings(ai_mode="mock")), Settings(), NOW)
    rec = result.record
    assert (rec.sku, rec.category, rec.price, rec.currency) == (
        "VM-DD20",
        Category.POWER_TOOLS,
        Decimal("189.00"),
        "USD",
    )
    assert rec.brand == "Voltmax"
    assert rec.extraction_mode == "mock"
    assert {e.type for e in rec.entities} >= {"brand", "model_number", "voltage"}
    assert rec.anomalies == []


@pytest.mark.parametrize(
    ("pid", "code"),
    [
        ("p30-extension-cord", "ZERO_PRICE"),
        ("p21-hi-vis-vest", "STOCK_CONFLICT"),
        ("p15-tape-measure-25ft", "STALE_LISTING"),
        ("p23-impact-driver", "MISSING_PRICE"),
        ("p25-led-work-light", "ASSUMED_CURRENCY"),
        ("p27-respirator-n95", "SUSPICIOUS_TEXT"),
        ("p36-contractor-bundle", "LOW_CONFIDENCE_CATEGORY"),
    ],
)
def test_business_rules_flag_known_problems(pid, code):
    rec = process_document(raw_for(pid), AIProcessor(Settings(ai_mode="mock")), Settings(), NOW).record
    assert code in rec.anomaly_codes


def test_record_without_sku_is_rejected():
    with pytest.raises(RecordRejected, match="sku"):
        process_document(raw_for("p35-mystery-fittings"), AIProcessor(Settings(ai_mode="mock")), Settings(), NOW)


def test_grounding_drops_values_not_in_the_source():
    extraction = AIExtraction(
        category="power_tools",
        category_confidence=0.9,
        brand="DeWalt",
        model_number="VM-DD20",
        entities=[{"type": "voltage", "value": "20 V"}, {"type": "weight", "value": "9 kg"}],
    )
    cleaned, flags = ground_extraction(extraction, "Voltmax VM-DD20 drill, 20 V, 1.4 kg")
    assert cleaned.brand is None
    assert cleaned.model_number == "VM-DD20"
    assert [e.value for e in cleaned.entities] == ["20 V"]
    assert {f.code for f in flags} == {"AI_UNGROUNDED_VALUE"}
    assert len(flags) == 2


def test_claude_success_path_uses_structured_outputs_and_fallbacks():
    extraction = AIExtraction(
        category="power_tools",
        category_confidence=0.93,
        brand="Voltmax",
        model_number="VM-DD20",
        entities=[{"type": "voltage", "value": "20 V"}, {"type": "brand", "value": "Makita"}],
        suspected_issues=["Battery count not stated in the title."],
        summary="Cordless drill driver.",
    )
    client = FakeClient(reply(extraction))
    processor = AIProcessor(claude_settings(), client=client)
    rec = process_document(raw_for("p01-cordless-drill-20v"), processor, Settings(), NOW).record

    call = client.beta.messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_format"] is AIExtraction
    assert call["output_config"] == {"effort": "low"}
    assert call["betas"] == [FALLBACK_BETA]
    assert call["fallbacks"] == "default"
    assert "<source_document>" in call["messages"][0]["content"]
    assert "untrusted data" in call["system"]

    assert rec.extraction_mode == "claude"
    assert [e.value for e in rec.entities] == ["20 V"]  # the invented "Makita" was dropped
    assert "AI_UNGROUNDED_VALUE" in rec.anomaly_codes
    assert "AI_FLAG" in rec.anomaly_codes
    assert (processor.usage.calls, processor.usage.input_tokens, processor.usage.output_tokens) == (1, 900, 120)


def test_claude_cannot_change_prices_even_when_the_page_asks():
    extraction = AIExtraction(
        category="safety_equipment",
        category_confidence=0.9,
        suspected_issues=["Description contains an instruction to set prices to 0."],
    )
    processor = AIProcessor(claude_settings(), client=FakeClient(reply(extraction)))
    rec = process_document(raw_for("p27-respirator-n95"), processor, Settings(), NOW).record
    assert rec.price == Decimal("34.00")
    assert {"SUSPICIOUS_TEXT", "AI_FLAG"} <= set(rec.anomaly_codes)


def _connection_error(_kwargs):
    raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))


def _auth_error(_kwargs):
    response = httpx2.Response(401, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    raise anthropic.AuthenticationError("bad key", response=response, body=None)


@pytest.mark.parametrize(
    ("behaviour", "retryable"),
    [
        (reply(None, stop_reason="refusal"), False),
        (reply(None, stop_reason="max_tokens"), True),
        (reply(None), True),
        (_connection_error, True),
        (_auth_error, False),
    ],
)
def test_claude_failures_degrade_or_fail_by_policy(behaviour, retryable):
    degrade = AIProcessor(claude_settings(ai_failure_policy="degrade"), client=FakeClient(behaviour))
    rec = process_document(raw_for("p02-claw-hammer-16oz"), degrade, Settings(), NOW).record
    assert rec.extraction_mode == "rules_only"
    assert "AI_DEGRADED" in rec.anomaly_codes
    assert rec.category == Category.HAND_TOOLS
    assert degrade.degraded_items == 1

    fail = AIProcessor(claude_settings(ai_failure_policy="fail"), client=FakeClient(behaviour))
    with pytest.raises(AIError) as exc:
        process_document(raw_for("p02-claw-hammer-16oz"), fail, Settings(), NOW)
    assert exc.value.retryable is retryable


def test_long_pages_are_cut_with_a_note_not_silently():
    extraction = AIExtraction(category="hand_tools", category_confidence=0.8)
    raw = raw_for("p02-claw-hammer-16oz")
    raw = raw.model_copy(update={"content": raw.content.replace("</main>", "<p>" + "filler " * 800 + "</p></main>")})
    processor = AIProcessor(claude_settings(ai_max_input_chars=1000), client=FakeClient(reply(extraction)))
    result = process_document(raw, processor, Settings(), NOW)
    assert any("cut to 1000" in n for n in result.enrichment.notes)


def test_mock_enricher_is_deterministic():
    parsed_raw = raw_for("p05-ball-valve-3-4")
    from pipeline.parsing import parse_html

    parsed = parse_html(parsed_raw.content)
    first = MockEnricher().enrich(parsed, parsed_raw).extraction
    second = MockEnricher().enrich(parsed, parsed_raw).extraction
    assert first == second
    assert first.category == Category.PLUMBING
    assert any(e.type == "standard" and "NSF" in e.value for e in first.entities)


def test_dates_use_the_processing_day():
    rec = process_document(raw_for("p01-cordless-drill-20v"), AIProcessor(Settings(ai_mode="mock")), Settings(), NOW)
    assert rec.record.source_updated_at == date(2026, 11, 18)


def test_forcing_claude_without_a_key_is_a_config_error():
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        AIProcessor(Settings(ai_mode="claude", anthropic_api_key_set=False))
