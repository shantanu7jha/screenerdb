"""The collector: drain the task queue, parse, store, spawn follow-up work.

Tasks spawn tasks. Fetching a company page is what reveals its company_id,
warehouse_id, which "+" schedules exist, whether it reports segments, and which
investor classifications actually hold data -- so the follow-up requests for that
company are only created once they are known to exist. Nothing is requested
speculatively.

Two mechanisms do most of the work of keeping the request count down:

  * follow-ups are created from observed structure, never from a fixed list
  * an endpoint that turns out to be gated (segment values need a premium
    subscription) is detected on the first company and every remaining task for
    it is cancelled -- roughly 16,000 requests that would have returned an
    "upgrade to premium" notice instead of data
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import date, datetime

from . import endpoints as ep
from . import parsers as P
from . import schedule
from .client import Blocked, Client, LoginRequired
from .db import DB, task_id
from .progress import Progress

log = logging.getLogger(__name__)


class Runner:
    # A company with no export is normal; an account that cannot export at
    # all shows up as an unbroken run of them.
    EXPORT_MISS_LIMIT = 40

    def __init__(self, cfg, db: DB, client: Client, progress_mode: str = "auto"):
        self.cfg = cfg
        self.db = db
        self.client = client
        self.progress_mode = progress_mode
        self.today = date.today()
        self.now = datetime.now()
        self.counts = {"done": 0, "failed": 0, "skipped": 0, "spawned": 0,
                       "changed": 0, "unchanged": 0}
        self.disabled_kinds: set[str] = set()
        self.stop = False
        # consecutive non-workbook export replies; reset by any success
        self._export_misses = 0
        # loaded once per run; one query instead of one per company
        self._states = None

    # ------------------------------------------------------------------
    # planning
    # ------------------------------------------------------------------
    def seed(self) -> int:
        """Queue the three sitemap pages. Everything else grows from them."""
        tasks = []
        for page in (1, 2, 3):
            url = (ep.url("sitemap") if page == 1
                   else ep.url("sitemap_page", page=page))
            tasks.append({"task_id": task_id("sitemap", page=page), "kind": "sitemap",
                          "url": url, "priority": 0, "params": {"page": page}})
        return self.db.add_tasks(tasks)

    def _company_tasks(self, slug: str, consolidated: bool) -> dict:
        name = "company_consolidated" if consolidated else "company"
        return {
            "task_id": task_id("company", slug=slug, consolidated=consolidated),
            "kind": "company", "slug": slug,
            "url": ep.url(name, slug=slug), "priority": 10,
            "params": {"slug": slug, "consolidated": consolidated},
        }

    def _followups(self, c: P.Company) -> list[dict]:
        """Follow-up requests, derived from what this company actually has."""
        out: list[dict] = []
        cid, wid = c.company_id, c.warehouse_id
        cons = "true" if c.consolidated else "false"

        if self.cfg.collect_schedules and "schedule" not in self.disabled_kinds:
            for parent, section in c.schedules:
                out.append({
                    "task_id": task_id("schedule", cid=cid, p=parent, s=section, c=cons),
                    "kind": "schedule", "slug": c.slug, "company_id": cid,
                    "priority": 20,
                    "url": ep.url("schedules", company_id=cid,
                                  parent=_q(parent), section=section, consolidated=cons),
                    "params": {"parent": parent, "section": section,
                               "consolidated": c.consolidated},
                })

        if self.cfg.collect_prices and "chart" not in self.disabled_kinds:
            out.append({
                "task_id": task_id("chart", cid=cid),
                "kind": "chart", "slug": c.slug, "company_id": cid, "priority": 30,
                "url": ep.url("chart", company_id=cid, metrics=ep.CHART_METRICS,
                              days=self.cfg.price_days_initial),
                "params": {},
            })

        # One POST returns the whole company as xlsx, carrying absolute expense
        # components (Raw Material Cost, Power and Fuel, Selling and admin ...)
        # that the schedules API only ever gives as percentages.
        if self.cfg.collect_export and wid and "export" not in self.disabled_kinds:
            out.append({
                "task_id": task_id("export", wid=wid),
                "kind": "export", "slug": c.slug, "company_id": cid, "priority": 15,
                "url": ep.url("export", warehouse_id=wid),
                "params": {"slug": c.slug, "consolidated": c.consolidated},
            })

        if self.cfg.collect_peers and wid and "peers" not in self.disabled_kinds:
            out.append({
                "task_id": task_id("peers", wid=wid),
                "kind": "peers", "slug": c.slug, "company_id": cid, "priority": 40,
                "url": ep.url("peers", warehouse_id=wid), "params": {},
            })

        # Named-investor lookups were 10 requests per company (5 classifications
        # x 2 periods) = ~80,000 for the full universe, and most come back empty.
        # The company page already reports each category's holding percentage, so
        # only ask about categories that actually hold something.
        if self.cfg.collect_investors and "investors" not in self.disabled_kinds:
            for cls in self._investor_classifications(c):
                for per in ep.INVESTOR_PERIODS:
                    out.append({
                        "task_id": task_id("investors", cid=cid, c=cls, p=per),
                        "kind": "investors", "slug": c.slug, "company_id": cid,
                        "priority": 50,
                        "url": ep.url("investors", company_id=cid,
                                      classification=cls, period=per),
                        "params": {"classification": cls, "period": per},
                    })

        # Only if the page actually offers segments -- most companies do not.
        if (self.cfg.collect_segments and c.has_segments
                and "segments" not in self.disabled_kinds):
            for section in ep.SEGMENT_SECTIONS:
                out.append({
                    "task_id": task_id("segments", cid=cid, s=section),
                    "kind": "segments", "slug": c.slug, "company_id": cid,
                    "priority": 60,
                    "url": ep.url("segments", company_id=cid, section=section),
                    "params": {"section": section},
                })
        return out

    # Shareholding row label -> investors endpoint classification.
    CATEGORY_TO_CLASSIFICATION = {
        "promoters": "promoters",
        "fiis": "foreign_institutions",
        "diis": "domestic_institutions",
        "government": "government",
        "public": "public",
    }

    def _investor_classifications(self, c: P.Company) -> list[str]:
        """Only the categories this company actually has a holding in.

        screener names individual holders only for institutional and promoter
        categories; 'government' and 'public' return {} even for large companies
        (verified on ITC), so asking is a wasted request.
        """
        allowed = set(self.cfg.investor_classifications)
        latest: dict[str, tuple[str, float]] = {}
        for kind, category, label, end, value in c.shareholding:
            if kind != "quarterly" or value is None:
                continue
            key = category.strip().rstrip("+").strip().lower()
            if key not in self.CATEGORY_TO_CLASSIFICATION:
                continue
            if key not in latest or (label or "") > latest[key][0]:
                latest[key] = (label or "", value)
        out = []
        for key, (_, value) in latest.items():
            cls = self.CATEGORY_TO_CLASSIFICATION[key]
            if value > 0 and cls in allowed:
                out.append(cls)
        return sorted(out)

    def _disable(self, kind: str, why: str) -> None:
        """Cancel every remaining task of a kind that cannot return data."""
        if kind in self.disabled_kinds:
            return
        self.disabled_kinds.add(kind)
        n = self.db.q(
            "SELECT count(*) FROM tasks WHERE kind = ? AND status = 'pending'",
            [kind]).fetchone()[0]
        self.db.q("UPDATE tasks SET status = 'skipped', last_error = ? "
                  "WHERE kind = ? AND status = 'pending'", [why, kind])
        self.counts["skipped"] += n
        log.warning("disabling '%s': %s -- cancelled %s queued request(s)",
                    kind, why, f"{n:,}")

    # ------------------------------------------------------------------
    # handlers
    # ------------------------------------------------------------------
    async def handle(self, task: dict) -> None:
        kind = task["kind"]
        if kind == "export":
            # A GET here silently returns the company page instead of the
            # workbook -- the page renders it as <form method="post">.
            slug = task["params"]["slug"]
            variant = "consolidated/" if task["params"].get("consolidated") else ""
            reply = await self.client.post(
                task["url"], data={},
                referer=f"https://www.screener.in/company/{slug}/{variant}")
        else:
            reply = await self.client.get(task["url"])
        getattr(self, f"_on_{kind}")(task, reply)

    def _on_sitemap(self, task, reply) -> None:
        entries = P.parse_sitemap(reply.text)
        tasks = []
        for slug, sitemap_consolidated in entries:
            if self.cfg.consolidated:
                tasks.append(self._company_tasks(slug, True))
            if self.cfg.standalone:
                tasks.append(self._company_tasks(slug, False))
        added = self.db.add_tasks(tasks)
        self.counts["spawned"] += added
        log.info("sitemap page %s: %s companies (%s new tasks)",
                 task["params"].get("page"), f"{len(entries):,}", f"{added:,}")

    def _on_company(self, task, reply) -> None:
        c = P.parse_company(reply.text, task["params"]["slug"],
                            task["params"]["consolidated"])
        if c.company_id is None:
            raise ValueError("no company id on page")

        if self._states is None:
            self._states = self.db.all_states()
        prior = self._states.get((c.company_id, c.consolidated))
        changed = prior is None or prior["fingerprint"] != c.fingerprint

        if changed:
            # Something was filed (or this is the first sight of the company):
            # rewrite the statements and re-open the expensive follow-ups.
            self._write_company(c)
            follow = self._followups(c)
            self.counts["spawned"] += self.db.add_tasks(follow)
            self.db.requeue([t["task_id"] for t in follow])
            self.counts["changed"] += 1
        else:
            # Nothing filed. The daily ratio strip and any new announcements are
            # still worth keeping -- they are already in hand and cost nothing --
            # but the ~600 statement rows are identical, so leave them alone and
            # skip the export/investor requests entirely.
            self._write_company(c, statements=False)
            self.counts["unchanged"] += 1

        nxt, streak = schedule.next_check(
            self.today, changed,
            0 if prior is None else prior["unchanged_streak"],
            c.latest_quarter)
        self.db.set_state(c.company_id, c.consolidated, c.slug, c.fingerprint,
                          changed, streak, nxt, c.latest_quarter, self.now)
        self._states[(c.company_id, c.consolidated)] = {
            "fingerprint": c.fingerprint, "unchanged_streak": streak,
            "next_check_date": nxt, "latest_quarter": c.latest_quarter}

    def _on_schedule(self, task, reply) -> None:
        p = task["params"]
        section = P.SECTION_IDS.get(p["section"], p["section"])
        rows = P.parse_schedule(reply.json(), section, p["parent"])
        self._write_rows(task["company_id"], p["consolidated"], rows)

    def _on_chart(self, task, reply) -> None:
        pts = P.parse_chart(reply.json())
        self.db.upsert("prices", ["company_id", "price_date", "metric", "value"],
                       [(task["company_id"], d, m, v) for d, m, v in pts],
                       key=["company_id", "price_date", "metric"])

    def _on_export(self, task, reply) -> None:
        rows, meta = P.parse_export(reply.content)
        if not rows:
            # A single company having no workbook says nothing about the account.
            # The first version disabled the whole kind on the first such reply
            # and cancelled 3,579 queued exports because of one company. Only a
            # sustained run of them means the account genuinely cannot export.
            self._export_misses += 1
            if self._export_misses >= self.EXPORT_MISS_LIMIT:
                self._disable("export",
                              f"{self._export_misses} consecutive replies were not "
                              f"workbooks -- this account cannot export")
            return
        self._export_misses = 0
        self._write_rows(task["company_id"], task["params"].get("consolidated", True), rows)
        self.db.upsert(
            "company_meta", ["company_id", "key", "value_text", "value_num"],
            [(task["company_id"], k, str(v),
              v if isinstance(v, (int, float)) else None) for k, v in meta.items()],
            key=["company_id", "key"])

    def _on_peers(self, task, reply) -> None:
        peers = P.parse_peers(reply.text)
        rows = []
        for i, p in enumerate(peers):
            extra = {k: v for k, v in p.items() if k not in ("peer_slug", "peer_name")}
            rows.append((task["company_id"], p["peer_slug"], p.get("peer_name"),
                         i + 1, json.dumps(extra)))
        self.db.upsert("peers", ["company_id", "peer_slug", "peer_name", "rank",
                                 "metrics"], rows, key=["company_id", "peer_slug"])

    def _on_investors(self, task, reply) -> None:
        p = task["params"]
        rows = P.parse_investors(reply.json(), p["classification"], p["period"])
        self.db.upsert(
            "investors",
            ["company_id", "classification", "period_kind", "investor",
             "period_label", "period_end", "percent"],
            [(task["company_id"], cls, per, who, lbl, end, pct)
             for cls, per, who, lbl, end, pct in rows],
            key=["company_id", "classification", "period_kind", "investor",
                 "period_label"])

    def _on_segments(self, task, reply) -> None:
        res = P.parse_segments(reply.text, task["params"]["section"])
        if res.premium_required:
            self._disable("segments",
                          "segment values require a screener.in premium subscription")
            return
        self.db.upsert(
            "segments",
            ["company_id", "section", "segment", "metric", "period_label",
             "period_end", "value"],
            [(task["company_id"], task["params"]["section"], seg, metric, lbl, end, val)
             for metric, seg, lbl, end, val in res.rows],
            key=["company_id", "section", "segment", "metric", "period_label"])

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def _write_company(self, c: P.Company, statements: bool = True) -> None:
        """Persist a parsed page.

        statements=False is the unchanged path: identity, the daily ratio
        snapshot and any new documents are still written, but the ~600
        statement rows are left untouched. Rewriting them for every
        unchanged company would churn millions of rows to land on
        identical values.
        """
        cid = c.company_id
        self.db.upsert("companies",
                       ["company_id", "warehouse_id", "slug", "name", "about",
                        "website", "bse_code", "nse_code", "broad_sector", "sector",
                        "broad_industry", "industry", "industry_code",
                        "has_consolidated", "first_seen", "last_seen"],
                       [(cid, c.warehouse_id, c.slug, c.name, c.about, c.website,
                         c.bse_code, c.nse_code, c.broad_sector, c.sector,
                         c.broad_industry, c.industry, c.industry_code,
                         c.consolidated, self.today, self.today)],
                       key=["company_id"])
        self.db.upsert("company_indices", ["company_id", "index_slug", "index_name"],
                       [(cid, s, n) for s, n in c.indices],
                       key=["company_id", "index_slug"])
        self.db.upsert("ratio_snapshots",
                       ["company_id", "consolidated", "snapshot_date", "metric",
                        "value", "raw_value"],
                       [(cid, c.consolidated, self.today, n, v, raw)
                        for n, raw, v in c.ratios],
                       key=["company_id", "consolidated", "snapshot_date", "metric"])
        # Documents (announcements) move daily and are already parsed, so they
        # are written on both paths.
        self.db.upsert("documents",
                       ["company_id", "kind", "url", "title", "doc_date", "first_seen"],
                       [(cid, d.kind, d.url, d.title, d.doc_date, self.today)
                        for d in c.docs],
                       key=["company_id", "kind", "url"])
        if not statements:
            return

        self._write_rows(cid, c.consolidated, c.rows)
        self.db.upsert("growth",
                       ["company_id", "consolidated", "metric", "horizon", "value"],
                       [(cid, c.consolidated, m, h, v) for m, h, v in c.growth],
                       key=["company_id", "consolidated", "metric", "horizon"])
        self.db.upsert("shareholding",
                       ["company_id", "kind", "category", "period_label",
                        "period_end", "value"],
                       [(cid, k, cat, lbl, end, v)
                        for k, cat, lbl, end, v in c.shareholding],
                       key=["company_id", "kind", "category", "period_label"])

    def _write_rows(self, cid: int, consolidated: bool, rows) -> None:
        self.db.upsert(
            "financials",
            ["company_id", "consolidated", "section", "metric", "parent_metric",
             "period_label", "period_end", "period_type", "value", "raw_value",
             "updated_at"],
            [(cid, consolidated, r.section, r.metric, r.parent_metric, r.period_label,
              r.period_end, r.period_type, r.value, r.raw_value, self.now)
             for r in rows],
            key=["company_id", "consolidated", "section", "metric", "period_label"])

    # ------------------------------------------------------------------
    # drain loop
    # ------------------------------------------------------------------
    async def run(self, budget: int = 0) -> dict:
        run_id = f"{self.today:%Y%m%d}-{uuid.uuid4().hex[:6]}"
        self.db.start_run(run_id)
        started = time.monotonic()
        spent = 0

        total = self.db.pending_count() + self.counts["done"]
        bar = Progress("collect", total, mode=self.progress_mode).start()

        try:
            while not self.stop:
                if budget and spent >= budget:
                    log.info("request budget of %s reached for this run", f"{budget:,}")
                    break
                batch = self.db.claim(self.cfg.concurrency * 4)
                if not batch:
                    break

                results = await asyncio.gather(
                    *(self._guarded(t) for t in batch), return_exceptions=True)
                spent += len(batch)

                finished = []
                for t, res in zip(batch, results):
                    if isinstance(res, Blocked):
                        log.error("%s", res)
                        self.stop = True
                        break
                    if isinstance(res, BaseException):
                        self.counts["failed"] += 1
                        finished.append((t["task_id"], "failed", repr(res)))
                    else:
                        self.counts["done"] += 1
                        if res != "handled":
                            finished.append((t["task_id"], "done", None))
                # one statement for the whole batch, not one per request
                self.db.finish_many(finished)

                # the queue grows as company pages spawn follow-ups
                bar.total = self.db.pending_count() + self.counts["done"] + self.counts["failed"]
                bar.set(self.counts["done"] + self.counts["failed"],
                        rate=f"{self.client.limiter.rate:.2f}/s",
                        failed=self.counts["failed"],
                        throttled=self.client.stats["throttled"])
        finally:
            bar.close()

        if self.client.limiter.ceiling:
            self.db.set_learned("rate_ceiling", self.client.limiter.ceiling)
        st = self.client.stats
        self.db.finish_run(run_id, requests=st["requests"], bytes=st["bytes"],
                           throttles=st["throttled"], done=self.counts["done"],
                           failed=self.counts["failed"],
                           final_rate=self.client.limiter.rate,
                           note=f"skipped={self.counts['skipped']} "
                                f"spawned={self.counts['spawned']}")
        elapsed = time.monotonic() - started
        if self.counts["changed"] or self.counts["unchanged"]:
            total_pages = self.counts["changed"] + self.counts["unchanged"]
            log.info("pages: %s changed, %s unchanged (%.0f%% skipped the "
                     "statement rewrite and their follow-up requests)",
                     f"{self.counts['changed']:,}", f"{self.counts['unchanged']:,}",
                     100.0 * self.counts["unchanged"] / max(total_pages, 1))
        log.info("run %s: %s done, %s failed, %s skipped | %s requests, %.1f MB, "
                 "%d throttles | final rate %.2f req/s | %.0fs",
                 run_id, f"{self.counts['done']:,}", f"{self.counts['failed']:,}",
                 f"{self.counts['skipped']:,}", f"{st['requests']:,}",
                 st["bytes"] / 1e6, st["throttled"], self.client.limiter.rate, elapsed)
        return {**self.counts, **st, "elapsed": elapsed,
                "pending": self.db.pending_count()}

    async def _guarded(self, task: dict) -> None:
        try:
            await self.handle(task)
        except LoginRequired:
            # An auth-gated endpoint: cancel the rest of its kind rather than
            # spend thousands of requests collecting registration pages.
            self._disable(task["kind"], "requires a logged-in screener.in session")
            self.db.finish_many([(task["task_id"], "auth", "login required")])
            return "handled"
        except Blocked:
            raise
        return None


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")
