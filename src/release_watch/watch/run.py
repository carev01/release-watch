"""The daily watch (spec 7.2): read, compare, confirm, gate, store, summarise."""

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from release_watch.models import CatalogProduct, CatalogSource, Entry, EntryEvent, FetchAttempt, Snapshot, WatchedSource
from release_watch.urls import host_of, normalize_url
from release_watch.watch.blocked import is_blocked, last_attempts, retry_due
from release_watch.watch.compare import Changes, Known, compare, gate, page_suspect, readable_diff, reformatted
from release_watch.watch.extract import body_hash, extract_markdown
from release_watch.watch.readers import ReadResult, read_source
from release_watch.watch.retire import retire_older_versions
from release_watch.watch.rules import newer_than_tracked, rewrite, same_version_line, version_tuple
from release_watch.watch.split import DATE_RE, heading_version, own_release
from release_watch.watch.split import Entry as SplitEntry
from release_watch.watch.successor import on_successor_baseline, propose_successors
from release_watch.watch.summary import judge_api, judge_edit, summarize_entry

MAX_PARALLEL = 8
OK_OUTCOMES = ("baseline", "same", "changed")
EDIT_HOLD = timedelta(hours=20)  # an edit must still be there on the next daily run


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class _State:
    known: list[Known]
    prev_size: int | None
    prev_entries: int


@dataclass
class _Pending:
    source: WatchedSource
    state: _State
    result: ReadResult
    changes: Changes
    events: list = field(default_factory=list)
    followed: bool = False  # its newest release page was just stored


def _load_state(s, source_id) -> _State:
    rows = s.execute(select(Entry.key, Entry.body_hash, Entry.body, Entry.removed_at, Entry.pending_hash,
                            Entry.pending_since).where(Entry.source_id == source_id)).all()
    # With no stored entries the next good read is a fresh baseline (a reshape, or entries cleared by hand when a
    # vendor rebuilt its page), so its size is not held against the page's old size.
    prev_size = s.scalar(select(FetchAttempt.bytes).where(FetchAttempt.source_id == source_id,
                                                          FetchAttempt.outcome.in_(OK_OUTCOMES))
                         .order_by(FetchAttempt.fetched_at.desc()).limit(1)) if rows else None
    # A list reached through another ("then") is the newest version's own: a new version's starts short.
    if "then" in (s.scalar(select(WatchedSource.follow).where(WatchedSource.id == source_id)) or {}):
        prev_size = None
    return _State([Known(r.key, r.body_hash, r.body, r.pending_hash, r.pending_since) for r in rows], prev_size,
                  sum(1 for r in rows if r.removed_at is None))


def _attempt(s, source, outcome, result: ReadResult, detail=None):
    s.add(FetchAttempt(source_id=source.id, outcome=outcome, http_status=result.http_status, bytes=result.size,
                       entries=len(result.entries), detail=detail or result.reason or None))


def _mode(source) -> str:
    follow = source.follow or {}
    if follow.get("pick", {}).get("type") == "versions":
        return "versions"
    if source.kind == "index_page":
        return follow.get("mode", "version")
    return "entries"


def _confirmed(first: Changes, second: Changes) -> Changes:
    """The confirmation read's changes, keeping only new and edited entries identical in both reads."""
    def sig(entry):
        return entry.key, body_hash(entry.body)
    first_new = {sig(e) for e in first.new}
    first_edit = {sig(e) for e, _ in first.edited}
    return Changes(new=[e for e in second.new if sig(e) in first_new],
                   edited=[(e, k) for e, k in second.edited if sig(e) in first_edit],
                   unchanged=second.unchanged, removed=second.removed, rekeyed=second.rekeyed,
                   matched=second.matched)


