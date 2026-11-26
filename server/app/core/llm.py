"""Async Gemini JSON helper."""

import asyncio
import json
from typing import TypeVar

from google import genai
from google.genai import errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.config import settings

ModelT = TypeVar("ModelT", bound=BaseModel)
client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(timeout=60_000),
)


async def request_json(response_model: type[ModelT], prompt: str) -> ModelT:
    """Request validated JSON, retrying transient provider errors and invalid output."""
    for attempt in range(2):
        response = await _generate_with_retry(prompt)
        raw_output = response.text or ""
        try:
            return response_model.model_validate_json(raw_output)
        except (ValidationError, json.JSONDecodeError) as error:
            if attempt == 1:
                raise ValueError("Gemini returned invalid JSON for the requested schema.") from error
            prompt = f"{prompt}\n\nYour previous response was invalid. Return valid JSON only."
    raise RuntimeError("The JSON retry loop exited unexpectedly.")


async def _generate_with_retry(prompt: str) -> types.GenerateContentResponse:
    """Retry Gemini rate limits and transient server failures with bounded backoff."""
    for attempt in range(3):
        try:
            return await client.aio.models.generate_content(
                model=settings.gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    max_output_tokens=8192,
                    system_instruction="Respond with only valid JSON matching the requested schema.",
                    response_mime_type="application/json",
                ),
            )
        except errors.APIError as error:
            if error.code not in {408, 429} and not 500 <= error.code < 600:
                raise
            if attempt == 2:
                raise
            await asyncio.sleep(0.5 * (2**attempt))
    raise RuntimeError("The Gemini retry loop exited unexpectedly.")
