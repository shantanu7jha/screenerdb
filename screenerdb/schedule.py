"""When to re-check a company, and which work a refresh should queue.

The expensive part of keeping this warehouse current is not writing rows, it is
making requests. So refresh policy is entirely about *not* requesting things.

Two mechanisms:

  1. FINGERPRINT. Every company page yields a hash of its statement cells and
     shareholding rows, with the live price deliberately excluded. If the hash
     has not moved, nothing was filed, so the costly follow-ups (Excel export,
     named investors) are skipped entirely.

  2. ADAPTIVE BACKOFF, overridden by the filing calendar. A company whose numbers
     have not moved is checked less and less often -- 1, 2, 4, 7... days -- but
     the backoff is ignored while it sits inside its own predicted results
     window. That window comes from *its own* last filed quarter plus SEBI's
     45-day deadline, not from a global guess, so a company with a March year-end
     is watched in May while one with a December year-end is watched in February.

Outside the four filing windows almost nothing changes, so a weekly page refresh
touches a few hundred companies instead of 8,003.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# SEBI LODR: quarterly results are due within 45 days of quarter end (60 for the
# fourth quarter, which carries the annual). Shareholding is due within 21.
RESULTS_DEADLINE_DAYS = 45
ANNUAL_DEADLINE_DAYS = 60
SHAREHOLDING_DEADLINE_DAYS = 21

# Quarter ends, month numbers.
QUARTER_END_MONTHS = (3, 6, 9, 12)


@dataclass(frozen=True)
class Policy:
    backoff_days: tuple[int, ...] = (1, 2, 4, 7, 14)
    max_stale_days: int = 30       # everything gets re-checked at least this often
    window_lead_days: int = 7      # start watching this early
    window_trail_days: int = 25    # keep watching this long after the deadline


DEFAULT = Policy()


def quarter_end_on_or_after(d: date) -> date:
    """The first quarter end at or after d."""
    for m in QUARTER_END_MONTHS:
        if d.month <= m:
            last = _month_end(d.year, m)
            if last >= d:
                return last
    return _month_end(d.year + 1, 3)


def _month_end(year: int, month: int) -> date:
    import calendar
    return date(year, month, calendar.monthrange(year, month)[1])


def results_window(latest_quarter: date | None, today: date,
                   policy: Policy = DEFAULT) -> tuple[date, date] | None:
    """When this company's NEXT result is expected to land.

    Derived from the company's own last filed quarter, so a non-March year-end is
    handled correctly rather than being watched during the wrong months.
    """
    if latest_quarter is None:
        return None
    next_quarter = quarter_end_on_or_after(latest_quarter + timedelta(days=1))
    deadline_days = (ANNUAL_DEADLINE_DAYS if next_quarter.month == 3
                     else RESULTS_DEADLINE_DAYS)
    deadline = next_quarter + timedelta(days=deadline_days)
    return (next_quarter - timedelta(days=policy.window_lead_days),
            deadline + timedelta(days=policy.window_trail_days))


def in_results_window(latest_quarter: date | None, today: date,
                      policy: Policy = DEFAULT) -> bool:
    w = results_window(latest_quarter, today, policy)
    return bool(w and w[0] <= today <= w[1])


def next_check(today: date, changed: bool, unchanged_streak: int,
               latest_quarter: date | None, policy: Policy = DEFAULT
               ) -> tuple[date, int]:
    """(next check date, new unchanged streak).

    A change resets to daily. No change backs off along the ladder. Either way,
    a company inside its results window is checked again tomorrow -- that is the
    whole point of tracking the filing calendar per company.
    """
    if changed:
        return today + timedelta(days=1), 0

    streak = unchanged_streak + 1
    idx = min(streak - 1, len(policy.backoff_days) - 1)
    delay = policy.backoff_days[idx]

    if in_results_window(latest_quarter, today, policy):
        delay = 1

    delay = min(delay, policy.max_stale_days)
    return today + timedelta(days=delay), streak


def shareholding_window(today: date, policy: Policy = DEFAULT) -> bool:
    """True during the ~3 weeks after a quarter end, when holdings are filed."""
    for m in QUARTER_END_MONTHS:
        end = _month_end(today.year, m)
        if end <= today <= end + timedelta(days=SHAREHOLDING_DEADLINE_DAYS + 7):
            return True
    # a December quarter end spills into January
    dec = _month_end(today.year - 1, 12)
    return dec <= today <= dec + timedelta(days=SHAREHOLDING_DEADLINE_DAYS + 7)
