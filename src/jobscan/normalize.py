"""Text normalization: HTML to plain text, location parsing, compensation sniffing."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from jobscan.models import MAX_DESCRIPTION_CHARS

_BLOCK_TAGS = ("p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr")


def html_to_text(raw: str | None, *, unescape_first: bool = False) -> str:
    """Strip HTML to readable plain text, capped at 12,000 characters.

    Greenhouse double-encodes its content (``&lt;p&gt;``), so callers pass
    ``unescape_first=True`` for it.
    """
    if not raw:
        return ""
    if unescape_first:
        raw = html.unescape(raw)
    tree = HTMLParser(raw)
    for tag in ("script", "style"):
        for node in tree.css(tag):
            node.decompose()
    for tag in _BLOCK_TAGS:
        for node in tree.css(tag):
            if tag == "li":
                node.insert_before("\n- ")
            else:
                node.insert_before("\n")
                node.insert_after("\n")
    root = tree.body or tree.root
    text = root.text(separator="", strip=False) if root is not None else ""
    return clean_text(text)


def clean_text(text: str) -> str:
    text = html.unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln in ("", "-"):
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out).strip()[:MAX_DESCRIPTION_CHARS]


# --------------------------------------------------------------------------- location

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
}  # fmt: skip
CA_PROVINCES = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}

# Keyword -> ISO country code. Checked as whole words, case-insensitive.
COUNTRY_KEYWORDS: dict[str, str] = {
    "canada": "CA", "canadian": "CA", "toronto": "CA", "vancouver": "CA", "calgary": "CA",
    "montreal": "CA", "montréal": "CA", "ottawa": "CA", "waterloo": "CA", "edmonton": "CA",
    "kitchener": "CA", "ontario": "CA", "british columbia": "CA", "alberta": "CA", "quebec": "CA",
    "united states": "US", "usa": "US", "us": "US", "u.s.": "US", "u.s.a.": "US", "america": "US",
    "san francisco": "US", "new york": "US", "nyc": "US", "seattle": "US", "austin": "US",
    "boston": "US", "chicago": "US", "denver": "US", "los angeles": "US", "menlo park": "US",
    "palo alto": "US", "mountain view": "US", "sunnyvale": "US", "san jose": "US",
    "washington": "US", "atlanta": "US", "miami": "US", "dallas": "US", "portland": "US",
    "bellevue": "US", "san diego": "US", "philadelphia": "US", "pittsburgh": "US",
    "california": "US", "texas": "US", "colorado": "US", "massachusetts": "US",
    "mexico": "MX", "brazil": "BR", "são paulo": "BR", "sao paulo": "BR", "argentina": "AR",
    "colombia": "CO", "chile": "CL", "costa rica": "CR",
    "united kingdom": "GB", "uk": "GB", "london": "GB", "england": "GB", "manchester": "GB",
    "edinburgh": "GB", "scotland": "GB", "ireland": "IE", "dublin": "IE",
    "germany": "DE", "berlin": "DE", "munich": "DE", "france": "FR", "paris": "FR",
    "spain": "ES", "madrid": "ES", "barcelona": "ES", "portugal": "PT", "lisbon": "PT",
    "netherlands": "NL", "amsterdam": "NL", "poland": "PL", "warsaw": "PL", "krakow": "PL",
    "sweden": "SE", "stockholm": "SE", "denmark": "DK", "copenhagen": "DK", "norway": "NO",
    "finland": "FI", "switzerland": "CH", "zurich": "CH", "zürich": "CH", "italy": "IT",
    "milan": "IT", "belgium": "BE", "austria": "AT", "czech": "CZ", "prague": "CZ",
    "romania": "RO", "estonia": "EE", "lithuania": "LT", "greece": "GR", "serbia": "RS",
    "israel": "IL", "tel aviv": "IL",
    "india": "IN", "bangalore": "IN", "bengaluru": "IN", "hyderabad": "IN", "pune": "IN",
    "mumbai": "IN", "delhi": "IN", "chennai": "IN", "gurgaon": "IN", "noida": "IN",
    "japan": "JP", "tokyo": "JP", "singapore": "SG", "australia": "AU", "sydney": "AU",
    "melbourne": "AU", "new zealand": "NZ", "korea": "KR", "seoul": "KR", "china": "CN",
    "beijing": "CN", "shanghai": "CN", "hong kong": "HK", "taiwan": "TW", "taipei": "TW",
    "philippines": "PH", "manila": "PH", "indonesia": "ID", "jakarta": "ID", "vietnam": "VN",
    "malaysia": "MY", "thailand": "TH", "bangkok": "TH",
}  # fmt: skip

EU_COUNTRIES = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT",
    "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "NO", "CH", "RS",
    "IL",
}  # fmt: skip
APAC_COUNTRIES = {"JP", "SG", "AU", "NZ", "KR", "CN", "HK", "TW", "PH", "ID", "VN", "MY", "TH"}
NORTH_AMERICA = {"US", "CA", "MX"}
AMERICAS = NORTH_AMERICA | {"BR", "AR", "CO", "CL", "CR"}

REGION_KEYWORDS: dict[str, str] = {
    "north america": "north_america",
    "namer": "north_america",
    "americas": "americas",
    "latam": "latam",
    "emea": "eu",
    "europe": "eu",
    "eu": "eu",
    "apac": "apac",
    "asia": "apac",
    "anywhere": "global",
    "worldwide": "global",
    "global": "global",
}

METRO_KEYWORDS: dict[str, list[str]] = {
    "calgary": ["calgary"],
    "sf_bay_area": [
        "san francisco", "sf", "bay area", "oakland", "berkeley", "palo alto", "mountain view",
        "menlo park", "san mateo", "redwood city", "sunnyvale", "san jose", "foster city",
        "cupertino", "santa clara", "emeryville", "south san francisco", "burlingame",
    ],
    "nyc": ["new york", "nyc", "brooklyn", "manhattan", "jersey city"],
    "toronto": ["toronto"],
    "vancouver": ["vancouver"],
    "seattle": ["seattle", "bellevue", "redmond"],
}  # fmt: skip


def _kw_regex(words: list[str]) -> re.Pattern[str]:
    alts = sorted((re.escape(w) for w in words), key=len, reverse=True)
    return re.compile(r"(?<![\w.])(?:" + "|".join(alts) + r")(?![\w])", re.IGNORECASE)


_COUNTRY_RE = _kw_regex(list(COUNTRY_KEYWORDS))
_REGION_RE = _kw_regex(list(REGION_KEYWORDS))
_METRO_RES = {metro: _kw_regex(words) for metro, words in METRO_KEYWORDS.items()}
_ABBREV_RE = re.compile(r",\s*([A-Z]{2})\b")
_REMOTE_RE = re.compile(r"\bremote\b|\bwork from home\b|\bdistributed\b", re.IGNORECASE)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.IGNORECASE)
_ONSITE_RE = re.compile(r"\bon-?site\b|\bin[- ]office\b|\bin office\b", re.IGNORECASE)
_SPLIT_RE = re.compile(r"\s*(?:;|\||/|\bor\b|\n)\s*", re.IGNORECASE)


@dataclass
class LocationInfo:
    workplace: str | None = None
    countries: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    metros: list[str] = field(default_factory=list)

    @property
    def known(self) -> bool:
        return bool(self.countries or self.regions or self.metros)


def _add(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def parse_location(text: str, workplace_hint: str | None = None) -> LocationInfo:
    """Best-effort mapping of a raw location string to workplace, countries, regions, metros.

    Unknown stays unknown: an unrecognised string returns an empty LocationInfo, and the
    filter lets it through to the scorer.
    """
    info = LocationInfo(workplace=normalize_workplace(workplace_hint))
    if info.workplace is None:
        if _HYBRID_RE.search(text):
            info.workplace = "hybrid"
        elif _REMOTE_RE.search(text):
            info.workplace = "remote"
        elif _ONSITE_RE.search(text):
            info.workplace = "onsite"

    for m in _REGION_RE.finditer(text):
        _add(info.regions, REGION_KEYWORDS[m.group(0).lower()])
    for metro, rx in _METRO_RES.items():
        if rx.search(text):
            _add(info.metros, metro)
    for m in _COUNTRY_RE.finditer(text):
        word = m.group(0).lower()
        # "America" alone is part of "the Americas"/"North America", handled as regions.
        if word == "america" and re.search(r"(north|south|latin)\s+america", text, re.I):
            continue
        _add(info.countries, COUNTRY_KEYWORDS[word])
    for m in _ABBREV_RE.finditer(text):
        code = m.group(1)
        if code in CA_PROVINCES and "US" not in info.countries:
            _add(info.countries, "CA")
        elif code in US_STATES:
            _add(info.countries, "US")
    if "north_america" in info.regions:
        for c in ("US", "CA"):
            _add(info.countries, c)
    return info


def split_locations(text: str) -> list[str]:
    """Split a multi-location string ("NYC; SF", "Remote, US or Canada") into parts."""
    parts = [p for p in _SPLIT_RE.split(text) if p and p.strip()]
    return parts or [text]


def normalize_workplace(value: str | None) -> str | None:
    if not value:
        return None
    v = value.lower().replace("-", "").replace("_", "").replace(" ", "")
    if v in ("remote", "fullyremote"):
        return "remote"
    if v == "hybrid":
        return "hybrid"
    if v in ("onsite", "inoffice", "office"):
        return "onsite"
    return None


def country_from_name(name: str | None) -> str | None:
    """Map a country name or code from a feed (e.g. Ashby's addressCountry) to ISO alpha-2."""
    if not name:
        return None
    n = name.strip()
    if len(n) == 2 and n.isalpha():
        return n.upper()
    aliases = {"usa": "US", "united states of america": "US", "uk": "GB"}
    if n.lower() in aliases:
        return aliases[n.lower()]
    return COUNTRY_KEYWORDS.get(n.lower())


def region_of(country: str) -> set[str]:
    regions: set[str] = set()
    if country in NORTH_AMERICA:
        regions.add("north_america")
    if country in AMERICAS:
        regions.add("americas")
    if country in EU_COUNTRIES:
        regions.add("eu")
    if country == "GB":
        regions.add("uk")
    if country == "IN":
        regions.add("india")
    if country in APAC_COUNTRIES:
        regions.add("apac")
    return regions


# --------------------------------------------------------------------------- compensation

_COMP_RE = re.compile(
    r"(?:(?:CA|US|C|USD|CAD)?\$|USD\s?|CAD\s?)\s?\d{2,3}(?:[,.]\d{3}|\.\d+)?\s?[kK]?"
    r"\s*(?:-|\u2013|\u2014|to)\s*"
    r"(?:(?:CA|US|C|USD|CAD)?\$|USD\s?|CAD\s?)?\s?\d{2,3}(?:[,.]\d{3}|\.\d+)?\s?[kK]?"
    r"(?:\s*(?:USD|CAD))?",
)


def find_compensation(text: str) -> str | None:
    """Pull the first salary range out of free text, e.g. '$180,000 - $220,000 USD'."""
    m = _COMP_RE.search(text)
    return m.group(0).strip() if m else None
