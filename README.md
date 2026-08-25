# screenerdb

Collects everything screener.in exposes into a local DuckDB warehouse, without
getting your IP blocked, in as few requests as possible.

Built from scratch (v1 is in `_archive_v1/`). Every number below is **measured**
against the live site on 2026-08-21, not estimated.

---

## The three objectives, and how they interact

You asked for complete data, no IP blocks, and minimum runtime. Objectives 2 and
3 look opposed, but only if you optimise **request rate**. The real lever is
**request count** — fewer requests is simultaneously faster and safer. Almost all
the engineering here is about not making requests.

### What the site actually tolerates

| Setting | Result |
|---|---|
| 3.0 req/s, 6 concurrent | **20 × HTTP 429** in a single 2-company run |
| 0.83 req/s, sequential | 0 × 429 across 25 requests |
| adaptive, this collector | 0 × 429 across 120 requests, self-raised 0.50 → 1.10 req/s |

Sustained abuse escalates from 429s to a **silent IP-level ban** — packets simply
dropped, for hours, affecting every device on your network including your
browser. That happened during development and cost about two hours.

So the pacing is **adaptive** rather than a number anyone guessed
(`screenerdb/ratelimit.py`): start at 0.5 req/s, nudge up after every 25 clean
responses, and **halve instantly** on any 429 or timeout. Probing upward is slow
and cheap; backing off is immediate. It converges just under whatever the site
currently tolerates and needs no tuning.

---

## Architecture: one row in `tasks` == one HTTP request

Collection is not "loop over companies doing N things each". It is a **queue of
individual requests**, persisted in DuckDB. That one decision buys:

- **Resumable at request granularity.** Stopping costs at most one request, so an
  interruption or a block is cheap. `collect` simply continues.
- **Honest progress.** done/total is a real count.
- **No hidden bursts.** One uniform stream through one rate limiter. The 20×429
  in v1 came from a per-company `asyncio.gather` fan-out hiding inside what
  looked like a paced loop.
- **Budgets.** `collect --budget 3000` stops cleanly at 3,000 requests.

Follow-up requests are **derived from observed structure**, never a fixed list.
Fetching a company page is what reveals its `company_id`, `warehouse_id`, which
"+" schedules exist, whether it reports segments, and which shareholder
categories are non-zero. Nothing is requested speculatively.

---

## Measured cost, per company

From 120 companies collected live:

| Request kind | Per company | × 8,001 companies |
|---|---:|---:|
| company page | 1.00 | 8,001 |
| **schedules** (the "+" sub-line-items) | **14.82** | **118,600** |
| chart (prices, volume, delivery %, DMAs) | 1.00 | 8,001 |
| investors (named holders) | 4.10 | 32,829 |
| peers | 0.52 | 4,160 |
| segments | 0 | auto-disabled |
| **total** | **21.43** | **171,488** |

At the sustainable 1.1–2.5 req/s that is **19–43 hours** for the first complete
pass. Subsequent daily runs are minutes, because only companies that filed
something need refetching.

**Schedules are 69% of the entire cost.** That is the number worth attacking.

### Savings already applied

| Optimisation | Saved |
|---|---:|
| Investor lookups gated on actual shareholding (10.0 → 4.1 per company; `government`/`public` return `{}` even for large companies) | **47,181** |
| Segment values are premium-gated — detected on the first company, remaining tasks cancelled automatically | ~3,600 |
| Follow-ups only created where the page shows the feature exists | varies |
| Session cookies persisted, so re-runs do not log in again | small |

---

## What a logged-in account actually unlocks

Probed with a real account on 2026-08-21. Two of my earlier assumptions were
wrong; these are the measurements.

| Endpoint | Result with login |
|---|---|
| `/user/company/export/{warehouseId}/` | **works — but only as a POST.** A GET returns the company page (208 KB of HTML), which is what made it look unavailable. Returns a 34 KB xlsx, 6 sheets. |
| company page history | **still 12 years / 13 quarters.** Login does *not* deepen history — that is a premium feature. |
| `/company/compare/?codes=` | **premium.** Returns the same 83 KB upsell page for 2, 10 or 100 codes — it never processes the list. |
| `/api/segments/` values | **premium.** Names and metrics only; values say "upgrade to premium". Auto-disabled on first contact. |
| `/api/company/{wh}/quick_ratios/` | 7 bytes. Empty, not useful. |
| `/api/fii/` | **works** — daily FII flow series. One global request, not per company. |
| `/api/3/{id}/investors/…` | works. `promoters`/`government`/`public` return `{}`; only the two institutional classifications carry data. |

