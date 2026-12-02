"""FastAPI application wiring."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .config import Settings, load_settings
from .faults import DiskWriteError, FaultController
from .pool import BufferPool, EvictionError, PageNotFound
from .schemas import (
    FaultConfig,
    FlushResult,
    PageView,
    Stats,
    WritePageRequest,
    WriteResult,
    b64encode,
)
from .storage import InvalidPageId, PageStorage


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    faults = FaultController(
        delay_seconds=settings.write_delay_seconds, fail=settings.write_fail
    )
    storage = PageStorage(settings.data_dir, settings.page_size, faults)
    bp = BufferPool(storage, faults, settings.max_cached_pages)

    app = FastAPI(
        title="Single-process buffer pool API",
        version="1.0.0",
        description=(
            "Fixed-size page cache with explicit flush semantics. Writes stay "
            "in memory until flushed; only revisions actually written by a "
            "flush are acknowledged as durable."
        ),
    )

    def _invalid_page(exc: Exception) -> HTTPException:
        return HTTPException(status_code=400, detail=str(exc))

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/pages/{page_id}", response_model=PageView)
    def read_page(page_id: str) -> PageView:
        try:
            view = bp.read_page(page_id)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        text = None
        try:
            text = view["data"].decode("utf-8").rstrip("\x00")
        except UnicodeDecodeError:
            pass
        return PageView(
            page_id=view["page_id"],
            revision=view["revision"],
            flushed_revision=view["flushed_revision"],
            dirty=view["dirty"],
            data_b64=b64encode(view["data"]),
            text_utf8=text,
            size=len(view["data"]),
        )

    @app.put("/pages/{page_id}", response_model=WriteResult)
    def write_page(page_id: str, body: WritePageRequest) -> WriteResult:
        try:
            payload = body.payload()
            result = bp.write_page(page_id, payload)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except EvictionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return WriteResult(**result)

    @app.post("/pages/{page_id}/flush", response_model=FlushResult)
    def flush_page(page_id: str) -> FlushResult:
        try:
            result = bp.flush_page(page_id)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        except DiskWriteError as exc:
            # The flush wrote nothing: the in-memory revision remains unflushed.
            raise HTTPException(
                status_code=507, detail=f"disk write failed: {exc}"
            ) from exc
        return FlushResult(**result)

    @app.get("/stats", response_model=Stats)
    def get_stats() -> Stats:
        return Stats(**bp.stats())

    @app.post("/admin/faults")
    def configure_faults(body: FaultConfig) -> dict:
        faults.configure(delay_seconds=body.delay_seconds, fail=body.fail)
        return faults.snapshot()

    @app.get("/admin/faults")
    def get_faults() -> dict:
        return faults.snapshot()

    return app


app = create_app()
