"""Pages a vendor's firewall refuses (HTTP 401/403) run after run: tried once a week instead of daily, so the
watch stops knocking on a door that stays shut. One good read puts the page back on the daily run."""

from datetime import datetime, timedelta

from sqlalchemy import func, select

from release_watch.models import FetchAttempt, WatchedSource

BLOCKED_STREAK = 3  # as many refused runs in a row as make a page "broken"
RETRY_EVERY = timedelta(days=7)
# The daily run starts at a set time but reads a page a little later or earlier each day: a week less half a day
# keeps the retry on the same weekday.
_SLACK = timedelta(hours=12)


def last_attempts(s, sources: list[WatchedSource]) -> dict:
    """Each candidate's latest read, for the sources that have failed long enough to be blocked."""
    ids = [src.id for src in sources if src.suspect_streak >= BLOCKED_STREAK]
    if not ids:
        return {}
    latest = (select(FetchAttempt.source_id, func.max(FetchAttempt.fetched_at).label("at"))
              .where(FetchAttempt.source_id.in_(ids)).group_by(FetchAttempt.source_id).subquery())
    rows = s.scalars(select(FetchAttempt).join(latest, (FetchAttempt.source_id == latest.c.source_id)
                                               & (FetchAttempt.fetched_at == latest.c.at)))
    return {a.source_id: a for a in rows}


def is_blocked(src: WatchedSource, last: FetchAttempt | None) -> bool:
    return (src.suspect_streak >= BLOCKED_STREAK and last is not None
            and last.outcome == "suspect" and last.detail == "forbidden")


def retry_due(last: FetchAttempt, now: datetime) -> bool:
    return now - last.fetched_at >= RETRY_EVERY - _SLACK


def next_try(last: FetchAttempt) -> datetime:
    return last.fetched_at + RETRY_EVERY
