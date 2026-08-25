"""Adaptive rate control that LEARNS and REMEMBERS the site's ceiling.

Measured on 2026-08-21 across a 669-second run:

    throttled at 1.25, 1.22, 1.21 req/s   <- the ceiling is ~1.2, and stable
    backed off to 0.62, 0.61, 0.61
    average achieved: 0.75 req/s          <- a third of the throughput lost

The first version halved on every throttle and then climbed straight back into
the same wall, producing that sawtooth. Two fixes, both borrowed from TCP
congestion control:

  * REMEMBER the ceiling. The rate at which a 429 arrives is recorded, and the
    limiter then targets a safe fraction of it (default 85%) instead of probing
    blindly upward. Below target it climbs quickly; at target it holds.
  * BACK OFF PROPORTIONATELY, not brutally. Dropping to 0.6 when 1.0 was
    demonstrably fine wastes time. The new rate is derived from the learned
    ceiling, so recovery is immediate rather than a slow re-climb.

The ceiling is persisted between runs, so a second run starts near the right
speed instead of rediscovering it from 0.5 req/s. It is also re-probed
occasionally, so a ceiling that moves up is eventually found.

Expected effect on the numbers above: a steady ~1.0 req/s instead of a sawtooth
averaging 0.75 -- roughly 35% faster, with FEWER 429s, because the limiter stops
walking into the wall on purpose.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class AdaptiveLimiter:
    start_rate: float = 0.5
    min_rate: float = 0.15
    max_rate: float = 3.0          # hard ceiling; the learned one is usually lower
    increase_every: int = 20       # clean responses before a step up
    increase_step: float = 0.12
    cooldown_seconds: float = 8.0  # shorter: we no longer over-correct

    # Fraction of the learned ceiling to cruise at. 0.85 leaves headroom for
    # jitter in the server's own accounting without giving away much speed.
    safety: float = 0.85
    # After this many clean responses at the cruise rate, nudge past it once to
    # test whether the ceiling has moved up.
    reprobe_after: int = 400

    _rate: float = field(init=False)
    _ceiling: float | None = field(init=False, default=None)
    _tokens: float = field(init=False, default=1.0)
    _updated: float = field(init=False, default=0.0)
    _clean: int = field(init=False, default=0)
    _clean_at_target: int = field(init=False, default=0)
    _cooldown_until: float = field(init=False, default=0.0)
    _lock: asyncio.Lock = field(init=False, default_factory=asyncio.Lock)

    successes: int = field(init=False, default=0)
    throttles: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self._rate = max(self.min_rate, min(self.start_rate, self.max_rate))
        self._updated = time.monotonic()

    # -- learned state, persisted between runs ----------------------------
    def prime(self, ceiling: float | None) -> None:
        """Start from a previously learned ceiling instead of from scratch."""
        if not ceiling or ceiling <= 0:
            return
        self._ceiling = min(ceiling, self.max_rate)
        self._rate = max(self.min_rate, min(self._target(), self.max_rate))
        log.info("resuming at %.2f req/s (learned ceiling %.2f req/s from a "
                 "previous run)", self._rate, self._ceiling)

    @property
    def ceiling(self) -> float | None:
        return self._ceiling

    def _target(self) -> float:
        """The rate we want to cruise at."""
        if self._ceiling is None:
            return self.max_rate
        return max(self.min_rate, self._ceiling * self.safety)

    # -- pacing ------------------------------------------------------------
    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                if now < self._cooldown_until:
                    wait = self._cooldown_until - now
                else:
                    self._tokens = min(max(1.0, self._rate),
                                       self._tokens + (now - self._updated) * self._rate)
                    self._updated = now
                    if self._tokens >= 1.0:
                        self._tokens -= 1.0
                        return
                    wait = (1.0 - self._tokens) / self._rate
            await asyncio.sleep(min(wait, 5.0))

    # -- feedback ----------------------------------------------------------
    def on_success(self) -> None:
        self.successes += 1
        self._clean += 1
        target = self._target()

        if self._rate < target - 1e-9:
            # below cruise: climb, in steps proportional to the gap so recovery
            # after a backoff is quick rather than another slow re-climb
            if self._clean >= self.increase_every:
                self._clean = 0
                gap = target - self._rate
                step = max(self.increase_step, gap * 0.35)
                before = self._rate
                self._rate = min(target, self._rate + step)
                log.info("rate up: %.2f -> %.2f req/s (cruise %.2f, ceiling %s)",
                         before, self._rate, target,
                         f"{self._ceiling:.2f}" if self._ceiling else "unknown")
            return

        # at cruise: hold, and occasionally test whether the ceiling has risen
        self._clean_at_target += 1
        if self._ceiling is not None and self._clean_at_target >= self.reprobe_after:
            self._clean_at_target = 0
            before = self._rate
            self._ceiling = min(self.max_rate, self._ceiling + self.increase_step)
            self._rate = min(self.max_rate, self._target())
            log.info("re-probing ceiling: %.2f -> %.2f req/s after %d clean responses",
                     before, self._rate, self.reprobe_after)

    def on_throttle(self, retry_after: float | None = None) -> float:
        """A 429 / 5xx / timeout. Learn from it rather than just recoiling."""
        self.throttles += 1
        self._clean = 0
        self._clean_at_target = 0
        before = self._rate

        # The rate that produced this refusal IS the ceiling. Blend with any
        # earlier observation so one unlucky 429 does not permanently cripple us.
        observed = max(self.min_rate, self._rate)
        self._ceiling = observed if self._ceiling is None else min(
            self._ceiling * 0.7 + observed * 0.3, observed)

        # Drop below cruise so the queue drains, but nowhere near halving.
        self._rate = max(self.min_rate, self._target() * 0.8)
        pause = retry_after if retry_after else self.cooldown_seconds
        self._cooldown_until = time.monotonic() + pause
        log.warning("throttled at %.2f req/s -- ceiling now %.2f, dropping to "
                    "%.2f, pausing %.0fs (%d total)",
                    before, self._ceiling, self._rate, pause, self.throttles)
        return pause

    def on_error(self) -> None:
        """Connection-level failure: what an IP ban looks like from here."""
        self.on_throttle()

    @property
    def rate(self) -> float:
        return self._rate

    def snapshot(self) -> dict:
        return {"rate": self._rate, "ceiling": self._ceiling,
                "successes": self.successes, "throttles": self.throttles}
