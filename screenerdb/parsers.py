"""Response -> rows.

Deliberately label-agnostic. screener's row labels vary by industry -- a bank
reports "Financing Profit", "Financing Margin %" and "Gross NPA %" where a
manufacturer reports "Operating Profit" and "OPM %" -- so nothing is matched
against a hardcoded list of metric names and nothing is dropped for being
unrecognised. Whatever the table says becomes a row.

(The GitHub project this was compared against uses `tr:nth-child(4)` selectors,
which silently return the wrong metric for any company whose rows differ from
the one it was written against.)
"""
from __future__ import annotations

import calendar
import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from selectolax.parser import HTMLParser, Node

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_NUM = re.compile(r"-?[\d,]*\.?\d+")

SECTION_IDS = {
    "quarters": "quarters",
    "profit-loss": "profit_loss",
    "balance-sheet": "balance_sheet",
    "cash-flow": "cash_flow",
    "ratios": "ratios",
}
LINK_ROWS = {"Raw PDF"}
PREMIUM_MARKER = "upgrade to premium"


# --------------------------------------------------------------------------
# scalars
# --------------------------------------------------------------------------
# XML 1.0 forbids these codepoints outright, and Excel refuses to open any file
# containing them. screener's content does carry them occasionally -- one concall
# URL contains U+FFFE -- so they are stripped once, here, as data enters.
ILLEGAL_XML = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff﷐-﷯￾￿]"
)


def strip_illegal(s: str) -> str:
    return ILLEGAL_XML.sub("", s) if isinstance(s, str) else s


def clean(s: str | None) -> str:
    t = strip_illegal((s or "").replace("\xa0", " "))
    return re.sub(r"\s+", " ", t).strip()


