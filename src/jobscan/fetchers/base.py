"""Fetcher interface, shared HTTP client with retries, and the concurrent fetch runner."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from jobscan.models import CompanyConfig, FetchSettings, Posting

log = logging.getLogger(__name__)


class FetchError(Exception):
    """A company's feed could not be fetched or parsed."""


class Fetcher(Protocol):
    platform: str

    def fetch(self, company: CompanyConfig) -> list[Posting]: ...


def user_agent(contact: str) -> str:
    return f"job-match-scanner/1.0 (+{contact})" if contact else "job-match-scanner/1.0"


def make_client(settings: FetchSettings) -> httpx.Client:
    return httpx.Client(
        timeout=settings.timeout_s,
        headers={"User-Agent": user_agent(settings.contact), "Accept": "application/json"},
        follow_redirects=True,
    )


def get_json(
    client: httpx.Client,
    url: str,
    *,
    retries: int = 3,
    backoff_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """GET a JSON document, retrying 429/5xx and transport errors with exponential backoff."""
    attempt = 0
    while True:
        delay = backoff_s * (2**attempt)
        try:
            resp = client.get(url)
        except httpx.TransportError as e:
            if attempt >= retries:
                raise FetchError(f"{url}: {type(e).__name__}: {e}") from e
        else:
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= retries:
                    raise FetchError(f"{url}: HTTP {resp.status_code} after {retries} retries")
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(float(retry_after), 60.0)
            elif resp.status_code >= 400:
                raise FetchError(f"{url}: HTTP {resp.status_code}")
            else:
                try:
                    return resp.json()
                except ValueError as e:
                    raise FetchError(f"{url}: response is not JSON") from e
        sleep(delay)
        attempt += 1


class BaseFetcher:
    """Common plumbing; subclasses set `platform`, build the URL, and parse the payload."""

    platform: str = ""

    def __init__(self, client: httpx.Client, retries: int = 3) -> None:
        self.client = client
        self.retries = retries

    def url(self, token: str) -> str:
        raise NotImplementedError

    def parse(self, company: CompanyConfig, data: Any) -> list[Posting]:
        raise NotImplementedError

    def fetch(self, company: CompanyConfig) -> list[Posting]:
        assert company.token, f"{company.name} has no token"
        data = get_json(self.client, self.url(company.token), retries=self.retries)
        try:
            return self.parse(company, data)
        except FetchError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise FetchError(f"{company.name}: unexpected {self.platform} payload: {e!r}") from e


def fetcher_for(platform: str, client: httpx.Client, retries: int = 3) -> BaseFetcher:
    from jobscan.fetchers.ashby import AshbyFetcher
    from jobscan.fetchers.greenhouse import GreenhouseFetcher
    from jobscan.fetchers.lever import LeverFetcher

    classes: dict[str, type[BaseFetcher]] = {
        "greenhouse": GreenhouseFetcher,
        "lever": LeverFetcher,
        "ashby": AshbyFetcher,
    }
    if platform not in classes:
        raise ValueError(f"no fetcher for platform {platform!r}")
    return classes[platform](client, retries)


@dataclass
class FetchOutcome:
    postings: dict[str, list[Posting]] = field(default_factory=dict)  # company -> postings
    failures: dict[str, str] = field(default_factory=dict)  # company -> error

    @property
    def fetched(self) -> int:
        return sum(len(v) for v in self.postings.values())


def fetch_all(
    companies: list[CompanyConfig],
    settings: FetchSettings,
    *,
    client: httpx.Client | None = None,
) -> FetchOutcome:
    """Fetch every non-manual company: at most N concurrent requests per platform,
    one request per company. Failures are logged and collected, never raised."""
    own_client = client is None
    http = client or make_client(settings)
    outcome = FetchOutcome()
    by_platform: dict[str, list[CompanyConfig]] = defaultdict(list)
    for c in companies:
        if c.platform != "manual":
            by_platform[c.platform].append(c)

    def run_one(fetcher: BaseFetcher, company: CompanyConfig) -> None:
        started = time.monotonic()
        try:
            postings = fetcher.fetch(company)
        except Exception as e:  # one bad feed must not take down the run
            log.warning("fetch failed for %s (%s): %s", company.name, company.platform, e)
            outcome.failures[company.name] = str(e)
            return
        outcome.postings[company.name] = postings
        log.info(
            "fetched %d postings from %s in %.1fs",
            len(postings),
            company.name,
            time.monotonic() - started,
        )

    try:
        pools = [
            ThreadPoolExecutor(
                max_workers=settings.concurrency_per_platform, thread_name_prefix=platform
            )
            for platform in by_platform
        ]
        futures = []
        for pool, (platform, group) in zip(pools, by_platform.items(), strict=True):
            fetcher = fetcher_for(platform, http, settings.retries)
            futures += [pool.submit(run_one, fetcher, c) for c in group]
        for f in futures:
            f.result()
        for pool in pools:
            pool.shutdown()
    finally:
        if own_client:
            http.close()
    return outcome
