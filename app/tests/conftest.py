"""Pytest fixtures shared by the test suite."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.faults import FaultController
from app.pool import BufferPool
from app.storage import PageStorage


@pytest.fixture
def pool_factory(tmp_path):
    def _make(max_cached_pages: int = 3, page_size: int = 128, delay: float = 0.0, fail: bool = False):
        faults = FaultController(delay_seconds=delay, fail=fail)
        storage = PageStorage(str(tmp_path / "data"), page_size, faults)
        bp = BufferPool(storage, faults, max_cached_pages)
        return bp, faults, storage

    return _make


@pytest.fixture
def tmp_data_dir(tmp_path):
    return str(tmp_path / "data")