async def run_watch(session_factory, fetcher, llm, *, confirm_delay: float, now: Callable[[], datetime] = utcnow,
                    sleep=asyncio.sleep, only: str | None = None, dry_run: bool = False, out=print,
                    login_hosts: tuple[str, ...] | None = None, same_visit_edits: bool = False) -> dict:
    """The daily watch, or with login_hosts a weekly login visit: only the login-walled sources on those hosts
    (read through a signed-in fetcher). same_visit_edits sends an edit seen on both reads of this run at once."""
    login_run = login_hosts is not None
    with session_factory() as s:
        query = select(WatchedSource).where(WatchedSource.state == "active",
                                            WatchedSource.login_walled.is_(login_run))
        sources = [src for src in s.scalars(query)
                   if (not login_run or host_of(src.url) in login_hosts)
                   and (not only or only.lower() in src.url.lower() or only.lower() in src.vendor_name.lower())]
        blocked = 0
        if not login_run and not only:  # a page the vendor keeps refusing is tried once a week
            last = last_attempts(s, sources)
            at = now()
            waiting = {src.id for src in sources
                       if is_blocked(src, last.get(src.id)) and not retry_due(last[src.id], at)}
            sources, blocked = [src for src in sources if src.id not in waiting], len(waiting)
        states = {src.id: _load_state(s, src.id) for src in sources}

    gate_sem = asyncio.Semaphore(MAX_PARALLEL)

    async def read(src):
        async with gate_sem:
            try:
                return await read_source(src, fetcher)
            except Exception as exc:  # one broken page must not stop the run; it shows as an error
                return ReadResult("error", f"crash: {type(exc).__name__}")

    started = now()
    results = await asyncio.gather(*(read(src) for src in sources))
    counts = dict.fromkeys(("sources", "baseline", "same", "changed", "suspect", "error", "gone",
                            "events_queued", "events_needs_look"), 0)
    counts["sources"], counts["blocked"] = len(sources), blocked

    if dry_run:
        counts = {"sources": len(sources), "ok": 0, "suspect": 0, "error": 0, "gone": 0}
        for src, r in zip(sources, results):
            keys = ", ".join(e.key for e in r.entries[:3])
            out(f"{r.outcome:7} {r.reason or '-':16} {len(r.entries):4}  {src.vendor_name} | {src.title or src.url}"
                f" | {src.url} | {keys}")
            counts[r.outcome] += 1
        return counts

    pending: list[_Pending] = []
    for src, result in zip(sources, results):
        try:
            p = _settle_first(session_factory, src, states[src.id], result, now(), counts, login_run)
        except Exception as exc:  # one source's storage failure must not stop the others
            _record_crash(session_factory, src, exc, counts)
            continue
        if p:
            pending.append(p)

    if pending:
        wait = confirm_delay - (now() - started).total_seconds()
        if wait > 0:
            await sleep(wait)
        again = await asyncio.gather(*(read(p.source) for p in pending))
        for p, second in zip(pending, again):
            try:
                await _settle_confirmed(session_factory, fetcher, llm, p, second, now(), counts,
                                        same_visit_edits=same_visit_edits)
            except Exception as exc:
                _record_crash(session_factory, p.source, exc, counts)
    followed = {p.source.id for p in pending if p.followed}
    for src, result in zip(sources, results):
        if _mode(src) == "entry" and result.outcome == "ok" and src.id not in followed:
            try:
                await _follow_latest(session_factory, fetcher, llm, src, result.entries, now(), counts,
                                     same_visit_edits=same_visit_edits)
            except Exception as exc:
                _record_crash(session_factory, src, exc, counts)
    if login_run:  # successors and retirement are the daily watch's business
        return counts
    counts["successors"] = await propose_successors(session_factory, fetcher, now())
    with session_factory() as s:
        counts["retired"] = retire_older_versions(s, now())
        s.commit()
    return counts


def _record_crash(sf, src, exc: Exception, counts) -> None:
    with sf() as s:
        s.add(FetchAttempt(source_id=src.id, outcome="error", detail=f"crash: {type(exc).__name__}"))
        s.commit()
    counts["error"] += 1


