"""Run reports: a formatted multi-sheet Excel workbook, a Markdown summary and a CSV.

Sheets
------
1. Executive Summary: run facts, KPI tiles, records by category (with a chart),
   anomalies by type, failures by reason, and plain next steps.
2. Clean Data: one validated row per record, filterable, review rows highlighted.
3. Anomalies: every flag with its origin (rule, ai, dataset) and severity.
4. Failed Items: what failed, how many attempts, whether it'll be retried.
5. Audit Log: the event trail from state.db (retries, resumes, crashes, errors).

Reports are rebuilt from state.db, not from memory, so `main.py report`
produces the same workbook after a crash as the run would have.
"""

from __future__ import annotations

import csv
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .checkpoint import CheckpointStore
from .config import Settings
from .rules import dataset_anomalies
from .schemas import Anomaly, DatasetAnomaly, ItemStatus, ProductRecord, ReviewStatus, Severity

SHEETS = ("Executive Summary", "Clean Data", "Anomalies", "Failed Items", "Audit Log")

NAVY = "1F3A5F"
HEADER_FILL = PatternFill("solid", fgColor=NAVY)
HEADER_FONT = Font(bold=True, color="FFFFFF")
SECTION_FONT = Font(bold=True, size=12, color=NAVY)
REVIEW_FILL = PatternFill("solid", fgColor="FFF4D6")
SEVERITY_FILL = {
    Severity.CRITICAL: PatternFill("solid", fgColor="F8D7DA"),
    Severity.WARNING: PatternFill("solid", fgColor="FFF4D6"),
    Severity.INFO: PatternFill("solid", fgColor="E8F1FB"),
}
LEVEL_FONT = {"ERROR": Font(color="B42318", bold=True), "WARNING": Font(color="9A6700")}
THIN = Side(style="thin", color="D0D7DE")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
TILE_FILLS = {
    "neutral": PatternFill("solid", fgColor="EEF2F7"),
    "good": PatternFill("solid", fgColor="DFF3E4"),
    "warn": PatternFill("solid", fgColor="FFF4D6"),
    "bad": PatternFill("solid", fgColor="F8D7DA"),
}


@dataclass
class ReportData:
    run: dict
    source_id: str
    counts: dict[str, int]
    records: list[ProductRecord]
    dataset_flags: list[DatasetAnomaly]
    failed: list
    audit: list[dict]
    settings: Settings

    def flags_for(self, record: ProductRecord) -> list[Anomaly]:
        extra = [d.anomaly for d in self.dataset_flags if d.item_key == record.item_key]
        return [*record.anomalies, *extra]

    def review_status(self, record: ProductRecord) -> ReviewStatus:
        if any(a.severity != Severity.INFO for a in self.flags_for(record)):
            return ReviewStatus.NEEDS_REVIEW
        return ReviewStatus.OK

    @property
    def needs_review(self) -> list[ProductRecord]:
        return [r for r in self.records if self.review_status(r) == ReviewStatus.NEEDS_REVIEW]

    @property
    def all_flags(self) -> list[tuple[ProductRecord, Anomaly]]:
        return [(r, a) for r in self.records for a in self.flags_for(r)]

    @property
    def success_rate(self) -> float:
        done = self.counts.get("COMPLETED", 0) + self.counts.get("FAILED", 0)
        return self.counts.get("COMPLETED", 0) / done if done else 0.0


def failure_reason(error: str | None) -> str:
    error = error or ""
    if "HTTP 404" in error or "HTTP 410" in error:
        return "Page not found (404/410)"
    if "gave up after" in error:
        return "Temporary errors, retries used up"
    if error.startswith("rejected: could not parse"):
        return "Unreadable or corrupt file"
    if error.startswith("rejected:"):
        field = re.match(r"rejected: ([a-z_]+)", error)
        return f"Failed validation ({field.group(1)})" if field else "Failed validation"
    if error.startswith("ai:"):
        return "AI step failed"
    if error.startswith("fetch:"):
        return "Fetch error"
    return "Other"


def load_report_data(store: CheckpointStore, source_id: str, run: dict, settings: Settings) -> ReportData:
    records = store.records(source_id)
    return ReportData(
        run=run,
        source_id=source_id,
        counts=store.counts(source_id),
        records=records,
        dataset_flags=dataset_anomalies(records, settings),
        failed=store.items(source_id, ItemStatus.FAILED),
        audit=store.audit(source_id),
        settings=settings,
    )


