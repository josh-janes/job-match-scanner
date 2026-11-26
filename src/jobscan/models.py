"""Data models: the normalized Posting, LLM score results, and YAML configs."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

Platform = Literal["greenhouse", "lever", "ashby", "manual"]
Tier = Literal["priority", "tier2", "warm_intro", "later"]
Verdict = Literal["strong", "possible", "weak", "reject"]
Level = Literal["junior", "mid", "senior", "staff_plus", "unclear"]

TIER_ORDER: dict[str, int] = {"priority": 0, "tier2": 1, "warm_intro": 2, "later": 3}
TIER_NOTES: dict[str, str] = {
    "warm_intro": "find a referral before applying",
    "later": "previously rejected; check timing",
}
MAX_DESCRIPTION_CHARS = 12_000
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class ConfigError(Exception):
    """A config file is missing or invalid."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def posting_id(platform: str, company: str, platform_job_id: str) -> str:
    return _sha(platform + company + platform_job_id)[:16]


def content_hash(title: str, description: str) -> str:
    return _sha(title + description)


def resume_hash(resume: str) -> str:
    """Identifies the resume a score or message was made with."""
    return _sha(resume.strip())[:12]


class Posting(BaseModel):
    id: str
    platform: str
    company: str
    platform_job_id: str
    title: str
    location_text: str
    workplace: str | None = None
    countries: list[str] = Field(default_factory=list)
    department: str | None = None
    url: str
    posted_at: datetime | None = None
    comp_text: str | None = None
    description: str
    content_hash: str

    @classmethod
    def build(
        cls,
        *,
        platform: str,
        company: str,
        platform_job_id: str,
        title: str,
        description: str,
        **fields: Any,
    ) -> Posting:
        """Create a Posting, deriving id and content_hash and truncating the description."""
        title = title.strip()
        description = description[:MAX_DESCRIPTION_CHARS]
        return cls(
            id=posting_id(platform, company, platform_job_id),
            platform=platform,
            company=company,
            platform_job_id=platform_job_id,
            title=title,
            description=description,
            content_hash=content_hash(title, description),
            **fields,
        )


def verdict_for(score: int) -> Verdict:
    if score >= 80:
        return "strong"
    if score >= 65:
        return "possible"
    if score >= 40:
        return "weak"
    return "reject"


class LLMOutput(BaseModel):
    """The JSON object the LLM must return."""

    score: int = Field(ge=0, le=100)
    verdict: Verdict
    level: Level
    location_ok: bool
    reasons: list[str]
    red_flags: list[str]
    resume_angle: str

    @field_validator("reasons", "red_flags")
    @classmethod
    def _at_most_three(cls, v: list[str]) -> list[str]:
        return [s.strip() for s in v if s.strip()][:3]

    @model_validator(mode="after")
    def _verdict_matches_band(self) -> LLMOutput:
        # The bands are the contract; never trust a verdict that disagrees with the score.
        self.verdict = verdict_for(self.score)
        return self


def llm_json_schema() -> dict[str, Any]:
    """JSON schema used for structured outputs (plain, provider-portable)."""
    str_list = {"type": "array", "items": {"type": "string"}, "maxItems": 3}
    return {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "verdict": {"type": "string", "enum": ["strong", "possible", "weak", "reject"]},
            "level": {
                "type": "string",
                "enum": ["junior", "mid", "senior", "staff_plus", "unclear"],
            },
            "location_ok": {"type": "boolean"},
            "reasons": str_list,
            "red_flags": str_list,
            "resume_angle": {"type": "string"},
        },
        "required": [
            "score",
            "verdict",
            "level",
            "location_ok",
            "reasons",
            "red_flags",
            "resume_angle",
        ],
        "additionalProperties": False,
    }


class ScoreResult(BaseModel):
    """An LLM score plus bookkeeping. verdict is 'error' when scoring failed."""

    posting_id: str
    content_hash: str
    model: str
    rubric_version: str
    score: int = 0
    verdict: Literal["strong", "possible", "weak", "reject", "error"] = "error"
    level: Level = "unclear"
    location_ok: bool = False
    reasons: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    resume_angle: str = ""
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    cost_usd: float = 0.0
    resume_hash: str = ""

    @classmethod
    def from_output(
        cls, out: LLMOutput, *, posting: Posting, model: str, rubric_version: str, **meta: Any
    ) -> ScoreResult:
        return cls(
            posting_id=posting.id,
            content_hash=posting.content_hash,
            model=model,
            rubric_version=rubric_version,
            **out.model_dump(),
            **meta,
        )

    @classmethod
    def failed(
        cls, *, posting: Posting, model: str, rubric_version: str, error: str, **meta: Any
    ) -> ScoreResult:
        return cls(
            posting_id=posting.id,
            content_hash=posting.content_hash,
            model=model,
            rubric_version=rubric_version,
            error=error,
            **meta,
        )


