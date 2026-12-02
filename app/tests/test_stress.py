"""Randomized concurrency stress: mixed read/write/flush/eviction traffic."""

from __future__ import annotations

import random
import threading

from app.faults import DiskWriteError, FaultController
from app.pool import BufferPool, EvictionError
from app.storage import PageStorage


def test_concurrent_stress_mixed_traffic(tmp_path):
    faults = FaultController(delay_seconds=0.001)
    storage = PageStorage(str(tmp_path / "data"), 32, faults)
    bp = BufferPool(storage, faults, 4)
    page_ids = [f"p{i}" for i in range(8)]
    rng = random.Random(1234)
    stop = threading.Event()
    errors: list[Exception] = []

    def worker():
        local = random.Random(rng.randint(0, 10**9))
        while not stop.is_set():
            pid = local.choice(page_ids)
            action = local.random()
            try:
                if action < 0.45:
                    bp.write_page(pid, f"w{local.randint(0, 9999)}".encode())
                elif action < 0.8:
                    bp.read_page(pid)
                elif action < 0.95:
                    bp.flush_page(pid)
                else:
                    # Occasionally force write failures during eviction.
                    faults.configure(fail=local.random() < 0.3)
                    bp.write_page(pid, b"x")
                    faults.configure(fail=False)
            except EvictionError:
                pass  # expected when an eviction flush hits a fault
            except DiskWriteError:
                pass  # expected when an explicit flush hits a fault
            except KeyError:
                pass  # read of a never-written page
            except Exception as exc:  # pragma: no cover - surfaces races
                errors.append(exc)
                return

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    # With a ~1ms write delay this exercises thousands of operations.
    stop.wait(1.5)
    stop.set()
    for t in threads:
        t.join(timeout=10)
    assert not [t for t in threads if t.is_alive()], "deadlock detected"
    assert not errors, f"unexpected errors: {errors[:3]}"

    # Final state must be internally consistent; flush everything that survives.
    faults.configure(fail=False, delay_seconds=0)
    stats = bp.stats()
    assert stats["cached_pages"] <= 4
    for pid in list(stats["cached_page_ids"]):
        bp.flush_page(pid)
        on_disk = storage.read(pid)
        view = bp.read_page(pid)
        assert on_disk.revision == view["revision"] == view["flushed_revision"]
