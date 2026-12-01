import csv
from pathlib import Path

import pytest
from openpyxl import load_workbook

from pipeline.reporter import SHEETS, failure_reason, generate_reports
from tests.conftest import make_runner
from tests.test_resume import EXPECTED_FAILED, EXPECTED_ITEMS, EXPECTED_RECORDS


@pytest.fixture
def finished(settings, store, site):
    result = make_runner(settings, store, site.base_url).run()
    return result, load_workbook(result.report_paths["xlsx"])


def _rows(ws):
    return list(ws.iter_rows(values_only=True))


def test_workbook_has_all_sheets(finished):
    result, wb = finished
    assert wb.sheetnames == list(SHEETS)
    assert set(result.report_paths) == {"xlsx", "markdown", "csv"}


def test_executive_summary_kpis_match_state(finished):
    _, wb = finished
    ws = wb["Executive Summary"]
    tiles = {ws.cell(row=4, column=c).value: ws.cell(row=5, column=c).value for c in range(1, 7)}
    assert tiles["Items in scope"] == EXPECTED_ITEMS
    assert tiles["Completed"] == EXPECTED_RECORDS
    assert tiles["Failed"] == EXPECTED_FAILED
    assert tiles["Pending"] == 0
    assert tiles["Success rate"] == pytest.approx(EXPECTED_RECORDS / EXPECTED_ITEMS)
    assert ws.cell(row=5, column=6).number_format == "0%"
    assert len(ws._charts) == 1
    labels = [row[0] for row in _rows(ws) if row[0]]
    for section in ("Run details", "Records by category", "Flags by type", "Failures by reason", "Next steps"):
        assert section in labels


def test_clean_data_sheet(finished, store):
    _, wb = finished
    ws = wb["Clean Data"]
    rows = _rows(ws)
    header, body = rows[0], rows[1:]
    assert header[:3] == ("SKU", "Title", "Brand")
    assert len(body) == EXPECTED_RECORDS
    assert len({r[-1] for r in body}) == EXPECTED_RECORDS  # one row per item key
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref.startswith("A1:")

    col = {name: i for i, name in enumerate(header)}
    by_sku = {r[col["SKU"]]: r for r in body}
    assert by_sku["VM-DD20"][col["Price"]] == 189.0
    assert by_sku["BW-PW14"][col["Currency"]] == "EUR"
    assert by_sku["BW-PW14"][col["Price USD"]] == pytest.approx(1349.89)
    assert by_sku["NP-EC50"][col["Review"]] == "needs_review"
    assert "ZERO_PRICE" in by_sku["NP-EC50"][col["Flags"]]
    assert by_sku["VM-DD20"][col["Review"]] == "ok"

    review_row = next(i for i, r in enumerate(body, start=2) if r[col["Review"]] == "needs_review")
    assert ws.cell(row=review_row, column=1).fill.fgColor.rgb.endswith("FFF4D6")
    assert ws.cell(row=2, column=col["Price"] + 1).number_format == "#,##0.00"


def test_anomaly_failed_and_audit_sheets(finished):
    _, wb = finished
    flags = _rows(wb["Anomalies"])[1:]
    codes = {r[1] for r in flags}
    assert {"ZERO_PRICE", "DUPLICATE_SKU", "PRICE_OUTLIER", "STALE_LISTING", "SUSPICIOUS_TEXT"} <= codes
    assert flags[0][2] == "critical"  # sorted most severe first

    failed = _rows(wb["Failed Items"])[1:]
    assert {r[1] for r in failed} == {"Page not found (404/410)", "Failed validation (sku)"}

    events = {r[3] for r in _rows(wb["Audit Log"])[1:]}
    assert {"RUN_STARTED", "DISCOVERY", "FETCH_RETRY", "ITEM_COMPLETED", "ITEM_FAILED"} <= events


def test_markdown_and_csv(finished):
    result, _ = finished
    md = Path(result.report_paths["markdown"]).read_text(encoding="utf-8")
    assert "## At a glance" in md and "## Next steps" in md
    assert f"| {EXPECTED_ITEMS} | {EXPECTED_RECORDS} | {EXPECTED_FAILED} | 0 |" in md
    with open(result.report_paths["csv"], encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == EXPECTED_RECORDS
    assert {"sku", "price_usd", "review_status", "flags"} <= set(rows[0])


def test_partial_report_after_interruption_says_how_to_resume(settings, store, site):
    result = make_runner(settings, store, site.base_url).run(max_items=10)
    wb = load_workbook(result.report_paths["xlsx"])
    ws = wb["Executive Summary"]
    tiles = {ws.cell(row=4, column=c).value: ws.cell(row=5, column=c).value for c in range(1, 7)}
    assert tiles["Pending"] == EXPECTED_ITEMS - 10
    md = Path(result.report_paths["markdown"]).read_text(encoding="utf-8")
    assert "INTERRUPTED" in md
    assert "Run the same command again to resume" in md


def test_report_can_be_rebuilt_from_state_alone(settings, store, site, tmp_path):
    result = make_runner(settings, store, site.base_url, write_reports=False).run()
    assert result.report_paths == {}
    paths = generate_reports(store, "mock-catalog", store.get_run(result.run_id), settings, out_dir=tmp_path / "again")
    assert len(_rows(load_workbook(paths["xlsx"])["Clean Data"])) == EXPECTED_RECORDS + 1


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("fetch: HTTP 404 for http://x", "Page not found (404/410)"),
        ("fetch: HTTP 503 (gave up after 4 attempts)", "Temporary errors, retries used up"),
        ("rejected: sku: no SKU found on the source", "Failed validation (sku)"),
        ("rejected: could not parse application/json: bad", "Unreadable or corrupt file"),
        ("ai: Claude rate limit persisted after retries", "AI step failed"),
        ("something else", "Other"),
    ],
)
def test_failure_reasons(error, reason):
    assert failure_reason(error) == reason