# --------------------------------------------------------------------------- configs


class CompanyConfig(BaseModel):
    name: str
    platform: Platform
    token: str | None = None
    careers_url: str | None = None
    tier: Tier = "tier2"

    @field_validator("token")
    @classmethod
    def _token_is_a_slug(cls, v: str | None) -> str | None:
        # The token goes into the feed URL path; a slug can't change the host or query.
        if v is not None and not TOKEN_RE.fullmatch(v):
            raise ValueError(f"token {v!r} must be a board slug (letters, digits, . _ -)")
        return v

    @field_validator("careers_url")
    @classmethod
    def _careers_url_is_web(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("https://", "http://")):
            raise ValueError(f"careers_url {v!r} must be an http(s) URL")
        return v

    @model_validator(mode="after")
    def _needs_token(self) -> CompanyConfig:
        if self.platform != "manual" and not self.token:
            raise ValueError(f"{self.name}: platform {self.platform} needs a token")
        if self.platform == "manual" and not self.careers_url:
            raise ValueError(f"{self.name}: manual companies need a careers_url")
        return self


class LocationsAllowed(BaseModel):
    remote_countries: list[str] = Field(default_factory=list)
    remote_regions: list[str] = Field(default_factory=lambda: ["north_america", "americas"])
    metros: list[str] = Field(default_factory=list)


class FiltersConfig(BaseModel):
    title_include: list[str]
    title_exclude: list[str] = Field(default_factory=list)
    seniority_preferred: list[str] = Field(default_factory=list)
    seniority_rejected: list[str] = Field(default_factory=list)
    locations_allowed: LocationsAllowed = Field(default_factory=LocationsAllowed)
    location_exclude_regions: list[str] = Field(default_factory=list)
    description_exclude: list[str] = Field(default_factory=list)
    max_scored_per_run: int = 60
    recent_days: int = 14
    max_age_days: int | None = 30  # drop postings open longer than this; None = keep all

    @model_validator(mode="after")
    def _regexes_compile(self) -> FiltersConfig:
        for name in (
            "title_include",
            "title_exclude",
            "seniority_preferred",
            "seniority_rejected",
            "description_exclude",
        ):
            for pattern in getattr(self, name):
                try:
                    re.compile(pattern, re.IGNORECASE)
                except re.error as e:
                    raise ValueError(f"{name}: bad regex {pattern!r}: {e}") from e
        return self


class FetchSettings(BaseModel):
    timeout_s: float = 20
    retries: int = 3
    concurrency_per_platform: int = 2
    contact: str = ""


class LocalModelSettings(BaseModel):
    """Any OpenAI-compatible model. With base_url unset, jobscan starts and stops vLLM itself;
    with base_url set (vLLM in Docker, Ollama, LM Studio, a hosted API), it uses that server."""

    model: str
    base_url: str | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    max_model_len: int = 16384
    fallback_max_model_len: int = 8192
    gpu_memory_utilization: float = 0.90
    enable_thinking: bool | None = False  # None: don't send chat_template_kwargs (hosted APIs)
    prefix_caching: bool = True
    text_only: bool = True
    extra_args: list[str] = Field(default_factory=list)
    startup_timeout_s: float = 600
    max_concurrency: int = 8
    max_output_tokens: int = 1024


class AnthropicSettings(BaseModel):
    model: str = "claude-haiku-5-5"
    escalate: bool = False
    escalation_model: str = "claude-sonnet-5-5"
    escalate_range: tuple[int, int] = (70, 84)


class DigestSettings(BaseModel):
    # Matches that don't fit (over the cap, or a second role from one company) are carried
    # over to the next run's digest from the score cache.
    max_matches: int | None = 10  # per day, strong first; None = no limit
    one_per_company: bool = True


class OutreachSettings(BaseModel):
    enabled: bool = True
    verdicts: list[str] = Field(default_factory=lambda: ["strong"])


class RecruitSettings(BaseModel):
    """Recruiter mode: rank a folder of resumes against one job description."""

    rubric_path: Path = Path("config/candidate_rubric.md")
    output_dir: Path = Path("shortlists")
    top_n: int = 10
    redact_contact_info: bool = True  # strip emails, phone numbers and links before scoring
    max_resume_chars: int = 12_000


