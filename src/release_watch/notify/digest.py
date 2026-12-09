"""The daily digest (spec 9): a summary card with health, then one card per new and edited entry.

With no webhook set, the digest is kept for the web UI's Notifications page instead of posted.
"""

import json
import re
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select

from release_watch.health import compute_health
from release_watch.models import CatalogProduct, CatalogVendor, Digest, Entry, EntryEvent, WatchedSource
from release_watch.notify.cards import entry_cards, envelope, summary_card, text_card
from release_watch.tiers import tier_of
from release_watch.watch.rules import newer_than_tracked, version_tuple
from release_watch.watch.summary import judge_edit, summarize_entry

STALE_WATCH = timedelta(hours=26)
# Some vendors publish one entry on several pages (Druva: "Endpoints" and "inSync Client", GovCloud copies).
# On 45 days of events the copies overlapped 0.91-1.0 and the closest different entries 0.82.
DUPLICATE_WINDOW = timedelta(days=14)
DUPLICATE_OVERLAP = 0.9


def _named_product(vendor: str, product: str | None, bodies: list[str]) -> str | None:
    """The product name the page text uses most, e.g. "IBM Storage Defender Copy Data Management".

    Only names containing the tracked product count, so "IBM FlashSystem" on a Storage Protect page doesn't.
    """
    found = re.compile(rf"\b{re.escape(vendor)} ((?:(?:[A-Z][\w-]*|for|and|&) )*[A-Z][\w-]*)")
    names = Counter(m.group(1) for body in bodies for m in found.finditer(body[:2000].replace("®", ""))
                    if product is None or product.casefold() in m.group(1).casefold())
    return f"{vendor} {names.most_common(1)[0][0]}" if names else None


def _page_title(s, src: WatchedSource | None, products: dict) -> str | None:
    """The page's own top heading (e.g. "What's new for IBM Storage Protect for Mail"), else the source title.

    A heading that doesn't name the vendor ("What's new") gets the product the page text names in front.
    """
    if src is None:
        return None
    bodies = list(s.scalars(select(Entry.body).where(Entry.source_id == src.id, Entry.removed_at.is_(None))))
    title = next((b.lstrip().split("\n", 1)[0][2:].strip() for b in bodies if b.lstrip().startswith("# ")),
                 src.title)
    if not title or src.vendor_name.casefold() in title.casefold():
        return title
    tracked = products.get(src.product_de_id)
    named = _named_product(src.vendor_name, tracked.name if tracked else None, bodies)
    return f"{named}: {title}" if named else title


def _link(text: str, url: str | None) -> str:
    return f"[{text}]({url})" if url else text


def _behind(product, version: str | None) -> bool:
    """DocExtractor still tracks an older version than this one (or none at all)."""
    return bool(version) and not (product and product.de_version
                                  and not newer_than_tracked(version, product.de_version))


def _version_lines(s, events: list, sources: dict, products: dict) -> list[str]:
    """One line per new version, linking every page that shows it."""
    by_version: dict[str, dict[str, str]] = {}
    for ev in events:
        title = _page_title(s, sources.get(ev.source_id), products) or ev.heading
        by_version.setdefault(ev.version, {}).setdefault(ev.url, title)
    lines = []
    for version in sorted(by_version, key=version_tuple, reverse=True):
        product = products.get(events[0].product_de_id)
        tracked = f" (DocExtractor tracks {product.de_version})" if product and product.de_version else ""
        pages = ", ".join(_link(title, url) for url, title in by_version[version].items())
        lines.append(f"Version **{version}** is available{tracked}" + (f": {pages}" if pages else ""))
    return lines


def _grouped(events: list, sources: dict, products: dict) -> dict[str, list]:
    groups: dict[str, list] = {}
    for ev in events:
        src = sources.get(ev.source_id)
        product = products.get(ev.product_de_id or (src.product_de_id if src else None))
        vendor = src.vendor_name if src else "?"
        groups.setdefault(f"{vendor} · {product.name}" if product else vendor, []).append(ev)
    return dict(sorted(groups.items()))


def _shingles(text: str) -> frozenset:
    """Word triples, so markup and spacing differences between two copies don't count."""
    words = re.findall(r"[a-z0-9]+(?:\.[a-z0-9]+)*", text.casefold())
    return frozenset(tuple(words[i:i + 3]) for i in range(max(1, len(words) - 2)))


