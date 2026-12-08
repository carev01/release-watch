"""Split a release-notes page into entries: one per date or version heading (spec 7.2 step 4)."""

import re
from dataclasses import dataclass
from datetime import datetime

_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
DATE_RE = re.compile(
    rf"\b(?:\d{{4}}-\d{{1,2}}(?:-\d{{1,2}})?|\d{{1,2}}/\d{{1,2}}/\d{{4}}|"
    rf"{_MONTH}\.?\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?\d{{4}}|\d{{1,2}}\s+{_MONTH}\.?,?\s+\d{{4}})\b",
    re.I,
)
VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+){1,3}(?:[-.][0-9A-Za-z]+)?\b|\b\d{2}-\d\b")
_CHAPTER = re.compile(r"^\s*\d+(?:\.\d+)*\.\s+")  # "5.2.1.1. " in numbered docs (Red Hat)


def heading_version(heading: str) -> str | None:
    """The version a title names, ignoring a leading chapter number."""
    m = VERSION_RE.search(_CHAPTER.sub("", heading))
    return m.group(0) if m else None

BOLD_LEVEL = 5
_ATX = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_BOLD = re.compile(r"^\*\*(.+?)\*\*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


@dataclass
class Entry:
    key: str
    heading: str
    body: str
    url: str | None = None
    published_at: datetime | None = None
    parts: tuple[str, ...] = ()  # an index child's sub-pages, read with it in entry mode


def entry_key(heading: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[#*_]+", " ", heading)).strip().casefold()


_IMAGE_MD = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_MD = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_PRIVATE_USE = re.compile("[\ue000-\uf8ff\u200b]")
_EMPHASIS = re.compile(r"(\*\*|__)(.+?)\1")


# Copy-link button text rendered into headings (Red Hat docs: "Copy linkLink copied to clipboard!").
_COPY_LINK = re.compile(r"\s*copy link\s*(link copied to clipboard!?)?\s*$", re.I)


def _clean_heading(text: str) -> str:
    """Heading text without link or image markup (anchor links, copy-link icons)."""
    text = _IMAGE_MD.sub("", text)
    while _LINK_MD.search(text):
        text = _LINK_MD.sub(r"\1", text)
    text = _PRIVATE_USE.sub("", text)  # icon-font glyphs (Sphinx permalink \uf0c1)
    text = _EMPHASIS.sub(r"\2", text)
    text = _COPY_LINK.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, heading text), skipping fenced code."""
    found, in_fence = [], False
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if m := _ATX.match(line):
            found.append((i, len(m.group(1)), _clean_heading(m.group(2))))
        elif m := _BOLD.match(line.strip()):
            found.append((i, BOLD_LEVEL, _clean_heading(m.group(1))))
    return found


def _looks_dated(text: str) -> bool:
    return bool(DATE_RE.search(text) or VERSION_RE.search(text))


def split_entries(markdown: str, rule: dict | None = None) -> list[Entry]:
    rule = rule or {}
    if rule.get("whole"):
        key = rule.get("key", "page")
        return [Entry(key=key, heading=key, body=markdown.strip())]

    lines = markdown.splitlines()
    heads = _headings(lines)
    if "line_regex" in rule:  # dates on plain lines, e.g. MadCap dropdown hotspots: each runs to the next one
        pattern = re.compile(rule["line_regex"], re.I)
        starts = [(i, 0, text) for i, line in enumerate(lines)
                  if (text := _clean_heading(line.lstrip("#").strip())) and pattern.search(text)]
        heads = starts
    elif "heading_regex" in rule:
        pattern = re.compile(rule["heading_regex"], re.I)
        starts = [h for h in heads if pattern.search(h[2])]
    else:
        level = rule.get("heading_level")
        if level is None:
            counts: dict[int, int] = {}
            for _, lvl, text in heads:
                if _looks_dated(text):
                    counts[lvl] = counts.get(lvl, 0) + 1
            if not counts:
                return []
            level = min(counts, key=lambda lvl: (-counts[lvl], lvl))
        starts = [h for h in heads if h[1] == level]
    if "within" in rule:  # keep only entries whose enclosing section heading matches (skip a page's FAQ)
        section = re.compile(rule["within"], re.I)
        starts = [s for s in starts
                  if (parent := next((t for i, lvl, t in reversed(heads) if i < s[0] and lvl < s[1]), None))
                  and section.search(parent)]

    entries: list[Entry] = []
    seen: dict[str, int] = {}
    # to_next_match: an entry runs to the next matching heading, keeping same-level sections inside it.
    bounds = starts if rule.get("to_next_match") else heads
    for idx, lvl, text in starts:
        end = next((j for j, l2, _ in bounds if j > idx and l2 <= lvl), len(lines))
        if "end_regex" in rule:  # a page's own section blurbs end the entry above them
            stop = re.compile(rule["end_regex"], re.I)
            end = next((j for j in range(idx + 1, end) if stop.search(lines[j].strip())), end)
        body = "\n".join(lines[idx:end]).strip()
        # key_date: a page that holds only the current release (AvePoint's "What's New in this Release") names it by
        # its release date, so the next release is a new entry rather than an edit that rewrites the whole page.
        if rule.get("key_date") and not DATE_RE.search(text) and (date := DATE_RE.search(body)):
            text = f"{text} – {date.group(0)}"
        key = entry_key(text)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key} ({seen[key]})"
        entries.append(Entry(key=key, heading=text, body=body))
    return entries


def own_release(markdown: str, heading: str) -> str:
    """A release page cut before the older releases it repeats underneath ("Lina 7.4.2" carries "Lina 7.4.1"):
    the cut is at the first heading that reads like this one with only the version changed."""
    version = heading_version(heading)
    if not version:
        return markdown
    shape = _clean_heading(heading).replace(version, "\0").casefold()
    lines = markdown.splitlines()
    for i, level, text in _headings(lines):
        other = heading_version(text)
        if i and other and other != version and text.replace(other, "\0").casefold() == shape:
            return "\n".join(lines[:i]).strip()
    return markdown
