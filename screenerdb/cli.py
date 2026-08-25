"""Command line.

    python -m screenerdb plan              queue the work (3 requests)
    python -m screenerdb collect           drain the queue; safe to stop/resume
    python -m screenerdb collect --budget 3000    cap requests for this run
    python -m screenerdb status            queue + warehouse state
    python -m screenerdb retry             requeue failed tasks
    python -m screenerdb query "SELECT..."
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from . import config as cfgmod
from .client import Blocked, Client
from . import refresh as refreshmod
from .db import DB
from .progress import BarAwareHandler
from .runner import Runner


def _logging(verbose: bool, log_dir: str | None) -> None:
    handlers: list[logging.Handler] = [BarAwareHandler(sys.stdout)]
    if log_dir:
        from datetime import date
        d = Path(log_dir)
        d.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(d / f"run-{date.today():%Y%m%d}.log",
                                            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S", handlers=handlers)
    for noisy in ("httpx", "httpcore", "hpack"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _banner(cfg, command: str, db: DB) -> None:
    log = logging.getLogger("screenerdb")
    log.info("screenerdb | %s", command)
    log.info("  warehouse : %s", cfg.db_uri)
    log.info("  pacing    : start %.2f req/s, max %.2f, %d concurrent "
             "(adaptive: halves on any 429)",
             cfg.start_rate, cfg.max_rate, cfg.concurrency)
    log.info("  auth      : %s", "credentials set" if cfg.email else "anonymous")
    q = db.queue_stats()
    if q:
        log.info("  queue     : %s", ", ".join(f"{k}={v:,}" for k, v in sorted(q.items())))


async def _collect(cfg, budget: int, progress: str, log_dir: str | None) -> int:
    db = DB(cfg.db_uri)
    try:
        _banner(cfg, "collect", db)
        async with Client(cfg) as client:
            # start from the rate this machine already learned is safe
            client.limiter.prime(db.get_learned("rate_ceiling"))
            await client.ensure_login()
            runner = Runner(cfg, db, client, progress_mode=progress)
            if db.pending_count() == 0 and db.q(
                    "SELECT count(*) FROM tasks").fetchone()[0] == 0:
                logging.getLogger("screenerdb").info("empty queue -- seeding")
                runner.seed()
            try:
                result = await runner.run(budget=budget)
            except Blocked as exc:
                logging.getLogger("screenerdb").error("%s", exc)
                return 2
            finally:
                if client.limiter.ceiling:
                    db.set_learned("rate_ceiling", client.limiter.ceiling)
        left = result["pending"]
        if left:
            logging.getLogger("screenerdb").info(
                "%s requests still queued -- run `collect` again to continue",
                f"{left:,}")
        return 0
    finally:
        db.close()


async def _plan(cfg) -> int:
    db = DB(cfg.db_uri)
    try:
        _banner(cfg, "plan", db)
        async with Client(cfg) as client:
            await client.ensure_login()
            runner = Runner(cfg, db, client, progress_mode="plain")
            runner.seed()
            # drain just the sitemap tasks so the queue size becomes real
            await runner.run(budget=3)
        print(f"\nqueued: {db.pending_count():,} requests")
        return 0
    finally:
        db.close()


async def _verify_login(cfg) -> int:
    async with Client(cfg) as client:
        ok = await client.ensure_login()
    print("screener.in :", "authenticated" if ok else "LOGIN FAILED")
    return 0 if ok else 1


def _status(cfg) -> int:
    if cfg.is_cloud:
        path = None
    else:
        path = cfg.path("db_path")
    if path is not None and not path.exists():
        print("no warehouse yet -- run `python -m screenerdb plan`")
        return 0
    db = DB(cfg.db_uri, read_only=True)
    try:
        print(f"warehouse : {cfg.db_uri}")
        if path is not None:
            print(f"size      : {path.stat().st_size / 1e6:,.1f} MB")
        print()
        q = db.queue_stats()
        total = sum(q.values()) or 1
        print("queue")
        for status, n in sorted(q.items()):
            print(f"  {status:<10} {n:>10,}  {n / total * 100:5.1f}%")
        print("\nby task kind")
        for kind, status, n in db.q(
                "SELECT kind, status, count(*) FROM tasks GROUP BY 1,2 ORDER BY 1,2"
        ).fetchall():
            print(f"  {kind:<12} {status:<9} {n:>10,}")
        print("\nwarehouse")
        for table, n in db.summary().items():
            print(f"  {table:<18} {n:>12,}")
        runs = db.q("""SELECT started_at, requests, done, failed, throttles,
                              final_rate, note
                       FROM runs ORDER BY started_at DESC LIMIT 5""").fetchall()
        if runs:
            print("\nrecent runs")
            for r in runs:
                print(f"  {r[0]:%Y-%m-%d %H:%M}  req={r[1] or 0:<7} done={r[2] or 0:<7} "
                      f"failed={r[3] or 0:<5} throttles={r[4] or 0:<4} "
                      f"rate={r[5] or 0:.2f}/s  {r[6] or ''}")
    finally:
        db.close()
    return 0


# Global flags that take a value, and may legitimately appear after the
# subcommand because that reads naturally.
_GLOBAL_VALUE_FLAGS = {"--log-dir", "--progress", "-c", "--config"}
_GLOBAL_BOOL_FLAGS = {"-v", "--verbose"}


def _hoist_global_flags(argv: list[str]) -> list[str]:
    """Move global flags ahead of the subcommand, wherever the user put them."""
    head, tail, i = [], [], 0
    while i < len(argv):
        a = argv[i]
        if a in _GLOBAL_VALUE_FLAGS and i + 1 < len(argv):
            head += [a, argv[i + 1]]
            i += 2
        elif a.split("=")[0] in _GLOBAL_VALUE_FLAGS and "=" in a:
            head.append(a)
            i += 1
        elif a in _GLOBAL_BOOL_FLAGS:
            head.append(a)
            i += 1
        else:
            tail.append(a)
            i += 1
    return head + tail


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="screenerdb", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-c", "--config")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--log-dir")
    p.add_argument("--progress", choices=["auto", "bar", "plain", "none"],
                   default="auto")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("plan", help="discover companies and queue the work")
    sp = sub.add_parser("collect", help="drain the queue (resumable)")
    sp.add_argument("--budget", type=int, default=0,
                    help="stop after this many requests this run")
    sp = sub.add_parser("login", help="store / check your screener.in credentials")
    sp.add_argument("--set", nargs=2, metavar=("EMAIL", "PASSWORD"),
                    help="save to Windows Credential Manager")
    sp.add_argument("--clear", action="store_true")
    sp.add_argument("--motherduck", metavar="TOKEN",
                    help="store your MotherDuck token alongside the login")
    sp = sub.add_parser("refresh", help="queue only the work that is actually due")
    sp.add_argument("job", choices=list(refreshmod.JOBS) + ["all"])
    sp.add_argument("--limit", type=int)
    sp.add_argument("--collect", action="store_true",
                    help="run the collector immediately after planning")
    sp.add_argument("--budget", type=int, default=0)
    sub.add_parser("backfill-state", help="seed refresh state for an existing warehouse")
    sub.add_parser("status", help="queue and warehouse state")
    sub.add_parser("retry", help="requeue failed tasks")
    sp = sub.add_parser("query", help="run SQL")
    sp.add_argument("sql")
    sp.add_argument("--csv")

    # Accept the global flags in either position. argparse normally demands
    # `screenerdb --log-dir X collect`, and rejects `screenerdb collect
    # --log-dir X` with "unrecognized arguments" -- an easy trap that failed a
    # scheduled run. Pull any trailing global flags to the front first.
    argv = _hoist_global_flags(list(sys.argv[1:] if argv is None else argv))
    args = p.parse_args(argv)
    cfg = cfgmod.load(args.config)
    _logging(args.verbose, args.log_dir)

    # Ctrl-C must be ordinary, not a traceback: every finished task is already
    # committed, so stopping is a normal way to use this.
    try:
        if args.command == "plan":
            return asyncio.run(_plan(cfg))
        if args.command == "collect":
            return asyncio.run(_collect(cfg, args.budget, args.progress, args.log_dir))
    except KeyboardInterrupt:
        print()
        print("stopped. Completed requests are saved -- "
              "run `python -m screenerdb collect` to continue.")
        return 130
    if args.command == "backfill-state":
        db = DB(cfg.db_uri)
        from datetime import date as _d
        n = refreshmod.backfill_state(db, _d.today())
        db.close()
        print(f"seeded refresh state for {n:,} (company, variant) pairs, "
              f"staggered over the next 14 days")
        return 0

    if args.command == "refresh":
        from datetime import date as _d
        db = DB(cfg.db_uri)
        jobs = list(refreshmod.JOBS) if args.job == "all" else [args.job]
        try:
            for job in jobs:
                r = refreshmod.plan(db, cfg, job, _d.today(), args.limit)
                print(f"  {r['job']:<10} queued {r['queued']:>7,}   {r['note']}")
            pending = db.pending_count()
        finally:
            db.close()
        print()
        print(f"pending now: {pending:,}")
        if args.collect and pending:
            return asyncio.run(_collect(cfg, args.budget, args.progress, args.log_dir))
        return 0

    if args.command == "login":
        if args.motherduck:
            cfgmod.save_motherduck_token(args.motherduck)
            print("MotherDuck token saved to Windows Credential Manager")
            return 0
        if args.clear:
            cfgmod.clear_credentials()
            print("credentials cleared")
            return 0
        if args.set:
            cfgmod.save_credentials(args.set[0], args.set[1])
            print(f"saved {args.set[0]} to Windows Credential Manager")
            cfg = cfgmod.load(args.config)
        if not cfg.email:
            print("no credentials stored. Use: python -m screenerdb login --set EMAIL PASSWORD")
            return 1
        print(f"email    : {cfg.email}")
        print(f"password : {'*' * len(cfg.password or '')} "
              f"({len(cfg.password or '')} chars, from Windows Credential Manager)")
        md = cfgmod.load_motherduck_token()
        print(f"motherduck token : {'stored (' + str(len(md)) + ' chars)' if md else 'NOT SET'}")
        return asyncio.run(_verify_login(cfg))

    if args.command == "status":
        return _status(cfg)
    if args.command == "retry":
        db = DB(cfg.db_uri)
        n = db.reset_failed()
        db.close()
        print(f"requeued {n:,} failed tasks")
        return 0
    if args.command == "query":
        db = DB(cfg.db_uri, read_only=True)
        try:
            rel = db.con.sql(args.sql)
            if args.csv:
                rel.write_csv(args.csv)
                print("wrote " + args.csv)
            else:
                rel.show(max_rows=40)
        finally:
            db.close()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
