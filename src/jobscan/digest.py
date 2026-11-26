"""Markdown and HTML digest rendering, plus the terminal summary."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date

from markdown_it import MarkdownIt

from jobscan.models import TIER_NOTES, CompanyConfig, Posting, ScoreResult


@dataclass
class DigestEntry:
    posting: Posting
    result: ScoreResult
    tier: str
    message: str | None = None  # recruiter message draft


@dataclass
class Digest:
    day: date
    fetched: int = 0
    new: int = 0
    changed: int = 0
    scored: int = 0
    cost_usd: float = 0.0
    strong: list[DigestEntry] = field(default_factory=list)
    possible: list[DigestEntry] = field(default_factory=list)
    strong_overflow: int = 0
    possible_overflow: int = 0
    failed_companies: dict[str, str] = field(default_factory=dict)
    manual_companies: list[CompanyConfig] = field(default_factory=list)
    cost_cap_hit: bool = False
    notes: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def subject(self) -> str:
        return (
            f"Job matches: {len(self.strong)} strong, {len(self.possible)} possible "
            f"({self.day:%b} {self.day.day})"
        )


def posted(p: Posting) -> str:
    return f"posted {p.posted_at:%Y-%m-%d}" if p.posted_at else "posted date unknown"


def freshness(p: Posting, day: date) -> str:
    """Colour + age: green <=3 days, yellow <=7, orange <=14, red older."""
    if p.posted_at is None:
        return "⚪ posted date unknown"
    age = max(0, (day - p.posted_at.date()).days)
    dot = "🟢" if age <= 3 else "🟡" if age <= 7 else "🟠" if age <= 14 else "🔴"
    when = "today" if age == 0 else "1 day ago" if age == 1 else f"{age} days ago"
    return f"{dot} posted {p.posted_at:%Y-%m-%d} ({when})"


def score_badge(score: int) -> str:
    """Colour for the score: green 90+, blue 80-89 (strong), yellow 65-79 (possible)."""
    square = "🟩" if score >= 90 else "🟦" if score >= 80 else "🟨"
    return f"{square} {score}"


LEGEND = "*Score: 🟩 90+ · 🟦 80-89 · 🟨 65-79 | Posted: 🟢 ≤3 days · 🟡 ≤7 · 🟠 ≤14 · 🔴 older*"


def _md_escape(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


def render_markdown(d: Digest) -> str:
    lines: list[str] = [f"# Job matches: {d.day.isoformat()}", ""]
    if d.dry_run:
        lines += ["*Dry run: nothing was recorded or sent.*", ""]
    lines += [
        f"Fetched **{d.fetched}** · New **{d.new}** · Changed **{d.changed}** · "
        f"Scored **{d.scored}** · Strong **{len(d.strong)}** · Possible **{len(d.possible)}** · "
        f"Est. cost **${d.cost_usd:.2f}**",
        "",
        LEGEND,
        "",
        "## Strong matches",
        "",
    ]
    if not d.strong:
        lines += ["No new strong matches.", ""]
    for i, e in enumerate(d.strong, start=1):
        p, r = e.posting, e.result
        lines.append(f"### {i}. [{_md_escape(p.title)}]({p.url}) · {p.company}")
        lines.append("")
        meta = [
            f"**Score {score_badge(r.score)}**",
            freshness(p, d.day),
            f"tier: {e.tier}",
            p.location_text or "location unknown",
        ]
        if p.comp_text:
            meta.append(p.comp_text)
        lines += [" · ".join(meta), ""]
        if note := TIER_NOTES.get(e.tier):
            lines += [f"> Note: {note}", ""]
        lines.append("**Why it fits**")
        lines += [f"- {reason}" for reason in r.reasons] or ["- (no reasons given)"]
        lines += ["", "**Red flags**"]
        lines += [f"- {flag}" for flag in r.red_flags] or ["- None noted"]
        lines += ["", f"**Lead with:** {r.resume_angle}", ""]
        if e.message:
            lines += ["**Recruiter message (draft)**", ""]
            lines += [f"> {ln}".rstrip() for ln in e.message.splitlines()]
            lines.append("")
    if d.strong_overflow:
        lines += [f"*{d.strong_overflow} more strong matches carried over to the next digest.*", ""]

    lines += ["## Possible matches", ""]
    if not d.possible:
        lines += ["No new possible matches.", ""]
    for e in d.possible:
        p = e.posting
        note = f" ({TIER_NOTES[e.tier]})" if e.tier in TIER_NOTES else ""
        lines.append(
            f"- [{_md_escape(p.title)}]({p.url}) · {p.company} · {score_badge(e.result.score)}"
            f" · {freshness(p, d.day)}{note}"
        )
    if d.possible_overflow:
        lines.append(f"- *{d.possible_overflow} more carried over to the next digest*")
    lines += ["", "---", ""]

    if d.failed_companies:
        lines.append("**Failed to fetch:** " + ", ".join(sorted(d.failed_companies)))
    else:
        lines.append("**Failed to fetch:** none")
    lines.append("")
    lines.append(
        "**Cost cap:** reached; scoring stopped early"
        if d.cost_cap_hit
        else "**Cost cap:** not hit"
    )
    lines.append("")
    for note in d.notes:
        lines += [f"**Note:** {note}", ""]
    if d.manual_companies:
        lines += ["**Check by hand this week** (not fetched automatically):", ""]
        lines += [f"- [{c.name}]({c.careers_url}) ({c.tier})" for c in d.manual_companies]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>{title}</title>
<style>
body {{ font: 15px/1.55 -apple-system, "Segoe UI", Roboto, sans-serif; max-width: 760px;
  margin: 2rem auto; padding: 0 1rem; color: #1d1d1f; background: #fff; }}
h1 {{ font-size: 1.6rem; margin-bottom: .25rem; }}
h2 {{ border-bottom: 1px solid #ddd; padding-bottom: .25rem; margin-top: 2rem; }}
h3 {{ font-size: 1.1rem; margin-bottom: .25rem; }}
a {{ color: #0a58ca; }}
blockquote {{ margin: .5rem 0; padding: .25rem .75rem; background: #fff6e0;
  border-left: 3px solid #e0a800; }}
hr {{ border: 0; border-top: 1px solid #ddd; margin: 2rem 0 1rem; }}
@media (prefers-color-scheme: dark) {{
  body {{ background: #161618; color: #e8e8ea; }} a {{ color: #7ab0ff; }}
  blockquote {{ background: #2b2615; }} h2, hr {{ border-color: #333; }}
}}
</style></head><body>
{body}
</body></html>
"""


