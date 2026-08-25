"""HTTP session: login, cookie persistence, adaptive pacing, honest failures.

Design rules, each one a direct response to something that went wrong:

  * ONE session, reused across runs. Cookies are persisted to disk, so a second
    run does not log in again -- fewer requests and less that looks like abuse.
  * Every request goes through the AdaptiveLimiter. There is no unpaced path,
    because the IP ban that cost hours came from ad-hoc unpaced probing.
  * A 429 slows the whole client down, not just the calling task.
  * Connection-level failures are treated as throttling, never as something to
    retry harder. A retry storm against a banned IP is worse than useless.
  * A sustained run of failures aborts the run instead of grinding for hours.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .endpoints import BASE, ROBOTS_DISALLOW
from .ratelimit import AdaptiveLimiter

log = logging.getLogger(__name__)


class Blocked(RuntimeError):
    """screener.in has stopped answering this IP. Stop; do not retry harder."""


class LoginRequired(RuntimeError):
    """The response was the registration wall, so this endpoint needs a session."""


@dataclass
class Reply:
    url: str
    status: int
    content: bytes
    content_type: str

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    @property
    def is_register_wall(self) -> bool:
        """screener answers 200 with a "Register" page instead of 401/403.

        Without this check an auth-required endpoint looks like a success and
        silently stores an HTML login page as if it were data.
        """
        if "html" not in self.content_type or len(self.content) > 40_000:
            return False
        head = self.content[:3000].decode("utf-8", errors="replace")
        return "Register - Screener" in head or "/login/?next=" in head


class Client:
    def __init__(self, cfg):
        self.cfg = cfg
        # Concurrency is enforced by the semaphore below; the limiter governs
        # pace only, so it does not need to know about it.
        self.limiter = AdaptiveLimiter(
            start_rate=cfg.start_rate,
            min_rate=cfg.min_rate,
            max_rate=cfg.max_rate,
        )
        self.sem = asyncio.Semaphore(cfg.concurrency)
        self.cookie_path = Path(cfg.state_dir) / "cookies.json"
        self.stats = {"requests": 0, "bytes": 0, "throttled": 0, "failed": 0,
                      "login_walls": 0}
        self._client: httpx.AsyncClient | None = None
        self._consecutive_failures = 0
        self.authenticated = False

    # -- lifecycle ---------------------------------------------------------
    async def __aenter__(self) -> "Client":
        self._client = httpx.AsyncClient(
            base_url=BASE,
            http2=True,
            follow_redirects=True,
            timeout=httpx.Timeout(self.cfg.timeout, connect=self.cfg.connect_timeout),
            headers={
                "User-Agent": self.cfg.user_agent,
                "Accept-Language": "en-GB,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
            limits=httpx.Limits(max_connections=self.cfg.concurrency,
                                max_keepalive_connections=self.cfg.concurrency),
        )
        self._load_cookies()
        return self

    async def __aexit__(self, *exc) -> None:
        self._save_cookies()
        if self._client is not None:
            await self._client.aclose()

    def _load_cookies(self) -> None:
        """Restore cookies with their original domain and path.

        Setting them on a guessed domain (".screener.in") while the server sets
        the same name on "www.screener.in" produces two cookies of the same name,
        and httpx then raises CookieConflict on every read.
        """
        if not self.cookie_path.exists():
            return
        try:
            for c in json.loads(self.cookie_path.read_text()):
                self._client.cookies.set(c["name"], c["value"],
                                         domain=c.get("domain") or "www.screener.in",
                                         path=c.get("path") or "/")
            log.info("reusing saved session cookies")
        except Exception as exc:
            log.debug("could not load cookies: %s", exc)

    def _save_cookies(self) -> None:
        if self._client is None:
            return
        try:
            self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
            jar = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                   for c in self._client.cookies.jar]
            self.cookie_path.write_text(json.dumps(jar))
        except Exception as exc:
            log.debug("could not save cookies: %s", exc)

    def _cookie(self, name: str) -> str:
        """Read a cookie tolerantly.

        httpx raises CookieConflict when the same name exists on more than one
        domain, which happens routinely here (www.screener.in vs .screener.in).
        Prefer the host-specific one.
        """
        found = [c for c in self._client.cookies.jar if c.name == name]
        if not found:
            return ""
        for c in found:
            if c.domain and not c.domain.startswith("."):
                return c.value or ""
        return found[-1].value or ""

    # -- robots ------------------------------------------------------------
    def robots_allows(self, path: str) -> bool:
        parts = urlsplit(path)
        target = parts.path + (("?" + parts.query) if parts.query else "")
        for rule in ROBOTS_DISALLOW:
            if rule.startswith("?"):
                if rule in target:
                    return False
            elif target.startswith(rule):
                return False
        return True

    # -- the only way to make a request ------------------------------------
    async def get(self, path: str, *, retries: int = 3) -> Reply:
        assert self._client is not None
        last: Exception | None = None

        for attempt in range(retries + 1):
            await self.limiter.acquire()
            async with self.sem:
                try:
                    r = await self._client.get(path)
                except httpx.HTTPError as exc:
                    last = exc
                    self.stats["failed"] += 1
                    self._consecutive_failures += 1
                    self._check_blocked(exc)
                    self.limiter.on_error()
                    continue

            self.stats["requests"] += 1
            self.stats["bytes"] += len(r.content)

            if r.status_code == 429 or 500 <= r.status_code < 600:
                self.stats["throttled"] += 1
                self._consecutive_failures += 1
                self._check_blocked(RuntimeError(f"HTTP {r.status_code}"))
                self.limiter.on_throttle(_retry_after(r))
                last = RuntimeError(f"HTTP {r.status_code}")
                continue

            self._consecutive_failures = 0
            self.limiter.on_success()
            reply = Reply(path, r.status_code, r.content,
                          (r.headers.get("content-type") or "").split(";")[0])
            if reply.is_register_wall:
                self.stats["login_walls"] += 1
                raise LoginRequired(path)
            return reply

        raise RuntimeError(f"GET {path} failed after {retries + 1} attempts: {last}")

    async def post(self, path: str, data: dict, referer: str | None = None,
                   retries: int = 2) -> Reply:
        """POST through the same limiter and failure handling as GET.

        Needed for the Excel export: the page renders it as a <form method=post>
        with a formaction, so a GET to that URL just returns the company page --
        which is exactly what made the first probe look like the endpoint was
        unavailable.
        """
        assert self._client is not None
        payload = dict(data)
        payload.setdefault("csrfmiddlewaretoken", self._cookie("csrftoken"))
        headers = {"Referer": referer or BASE}
        last: Exception | None = None

        for attempt in range(retries + 1):
            await self.limiter.acquire()
            async with self.sem:
                try:
                    r = await self._client.post(path, data=payload, headers=headers)
                except httpx.HTTPError as exc:
                    last = exc
                    self.stats["failed"] += 1
                    self._consecutive_failures += 1
                    self._check_blocked(exc)
                    self.limiter.on_error()
                    continue
            self.stats["requests"] += 1
            self.stats["bytes"] += len(r.content)
            if r.status_code == 429 or 500 <= r.status_code < 600:
                self.stats["throttled"] += 1
                self._consecutive_failures += 1
                self._check_blocked(RuntimeError(f"HTTP {r.status_code}"))
                self.limiter.on_throttle(_retry_after(r))
                last = RuntimeError(f"HTTP {r.status_code}")
                continue
            self._consecutive_failures = 0
            self.limiter.on_success()
            reply = Reply(path, r.status_code, r.content,
                          (r.headers.get("content-type") or "").split(";")[0])
            if reply.is_register_wall:
                self.stats["login_walls"] += 1
                raise LoginRequired(path)
            return reply
        raise RuntimeError(f"POST {path} failed after {retries + 1} attempts: {last}")

    def _check_blocked(self, exc: Exception) -> None:
        if self._consecutive_failures >= self.cfg.abort_after_failures:
            raise Blocked(
                f"{self._consecutive_failures} consecutive failures (last: {exc}). "
                f"screener.in has most likely stopped answering this IP. "
                f"Stopping -- all completed work is saved, so re-running resumes. "
                f"Wait an hour before trying again, and do not reload the site "
                f"in a browser meanwhile (it extends the block)."
            )

    # -- auth --------------------------------------------------------------
    async def ensure_login(self) -> bool:
        """Log in only if the saved session is not already valid."""
        assert self._client is not None
        if not (self.cfg.email and self.cfg.password):
            log.info("no credentials set -- running anonymously "
                     "(12 years of history, no export endpoint)")
            return False

        if await self._session_valid():
            log.info("saved session is still valid -- no login request needed")
            self.authenticated = True
            return True

        await self.limiter.acquire()
        page = await self._client.get("/login/")
        token = self._cookie("csrftoken")
        if not token:
            m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
            token = m.group(1) if m else ""

        await self.limiter.acquire()
        resp = await self._client.post(
            "/login/",
            data={"csrfmiddlewaretoken": token, "username": self.cfg.email,
                  "password": self.cfg.password, "next": "/dash/"},
            headers={"Referer": BASE + "/login/"},
        )
        self.authenticated = "/logout/" in resp.text or "/dash/" in str(resp.url)
        if self.authenticated:
            self._save_cookies()
            log.info("logged in as %s", self.cfg.email)
        else:
            log.error("login FAILED -- check SCREENER_EMAIL / SCREENER_PASSWORD")
        return self.authenticated

    async def _session_valid(self) -> bool:
        if not self._cookie("sessionid"):
            return False
        try:
            await self.limiter.acquire()
            r = await self._client.get("/dash/")
            return "/logout/" in r.text
        except Exception:
            return False


def _retry_after(r: httpx.Response) -> float | None:
    v = r.headers.get("Retry-After")
    if not v:
        return None
    try:
        return min(300.0, float(v))
    except ValueError:
        return None
