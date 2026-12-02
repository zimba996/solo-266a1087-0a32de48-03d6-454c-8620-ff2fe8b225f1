"""Regression tests for the eviction-vs-concurrent-PUT victim race.

The original bug: with a full cache, replacement selected a victim page while
another PUT to that *same* page was in flight. A writer that had already
obtained the victim entry could commit its new revision after the eviction had
taken its snapshot (the eviction did its disk I/O without the entry lock and
removed the entry shortly after). The evicted object -- carrying the PUT's
returned revision -- was then discarded, so a later read (and a restart over
the same data volume) served the older revision.

The fix serializes the claim with the write commit via the entry lock and a
write-side re-check (``evicting``/``evicted`` fence), and flushes the victim's
final revision before removal.
"""

from __future__ import annotations

import threading
import time

import pytest

from app.faults import FaultController
from app.pool import BufferPool, EvictionError
from app.storage import PageStorage


# ---------------------------------------------------------------------------
# Test instrumentation: a reentrant-lock proxy that can park one named
# thread's Nth acquire at a chosen point, letting a test force the exact
# check-then-commit interleaving that is otherwise a narrow scheduling race.
# ---------------------------------------------------------------------------
class ScriptedRLock:
    def __init__(self, pause_thread: str, pause_acquire_no: int, gate: threading.Event):
        self._lock = threading.RLock()
        self._pause_thread = pause_thread
        self._pause_no = pause_acquire_no
        self._gate = gate
        self._counts: dict[str, int] = {}
        self._counts_lock = threading.Lock()
        self._paused = False

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        name = threading.current_thread().name
        with self._counts_lock:
            n = self._counts.get(name, 0) + 1
            self._counts[name] = n
            should_pause = (
                name == self._pause_thread and n == self._pause_no and not self._paused
            )
            if should_pause:
                self._paused = True
        if should_pause:
            assert self._gate.wait(timeout=20), "scripted lock gate timed out"
        if timeout >= 0:
            return self._lock.acquire(blocking, timeout)
        return self._lock.acquire(blocking)

    def release(self) -> None:
        self._lock.release()

    def _is_owned(self) -> bool:
        return self._lock._is_owned()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def _make_pool(tmp_path, max_cached_pages=1, page_size=64, delay=0.0, fail=False):
    faults = FaultController(delay_seconds=delay, fail=fail)
    storage = PageStorage(str(tmp_path / "data"), page_size, faults)
    bp = BufferPool(storage, faults, max_cached_pages)
    return bp, faults, storage


def _install_gated_victim_write(storage, page_id: str):
    """Wrap storage.write so the victim's eviction flush blocks on a gate."""
    flush_inside = threading.Event()
    release_flush = threading.Event()
    original = storage.write

    def gated_write(pid: str, revision: int, data: bytes) -> None:
        if pid == page_id:
            flush_inside.set()
            assert release_flush.wait(timeout=20), "flush gate timed out"
        original(pid, revision, data)

    storage.write = gated_write  # type: ignore[method-assign]
    return flush_inside, release_flush


def _install_commit_pause(entry, thread_name: str, acquire_no: int = 2):
    """Replace ``entry.lock``/``entry.cond`` with a scripted pair."""
    gate = threading.Event()
    scripted = ScriptedRLock(thread_name, acquire_no, gate)
    entry.lock = scripted  # type: ignore[assignment]
    entry.cond = threading.Condition(scripted)
    return gate


