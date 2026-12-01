import json
import os
from datetime import UTC, datetime

import pytest

from pipeline.checkpoint import CheckpointStore, DiscoveredItem, StateConflict, StateLocked
from pipeline.schemas import Category, ItemStatus, ProductRecord, SourceType

SID = "src"


def discovered(*locators):
    return [DiscoveredItem(locator=loc, source_type=SourceType.WEB) for loc in locators]


def record_for(item, sku="AB-100"):
    return ProductRecord(
        item_key=item.item_key,
        source_type=SourceType.WEB,
        source_locator=item.locator,
        sku=sku,
        title="Thing one",
        category=Category.OTHER,
        category_confidence=0.5,
        extracted_at=datetime.now(UTC),
        extraction_mode="mock",
    )


def test_enqueue_is_idempotent_and_ordered(store):
    run_id, _ = store.start_run(SID, "mock")
    assert store.enqueue(SID, discovered("/a", "/b", "/c"), run_id) == (3, 0)
    assert store.enqueue(SID, discovered("/b", "/c", "/d"), run_id) == (1, 2)
    batch = store.next_batch(SID, 10)
    assert [i.locator for i in batch] == ["/a", "/b", "/c", "/d"]
    assert [i.position for i in batch] == sorted(i.position for i in batch)
    assert store.counts(SID) == {"PENDING": 4, "COMPLETED": 0, "FAILED": 0, "TOTAL": 4}


def test_complete_is_atomic_and_exactly_once(store):
    run_id, _ = store.start_run(SID, "mock")
    store.enqueue(SID, discovered("/a"), run_id)
    item = store.next_batch(SID, 1)[0]
    store.mark_completed(item, record_for(item), run_id, "hash")
    assert store.get_item(item.item_key).status == ItemStatus.COMPLETED
    with pytest.raises(StateConflict):
        store.mark_completed(item, record_for(item), run_id, "hash")
    assert store.record_count(SID) == 1


def test_failed_record_write_rolls_back_the_status_change(store, monkeypatch):
    run_id, _ = store.start_run(SID, "mock")
    store.enqueue(SID, discovered("/a"), run_id)
    item = store.next_batch(SID, 1)[0]
    rec = record_for(item)
    monkeypatch.setattr(ProductRecord, "model_dump_json", lambda self: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.mark_completed(item, rec, run_id, "hash")
    assert store.get_item(item.item_key).status == ItemStatus.PENDING
    assert store.record_count(SID) == 0


def test_record_must_match_item(store):
    run_id, _ = store.start_run(SID, "mock")
    store.enqueue(SID, discovered("/a", "/b"), run_id)
    a, b = store.next_batch(SID, 2)
    with pytest.raises(ValueError):
        store.mark_completed(a, record_for(b), run_id, "hash")


def test_requeue_only_retryable_under_the_cap(store):
    run_id, _ = store.start_run(SID, "mock")
    store.enqueue(SID, discovered("/temp", "/gone", "/tired"), run_id)
    temp, gone, tired = store.next_batch(SID, 3)
    store.mark_failed(temp, "fetch: HTTP 503 (gave up after 4 attempts)", True, run_id)
    store.mark_failed(gone, "fetch: HTTP 404", False, run_id)
    store.mark_failed(tired, "fetch: timeout", True, run_id)
    store.conn.execute("UPDATE items SET attempts = 3 WHERE item_key = ?", (tired.item_key,))

    assert store.requeue_failed(SID, run_id, max_attempts=3) == 1
    assert store.get_item(temp.item_key).status == ItemStatus.PENDING
    assert store.get_item(gone.item_key).status == ItemStatus.FAILED
    assert store.requeue_failed(SID, run_id, max_attempts=3, include_permanent=True) == 2


def test_unfinished_run_is_marked_crashed(store):
    first, _ = store.start_run(SID, "mock")
    second, crashed = store.start_run(SID, "mock")
    assert crashed == [first]
    assert store.get_run(first)["status"] == "CRASHED"
    assert store.get_run(second)["status"] == "RUNNING"
    events = [a["event"] for a in store.audit(SID)]
    assert "RUN_CRASH_DETECTED" in events


def test_lock_blocks_a_live_second_writer(settings):
    with CheckpointStore(settings.state_db) as first:
        first.acquire_lock()
        holder = json.loads(first.conn.execute("SELECT value FROM meta WHERE key='lock'").fetchone()[0])
        holder["pid"] = os.getppid()  # a process that is certainly alive
        first.conn.execute("UPDATE meta SET value = ? WHERE key = 'lock'", (json.dumps(holder),))
        with CheckpointStore(settings.state_db) as second, pytest.raises(StateLocked):
            second.acquire_lock()


def test_stale_lock_from_dead_process_is_taken_over(settings):
    with CheckpointStore(settings.state_db) as store:
        store.acquire_lock()
        holder = json.loads(store.conn.execute("SELECT value FROM meta WHERE key='lock'").fetchone()[0])
        holder["pid"] = 2**22 + 12345  # not a running PID
        store.conn.execute("UPDATE meta SET value = ? WHERE key = 'lock'", (json.dumps(holder),))
        store._owns_lock = False
    with CheckpointStore(settings.state_db) as again:
        again.acquire_lock()  # no error
        again.release_lock()


def test_state_survives_reopen(settings):
    with CheckpointStore(settings.state_db) as store:
        run_id, _ = store.start_run(SID, "mock")
        store.enqueue(SID, discovered("/a", "/b"), run_id)
        item = store.next_batch(SID, 1)[0]
        store.mark_completed(item, record_for(item), run_id, "hash")
    with CheckpointStore(settings.state_db) as store:
        assert store.counts(SID)["COMPLETED"] == 1
        assert [i.locator for i in store.next_batch(SID, 10)] == ["/b"]
        assert store.records(SID)[0].sku == "AB-100"