def next_steps(data: ReportData) -> list[str]:
    steps: list[str] = []
    pending = data.counts.get("PENDING", 0)
    if pending:
        steps.append(f"{pending} items are still pending. Run the same command again to resume where it stopped.")
    retryable = [
        f for f in data.failed if "gave up after" in (f.last_error or "") or (f.last_error or "").startswith("ai:")
    ]
    permanent = len(data.failed) - len(retryable)
    if retryable:
        steps.append(
            f"{len(retryable)} items failed on temporary errors. The next run retries them automatically "
            f"(up to {data.settings.max_item_attempts} attempts)."
        )
    if permanent:
        steps.append(
            f"{permanent} items failed permanently (missing pages or invalid data). "
            "Fix the source, then run with --retry-failed."
        )
    js = [r for r in data.records if any(a.code == "MISSING_PRICE" and "JavaScript" in a.message for a in r.anomalies)]
    if js:
        steps.append(f"{len(js)} prices are rendered by JavaScript. Re-run those pages with --renderer browser.")
    review = data.needs_review
    if review:
        steps.append(f"{len(review)} records need a quick human check. In 'Clean Data', filter Review = needs_review.")
    if any(r.extraction_mode == "rules_only" for r in data.records):
        steps.append("Some records were enriched by rules because Claude was unavailable. Re-run them when it's back.")
    if not steps:
        steps.append("Nothing to do: every item is complete and no record needs review.")
    return steps


# ---------------------------------------------------------------------------
# Excel helpers
# ---------------------------------------------------------------------------
def _header(ws: Worksheet, row: int, headers: list[str], col: int = 1) -> None:
    for i, title in enumerate(headers):
        cell = ws.cell(row=row, column=col + i, value=title)
        cell.fill, cell.font, cell.border = HEADER_FILL, HEADER_FONT, BOX
        cell.alignment = Alignment(vertical="center", wrap_text=True)


