from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jobscan.models import ScoreResult
from jobscan.outreach import (
    MESSAGE_SCHEMA,
    MessageError,
    build_prompts,
    message_key,
    messages_for,
    parse_message,
    write_message,
)
from jobscan.scorers.base import RawResponse, ScorerUnavailable
from jobscan.store import Store
from tests.conftest import FakeScorer, make_posting

LONG = " ".join(["word"] * 30)


class ScriptedLLM:
    """Returns the queued texts in order; records the schema it was asked for."""

    name = "scripted"
    model = "scripted"

    def __init__(self, *texts: str, error: Exception | None = None) -> None:
        self.texts, self.error = list(texts), error
        self.schemas: list[Any] = []

    def complete(self, system: str, user: str, schema: dict[str, Any] | None = None) -> RawResponse:
        self.schemas.append(schema)
        if self.error:
            raise self.error
        return RawResponse(text=self.texts.pop(0))

    def score(self, *a: Any) -> ScoreResult:  # pragma: no cover - protocol filler
        raise NotImplementedError


def result_for(p: Any) -> ScoreResult:
    return ScoreResult(
        posting_id=p.id,
        content_hash=p.content_hash,
        model="m",
        rubric_version="v1",
        score=90,
        verdict="strong",
        reasons=["Built an AI platform", "OAuth at scale"],
        resume_angle="Lead with Example Payments.",
    )


def test_prompts_use_resume_reasons_and_posting() -> None:
    p = make_posting(description="x" * 10_000)
    system, user = build_prompts(p, result_for(p), "RESUME TEXT")
    assert "RESUME TEXT" in system and '{"message"' in system
    assert "Role: Senior Software Engineer, Backend" in user and "Company: Acme" in user
    assert "Built an AI platform; OAuth at scale" in user and "Lead with Example Payments." in user
    assert user.count("x") < 6100  # description is trimmed
    _, user2 = build_prompts(p, None, "R")
    assert "see posting" in user2


def test_parse_message() -> None:
    assert parse_message(json.dumps({"message": f"  {LONG}  "})) == LONG
    for bad in ("no json", json.dumps({"message": "too short"}), json.dumps({"other": LONG})):
        with pytest.raises(ValueError):
            parse_message(bad)


def test_write_message_retries_once_then_fails() -> None:
    p = make_posting()
    llm = ScriptedLLM("garbage", json.dumps({"message": LONG}))
    assert write_message(llm, p, None, "resume") == LONG
    assert llm.schemas == [MESSAGE_SCHEMA, MESSAGE_SCHEMA]
    with pytest.raises(MessageError):
        write_message(ScriptedLLM("bad", "worse"), p, None, "resume")


def test_messages_for_caches_and_only_opens_llm_when_needed(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    a, b = make_posting(job_id="a"), make_posting(job_id="b")
    store.save_message(a, "fake", message_key("r"), "cached message")
    opened: list[int] = []
    fake = FakeScorer()
    fake.message = LONG

    def get_llm() -> FakeScorer:
        opened.append(1)
        return fake

    msgs, notes = messages_for(
        [(a, result_for(a)), (b, result_for(b))],
        store=store,
        get_llm=get_llm,
        model="fake",
        resume="r",
    )
    assert msgs == {a.id: "cached message", b.id: LONG} and notes == [] and opened == [1]
    assert store.get_message(b, "fake", message_key("r")) == LONG
    assert store.get_message(b, "fake", message_key("a different resume")) is None
    msgs2, _ = messages_for(
        [(b, result_for(b))], store=store, get_llm=get_llm, model="fake", resume="r"
    )
    assert msgs2 == {b.id: LONG} and opened == [1]  # all cached: LLM never requested


def test_messages_for_survives_failures(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    p = make_posting()
    down = ScriptedLLM(error=ScorerUnavailable("server down"))
    msgs, notes = messages_for(
        [(p, result_for(p))], store=store, get_llm=lambda: down, model="m", resume="r"
    )
    assert msgs == {} and "could not be written" in notes[0]

    def no_llm() -> ScriptedLLM:
        raise ScorerUnavailable("cannot start")

    msgs, notes = messages_for(
        [(p, result_for(p))], store=store, get_llm=no_llm, model="m", resume="r"
    )
    assert msgs == {} and notes == ["Recruiter messages skipped: cannot start"]
