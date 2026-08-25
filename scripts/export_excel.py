"""Dump the warehouse to an Excel workbook, one sheet per statement.

    python scripts\\export_excel.py
    python scripts\\export_excel.py --out my.xlsx --slug ITC
    python scripts\\export_excel.py --prices          (prices go to CSV, see below)

Statements are stored long -- one row per (company, section, metric, period) --
which is right for querying but unreadable in a spreadsheet. Each sheet here is
PIVOTED to wide: one row per company+period, one column per metric. That is both
more usable and far smaller: 440,497 long rows of quarterly data become 39,673
rows x 24 columns. The pivot is data-driven, so industry-specific metrics
(Gross NPA %, Financing Margin %) become columns automatically rather than being
dropped.

`prices` (19.4M rows) cannot go in a worksheet at all -- Excel stops at 1,048,576
rows per sheet -- so --prices writes it to CSV alongside instead.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from screenerdb.config import load            # noqa: E402
from screenerdb.db import DB                  # noqa: E402
from screenerdb.parsers import strip_illegal   # noqa: E402

EXCEL_MAX_ROWS = 1_048_576
EXCEL_MAX_CELL = 32_767

STATEMENTS = [
    ("Quarterly",          "quarters"),
    ("Annual P&L",         "profit_loss"),
    ("Balance Sheet",      "balance_sheet"),
    ("Cash Flow",          "cash_flow"),
    ("Ratios",             "ratios"),
    ("Export P&L",         "export_profit_loss"),
    ("Export Quarters",    "export_quarters"),
    ("Export Balance Sht", "export_balance_sheet"),
    ("Export Cash Flow",   "export_cash_flow"),
]


def statement_sql(section: str, where: str) -> str:
    return f"""
        SELECT * FROM (
            PIVOT (
                SELECT c.name, c.slug, c.company_id, c.sector, c.industry,
                       f.consolidated, f.period_label, f.period_end,
                       f.metric, f.value
                FROM financials f JOIN companies c USING (company_id)
                WHERE f.section = '{section}' AND f.parent_metric IS NULL {where}
            ) ON metric USING first(value)
            GROUP BY name, slug, company_id, sector, industry,
                     consolidated, period_label, period_end
        ) ORDER BY name, period_end DESC NULLS LAST
    """


def other_sheets(where: str) -> list[tuple[str, str]]:
    return [
        ("Companies", f"""
            SELECT company_id, slug, name, bse_code, nse_code, sector, industry,
                   broad_sector, broad_industry, website, has_consolidated,
                   first_seen, last_seen, about
            FROM companies c WHERE 1=1 {where} ORDER BY name"""),
        ("Latest Ratios", f"""
            SELECT * FROM (
                PIVOT (
                    SELECT c.name, c.slug, c.company_id, r.snapshot_date,
                           r.metric, r.value
                    FROM ratio_snapshots r JOIN companies c USING (company_id)
                    WHERE r.consolidated AND r.snapshot_date =
                          (SELECT max(snapshot_date) FROM ratio_snapshots
                           WHERE company_id = r.company_id) {where}
                ) ON metric USING first(value)
                GROUP BY name, slug, company_id, snapshot_date
            ) ORDER BY name"""),
        ("Growth", f"""
            SELECT * FROM (
                PIVOT (
                    SELECT c.name, c.slug, c.company_id, g.metric, g.horizon, g.value
                    FROM growth g JOIN companies c USING (company_id)
                    WHERE g.consolidated {where}
                ) ON horizon USING first(value)
                GROUP BY name, slug, company_id, metric
            ) ORDER BY name, metric"""),
        ("Shareholding", f"""
            SELECT * FROM (
                PIVOT (
                    SELECT c.name, c.slug, c.company_id, s.kind,
                           s.period_label, s.period_end, s.category, s.value
                    FROM shareholding s JOIN companies c USING (company_id)
                    WHERE 1=1 {where}
                ) ON category USING first(value)
                GROUP BY name, slug, company_id, kind, period_label, period_end
            ) ORDER BY name, kind, period_end DESC NULLS LAST"""),
        ("Peers", f"""
            SELECT c.name, c.slug, p.rank, p.peer_slug, p.peer_name, p.metrics
            FROM peers p JOIN companies c USING (company_id)
            WHERE 1=1 {where} ORDER BY c.name, p.rank"""),
        ("Index Membership", f"""
            SELECT c.name, c.slug, i.index_name
            FROM company_indices i JOIN companies c USING (company_id)
            WHERE 1=1 {where} ORDER BY c.name, i.index_name"""),
        ("Company Meta", f"""
            SELECT c.name, c.slug, m.key, m.value_text, m.value_num
            FROM company_meta m JOIN companies c USING (company_id)
            WHERE 1=1 {where} ORDER BY c.name, m.key"""),
        ("Documents", f"""
            SELECT c.name, c.slug, d.kind, d.doc_date, d.title, d.url
            FROM documents d JOIN companies c USING (company_id)
            WHERE 1=1 {where} ORDER BY c.name, d.kind, d.doc_date DESC NULLS LAST"""),
    ]


def sanitize(df):
    """Strip XML-illegal characters and over-long values from text columns.

    Excel reports "the file is corrupt" for any workbook containing a codepoint
    XML 1.0 forbids, and screener's data does contain them: one concall URL holds
    U+FFFE, which xlsxwriter wrote verbatim into that sheet's hyperlink
    relationships and produced an unopenable file. URLs never pass through the
    parser's clean(), so they have to be scrubbed here too.
    """
    for col in df.columns:
        if df[col].dtype == object:
            df[col] = df[col].map(
                lambda v: strip_illegal(v)[:EXCEL_MAX_CELL] if isinstance(v, str) else v)
    return df


def column_width(series, title: str) -> int:
    """Width tolerant of all-null columns, where .max() returns NaN."""
    try:
        widest = series.head(500).dropna().astype(str).str.len().max()
    except Exception:
        widest = None
    if widest is None or widest != widest:      # None or NaN
        widest = 0
    return max(10, min(34, int(max(widest, len(title))) + 2))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="screener_export.xlsx")
    ap.add_argument("--slug", help="limit to one company, e.g. ITC")
    ap.add_argument("--prices", action="store_true",
                    help="also write prices to CSV (too many rows for a worksheet)")
    args = ap.parse_args()

    where = f" AND c.slug = '{args.slug}'" if args.slug else ""
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out

    db = DB(load().path("db_path"), read_only=True)
    started = time.monotonic()
    total_rows = 0
    sheets_written = 0

    try:
        import pandas as pd
        # strings_to_urls=False: xlsxwriter otherwise converts every URL into a
        # real hyperlink, which hits Excel's 65,530-per-sheet cap AND is what
        # wrote the malformed URL into a sheet's .rels file. Plain text is fine.
        with pd.ExcelWriter(
            out, engine="xlsxwriter",
            engine_kwargs={"options": {"strings_to_urls": False}},
        ) as xl:
            header = xl.book.add_format({"bold": True, "bg_color": "#1F3864",
                                         "font_color": "white", "border": 1})

            for name, sql in ([(n, statement_sql(s, where)) for n, s in STATEMENTS]
                              + other_sheets(where)):
                try:
                    df = db.con.sql(sql).df()
                except Exception as exc:
                    print(f"  {name:<20} SKIPPED ({str(exc)[:60]})")
                    continue
                if df.empty:
                    print(f"  {name:<20} empty, skipped")
                    continue
                if len(df) > EXCEL_MAX_ROWS - 1:
                    print(f"  {name:<20} {len(df):,} rows exceeds Excel's limit; "
                          f"truncating to {EXCEL_MAX_ROWS - 1:,}")
                    df = df.head(EXCEL_MAX_ROWS - 1)

                df = sanitize(df)
                sheet = name[:31]
                df.to_excel(xl, sheet_name=sheet, index=False, startrow=1, header=False)
                ws = xl.sheets[sheet]
                for i, col in enumerate(df.columns):
                    ws.write(0, i, strip_illegal(str(col)), header)
                    ws.set_column(i, i, column_width(df[col], str(col)))
                ws.freeze_panes(1, 2)
                ws.autofilter(0, 0, len(df), max(0, len(df.columns) - 1))
                total_rows += len(df)
                sheets_written += 1
                print(f"  {name:<20} {len(df):>9,} rows x {len(df.columns):>3} cols")

        print(f"\nwrote {out}  ({out.stat().st_size / 1e6:,.1f} MB, "
              f"{total_rows:,} rows across {sheets_written} sheets, "
              f"{time.monotonic() - started:.0f}s)")

        # Prove it opens, rather than letting Excel discover otherwise.
        import openpyxl
        wb = openpyxl.load_workbook(out, read_only=True)
        print(f"verified: workbook parses cleanly, {len(wb.sheetnames)} sheets")
        wb.close()

        if args.prices:
            csv = out.with_name(out.stem + "_prices.csv")
            n = db.q("SELECT count(*) FROM prices").fetchone()[0]
            print(f"\nwriting {n:,} price rows to {csv.name}...")
            db.con.sql(f"""
                SELECT c.slug, c.name, p.price_date, p.metric, p.value
                FROM prices p JOIN companies c USING (company_id)
                WHERE 1=1 {where} ORDER BY c.slug, p.price_date
            """).write_csv(str(csv))
            print(f"wrote {csv}  ({csv.stat().st_size / 1e6:,.1f} MB)")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