def _widths(ws: Worksheet, widths: dict[str, float]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[col].width = width


def _table(ws: Worksheet, rows: list[list], headers: list[str], widths: list[float], freeze: bool = True) -> None:
    _header(ws, 1, headers)
    for r, row in enumerate(rows, start=2):
        for c, value in enumerate(row, start=1):
            ws.cell(row=r, column=c, value=value).border = BOX
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    if freeze:
        ws.freeze_panes = "A2"
    last = get_column_letter(len(headers))
    ws.auto_filter.ref = f"A1:{last}{max(1, len(rows) + 1)}"
    ws.row_dimensions[1].height = 30


def _fmt_dt(value: str | None) -> str:
    if not value:
        return ""
    return value.replace("T", " ")[:19] + " UTC"


# ---------------------------------------------------------------------------
# Sheets
# ---------------------------------------------------------------------------
def _summary_sheet(ws: Worksheet, data: ReportData) -> None:
    run, counts = data.run, data.counts
    stats = run.get("stats", {})
    ws.sheet_view.showGridLines = False
    _widths(ws, {"A": 30, "B": 16, "C": 16, "D": 16, "E": 16, "F": 16, "G": 4, "H": 34, "I": 12, "J": 10})

    ws["A1"] = "Data Pipeline Report"
    ws["A1"].font = Font(bold=True, size=18, color=NAVY)
    ws["A2"] = f"Source: {data.source_id}   |   Run {run['run_id']}   |   Status: {run['status']}"
    ws["A2"].font = Font(size=11, color="57606A")

    # KPI tiles
    tiles = [
        ("Items in scope", counts.get("TOTAL", 0), "neutral"),
        ("Completed", counts.get("COMPLETED", 0), "good"),
        ("Failed", counts.get("FAILED", 0), "bad" if counts.get("FAILED") else "good"),
        ("Pending", counts.get("PENDING", 0), "warn" if counts.get("PENDING") else "good"),
        ("Needs review", len(data.needs_review), "warn" if data.needs_review else "good"),
        ("Success rate", data.success_rate, "good" if data.success_rate >= 0.9 else "warn"),
    ]
    for i, (label, value, tone) in enumerate(tiles):
        col = i + 1
        top = ws.cell(row=4, column=col, value=label)
        val = ws.cell(row=5, column=col, value=value)
        for cell in (top, val):
            cell.fill, cell.border = TILE_FILLS[tone], BOX
            cell.alignment = Alignment(horizontal="center", vertical="center")
        top.font = Font(size=9, bold=True, color="57606A")
        val.font = Font(size=18, bold=True, color=NAVY)
        if label == "Success rate":
            val.number_format = "0%"
    ws.row_dimensions[5].height = 34

    # Run facts
    row = 7
    ws.cell(row=row, column=1, value="Run details").font = SECTION_FONT
    facts = [
        ("Run ID", run["run_id"]),
        ("Status", f"{run['status']} {stats.get('stop_reason', '')}".strip()),
        ("Started", _fmt_dt(run.get("started_at"))),
        ("Finished", _fmt_dt(run.get("finished_at"))),
        ("Duration (s)", stats.get("duration_s", "")),
        ("AI enrichment", run.get("ai_mode", "")),
        (
            "AI calls / tokens in / out",
            f"{stats.get('ai_calls', 0)} / {stats.get('input_tokens', 0):,} / {stats.get('output_tokens', 0):,}",
        ),
        ("Items processed this run", stats.get("processed", 0)),
        ("New items discovered this run", stats.get("discovered_new", 0)),
        ("HTTP requests / retries", f"{stats.get('fetch_requests', 0)} / {stats.get('fetch_retries', 0)}"),
        ("Resumed after a crash", "yes" if stats.get("resumed_after_crash") else "no"),
    ]
    for label, value in facts:
        row += 1
        ws.cell(row=row, column=1, value=label).font = Font(bold=True)
        ws.cell(row=row, column=2, value=value).alignment = Alignment(horizontal="left")

    # Records by category (left) + chart
    row += 2
    ws.cell(row=row, column=1, value="Records by category").font = SECTION_FONT
    row += 1
    cat_header_row = row
    _header(ws, row, ["Category", "Records", "Needs review", "Avg USD", "Min USD", "Max USD"])
    by_cat: dict[str, list[ProductRecord]] = defaultdict(list)
    for rec in data.records:
        by_cat[rec.category.value].append(rec)
    for cat in sorted(by_cat):
        group = by_cat[cat]
        prices = [float(r.price_usd) for r in group if r.price_usd is not None and r.price_usd > 0]
        row += 1
        values = [
            cat,
            len(group),
            sum(1 for r in group if data.review_status(r) == ReviewStatus.NEEDS_REVIEW),
            round(statistics.mean(prices), 2) if prices else None,
            min(prices) if prices else None,
            max(prices) if prices else None,
        ]
        for c, value in enumerate(values, start=1):
            cell = ws.cell(row=row, column=c, value=value)
            cell.border = BOX
            if c >= 4:
                cell.number_format = "#,##0.00"
    if by_cat:
        chart = BarChart()
        chart.type = "bar"
        chart.title = "Records by category"
        chart.style = 10
        chart.legend = None
        chart.height, chart.width = 7.5, 13
        chart.add_data(Reference(ws, min_col=2, min_row=cat_header_row, max_row=row), titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=1, min_row=cat_header_row + 1, max_row=row))
        ws.add_chart(chart, f"H{cat_header_row - 1}")

    # Anomalies by type
    row += 2
    ws.cell(row=row, column=1, value="Flags by type").font = SECTION_FONT
    row += 1
    _header(ws, row, ["Flag", "Severity", "Origin", "Count"])
    counter = Counter((a.code, a.severity, a.origin) for _, a in data.all_flags)
    order = {Severity.CRITICAL: 0, Severity.WARNING: 1, Severity.INFO: 2}
    for (code, severity, origin), n in sorted(counter.items(), key=lambda kv: (order[kv[0][1]], -kv[1], kv[0][0])):
        row += 1
        for c, value in enumerate([code, severity.value, origin, n], start=1):
            cell = ws.cell(row=row, column=c, value=value)
            cell.border = BOX
        ws.cell(row=row, column=2).fill = SEVERITY_FILL[severity]
    if not counter:
        row += 1
        ws.cell(row=row, column=1, value="No flags raised.")

    # Failures
    row += 2
    ws.cell(row=row, column=1, value="Failures by reason").font = SECTION_FONT
    row += 1
    _header(ws, row, ["Reason", "Items"])
    reasons = Counter(failure_reason(f.last_error) for f in data.failed)
    for reason, n in reasons.most_common():
        row += 1
        ws.cell(row=row, column=1, value=reason).border = BOX
        ws.cell(row=row, column=2, value=n).border = BOX
    if not reasons:
        row += 1
        ws.cell(row=row, column=1, value="No failed items.")

    # Next steps
    row += 2
    ws.cell(row=row, column=1, value="Next steps").font = SECTION_FONT
    for step in next_steps(data):
        row += 1
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
        cell = ws.cell(row=row, column=1, value=f"• {step}")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[row].height = 30