# No scripts, frames or remote fetches: defence in depth should markup ever get through.
CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src https: data:"


def render_html(markdown: str, title: str) -> str:
    """Markdown to a standalone page. Raw HTML is off: titles, descriptions, resumes and LLM
    output are untrusted and are shown as text, never run. markdown-it also refuses
    javascript:, vbscript:, file: and data: links."""
    body = MarkdownIt("commonmark", {"html": False}).enable("table").render(markdown)
    return HTML_TEMPLATE.format(title=html.escape(title), body=body, csp=CSP)


def terminal_summary(d: Digest) -> str:
    out = [
        f"{d.subject}  |  fetched {d.fetched}, new {d.new}, changed {d.changed}, "
        f"scored {d.scored}, cost ${d.cost_usd:.2f}"
    ]
    for e in d.strong:
        out.append(
            f"  [{e.result.score:3}] STRONG    {e.posting.title} · {e.posting.company}"
            f" · {posted(e.posting)}"
        )
    for e in d.possible:
        out.append(
            f"  [{e.result.score:3}] possible  {e.posting.title} · {e.posting.company}"
            f" · {posted(e.posting)}"
        )
    if d.failed_companies:
        out.append("  failed to fetch: " + ", ".join(sorted(d.failed_companies)))
    if d.cost_cap_hit:
        out.append("  cost cap reached; scoring stopped early")
    out += [f"  note: {n}" for n in d.notes]
    return "\n".join(out)
