"""AnthropicScorer: optional Claude API fallback and escalation."""

from __future__ import annotations

import threading
from typing import Any

from jobscan.models import llm_json_schema
from jobscan.scorers.base import BaseScorer, CostCapReached, RawResponse, ScorerUnavailable

# USD per million tokens (input, output), first-party API rates.
PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICING.get(model, (4.00, 20.00))  # unknown model: assume Opus
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def _anthropic_schema() -> dict[str, Any]:
    # Claude structured outputs reject array length limits; LLMOutput truncates to 3.
    schema = llm_json_schema()
    for key in ("reasons", "red_flags"):
        schema["properties"][key] = {"type": "array", "items": {"type": "string"}}
    schema["properties"]["score"] = {"type": "integer"}
    return schema


class CostTracker:
    """Shared, thread-safe spend counter enforcing max_cost_usd_per_run."""

    def __init__(self, cap_usd: float) -> None:
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self.cap_hit = False
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            if self.spent_usd >= self.cap_usd:
                self.cap_hit = True
                raise CostCapReached(f"cost cap ${self.cap_usd:.2f} reached")

    def add(self, amount: float) -> None:
        with self._lock:
            self.spent_usd += amount


class AnthropicScorer(BaseScorer):
    name = "anthropic"

    def __init__(
        self,
        model: str = "claude-haiku-5-5",
        *,
        tracker: CostTracker | None = None,
        api_key: str | None = None,
        client: Any = None,
    ) -> None:
        self.model = model
        self.tracker = tracker or CostTracker(float("inf"))
        if client is None:
            try:
                import anthropic
            except ImportError as e:  # pragma: no cover - depends on installed extras
                raise ScorerUnavailable(
                    "the anthropic package is not installed; run `uv sync --extra claude`"
                ) from e
            client = anthropic.Anthropic(api_key=api_key, max_retries=3)
        self.client = client

    def complete(self, system: str, user: str, schema: dict[str, Any] | None = None) -> RawResponse:
        import anthropic

        self.tracker.check()
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=2048,
                # Cache the rubric + resume prefix; it repeats on every request.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": schema or _anthropic_schema()},
                },
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as e:
            raise ScorerUnavailable(f"Claude API failed after retries: {e}") from e
        usage = resp.usage
        input_tokens = (
            usage.input_tokens
            + (usage.cache_read_input_tokens or 0)
            + (usage.cache_creation_input_tokens or 0)
        )
        cost = cost_usd(self.model, input_tokens, usage.output_tokens)
        self.tracker.add(cost)
        if resp.stop_reason == "refusal":
            return RawResponse(
                text="", input_tokens=input_tokens, output_tokens=usage.output_tokens, cost_usd=cost
            )
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return RawResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=cost,
        )
