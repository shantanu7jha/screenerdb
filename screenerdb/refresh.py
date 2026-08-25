"""Planning a refresh: decide the smallest set of requests worth making.

Each job re-opens only the tasks that could plausibly return something new.

    prices    every company, but asking only for the days actually missing
              (days=7 instead of days=10000 -- same request count, a fraction
              of the bytes)
    pages     only companies whose next_check_date has arrived. Adaptive backoff
              plus the per-company results window means that is a few hundred
              outside filing season instead of 8,003
    export    only companies whose fingerprint moved since their last export
    peers     everything, but rarely
    investors only during the shareholding filing window, and only for companies
              that changed
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from . import endpoints as ep
from . import schedule
from .db import DB, task_id

log = logging.getLogger(__name__)

JOBS = ("prices", "pages", "export", "peers", "investors")


def plan(db: DB, cfg, job: str, today: date, limit: int | None = None) -> dict:
    """Re-open the due work for one job. Returns a summary."""
    if job == "prices":
        return _prices(db, cfg, today, limit)
    if job == "pages":
        return _pages(db, cfg, today, limit)
    if job == "export":
        return _export(db, cfg, today, limit)
    if job == "peers":
        return _simple(db, "peers", limit)
    if job == "investors":
        return _investors(db, cfg, today, limit)
    raise ValueError(f"unknown job {job!r}; expected one of {JOBS}")


def _prices(db: DB, cfg, today: date, limit) -> dict:
    """Ask each company only for the days we are missing.

    The initial collection used days=10000 to reach back to listing. A daily
    refresh needs a week; the request count is identical but each response drops
    from ~110 KB to a few KB, which is most of the run's bandwidth.
    """
    last = db.last_price_dates()
    rows = db.q("""SELECT t.task_id, t.company_id FROM tasks t
                   WHERE t.kind = 'chart'""").fetchall()
    # Build every URL first, then write them all in one statement. Doing this
    # row by row cost 8,003 round trips and six minutes against MotherDuck.
    pairs, ids = [], []
    for tid, cid in rows:
        seen = last.get(int(cid)) if cid is not None else None
        days = (cfg.price_days_initial if seen is None
                else max(7, (today - seen).days + cfg.price_days_pad))
        if seen is not None and (today - seen).days <= 0:
            continue                      # already current
        pairs.append((tid, ep.url("chart", company_id=int(cid),
                                  metrics=ep.CHART_METRICS, days=days)))
        ids.append(tid)
        if limit and len(ids) >= limit:
            break
    db.bulk_set_urls(pairs)
    db.requeue(ids)
    return {"job": "prices", "queued": len(ids),
            "note": "days= narrowed to the gap since the last stored price"}


def _pages(db: DB, cfg, today: date, limit) -> dict:
    """Only companies whose next_check_date has arrived."""
    due = db.due_companies(today, limit)
    ids = []
    for cid, consolidated, slug in due:
        ids.append(task_id("company", slug=slug, consolidated=consolidated))
    queued = db.requeue(ids)

    total = db.q("SELECT count(*) FROM company_state").fetchone()[0]
    in_window = sum(
        1 for _, _, _ in due) if total == 0 else db.q(
        "SELECT count(*) FROM company_state WHERE next_check_date <= ?",
        [today]).fetchone()[0]
    return {"job": "pages", "queued": queued, "tracked": total,
            "due": in_window,
            "note": f"{queued:,} of {total:,} companies due today"}


def _export(db: DB, cfg, today: date, limit) -> dict:
    """Only companies whose statements moved since their last export."""
    q = """SELECT t.task_id FROM tasks t
           JOIN company_state s ON s.company_id = t.company_id
           WHERE t.kind = 'export'
             AND s.last_changed IS NOT NULL
             AND (t.updated_at IS NULL OR s.last_changed > t.updated_at)"""
    if limit:
        q += f" LIMIT {int(limit)}"
    ids = [r[0] for r in db.q(q).fetchall()]
    db.requeue(ids)
    return {"job": "export", "queued": len(ids),
            "note": "only companies that filed since their last export"}


def _investors(db: DB, cfg, today: date, limit) -> dict:
    if not schedule.shareholding_window(today):
        return {"job": "investors", "queued": 0,
                "note": "outside the shareholding filing window -- nothing queued"}
    q = """SELECT t.task_id FROM tasks t
           JOIN company_state s ON s.company_id = t.company_id
           WHERE t.kind = 'investors'
             AND (t.updated_at IS NULL OR s.last_changed > t.updated_at)"""
    if limit:
        q += f" LIMIT {int(limit)}"
    ids = [r[0] for r in db.q(q).fetchall()]
    db.requeue(ids)
    return {"job": "investors", "queued": len(ids),
            "note": "inside the shareholding window"}


def _simple(db: DB, kind: str, limit) -> dict:
    q = f"SELECT task_id FROM tasks WHERE kind = '{kind}'"
    if limit:
        q += f" LIMIT {int(limit)}"
    ids = [r[0] for r in db.q(q).fetchall()]
    db.requeue(ids)
    return {"job": kind, "queued": len(ids), "note": "all tasks of this kind"}


def backfill_state(db: DB, today: date) -> int:
    """Seed company_state for a warehouse collected before it existed.

    Without this, the first refresh sees no state and would treat all 8,003
    companies as due at once. Their statements are already stored, so the
    fingerprint is left NULL -- the next page fetch fills it and the backoff
    starts from there -- but the check dates are staggered across the next two
    weeks so the first refreshes are evenly sized rather than one enormous run.
    """
    # LEFT JOIN, not JOIN: ~4,300 companies have no quarterly table at all on
    # screener (shell and suspended companies). They still need tracking, or a
    # page refresh would silently never revisit them. Their latest_quarter is
    # NULL, which simply means no results window applies.
    rows = db.q("""SELECT c.company_id,
                          COALESCE(f.consolidated, TRUE) AS consolidated,
                          c.slug,
                          max(f.period_end) AS latest_quarter
                   FROM companies c
                   LEFT JOIN financials f
                          ON f.company_id = c.company_id AND f.section = 'quarters'
                   GROUP BY 1, 2, 3""").fetchall()
    payload = []
    for i, (cid, cons, slug, latest) in enumerate(rows):
        payload.append((int(cid), bool(cons), slug, None, None, None, 0,
                        today + timedelta(days=i % 14), latest))
    db.upsert("company_state",
              ["company_id", "consolidated", "slug", "fingerprint", "last_checked",
               "last_changed", "unchanged_streak", "next_check_date", "latest_quarter"],
              payload, key=["company_id", "consolidated"], update=False)
    return len(payload)