def _settle_first(sf, src, state: _State, result: ReadResult, at: datetime, counts,
                  login_run: bool = False) -> _Pending | None:
    """Handle everything except confirmed changes; return the source when it needs a confirmation read."""
    if login_run and result.outcome == "gone":  # a signed-out session can answer 404: not read, never gone
        result = ReadResult("error", f"not read ({result.reason or 'gone'})", size=result.size,
                            final_url=result.final_url, http_status=result.http_status)
    with sf() as s:
        row = s.get(WatchedSource, src.id)
        if result.outcome in ("ok", "gone"):
            _docextractor_moved(s, row, result)
        if result.outcome == "gone":
            row.state = "gone"
            _attempt(s, row, "gone", result)
            counts["gone"] += 1
        elif result.outcome == "error":
            _attempt(s, row, "error", result)
            counts["error"] += 1
        elif (reason := page_suspect(state.prev_size, state.prev_entries, result)) or not result.entries:
            row.suspect_streak += 1
            _attempt(s, row, "suspect", result, reason or "no_entries")
            if login_run and result.markdown:  # a weekly login page: keep its text to tune splitting offline
                s.add(Snapshot(source_id=row.id, markdown=result.markdown, hash=body_hash(result.markdown)))
            counts["suspect"] += 1
        elif not state.known:
            for e in result.entries:
                s.add(Entry(source_id=row.id, key=e.key, heading=e.heading, body=e.body, body_hash=body_hash(e.body),
                            url=e.url, published_at=e.published_at, first_seen=at, last_seen=at))
            s.add(Snapshot(source_id=row.id, markdown=result.markdown, hash=body_hash(result.markdown)))
            row.suspect_streak, row.last_ok_at = 0, at
            _attempt(s, row, "baseline", result)
            on_successor_baseline(s, row)
            _baseline_versions(s, row, result.entries)
            counts["baseline"] += 1
        else:
            changes = compare(state.known, result.entries)
            if changes.new or changes.edited:
                s.commit()
                return _Pending(src, state, result, changes)
            _write_entries(s, row, changes, at)
            _attempt(s, row, "same", result)
            counts["same"] += 1
        s.commit()
    return None


def _write_entries(s, row, changes: Changes, at: datetime, *, new: list | None = None,
                   fire: list | None = None, pend: dict | None = None) -> None:
    """Rewrite the source's stored entries from today's read. Unconfirmed new entries are left out and
    unconfirmed or held edits keep their stored body, so tomorrow's read detects them again."""
    old = {e.key: e for e in s.scalars(select(Entry).where(Entry.source_id == row.id))}
    rows: dict[str, dict] = {}

    def keep(key, src: Entry, **changes_):
        rows[key] = dict(key=key, heading=src.heading, body=src.body, body_hash=src.body_hash, url=src.url,
                         published_at=src.published_at, first_seen=src.first_seen, last_seen=at, removed_at=None,
                         pending_hash=src.pending_hash, pending_since=src.pending_since) | changes_

    for entry, known in changes.matched:
        keep(entry.key, old[known.key], heading=entry.heading, body=entry.body, url=entry.url or old[known.key].url)
    for entry in new or []:
        rows[entry.key] = dict(key=entry.key, heading=entry.heading, body=entry.body, body_hash=body_hash(entry.body),
                               url=entry.url, published_at=entry.published_at, first_seen=at, last_seen=at,
                               removed_at=None, pending_hash=None, pending_since=None)
    fired = {e.key for e in fire or []}
    for entry, known in changes.edited:
        if entry.key in fired:
            keep(entry.key, old[known.key], heading=entry.heading, body=entry.body, body_hash=body_hash(entry.body),
                 pending_hash=None, pending_since=None)
        elif pend and entry.key in pend:
            keep(entry.key, old[known.key], pending_hash=pend[entry.key][0], pending_since=pend[entry.key][1])
        else:
            keep(entry.key, old[known.key])
    used = {kn.key for _, kn in changes.matched} | {kn.key for _, kn in changes.edited}
    for key, e in old.items():  # stored entries not on today's page stay, marked removed
        if key not in rows and key not in used:
            keep(key, e, last_seen=e.last_seen, removed_at=e.removed_at or at)
    for e in old.values():
        s.delete(e)
    s.flush()
    for values in rows.values():
        s.add(Entry(source_id=row.id, **values))
    row.suspect_streak, row.last_ok_at = 0, at


