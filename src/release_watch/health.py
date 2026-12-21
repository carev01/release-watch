"""The health block of the daily digest (spec 9): a failure never looks like "nothing changed"."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select

from release_watch.models import CatalogVendor, EntryEvent, FetchAttempt, JobRun, WatchedSource
from release_watch.tiers import tier_of
from release_watch.watch.blocked import is_blocked, last_attempts, next_try

PUBLIC_ONLY = ["Rubrik", "Cohesity"]
BROKEN_STREAK = 3
NEEDS_LOOK_STALE = timedelta(days=3)
STALE_JOB = timedelta(hours=6)
LOGIN_VISIT_STALE = timedelta(days=8)  # the weekly login visit runs every Monday


@dataclass
class Health:
    checked: int = 0
    total: int = 0
    failed: list[str] = field(default_factory=list)
    suspect: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)  # refused by the vendor's firewall: tried weekly
    gone_new: list[str] = field(default_factory=list)
    weekly_login: str = ""
    public_only: list[str] = field(default_factory=lambda: list(PUBLIC_ONLY))
    needs_look: int = 0
    needs_look_stale: int = 0
    sync_error: str | None = None
    last_watch_ok: datetime | None = None
    stale_jobs: list[str] = field(default_factory=list)
    unknown_tiers: list[str] = field(default_factory=list)  # "Vendor (tier <id>)": cards go out with no tier


def _label(src: WatchedSource, detail: str | None = None) -> str:
    text = f"{src.vendor_name}: {src.title or src.url}"
    return f"{text} ({detail})" if detail else text


def _day(at: datetime) -> str:
    return f"{at:%a %d %b}"


def _mark_stale_jobs(s, now) -> list[str]:
    stale = list(s.scalars(select(JobRun).where(JobRun.status == "running", JobRun.started_at < now - STALE_JOB)))
    for run in stale:
        run.status, run.error, run.finished_at = "failed", "stale: never finished", now
    s.commit()
    return [run.job for run in stale]


def _weekly_login(s, now: datetime) -> str:
    """The last weekly login visit, per vendor; a failed or missing visit says so."""
    run = s.scalar(select(JobRun).where(JobRun.job == "watch-login").order_by(JobRun.started_at.desc()).limit(1))
    if run is None:
        return "Weekly login: no visit yet"
    day = f"{run.started_at:%a %d %b}"
    if now - run.started_at > LOGIN_VISIT_STALE:
        return f"Weekly login: no visit since {day}"
    if run.status == "running":
        return f"Weekly login: visit in progress (started {run.started_at:%a %d %b %H:%M} UTC)"
    if run.status == "failed":
        return f"Weekly login: the visit on {day} failed"
    # Each vendor's latest result: a one-vendor rerun (watch-login --vendor) keeps the others' from the full visit.
    latest: dict[str, tuple[datetime, dict]] = {}
    recent = s.scalars(select(JobRun).where(JobRun.job == "watch-login", JobRun.status == "ok",
                                            JobRun.started_at >= now - LOGIN_VISIT_STALE)
                       .order_by(JobRun.started_at.desc()))
    for r in recent:
        for name, v in ((r.counts or {}).get("vendors") or {}).items():
            latest.setdefault(name, (r.started_at, v))
    parts = []
    for name, (started, v) in sorted(latest.items()):
        day = f"{started:%a %d %b}"
        if v.get("login") == "ok" and not v.get("reason"):
            parts.append(f"{name} {v.get('read', 0)} of {v.get('sources', 0)} read {day}")
        elif v.get("login") == "ok":
            parts.append(f"{name} visit stopped {day} ({v['reason']})")
        else:
            parts.append(f"{name} login failed {day} ({v.get('reason', 'unknown')})")
    return "Weekly login: " + (", ".join(parts) if parts else f"no login sources on {day}")


def compute_health(s, now: datetime) -> Health:
    h = Health(stale_jobs=_mark_stale_jobs(s, now))
    active = select(WatchedSource).where(WatchedSource.state == "active")
    watched = list(s.scalars(active.where(WatchedSource.login_walled.is_(False))
                             .order_by(WatchedSource.vendor_name, WatchedSource.title)))
    by_id = {w.id: w for w in watched}
    last_watch = s.scalar(select(JobRun).where(JobRun.job == "watch").order_by(JobRun.started_at.desc()).limit(1))
    # Sources added or accepted during or after the run are checked from the next run on.
    h.total = sum(1 for w in watched
                  if last_watch is None or max(w.created_at, w.decided_at or w.created_at) <= last_watch.started_at)
    last = last_attempts(s, watched)
    blocked = {w.id for w in watched if is_blocked(w, last.get(w.id))}
    h.broken = [_label(w) for w in watched if w.suspect_streak >= BROKEN_STREAK and w.id not in blocked]
    h.blocked = [_label(w, f"refused since {_day(w.last_ok_at) if w.last_ok_at else 'the first read'}; "
                           f"tried weekly, next {_day(next_try(last[w.id]))}")
                 for w in watched if w.id in blocked]
    h.weekly_login = _weekly_login(s, now)

    if last_watch is not None:
        window_end = last_watch.finished_at or now
        attempts = s.scalars(select(FetchAttempt).where(FetchAttempt.fetched_at >= last_watch.started_at,
                                                        FetchAttempt.fetched_at <= window_end))
        latest: dict = {}
        for a in attempts:  # a source may have a first read and a confirmation read; the later one counts
            if a.source_id in by_id and (a.source_id not in latest or a.fetched_at >= latest[a.source_id].fetched_at):
                latest[a.source_id] = a
        h.checked = sum(1 for a in latest.values() if a.outcome != "error")
        ordered = sorted(latest.values(), key=lambda a: _label(by_id[a.source_id]))
        h.failed = [_label(by_id[a.source_id], a.detail) for a in ordered if a.outcome == "error"]
        h.suspect = [_label(by_id[a.source_id], a.detail) for a in ordered
                     if a.outcome == "suspect" and a.source_id not in blocked]
    h.last_watch_ok = s.scalar(select(func.max(JobRun.finished_at)).where(JobRun.job == "watch", JobRun.status == "ok"))

    last_digest = s.scalar(select(func.max(JobRun.started_at)).where(JobRun.job == "digest", JobRun.status == "ok"))
    gone_q = (select(WatchedSource).join(FetchAttempt, FetchAttempt.source_id == WatchedSource.id)
              .where(WatchedSource.state == "gone", FetchAttempt.outcome == "gone"))
    if last_digest:
        gone_q = gone_q.where(FetchAttempt.fetched_at > last_digest)
    h.gone_new = sorted({_label(w) for w in s.scalars(gone_q)})

    h.needs_look = s.scalar(select(func.count()).select_from(EntryEvent).where(EntryEvent.status == "needs_look"))
    h.needs_look_stale = s.scalar(select(func.count()).select_from(EntryEvent).where(
        EntryEvent.status == "needs_look", EntryEvent.created_at < now - NEEDS_LOOK_STALE))
    last_sync = s.scalar(select(JobRun).where(JobRun.job == "sync").order_by(JobRun.started_at.desc()).limit(1))
    if last_sync is not None and last_sync.status == "failed":
        h.sync_error = last_sync.error
    h.unknown_tiers = [f"{v.name} (tier {v.tier_id})" for v in s.scalars(
        select(CatalogVendor).where(CatalogVendor.active, CatalogVendor.tier_id.is_not(None)).order_by(CatalogVendor.name))
        if tier_of(v.tier_id) is None]
    return h
