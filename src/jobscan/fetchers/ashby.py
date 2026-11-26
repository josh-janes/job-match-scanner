"""Ashby Posting API: GET /posting-api/job-board/{token}?includeCompensation=true"""

from __future__ import annotations

from typing import Any

from jobscan.fetchers.base import BaseFetcher, FetchError
from jobscan.fetchers.util import parse_dt
from jobscan.models import CompanyConfig, Posting
from jobscan.normalize import (
    clean_text,
    country_from_name,
    find_compensation,
    html_to_text,
    normalize_workplace,
    parse_location,
)


def _country(address: Any) -> str | None:
    if not isinstance(address, dict):
        return None
    return country_from_name((address.get("postalAddress") or {}).get("addressCountry"))


def _comp(job: dict[str, Any]) -> str | None:
    comp = job.get("compensation") or {}
    return comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary")


class AshbyFetcher(BaseFetcher):
    platform = "ashby"

    def url(self, token: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true"

    def parse(self, company: CompanyConfig, data: Any) -> list[Posting]:
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise FetchError(f"{company.name}: ashby payload has no 'jobs' list")
        out: list[Posting] = []
        for job in data["jobs"]:
            if job.get("isListed") is False:
                continue
            locations = [job.get("location") or ""]
            countries: list[str] = []
            if c := _country(job.get("address")):
                countries.append(c)
            for sec in job.get("secondaryLocations") or []:
                if sec.get("location"):
                    locations.append(sec["location"])
                if (c := _country(sec.get("address"))) and c not in countries:
                    countries.append(c)
            location = "; ".join(loc for loc in locations if loc)
            workplace = normalize_workplace(job.get("workplaceType"))
            if workplace is None and job.get("isRemote"):
                workplace = "remote"
            loc = parse_location(location, workplace)
            for c in loc.countries:
                if c not in countries:
                    countries.append(c)
            description = clean_text(job.get("descriptionPlain") or "") or html_to_text(
                job.get("descriptionHtml")
            )
            out.append(
                Posting.build(
                    platform=self.platform,
                    company=company.name,
                    platform_job_id=str(job["id"]),
                    title=job["title"],
                    description=description,
                    location_text=location,
                    workplace=loc.workplace,
                    countries=countries,
                    department=job.get("department") or job.get("team"),
                    url=job["jobUrl"],
                    posted_at=parse_dt(job.get("publishedAt")),
                    comp_text=_comp(job) or find_compensation(description),
                )
            )
        return out