CLEAN_COLUMNS = [
    ("SKU", 16),
    ("Title", 44),
    ("Brand", 14),
    ("Model", 14),
    ("Category", 17),
    ("Confidence", 11),
    ("Price", 11),
    ("Currency", 9),
    ("Price USD", 11),
    ("Stock", 13),
    ("Qty", 7),
    ("Updated", 12),
    ("Review", 13),
    ("Flags", 36),
    ("Entities", 40),
    ("Mode", 10),
    ("Source", 46),
    ("Item key", 34),
]


def _clean_sheet(ws: Worksheet, data: ReportData) -> None:
    rows = []
    for rec in data.records:
        flags = data.flags_for(rec)
        rows.append(
            [
                rec.sku,
                rec.title,
                rec.brand,
                rec.model_number,
                rec.category.value,
                rec.category_confidence,
                float(rec.price) if rec.price is not None else None,
                rec.currency,
                float(rec.price_usd) if rec.price_usd is not None else None,
                rec.stock_status.value,
                rec.stock_qty,
                rec.source_updated_at,
                data.review_status(rec).value,
                ", ".join(sorted({a.code for a in flags})),
                "; ".join(f"{e.type}: {e.value}" for e in rec.entities),
                rec.extraction_mode,
                rec.source_locator,
                rec.item_key,
            ]
        )
    _table(ws, rows, [c for c, _ in CLEAN_COLUMNS], [w for _, w in CLEAN_COLUMNS])
    for r in range(2, len(rows) + 2):
        ws.cell(row=r, column=6).number_format = "0%"
        ws.cell(row=r, column=7).number_format = "#,##0.00"
        ws.cell(row=r, column=9).number_format = "#,##0.00"
        ws.cell(row=r, column=12).number_format = "yyyy-mm-dd"
        if ws.cell(row=r, column=13).value == ReviewStatus.NEEDS_REVIEW.value:
            for c in range(1, len(CLEAN_COLUMNS) + 1):
                ws.cell(row=r, column=c).fill = REVIEW_FILL
        source = ws.cell(row=r, column=17)
        if isinstance(source.value, str) and source.value.startswith("http"):
            source.hyperlink = source.value
            source.font = Font(color="0B5CAD", underline="single")


def _anomaly_sheet(ws: Worksheet, data: ReportData) -> None:
    order = {Severity.CRITICAL: 0, Severity.WARNING: 1, Severity.INFO: 2}
    flags = sorted(data.all_flags, key=lambda ra: (order[ra[1].severity], ra[1].code, ra[0].sku))
    rows = [[r.sku, a.code, a.severity.value, a.origin, a.field, a.message, r.item_key] for r, a in flags]
    _table(
        ws, rows, ["SKU", "Flag", "Severity", "Origin", "Field", "Message", "Item key"], [16, 28, 11, 10, 18, 80, 40]
    )
    for i, (_, anomaly) in enumerate(flags, start=2):
        ws.cell(row=i, column=3).fill = SEVERITY_FILL[anomaly.severity]
        ws.cell(row=i, column=6).alignment = Alignment(wrap_text=True, vertical="top")


def _failed_sheet(ws: Worksheet, data: ReportData) -> None:
    rows = [
        [
            f.locator,
            failure_reason(f.last_error),
            f.attempts,
            "yes"
            if failure_reason(f.last_error) in ("Temporary errors, retries used up", "AI step failed")
            and f.attempts < data.settings.max_item_attempts
            else "no",
            f.last_error,
            f.item_key,
        ]
        for f in data.failed
    ]
    _table(
        ws, rows, ["Locator", "Reason", "Attempts", "Auto retry", "Last error", "Item key"], [34, 32, 10, 11, 80, 40]
    )
    for r in range(2, len(rows) + 2):
        ws.cell(row=r, column=5).alignment = Alignment(wrap_text=True, vertical="top")


def _audit_sheet(ws: Worksheet, data: ReportData) -> None:
    rows = [[_fmt_dt(a["ts"]), a["run_id"], a["level"], a["event"], a["item_key"], a["message"]] for a in data.audit]
    _table(ws, rows, ["Timestamp", "Run", "Level", "Event", "Item", "Message"], [24, 26, 10, 24, 34, 90])
    for r, entry in enumerate(data.audit, start=2):
        font = LEVEL_FONT.get(entry["level"])
        if font:
            ws.cell(row=r, column=3).font = font
            ws.cell(row=r, column=4).font = font


