"""In-memory buffer pool with per-page locking and explicit flush/eviction.

Concurrency model (single process, multiple worker threads)
-----------------------------------------------------------
* ``_registry_lock`` guards the page dictionary and cache-size bookkeeping.
* Each :class:`PageEntry` has its own lock, so disk I/O for one page never
  blocks reads or writes of *other* cached pages.
* A flush holds the per-entry lock only long enough to snapshot the current
  revision and later to publish the flushed revision. The actual disk write
  happens without the entry lock, so a new write to the same page can land in
  memory while the previous revision is still being written (this is the
  explicit-flush path and its lock-free I/O is deliberate).
* A separate per-entry ``flush_lock`` serializes disk flushes of one page,
  guaranteeing that revisions reach the disk in order and that a slow flush
  cannot be overtaken by a faster one writing a newer revision.
* Eviction claims a victim by setting ``evicting`` under the entry lock while
  holding the registry lock. That flag is a write fence: every ``write_page``
  commits its revision *and* re-checks the flag inside the same entry-lock
  critical section; if the entry was claimed it aborts the commit and re-obtains
  the page (waiting for eviction to finish, then loading the durable revision
  or creating a fresh entry). A writer that commits before the claim is included
  in the eviction snapshot because claiming/snapshotting take the same lock.
  Thus the revision an eviction flushes is always the entry's final revision.
* A successfully evicted entry is popped from the registry and marked
  ``evicted`` (permanent, unlike ``evicting`` which is cleared afterwards) so
  any late writer still holding the old object retries instead of mutating a
  dead entry. Eviction may only remove a page once its current revision is
  durable (``revision == flushed_revision`` after the eviction flush). If that
  flush fails the victim is neither popped nor marked dead: it keeps all of its
  modifications, stays in the cache and the caller receives
  :class:`EvictionError`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .faults import FaultController
from .storage import PageStorage, validate_page_id


class EvictionError(RuntimeError):
    """Raised when a page replacement cannot be completed."""

    def __init__(self, message: str, *, page_id: str | None = None) -> None:
        super().__init__(message)
        self.page_id = page_id


class PageNotFound(KeyError):
    """Raised when neither the cache nor the disk knows a page."""


@dataclass
class PageEntry:
    data: bytes
    revision: int
    flushed_revision: int
    lock: threading.RLock = field(default_factory=threading.RLock)
    cond: threading.Condition = field(init=False)
    flush_lock: threading.Lock = field(default_factory=threading.Lock)
    # True while an eviction is in progress (waiters block on ``cond``).
    evicting: bool = False
    # Permanently True on an entry that has been removed from the registry
    # after a successful eviction. Late writers holding this object must
    # re-obtain the page instead of committing into a discarded entry.
    evicted: bool = False

    def __post_init__(self) -> None:
        self.cond = threading.Condition(self.lock)

    @property
    def dirty(self) -> bool:
        return self.revision != self.flushed_revision


class BufferPool:
    def __init__(self, storage: PageStorage, faults: FaultController, max_cached_pages: int) -> None:
        if max_cached_pages < 1:
            raise ValueError("max_cached_pages must be >= 1")
        self._storage = storage
        self._faults = faults
        self.max_cached_pages = max_cached_pages
        self.page_size = storage.page_size
        self._pages: dict[str, PageEntry] = {}
        self._registry_lock = threading.RLock()

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict:
        with self._registry_lock:
            entries = list(self._pages.items())
            cached = list(self._pages.keys())
        dirty = 0
        for _, entry in entries:
            with entry.lock:
                if entry.dirty:
                    dirty += 1
        return {
            "page_size": self.page_size,
            "max_cached_pages": self.max_cached_pages,
            "cached_pages": len(entries),
            "dirty_pages": dirty,
            "cached_page_ids": cached,
            "faults": self._faults.snapshot(),
        }

    # ------------------------------------------------------------ primitives
    def _touch_locked(self, page_id: str) -> None:
        """Move a page to the MRU end of the insertion-ordered dict."""
        entry = self._pages.pop(page_id)
        self._pages[page_id] = entry

    def _wait_if_evicting(self, page_id: str, entry: PageEntry) -> PageEntry | None:
        with entry.lock:
            while entry.evicting:
                entry.cond.wait()
        with self._registry_lock:
            latest = self._pages.get(page_id)
        if latest is None:
            return None
        if latest is not entry:
            with latest.lock:
                while latest.evicting:
                    latest.cond.wait()
        return latest

    def _acquire_existing(self, page_id: str) -> PageEntry | None:
        with self._registry_lock:
            entry = self._pages.get(page_id)
        if entry is None:
            return None
        return self._wait_if_evicting(page_id, entry)

    def _obtain_entry(self, page_id: str, *, create: bool) -> PageEntry:
        """Return a stable, non-evicting entry, loading/creating it if needed."""
        for _ in range(50):
            entry = self._acquire_existing(page_id)
            if entry is not None:
                return entry

            if not create and not self._storage.exists(page_id):
                raise PageNotFound(page_id)
            self._ensure_capacity()
            with self._registry_lock:
                entry = self._pages.get(page_id)
                if entry is None:
                    if self._storage.exists(page_id):
                        stored = self._storage.read(page_id)
                        entry = PageEntry(stored.data, stored.revision, stored.revision)
                    elif create:
                        entry = PageEntry(b"\x00" * self.page_size, 0, 0)
                    else:  # pragma: no cover - existence checked above
                        raise PageNotFound(page_id)
                    self._pages[page_id] = entry
            entry = self._wait_if_evicting(page_id, entry)
            if entry is not None:
                return entry
        raise EvictionError("cache entry was repeatedly evicted by concurrent work; retry")

    # -------------------------------------------------------------- capacity
    def _ensure_capacity(self) -> None:
        with self._registry_lock:
            if len(self._pages) < self.max_cached_pages:
                return
        self._evict_one()
        # The eviction may have been for a slot that was freed concurrently;
        # recheck so we never evict more than necessary.
        with self._registry_lock:
            if len(self._pages) >= self.max_cached_pages:
                self._evict_one()

    def _evict_one(self) -> None:
        """Evict the LRU page, making its current revision durable first.

        Eligibility rule: a page may only leave the cache once its current
        revision is on disk. A clean victim can be dropped immediately; a
        dirty victim is flushed and then dropped. If that flush fails the
        victim keeps all of its in-memory modifications, stays cached and the
        caller receives :class:`EvictionError`.

        Interleaving with a concurrent PUT to the victim is serialized by the
        ``evicting`` fence plus the write-side re-check in :meth:`write_page`:
        a write that commits before the claim is flushed as part of this
        eviction; a write that reaches its commit after the claim retries on a
        fresh/loaded entry instead of mutating the doomed object.
        """
        with self._registry_lock:
            victim_id: str | None = None
            victim: PageEntry | None = None
            for page_id, entry in self._pages.items():  # LRU -> MRU order
                with entry.lock:
                    if entry.evicting or entry.evicted:
                        continue
                    # Claim the victim while holding its lock. This is the
                    # fence that serializes against write_page's commit.
                    entry.evicting = True
                    victim_id, victim = page_id, entry
                    break
            if victim is None:
                raise EvictionError("no eviction candidate available (all pages are being evicted)")

        assert victim_id is not None and victim is not None
        try:
            with victim.flush_lock:
                # Snapshot and flush until the snapshot revision is the current
                # one and is published durable. Under the evicting fence no
                # gated write can commit after the snapshot, so a single pass
                # normally suffices; the loop also covers a concurrent explicit
                # flush that advanced flushed_revision first.
                while True:
                    with victim.lock:
                        revision, data = victim.revision, victim.data
                        if victim.flushed_revision >= revision:
                            break
                    # Disk I/O without the entry lock: other pages and explicit
                    # flushes stay responsive; the victim's own writes are
                    # fenced by ``evicting``.
                    self._storage.write(victim_id, revision, data)
                    with victim.lock:
                        # Flushes are serialized by flush_lock, so
                        # flushed_revision only moves forward.
                        if victim.flushed_revision < revision:
                            victim.flushed_revision = revision
                        if victim.revision == revision:
                            break
                        # A newer revision appeared after the snapshot (only
                        # possible for a writer that bypassed the fence); flush
                        # it on the next pass so the final state is durable.

            # Lock order is always registry -> entry; the registry is never
            # acquired while an entry lock is held. Remove the victim from the
            # dictionary first, then retire the entry and wake any waiters.
            with self._registry_lock:
                self._pages.pop(victim_id, None)
            with victim.lock:
                victim.evicted = True
                victim.evicting = False
                victim.cond.notify_all()
        except OSError as exc:
            with victim.lock:
                # The victim was never popped and no newer revision was
                # published by a failed write: data, revision and
                # flushed_revision are unchanged (or an earlier loop pass
                # published an already-durable revision), so every
                # modification is preserved in the still-cached entry.
                victim.evicting = False
                victim.cond.notify_all()
            raise EvictionError(
                f"replacement failed: flush of page {victim_id!r} did not succeed, "
                "its in-memory modifications were preserved",
                page_id=victim_id,
            ) from exc

    # ---------------------------------------------------------------- public
    def read_page(self, page_id: str) -> dict:
        validate_page_id(page_id)
        entry = self._obtain_entry(page_id, create=False)
        with entry.lock:
            result = {
                "page_id": page_id,
                "data": bytes(entry.data),
                "revision": entry.revision,
                "flushed_revision": entry.flushed_revision,
                "dirty": entry.dirty,
            }
        with self._registry_lock:
            if page_id in self._pages:
                self._touch_locked(page_id)
        return result

    def write_page(self, page_id: str, data: bytes) -> dict:
        validate_page_id(page_id)
        if len(data) > self.page_size:
            raise ValueError(f"payload of {len(data)} bytes exceeds page size {self.page_size}")
        # Normalize to the fixed page size; short writes are zero-padded.
        data = data + b"\x00" * (self.page_size - len(data))

        while True:
            entry = self._obtain_entry(page_id, create=True)
            with entry.lock:
                # Fence against a concurrent eviction that claimed this exact
                # entry after _obtain_entry returned. The check and the revision
                # bump are one critical section, so the ordering is linearizable:
                # either this commit lands before the eviction claim (and the
                # eviction flushes the new revision) or the claim is visible
                # here and we abandon the doomed entry and re-obtain.
                if entry.evicting or entry.evicted:
                    continue
                entry.revision += 1
                entry.data = data
                revision = entry.revision
                flushed_revision = entry.flushed_revision
            with self._registry_lock:
                if page_id in self._pages:
                    self._touch_locked(page_id)
            return {
                "page_id": page_id,
                "revision": revision,
                "flushed_revision": flushed_revision,
                "dirty": revision != flushed_revision,
                "size": self.page_size,
            }

    def flush_page(self, page_id: str) -> dict:
        validate_page_id(page_id)
        entry = self._obtain_entry(page_id, create=False)

        with entry.lock:
            while entry.evicting:
                entry.cond.wait()
        with entry.flush_lock:
            with entry.lock:
                revision = entry.revision
                from_revision = entry.flushed_revision
                if revision == from_revision:
                    return {
                        "page_id": page_id,
                        "flushed_revision": revision,
                        "newly_flushed_revision": None,
                        "from_revision": revision,
                        "dirty": False,
                    }
                data = entry.data

            # No entry lock held here: a concurrent write to this same page
            # can create a newer revision while this revision is being written.
            self._storage.write(page_id, revision, data)

            with entry.lock:
                # Flushes are serialized by flush_lock, so flushed_revision
                # only moves forward and revision order on disk is preserved.
                if entry.flushed_revision < revision:
                    entry.flushed_revision = revision
                durable = entry.flushed_revision
                current = entry.revision
            return {
                "page_id": page_id,
                "flushed_revision": durable,
                "newly_flushed_revision": revision,
                "from_revision": from_revision,
                "dirty": current != durable,
            }
