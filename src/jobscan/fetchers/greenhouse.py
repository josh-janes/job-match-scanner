"""Greenhouse Job Board API: GET /v1/boards/{token}/jobs?content=true"""

from __future__ import annotations

from typing import Any

from jobscan.fetchers.base import BaseFetcher, FetchError
from jobscan.fetchers.util import parse_dt
from jobscan.models import CompanyConfig, Posting
from jobscan.normalize import find_compensation, html_to_text, parse_location


class GreenhouseFetcher(BaseFetcher):
    platform = "greenhouse"

    def url(self, token: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"

    def parse(self, company: CompanyConfig, data: Any) -> list[Posting]:
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise FetchError(f"{company.name}: greenhouse payload has no 'jobs' list")
        out: list[Posting] = []
        for job in data["jobs"]:
            location = (job.get("location") or {}).get("name") or ""
            description = html_to_text(job.get("content"), unescape_first=True)
            loc = parse_location(location)
            departments = job.get("departments") or []
            out.append(
                Posting.build(
                    platform=self.platform,
                    company=company.name,
                    platform_job_id=str(job["id"]),
                    title=job["title"],
                    description=description,
                    location_text=location,
                    workplace=loc.workplace,
                    countries=loc.countries,
                    department=departments[0]["name"] if departments else None,
                    url=job["absolute_url"],
                    posted_at=parse_dt(job.get("first_published") or job.get("updated_at")),
                    comp_text=find_compensation(description),
                )
            )
        return out
