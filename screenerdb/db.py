"""DuckDB warehouse and the task queue that drives collection.

The central idea of v2: **one row in `tasks` == one HTTP request.** Collection is
not "loop over companies doing 16 things each"; it is "drain a queue of
individual requests". That single change buys all three objectives at once:

  * resumable at request granularity -- stopping costs at most one request,
    so an interruption or a block is cheap rather than catastrophic
  * exact progress -- done/total is a real count, not an estimate
  * the rate limiter governs one uniform stream, so there is no burst hiding
    inside a per-company fan-out (which is exactly what produced 20 x HTTP 429)
  * work can be prioritised and capped per run without special cases

Financial statements are stored long -- one row per (company, statement, period,
metric) -- because screener's row labels differ by industry: a bank reports
"Financing Profit" and "Gross NPA %" where a manufacturer reports "Operating
Profit" and "OPM %". A fixed wide schema would silently drop whichever columns
it did not anticipate.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

import duckdb

log = logging.getLogger(__name__)

SCHEMA = """
-- ---------------------------------------------------------------- identity
CREATE TABLE IF NOT EXISTS companies (
    company_id      BIGINT PRIMARY KEY,
    warehouse_id    BIGINT,
    slug            VARCHAR NOT NULL,
    name            VARCHAR,
    about           VARCHAR,
    website         VARCHAR,
    bse_code        VARCHAR,
    nse_code        VARCHAR,
    broad_sector    VARCHAR,
    sector          VARCHAR,
    broad_industry  VARCHAR,
    industry        VARCHAR,
    industry_code   VARCHAR,
    has_consolidated BOOLEAN,
    first_seen      DATE,
    last_seen       DATE
);

CREATE TABLE IF NOT EXISTS company_indices (
    company_id BIGINT NOT NULL,
    index_slug VARCHAR NOT NULL,
    index_name VARCHAR,
    PRIMARY KEY (company_id, index_slug)
);

-- ------------------------------------------------------------- statements
CREATE TABLE IF NOT EXISTS financials (
    company_id    BIGINT  NOT NULL,
    consolidated  BOOLEAN NOT NULL,
    section       VARCHAR NOT NULL,  -- quarters|profit_loss|balance_sheet|cash_flow|ratios
    metric        VARCHAR NOT NULL,
    parent_metric VARCHAR,           -- set for expanded "+" sub-line-items
    period_label  VARCHAR NOT NULL,  -- 'Mar 2026' | 'TTM'
    period_end    DATE,
    period_type   VARCHAR,           -- period|ttm
    value         DOUBLE,
    raw_value     VARCHAR,
    updated_at    TIMESTAMP,
    PRIMARY KEY (company_id, consolidated, section, metric, period_label)
);

CREATE TABLE IF NOT EXISTS growth (
    company_id   BIGINT NOT NULL,
    consolidated BOOLEAN NOT NULL,
    metric       VARCHAR NOT NULL,
    horizon      VARCHAR NOT NULL,
    value        DOUBLE,
    PRIMARY KEY (company_id, consolidated, metric, horizon)
);

-- Segment-wise revenue by business line. From /api/segments/ -- a whole
-- dataset screener exposes that is easy to miss entirely.
CREATE TABLE IF NOT EXISTS segments (
    company_id   BIGINT NOT NULL,
    section      VARCHAR NOT NULL,   -- profit-loss | quarters
    segment      VARCHAR NOT NULL,
    metric       VARCHAR NOT NULL,   -- Sales | ...
    period_label VARCHAR NOT NULL,
    period_end   DATE,
    value        DOUBLE,
    PRIMARY KEY (company_id, section, segment, metric, period_label)
);

-- --------------------------------------------------------- shareholding
CREATE TABLE IF NOT EXISTS shareholding (
    company_id   BIGINT NOT NULL,
    kind         VARCHAR NOT NULL,   -- quarterly | yearly
    category     VARCHAR NOT NULL,   -- Promoters | FIIs | DIIs | ...
    period_label VARCHAR NOT NULL,
    period_end   DATE,
    value        DOUBLE,
    PRIMARY KEY (company_id, kind, category, period_label)
);

