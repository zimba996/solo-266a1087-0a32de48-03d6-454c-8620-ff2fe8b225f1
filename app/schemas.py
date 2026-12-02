"""Pydantic request/response schemas."""

from __future__ import annotations

import base64

from pydantic import BaseModel, Field, model_validator


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except Exception as exc:  # pragma: no cover - validated by pydantic below
        raise ValueError("data_b64 is not valid base64") from exc


class WritePageRequest(BaseModel):
    data_b64: str | None = Field(default=None, description="base64-encoded page payload")
    text: str | None = Field(default=None, description="UTF-8 text payload (alternative)")

    @model_validator(mode="after")
    def _exactly_one_payload(self) -> "WritePageRequest":
        if (self.data_b64 is None) == (self.text is None):
            raise ValueError("provide exactly one of data_b64 or text")
        return self

    def payload(self) -> bytes:
        if self.data_b64 is not None:
            return b64decode(self.data_b64)
        assert self.text is not None
        return self.text.encode("utf-8")


class PageView(BaseModel):
    page_id: str
    revision: int
    flushed_revision: int
    dirty: bool
    data_b64: str
    text_utf8: str | None = None
    size: int


class WriteResult(BaseModel):
    page_id: str
    revision: int
    flushed_revision: int
    dirty: bool
    size: int


class FlushResult(BaseModel):
    page_id: str
    flushed_revision: int
    newly_flushed_revision: int | None
    from_revision: int
    dirty: bool


class FaultConfig(BaseModel):
    delay_seconds: float | None = Field(default=None, ge=0)
    fail: bool | None = None


class Stats(BaseModel):
    page_size: int
    max_cached_pages: int
    cached_pages: int
    dirty_pages: int
    cached_page_ids: list[str]
    faults: dict
