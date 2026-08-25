"""Probe screener.in's own endpoints to decide the fastest collection strategy.

Everything here is a question I cannot answer while screener.in is refusing
connections from this machine. Run it the moment access is back; the answers
determine the architecture, so it is worth the two minutes.

    python scripts\\probe_api.py
    python scripts\\probe_api.py --with-login     (also probes the Excel export)

The endpoint list came from screener's own bundle,
https://cdn-static.screener.in/js/utils.0147599e8f13.js -> getUrls().

Questions it answers:
  1. Does /user/company/export/{warehouseId}/ return the whole company in ONE
     request, including the "+" sub-line-items and more than 12 years?
     -> if yes, per-company cost falls from ~16 requests to ~2.
  2. How many company ids does /company/compare/?codes=... accept at once?
     -> a true bulk endpoint would collapse the ratio sweep entirely.
  3. What do the endpoints we are not yet collecting actually return
     (segments, named investors, quick_ratios, ratio gallery, FII, HS trade)?
  4. What request rate does the site actually tolerate?
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

BASE = "https://www.screener.in"
UA = "screener-analytics/1.0 (personal research; contact: you@example.com)"

# ITC, from the cached page: data-company-id / data-warehouse-id
COMPANY_ID = 1552
WAREHOUSE_ID = 6596626

# Values taken from the real onclick handlers in the company page.
CLASSIFICATIONS = ["promoters", "foreign_institutions", "domestic_institutions",
                   "government", "public"]
SEGMENT_SECTIONS = ["profit-loss", "quarters"]

RESULTS: dict[str, dict] = {}


def note(key: str, **kw) -> None:
    RESULTS[key] = kw


PACE_SECONDS = 1.2   # deliberate: unpaced probing is what got this IP banned


async def probe(client: httpx.AsyncClient, label: str, url: str,
                expect: str = "any") -> httpx.Response | None:
    await asyncio.sleep(PACE_SECONDS)
    t0 = time.monotonic()
    try:
        r = await client.get(url)
    except Exception as exc:
        print(f"  {label:<34} FAILED  {type(exc).__name__}")
        note(label, ok=False, error=type(exc).__name__)
        return None
    ms = (time.monotonic() - t0) * 1000
    ctype = (r.headers.get("content-type") or "").split(";")[0]
    size = len(r.content)
    print(f"  {label:<34} {r.status_code}  {size:>9,}B  {ctype:<28} {ms:6.0f}ms")
    note(label, ok=r.is_success, status=r.status_code, bytes=size, ctype=ctype)
    return r


def preview(r: httpx.Response | None, chars: int = 260) -> None:
    if r is None or not r.is_success:
        return
    ctype = (r.headers.get("content-type") or "")
    if "json" in ctype:
        try:
            data = r.json()
        except Exception:
            print(f"      (unparseable json)")
            return
        text = json.dumps(data)[:chars]
        if isinstance(data, dict):
            print(f"      keys: {list(data)[:12]}")
        print(f"      {text}")
    elif "html" in ctype or "text" in ctype:
        import re
        flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text)).strip()
        print(f"      {flat[:chars]}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--with-login", action="store_true",
                    help="log in first (needs SCREENER_EMAIL / SCREENER_PASSWORD) "
                         "so the Excel export and full history can be probed")
    ap.add_argument("--rate-test", action="store_true",
                    help="ramp request rate to find the tolerated ceiling "
                         "(stops at the first sign of throttling)")
    args = ap.parse_args()

    async with httpx.AsyncClient(
        base_url=BASE, timeout=httpx.Timeout(30, connect=10),
        follow_redirects=True, headers={"User-Agent": UA},
    ) as client:
        # -- 0. is the site talking to us at all? --------------------------
        print("\n[0] reachability")
        r = await probe(client, "GET /robots.txt", "/robots.txt")
        if r is None:
            print("\nscreener.in is not accepting connections from this IP.")
            print("Nothing else can be probed. Wait and re-run.")
            return 1

        logged_in = False
        if args.with_login:
            print("\n[1] login")
            email = os.environ.get("SCREENER_EMAIL")
            password = os.environ.get("SCREENER_PASSWORD")
            if not (email and password):
                print("  SCREENER_EMAIL / SCREENER_PASSWORD not set -- skipping")
            else:
                page = await client.get("/login/")
                token = client.cookies.get("csrftoken") or ""
                if not token:
                    import re
                    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
                    token = m.group(1) if m else ""
                resp = await client.post(
                    "/login/",
                    data={"csrfmiddlewaretoken": token, "username": email,
                          "password": password, "next": "/dash/"},
                    headers={"Referer": BASE + "/login/"},
                )
                logged_in = "/logout/" in resp.text or "/dash/" in str(resp.url)
                print(f"  authenticated: {'yes' if logged_in else 'NO'}")

        # -- 2. THE BIG ONE: whole company in one request? -----------------
        print("\n[2] Excel export  --  does one request replace ~16?")
        r = await probe(client, "export/{warehouseId}",
                        f"/user/company/export/{WAREHOUSE_ID}/")
        if r is not None and r.is_success and r.content[:2] == b"PK":
            path = Path(__file__).parent / "probe_export.xlsx"
            path.write_bytes(r.content)
            print(f"      saved -> {path}")
            try:
                import zipfile
                with zipfile.ZipFile(path) as zf:
                    sheets = [n for n in zf.namelist() if "sheet" in n.lower()]
                    print(f"      xlsx parts: {len(zf.namelist())}, sheets: {len(sheets)}")
                shared = None
                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(path, read_only=True)
                    print(f"      SHEETS: {wb.sheetnames}")
                    for name in wb.sheetnames:
                        ws = wb[name]
                        print(f"        {name:<22} {ws.max_row} rows x {ws.max_column} cols")
                    note("export_sheets", sheets=wb.sheetnames)
                except ImportError:
                    print("      (pip install openpyxl to list sheets and row labels)")
            except Exception as exc:
                print(f"      could not inspect: {exc}")
        elif r is not None and not r.is_success:
            print("      -> export needs a logged-in session; re-run --with-login")

        # -- 3. batch endpoint --------------------------------------------
        print("\n[3] /company/compare/?codes=  --  how many companies per request?")
        ids = [1552, 1298, 372, 2726, 3373, 3371, 3367, 3364, 3368, 3366]
        for n in (2, 10):
            codes = ",".join(str(i) for i in ids[:n])
            await probe(client, f"compare {n} codes", f"/company/compare/?codes={codes}")
        big = ",".join(str(i) for i in (ids * 12)[:100])
        r = await probe(client, "compare 100 codes", f"/company/compare/?codes={big}")
        preview(r, 200)

        # -- 4. endpoints we are not collecting yet ------------------------
        print("\n[4] data we are NOT currently collecting")
        r = await probe(client, "quick_ratios",
                        f"/api/company/{WAREHOUSE_ID}/quick_ratios/"); preview(r)
        for section in SEGMENT_SECTIONS:
            r = await probe(client, f"segments/{section}",
                            f"/api/segments/{COMPANY_ID}/{section}/1/")
            preview(r, 200)
        for c in CLASSIFICATIONS:
            r = await probe(client, f"investors/{c}",
                            f"/api/3/{COMPANY_ID}/investors/{c}/quarterly/")
            preview(r, 160)
        r = await probe(client, "ratios/gallery", "/ratios/gallery/"); preview(r, 200)
        r = await probe(client, "api/fii", "/api/fii/"); preview(r, 200)
        r = await probe(client, "sublists", f"/api/company/sublists/{COMPANY_ID}/")
        r = await probe(client, "annual-reports/filter", "/annual-reports/filter/")
        r = await probe(client, "hs/search", "/api/hs/search/?q=tobacco"); preview(r, 200)

        # -- 5. how much history does the page show right now? -------------
        print("\n[5] history depth on the company page"
              f"  ({'logged in' if logged_in else 'anonymous'})")
        r = await probe(client, "company page", "/company/ITC/consolidated/")
        if r is not None and r.is_success:
            from screenerdb.parsers import parse_company
            c = parse_company(r.text, "ITC", True)
            years = sorted({row.period_label for row in c.rows
                            if row.section == "profit_loss" and row.period_type == "period"})
            quarters = sorted({row.period_label for row in c.rows
                               if row.section == "quarters"})
            print(f"      P&L years   : {len(years)}  {years[:2]} .. {years[-2:]}")
            print(f"      quarters    : {len(quarters)}")
            print(f"      schedules   : {len(c.schedules)} expandable parents")
            note("history", pl_years=len(years), quarters=len(quarters))

        # -- 6. tolerated request rate -------------------------------------
        if args.rate_test:
            print("\n[6] rate ceiling (stops at the first refusal)")
            for rps in (2, 4, 6, 8, 12, 16):
                ok, fail, t0 = 0, 0, time.monotonic()
                async def one(i: int):
                    nonlocal ok, fail
                    try:
                        rr = await client.get(f"/api/company/{COMPANY_ID}/schedules/"
                                              f"?parent=Expenses&section=quarters"
                                              f"&consolidated=true&_={i}")
                        if rr.is_success:
                            ok += 1
                        else:
                            fail += 1
                    except Exception:
                        fail += 1
                await asyncio.gather(*(one(i) for i in range(rps * 3)))
                dt = time.monotonic() - t0
                print(f"  {rps:>3} concurrent  ok={ok:<3} fail={fail:<3} "
                      f"{(ok + fail) / dt:5.1f}/s effective")
                if fail:
                    print(f"  -> refusals begin around {rps} concurrent. "
                          f"Keep requests_per_second below that.")
                    break
                await asyncio.sleep(2)

    print("\n" + "=" * 72)
    print("SUMMARY")
    for k, v in RESULTS.items():
        print(f"  {k:<34} {v}")
    print("""
What to do with this:
  * export returned an xlsx with the full statements  -> switch the collector to
    export + page (2 requests/company, ~16k total, well under an hour).
  * compare accepted 100 codes                        -> add a bulk ratio sweep.
  * segments / investors returned data                -> add them; they are real
    screener data the collector does not yet store.
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