async def _settle_confirmed(sf, fetcher, llm, p: _Pending, second: ReadResult, at, counts, *,
                            same_visit_edits: bool = False) -> None:
    src = p.source
    if second.outcome != "ok" or page_suspect(p.state.prev_size, p.state.prev_entries, second):
        with sf() as s:
            _attempt(s, src, "error", second, f"confirmation failed: {second.reason or second.outcome}")
            s.commit()
        counts["error"] += 1
        return
    changes = _confirmed(p.changes, compare(p.state.known, second.entries))
    if not (changes.new or changes.edited):
        with sf() as s:
            row = s.get(WatchedSource, src.id)
            row.suspect_streak += 1
            _attempt(s, row, "suspect", second, "unconfirmed")
            s.commit()
        counts["suspect"] += 1
        return

    # Edits wait for a second daily sighting of the same new body (spec 7.3: no false edits). A weekly login
    # visit confirms within the visit instead: both of its reads already showed the edit.
    fire, pend = ([e for e, _ in changes.edited] if same_visit_edits else []), {}
    for entry, known in [] if same_visit_edits else changes.edited:
        h = body_hash(entry.body)
        if known.pending_hash == h and known.pending_since and at - known.pending_since >= EDIT_HOLD:
            fire.append(entry)
        else:
            pend[entry.key] = (h, known.pending_since if known.pending_hash == h else at)
    to_send = Changes(new=changes.new, edited=[(e, k) for e, k in changes.edited if e in fire],
                      unchanged=changes.unchanged, removed=changes.removed)

    mode = _mode(src)
    events = await _build_events(sf, fetcher, src, mode, to_send)
    # One rewording across many entries at once is the site's reformat: logged, unsent.
    reworded = {(e.heading, e.body) for (e, k), r in zip(to_send.edited,
                                                         reformatted([(k.body, e.body) for e, k in to_send.edited])) if r}
    for ev in events:
        if ev.kind == "edited" and ev.status in ("queued", "needs_look") and (ev.heading, ev.body) in reworded:
            ev.status, ev.reason = "dismissed", "site_reformat"
    api = re.compile(src.api_entries) if src.api_entries else None
    for ev in events:
        if ev.kind in ("new", "edited") and api and api.search(ev.heading or ""):
            if ev.status == "queued":
                await _judge_api(llm, src, ev)
            continue
        if ev.kind == "edited" and ev.status == "queued":
            await _judge(llm, src, ev)
        if ev.kind == "new" and ev.status != "dismissed":
            ev.summary, substantive = await summarize_entry(llm, src.vendor_name, ev.heading, ev.body or "")
            if not substantive and ev.status == "queued":
                ev.status, ev.reason = "dismissed", "no_content"

    with sf() as s:
        row = s.get(WatchedSource, src.id)
        _write_entries(s, row, changes, at, new=changes.new, fire=fire, pend=pend)
        s.add(Snapshot(source_id=row.id, markdown=second.markdown, hash=body_hash(second.markdown)))
        for ev in events:
            if ev.dedupe_key and s.scalar(select(func.count()).select_from(EntryEvent)
                                          .where(EntryEvent.dedupe_key == ev.dedupe_key)):
                continue
            s.add(ev)
            if ev.status != "dismissed":
                counts["events_queued" if ev.status == "queued" else "events_needs_look"] += 1
        if mode == "entry" and changes.new:  # the newest release page is the one followed from now on
            newest = _newest(to_send.new)
            sent = next((ev for ev in events if ev.kind == "new" and ev.url == newest.url and ev.body), None)
            row.latest_page = _page_state(newest, sent.body) if sent else None
            p.followed = True
        sending = bool(changes.new or fire)
        _attempt(s, row, "changed" if sending else "same", second, None if sending else "edit held for a day")
        s.commit()
    counts["changed" if sending else "same"] += 1