-- NAMED holders, e.g. 'Life Insurance Corporation of India' -> 15.22%.
-- From /api/3/{id}/investors/{classification}/{period}/
CREATE TABLE IF NOT EXISTS investors (
    company_id     BIGINT NOT NULL,
    classification VARCHAR NOT NULL,  -- promoters|foreign_institutions|...
    period_kind    VARCHAR NOT NULL,  -- quarterly | yearly
    investor       VARCHAR NOT NULL,
    period_label   VARCHAR NOT NULL,
    period_end     DATE,
    percent        DOUBLE,
    PRIMARY KEY (company_id, classification, period_kind, investor, period_label)
);

-- ------------------------------------------------------------ point in time
CREATE TABLE IF NOT EXISTS ratio_snapshots (
    company_id    BIGINT NOT NULL,
    consolidated  BOOLEAN NOT NULL,
    snapshot_date DATE NOT NULL,
    metric        VARCHAR NOT NULL,
    value         DOUBLE,
    raw_value     VARCHAR,
    PRIMARY KEY (company_id, consolidated, snapshot_date, metric)
);

CREATE TABLE IF NOT EXISTS prices (
    company_id BIGINT NOT NULL,
    price_date DATE NOT NULL,
    metric     VARCHAR NOT NULL,   -- Price|Volume|DeliveryPct|DMA50|DMA200
    value      DOUBLE,
    PRIMARY KEY (company_id, price_date, metric)
);

-- ------------------------------------------------------------------ misc
CREATE TABLE IF NOT EXISTS documents (
    company_id BIGINT NOT NULL,
    kind       VARCHAR NOT NULL,
    url        VARCHAR NOT NULL,
    title      VARCHAR,
    doc_date   DATE,
    first_seen DATE,
    PRIMARY KEY (company_id, kind, url)
);

CREATE TABLE IF NOT EXISTS peers (
    company_id BIGINT NOT NULL,
    peer_slug  VARCHAR NOT NULL,
    peer_name  VARCHAR,
    rank       INTEGER,
    metrics    JSON,
    PRIMARY KEY (company_id, peer_slug)
);

-- Scalars from the Excel export's Data Sheet (share count, face value, ...).
CREATE TABLE IF NOT EXISTS company_meta (
    company_id BIGINT NOT NULL,
    key        VARCHAR NOT NULL,
    value_text VARCHAR,
    value_num  DOUBLE,
    PRIMARY KEY (company_id, key)
);

-- Per (company, variant) refresh state. This is what makes a re-collection
-- cheap: the fingerprint is a hash of every statement cell and shareholding row,
-- deliberately EXCLUDING the live price, so a price tick does not masquerade as
-- a new filing. If it has not moved, the company's expensive follow-ups (export,
-- investors) are skipped and its next check is pushed further out.
CREATE TABLE IF NOT EXISTS company_state (
    company_id       BIGINT  NOT NULL,
    consolidated     BOOLEAN NOT NULL,
    slug             VARCHAR,
    fingerprint      VARCHAR,
    last_checked     TIMESTAMP,
    last_changed     TIMESTAMP,
    unchanged_streak INTEGER DEFAULT 0,
    next_check_date  DATE,
    latest_quarter   DATE,          -- newest quarter on file; drives the results window
    PRIMARY KEY (company_id, consolidated)
);

-- Small key/value store for state that must survive between runs -- notably
-- the learned rate ceiling, so a later run starts at the right speed instead of
-- rediscovering it from 0.5 req/s.
CREATE TABLE IF NOT EXISTS learned (
    key        VARCHAR PRIMARY KEY,
    value_num  DOUBLE,
    value_text VARCHAR,
    updated_at TIMESTAMP
);

