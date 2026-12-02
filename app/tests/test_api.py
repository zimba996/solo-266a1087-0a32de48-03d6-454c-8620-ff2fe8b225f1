"""End-to-end HTTP tests against the FastAPI app."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _settings(tmp_path, **overrides):
    defaults = dict(
        page_size=128,
        max_cached_pages=2,
        data_dir=str(tmp_path / "data"),
        write_delay_seconds=0.0,
        write_fail=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture
def client(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as c:
        yield c, app


def test_health_and_missing_404(client):
    c, _ = client
    assert c.get("/health").json() == {"status": "ok"}
    assert c.get("/pages/ghost").status_code == 404


def test_write_read_flush_cycle(client):
    c, _ = client
    r = c.put("/pages/p1", json={"text": "hello"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["revision"] == 1 and body["flushed_revision"] == 0

    r = c.get("/pages/p1")
    body = r.json()
    assert body["revision"] == 1 and body["flushed_revision"] == 0 and body["dirty"] is True
    assert body["text_utf8"] == "hello"

    r = c.post("/pages/p1/flush")
    body = r.json()
    assert body["newly_flushed_revision"] == 1 and body["dirty"] is False

    r = c.post("/pages/p1/flush")
    assert r.json()["newly_flushed_revision"] is None


def test_oversize_payload_rejected(client):
    c, _ = client
    payload = base64.b64encode(b"x" * 129).decode()
    r = c.put("/pages/big", json={"data_b64": payload})
    assert r.status_code == 413


def test_fault_toggle_flush_failure_and_replacement_failure(client):
    c, _ = client
    c.put("/pages/a", json={"text": "a1"})
    c.put("/pages/b", json={"text": "b1"})
    c.post("/pages/a/flush")
    c.post("/pages/b/flush")
    # Second, unflushed revisions so that every eviction must do a real write.
    c.put("/pages/a", json={"text": "a2"})
    c.put("/pages/b", json={"text": "b2"})

    # Make every disk write fail.
    r = c.post("/admin/faults", json={"fail": True})
    assert r.json()["fail"] is True

    # Flush of a fails with 507 and leaves the page dirty.
    r = c.post("/pages/a/flush")
    assert r.status_code == 507
    assert c.get("/pages/a").json()["dirty"] is True

    # Cache is full and both pages are dirty; replacement needs a flush that
    # fails with 503. 'b' is the LRU at this point.
    r = c.put("/pages/c", json={"text": "c"})
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "replacement failed" in detail and "b" in detail
    # Victim's unflushed modification is preserved.
    assert c.get("/pages/b").json()["text_utf8"] == "b2"
    assert set(c.get("/stats").json()["cached_page_ids"]) == {"a", "b"}

    # Clear the fault and retry the replacement.
    c.post("/admin/faults", json={"fail": False})
    r = c.put("/pages/c", json={"text": "c"})
    assert r.status_code == 200
    stats = c.get("/stats").json()
    assert stats["cached_pages"] == 2 and "c" in stats["cached_page_ids"]
    evicted = "a" if "a" not in stats["cached_page_ids"] else "b"
    # The preserved revision of the evicted page reached disk.
    assert c.get(f"/pages/{evicted}").json()["text_utf8"] in {"a2", "b2"}


def test_restart_serves_last_flushed_revision(tmp_path):
    settings = _settings(tmp_path)

    app = create_app(settings)
    with TestClient(app) as c:
        c.put("/pages/p", json={"text": "v1"})
        c.post("/pages/p/flush")
        c.put("/pages/p", json={"text": "v2"})
        c.post("/pages/p/flush")
        c.put("/pages/p", json={"text": "v3-unflushed"})

    # Full process restart: brand new app instance over the same data dir.
    app2 = create_app(settings)
    with TestClient(app2) as c2:
        body = c2.get("/pages/p").json()
        assert body["text_utf8"] == "v2"
        assert body["revision"] == 2 and body["flushed_revision"] == 2
        assert c2.get("/pages/ghost").status_code == 404
