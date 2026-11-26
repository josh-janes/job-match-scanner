"""Deterministic pre-LLM filters. Every rejection records the rule that made it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from jobscan.models import TIER_ORDER, FiltersConfig, Posting
from jobscan.normalize import parse_location, region_of, split_locations


@dataclass
class Rejection:
    posting: Posting
    rule: str
    detail: str = ""


@dataclass
class FilterResult:
    kept: list[Posting] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    capped: list[Posting] = field(default_factory=list)  # passed but over the per-run cap

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.rejected:
            out[r.rule] = out.get(r.rule, 0) + 1
        if self.capped:
            out["cap"] = len(self.capped)
        return out


class Filters:
    def __init__(self, cfg: FiltersConfig, now: datetime | None = None) -> None:
        self.cfg = cfg
        self.now = now or datetime.now(UTC)

        def rx(patterns: list[str]) -> list[re.Pattern[str]]:
            return [re.compile(p, re.IGNORECASE) for p in patterns]

        self.include = rx(cfg.title_include)
        self.exclude = rx(cfg.title_exclude)
        self.preferred = rx(cfg.seniority_preferred)
        self.level_rejected = rx(cfg.seniority_rejected)
        self.desc_exclude = rx(cfg.description_exclude)
        allowed = cfg.locations_allowed
        self.remote_countries = {c.upper() for c in allowed.remote_countries}
        self.remote_regions = set(allowed.remote_regions)
        self.metros = set(allowed.metros)
        self.excluded_regions = set(cfg.location_exclude_regions)

    # ------------------------------------------------------------------ single rules

    def check_title(self, title: str) -> tuple[str, str] | None:
        if not any(p.search(title) for p in self.include):
            return "title_include", "no include pattern matched"
        for p in self.exclude:
            if p.search(title):
                return "title_exclude", p.pattern
        if not any(p.search(title) for p in self.preferred):
            for p in self.level_rejected:
                if p.search(title):
                    return "seniority", p.pattern
        return None

    def check_location(self, posting: Posting) -> tuple[str, str] | None:
        """None means pass. Unknown locations pass so the scorer can judge them."""
        text = posting.location_text or ""
        whole = parse_location(text, posting.workplace)
        if self.metros.intersection(whole.metros):
            return None

        known_regions: set[str] = set()
        anything_known = False
        unknown_remote = False
        candidates: list[tuple[str | None, list[str], list[str]]] = []
        for part in split_locations(text) if text.strip() else []:
            info = parse_location(part)
            workplace = info.workplace or posting.workplace
            candidates.append((workplace, info.countries, info.regions))
            if not info.known and workplace == "remote":
                unknown_remote = True
        # Countries the feed itself reports (Lever `country`, Ashby addresses).
        if posting.countries:
            candidates.append((posting.workplace, posting.countries, []))

        for workplace, countries, regions in candidates:
            if not countries and not regions:
                continue
            anything_known = True
            for c in countries:
                known_regions |= region_of(c) | {c}
            known_regions |= set(regions)
            if workplace == "remote" and (
                self.remote_countries.intersection(countries)
                or self.remote_regions.intersection(regions)
            ):
                return None
            # A region-wide posting ("Americas", "Anywhere") that isn't explicitly onsite.
            if workplace in (None, "remote") and self.remote_regions.intersection(regions):
                return None

        if not anything_known or (unknown_remote and not posting.countries):
            return None
        region_tags = {r for r in known_regions if r.islower()}  # drop ISO codes
        if region_tags and region_tags <= self.excluded_regions:
            return "location_exclude", ", ".join(sorted(region_tags))
        return "location", text[:80] or ",".join(posting.countries)

    def check_description(self, description: str) -> tuple[str, str] | None:
        for p in self.desc_exclude:
            if p.search(description):
                return "description_exclude", p.pattern
        return None

    def check_age(self, posting: Posting) -> tuple[str, str] | None:
        if self.cfg.max_age_days is None or posting.posted_at is None:
            return None
        age = (self.now - posting.posted_at).days
        if age > self.cfg.max_age_days:
            return "too_old", f"posted {age} days ago"
        return None

    def check(self, posting: Posting) -> tuple[str, str] | None:
        return (
            self.check_age(posting)
            or self.check_title(posting.title)
            or self.check_location(posting)
            or self.check_description(posting.description)
        )

    # ------------------------------------------------------------------ pipeline

    def apply(
        self, postings: list[Posting], tiers: dict[str, str], now: datetime | None = None
    ) -> FilterResult:
        """Run every rule, then cap. Order: postings from the last `recent_days` first,
        then tier (priority, tier2, warm_intro, later), then newest first. A posting with
        no date counts as recent."""
        result = FilterResult()
        passed: list[Posting] = []
        for p in postings:
            rejection = self.check(p)
            if rejection:
                result.rejected.append(Rejection(p, *rejection))
            else:
                passed.append(p)

        cutoff = (now or self.now) - timedelta(days=self.cfg.recent_days)
        epoch = datetime.min.replace(tzinfo=UTC)

        def order(p: Posting) -> tuple[bool, int, float]:
            stale = p.posted_at is not None and p.posted_at < cutoff
            tier = TIER_ORDER.get(tiers.get(p.company, "later"), len(TIER_ORDER))
            return stale, tier, -(p.posted_at or epoch).timestamp()

        passed.sort(key=order)
        cap = self.cfg.max_scored_per_run
        result.kept, result.capped = passed[:cap], passed[cap:]
        return result