def _line(heading: str) -> str:
    """A release title without its version and date: "Lina 7.4.2" and "Lina 7.4.1" share a line, a list's
    "UniView 2.112-2" and "Endpoint Backup v1.15.19" don't."""
    text = DATE_RE.sub("", heading)
    if version := heading_version(text):
        text = text.replace(version, "")
    return " ".join(text.split()).casefold()


def _superseded(entries: list) -> list:
    """Entries with a newer release of their own line among these."""
    def version(e):
        return version_tuple(_version_of(e.heading) or "")
    return [e for e in entries if version(e) and any(
        o is not e and _line(o.heading) == _line(e.heading) and version(o) > version(e) for o in entries)]


def _newest(entries: list):
    """The newest release page among these, in list order: the first one no other release of its line beats."""
    older = _superseded(entries)
    return next((e for e in entries if e not in older), None)


async def _release_text(fetcher, src, entry) -> str:
    """A release page's own notes (its sub-pages joined), without older releases it repeats; "" if unread.
    `fetch_rewrite` turns the page's public address into the one its text is read from (a script-built page's API)."""
    follow, bodies = src.follow or {}, []
    for page_url in (entry.url, *entry.parts):
        child = await fetcher.fetch(rewrite(page_url, follow.get("fetch_rewrite", [])))
        text = extract_markdown(child.text, page_url, follow.get("child_selector")) \
            if child.outcome == "ok" else ""
        if not text:
            return ""
        bodies.append(text)
    return own_release("\n\n".join(bodies), entry.heading)


def _page_state(entry, text: str) -> dict:
    return {"url": entry.url, "parts": list(entry.parts), "heading": entry.heading, "text": text,
            "hash": body_hash(text), "pending_hash": None, "pending_since": None}


async def _follow_latest(sf, fetcher, llm, src, entries: list, at: datetime, counts, *,
                         same_visit_edits: bool = False) -> None:
    """Reread a release list's newest page: what the vendor adds to it later (a "To be completed" section
    filled in) is sent as an edit, held for a second daily sighting like any edit. Older pages are left alone."""
    with sf() as s:
        page = s.get(WatchedSource, src.id).latest_page
    if page is None:  # a list watched before pages were followed: the page that appeared last is the baseline
        with sf() as s:
            last = s.scalar(select(func.max(Entry.first_seen)).where(Entry.source_id == src.id))
            keys = set(s.scalars(select(Entry.key).where(Entry.source_id == src.id, Entry.first_seen == last)))
        newest = _newest([e for e in entries if e.key in keys] or entries)
        text = await _release_text(fetcher, src, newest) if newest else ""
        if text:
            with sf() as s:
                s.get(WatchedSource, src.id).latest_page = _page_state(newest, text)
                s.commit()
        return
    entry = SplitEntry(key=page["url"], heading=page["heading"], body="", url=page["url"], parts=tuple(page["parts"]))
    text = await _release_text(fetcher, src, entry)
    if not text:
        return
    h = body_hash(text)
    since = datetime.fromisoformat(page["pending_since"]) if page.get("pending_since") else None
    event = None
    if h == page["hash"]:
        page = page | {"pending_hash": None, "pending_since": None}
    elif same_visit_edits or (page.get("pending_hash") == h and since and at - since >= EDIT_HOLD):
        diff = readable_diff(page["text"], text)
        event = EntryEvent(id=uuid.uuid4(), source_id=src.id, kind="edited", heading=page["heading"], body=text,
                           diff=diff, url=page["url"], status="queued")
        await _judge(llm, src, event)
        page = _page_state(entry, text)
    elif page.get("pending_hash") != h:
        page = page | {"pending_hash": h, "pending_since": at.isoformat()}
    with sf() as s:
        s.get(WatchedSource, src.id).latest_page = page
        if event:
            s.add(event)
            if event.status != "dismissed":
                counts["events_queued" if event.status == "queued" else "events_needs_look"] += 1
        s.commit()


