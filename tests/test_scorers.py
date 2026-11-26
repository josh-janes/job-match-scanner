from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import openai
import pytest

from jobscan.models import LLMOutput, verdict_for
from jobscan.scorers.anthropic import AnthropicScorer, CostTracker, cost_usd
from jobscan.scorers.base import (
    CostCapReached,
    ScorerUnavailable,
    build_messages,
    parse_output,
)
from jobscan.scorers.vllm_local import LocalVLLMScorer
from tests.conftest import FakeScorer, make_posting, output_json

RUBRIC = "rubric_version: v-test\n\nScore it."


def test_verdict_bands() -> None:
    assert [verdict_for(s) for s in (100, 80, 79, 65, 64, 40, 39, 0)] == [
        "strong", "strong", "possible", "possible", "weak", "weak", "reject", "reject",
    ]  # fmt: skip


def test_parse_output_normalizes() -> None:
    out = parse_output(
        "```json\n"
        + output_json(72, verdict="strong", reasons=["a", "b", "c", "d"], red_flags=[" ", "x"])
        + "\n```"
    )
    assert out.verdict == "possible"  # verdict follows the score band
    assert out.reasons == ["a", "b", "c"] and out.red_flags == ["x"]
    with pytest.raises(ValueError):
        parse_output("no json here")
    with pytest.raises(ValueError):
        parse_output(output_json(150))


def test_build_messages_has_stable_prefix() -> None:
    p = make_posting()
    system, user = build_messages(p, "RESUME", RUBRIC)
    system2, _ = build_messages(make_posting("Other title"), "RESUME", RUBRIC)
    assert system == system2 and "RESUME" in system and "Score it." in system
    assert "Title: Senior Software Engineer, Backend" in user


def test_retry_once_then_error() -> None:
    p = make_posting()
    scorer = FakeScorer({p.title: None})
    result = scorer.score(p, "resume", RUBRIC)
    assert result.verdict == "error" and "invalid JSON (attempt 2)" in (result.error or "")
    assert len(scorer.calls) == 2 and result.input_tokens == 20
    assert result.rubric_version == "v-test"


def test_success_metadata() -> None:
    p = make_posting()
    result = FakeScorer(default=88).score(p, "resume", RUBRIC)
    assert result.verdict == "strong" and result.score == 88
    assert result.posting_id == p.id and result.content_hash == p.content_hash
    assert result.model == "fake" and result.output_tokens == 40


# ------------------------------------------------------------------ vLLM


class FakeCompletions:
    """Stands in for openai's chat.completions (the SDK's httpx2 transport bypasses respx)."""

    def __init__(self, content: str = "", error: Exception | None = None) -> None:
        self.content, self.error = content, error
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=SimpleNamespace(prompt_tokens=1200, completion_tokens=90),
        )


def _openai_client(completions: FakeCompletions) -> Any:
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def test_local_vllm_scorer_sends_schema() -> None:
    completions = FakeCompletions(output_json(83))
    scorer = LocalVLLMScorer("org/model", "http://x/v1", client=_openai_client(completions))
    result = scorer.score(make_posting(), "resume", RUBRIC)
    assert result.verdict == "strong" and result.input_tokens == 1200 and result.cost_usd == 0
    body = completions.kwargs
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"]["required"][0] == "score"
    assert body["temperature"] == 0
    assert body["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_local_vllm_scorer_unavailable() -> None:
    err = openai.APIConnectionError(request=httpx.Request("POST", "http://x/v1"))
    scorer = LocalVLLMScorer(
        "org/model", "http://x/v1", client=_openai_client(FakeCompletions(error=err))
    )
    with pytest.raises(ScorerUnavailable):
        scorer.score(make_posting(), "resume", RUBRIC)


def test_local_vllm_scorer_default_client() -> None:
    scorer = LocalVLLMScorer("org/model", "http://127.0.0.1:1/v1")
    assert str(scorer.client.base_url).startswith("http://127.0.0.1:1/v1")


def test_hosted_api_mode_omits_chat_template_kwargs_and_uses_key() -> None:
    completions = FakeCompletions(output_json(70))
    scorer = LocalVLLMScorer(
        "gpt-x", "http://x/v1", enable_thinking=None, client=_openai_client(completions)
    )
    scorer.score(make_posting(), "resume", RUBRIC)
    assert completions.kwargs["extra_body"] == {}
    keyed = LocalVLLMScorer("m", "http://127.0.0.1:1/v1", api_key="sk-test")
    assert keyed.client.api_key == "sk-test"


def test_rejected_request_is_unavailable() -> None:
    resp = httpx.Response(401, request=httpx.Request("POST", "http://x/v1"))
    err = openai.AuthenticationError("bad key", response=resp, body=None)
    scorer = LocalVLLMScorer("m", "http://x/v1", client=_openai_client(FakeCompletions(error=err)))
    with pytest.raises(ScorerUnavailable, match="rejected"):
        scorer.score(make_posting(), "resume", RUBRIC)


# ------------------------------------------------------------------ Anthropic


class FakeMessages:
    def __init__(self, text: str, stop_reason: str = "end_turn", error: Exception | None = None):
        self.text, self.stop_reason, self.error = text, stop_reason, error
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self.error:
            raise self.error
        usage = SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self.text)],
            usage=usage,
            stop_reason=self.stop_reason,
        )


def test_anthropic_scorer_cost_and_request_shape() -> None:
    messages = FakeMessages(output_json(90))
    tracker = CostTracker(1.0)
    scorer = AnthropicScorer(
        "claude-haiku-5-5", tracker=tracker, client=SimpleNamespace(messages=messages)
    )
    result = scorer.score(make_posting(), "resume", RUBRIC)
    assert result.verdict == "strong" and result.model == "claude-haiku-5-5"
    assert result.cost_usd == pytest.approx(cost_usd("claude-haiku-5-5", 1000, 100))
    assert tracker.spent_usd == pytest.approx(result.cost_usd)
    assert messages.kwargs["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in messages.kwargs
    assert messages.kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_refusal_becomes_error() -> None:
    scorer = AnthropicScorer(
        client=SimpleNamespace(messages=FakeMessages("", stop_reason="refusal"))
    )
    assert scorer.score(make_posting(), "resume", RUBRIC).verdict == "error"


def test_anthropic_cost_cap() -> None:
    tracker = CostTracker(0.0)
    scorer = AnthropicScorer(
        tracker=tracker, client=SimpleNamespace(messages=FakeMessages(output_json(90)))
    )
    with pytest.raises(CostCapReached):
        scorer.score(make_posting(), "resume", RUBRIC)
    assert tracker.cap_hit


def test_anthropic_rate_limit_is_unavailable() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.RateLimitError(
        "slow down", response=httpx.Response(429, request=request), body=None
    )
    scorer = AnthropicScorer(client=SimpleNamespace(messages=FakeMessages("", error=err)))
    with pytest.raises(ScorerUnavailable):
        scorer.score(make_posting(), "resume", RUBRIC)


def test_cost_usd_pricing() -> None:
    assert cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)
    assert cost_usd("claude-sonnet-5-5", 1_000_000, 0) == pytest.approx(2.00)


def test_llm_output_model() -> None:
    out = LLMOutput.model_validate_json(output_json(10))
    assert out.verdict == "reject"
