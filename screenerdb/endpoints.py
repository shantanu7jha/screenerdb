"""screener.in's endpoint map, and what each one actually costs and yields.

Extracted from screener's own bundle (getUrls() in
https://cdn-static.screener.in/js/utils.0147599e8f13.js) and verified live on
2026-08-21. The `auth` and `verified` fields are observations, not guesses:
anything marked auth=True returned the 18 KB "Register - Screener" wall when
requested anonymously.

Note companyId and warehouseId are DIFFERENT numbers and are not
interchangeable. Both appear on the company page as data-company-id and
data-warehouse-id. peers/quick_ratios/export take the warehouse id; schedules,
chart, segments and investors take the company id.
"""
from __future__ import annotations

from dataclasses import dataclass

BASE = "https://www.screener.in"


@dataclass(frozen=True)
class Endpoint:
    name: str
    template: str
    auth: bool          # requires a logged-in session
    verified: bool      # confirmed live, 2026-08-21
    yields: str         # what one request returns

    def url(self, **kw) -> str:
        return self.template.format(**kw)


ENDPOINTS = {
    # -- enumeration ------------------------------------------------------
    "sitemap": Endpoint(
        "sitemap", "/sitemap-companies.xml", False, True,
        "up to 4,000 company slugs (3 pages total = 8,001 companies)"),
    "sitemap_page": Endpoint(
        "sitemap_page", "/sitemap-companies.xml?p={page}", False, True,
        "up to 4,000 company slugs"),
    # /screen/raw/ 302s to a registration wall when anonymous. With a session it
    # paginates ~25 companies per request and can carry custom ratio columns --
    # by far the highest data-per-request path for current-value ratios.
    "screen": Endpoint(
        "screen", "/screen/raw/?sort=&order=&source=&query={query}&page={page}",
        True, False, "~25 companies x N ratio columns per request"),

    # -- per company, no auth needed --------------------------------------
    "company": Endpoint(
        "company", "/company/{slug}/", False, True,
        "statements (12y), shareholding, growth, documents, taxonomy, indices"),
    "company_consolidated": Endpoint(
        "company_consolidated", "/company/{slug}/consolidated/", False, True,
        "same, consolidated variant"),
    "schedules": Endpoint(
        "schedules",
        "/api/company/{company_id}/schedules/"
        "?parent={parent}&section={section}&consolidated={consolidated}",
        False, True, "one expandable '+' sub-line-item group"),
    "chart": Endpoint(
        "chart",
        "/api/company/{company_id}/chart/?q={metrics}&days={days}&consolidated=true",
        False, True, "daily close, volume, delivery %, DMA50, DMA200"),
    "peers": Endpoint(
        "peers", "/api/company/{warehouse_id}/peers/", False, True,
        "peer comparison table"),
    # Segment-wise revenue by business line -- not collected by v1 at all.
    "segments": Endpoint(
        "segments", "/api/segments/{company_id}/{section}/1/", False, True,
        "segment-wise Sales/results by business line"),
    # NAMED institutional holders with per-quarter percentages, e.g.
    # "Life Insurance Corporation of India": {"Sep 2023": "15.22", ...}
    "investors": Endpoint(
        "investors", "/api/3/{company_id}/investors/{classification}/{period}/",
        False, True, "named shareholders + % per period"),

    # -- per company, auth required ---------------------------------------
    # THE lever: one request for a company's whole data sheet, versus
    # 1 page + up to 15 schedule calls to assemble the same thing.
    "export": Endpoint(
        "export", "/user/company/export/{warehouse_id}/", True, True,
        "whole company as xlsx (full history, all statements)"),
    "quick_ratios": Endpoint(
        "quick_ratios", "/api/company/{warehouse_id}/quick_ratios/", True, True,
        "extra header ratios"),
    "compare": Endpoint(
        "compare", "/company/compare/?codes={codes}", True, True,
        "multiple companies in one request"),
    "fii": Endpoint("fii", "/api/fii/", True, True, "FII investment data"),

    # -- reference --------------------------------------------------------
    "ratio_gallery": Endpoint(
        "ratio_gallery", "/ratios/gallery/", False, True,
        "master list of every ratio screener computes (144 KB)"),
    "hs_search": Endpoint(
        "hs_search", "/api/hs/search/?q={q}", False, True,
        "commodity / HS-code lookup"),
    "hs_data": Endpoint(
        "hs_data", "/api/hs/{hs_code}/data/", False, False,
        "import/export trade data for an HS code"),
}

# Values lifted from the real onclick handlers on the company page.
INVESTOR_CLASSIFICATIONS = (
    "promoters", "foreign_institutions", "domestic_institutions",
    "government", "public",
)
INVESTOR_PERIODS = ("quarterly", "yearly")
SEGMENT_SECTIONS = ("profit-loss", "quarters")
CHART_METRICS = "Price-DMA50-DMA200-Volume"

# robots.txt, checked 2026-08-21. Disallows every URL containing these.
ROBOTS_DISALLOW = ("/user/", "?q=", "?sort=", "?limit=", "?page=",
                   "/company/source/quarter/")


def url(name: str, **kw) -> str:
    return ENDPOINTS[name].url(**kw)