async def _judge(llm, src, ev: EntryEvent) -> None:
    """A language model reads the edit's diff: noise is logged, unsent; no clear answer waits for a look. Its
    account of what changed is the card's summary, so the card says what's different, not what the entry says."""
    meaningful, reason = await judge_edit(llm, src.vendor_name, ev.heading, ev.diff or "")
    if meaningful is True:
        ev.summary = reason or None
    elif meaningful is False:
        ev.status, ev.reason, ev.summary = "dismissed", "judged_noise", f"Judged noise: {reason}" if reason else None
    elif meaningful is None:
        ev.status, ev.reason = "needs_look", "judge_failed"


async def _judge_api(llm, src, ev: EntryEvent) -> None:
    """An API changelog entry is sent only when it shows the product gained a capability, summarised as that
    capability; the API's own changes are logged, unsent. No clear answer waits for a look."""
    capability, summary = await judge_api(llm, src.vendor_name, ev.heading, ev.diff or ev.body or "")
    if capability is True:
        ev.summary = summary or None
    elif capability is False:
        ev.status, ev.reason = "dismissed", "api_no_capability"
        ev.summary = f"No new capability: {summary}" if summary else None
    else:
        ev.status, ev.reason = "needs_look", "judge_failed"


def _version_of(*texts: str) -> str | None:
    for text in texts:
        if text and (version := heading_version(text)):
            return version.lstrip("vV")
    return None


async def _build_events(sf, fetcher, src, mode: str, changes: Changes) -> list[EntryEvent]:
    decided = gate(changes)
    new = [(entry, status, reason) for kind, entry, _, status, reason in decided if kind == "new"]
    if mode == "entries":
        return [EntryEvent(id=uuid.uuid4(), source_id=src.id, kind=kind, heading=entry.heading,
                           body=entry.body, diff=readable_diff(known.body, entry.body) if known else None,
                           url=entry.url or src.url, status=status, reason=reason)
                for kind, entry, known, status, reason in decided] + _titled_version(sf, src, new, mode)

    if mode == "entry":  # one page per rolling release: the child is the entry, sent verbatim
        # Several pages of one release line at once (a vendor splitting one page per service pack): only the
        # newest of the line is news; the others are logged, unsent.
        older = _superseded([entry for entry, _, _ in new])
        events = []
        for entry, status, reason in new:
            if entry in older:
                events.append(EntryEvent(id=uuid.uuid4(), source_id=src.id, kind="new", heading=entry.heading,
                                         url=entry.url, status="dismissed", reason="older_release"))
                continue
            body = await _release_text(fetcher, src, entry)
            if not body:
                status, reason = "needs_look", "child_fetch_failed"
            events.append(EntryEvent(id=uuid.uuid4(), source_id=src.id, kind="new", heading=entry.heading,
                                     body=body or None, url=entry.url, status=status, reason=reason))
        return events + _titled_version(sf, src, new, mode)

    # Version lines: index pages of per-release documents, and version pages. Only the highest new version is
    # reported, and only if it is newer than every version the source already listed (an archived link added
    # to an index is not a release).
    with sf() as s:
        product = s.get(CatalogProduct, src.product_de_id) if src.product_de_id else None
        known = _load_state(s, src.id).known
    known_versions = [v for v in ((k.key if mode == "versions" else _version_of(k.body)) for k in known) if v]
    floor = max((version_tuple(v) for v in known_versions), default=())
    events, found = [], []
    for entry, status, reason in new:
        version = entry.key if mode == "versions" else _version_of(entry.heading, entry.url or "")
        if version is None:
            events.append(EntryEvent(id=uuid.uuid4(), source_id=src.id, kind="version", heading=entry.heading,
                                     url=entry.url, status="needs_look", reason="no_version"))
        elif version_tuple(version) > floor:
            found.append((version, entry, status, reason))
    if found:
        version, entry, status, reason = max(found, key=lambda f: version_tuple(f[0]))
        if not (product and product.de_version and not newer_than_tracked(version, product.de_version)):
            events.append(_version_event(src, product, version, entry.url or src.url, status, reason))
    return events