### The export is additional data, not a replacement

It does **not** remove the need for the schedules API — they carry different
things. The schedules give *percentages* (`Material Cost %`, `Employee Cost %`);
the export's Data Sheet gives the **absolute values**, plus rows that exist
nowhere else:

```
Raw Material Cost   Change in Inventory   Power and Fuel   Other Mfr. Exp
Employee Cost       Selling and admin     Other Expenses   Dividend Amount
Receivables         Inventory             Cash & Bank      No. of Equity Shares
```

~214 statement rows per company for one request. Measured live.

## Configured profile

`config.yaml` is set to **core + prices + export**:

| Included | Cost |
|---|---:|
| company page — all 5 statements, shareholding, growth, ratios, documents, taxonomy, index membership | 8,001 |
| export — absolute expense components, share counts | ~4,000 (only ~50% of companies expose a `warehouse_id`) |
| chart — daily close, volume, delivery %, DMA50/200 | 8,001 |
| peers | ~4,000 |
| segments | auto-disabled (premium) |
| **total** | **~24,000 → roughly 3 hours** |

Deliberately **off** for now, both easy to enable later:

- `collect_schedules` — the "+" percentages. **+118,600 requests (~19 h total).**
  The single most expensive thing here.
- `collect_investors` — named holders. **+32,829 requests (~6.5 h).**

Turn either on in `config.yaml` and re-run `collect`; nothing already collected
is repeated.

## Usage

```powershell
pip install -r requirements.txt

python -m screenerdb login          # credentials already stored; verifies them
python -m screenerdb plan           # 3 requests
python -m screenerdb collect --budget 500     # sanity slice first
python -m screenerdb status
python -m screenerdb collect --log-dir data\logs   # the real run
```

Credentials live in **Windows Credential Manager**, not in any file. Change them
with `python -m screenerdb login --set EMAIL PASSWORD`, remove with
`--clear`. `SCREENER_EMAIL` / `SCREENER_PASSWORD` environment variables still
override if set.

`collect` is safe to interrupt with Ctrl-C and safe to re-run. Exit code **2**
means it detected an IP block and stopped cleanly; wait an hour, then continue —
and do not reload screener.in in a browser meanwhile, which extends the block.

Put a real contact address in `config.yaml` under `identity.user_agent`.

---

## Data model

`financials` is stored **long** — one row per (company, statement, period,
metric) — because screener's row labels differ by industry: a bank reports
*Financing Profit*, *Financing Margin %* and *Gross NPA %* where a manufacturer
reports *Operating Profit* and *OPM %*. Any fixed wide schema silently drops
whichever columns it did not anticipate.

Tables: `companies`, `company_indices`, `financials`, `growth`, `segments`,
`shareholding`, `investors`, `ratio_snapshots`, `prices`, `documents`, `peers`,
plus `tasks` and `runs`.

---

## Next steps

1. Set credentials and run the probe — it settles the export question in ~2
   minutes and decides whether the full tier costs 6 hours or 19:
   ```powershell
   python scripts\probe_api.py --with-login
   ```
2. Pick a profile above and set it in `config.yaml`.
3. `python -m screenerdb collect --log-dir data\logs`.

## Notes on the reference repo

`Skumarr53/Stock-Fundamental-data-scraping-and-analysis` was reviewed. Useful
finding: logging in makes `/screen/raw/` paginate, which is a bulk endpoint worth
exploiting. Not adopted: it drives a real Chrome via Selenium, which fetches every
CSS file, JS bundle, font and image per page — roughly 50–100 requests per company
instead of 1, making it both the slowest option and the most likely to trigger a
block. Its `tr:nth-child(4)` selectors also return the wrong metric for any
company whose rows differ from the one they were written against — banks, for
instance.
