"""LocalVLLMScorer: any OpenAI-compatible chat API (the local vLLM server by default)."""

from __future__ import annotations

from typing import Any

import openai

from jobscan.models import llm_json_schema
from jobscan.scorers.base import BaseScorer, RawResponse, ScorerUnavailable


class LocalVLLMScorer(BaseScorer):
    name = "local"

    def __init__(
        self,
        model: str,
        base_url: str,
        *,
        max_tokens: int = 1024,
        enable_thinking: bool | None = False,
        timeout_s: float = 300,
        api_key: str | None = None,
        client: openai.OpenAI | None = None,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.enable_thinking = enable_thinking
        # The openai client retries 429/5xx/connection errors with backoff (3 attempts).
        self.client = client or openai.OpenAI(
            base_url=base_url, api_key=api_key or "not-needed", timeout=timeout_s, max_retries=3
        )

    def complete(self, system: str, user: str, schema: dict[str, Any] | None = None) -> RawResponse:
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0,
                max_tokens=self.max_tokens,
                # Structured outputs: vLLM supports OpenAI's json_schema response_format,
                # which is stable across versions (unlike the older guided_json extra).
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "response",
                        "schema": schema or llm_json_schema(),
                        "strict": True,
                    },
                },
                extra_body=self._extra_body(),
            )
        except (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError) as e:
            raise ScorerUnavailable(f"model server failed after retries: {e}") from e
        except (openai.BadRequestError, openai.AuthenticationError, openai.NotFoundError) as e:
            raise ScorerUnavailable(f"the model server rejected the request: {e}") from e
        usage = resp.usage
        return RawResponse(
            text=resp.choices[0].message.content or "",
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
        )

    def _extra_body(self) -> dict[str, Any]:
        # vLLM/SGLang chat-template switch for Qwen-style thinking. Hosted APIs may reject
        # unknown fields, so it is only sent when enable_thinking is set.
        if self.enable_thinking is None:
            return {}
        return {"chat_template_kwargs": {"enable_thinking": self.enable_thinking}}
