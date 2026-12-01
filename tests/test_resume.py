"""The core promise: stop anywhere, resume, and end with exactly one record per item."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from pipeline.checkpoint import CheckpointStore
from pipeline.mock_site import MockSite
from pipeline.mock_site.catalog import GONE, PRODUCTS
from pipeline.runner import SimulatedCrash
from tests.conftest import ROOT, make_runner

EXPECTED_ITEMS = len(PRODUCTS)  # duplicates in the catalog links are deduped at discovery
EXPECTED_FAILED = len(GONE) + 1  # the 404 page + the page with no SKU
EXPECTED_RECORDS = EXPECTED_ITEMS - EXPECTED_FAILED


def comparable(records):
    """Records minus fields that legitimately differ between runs (timestamps, host:port)."""
    return {
        r.item_key: r.model_dump(exclude={"extracted_at", "source_locator", "anomalies"})
        | {"flags": sorted(a.code for a in r.anomalies)}
        for r in records
    }


def assert_no_duplicates(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    keys = [row[0] for row in conn.execute("SELECT item_key FROM records")]
    assert len(keys) == len(set(keys))
    item_keys = [row[0] for row in conn.execute("SELECT item_key FROM items")]
    assert len(item_keys) == len(set(item_keys))
    conn.close()


def test_uninterrupted_run(settings, store, site):
    result = make_runner(settings, store, site.base_url).run()
    assert result.status == "COMPLETED"
    assert result.counts == {
        "PENDING": 0,
        "COMPLETED": EXPECTED_RECORDS,
        "FAILED": EXPECTED_FAILED,
        "TOTAL": EXPECTED_ITEMS,
    }
    assert store.record_count("mock-catalog") == EXPECTED_RECORDS


@pytest.mark.parametrize("crash_after", [0, 1, 7, 20, EXPECTED_RECORDS - 1])
def test_crash_before_commit_then_resume(tmp_path, settings, crash_after):
    # Reference: a clean run on its own database.
    ref_settings = settings.with_overrides(state_db=tmp_path / "ref.db", output_dir=tmp_path / "ref_out")
    with MockSite() as ref_site, CheckpointStore(ref_settings.state_db) as ref_store:
        make_runner(ref_settings, ref_store, ref_site.base_url, write_reports=False).run()
        expected = comparable(ref_store.records("mock-catalog"))

    with MockSite() as site:
        with CheckpointStore(settings.state_db) as store:
            runner = make_runner(settings, store, site.base_url, crash_after=crash_after, write_reports=False)
            with pytest.raises(SimulatedCrash) as crashed:
                runner.run()
            crashed_key = str(crashed.value)
            # The item that "died" mid-flight has no record and is still PENDING.
            assert store.get_item(crashed_key).status.value == "PENDING"
            assert store.record_count("mock-catalog") == crash_after

        with CheckpointStore(settings.state_db) as store:  # a brand new process, in effect
            result = make_runner(settings, store, site.base_url, write_reports=False).run()
            assert result.resumed_after_crash, "the RUNNING run should be detected as crashed"
            assert result.discovered_new == 0
            assert result.completed == EXPECTED_RECORDS - crash_after
            assert comparable(store.records("mock-catalog")) == expected
            assert store.get_item(crashed_key).status.value == "COMPLETED"

    assert_no_duplicates(settings.state_db)


def test_resume_picks_up_at_the_first_unconfirmed_item(settings, store, site):
    first = make_runner(settings, store, site.base_url, write_reports=False).run(max_items=12)
    assert first.status == "INTERRUPTED"
    assert first.processed == 12
    done_positions = sorted(i.position for i in store.items("mock-catalog") if i.status.value != "PENDING")
    pending = store.next_batch("mock-catalog", 100)
    assert pending[0].position == done_positions[-1] + 1  # nothing skipped
    assert len(done_positions) + len(pending) == EXPECTED_ITEMS

    order = []
    runner = make_runner(settings, store, site.base_url, write_reports=False, progress=lambda msg: order.append(msg))
    second = runner.run()
    assert second.processed == EXPECTED_ITEMS - 12
    processed_locators = [m.split()[2] for m in order if m.startswith("[")]
    assert processed_locators == [i.locator for i in pending]  # same order, starting at the next item
    assert store.record_count("mock-catalog") == EXPECTED_RECORDS


def test_graceful_stop_flag(settings, store, site):
    calls = {"n": 0}

    def stop_after_five():
        calls["n"] += 1
        return calls["n"] > 5

    result = make_runner(settings, store, site.base_url, stop_requested=stop_after_five).run()
    assert result.status == "INTERRUPTED"
    assert result.processed == 5
    assert result.report_paths  # a partial report is still written
    again = make_runner(settings, store, site.base_url).run()
    assert again.status == "COMPLETED"
    assert store.record_count("mock-catalog") == EXPECTED_RECORDS


def test_rerun_of_finished_job_does_nothing(settings, store, site):
    make_runner(settings, store, site.base_url, write_reports=False).run()
    again = make_runner(settings, store, site.base_url, write_reports=False).run()
    assert again.processed == 0
    assert again.discovered_known == EXPECTED_ITEMS
    assert store.record_count("mock-catalog") == EXPECTED_RECORDS


def test_retry_failed_reprocesses_only_failures(settings, store, site):
    make_runner(settings, store, site.base_url, write_reports=False).run()
    again = make_runner(settings, store, site.base_url, write_reports=False, retry_failed=True).run()
    assert again.requeued == EXPECTED_FAILED
    assert again.processed == EXPECTED_FAILED
    assert store.record_count("mock-catalog") == EXPECTED_RECORDS
    assert_no_duplicates(settings.state_db)


def _cli(tmp_path: Path, *args: str, **popen) -> subprocess.Popen:
    env = {
        **os.environ,
        "STATE_DB": str(tmp_path / "state.db"),
        "OUTPUT_DIR": str(tmp_path / "out"),
        "AI_MODE": "mock",
        "FETCH_BACKOFF_BASE": "0",
        "FETCH_BACKOFF_MAX": "0",
        "PYTHONUNBUFFERED": "1",
    }
    env.pop("ANTHROPIC_API_KEY", None)
    return subprocess.Popen(  # noqa: S603 - fixed argv, our own CLI
        [sys.executable, str(ROOT / "main.py"), *args],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **popen,
    )


def test_hard_process_exit_then_resume(tmp_path):
    proc = _cli(tmp_path, "run", "--source", "mock", "--simulate-crash-after", "9")
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 137, out
    assert "simulated crash before commit" in out

    proc = _cli(tmp_path, "run", "--source", "mock")
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0, out
    assert "COMPLETED" in out
    with CheckpointStore(tmp_path / "state.db") as store:
        assert store.record_count("mock-catalog") == EXPECTED_RECORDS
        assert Counter(r["status"] for r in store.runs()) == {"CRASHED": 1, "COMPLETED": 1}
    assert_no_duplicates(tmp_path / "state.db")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL is POSIX only")
def test_sigkill_mid_batch_then_resume(tmp_path):
    proc = _cli(tmp_path, "run", "--source", "mock", "--mock-latency", "0.05", "--quiet")
    db = tmp_path / "state.db"
    deadline = time.monotonic() + 60
    completed = 0
    while time.monotonic() < deadline and completed < 6:
        time.sleep(0.05)
        if db.exists():
            try:
                with sqlite3.connect(db, timeout=1) as conn:
                    completed = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            except sqlite3.OperationalError:
                continue
    assert completed >= 6, "pipeline did not make progress"
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    assert proc.returncode == -signal.SIGKILL

    proc = _cli(tmp_path, "run", "--source", "mock", "--quiet")
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0, out
    with CheckpointStore(db) as store:
        assert store.record_count("mock-catalog") == EXPECTED_RECORDS
        assert store.counts("mock-catalog")["PENDING"] == 0
    assert_no_duplicates(db)
