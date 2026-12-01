"""Batch orchestration: discover -> queue -> process in batches -> report.

The runner owns the order of operations that makes resume safe:

    fetch -> parse -> enrich -> validate -> [commit record + COMPLETED]

Nothing is written for an item until the final step, and that step is one
SQLite transaction. Stop the process anywhere (Ctrl+C, SIGTERM, kill -9, a
power cut) and the next run continues at the first item that wasn't
committed.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from .ai_processor import AIError, AIProcessor, RecordRejected, process_document
from .checkpoint import CheckpointStore, WorkItem
from .config import Settings
from .extractor import DiscoveryError, Source, content_hash
from .fetchers import FetchError


class SimulatedCrash(RuntimeError):
    """Raised by the crash hook in tests: the process 'dies' between processing and commit."""


@dataclass
class RunResult:
    run_id: str
    source_id: str
    status: str = "RUNNING"
    stop_reason: str = ""
    ai_mode: str = ""
    discovered_new: int = 0
    discovered_known: int = 0
    discovery_error: str = ""
    requeued: int = 0
    resumed_after_crash: list[str] = field(default_factory=list)
    batches: int = 0
    processed: int = 0
    completed: int = 0
    failed: int = 0
    ai_degraded: int = 0
    ai_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    fetch_requests: int = 0
    fetch_retries: int = 0
    duration_s: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    report_paths: dict[str, str] = field(default_factory=dict)

    def stats(self) -> dict:
        data = asdict(self)
        data.pop("report_paths")
        return data


ProgressFn = Callable[[str], None]


class PipelineRunner:
    def __init__(
        self,
        settings: Settings,
        store: CheckpointStore,
        source: Source,
        processor: AIProcessor,
        *,
        stop_requested: Callable[[], bool] = lambda: False,
        retry_failed: bool = False,
        crash_after: int | None = None,
        hard_crash: bool = False,
        progress: ProgressFn | None = None,
        write_reports: bool = True,
    ) -> None:
        self.settings = settings
        self.store = store
        self.source = source
        self.processor = processor
        self.stop_requested = stop_requested
        self.retry_failed = retry_failed
        self.crash_after = crash_after
        self.hard_crash = hard_crash
        self.progress = progress or (lambda _msg: None)
        self.write_reports = write_reports
        self._run_id: str | None = None
        fetcher = getattr(source, "fetcher", None)
        if fetcher is not None:
            fetcher.on_retry = self._on_fetch_retry

    # -- callbacks -------------------------------------------------------------
    def _on_fetch_retry(self, url: str, attempt: int, reason: str, delay: float) -> None:
        msg = f"{url}: {reason}; retry {attempt} in {delay:.1f}s"
        self.progress(f"  retry  {msg}")
        if self._run_id:
            self.store.log(self._run_id, None, "WARNING", "FETCH_RETRY", msg)

    # -- main loop -------------------------------------------------------------
    def run(self, max_items: int | None = None) -> RunResult:
        started = time.monotonic()
        self.store.acquire_lock()
        run_id, crashed = self.store.start_run(self.source.source_id, self.processor.label)
        self._run_id = run_id
        result = RunResult(run_id=run_id, source_id=self.source.source_id, ai_mode=self.processor.label)
        result.resumed_after_crash = crashed
        store, sid = self.store, self.source.source_id

        try:
            store.log(run_id, None, "INFO", "RUN_STARTED", f"source={self.source.describe()} ai={self.processor.label}")
            for old in crashed:
                self.progress(f"Run {old} stopped without closing (crash or kill). Resuming from the checkpoint.")
            before = store.counts(sid)
            if before["COMPLETED"] or before["PENDING"]:
                self.progress(
                    f"Checkpoint: {before['COMPLETED']} completed, {before['PENDING']} pending, "
                    f"{before['FAILED']} failed"
                )
                store.log(
                    run_id,
                    None,
                    "INFO",
                    "RESUME",
                    f"State has {before['COMPLETED']} completed, {before['PENDING']} pending, "
                    f"{before['FAILED']} failed items.",
                )

            result.requeued = store.requeue_failed(
                sid, run_id, self.settings.max_item_attempts, include_permanent=self.retry_failed
            )
            self._discover(result)
            self._process_all(result, max_items)
            result.status = result.status if result.status != "RUNNING" else "COMPLETED"
        except SimulatedCrash:
            raise  # leave the run RUNNING, exactly like a killed process would
        except KeyboardInterrupt:
            result.status, result.stop_reason = "INTERRUPTED", "second Ctrl+C"
        except Exception as exc:
            result.status, result.stop_reason = "FAILED", f"{exc.__class__.__name__}: {exc}"
            store.log(run_id, None, "ERROR", "RUN_FAILED", result.stop_reason)
            self._close_run(result, started)
            raise

        self._close_run(result, started)
        return result

    def _close_run(self, result: RunResult, started: float) -> None:
        store = self.store
        result.counts = store.counts(result.source_id)
        result.ai_calls = self.processor.usage.calls
        result.input_tokens = self.processor.usage.input_tokens
        result.output_tokens = self.processor.usage.output_tokens
        result.ai_degraded = self.processor.degraded_items
        fetcher = getattr(self.source, "fetcher", None)
        if fetcher is not None:
            result.fetch_requests = fetcher.requests_made
            result.fetch_retries = fetcher.retries
        result.duration_s = round(time.monotonic() - started, 2)
        store.finish_run(result.run_id, result.status, result.stats())
        store.log(
            result.run_id,
            None,
            "INFO" if result.status == "COMPLETED" else "WARNING",
            f"RUN_{result.status}",
            f"processed={result.processed} completed={result.completed} failed={result.failed} "
            f"pending={result.counts.get('PENDING', 0)} {result.stop_reason}".strip(),
        )
        if self.write_reports:
            from .reporter import generate_reports

            try:
                paths = generate_reports(store, result.source_id, store.get_run(result.run_id), self.settings)
                result.report_paths = {k: str(v) for k, v in paths.items()}
                store.log(result.run_id, None, "INFO", "REPORT_WRITTEN", str(paths["xlsx"]))
            except Exception as exc:  # the data is safe in state.db; `main.py report` can retry
                store.log(result.run_id, None, "ERROR", "REPORT_FAILED", f"{exc.__class__.__name__}: {exc}")
                self.progress(f"Report failed: {exc}")
        store.release_lock()

    def _discover(self, result: RunResult) -> None:
        found = []
        try:
            for item in self.source.discover():
                found.append(item)
        except DiscoveryError as exc:
            result.discovery_error = str(exc)
            self.store.log(result.run_id, None, "ERROR", "DISCOVERY_PARTIAL", str(exc))
            self.progress(f"Discovery stopped early: {exc}")
        new, known = self.store.enqueue(result.source_id, found, result.run_id)
        result.discovered_new, result.discovered_known = new, known
        self.store.log(
            result.run_id, None, "INFO", "DISCOVERY", f"{len(found)} items found: {new} new, {known} already known"
        )
        self.progress(f"Discovery: {len(found)} items ({new} new, {known} already in state)")

    def _process_all(self, result: RunResult, max_items: int | None) -> None:
        cursor = 0
        while True:
            batch = self.store.next_batch(result.source_id, self.settings.batch_size, after_position=cursor)
            if not batch:
                return
            result.batches += 1
            self.store.log(
                result.run_id,
                None,
                "INFO",
                "BATCH_STARTED",
                f"batch {result.batches}: {len(batch)} items from position {batch[0].position}",
            )
            for item in batch:
                if self.stop_requested():
                    result.status, result.stop_reason = "INTERRUPTED", "stop requested"
                    return
                if max_items is not None and result.processed >= max_items:
                    result.status, result.stop_reason = "INTERRUPTED", f"--max-items {max_items} reached"
                    return
                cursor = item.position
                self._process_one(item, result)

    def _process_one(self, item: WorkItem, result: RunResult) -> None:
        run_id = result.run_id
        result.processed += 1
        label = f"[{result.processed:>3}] {item.locator}"
        try:
            raw = self.source.fetch(item)
        except FetchError as exc:
            self.store.mark_failed(item, f"fetch: {exc}", exc.retryable, run_id)
            result.failed += 1
            self.progress(f"{label}  FAILED  {exc}")
            return

        try:
            processed = process_document(raw, self.processor, self.settings, now=datetime.now(UTC))
        except RecordRejected as exc:
            self.store.mark_failed(item, f"rejected: {exc}", False, run_id)
            result.failed += 1
            self.progress(f"{label}  FAILED  rejected: {exc}")
            return
        except AIError as exc:  # only reaches here with AI_FAILURE_POLICY=fail
            self.store.mark_failed(item, f"ai: {exc}", exc.retryable, run_id)
            result.failed += 1
            self.progress(f"{label}  FAILED  ai: {exc}")
            return

        if self.crash_after is not None and result.completed >= self.crash_after:
            # Work is done but not committed: the worst possible moment to die.
            self.progress(f"{label}  !! simulated crash before commit")
            if self.hard_crash:
                os._exit(137)
            raise SimulatedCrash(item.item_key)

        for note in processed.enrichment.notes:
            self.store.log(run_id, item.item_key, "WARNING", "AI_NOTE", note)
        self.store.mark_completed(item, processed.record, run_id, content_hash(raw.content))
        result.completed += 1
        rec = processed.record
        n = len(rec.anomalies)
        flags = f"{n} flag{'s' if n != 1 else ''}" if n else "clean"
        self.progress(f"{label}  OK  {rec.sku}  {rec.category}  {flags}")
