"""Read one watched source into entries, whatever its kind."""

import io
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import feedparser
from pypdf import PdfReader

from release_watch.models import WatchedSource
from release_watch.urls import normalize_url
from release_watch.watch.extract import extract_markdown, html_to_markdown
from release_watch.watch.rules import children, json_entries, json_path
from release_watch.watch.split import Entry, split_entries

ReadOutcome = Literal["ok", "suspect", "error", "gone"]


@dataclass
class ReadResult:
    outcome: ReadOutcome
    reason: str
    entries: list[Entry] = field(default_factory=list)
    size: int = 0
    markdown: str = ""
    final_url: str = ""
    http_status: int | None = None


def _failed(result) -> ReadResult | None:
    mapped = {"blocked": "suspect", "gone": "gone", "error": "error"}.get(result.outcome)
    if mapped:
        return ReadResult(mapped, result.reason, size=result.bytes, final_url=result.final_url,
                          http_status=result.status)
    return None


def _feed_entries(text: str) -> list[Entry]:
    entries = []
    for item in feedparser.parse(text).entries:
        title = item.get("title", "").strip()
        content = item.get("content")
        html = content[0].get("value", "") if content else item.get("summary", "")
        published = item.get("published_parsed") or item.get("updated_parsed")
        entries.append(Entry(
            key=str(item.get("id") or item.get("link") or title), heading=title,
            body=f"## {title}\n\n{html_to_markdown(html)}".strip(), url=item.get("link"),
            published_at=datetime(*published[:6], tzinfo=UTC) if published else None,
        ))
    return entries


def unique_keys(entries: list[Entry]) -> list[Entry]:
    """Feeds and JSON listings can repeat an id; suffix repeats in order, as the splitter does."""
    seen: dict[str, int] = {}
    for e in entries:
        seen[e.key] = seen.get(e.key, 0) + 1
        if seen[e.key] > 1:
            e.key = f"{e.key} ({seen[e.key]})"
    return entries


# A version number with a pre-GA marker right after it: v1.18.4-rc.1, 2.0.0-beta.3, "1.19 Beta", 4.2.0.dev1.
PRE_RELEASE = re.compile(
    r"\bv?\d+(?:\.\d+)+(?:[-_.]|[-_.]?\s)?"
    r"(?:rc|alpha|beta|pre(?:view|release)?|dev|nightly|snapshot|canary|early[- ]access)(?:[-_.]?\d+)*(?![a-z])",
    re.I)


def is_prerelease(text: str) -> bool:
    """Release candidates, alphas, betas and previews are not releases the owner tracks."""
    return bool(PRE_RELEASE.search(text))


# The appendix that ends many vendor PDFs: third-party components and their licences change every release and
# say nothing about the product. A contents line ("l Third-party contributions", "... 20") doesn't match.
_APPENDIX = re.compile(r"(?i)^\s*(?:list of )?third[- ]party (?:contributions|components|software|licen[cs]es?)\s*$")
_RUNNING_MIN_PAGES = 3


def _running_lines(pages: list[list[str]]) -> set[str]:
    """Page headers and footers ("Release Notes 11"): short lines on most pages, the same but for their numbers."""
    if len(pages) < _RUNNING_MIN_PAGES:
        return set()
    seen: dict[str, int] = {}
    for lines in pages:
        for key in {re.sub(r"\d+", "#", ln.strip()) for ln in lines if ln.strip() and len(ln.strip()) <= 80}:
            seen[key] = seen.get(key, 0) + 1
    return {k for k, n in seen.items() if n >= _RUNNING_MIN_PAGES and n * 2 >= len(pages)}


def pdf_text(content: bytes) -> str:
    """The PDF's text without page headers and footers or the third-party appendix, so a new release's diff shows
    the release, not renumbered pages and library licences."""
    try:
        reader = PdfReader(io.BytesIO(content))
        pages = [(page.extract_text() or "").strip().splitlines() for page in reader.pages]
    except Exception:  # pypdf raises many kinds of errors on damaged or encrypted files
        return ""
    running = _running_lines(pages)
    out: list[str] = []
    for i, lines in enumerate(pages):
        kept = [ln for ln in lines if re.sub(r"\d+", "#", ln.strip()) not in running]
        cut = next((j for j, ln in enumerate(kept) if i > 0 and _APPENDIX.match(ln)), None)
        if cut is not None:
            if text := "\n".join(kept[:cut]).strip():
                out.append(text)
            break
        if text := "\n".join(kept).strip():
            out.append(text)
    return "\n\n".join(out)


async def read_source(source: WatchedSource, fetcher) -> ReadResult:
    result = await _read(source, fetcher)
    result.entries = unique_keys([e for e in result.entries if not is_prerelease(e.heading)])
    return result


async def _read(source: WatchedSource, fetcher) -> ReadResult:
    if source.kind == "index_page":
        follow = source.follow or {"pick": {"type": "links"}}
        result, kids = await children(fetcher, source.url, follow)
        if failed := _failed(result):
            return failed
        if follow.get("pick", {}).get("type") == "versions":
            entries = [Entry(key=k.title, heading=k.title, body=k.title) for k in kids]
        else:
            # The body must differ per child: compare() treats a known body under a new key as a rename.
            entries = [Entry(key=normalize_url(k.url), heading=k.title, body=f"[{k.title}]({k.url})", url=k.url,
                             parts=k.parts) for k in kids]
        return ReadResult("ok", "", entries, result.bytes, "", result.final_url, result.status)

    result = await fetcher.fetch(source.url)
    if failed := _failed(result):
        return failed
    done = dict(size=result.bytes, final_url=result.final_url, http_status=result.status)
    if "pdf" in result.content_type.lower() or result.text.startswith("%PDF"):
        text = pdf_text(result.content)
        if not text:
            return ReadResult("suspect", "pdf_unparsed", **done)
        # A PDF has no markup to split on: the document is one entry, so a change arrives as an edit with a diff.
        heading = source.title or source.url
        return ReadResult("ok", "", [Entry(key="pdf", heading=heading, body=text)], markdown=text, **done)
    if source.kind == "feed":
        return ReadResult("ok", "", _feed_entries(result.text), markdown="", **done)
    rule = source.split_rule or {}
    if "json" in rule:
        return ReadResult("ok", "", json_entries(result.text, rule["json"]), **done)
    if "json_html" in rule:  # one JSON field holds the page's HTML (a Zendesk article): split it like a page
        html = "\n".join(str(v) for v in json_path(json.loads(result.text), rule["json_html"]))
        md = html_to_markdown(html)
    else:
        md = extract_markdown(result.text, source.url, source.selector)
    return ReadResult("ok", "", split_entries(md, rule), markdown=md, **done)
