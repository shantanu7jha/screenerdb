# Running this without your PC

GitHub Actions on a cron, with the warehouse in MotherDuck so nothing has to be
downloaded or uploaded per run.

---

## The one risk to test first

GitHub runners use **Azure datacenter IPs**. screener.in rate-limits hard and may
refuse them outright — a block that would look exactly like a successful run
collecting nothing. The workflow's first step is therefore a preflight that
fetches `robots.txt` and **fails the run loudly** if the runner cannot reach the
site.

Do step 5 below before trusting any schedule. If the preflight fails, the same
code runs unchanged on a $5 VPS — only the trigger changes.

---

## Setup

### 1. MotherDuck

Sign up at [app.motherduck.com](https://app.motherduck.com) (free tier is 10 GB;
this warehouse is ~1.6 GB). Settings → Access Tokens → create one.

```powershell
setx MOTHERDUCK_TOKEN "paste-the-token"
```

Close and reopen PowerShell — `setx` only affects new processes.

### 2. Upload the existing warehouse — once

```powershell
python scripts\push_to_motherduck.py --database screener
```

It copies every table and then **verifies row counts on both sides**, so a
partial upload is caught rather than assumed. `prices` is 19.5M rows, so allow
some time.

From then on, point any command at the cloud copy:

```powershell
$env:MOTHERDUCK_DATABASE = "screener"
python -m screenerdb status
```

### 3. Push the code to GitHub

**Make the repo public.** Not for openness — for Actions minutes. The daily price
job is ~2.5 hours, about **4,650 minutes/month**, and a private repo only gets
2,000 free. Public repos get unlimited. Nothing sensitive is in the repo: the
data is in MotherDuck and the credentials are in Secrets. `.gitignore` already
excludes `data/`, `*.duckdb`, exports and logs.

```powershell
git init
git add .
git commit -m "screenerdb"
git branch -M main
git remote add origin https://github.com/<you>/screenerdb.git
git push -u origin main
```

### 4. Secrets and variables

Repo → Settings → Secrets and variables → Actions:

| Type | Name | Value |
|---|---|---|
| Secret | `SCREENER_EMAIL` | your screener.in login |
| Secret | `SCREENER_PASSWORD` | your screener.in password |
| Secret | `MOTHERDUCK_TOKEN` | the token from step 1 |
| Variable | `MOTHERDUCK_DATABASE` | `screener` |

### 5. Test manually before trusting the cron

Actions → **collect** → *Run workflow* → job `prices`, budget `50`.

Watch the **Preflight** step:

- `robots.txt -> HTTP 200` → runners can reach screener.in. Good.
- Anything else → the run fails with `GitHub's Azure IP ranges are most likely
  blocked`. Move to a VPS (below).

Then check the run summary for `failed 0` and a low throttle count.

---

## The schedule

All times UTC in cron; IST is UTC+5:30.

| Job | Cron | IST | Queues | Runtime |
|---|---|---|---|---|
| `prices` | `45 13 * * 1-5` | 19:15 weekdays | 8,003 | ~2h 30m |
| `pages` | `30 19 * * 6` | 01:00 Sunday | **~540** | ~10 min |
| `peers` | `0 20 1 * *` | 01:30 monthly | 4,335 | ~1h 20m |
| `export` | on demand | — | only what filed | minutes |
| `investors` | on demand | — | 0 outside the filing window | — |

Prices run after the Indian market closes (15:30 IST) with time for screener to
update. The weekly page sweep runs overnight on Sunday.

`concurrency.group` guarantees two collectors never write to the warehouse at
once — a second run waits rather than corrupting state.

---

## Why `pages` is ~540 and not 8,003

This is the part that makes a cloud schedule affordable.

Every company page yields a **fingerprint**: a hash of every statement cell and
shareholding row, with the live price deliberately excluded so a price tick
cannot masquerade as a filing.

- **Unchanged** → skip the statement rewrite *and* the export/investor requests,
  then back off: next check in 1, 2, 4, 7, 14 days.
- **Changed** → rewrite everything, re-open the follow-ups, reset to daily.
- **In its results window** → ignore the backoff and check daily regardless.

The window is computed per company from *its own* last filed quarter plus SEBI's
45-day deadline (60 for Q4), so a December-year-end company is watched in
February while a March one is watched in May — instead of watching everything
during four global windows.

Verified on live data: re-fetching 36 companies a second time reported
**`0 changed, 36 unchanged (100% skipped the statement rewrite and their
follow-up requests)`**.

Prices get a second saving: `chart` is asked only for the days actually missing
(`days=7` rather than `days=10000`). Same request count, but each response drops
from ~110 KB to a few KB.

---

## If the runners are blocked

Same code, different trigger. On any small VPS:

```bash
git clone https://github.com/<you>/screenerdb.git && cd screenerdb
pip install -r requirements.txt
export SCREENER_EMAIL=... SCREENER_PASSWORD=... MOTHERDUCK_TOKEN=... MOTHERDUCK_DATABASE=screener

crontab -e
```

```cron
45 13 * * 1-5  cd ~/screenerdb && python -m screenerdb refresh prices --collect --progress plain >> logs/prices.log 2>&1
30 19 * * 6    cd ~/screenerdb && python -m screenerdb refresh pages  --collect --progress plain >> logs/pages.log  2>&1
0  20 1 * *    cd ~/screenerdb && python -m screenerdb refresh peers  --collect --progress plain >> logs/peers.log  2>&1
```

A VPS is arguably the better home anyway: a stable IP keeps the learned rate
ceiling meaningful across runs, where a fresh runner IP each time makes it a
guess.

---

## Manual control

```powershell
python -m screenerdb refresh pages              # plan only, show what is due
python -m screenerdb refresh prices --collect   # plan and run
python -m screenerdb refresh all --limit 100    # cap it while testing
python -m screenerdb backfill-state             # re-seed state (safe, idempotent)
python -m screenerdb status
```

`refresh` never fetches anything itself — it only re-opens due tasks. `collect`
does the fetching, and remains interruptible and resumable.
