"""One-time upload of the local warehouse to MotherDuck.

    set MOTHERDUCK_TOKEN=...
    python scripts\\push_to_motherduck.py --database screener

Run this once, before the scheduled jobs take over. After it, everything
(`collect`, `refresh`, `status`, `query`) works against the cloud copy by setting
MOTHERDUCK_DATABASE, and no 1.5 GB file has to move on every run.

It uses DuckDB's whole-database copy, which streams table by table rather than
materialising everything in memory. Expect this to take a while -- `prices`
alone is ~19.5M rows.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

from screenerdb.config import load  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default="screener",
                    help="MotherDuck database name to create/replace")
    ap.add_argument("--verify-only", action="store_true",
                    help="just compare row counts, upload nothing")
    args = ap.parse_args()

    token = os.environ.get("MOTHERDUCK_TOKEN")
    if not token:
        print("MOTHERDUCK_TOKEN is not set.")
        print("Get one at https://app.motherduck.com -> Settings -> Access Tokens, then:")
        print('   setx MOTHERDUCK_TOKEN "..."      (reopen PowerShell afterwards)')
        return 1

    cfg = load()
    local_path = cfg.path("db_path")
    if not local_path.exists():
        print(f"no local warehouse at {local_path}")
        return 1
    print(f"local  : {local_path}  ({local_path.stat().st_size / 1e6:,.0f} MB)")
    print(f"remote : md:{args.database}")

    con = duckdb.connect(f"md:?motherduck_token={token}")
    tables = [r[0] for r in duckdb.connect(str(local_path), read_only=True).execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
    ).fetchall()]

    if not args.verify_only:
        started = time.monotonic()
        con.execute(f"CREATE DATABASE IF NOT EXISTS {args.database}")
        con.execute(f"ATTACH '{local_path}' AS local_db (READ_ONLY)")
        con.execute(f"COPY FROM DATABASE local_db TO {args.database}")
        con.execute("DETACH local_db")
        print(f"\nuploaded in {time.monotonic() - started:.0f}s")

    print("\nverifying row counts (local -> remote)")
    local = duckdb.connect(str(local_path), read_only=True)
    ok = True
    for t in sorted(tables):
        a = local.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
        try:
            b = con.execute(f'SELECT count(*) FROM {args.database}."{t}"').fetchone()[0]
        except Exception as exc:
            print(f"  {t:<18} {a:>12,}  ->  MISSING ({str(exc)[:40]})")
            ok = False
            continue
        flag = "" if a == b else "   <-- MISMATCH"
        if a != b:
            ok = False
        print(f"  {t:<18} {a:>12,}  ->  {b:>12,}{flag}")

    print("\nall tables match" if ok else "\nsome tables differ -- re-run the upload")
    print(f"\nfrom now on:  set MOTHERDUCK_DATABASE={args.database}")
    print("              python -m screenerdb status")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
