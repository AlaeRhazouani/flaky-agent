"""Minimal LLM client for any OpenAI-compatible chat API (OpenRouter by default).

No SDK and no framework: the raw HTTP call is the whole abstraction, so token usage (RQ4)
is read straight from the response and switching provider or model is an env-var change.
Retries and rate-limit handling follow the same pattern as the GitHub client (data/github.py).
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx
from dotenv import load_dotenv

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


def request_limits_from_env() -> dict:
    max_tokens = os.environ.get("LLM_MAX_OUTPUT_TOKENS")
    return {
        "timeout": float(os.environ.get("LLM_TIMEOUT", "120")),
        "max_retries": int(os.environ.get("LLM_MAX_RETRIES", "5")),
        "max_output_tokens": int(max_tokens) if max_tokens else None,
    }


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True)
class Reply:
    text: str
    usage: Usage
    model: str


class LLMError(Exception):
    """The API answered but the reply is unusable (bad shape, empty choices)."""


class LLMClient:
    def __init__(
        self,
        model: str,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 120,
        max_retries: int = 5,
        max_output_tokens: int | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not timeout > 0 or max_retries < 1:
            raise ValueError("LLM timeout and attempts must be positive")
        if max_output_tokens is not None and max_output_tokens < 1:
            raise ValueError("LLM output token limit must be positive")
        self.model = model
        self.max_retries = max_retries
        self.max_output_tokens = max_output_tokens
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    @classmethod
    def from_env(cls, *, transport: httpx.BaseTransport | None = None) -> LLMClient:
        """Build a client from .env: LLM_API_KEY, LLM_MODEL, LLM_BASE_URL (optional)."""
        load_dotenv()
        key = os.environ.get("LLM_API_KEY")
        model = os.environ.get("LLM_MODEL")
        if not key or not model:
            raise SystemExit(
                "fill LLM_API_KEY and LLM_MODEL in .env (copy .env.example); "
                "LLM_MODEL is e.g. anthropic/claude-sonnet-4.5 on OpenRouter"
            )
        return cls(model, api_key=key, base_url=os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL),
                   transport=transport, **request_limits_from_env())

    def close(self) -> None:
        self._http.close()

    def complete(self, messages: list[dict[str, str]], *, temperature: float = 0.0) -> Reply:
        """One chat completion. Usage is kept for the cost model (RQ4)."""
        body: dict[str, Any] = {
            "model": self.model, "messages": messages, "temperature": temperature,
        }
        if self.max_output_tokens is not None:
            body["max_tokens"] = self.max_output_tokens
        for attempt in range(self.max_retries):
            try:
                resp = self._http.post("/chat/completions", json=body)
            except httpx.TransportError as exc:
                if attempt + 1 == self.max_retries:
                    break
                log.warning("network error calling %s (%s), retrying", self.model, exc)
                time.sleep(2**attempt)
                continue
            if resp.status_code == 429:
                if attempt + 1 == self.max_retries:
                    break
                wait = float(resp.headers.get("retry-after", 60))
                log.warning("rate limited, sleeping %.0fs", wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                if attempt + 1 == self.max_retries:
                    break
                log.warning("server error %s, retrying", resp.status_code)
                time.sleep(2**attempt)
                continue
            resp.raise_for_status()
            data = resp.json()
            try:
                text = data["choices"][0]["message"]["content"]
                raw_usage = data["usage"]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMError(f"unexpected reply shape from {self.model}: {data}") from exc
            usage = Usage(
                prompt_tokens=int(raw_usage.get("prompt_tokens", 0)),
                completion_tokens=int(raw_usage.get("completion_tokens", 0)),
            )
            return Reply(text=text, usage=usage, model=data.get("model", self.model))
        raise RuntimeError(f"giving up on {self.model} after {self.max_retries} attempts")
