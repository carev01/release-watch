"""Propose release-notes candidates from DocExtractor's catalog (briefing: "Finding release-notes pages").

DocExtractor's full-text search is not used: it takes ~100 s per page and shares a database with the crawler.
Matching TOC titles *and* URLs finds the same pages, since search hits matching only in the body are noise.
"""

import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from release_watch.docextractor import DocExtractorError
from release_watch.fetch import FetchResult
from release_watch.models import (
    CatalogProduct,
    CatalogSource,
    CatalogVendor,
    Entry,
    EntryEvent,
    Snapshot,
    WatchedSource,
)
from release_watch.urls import normalize_url

log = logging.getLogger(__name__)

RELEASE_PATTERN = re.compile(
    r"release[ _-]?notes?|what[’'`]?[ _-]?s[ _-]?new|new[ _-]features|change[ _-]?log|revision[ _-]history"
    r"|(?<![a-z])readme(?![a-z])"
    r"|product[ _-]updates",
    re.IGNORECASE,
)


@dataclass
class Proposal:
    vendor_name: str
    product_de_id: str | None
    de_source_id: str | None
    de_article_id: str | None
    url: str
    title: str | None
    kind_hint: str
    reason: str


def _watchable_sources(session: Session) -> dict[str, tuple[CatalogSource, CatalogProduct, str]]:
    rows = session.execute(
        select(CatalogSource, CatalogProduct, CatalogVendor.name)
        .join(CatalogProduct, CatalogProduct.de_id == CatalogSource.product_de_id)
        .join(CatalogVendor, CatalogVendor.de_id == CatalogProduct.vendor_de_id)
        .where(CatalogSource.active.is_(True), CatalogProduct.active.is_(True),
               CatalogProduct.excluded.is_(False), CatalogVendor.active.is_(True))
    ).all()
    return {str(src.de_id): (src, prod, vendor) for src, prod, vendor in rows}


def _walk(entries: list[dict]):
    for entry in entries:
        yield entry
        yield from _walk(entry.get("children") or [])


def _first_url(entry: dict) -> str | None:
    if entry.get("url"):
        return entry["url"]
    for child in _walk(entry.get("children") or []):
        if child.get("url"):
            return child["url"]
    return None


def _toc_matches(entries: list[dict]):
    """Matching TOC entries; a matching branch is returned once and its children are not searched."""
    for entry in entries:
        if RELEASE_PATTERN.search(entry.get("title") or "") or RELEASE_PATTERN.search(entry.get("url") or ""):
            yield entry
        else:
            yield from _toc_matches(entry.get("children") or [])


async def _toc(client, source_id: str, errors: list[str]) -> list[dict]:
    try:
        return await client.get_toc(source_id)
    except DocExtractorError as exc:
        log.warning("toc skipped for source %s: %s", source_id, exc)
        errors.append(source_id)
        return []


async def propose_candidates(client, session: Session) -> tuple[list[Proposal], int]:
    """Proposals, plus how many sources were skipped because their TOC couldn't be read."""
    sources = _watchable_sources(session)
    toc_errors: list[str] = []
    proposals: dict[str, Proposal] = {}
    covered: set[str] = set()

    def add(p: Proposal) -> None:
        proposals.setdefault(normalize_url(p.url), p)
        if p.de_source_id:
            covered.add(p.de_source_id)

    # Pass 1: whole sources whose name says release notes.
    for sid, (src, prod, vendor) in sources.items():
        if not RELEASE_PATTERN.search(src.name):
            continue
        kind = "index_page" if src.source_type == "pdf" else "entry_page"
        if src.source_type == "web":
            toc = await _toc(client, sid, toc_errors)
            if sum(1 for e in _walk(toc) if e.get("url")) > 1:
                kind = "index_page"
        add(Proposal(vendor, str(prod.de_id), sid, None, src.base_url, src.name, kind, "source_name"))

    # Pass 2: TOC branches or pages whose title or URL says release notes, inside other web sources.
    for sid, (src, prod, vendor) in sources.items():
        if sid in covered or src.source_type != "web":
            continue
        for entry in _toc_matches(await _toc(client, sid, toc_errors)):
            url = _first_url(entry)
            if not url:
                continue
            if entry.get("children"):
                add(Proposal(vendor, str(prod.de_id), sid, None, url, entry["title"], "index_page", "toc"))
            else:
                add(Proposal(vendor, str(prod.de_id), sid, entry.get("article_id"), url, entry["title"],
                             "entry_page", "toc"))

    return list(proposals.values()), len(toc_errors)


def _same_proposal(session: Session, p: Proposal, ambiguous: set) -> WatchedSource | None:
    """The row this proposal already is, matched on identity that survives URL changes."""
    q = select(WatchedSource)
    if p.de_article_id:
        return session.scalars(q.where(WatchedSource.de_article_id == uuid.UUID(p.de_article_id))).first()
    if not p.de_source_id or (p.de_source_id, p.reason, p.title) in ambiguous:
        return None
    # Whole sources move on version bumps; index branches change URL when a newer release is added on top.
    q = q.where(WatchedSource.de_source_id == uuid.UUID(p.de_source_id),
                WatchedSource.discovery_reason == p.reason, WatchedSource.de_article_id.is_(None))
    if p.reason == "toc":
        q = q.where(WatchedSource.title == p.title)
    rows = session.scalars(q.limit(2)).all()
    return rows[0] if len(rows) == 1 else None