# ---------------------------------------------------------------------------
# Deterministic reproduction of the original hole, now must stay correct.
# ---------------------------------------------------------------------------
def test_eviction_gap_writer_commit_is_fenced_and_revision_survives(tmp_path):
    bp, _faults, storage = _make_pool(tmp_path, max_cached_pages=1)

    # v: rev1 durable, then a dirty rev2 that the eviction will snapshot.
    bp.write_page("v", b"v-base-01")
    bp.flush_page("v")
    bp.write_page("v", b"v-dirty-2")
    victim = bp._pages["v"]

    flush_inside, release_flush = _install_gated_victim_write(storage, "v")
    # WRITER's first entry-lock section is the evicting check inside
    # _wait_if_evicting; its second is the write_page commit we park.
    commit_gate = _install_commit_pause(victim, "RACE-WRITER", acquire_no=2)

    payload = b"RACE-WINNING-PAYLOAD-99"
    box: dict = {}

    def evictor() -> None:
        threading.current_thread().name = "RACE-EVICTOR"
        box["evict"] = bp.write_page("newpage", b"new-page")

    def writer() -> None:
        threading.current_thread().name = "RACE-WRITER"
        box["put"] = bp.write_page("v", payload)

    t_w = threading.Thread(target=writer)
    t_e = threading.Thread(target=evictor)
    t_w.start()
    time.sleep(0.15)  # writer passes its evicting check and parks at commit
    t_e.start()

    assert flush_inside.wait(timeout=10), "eviction never reached its flush"
    # Eviction has claimed v and snapshotted rev2; release the parked commit.
    commit_gate.set()
    time.sleep(0.25)  # let the fenced writer bail into its re-obtain wait
    release_flush.set()

    t_e.join(timeout=15)
    t_w.join(timeout=15)
    assert not t_e.is_alive(), "evictor thread deadlocked"
    assert not t_w.is_alive(), "writer thread deadlocked"

    # Both requests succeed on a healthy disk.
    assert "evict" in box, f"capacity request failed: {box.get('evict_err')}"
    assert "put" in box, f"victim PUT failed: {box.get('put_err')}"
    put_revision = box["put"]["revision"]

    # The eviction committed exactly the revision it snapshotted (rev2).
    on_disk_at_eviction = storage.read("v")
    assert on_disk_at_eviction.revision == 2
    assert on_disk_at_eviction.data.startswith(b"v-dirty-2")

    # The decisive symptom from the bug report: the read after the PUT must
    # return the PUT's own revision and payload, never the stale evicted copy.
    view = bp.read_page("v")
    assert view["revision"] == put_revision
    assert view["data"].startswith(payload)

    # Flush the surviving revision and restart over the same data volume.
    bp.flush_page("v")
    _faults2 = FaultController()
    storage2 = PageStorage(str(tmp_path / "data"), 64, _faults2)
    bp2 = BufferPool(storage2, _faults2, max_cached_pages=1)
    restarted = bp2.read_page("v")
    assert restarted["revision"] == put_revision
    assert restarted["data"].startswith(payload)


def test_victim_put_committed_before_claim_is_flushed_by_eviction(tmp_path):
    """The PUT revision that is current when eviction claims the page must be
    the revision the eviction writes; restart must read that very version."""
    bp, _faults, storage = _make_pool(tmp_path, max_cached_pages=2)
    bp.write_page("v", b"v-base")
    bp.write_page("o", b"o-base")
    bp.flush_page("v")
    bp.flush_page("o")
    # The raced PUT updates the victim to a fresh revision.
    result = bp.write_page("v", b"PUT-REVISION-CONTENT")
    assert result["revision"] == 2
    # Restore LRU order [v, o]: writing v moved it to MRU; touching o again
    # makes o MRU and leaves v as the LRU victim.
    bp.read_page("o")

    # Full cache: the new PUT evicts LRU page v, whose current revision is 2.
    bp.write_page("new", b"new")

    on_disk = storage.read("v")
    assert on_disk.revision == 2
    assert on_disk.data.startswith(b"PUT-REVISION-CONTENT")

    view = bp.read_page("v")
    assert view["revision"] == 2 and view["data"].startswith(b"PUT-REVISION-CONTENT")

    faults2 = FaultController()
    storage2 = PageStorage(str(tmp_path / "data"), 64, faults2)
    bp2 = BufferPool(storage2, faults2, max_cached_pages=2)
    restarted = bp2.read_page("v")
    assert restarted["revision"] == 2
    assert restarted["data"].startswith(b"PUT-REVISION-CONTENT")


