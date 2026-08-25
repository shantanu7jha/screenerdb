"""Settings. Secrets come from the environment; everything else from config.yaml."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    # -- storage ----------------------------------------------------------
    db_path: str = "data/screener.duckdb"
    # Set to a MotherDuck database name to run against the cloud instead of
    # a local file. The token comes from MOTHERDUCK_TOKEN, never config.yaml.
    motherduck: str | None = None
    state_dir: str = "data/state"
    raw_dir: str = "data/raw"
    keep_raw: bool = True

    # -- identity ---------------------------------------------------------
    user_agent: str = ("screener-analytics/2.0 (personal research; "
                       "contact: you@example.com)")

    # -- pacing (see ratelimit.py for why these numbers) -------------------
    start_rate: float = 0.5      # req/s at the start of a run
    min_rate: float = 0.15
    max_rate: float = 2.5        # measured: 3.0 req/s produced 429s
    concurrency: int = 3
    timeout: float = 30.0
    connect_timeout: float = 10.0
    abort_after_failures: int = 12

    # -- scope ------------------------------------------------------------
    consolidated: bool = True
    standalone: bool = False     # doubles the run; off by default
    collect_schedules: bool = True
    collect_segments: bool = True
    collect_investors: bool = True
    # 'government' and 'public' return {} even for large companies, so
    # they are not worth a request each. Add them back here if wanted.
    investor_classifications: tuple = (
        "promoters", "foreign_institutions", "domestic_institutions")
    collect_export: bool = True   # POST xlsx; needs a logged-in session
    collect_peers: bool = True
    collect_prices: bool = True
    price_days_initial: int = 10000
    price_days_pad: int = 5      # re-request a few extra days for revisions

    # -- limits -----------------------------------------------------------
    max_requests_per_run: int = 0   # 0 = unlimited

    # -- auth (env only) --------------------------------------------------
    email: str | None = field(default=None)
    password: str | None = field(default=None)

    def ensure_motherduck_env(self) -> bool:
        """DuckDB's motherduck extension reads MOTHERDUCK_TOKEN from the env.

        Copy it out of the credential store into the environment just before
        connecting, so a stored token works exactly like an exported one.
        """
        if not self.motherduck:
            return False
        token = load_motherduck_token()
        if token:
            os.environ["MOTHERDUCK_TOKEN"] = token
            return True
        return False

    @property
    def db_uri(self) -> str:
        """Where the warehouse lives: a MotherDuck database or a local file.

        MotherDuck matters for scheduled runs -- a GitHub Actions job has no
        persistent disk, so without it every run would have to download and
        re-upload a 1.5 GB file.
        """
        if self.motherduck:
            return f"md:{self.motherduck}"
        return str(self.path("db_path"))

    @property
    def is_cloud(self) -> bool:
        return bool(self.motherduck)

    def path(self, attr: str) -> Path:
        p = Path(getattr(self, attr))
        return p if p.is_absolute() else ROOT / p


KEYRING_SERVICE = "screenerdb:screener.in"
_EMAIL_KEY = "__email__"


def load_credentials() -> tuple[str | None, str | None]:
    """Credentials, in order of preference.

    1. SCREENER_EMAIL / SCREENER_PASSWORD environment variables
    2. Windows Credential Manager (via keyring)

    They are deliberately never read from config.yaml -- that file is meant to be
    readable, shareable and diffable, and a password in it would leak the first
    time it was pasted or committed.
    """
    email = os.environ.get("SCREENER_EMAIL")
    password = os.environ.get("SCREENER_PASSWORD")
    if email and password:
        return email, password
    try:
        import keyring
    except ImportError:
        return email, password
    try:
        stored_email = email or keyring.get_password(KEYRING_SERVICE, _EMAIL_KEY)
        if not stored_email:
            return email, password
        return stored_email, password or keyring.get_password(KEYRING_SERVICE, stored_email)
    except Exception:
        return email, password


def load_motherduck_token() -> str | None:
    """MOTHERDUCK_TOKEN from the environment, else Windows Credential Manager.

    The environment wins so GitHub Actions (which injects it as a Secret) needs
    no local state, while on your own machine it is stored once and forgotten.
    """
    token = os.environ.get("MOTHERDUCK_TOKEN")
    if token:
        return token
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, "__motherduck__")
    except Exception:
        return None


def save_motherduck_token(token: str) -> None:
    import keyring
    keyring.set_password(KEYRING_SERVICE, "__motherduck__", token)


def save_credentials(email: str, password: str) -> None:
    import keyring
    keyring.set_password(KEYRING_SERVICE, _EMAIL_KEY, email)
    keyring.set_password(KEYRING_SERVICE, email, password)


def clear_credentials() -> None:
    import keyring
    email = keyring.get_password(KEYRING_SERVICE, _EMAIL_KEY)
    for key in filter(None, [email, _EMAIL_KEY]):
        try:
            keyring.delete_password(KEYRING_SERVICE, key)
        except Exception:
            pass


def load(path: str | Path | None = None) -> Config:
    src = Path(path) if path else ROOT / "config.yaml"
    raw = {}
    if src.exists():
        raw = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
        # flatten one level of grouping so the yaml can stay readable
        flat = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                flat.update(v)
            else:
                flat[k] = v
        raw = flat

    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known - {"email", "password"}
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")

    cfg = Config(**{k: v for k, v in raw.items() if k in known
                    and k not in ("email", "password")})
    cfg.email, cfg.password = load_credentials()
    cfg.motherduck = os.environ.get("MOTHERDUCK_DATABASE") or cfg.motherduck

    for d in (cfg.path("state_dir"), cfg.path("raw_dir")):
        d.mkdir(parents=True, exist_ok=True)
    cfg.path("db_path").parent.mkdir(parents=True, exist_ok=True)
    return cfg