def write_excel(data: ReportData, path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEETS[0]
    _summary_sheet(ws, data)
    _clean_sheet(wb.create_sheet(SHEETS[1]), data)
    _anomaly_sheet(wb.create_sheet(SHEETS[2]), data)
    _failed_sheet(wb.create_sheet(SHEETS[3]), data)
    _audit_sheet(wb.create_sheet(SHEETS[4]), data)
    for sheet in wb.worksheets:  # prints and exports to PDF one page wide, landscape
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    wb.properties.title = f"Data pipeline report {data.run['run_id']}"
    wb.properties.creator = "resilient-ai-data-pipeline"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


# ---------------------------------------------------------------------------
# Markdown + CSV
# ---------------------------------------------------------------------------
def _md_table(headers: list[str], rows: list[list]) -> str:
    def esc(value: object) -> str:
        return str("" if value is None else value).replace("|", "\\|")

    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(esc(v) for v in row) + " |" for row in rows]
    return "\n".join(lines)


def write_markdown(data: ReportData, path: Path) -> Path:
    run, counts, stats = data.run, data.counts, data.run.get("stats", {})
    by_cat = Counter(r.category.value for r in data.records)
    flag_counts = Counter(a.code for _, a in data.all_flags if a.severity != Severity.INFO)
    lines = [
        f"# Data pipeline report: {data.source_id}",
        "",
        f"Run `{run['run_id']}` finished with status **{run['status']}** "
        f"in {stats.get('duration_s', 0)} s using {run.get('ai_mode', '')}.",
        "",
        "## At a glance",
        "",
        _md_table(
            ["Items in scope", "Completed", "Failed", "Pending", "Needs review", "Success rate"],
            [
                [
                    counts.get("TOTAL", 0),
                    counts.get("COMPLETED", 0),
                    counts.get("FAILED", 0),
                    counts.get("PENDING", 0),
                    len(data.needs_review),
                    f"{data.success_rate:.0%}",
                ]
            ],
        ),
        "",
        f"This run processed {stats.get('processed', 0)} items "
        f"({stats.get('completed', 0)} completed, {stats.get('failed', 0)} failed) "
        f"and made {stats.get('fetch_requests', 0)} HTTP requests with {stats.get('fetch_retries', 0)} retries.",
    ]
    if stats.get("resumed_after_crash"):
        lines.append(f"It resumed after an unclean stop of run(s) {', '.join(stats['resumed_after_crash'])}.")
    lines += ["", "## Records by category", "", _md_table(["Category", "Records"], sorted(by_cat.items()))]
    lines += ["", "## Flags that need a human", ""]
    if flag_counts:
        lines.append(_md_table(["Flag", "Records"], flag_counts.most_common()))
    else:
        lines.append("None.")
    lines += ["", "## Failed items", ""]
    if data.failed:
        lines.append(
            _md_table(
                ["Locator", "Reason", "Attempts"],
                [[f"`{f.locator}`", failure_reason(f.last_error), f.attempts] for f in data.failed],
            )
        )
    else:
        lines.append("None.")
    lines += ["", "## Next steps", ""]
    lines += [f"- {step}" for step in next_steps(data)]
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_csv(data: ReportData, path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "item_key",
                "sku",
                "title",
                "brand",
                "model_number",
                "category",
                "category_confidence",
                "price",
                "currency",
                "price_usd",
                "stock_status",
                "stock_qty",
                "source_updated_at",
                "review_status",
                "flags",
                "extraction_mode",
                "source_locator",
            ]
        )
        for rec in data.records:
            writer.writerow(
                [
                    rec.item_key,
                    rec.sku,
                    rec.title,
                    rec.brand or "",
                    rec.model_number or "",
                    rec.category.value,
                    rec.category_confidence,
                    rec.price if rec.price is not None else "",
                    rec.currency or "",
                    rec.price_usd if rec.price_usd is not None else "",
                    rec.stock_status.value,
                    "" if rec.stock_qty is None else rec.stock_qty,
                    rec.source_updated_at or "",
                    data.review_status(rec).value,
                    " ".join(sorted({a.code for a in data.flags_for(rec)})),
                    rec.extraction_mode,
                    rec.source_locator,
                ]
            )
    return path


def generate_reports(
    store: CheckpointStore,
    source_id: str,
    run: dict,
    settings: Settings,
    out_dir: Path | None = None,
) -> dict[str, Path]:
    data = load_report_data(store, source_id, run, settings)
    target = out_dir or settings.output_dir / f"run_{run['run_id']}"
    target.mkdir(parents=True, exist_ok=True)
    return {
        "xlsx": write_excel(data, target / "report.xlsx"),
        "markdown": write_markdown(data, target / "summary.md"),
        "csv": write_csv(data, target / "clean_data.csv"),
    }