def _titled_version(sf, src, new: list, mode: str) -> list[EntryEvent]:
    """A new release note titled with a version newer than DocExtractor tracks ("v1.19.0" while it reads the
    1.18 docs) also gets a version line. Numbers from another scheme (a component's build) are ignored."""
    with sf() as s:
        product = s.get(CatalogProduct, src.product_de_id) if src.product_de_id else None
    tracked = product.de_version if product else None
    if not tracked:
        return []
    found = [(version, entry, status, reason) for entry, status, reason in new
             if (version := _version_of(entry.heading, entry.url if mode == "entry" else ""))
             and same_version_line(version, tracked) and newer_than_tracked(version, tracked)]
    if not found:
        return []
    version, entry, status, reason = max(found, key=lambda f: version_tuple(f[0]))
    return [_version_event(src, product, version, entry.url or src.url, status, reason)]


def _docextractor_moved(s, row, result: ReadResult) -> None:
    """A page DocExtractor extracts (one of its articles) now redirects elsewhere or is gone, or a source's own
    base URL is gone: DocExtractor needs the new URL. One line per new address; pages only the watch reads are
    its own business."""
    source = s.get(CatalogSource, row.de_source_id) if row.de_source_id else None
    if row.de_article_id is None and not (result.outcome == "gone" and source
                                          and normalize_url(source.base_url) == row.url_key):
        return
    moved = result.outcome == "ok" and result.final_url and normalize_url(result.final_url) != normalize_url(row.url)
    if result.outcome != "gone" and not moved:
        return
    target = normalize_url(result.final_url) if moved else "gone"
    dedupe = f"docextractor:{row.id}:{target}"
    if s.scalar(select(func.count()).select_from(EntryEvent).where(EntryEvent.dedupe_key == dedupe)):
        return
    page = f"{source.name if source else row.title or row.vendor_name}: the release-notes page [{row.url}]({row.url})"
    status = f" (HTTP {result.http_status})" if result.http_status else ""
    heading = f"{page} now redirects to [{result.final_url}]({result.final_url})" if moved else f"{page} is gone{status}"
    # Redirects inside a signed-in session are often harmless (return URLs, slug redirects): a person checks those.
    queue = "needs_look" if row.login_walled else "queued"
    s.add(EntryEvent(id=uuid.uuid4(), source_id=row.id, kind="moved", product_de_id=row.product_de_id,
                     heading=heading, url=result.final_url if moved else row.url, dedupe_key=dedupe, status=queue,
                     reason="docextractor_moved" if moved else "docextractor_gone"))


def _version_event(src, product, version: str, url: str, status: str = "queued", reason: str | None = None):
    name = product.name if product else (src.title or src.url)
    scope = src.product_de_id or src.id
    return EntryEvent(
        id=uuid.uuid4(), source_id=src.id, kind="version", version=version, product_de_id=src.product_de_id,
        heading=f"{src.vendor_name} released a new version of {name}: {version}", url=url,
        dedupe_key=f"version:{src.vendor_name}:{scope}:{version}", status=status, reason=reason)


def _baseline_versions(s, row, entries) -> None:
    """A version list read for the first time may already show a release DocExtractor doesn't have yet."""
    product = s.get(CatalogProduct, row.product_de_id) if row.product_de_id else None
    versions = [e.key for e in entries if version_tuple(e.key)]
    if _mode(row) != "versions" or not (product and product.de_version and versions):
        return
    top = max(versions, key=version_tuple)
    if newer_than_tracked(top, product.de_version):
        ev = _version_event(row, product, top, row.url)
        if not s.scalar(select(func.count()).select_from(EntryEvent).where(EntryEvent.dedupe_key == ev.dedupe_key)):
            s.add(ev)
