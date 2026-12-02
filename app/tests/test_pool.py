"""Core buffer-pool semantics: revisions, flushing, eviction and recovery."""

from __future__ import annotations

import pytest

from app.faults import DiskWriteError, FaultController
from app.pool import BufferPool, EvictionError, PageNotFound
from app.storage import PageStorage


def test_write_stays_in_memory_and_revisions_advance(pool_factory):
    bp, faults, storage = pool_factory()
    r1 = bp.write_page("p1", b"hello")
    assert r1["revision"] == 1 and r1["flushed_revision"] == 0 and r1["dirty"] is True
    r2 = bp.write_page("p1", b"world")
    assert r2["revision"] == 2 and r2["flushed_revision"] == 0
    assert storage.exists("p1") is False  # nothing on disk yet
    view = bp.read_page("p1")
    assert view["data"].startswith(b"world")
    assert view["revision"] == 2 and view["flushed_revision"] == 0


def test_flush_acknowledges_only_revision_actually_written(pool_factory):
    bp, faults, storage = pool_factory()
    bp.write_page("p1", b"v1")
    f1 = bp.flush_page("p1")
    assert f1["newly_flushed_revision"] == 1
    assert f1["from_revision"] == 0 and f1["flushed_revision"] == 1 and f1["dirty"] is False

    # A second flush with no new writes writes nothing.
    f2 = bp.flush_page("p1")
    assert f2["newly_flushed_revision"] is None and f2["flushed_revision"] == 1

    on_disk = storage.read("p1")
    assert on_disk.revision == 1 and on_disk.data.startswith(b"v1")


def test_read_missing_page_raises(pool_factory):
    bp, *_ = pool_factory()
    with pytest.raises(PageNotFound):
        bp.read_page("nope")


def test_page_size_enforced(pool_factory):
    bp, *_ = pool_factory(page_size=16)
    bp.write_page("p", b"x" * 16)  # exact fit
    with pytest.raises(ValueError):
        bp.write_page("p", b"x" * 17)


def test_eviction_requires_durable_revision_and_frees_slot(pool_factory):
    bp, faults, storage = pool_factory(max_cached_pages=2)
    bp.write_page("a", b"a1")
    bp.write_page("b", b"b1")
    bp.flush_page("a")
    bp.flush_page("b")
    # Cache full of clean pages; writing a third page must evict the LRU one.
    bp.write_page("c", b"c1")
    stats = bp.stats()
    assert stats["cached_pages"] == 2
    assert set(stats["cached_page_ids"]) == {"b", "c"}  # 'a' was LRU
    # Evicted page comes back from disk with its last flushed revision.
    view = bp.read_page("a")
    assert view["data"].startswith(b"a1") and view["revision"] == 1


def test_dirty_page_eviction_flushes_first(pool_factory):
    bp, faults, storage = pool_factory(max_cached_pages=2)
    bp.write_page("a", b"a1")  # dirty, never flushed
    bp.write_page("b", b"b1")
    bp.flush_page("b")
    # 'a' is the LRU and is dirty: replacement must flush it before dropping.
    bp.write_page("c", b"c1")
    assert storage.read("a").revision == 1
    assert "a" not in bp.stats()["cached_page_ids"]
    view = bp.read_page("a")
    assert view["revision"] == 1 and view["flushed_revision"] == 1


def test_replacement_failure_keeps_modifications_and_reports(pool_factory):
    bp, faults, storage = pool_factory(max_cached_pages=2)
    bp.write_page("a", b"a1")
    bp.write_page("b", b"b1")
    bp.flush_page("b")  # only b is durable; a is still dirty
    faults.configure(fail=True)
    with pytest.raises(EvictionError) as ei:
        bp.write_page("c", b"c1")
    assert ei.value.page_id == "a"

    # Cache contents and unflushed modifications are preserved.
    stats = bp.stats()
    assert stats["cached_pages"] == 2
    assert set(stats["cached_page_ids"]) == {"a", "b"}
    view = bp.read_page("a")
    assert view["data"].startswith(b"a1")
    assert view["revision"] == 1 and view["flushed_revision"] == 0
    assert storage.exists("a") is False  # nothing durable was written
    # Re-establish LRU order ('a' oldest) before the successful retry.
    bp.read_page("b")

    faults.configure(fail=False)
    # A subsequent replacement now succeeds and still flushes the preserved edit.
    bp.write_page("c", b"c1")
    assert storage.read("a").revision == 1
    assert storage.read("a").data.startswith(b"a1")


def test_flush_failure_leaves_page_dirty(pool_factory):
    bp, faults, storage = pool_factory()
    bp.write_page("p", b"v")
    faults.configure(fail=True)
    with pytest.raises(DiskWriteError):
        bp.flush_page("p")
    view = bp.read_page("p")
    assert view["dirty"] is True and view["flushed_revision"] == 0
    faults.configure(fail=False)
    f = bp.flush_page("p")
    assert f["newly_flushed_revision"] == 1


def test_restart_reads_last_flushed_version_only(tmp_data_dir):
    page_size = 64
    faults = FaultController()
    storage = PageStorage(tmp_data_dir, page_size, faults)
    bp = BufferPool(storage, faults, 2)
    bp.write_page("p", b"first")
    bp.flush_page("p")
    bp.write_page("p", b"second")
    bp.flush_page("p")
    bp.write_page("p", b"third-never-flushed")  # in-memory only

    # Simulate a full process restart: brand new storage + pool on same dir.
    faults2 = FaultController()
    storage2 = PageStorage(tmp_data_dir, page_size, faults2)
    bp2 = BufferPool(storage2, faults2, 2)
    view = bp2.read_page("p")
    assert view["data"].startswith(b"second")
    assert view["revision"] == 2 and view["flushed_revision"] == 2 and view["dirty"] is False
    with pytest.raises(PageNotFound):
        bp2.read_page("ghost")


def test_invalid_page_ids_rejected(pool_factory):
    bp, *_ = pool_factory()
    for bad in ["", "../escape", "a/b", "a\\b", ".hidden", "x\x00y"]:
        with pytest.raises(Exception):
            bp.read_page(bad)
