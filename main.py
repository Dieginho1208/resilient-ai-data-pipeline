"""Command line entry point.

    python main.py run --source mock            # full offline demo against the bundled mock site
    python main.py run --source docs            # supplier documents in samples/documents
    python main.py run --source web --url URL   # a real catalog (respect its terms and robots.txt)
    python main.py status                       # what's in state.db
    python main.py report                       # rebuild the last report from state.db
    python main.py mock-server --port 8765      # serve the mock site to poke at in a browser
    python main.py reset --yes                  # delete state.db and start over

Ctrl+C once: finish the current item, write the report, exit. The next `run`
resumes from the first unconfirmed item.
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from pipeline.ai_processor import AIProcessor
from pipeline.checkpoint import CheckpointStore, StateLocked
from pipeline.config import Settings, load_settings
from pipeline.extractor import DocumentFolderSource, Source, WebCatalogSource
from pipeline.fetchers import BrowserFetcher, HttpFetcher
from pipeline.mock_site import MockSite
from pipeline.reporter import generate_reports
from pipeline.runner import PipelineRunner

DEFAULT_DOCS = Path(__file__).parent / "samples" / "documents"


class StopFlag:
    """First Ctrl+C/SIGTERM: stop after the current item. Second Ctrl+C: stop now."""

    def __init__(self) -> None:
        self.requested = False

    def __call__(self) -> bool:
        return self.requested

    def install(self) -> None:
        def handler(signum: int, _frame: object) -> None:
            if self.requested and signum == signal.SIGINT:
                raise KeyboardInterrupt
            self.requested = True
            print("\nStop requested: finishing the current item, then saving the report...", flush=True)

        signal.signal(signal.SIGINT, handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, handler)


def build_settings(args: argparse.Namespace) -> Settings:
    settings = load_settings()
    return settings.with_overrides(
        state_db=Path(args.db) if getattr(args, "db", None) else None,
        output_dir=Path(args.out) if getattr(args, "out", None) else None,
        batch_size=getattr(args, "batch_size", None),
        ai_mode=getattr(args, "ai_mode", None),
        request_delay=getattr(args, "delay", None),
    )


def build_source(args: argparse.Namespace, settings: Settings, stack: ExitStack) -> Source:
    if args.source == "docs":
        return DocumentFolderSource(args.docs_dir or DEFAULT_DOCS)

    fetcher = BrowserFetcher(settings) if args.renderer == "browser" else HttpFetcher(settings)
    stack.callback(fetcher.close)

    if args.source == "mock":
        site = stack.enter_context(MockSite(port=args.mock_port, latency=args.mock_latency))
        print(f"Mock supplier site running at {site.base_url}")
        return WebCatalogSource(site.base_url, fetcher, source_id="mock-catalog")

    if not args.url:
        raise SystemExit("--url is required with --source web")
    return WebCatalogSource(
        args.url,
        fetcher,
        source_id=args.source_id,
        start_path=args.start_path,
        product_pattern=args.product_pattern,
    )


def print_result(result, settings: Settings) -> None:
    c = result.counts
    print()
    print(f"Run {result.run_id}: {result.status}{' (' + result.stop_reason + ')' if result.stop_reason else ''}")
    print(f"  AI enrichment : {result.ai_mode}")
    print(
        f"  This run      : {result.processed} processed, {result.completed} completed, {result.failed} failed "
        f"in {result.duration_s}s ({result.fetch_retries} HTTP retries)"
    )
    print(
        f"  State         : {c.get('COMPLETED', 0)} completed, {c.get('FAILED', 0)} failed, "
        f"{c.get('PENDING', 0)} pending of {c.get('TOTAL', 0)} items"
    )
    if result.ai_calls:
        print(
            f"  Claude usage  : {result.ai_calls} calls, "
            f"{result.input_tokens:,} in / {result.output_tokens:,} out tokens"
        )
    for name, path in result.report_paths.items():
        print(f"  Report ({name:<8}): {path}")
    if c.get("PENDING"):
        print("\nRun the same command again to resume from the first unconfirmed item.")


def cmd_run(args: argparse.Namespace) -> int:
    settings = build_settings(args)
    stop = StopFlag()
    stop.install()
    with ExitStack() as stack:
        source = build_source(args, settings, stack)
        store = stack.enter_context(CheckpointStore(settings.state_db))
        processor = AIProcessor(settings)
        print(f"State file: {settings.state_db}   AI: {processor.label}")
        runner = PipelineRunner(
            settings,
            store,
            source,
            processor,
            stop_requested=stop,
            retry_failed=args.retry_failed,
            crash_after=args.simulate_crash_after,
            hard_crash=True,
            progress=None if args.quiet else (lambda msg: print(msg, flush=True)),
        )
        try:
            result = runner.run(max_items=args.max_items)
        except StateLocked as exc:
            print(f"Another run is using this state file: {exc}", file=sys.stderr)
            return 3
        print_result(result, settings)
        return 0 if result.status in ("COMPLETED", "INTERRUPTED") else 1


def cmd_status(args: argparse.Namespace) -> int:
    settings = build_settings(args)
    if not settings.state_db.exists():
        print(f"No state yet at {settings.state_db}. Run `python main.py run --source mock` first.")
        return 0
    with CheckpointStore(settings.state_db) as store:
        for sid in store.sources():
            c = store.counts(sid)
            print(
                f"{sid}: {c['COMPLETED']} completed, {c['FAILED']} failed, {c['PENDING']} pending "
                f"({c['TOTAL']} total, {store.record_count(sid)} records)"
            )
        print("\nRecent runs:")
        for run in store.runs(limit=8):
            s = run["stats"]
            print(
                f"  {run['run_id']}  {run['status']:<11} {run['source_id']:<20} "
                f"processed={s.get('processed', '-')} completed={s.get('completed', '-')} failed={s.get('failed', '-')}"
            )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    settings = build_settings(args)
    with CheckpointStore(settings.state_db) as store:
        run = store.last_run(args.source_id)
        if run is None:
            print("No runs found.")
            return 1
        paths = generate_reports(store, run["source_id"], run, settings)
    for name, path in paths.items():
        print(f"{name:<8} {path}")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    settings = build_settings(args)
    if not args.yes:
        print("This deletes the checkpoint state. Re-run with --yes to confirm.")
        return 1
    for suffix in ("", "-wal", "-shm"):
        Path(f"{settings.state_db}{suffix}").unlink(missing_ok=True)
    print(f"Deleted {settings.state_db}")
    return 0


def cmd_mock_server(args: argparse.Namespace) -> int:
    with MockSite(port=args.port, faults=not args.no_faults) as site:
        print(f"Mock supplier site at {site.base_url}/catalog (Ctrl+C to stop)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resilient AI data pipeline")
    parser.add_argument("--db", help="state database path (default: data/state.db or STATE_DB)")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="extract, enrich and report (resumes automatically)")
    run.add_argument("--source", choices=("mock", "docs", "web"), default="mock")
    run.add_argument("--url", help="catalog base URL for --source web")
    run.add_argument("--source-id", help="stable name for this source in state.db")
    run.add_argument("--start-path", default="/catalog", help="listing page path for --source web")
    run.add_argument("--product-pattern", default=r"^/product/", help="regex for product links")
    run.add_argument("--docs-dir", help="folder of documents for --source docs")
    run.add_argument("--renderer", choices=("http", "browser"), default="http")
    run.add_argument("--batch-size", type=int)
    run.add_argument("--max-items", type=int, help="stop after N items (simulates an interruption)")
    run.add_argument(
        "--simulate-crash-after",
        type=int,
        metavar="N",
        help="hard-kill the process after N items, between processing and commit",
    )
    run.add_argument("--retry-failed", action="store_true", help="also retry permanently failed items")
    run.add_argument("--ai-mode", choices=("auto", "claude", "mock"))
    run.add_argument("--delay", type=float, help="seconds between requests (politeness)")
    run.add_argument("--out", help="report output folder")
    run.add_argument("--mock-port", type=int, default=0)
    run.add_argument("--mock-latency", type=float, default=0.0)
    run.add_argument("--quiet", action="store_true")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="show items and recent runs")
    status.set_defaults(func=cmd_status)

    report = sub.add_parser("report", help="rebuild the latest report from state.db")
    report.add_argument("--source-id")
    report.add_argument("--out")
    report.set_defaults(func=cmd_report)

    reset = sub.add_parser("reset", help="delete state.db")
    reset.add_argument("--yes", action="store_true")
    reset.set_defaults(func=cmd_reset)

    mock = sub.add_parser("mock-server", help="serve the mock supplier site")
    mock.add_argument("--port", type=int, default=8765)
    mock.add_argument("--no-faults", action="store_true")
    mock.set_defaults(func=cmd_mock_server)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:  # bad settings
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