class McpSettings(BaseModel):
    # Folders the MCP server may read resumes and job descriptions from (relative to the
    # repo root, or absolute). Paths outside them are refused.
    allowed_dirs: list[Path] = Field(
        default_factory=lambda: [Path("resumes"), Path("jobs"), Path("examples")]
    )


class EmailSettings(BaseModel):
    enabled: bool = True


class Settings(BaseModel):
    scorer: Literal["local", "anthropic"] = "local"
    resume_path: Path = Path("config/resume.md")
    rubric_path: Path = Path("config/rubric.md")
    db_path: Path = Path("data/jobs.db")
    digest_dir: Path = Path("digests")
    log_dir: Path = Path("logs")
    fetch: FetchSettings = Field(default_factory=FetchSettings)
    local_model: LocalModelSettings
    anthropic: AnthropicSettings = Field(default_factory=AnthropicSettings)
    max_cost_usd_per_run: float = 0.50
    digest: DigestSettings = Field(default_factory=DigestSettings)
    email: EmailSettings = Field(default_factory=EmailSettings)
    outreach: OutreachSettings = Field(default_factory=OutreachSettings)
    recruit: RecruitSettings = Field(default_factory=RecruitSettings)
    mcp: McpSettings = Field(default_factory=McpSettings)
    do_not_add: list[str] = Field(default_factory=list)  # validate-config refuses these


class AppConfig(BaseModel):
    """Everything loaded from config/, with paths resolved against the repo root."""

    root: Path
    settings: Settings
    companies: list[CompanyConfig]
    filters: FiltersConfig

    def path(self, p: Path) -> Path:
        return p if p.is_absolute() else self.root / p

    def config_path(self, p: Path) -> Path:
        """Like path(), but falls back to the committed .example template (see config_file)."""
        return with_example_fallback(self.path(p))

    def company(self, name: str) -> CompanyConfig:
        for c in self.companies:
            if c.name.lower() == name.lower():
                return c
        raise ConfigError(f"unknown company {name!r} (check config/companies.yaml)")


def with_example_fallback(path: Path) -> Path:
    """`config/x.yaml` if it exists, else its committed template `config/x.example.yaml`.
    Personal config files are gitignored; the templates make a fresh clone work as is."""
    if path.exists():
        return path
    example = path.with_name(f"{path.stem}.example{path.suffix}")
    return example if example.exists() else path


def _load_yaml(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e


# Environment variables that override settings.yaml, so one image or checkout can run any
# model without editing files: (variable, dotted settings path).
ENV_OVERRIDES: list[tuple[str, str]] = [
    ("JOBSCAN_SCORER", "scorer"),
    ("JOBSCAN_MODEL", "local_model.model"),
    ("JOBSCAN_LLM_BASE_URL", "local_model.base_url"),
    ("JOBSCAN_ANTHROPIC_MODEL", "anthropic.model"),
]


def apply_env_overrides(raw: dict[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    for var, dotted in ENV_OVERRIDES:
        value = env.get(var, "").strip()
        if not value:
            continue
        *parents, key = dotted.split(".")
        node = raw
        for part in parents:
            node = node.setdefault(part, {})
        node[key] = value
    return raw


def load_config(root: Path, env: Mapping[str, str] | None = None) -> AppConfig:
    config_dir = root / "config"
    try:
        raw_settings = _load_yaml(with_example_fallback(config_dir / "settings.yaml"))
        if not isinstance(raw_settings, dict):
            raise ConfigError("config/settings.yaml must be a mapping")
        apply_env_overrides(raw_settings, os.environ if env is None else env)
        settings = Settings.model_validate(raw_settings)
        raw_companies = _load_yaml(with_example_fallback(config_dir / "companies.yaml"))
        if not isinstance(raw_companies, list):
            raise ConfigError("config/companies.yaml must be a list of companies")
        companies = [CompanyConfig.model_validate(c) for c in raw_companies]
        filters = FiltersConfig.model_validate(
            _load_yaml(with_example_fallback(config_dir / "filters.yaml"))
        )
    except ValidationError as e:
        raise ConfigError(str(e)) from e
    names = [c.name.lower() for c in companies]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ConfigError(f"duplicate companies in companies.yaml: {sorted(dupes)}")
    return AppConfig(root=root, settings=settings, companies=companies, filters=filters)


RUBRIC_VERSION_RE = re.compile(r"^\s*rubric_version:\s*(\S+)", re.MULTILINE)


def rubric_version(rubric: str) -> str:
    m = RUBRIC_VERSION_RE.search(rubric)
    if not m:
        raise ConfigError("config/rubric.md must start with a 'rubric_version: <id>' line")
    return m.group(1)