def test_eviction_flush_failure_with_concurrent_victim_put_preserves_both(tmp_path):
    bp, faults, storage = _make_pool(tmp_path, max_cached_pages=1)
    bp.write_page("v", b"v-base-01")
    bp.flush_page("v")  # rev1 durable
    bp.write_page("v", b"v-dirty-2")  # rev2 dirty
    faults.configure(fail=True)  # every disk write now fails

    victim = bp._pages["v"]
    flush_inside, release_flush = _install_gated_victim_write(storage, "v")
    commit_gate = _install_commit_pause(victim, "RACE-WRITER-F", acquire_no=2)

    payload = b"VICTIM-UPDATE-DURABLE-IN-MEMORY"
    box: dict = {}

    def evictor() -> None:
        threading.current_thread().name = "RACE-EVICTOR-F"
        try:
            box["evict"] = bp.write_page("newpage", b"new-page")
        except EvictionError as exc:
            box["evict_error"] = exc

    def writer() -> None:
        threading.current_thread().name = "RACE-WRITER-F"
        try:
            box["put"] = bp.write_page("v", payload)
        except Exception as exc:  # noqa: BLE001 - recorded for assertions
            box["put_error"] = exc

    t_w = threading.Thread(target=writer)
    t_e = threading.Thread(target=evictor)
    t_w.start()
    time.sleep(0.15)
    t_e.start()

    assert flush_inside.wait(timeout=10)
    commit_gate.set()
    time.sleep(0.25)
    release_flush.set()  # the gated write now hits the injected failure

    t_e.join(timeout=15)
    t_w.join(timeout=15)
    assert not t_e.is_alive() and not t_w.is_alive()

    # The request that needed room is told replacement failed, naming victim v.
    assert "evict_error" in box, "expected EvictionError from the capacity request"
    assert box["evict_error"].page_id == "v"
    assert "evict" not in box
    # The concurrent victim PUT still succeeds (writes are memory-only) and its
    # update is preserved in the retained victim page.
    assert "put" in box, f"victim PUT failed: {box.get('put_error')!r}"
    put_revision = box["put"]["revision"]

    stats = bp.stats()
    assert stats["cached_pages"] == 1
    assert stats["cached_page_ids"] == ["v"]
    view = bp.read_page("v")
    assert view["revision"] == put_revision
    assert view["data"].startswith(payload)

    # Disk recovered: the next replacement flushes the preserved update and
    # a restart over the same volume reads it back.
    faults.configure(fail=False)
    bp.write_page("newpage-2", b"new-page-2")  # evicts v successfully
    assert storage.read("v").data.startswith(payload)

    faults2 = FaultController()
    storage2 = PageStorage(str(tmp_path / "data"), 64, faults2)
    bp2 = BufferPool(storage2, faults2, max_cached_pages=1)
    restarted = bp2.read_page("v")
    assert restarted["data"].startswith(payload)


def test_race_hammer_many_interleavings(tmp_path):
    """High-volume barrier-started interleavings must never lose a PUT revision."""
    for i in range(25):
        bp, _faults, storage = _make_pool(
            tmp_path / f"iter-{i}", max_cached_pages=1, page_size=64, delay=0.02
        )
        bp.write_page("v", b"v-base-01")
        bp.flush_page("v")
        bp.write_page("v", b"v-dirty-base")
        payload = f"HAMMER-PAYLOAD-{i:04d}".encode()

        box: dict = {}
        barrier = threading.Barrier(2)

        def evict_new() -> None:
            barrier.wait()
            try:
                box["evict"] = bp.write_page(f"new{i}", b"new")
            except EvictionError:
                box["evict_err"] = "eviction failed on healthy disk"

        def put_victim() -> None:
            barrier.wait()
            box["put"] = bp.write_page("v", payload)

        t1 = threading.Thread(target=evict_new)
        t2 = threading.Thread(target=put_victim)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)
        assert not t1.is_alive() and not t2.is_alive(), f"iter {i} deadlock"
        assert "evict" in box, f"iter {i} eviction failed: {box.get('evict_err')}"
        assert "put" in box

        view = bp.read_page("v")
        assert view["revision"] == box["put"]["revision"], f"iter {i} revision mismatch"
        assert view["data"].startswith(payload), (
            f"iter {i} stale read: rev={view['revision']} "
            f"head={bytes(view['data'][:24])!r}"
        )
