"""Concurrency behavior under slow/failing disk writes."""

from __future__ import annotations

import threading
import time

import pytest

from app.faults import FaultController
from app.pool import BufferPool, EvictionError
from app.storage import PageStorage


def _make_bp(tmp_path, max_cached_pages=3, page_size=64, delay=0.0):
    faults = FaultController(delay_seconds=delay)
    storage = PageStorage(str(tmp_path / "data"), page_size, faults)
    return BufferPool(storage, faults, max_cached_pages), faults, storage


def test_slow_flush_allows_same_page_rewrite(tmp_path):
    bp, faults, storage = _make_bp(tmp_path, delay=1.0)
    bp.write_page("p", b"rev1")

    flush_done = threading.Event()
    flush_box: dict = {}

    def do_flush():
        flush_box["result"] = bp.flush_page("p")
        flush_done.set()

    t = threading.Thread(target=do_flush)
    t.start()
    # Wait until the flush is genuinely inside the slow disk write.
    time.sleep(0.25)

    # The same page can be rewritten in memory while the old revision is
    # still being written; no global write lock blocks this.
    start = time.monotonic()
    write_result = bp.write_page("p", b"rev2")
    blocked_for = time.monotonic() - start
    assert blocked_for < 0.2, f"same-page rewrite was blocked for {blocked_for:.3f}s"
    assert write_result["revision"] == 2
    assert write_result["flushed_revision"] == 0  # not yet acknowledged durable

    # Other cached pages stay fully usable during the flush.
    bp.write_page("other", b"x")
    view = bp.read_page("other")
    assert view["data"].startswith(b"x")

    assert flush_done.wait(timeout=5)
    t.join(timeout=5)
    # The flush acknowledges only the revision it actually wrote (rev 1).
    assert flush_box["result"]["newly_flushed_revision"] == 1
    assert flush_box["result"]["dirty"] is True  # rev2 is still pending
    assert storage.read("p").revision == 1

    view = bp.read_page("p")
    assert view["data"].startswith(b"rev2")
    assert view["revision"] == 2 and view["flushed_revision"] == 1


def test_flush_revisions_reach_disk_in_order(tmp_path):
    bp, faults, storage = _make_bp(tmp_path, delay=0.3)
    bp.write_page("p", b"v1")
    bp.flush_page("p")
    bp.write_page("p", b"v2")
    f2 = bp.flush_page("p")
    bp.write_page("p", b"v3")
    f3 = bp.flush_page("p")
    assert f2["newly_flushed_revision"] == 2
    assert f3["newly_flushed_revision"] == 3
    assert storage.read("p").revision == 3
    assert storage.read("p").data.startswith(b"v3")


def test_concurrent_writers_keep_contiguous_revisions(tmp_path):
    bp, faults, storage = _make_bp(tmp_path, max_cached_pages=5)
    n = 20

    def writer(k):
        bp.write_page("hot", f"w{k}".encode())

    threads = [threading.Thread(target=writer, args=(k,)) for k in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    view = bp.read_page("hot")
    assert view["revision"] == n
    bp.flush_page("hot")
    assert storage.read("hot").revision == n


def test_replacement_failure_under_concurrency_preserves_victim(tmp_path):
    bp, faults, storage = _make_bp(tmp_path, max_cached_pages=2, delay=0.0)
    bp.write_page("a", b"a1")
    bp.write_page("b", b"b1")
    faults.configure(fail=True)

    errors = []

    def attempt(page):
        try:
            bp.write_page(page, b"new")
        except EvictionError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=attempt, args=(p,)) for p in ("c", "d", "e")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors, "at least one replacement was expected to fail"
    stats = bp.stats()
    assert stats["cached_pages"] <= 2
    # Original modifications survive intact.
    view_a = bp.read_page("a")
    assert view_a["data"].startswith(b"a1")
    view_b = bp.read_page("b")
    assert view_b["data"].startswith(b"b1")
