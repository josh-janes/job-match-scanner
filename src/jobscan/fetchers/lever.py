"""Lever Postings API: GET /v0/postings/{token}?mode=json"""

from __future__ import annotations

from typing import Any

from jobscan.fetchers.base import BaseFetcher, FetchError
from jobscan.fetchers.util import parse_dt
from jobscan.models import CompanyConfig, Posting
from jobscan.normalize import (
    clean_text,
    find_compensation,
    html_to_text,
    normalize_workplace,
    parse_location,
)


def _salary(job: dict[str, Any]) -> str | None:
    rng = job.get("salaryRange")
    if isinstance(rng, dict) and rng.get("min") is not None:
        cur = rng.get("currency") or ""
        interval = (rng.get("interval") or "").replace("-", " ")
        return f"{cur} {rng['min']:,} - {rng.get('max', rng['min']):,} {interval}".strip()
    desc = job.get("salaryDescriptionPlain")
    return clean_text(desc) if desc else None


def _description(job: dict[str, Any]) -> str:
    parts = [job.get("descriptionPlain") or html_to_text(job.get("description"))]
    for section in job.get("lists") or []:
        parts.append(section.get("text", ""))
        parts.append(html_to_text(section.get("content")))
    parts.append(job.get("additionalPlain") or html_to_text(job.get("additional")))
    return clean_text("\n\n".join(p for p in parts if p))


class LeverFetcher(BaseFetcher):
    platform = "lever"

    def url(self, token: str) -> str:
        return f"https://api.lever.co/v0/postings/{token}?mode=json"

    def parse(self, company: CompanyConfig, data: Any) -> list[Posting]:
        if not isinstance(data, list):
            raise FetchError(f"{company.name}: lever payload is not a list")
        out: list[Posting] = []
        for job in data:
            cats = job.get("categories") or {}
            locations = cats.get("allLocations") or (
                [cats["location"]] if cats.get("location") else []
            )
            location = "; ".join(locations)
            description = _description(job)
            loc = parse_location(location, normalize_workplace(job.get("workplaceType")))
            countries = loc.countries
            if job.get("country") and job["country"] not in countries:
                countries = [*countries, job["country"]]
            out.append(
                Posting.build(
                    platform=self.platform,
                    company=company.name,
                    platform_job_id=str(job["id"]),
                    title=job["text"],
                    description=description,
                    location_text=location,
                    workplace=loc.workplace,
                    countries=countries,
                    department=cats.get("department") or cats.get("team"),
                    url=job["hostedUrl"],
                    posted_at=parse_dt(job.get("createdAt")),
                    comp_text=_salary(job) or find_compensation(description),
                )
            )
        return out