def _follow_docextractor_move(session: Session, row: WatchedSource) -> None:
    """DocExtractor now reads this page at a new URL (usually a version bump): watch the new page from a fresh
    baseline and settle any "may have moved" item the watch was holding. DocExtractor made the change itself,
    so the owner gets no line."""
    session.execute(delete(Entry).where(Entry.source_id == row.id))
    session.execute(delete(Snapshot).where(Snapshot.source_id == row.id))
    row.suspect_streak = 0
    for ev in session.scalars(select(EntryEvent).where(EntryEvent.source_id == row.id, EntryEvent.kind == "moved",
                                                       EntryEvent.status == "needs_look")):
        ev.status, ev.dedupe_key = "dismissed", None


def _ambiguous(proposals: list[Proposal]) -> set:
    """Two TOC branches titled alike in one source can't be told apart by title; match those by URL only."""
    seen = Counter((p.de_source_id, p.reason, p.title) for p in proposals if not p.de_article_id)
    return {k for k, n in seen.items() if n > 1}


async def check_moves(session: Session, fetcher, proposals: list[Proposal]) -> dict[str, FetchResult]:
    """One read of each address DocExtractor would move a watched (or gone) page to, by URL key. Login pages are
    left out: a signed-out read says nothing about them."""
    ambiguous = _ambiguous(proposals)
    checked: dict[str, FetchResult] = {}
    for p in proposals:
        key = normalize_url(p.url)
        row = _same_proposal(session, p, ambiguous)
        if row and row.url_key != key and row.state in ("active", "gone") and not row.login_walled and key not in checked:
            checked[key] = await fetcher.fetch(p.url)
    return checked


def _dead_address_line(session: Session, row: WatchedSource, p: Proposal, result: FetchResult) -> None:
    """DocExtractor reads this page at an address that is gone, while the watch reads it at a working one: the
    owner gets one line with both."""
    dedupe = f"docextractor:{row.id}:gone:{normalize_url(p.url)}"
    if session.scalar(select(EntryEvent.id).where(EntryEvent.dedupe_key == dedupe)):
        return
    source = session.get(CatalogSource, row.de_source_id) if row.de_source_id else None
    status = f" (HTTP {result.status})" if result.status else ""
    session.add(EntryEvent(
        source_id=row.id, kind="moved", product_de_id=row.product_de_id, url=row.url, dedupe_key=dedupe,
        heading=f"{source.name if source else row.title or row.vendor_name}: the release-notes page "
                f"[{p.url}]({p.url}) is gone{status}; it is now at [{row.url}]({row.url})",
        status="queued", reason="docextractor_gone"))


def upsert_proposals(session: Session, proposals: list[Proposal],
                     checked: dict[str, FetchResult] | None = None) -> dict[str, int]:
    """`checked` (from check_moves) keeps a watched page off a dead address, and brings a gone page back once
    DocExtractor names an address that reads."""
    checked = checked or {}
    counts = {"new": 0, "existing": 0, "moved": 0, "dead": 0, "skipped_rejected": 0, "conflict": 0}
    walled = {str(s.de_id) for s in session.scalars(
        select(CatalogSource).where(CatalogSource.auth_realm_id.is_not(None)))}
    ambiguous = _ambiguous(proposals)
    for p in proposals:
        key = normalize_url(p.url)
        at_key = session.scalars(select(WatchedSource).where(WatchedSource.url_key == key)).first()
        row = _same_proposal(session, p, ambiguous)
        if row and row.url_key != key:
            if at_key:  # another row already owns the new URL; leave both as they are
                counts["conflict"] += 1
                continue
            result = checked.get(key)
            if row.state == "active" and result and result.outcome == "gone":
                _dead_address_line(session, row, p, result)
                counts["dead"] += 1
                continue
            if row.state == "gone":
                if not (result and result.outcome == "ok"):
                    counts["dead"] += 1
                    continue
                row.state = "active"
            row.url, row.url_key = p.url, key
            if row.state == "active":
                _follow_docextractor_move(session, row)
            session.flush()
            counts["moved"] += 1
            continue
        row = row or at_key
        if row:
            counts["skipped_rejected" if row.state == "rejected" else "existing"] += 1
            continue
        session.add(WatchedSource(
            vendor_name=p.vendor_name, product_de_id=p.product_de_id, de_source_id=p.de_source_id,
            de_article_id=p.de_article_id, url=p.url, url_key=key, title=p.title, kind=p.kind_hint,
            state="candidate", origin="heuristic", discovery_reason=p.reason,
            login_walled=p.de_source_id in walled,
        ))
        session.flush()
        counts["new"] += 1
    session.commit()
    return counts