def _copy_of(ev, other, sources: dict, shingles) -> bool:
    """The same entry, published on another page of the same vendor."""
    a, b = sources.get(ev.source_id), sources.get(other.source_id)
    if a is None or b is None or a.id == b.id or a.vendor_name.casefold() != b.vendor_name.casefold():
        return False
    if ev.kind != other.kind or ev.heading.strip().casefold() != other.heading.strip().casefold():
        return False
    x, y = shingles(ev), shingles(other)
    return len(x & y) / max(1, len(x | y)) >= DUPLICATE_OVERLAP


def _fold_copies(s, events: list, sources: dict, now: datetime) -> tuple[list[tuple], list]:
    """((event, its copies on other pages) to send, events already sent from another page in the last two weeks).

    `sources` gains the pages of the earlier events it reads.
    """
    recent = list(s.scalars(select(EntryEvent).where(
        EntryEvent.status == "sent", EntryEvent.kind.in_(("new", "edited")),
        EntryEvent.created_at >= now - DUPLICATE_WINDOW)))
    missing = {e.source_id for e in recent} - sources.keys()
    if missing:
        sources.update({w.id: w for w in s.scalars(select(WatchedSource).where(WatchedSource.id.in_(missing)))})
    cache: dict = {}

    def shingles(ev):
        if ev.id not in cache:
            cache[ev.id] = _shingles(ev.body or "")
        return cache[ev.id]

    kept: list[tuple] = []
    copies: list = []
    for ev in events:
        if any(_copy_of(ev, old, sources, shingles) for old in recent):
            copies.append(ev)
            continue
        first = next((k for k in kept if _copy_of(ev, k[0], sources, shingles)), None)
        if first is None:
            kept.append((ev, []))
        else:
            first[1].append(ev)
    return kept, copies


def _tiers(s) -> dict[str, int | None]:
    """Vendor name (casefolded) to DocExtractor tier."""
    return {v.name.casefold(): tier_of(v.tier_id) for v in s.scalars(select(CatalogVendor))}


def _plan(s, *, web_base_url: str, now: datetime) -> tuple[list[tuple[list, list[dict], dict]], list, list]:
    """((events marked sent after these cards, cards, what goes with each post) in posting order, events with
    nothing to tell the owner, copies of entries already sent from another page). Each post names its category,
    vendor and tier, so the owner's flow can route it. An entry on several pages of one vendor is one card.

    The digest says what DocExtractor needs: a version newer than it tracks, or one of its pages that moved.
    The watch following a page to its next-version URL is its own housekeeping, so those lines stay out.
    """
    health = compute_health(s, now)
    queued = list(s.scalars(select(EntryEvent).where(EntryEvent.status == "queued").order_by(EntryEvent.created_at)))
    sources = {w.id: w for w in s.scalars(select(WatchedSource).where(
        WatchedSource.id.in_({e.source_id for e in queued})))}
    products = {p.de_id: p for p in s.scalars(select(CatalogProduct))}

    versions, updates, silent, entry_events = [], [], [], []
    for ev in queued:
        src = sources.get(ev.source_id)
        if ev.reason in ("docextractor_moved", "docextractor_gone"):
            updates.append(ev)
        elif ev.kind in ("version", "moved"):
            product = products.get(ev.product_de_id or (src.product_de_id if src else None))
            (versions if _behind(product, ev.version) else silent).append(ev)
        else:
            entry_events.append(ev)
    entries, copies = _fold_copies(s, entry_events, sources, now)
    counts: dict[str, dict[str, int]] = {}
    for ev, _ in entries:
        src = sources.get(ev.source_id)
        counts.setdefault(src.vendor_name if src else "?", {"new": 0, "edited": 0})[ev.kind] += 1
    version_groups = [(name, _version_lines(s, evs, sources, products))
                      for name, evs in _grouped(versions, sources, products).items()]
    update_groups = [(name, [ev.heading for ev in evs]) for name, evs in _grouped(updates, sources, products).items()]

    plan: list[tuple[list, list[dict], dict]] = []
    health_meta = {"category": "health", "tier": None, "vendor": None}
    tiers = _tiers(s)
    if health.last_watch_ok is None or now - health.last_watch_ok > STALE_WATCH:
        age = "never" if health.last_watch_ok is None else \
            f"{int((now - health.last_watch_ok).total_seconds() // 3600)} h ago"
        plan.append(([], [text_card(f"Release Watch: last successful watch was {age}. Check the watch job.")], health_meta))
    plan.append((versions + updates, [summary_card(health, version_groups, counts, now, updates=update_groups)], health_meta))
    for ev, same in sorted(entries, key=lambda k: (k[0].kind != "new", k[0].created_at)):
        src = sources.get(ev.source_id)
        product = products.get(src.product_de_id) if src and src.product_de_id else None
        vendor = src.vendor_name if src else "?"
        tier = tiers.get(vendor.casefold())
        if tier is None and product is not None:  # a source filed under a parent vendor: its product's vendor
            tier = tier_of(s.scalar(select(CatalogVendor.tier_id).where(CatalogVendor.de_id == product.vendor_de_id)))
        also = [(sources[c.source_id].title or c.url or sources[c.source_id].url, c.url or sources[c.source_id].url)
                for c in same]
        plan.append(([ev, *same], entry_cards(ev, vendor, product.name if product else None, web_base_url, also=also),
                     {"category": ev.kind, "tier": tier, "vendor": vendor}))
    return plan, silent, copies