-- ------------------------------------------------------------ task queue
-- One row per HTTP request. This is the collector's unit of work.
CREATE TABLE IF NOT EXISTS tasks (
    task_id      VARCHAR PRIMARY KEY,   -- deterministic, so re-planning is idempotent
    kind         VARCHAR NOT NULL,
    url          VARCHAR NOT NULL,
    slug         VARCHAR,
    company_id   BIGINT,
    params       JSON,
    priority     INTEGER DEFAULT 100,   -- lower runs first
    status       VARCHAR DEFAULT 'pending',  -- pending|done|failed|skipped|auth
    attempts     INTEGER DEFAULT 0,
    content_hash VARCHAR,
    last_error   VARCHAR,
    updated_at   TIMESTAMP
);

CREATE TABLE IF NOT EXISTS runs (
    run_id      VARCHAR PRIMARY KEY,
    started_at  TIMESTAMP,
    finished_at TIMESTAMP,
    requests    INTEGER,
    bytes       BIGINT,
    throttles   INTEGER,
    done        INTEGER,
    failed      INTEGER,
    final_rate  DOUBLE,
    note        VARCHAR
);
"""


def task_id(kind: str, **params) -> str:
    """Deterministic id, so re-planning never duplicates work."""
    blob = kind + "|" + json.dumps(params, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:20]


class DB:
    def __init__(self, path, read_only: bool = False):
        """`path` is a local file, or 'md:<database>' for MotherDuck.

        MotherDuck needs the extension loaded and MOTHERDUCK_TOKEN in the
        environment; read_only is not passed through, because the service
        manages access itself.
        """
        uri = str(path)
        if uri.startswith("md:"):
            import os
            if not os.environ.get("MOTHERDUCK_TOKEN"):
                from .config import load_motherduck_token
                tok = load_motherduck_token()
                if tok:
                    os.environ["MOTHERDUCK_TOKEN"] = tok
            self.con = duckdb.connect(uri)
            self.cloud = True
        else:
            self.con = duckdb.connect(uri, read_only=read_only)
            self.cloud = False
        if not read_only or self.cloud:
            self.con.execute(SCHEMA)

    def close(self) -> None:
        self.con.close()

    # -- generic upsert ----------------------------------------------------
    def upsert(self, table: str, columns: Sequence[str], rows: list[tuple],
               key: Sequence[str], update: bool = True) -> int:
        """Chunked multi-row INSERT.

        update=False makes an existing row untouchable (ON CONFLICT DO NOTHING).
        That matters for the task queue: re-running discovery re-offers every
        company task, and updating on conflict resets `status` to 'pending',
        silently resurrecting 7,929 already-completed tasks and queueing a full
        re-fetch of the entire universe.
        """
        if not rows:
            return 0
        cols = ", ".join(columns)
        sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c not in key)
        clause = (f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET {sets}"
                  if sets and update else f"ON CONFLICT ({', '.join(key)}) DO NOTHING")
        ph = "(" + ", ".join("?" * len(columns)) + ")"
        CHUNK = 500
        for i in range(0, len(rows), CHUNK):
            chunk = rows[i:i + CHUNK]
            flat: list[Any] = [v for row in chunk for v in row]
            self.con.execute(
                f"INSERT INTO {table} ({cols}) VALUES "
                + ", ".join([ph] * len(chunk)) + " " + clause, flat)
        return len(rows)

    def q(self, sql: str, params: Sequence[Any] | None = None):
        return self.con.execute(sql, list(params or []))

    # -- task queue --------------------------------------------------------
    def add_tasks(self, tasks: list[dict]) -> int:
        """Insert tasks, never disturbing ones already completed."""
        if not tasks:
            return 0
        rows = [(t["task_id"], t["kind"], t["url"], t.get("slug"),
                 t.get("company_id"), json.dumps(t.get("params") or {}),
                 t.get("priority", 100), "pending", 0, datetime.now())
                for t in tasks]
        before = self.q("SELECT count(*) FROM tasks").fetchone()[0]
        # update=False is essential. Task ids are deterministic, so re-running
        # discovery re-offers every task that already exists; updating on
        # conflict would reset their status to 'pending' and re-queue the whole
        # universe. An existing task keeps whatever status it has earned.
        self.upsert("tasks",
                    ["task_id", "kind", "url", "slug", "company_id", "params",
                     "priority", "status", "attempts", "updated_at"],
                    rows, key=["task_id"], update=False)
        after = self.q("SELECT count(*) FROM tasks").fetchone()[0]
        return after - before

    def claim(self, limit: int) -> list[dict]:
        rows = self.q(
            """SELECT task_id, kind, url, slug, company_id, params, attempts
               FROM tasks WHERE status = 'pending'
               ORDER BY priority, kind, company_id NULLS FIRST, task_id
               LIMIT ?""", [limit]).fetchall()
        return [{"task_id": r[0], "kind": r[1], "url": r[2], "slug": r[3],
                 "company_id": r[4], "params": json.loads(r[5] or "{}"),
                 "attempts": r[6]} for r in rows]

    def finish(self, task_id_: str, status: str, content_hash: str | None = None,
               error: str | None = None) -> None:
        self.con.execute(
            """UPDATE tasks SET status = ?, content_hash = COALESCE(?, content_hash),
                   last_error = ?, attempts = attempts + 1, updated_at = ?
               WHERE task_id = ?""",
            [status, content_hash, (error or "")[:400], datetime.now(), task_id_])

    def bulk_set_urls(self, pairs) -> int:
        """Rewrite many task URLs in ONE statement.

        The obvious loop of single-row UPDATEs is fine against a local file and
        ruinous against a network database: 8,003 of them took over six minutes
        on MotherDuck and exhausted the daily compute allowance. One statement
        with a VALUES join does the same work in a single round trip.
        """
        pairs = list(pairs)
        if not pairs:
            return 0
        CHUNK = 2000
        for i in range(0, len(pairs), CHUNK):
            chunk = pairs[i:i + CHUNK]
            values = ", ".join(["(?, ?)"] * len(chunk))
            flat = [v for pair in chunk for v in pair]
            self.con.execute(
                f"UPDATE tasks SET url = v.new_url "
                f"FROM (VALUES {values}) AS v(tid, new_url) "
                f"WHERE tasks.task_id = v.tid", flat)
        return len(pairs)

    def finish_many(self, results) -> int:
        """Mark many tasks finished in one statement per status group.

        Previously one UPDATE per completed request -- another 8,000 round trips
        per run once the warehouse moved off local disk.
        """
        results = list(results)
        if not results:
            return 0
        by_status: dict[str, list[str]] = {}
        errors: list[tuple[str, str]] = []
        for task_id_, status, error in results:
            by_status.setdefault(status, []).append(task_id_)
            if error:
                errors.append((task_id_, error[:400]))
        now = datetime.now()
        for status, ids in by_status.items():
            CHUNK = 2000
            for i in range(0, len(ids), CHUNK):
                chunk = ids[i:i + CHUNK]
                marks = ", ".join("?" * len(chunk))
                self.con.execute(
                    f"UPDATE tasks SET status = ?, attempts = attempts + 1, "
                    f"updated_at = ? WHERE task_id IN ({marks})",
                    [status, now, *chunk])
        if errors:
            values = ", ".join(["(?, ?)"] * len(errors))
            flat = [v for pair in errors for v in pair]
            self.con.execute(
                f"UPDATE tasks SET last_error = v.err "
                f"FROM (VALUES {values}) AS v(tid, err) "
                f"WHERE tasks.task_id = v.tid", flat)
        return len(results)

    def all_states(self) -> dict:
        """Every company's refresh state, in one query.

        Fetching it per company was one more round trip per request.
        """
        return {
            (int(r[0]), bool(r[1])): {"fingerprint": r[2],
                                      "unchanged_streak": r[3] or 0,
                                      "next_check_date": r[4],
                                      "latest_quarter": r[5]}
            for r in self.q("""SELECT company_id, consolidated, fingerprint,
                                      unchanged_streak, next_check_date, latest_quarter
                               FROM company_state""").fetchall()
        }

    def queue_stats(self) -> dict[str, int]:
        return {r[0]: r[1] for r in
                self.q("SELECT status, count(*) FROM tasks GROUP BY 1").fetchall()}

    def pending_count(self) -> int:
        return self.q("SELECT count(*) FROM tasks WHERE status = 'pending'").fetchone()[0]

    def reset_failed(self) -> int:
        n = self.q("SELECT count(*) FROM tasks WHERE status = 'failed'").fetchone()[0]
        self.con.execute("UPDATE tasks SET status = 'pending' WHERE status = 'failed'")
        return n

    # -- refresh state -----------------------------------------------------
    def get_state(self, company_id: int, consolidated: bool) -> dict | None:
        r = self.q("""SELECT fingerprint, unchanged_streak, next_check_date,
                             latest_quarter
                      FROM company_state
                      WHERE company_id = ? AND consolidated = ?""",
                   [company_id, consolidated]).fetchone()
        if not r:
            return None
        return {"fingerprint": r[0], "unchanged_streak": r[1] or 0,
                "next_check_date": r[2], "latest_quarter": r[3]}

    def set_state(self, company_id: int, consolidated: bool, slug: str,
                  fingerprint: str, changed: bool, streak: int,
                  next_check_date, latest_quarter, now) -> None:
        self.upsert(
            "company_state",
            ["company_id", "consolidated", "slug", "fingerprint", "last_checked",
             "last_changed", "unchanged_streak", "next_check_date", "latest_quarter"],
            [(company_id, consolidated, slug, fingerprint, now,
              now if changed else None, streak, next_check_date, latest_quarter)],
            key=["company_id", "consolidated"])
        if not changed:
            # keep the previous last_changed rather than nulling it
            self.q("""UPDATE company_state SET last_changed = COALESCE(last_changed, ?)
                      WHERE company_id = ? AND consolidated = ?""",
                   [None, company_id, consolidated])

    def requeue(self, task_ids: Sequence[str]) -> int:
        """Explicitly re-open finished tasks. Only a refresh may do this."""
        ids = list(task_ids)
        if not ids:
            return 0
        marks = ", ".join("?" * len(ids))
        self.q(f"""UPDATE tasks SET status='pending', attempts=0, last_error=NULL
                   WHERE task_id IN ({marks}) AND status <> 'pending'""", ids)
        return len(ids)

    def due_companies(self, today, limit: int | None = None) -> list[tuple]:
        """(company_id, consolidated, slug) whose page is due for a re-check."""
        q = """SELECT company_id, consolidated, slug FROM company_state
               WHERE next_check_date IS NULL OR next_check_date <= ?
               ORDER BY next_check_date NULLS FIRST, company_id"""
        if limit:
            q += f" LIMIT {int(limit)}"
        return [(int(r[0]), bool(r[1]), r[2])
                for r in self.q(q, [today]).fetchall()]

    def last_price_dates(self) -> dict:
        return {int(r[0]): r[1] for r in self.q(
            "SELECT company_id, max(price_date) FROM prices GROUP BY 1").fetchall()}

    # -- learned state -----------------------------------------------------
    def get_learned(self, key: str) -> float | None:
        row = self.q("SELECT value_num FROM learned WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_learned(self, key: str, value: float) -> None:
        self.upsert("learned", ["key", "value_num", "updated_at"],
                    [(key, value, datetime.now())], key=["key"])

    # -- run log -----------------------------------------------------------
    def start_run(self, run_id: str) -> None:
        self.upsert("runs", ["run_id", "started_at"], [(run_id, datetime.now())],
                    key=["run_id"])

    def finish_run(self, run_id: str, **kw) -> None:
        cols = ["run_id", "finished_at"] + list(kw)
        self.upsert("runs", cols, [(run_id, datetime.now(), *kw.values())],
                    key=["run_id"])

    def summary(self) -> dict[str, int]:
        tables = ["companies", "financials", "growth", "segments", "shareholding",
                  "investors", "ratio_snapshots", "prices", "documents", "peers",
                  "company_meta", "company_state", "tasks"]
        return {t: self.q(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