def number(raw) -> float | None:
    if raw is None:
        return None
    t = clean(str(raw)).replace("₹", "").replace(",", "")
    if t in ("", "-", "--", "NA", "N/A"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    m = _NUM.search(t.strip("()"))
    if not m:
        return None
    try:
        v = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    return -v if neg else v


def period(label: str) -> tuple[date | None, str]:
    """'Mar 2026' -> (2026-03-31, 'period'); 'TTM' -> (None, 'ttm')."""
    t = clean(label)
    if not t:
        return None, "unknown"
    if t.upper() == "TTM":
        return None, "ttm"
    m = re.match(r"([A-Za-z]{3})[a-z]*\s+(\d{4})$", t)
    if m and m.group(1).lower() in MONTHS:
        mo, yr = MONTHS[m.group(1).lower()], int(m.group(2))
        return date(yr, mo, calendar.monthrange(yr, mo)[1]), "period"
    if re.match(r"^\d{4}$", t):
        return date(int(t), 3, 31), "period"
    return None, "unknown"


# --------------------------------------------------------------------------
# payload
# --------------------------------------------------------------------------
@dataclass
class Row:
    section: str
    metric: str
    period_label: str
    period_end: date | None
    period_type: str
    value: float | None
    raw_value: str
    parent_metric: str | None = None


@dataclass
class Doc:
    kind: str
    title: str
    url: str
    doc_date: date | None


@dataclass
class Company:
    slug: str
    consolidated: bool
    company_id: int | None = None
    warehouse_id: int | None = None
    name: str = ""
    about: str = ""
    website: str = ""
    bse_code: str = ""
    nse_code: str = ""
    broad_sector: str = ""
    sector: str = ""
    broad_industry: str = ""
    industry: str = ""
    industry_code: str = ""
    indices: list[tuple[str, str]] = field(default_factory=list)
    price: float | None = None
    ratios: list[tuple[str, str, float | None]] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    growth: list[tuple[str, str, float | None]] = field(default_factory=list)
    shareholding: list[tuple[str, str, str, date | None, float | None]] = field(default_factory=list)
    docs: list[Doc] = field(default_factory=list)
    schedules: list[tuple[str, str]] = field(default_factory=list)
    has_segments: bool = False
    fingerprint: str = ""

    @property
    def latest_quarter(self) -> date | None:
        ends = [r.period_end for r in self.rows if r.section == "quarters" and r.period_end]
        return max(ends) if ends else None


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _text(n: Node) -> str:
    return clean(n.text(separator=" "))


def _table(t: Node) -> tuple[list[str], list[tuple[str, list[str]]]]:
    heads = [_text(th) for th in t.css("thead th")] if t.css_first("thead") else []
    body = t.css_first("tbody") or t
    rows = []
    for tr in body.css("tr"):
        cells = tr.css("td")
        if cells:
            rows.append((_text(cells[0]).rstrip("+").strip(),
                         [_text(c) for c in cells[1:]]))
    return heads, rows


# --------------------------------------------------------------------------
# company page
# --------------------------------------------------------------------------
def parse_company(html: str, slug: str, consolidated: bool) -> Company:
    tree = HTMLParser(html)
    c = Company(slug=slug, consolidated=consolidated)

    info = tree.css_first("div#company-info")
    if info is not None:
        c.company_id = _int(info.attributes.get("data-company-id"))
        c.warehouse_id = _int(info.attributes.get("data-warehouse-id"))
        c.consolidated = info.attributes.get("data-consolidated") == "true"

    h1 = tree.css_first("h1")
    if h1 is not None:
        c.name = _text(h1)

    _header(tree, c)
    _profile(tree, c)
    _ratios(tree, c)

    for sec_id, section in SECTION_IDS.items():
        sec = tree.css_first(f"section#{sec_id}")
        if sec is None:
            continue
        table = sec.css_first("table.data-table")
        if table is None:
            continue
        heads, rows = _table(table)
        periods = heads[1:] if heads else []
        for metric, values in rows:
            if not metric or metric in LINK_ROWS:
                continue
            for i, raw in enumerate(values):
                if i >= len(periods) or not periods[i]:
                    continue
                end, ptype = period(periods[i])
                c.rows.append(Row(section, metric, periods[i], end, ptype,
                                  number(raw), raw))
        _source_links(table, section, periods, c)

    _growth(tree, c)
    _shareholding(tree, c)
    _documents(tree, c)

    c.schedules = sorted(set(re.findall(r"showSchedule\('([^']*)',\s*'([^']*)'", html)))
    c.has_segments = "showSegment(" in html
    c.fingerprint = _fingerprint(c)
    return c


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _header(tree: HTMLParser, c: Company) -> None:
    top = tree.css_first("div#top")
    if top is None:
        return
    box = top.css_first("div.font-size-18")
    if box is not None:
        spans = box.css("span")
        if spans:
            c.price = number(_text(spans[0]))
    for a in top.css("div.company-links a"):
        href = a.attributes.get("href", "") or ""
        if "bseindia.com" in href:
            m = re.search(r"/(\d{6})/?", href)
            if m:
                c.bse_code = m.group(1)
        elif "nseindia.com" in href:
            m = re.search(r"symbol=([A-Za-z0-9&-]+)", href)
            c.nse_code = m.group(1) if m else _text(a)
        elif href.startswith("http"):
            c.website = href


def _profile(tree: HTMLParser, c: Company) -> None:
    about = (tree.css_first("div.company-profile div.about p")
             or tree.css_first("div.company-profile p"))
    if about is not None:
        c.about = _text(about)
    by_title = {"Broad Sector": "broad_sector", "Sector": "sector",
                "Broad Industry": "broad_industry", "Industry": "industry"}
    for a in tree.css("a[href^='/market/']"):
        attr = by_title.get(a.attributes.get("title") or "")
        if attr and not getattr(c, attr):
            setattr(c, attr, _text(a))
            if attr == "industry":
                parts = [p for p in (a.attributes.get("href") or "").split("/") if p]
                c.industry_code = parts[-1] if parts else ""
    bench = tree.css_first("p#benchmarks")
    if bench is not None:
        for a in bench.css("a[href^='/company/']"):
            name = _text(a)
            if name:
                c.indices.append(((a.attributes.get("href") or "").strip("/").split("/")[-1], name))


def _ratios(tree: HTMLParser, c: Company) -> None:
    ul = tree.css_first("ul#top-ratios")
    if ul is None:
        return
    for li in ul.css("li"):
        nm = li.css_first("span.name")
        if nm is None:
            continue
        name = _text(nm)
        val = li.css_first("span.value") or li.css_first("span.nowrap")
        raw = _text(val) if val is not None else clean(_text(li)[len(name):])
        # "High / Low" packs two numbers into one cell
        if re.search(r"\d\s*/\s*", raw):
            parts = [p for p in raw.split("/") if number(p) is not None]
            if len(parts) == 2:
                c.ratios.append((f"{name} High", parts[0], number(parts[0])))
                c.ratios.append((f"{name} Low", parts[1], number(parts[1])))
                continue
        c.ratios.append((name, raw, number(raw)))


def _growth(tree: HTMLParser, c: Company) -> None:
    for t in tree.css("table.ranges-table"):
        th = t.css_first("th")
        title = _text(th) if th is not None else ""
        if not title:
            continue
        for tr in t.css("tr"):
            tds = tr.css("td")
            if len(tds) >= 2:
                c.growth.append((title, _text(tds[0]).rstrip(":"), number(_text(tds[1]))))


def _shareholding(tree: HTMLParser, c: Company) -> None:
    sec = tree.css_first("section#shareholding")
    if sec is None:
        return
    for tab, kind in (("quarterly-shp", "quarterly"), ("yearly-shp", "yearly")):
        div = sec.css_first(f"div#{tab}")
        if div is None:
            continue
        table = div.css_first("table.data-table")
        if table is None:
            continue
        heads, rows = _table(table)
        periods = heads[1:] if heads else []
        for category, values in rows:
            if not category:
                continue
            for i, raw in enumerate(values):
                if i >= len(periods) or not periods[i]:
                    continue
                end, _ = period(periods[i])
                c.shareholding.append((kind, category, periods[i], end, number(raw)))


def _documents(tree: HTMLParser, c: Company) -> None:
    sec = tree.css_first("section#documents")
    if sec is None:
        return
    seen = set()
    for block in sec.css("div.documents"):
        h3 = block.css_first("h3")
        kind = (_text(h3) or "other").lower().replace(" ", "_")
        for li in block.css("li"):
            tn = li.css_first("time")
            d = _iso(tn.attributes.get("datetime")) if tn is not None else None
            for a in li.css("a"):
                href = a.attributes.get("href") or ""
                if not href.startswith("http") or (kind, href) in seen:
                    continue
                seen.add((kind, href))
                title = _text(a)
                if tn is not None:
                    title = clean(title.replace(_text(tn), " ")).strip(" -")
                c.docs.append(Doc(kind, title, href, d))


def _source_links(table: Node, section: str, periods: list[str], c: Company) -> None:
    """The 'Raw PDF' row: the source filing URL for each reporting period."""
    body = table.css_first("tbody") or table
    for tr in body.css("tr"):
        cells = tr.css("td")
        if not cells or _text(cells[0]) not in LINK_ROWS:
            continue
        for i, td in enumerate(cells[1:]):
            a = td.css_first("a")
            if a is None or i >= len(periods):
                continue
            href = a.attributes.get("href") or ""
            end, _ = period(periods[i])
            c.docs.append(Doc(f"filing_{section}", periods[i],
                              href if href.startswith("http")
                              else "https://www.screener.in" + href, end))


def _iso(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        return None


def _fingerprint(c: Company) -> str:
    """Hash of what only changes when the company files something.

    Excludes the live price and the announcement feed, so a price tick does not
    masquerade as a new filing and trigger a pointless re-fetch.
    """
    h = hashlib.sha256()
    for r in c.rows:
        h.update(f"{r.section}|{r.metric}|{r.period_label}|{r.raw_value}".encode())
    for k, cat, lbl, _, v in c.shareholding:
        h.update(f"{k}|{cat}|{lbl}|{v}".encode())
    return h.hexdigest()


# --------------------------------------------------------------------------
# auxiliary endpoints
# --------------------------------------------------------------------------
def parse_schedule(payload: dict, section: str, parent: str) -> list[Row]:
    """{metric: {period_label: value}}, with presentation keys mixed in."""
    out: list[Row] = []
    if not isinstance(payload, dict):
        return out
    for metric, series in payload.items():
        if not isinstance(series, dict):
            continue
        for label, raw in series.items():
            # 'setAttributes' carries {'class': 'strong'} rather than a data point
            if label == "setAttributes" or not isinstance(raw, (str, int, float)):
                continue
            end, ptype = period(label)
            if ptype == "unknown":
                continue
            out.append(Row(section, metric, label, end, ptype,
                           number(raw), str(raw), parent))
    return out


def parse_investors(payload: dict, classification: str, period_kind: str
                    ) -> list[tuple[str, str, str, str, date | None, float | None]]:
    """Named holders: {'Life Insurance Corporation of India': {'Sep 2023': '15.22'}}."""
    out = []
    if not isinstance(payload, dict):
        return out
    for investor, series in payload.items():
        if not isinstance(series, dict):
            continue
        for label, raw in series.items():
            if not isinstance(raw, (str, int, float)):
                continue
            end, ptype = period(label)
            if ptype == "unknown":
                continue
            out.append((classification, period_kind, investor, label, end, number(raw)))
    return out


@dataclass
class SegmentResult:
    rows: list[tuple[str, str, str, date | None, float | None]]
    segments: list[str]
    premium_required: bool


def parse_segments(html: str, section: str) -> SegmentResult:
    """Segment-wise figures.

    The values are a premium feature: without a subscription screener returns the
    segment NAMES and metric names but substitutes "upgrade to premium" for every
    number. Detected here so the collector can stop spending two requests per
    company on data it cannot receive.
    """
    tree = HTMLParser(html)
    premium = PREMIUM_MARKER in html.lower()
    heads = [_text(th) for th in tree.css("thead th")]
    periods = [h for h in heads[1:] if h]

    rows, names = [], []
    for tbody in tree.css("tbody[data-segment-line]"):
        metric = tbody.attributes.get("data-segment-line") or ""
        labels = [_text(td) for td in tbody.css("table.no-margin td.text")]
        segment_names = [l for l in labels[1:] if l]
        for n in segment_names:
            if n not in names:
                names.append(n)
        if premium:
            continue
        value_cells = [td for td in tbody.css("tr > td") if td.css_first("table") is None]
        for idx, seg in enumerate(segment_names):
            for j, label in enumerate(periods):
                pos = idx * len(periods) + j
                if pos >= len(value_cells):
                    break
                end, _ = period(label)
                rows.append((metric, seg, label, end, number(_text(value_cells[pos]))))
    return SegmentResult(rows, names, premium)


def parse_chart(payload: dict) -> list[tuple[date, str, float | None]]:
    """Volume points carry a third element {'delivery': 65} -> its own metric."""
    out = []
    for ds in (payload or {}).get("datasets", []):
        metric = ds.get("metric") or ds.get("label") or "unknown"
        for pt in ds.get("values", []):
            if not pt:
                continue
            d = _iso(pt[0])
            if d is None:
                continue
            out.append((d, metric, number(pt[1]) if len(pt) > 1 else None))
            if len(pt) > 2 and isinstance(pt[2], dict):
                for k, v in pt[2].items():
                    out.append((d, k.capitalize() + "Pct", number(v)))
    return out


def parse_peers(html: str) -> list[dict]:
    tree = HTMLParser(html)
    table = tree.css_first("table.data-table")
    if table is None:
        return []
    heads, _ = _table(table)
    body = table.css_first("tbody") or table
    peers = []
    for tr in body.css("tr"):
        link = tr.css_first("a[href^='/company/']")
        if link is None:
            continue
        cells = [_text(td) for td in tr.css("td")]
        row = {"peer_slug": (link.attributes.get("href") or "").strip("/").split("/")[1],
               "peer_name": _text(link)}
        for i, h in enumerate(heads):
            if i < len(cells) and h and h not in ("S.No.", "Name"):
                row[h] = cells[i]
        peers.append(row)
    return peers


# Companies appear in two forms. Most have a ticker slug (/company/ITC/), but
# several hundred per sitemap page have no ticker and are addressed by numeric
# id (/company/id/112/) -- typically unlisted or delisted. Matching only the
# first form silently drops ~750 companies.
_SITEMAP_RE = re.compile(r"/company/((?:id/)?[^/]+)/(consolidated/)?$")


def parse_sitemap(xml: str) -> list[tuple[str, bool]]:
    """Company slugs from sitemap-companies.xml.

    The URLs are XML-escaped, so a ticker containing '&' arrives as
    "M&amp;M". Without unescaping, the fetch goes to /company/M&amp;M/ and
    returns a page with no company data -- which silently lost Mahindra &
    Mahindra, J&K Bank, M&M Financial, Amara Raja and 8 others.
    """
    out = []
    for loc in re.findall(r"<loc>([^<]+)</loc>", xml):
        m = _SITEMAP_RE.search(html.unescape(loc))
        if m:
            out.append((m.group(1), bool(m.group(2))))
    return out


# --------------------------------------------------------------------------
# Excel export (POST /user/company/export/{warehouseId}/)
# --------------------------------------------------------------------------
# The "Data Sheet" tab carries line items that appear NOWHERE else:
# absolute expense components (Raw Material Cost, Power and Fuel, Employee Cost,
# Selling and admin ...) where the schedules API only gives percentages, plus
# Receivables / Inventory / Cash & Bank / No. of Equity Shares / Dividend Amount.
# Section headers inside the sheet switch which statement the following rows
# belong to, and each section restates its own "Report Date" row.
EXPORT_SECTIONS = {
    "PROFIT & LOSS": "export_profit_loss",
    "Quarters": "export_quarters",
    "BALANCE SHEET": "export_balance_sheet",
    "CASH FLOW:": "export_cash_flow",
    "DERIVED:": "export_derived",
    "META": "export_meta",
}


def parse_export(content: bytes) -> tuple[list[Row], dict]:
    """xlsx bytes -> (statement rows, scalar meta).

    Returns ([], {}) rather than raising if the payload is not a workbook, so a
    company whose export is unavailable does not abort its collection.
    """
    import io as _io
    import zipfile

    if content[:2] != b"PK":
        return [], {}
    try:
        import openpyxl
    except ImportError:  # export parsing is optional
        return [], {}
    try:
        wb = openpyxl.load_workbook(_io.BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, Exception):
        return [], {}
    if "Data Sheet" not in wb.sheetnames:
        return [], {}

    rows: list[Row] = []
    meta: dict = {}
    section = "export_meta"
    periods: list[str] = []

    for raw in wb["Data Sheet"].iter_rows(values_only=True):
        cells = list(raw or [])
        if not cells or cells[0] is None:
            continue
        label = str(cells[0]).strip()
        values = cells[1:]

        if label in EXPORT_SECTIONS:
            section = EXPORT_SECTIONS[label]
            periods = []
            continue

        if label == "Report Date":
            periods = []
            for v in values:
                if v is None:
                    periods.append("")
                elif isinstance(v, datetime):
                    periods.append(v.date().isoformat())
                elif isinstance(v, date):
                    periods.append(v.isoformat())
                else:
                    periods.append(str(v).strip())
            continue

        if not periods:
            # scalar rows before the first Report Date (Face Value, Market Cap...)
            first = next((v for v in values if v is not None), None)
            if first is not None:
                meta[label] = first
            continue

        for i, v in enumerate(values):
            if i >= len(periods) or not periods[i] or v is None:
                continue
            end = _iso(periods[i])
            rows.append(Row(section, label, periods[i], end,
                            "period" if end else "unknown", number(v), str(v)))
    return rows, meta
