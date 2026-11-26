"""Tests for bounded retries on transient Gemini API failures."""

import asyncio
from types import SimpleNamespace

from google.genai.errors import ClientError, ServerError
from pydantic import BaseModel
import pytest

from app.core import llm


class _Answer(BaseModel):
    value: str


def test_request_json_retries_transient_gemini_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A temporary provider outage is retried and valid JSON is still schema checked."""
    calls = 0

    async def no_wait(_: float) -> None:
        return None

    async def generate_content(**_: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServerError(503, {"message": "temporary capacity issue"})
        return SimpleNamespace(text='{"value":"ok"}')

    monkeypatch.setattr(llm.asyncio, "sleep", no_wait)
    monkeypatch.setattr(
        llm,
        "client",
        SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content),
            )
        ),
    )

    result = asyncio.run(llm.request_json(_Answer, "Return an answer."))

    assert result.value == "ok"
    assert calls == 2


def test_request_json_does_not_retry_permanent_gemini_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-transient client error is surfaced without spending retry attempts."""
    calls = 0

    async def generate_content(**_: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        raise ClientError(400, {"message": "invalid request"})

    monkeypatch.setattr(
        llm,
        "client",
        SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content),
            )
        ),
    )

    with pytest.raises(ClientError):
        asyncio.run(llm.request_json(_Answer, "Return an answer."))

    assert calls == 1