def preview_digest(session_factory, *, web_base_url: str, now: datetime) -> list[dict]:
    """The cards the next digest would carry, if it ran now. Marks nothing sent."""
    with session_factory() as s:
        plan, _, _ = _plan(s, web_base_url=web_base_url, now=now)
        return [card for _, cards, _ in plan for card in cards]


async def _fill_summaries(session_factory, llm) -> None:
    """Entries the watch held before summarising them (sent later from Needs a look) get their summary now, so
    their card reads like the rest. An edit's summary says what changed. No answer leaves the card as it was."""
    with session_factory() as s:
        for ev in s.scalars(select(EntryEvent).where(EntryEvent.status == "queued", EntryEvent.summary.is_(None),
                                                     EntryEvent.kind.in_(("new", "edited")))):
            src = s.get(WatchedSource, ev.source_id)
            vendor = src.vendor_name if src else ""
            if ev.kind == "new":
                ev.summary = (await summarize_entry(llm, vendor, ev.heading, ev.body or ""))[0]
            elif ev.diff:
                meaningful, reason = await judge_edit(llm, vendor, ev.heading, ev.diff)
                ev.summary = reason or None if meaningful is True else None
        s.commit()


async def run_digest(session_factory, teams, *, web_base_url: str, now: datetime, dry_run: bool = False,
                     out=print, llm=None) -> dict:
    if llm is not None and not dry_run:
        await _fill_summaries(session_factory, llm)
    with session_factory() as s:
        plan, silent, copies = _plan(s, web_base_url=web_base_url, now=now)

    if dry_run:
        for _, cards, meta in plan:
            for card in cards:
                out(json.dumps(envelope(card, meta["category"], tier=meta["tier"], vendor=meta["vendor"]),
                               ensure_ascii=False))
        return {"cards": sum(len(c) for _, c, _ in plan), "events_sent": 0}

    channel = "teams" if teams is not None else "web"
    delivered: list[dict] = []
    sent_events = 0
    for events, cards, meta in plan:
        for card in cards:
            if teams is not None:
                await teams.post(card, meta["category"], tier=meta["tier"], vendor=meta["vendor"])
            delivered.append(card)
        with session_factory() as s:
            for ev in events:
                row = s.get(EntryEvent, ev.id)
                row.status, row.sent_at, row.cards_sent = "sent", now, len(cards)
                sent_events += 1
            s.commit()
    with session_factory() as s:
        for ev in silent:
            s.get(EntryEvent, ev.id).status = "dismissed"
        for ev in copies:
            row = s.get(EntryEvent, ev.id)
            row.status, row.reason, row.decided_at = "dismissed", "duplicate", now
        s.add(Digest(created_at=now, channel=channel, cards=delivered))
        s.commit()
    return {"cards": len(delivered), "events_sent": sent_events, "channel": channel}
