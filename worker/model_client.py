import time
from dataclasses import dataclass
from typing import Protocol

import httpx


@dataclass
class ModelReply:
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: int


class ModelError(Exception):
    """The model could not be reached, or sent back something unusable."""


class ModelClient(Protocol):
    async def complete(self, system: str, user: str) -> ModelReply: ...


class OpenAICompatibleClient:
    """Works with Ollama today, and vLLM or a hosted provider later."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float) -> None:
        self.model = model
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    async def complete(self, system: str, user: str) -> ModelReply:
        start = time.monotonic()
        try:
            response = await self._client.post(
                "/chat/completions",
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "temperature": 0,
                },
            )
            response.raise_for_status()
            data = response.json()
            text = data["choices"][0]["message"]["content"] or ""
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            raise ModelError(f"Model request failed: {e}") from e

        usage = data.get("usage") or {}
        return ModelReply(
            text=text,
            tokens_in=usage.get("prompt_tokens", 0),
            tokens_out=usage.get("completion_tokens", 0),
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    async def aclose(self) -> None:
        await self._client.aclose()


class FakeModelClient:
    """Returns a fixed reply instantly. Used in tests so they never call a real model."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str) -> ModelReply:
        self.calls.append((system, user))
        return ModelReply(text=self.reply_text, tokens_in=100, tokens_out=20, latency_ms=1)
