"""Google Gemini structured-output LLM provider using google-genai (FR-805, FR-901)."""

import os
from typing import TypeVar

from pydantic import BaseModel

from src.tribunal.harness import ModelTier
from src.tribunal.state import NomineeBrief

TModel = TypeVar("TModel", bound=BaseModel)

_DEFAULT_MODELS: dict[ModelTier, str] = {
    "light": "gemini-2.5-flash",
    "strong": "gemini-2.5-pro",
}


class GeminiLLMProvider:
    """Production LLMProvider backed by google-genai structured JSON output."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        models: dict[ModelTier, str] | None = None,
    ) -> None:
        resolved_key = api_key or os.environ.get("GEMINI_API_KEY")
        if not resolved_key:
            raise RuntimeError("Set GEMINI_API_KEY to use GeminiLLMProvider")

        from google import genai  # local import so tests without key don't initialize client

        self._client = genai.Client(api_key=resolved_key)
        self._models = models or dict(_DEFAULT_MODELS)

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[TModel],
        model_tier: ModelTier,
        cache_key: str | None = None,
    ) -> tuple[TModel, int, int, int]:
        from google.genai import types

        model_name = self._models[model_tier]
        schema = response_schema.model_json_schema()
        if response_schema is NomineeBrief:
            # The Gemini Developer API's response_schema rejects dictionary value schemas.
            schema["properties"]["summary"] = {
                "type": "object",
                "properties": {"en": {"type": "string"}, "hi": {"type": "string"}},
            }
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.1,
        )
        response = await self._client.aio.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=config,
        )
        parsed = response_schema.model_validate_json(response.text or "")
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        cached_tokens = int(getattr(usage, "cached_content_token_count", 0) or 0)
        completion_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        return parsed, prompt_tokens, cached_tokens, completion_tokens
