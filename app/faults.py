"""Disk-write fault injection.

The controller is shared by the whole process and can be reconfigured at
runtime through the admin API so that demos/tests can make disk writes
slow or failing without restarting the service.
"""

from __future__ import annotations

import threading
import time


class DiskWriteError(OSError):
    """Raised when an injected fault (or a real write error) blocks a flush."""


class FaultController:
    def __init__(self, delay_seconds: float = 0.0, fail: bool = False) -> None:
        self._lock = threading.RLock()
        self._delay_seconds = max(0.0, float(delay_seconds))
        self._fail = bool(fail)

    @property
    def delay_seconds(self) -> float:
        with self._lock:
            return self._delay_seconds

    @property
    def fail(self) -> bool:
        with self._lock:
            return self._fail

    def configure(self, delay_seconds: float | None = None, fail: bool | None = None) -> None:
        with self._lock:
            if delay_seconds is not None:
                if delay_seconds < 0:
                    raise ValueError("delay_seconds must be >= 0")
                self._delay_seconds = float(delay_seconds)
            if fail is not None:
                self._fail = bool(fail)

    def snapshot(self) -> dict[str, float | bool]:
        with self._lock:
            return {"delay_seconds": self._delay_seconds, "fail": self._fail}

    def before_write(self) -> None:
        """Hook called by the storage layer before every durable write."""
        with self._lock:
            delay = self._delay_seconds
            fail = self._fail
        if delay:
            time.sleep(delay)
        if fail:
            raise DiskWriteError("injected disk write failure")
