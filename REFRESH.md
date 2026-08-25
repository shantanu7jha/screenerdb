# How often each table actually changes

Measured from the collected data on 2026-08-25, not assumed. Use this to decide
what to re-collect and how often.

---

## The key structural fact

**One request refreshes many tables.** A single company-page fetch updates seven
tables at once, so the unit of refresh is the *request kind*, not the table:

```
company page  ->  companies, company_indices, ratio_snapshots,
                  financials (quarters/profit_loss/balance_sheet/cash_flow/ratios),
                  growth, shareholding, documents
chart         ->  prices
export (POST) ->  financials (export_*), company_meta
peers         ->  peers
investors     ->  investors
```

So "refresh shareholding weekly" and "refresh documents weekly" are the same job.

---

## Per-table cadence

| Table | Driven by | Actually changes | Evidence |
|---|---|---|---|
| `prices` | market | **every trading day** | 5,637 distinct dates; last 10 are Mon–Fri, no weekends |
| `ratio_snapshots` | market (price, mkt cap, P/E) | **every trading day** | recomputed from live price |
| `documents` | company announcements | **every weekday** | ~590/weekday vs ~122/weekend |
| `financials` — `quarters` | quarterly filings | **4 waves a year** | Jun-2026 quarter present for 2,511 companies |
| `financials` — `profit_loss` | annual results | **once a year** | Mar-2026 present for 2,967 companies |
| `financials` — `balance_sheet`, `cash_flow`, `ratios` | annual results | **once a year** | 12 annual periods each |
| `financials` — `export_*` | annual + quarterly | **quarterly** | mirrors the statements above |
| `growth` | recomputed when financials move | **quarterly** | derived from P&L |
| `shareholding` | SEBI filing, ~21 days after quarter end | **4x a year** | Jun-2026 present for 4,659 companies |
| `investors` | same filing | **4x a year** | not currently collected |
| `company_meta` | share count, face value | **rarely** (issuance/split/bonus) | from the export |
| `peers` | peer set shifts with market caps | **slowly**, weeks–months | |
| `companies` | name, sector, website, codes | **rarely** | identity data |
| `company_indices` | index rebalancing | **~2x a year** | NSE/BSE review cycles |
| `segments` | premium-gated | **never collected** | values need a paid plan |

---

## The Indian filing calendar (why quarters arrive in waves)

SEBI LODR requires results within **45 days** of quarter end (60 days for Q4 and
the annual). That produces four predictable bursts:

| Quarter ending | Results deadline | Collection window |
|---|---|---|
| 31 Mar (Q4 + annual) | 30 May | **May** |
| 30 Jun (Q1) | 14 Aug | **late Jul – mid Aug** |
| 30 Sep (Q2) | 14 Nov | **late Oct – mid Nov** |
| 31 Dec (Q3) | 14 Feb | **late Jan – mid Feb** |

Shareholding patterns are due within **21 days** of quarter end, so they land in
early Apr / Jul / Oct / Jan — slightly ahead of the results.

Outside those four windows, statement data is essentially static. Only prices,
ratios and announcements move.

---

## Recommended schedule

Costs assume the learned rate of **0.88 req/s** and 8,003 companies.

| Job | Request kind | Requests | Time | When |
|---|---|---:|---:|---|
| **Prices** | `chart` | 8,003 | ~2h 30m | **daily**, after market close (~19:00 IST) |
| **Everything on the page** | `company` | 8,003 | ~2h 30m | **weekly** normally; **daily** during the four filing windows |
| **Excel export detail** | `export` | 4,335 | ~1h 20m | **quarterly**, ~2 weeks after each results deadline |
| **Peers** | `peers` | 4,335 | ~1h 20m | **monthly** |
| **Named investors** | `investors` | ~33,000 | ~10h 30m | **quarterly**, if you enable it |

A realistic steady state: one ~2.5h price job nightly, one ~2.5h page job at the
weekend, and a heavier pass four times a year.

---

## Gap you should know about

**v2 has no re-refresh mechanism.** Tasks are one-shot: once a task is `done` it
is never reconsidered, and `collect` only drains what is `pending`. Everything
above describes what *should* happen, not what the code currently does on its own.

To make it real, two things are needed:

1. a `refresh` command that requeues a chosen kind (`--kind chart`, `--kind
   company`) by resetting those tasks to `pending`;
2. a due-date policy so a refresh only re-fetches companies worth re-fetching.

The second matters a great deal. The parser already computes a `fingerprint` per
company — a hash of every statement cell and shareholding row, deliberately
excluding the live price so a price tick does not look like a filing. It is
computed but **not yet stored or used**. Storing it would let a refresh skip any
company whose numbers have not moved, which outside the filing windows is nearly
all of them: a weekly page refresh would drop from 8,003 requests to a few
hundred.

For prices there is a second easy win: `chart` is currently always requested with
`days=10000`. A daily refresh only needs `days=7`, which keeps the request count
the same but cuts the download from ~110 KB to a few KB per company.
