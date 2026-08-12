from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import logging
import msvcrt
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.support.ui import WebDriverWait


BASE_URL = "https://www.frenkit.es"
LOGIN_URL = BASE_URL + "/en/acceso-de-usuarios"
CATALOG_PATH = "/es/catalogo/catalogo-online/eu"
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"
DEFAULT_FIREFOX_PROFILE = PROJECT_DIR / "firefox_profile"
DEFAULT_FIREFOX_BINARY = Path(os.environ.get("FIREFOX_BINARY", "firefox"))
DEFAULT_OUTPUT_DIR = PROJECT_DIR / "output"
DEFAULT_PROTECTION_DIR = DEFAULT_OUTPUT_DIR / "protection"
DEFAULT_PROXY_FILE = PROJECT_DIR / "proxies.txt"
DEFAULT_RESERVE_PROXY_FILE = PROJECT_DIR / "proxies.reserve.txt"
DEFAULT_STATE_PATH = DEFAULT_OUTPUT_DIR / "frenkit_state.sqlite3"
DEFAULT_PROXY_HEALTH_PATH = DEFAULT_OUTPUT_DIR / "frenkit_proxy_health.sqlite3"
DEFAULT_ARTICLES_PATH = DEFAULT_OUTPUT_DIR / "frenkit_discovered_articles.json"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0 Safari/537.36"
)
DEFAULT_SEEDS = [
    "810001",
    "808018",
    "738099",
    "120015",
    "119084",
    "901220",
    "240027",
    "810072",
    "251107",
    "674004",
    "115001",
]
LOG = logging.getLogger("frenkit")
ACTIVE_STATUS_BAR: "ConsoleStatusBar | None" = None


class RetryableFetchError(RuntimeError):
    pass


class RateLimitError(RetryableFetchError):
    pass


class PermanentProxyError(RuntimeError):
    pass


class DomainBlockedError(PermanentProxyError):
    pass


class ProxyPoolUnavailableError(RuntimeError):
    pass


class ProxyPoolCoolingDownError(ProxyPoolUnavailableError):
    def __init__(self, retry_after: float, message: str) -> None:
        super().__init__(message)
        self.retry_after = max(1.0, retry_after)


class ProtectionPageDetected(ProxyPoolUnavailableError):
    def __init__(
        self,
        message: str,
        html_path: Path,
        screenshot_path: Path,
        metadata_path: Path,
    ) -> None:
        super().__init__(message)
        self.html_path = html_path
        self.screenshot_path = screenshot_path
        self.metadata_path = metadata_path


class SingleInstanceLock:
    """Не позволяет случайно запустить два парсера и удвоить нагрузку."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> "SingleInstanceLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+", encoding="utf-8")
        self.handle.seek(0, 2)
        if self.handle.tell() == 0:
            self.handle.write(" ")
            self.handle.flush()
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise RuntimeError(
                "Парсер Frenkit уже запущен. Второй экземпляр остановлен для безопасности."
            ) from exc
        self.handle.seek(0)
        self.handle.write(f"{os.getpid():<20}")
        self.handle.flush()
        return self

    def __exit__(self, *_: object) -> None:
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None


@dataclass(slots=True, frozen=True)
class Proxy:
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def authenticated_url(self) -> str:
        if not self.username:
            return self.url
        username = quote(self.username, safe="")
        password = quote(self.password, safe="")
        return f"http://{username}:{password}@{self.host}:{self.port}"

    @property
    def headers(self) -> dict[str, str]:
        if not self.username:
            return {}
        credentials = base64.b64encode(
            f"{self.username}:{self.password}".encode("utf-8")
        ).decode("ascii")
        return {
            "Proxy-Authorization": f"Basic {credentials}"
        }

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"


DIRECT_PROXY_HEALTH = Proxy("DIRECT", 0)


@dataclass(slots=True)
class Application:
    diameter: str = ""
    version: str = ""
    brand: str = ""
    model: str = ""
    type: str = ""
    date: str = ""
    notes: str = ""


@dataclass(slots=True)
class Product:
    article: str
    name: str
    characteristics: dict[str, str] = field(default_factory=dict)
    image_urls: list[str] = field(default_factory=list)
    applications: list[Application] = field(default_factory=list)
    related_articles: list[str] = field(default_factory=list)
    price: str = ""
    currency: str = ""
    product_url: str = ""
    source_url: str = BASE_URL


@dataclass(slots=True)
class ProxyState:
    proxy: Proxy | None
    session: requests.Session
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_request_at: float = 0.0
    failures: int = 0
    quarantine_until: float = 0.0
    rate_limit_streak: int = 0
    successful_requests: int = 0
    disabled: bool = False
    disabled_reason: str = ""

    @property
    def label(self) -> str:
        return self.proxy.label if self.proxy else "DIRECT"


def proxy_subnet(proxy: Proxy) -> str:
    try:
        address = ipaddress.ip_address(proxy.host)
    except ValueError:
        return proxy.host
    prefix = 24 if address.version == 4 else 64
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load_env_credentials(path: Path) -> tuple[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.lower().startswith("export "):
                line = line[7:].lstrip()
            key, value = line.split("=", 1)
            value = value.strip()
            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in {"'", '"'}
            ):
                value = value[1:-1]
            values[key.strip().casefold()] = value
    return values.get("email", ""), values.get("password", "")


def safe_artifact_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:80] or "page"


def reserve_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class CrawlStore:
    def __init__(self, path: Path, reset_in_progress: bool = True) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.connection = sqlite3.connect(path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS articles (
                article TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                priority INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                discovered_from TEXT NOT NULL DEFAULT '',
                discovered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                data_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_articles_queue
                ON articles(status, priority DESC, attempts, discovered_at, article);
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.connection.commit()
        if reset_in_progress:
            self.reset_in_progress()

    def close(self) -> None:
        self.connection.close()

    def reset_in_progress(self) -> int:
        cursor = self.connection.execute(
            """
            UPDATE articles
            SET status='pending', updated_at=?
            WHERE status='in_progress'
            """,
            (utc_now(),),
        )
        self.connection.commit()
        return cursor.rowcount

    def add_articles(
        self,
        articles: Iterable[str],
        discovered_from: str,
        priority: int = 0,
    ) -> int:
        now = utc_now()
        rows: list[tuple[str, str, int, str, str, str]] = []
        seen: set[str] = set()
        for raw_article in articles:
            article = clean_text(raw_article)
            if not article or article in seen:
                continue
            seen.add(article)
            rows.append(
                (
                    article,
                    article_url(article),
                    priority,
                    discovered_from,
                    now,
                    now,
                )
            )
        before = self.connection.total_changes
        self.connection.executemany(
            """
            INSERT OR IGNORE INTO articles(
                article, url, priority, discovered_from, discovered_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.connection.commit()
        return self.connection.total_changes - before

    def import_products(self, products: Iterable[Product], source: str) -> int:
        now = utc_now()
        before = self.connection.total_changes
        for product in products:
            self.connection.execute(
                """
                INSERT INTO articles(
                    article, url, status, priority, attempts, error,
                    discovered_from, discovered_at, updated_at, data_json
                ) VALUES (?, ?, 'done', 100, 1, '', ?, ?, ?, ?)
                ON CONFLICT(article) DO UPDATE SET
                    url=excluded.url,
                    status='done',
                    error='',
                    updated_at=excluded.updated_at,
                    data_json=excluded.data_json
                """,
                (
                    product.article,
                    product.product_url or article_url(product.article),
                    source,
                    now,
                    now,
                    json.dumps(asdict(product), ensure_ascii=False),
                ),
            )
            self.add_articles(
                product.related_articles,
                discovered_from=f"related:{product.article}",
                priority=50,
            )
        self.connection.commit()
        return self.connection.total_changes - before

    def claim_next(
        self,
        max_attempts: int,
        limit: int,
    ) -> tuple[str, str] | None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            counts = {
                row["status"]: row["count"]
                for row in self.connection.execute(
                    "SELECT status, COUNT(*) AS count FROM articles GROUP BY status"
                )
            }
            done = counts.get("done", 0)
            in_progress = counts.get("in_progress", 0)
            if limit and (done >= limit or done + in_progress >= limit):
                self.connection.commit()
                return None
            row = self.connection.execute(
                """
                SELECT article, url
                FROM articles
                WHERE status='pending' AND attempts < ?
                ORDER BY priority DESC, discovered_at, article
                LIMIT 1
                """,
                (max_attempts,),
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            self.connection.execute(
                """
                UPDATE articles
                SET status='in_progress', attempts=attempts+1, updated_at=?
                WHERE article=?
                """,
                (utc_now(), row["article"]),
            )
            self.connection.commit()
            return row["article"], row["url"]
        except Exception:
            self.connection.rollback()
            raise

    def complete(self, product: Product) -> int:
        now = utc_now()
        self.connection.execute(
            """
            INSERT INTO articles(
                article, url, status, priority, attempts, error,
                discovered_from, discovered_at, updated_at, data_json
            ) VALUES (?, ?, 'done', 100, 1, '', 'parsed', ?, ?, ?)
            ON CONFLICT(article) DO UPDATE SET
                url=excluded.url,
                status='done',
                error='',
                updated_at=excluded.updated_at,
                data_json=excluded.data_json
            """,
            (
                product.article,
                product.product_url,
                now,
                now,
                json.dumps(asdict(product), ensure_ascii=False),
            ),
        )
        added = self.add_articles(
            product.related_articles,
            discovered_from=f"related:{product.article}",
            priority=50,
        )
        self.connection.commit()
        return added

    def fail(
        self,
        article: str,
        error: str,
        max_attempts: int,
        retryable: bool = True,
        missing: bool = False,
    ) -> None:
        row = self.connection.execute(
            "SELECT attempts FROM articles WHERE article=?",
            (article,),
        ).fetchone()
        attempts = int(row["attempts"]) if row else max_attempts
        if missing:
            status = "missing"
        elif retryable and attempts < max_attempts:
            status = "pending"
        else:
            status = "failed"
        self.connection.execute(
            """
            UPDATE articles
            SET status=?, error=?, updated_at=?
            WHERE article=?
            """,
            (status, clean_text(error)[:1000], utc_now(), article),
        )
        self.connection.commit()

    def defer(self, article: str, error: str) -> None:
        self.connection.execute(
            """
            UPDATE articles
            SET status='pending',
                attempts=CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                error=?,
                updated_at=?
            WHERE article=?
            """,
            (clean_text(error)[:1000], utc_now(), article),
        )
        self.connection.commit()

    def status_counts(self) -> dict[str, int]:
        return {
            row["status"]: row["count"]
            for row in self.connection.execute(
                "SELECT status, COUNT(*) AS count FROM articles GROUP BY status"
            )
        }

    def claimable_count(self, max_attempts: int) -> int:
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM articles
            WHERE status='pending' AND attempts < ?
            """,
            (max_attempts,),
        ).fetchone()
        return int(row["count"])

    def iter_products(self, limit: int = 0) -> Iterable[Product]:
        query = (
            "SELECT data_json FROM articles "
            "WHERE status='done' AND data_json IS NOT NULL ORDER BY article"
        )
        params: tuple[int, ...] = ()
        if limit:
            query += " LIMIT ?"
            params = (limit,)
        for row in self.connection.execute(query, params):
            item = json.loads(row["data_json"])
            applications = [Application(**app) for app in item.pop("applications", [])]
            yield Product(applications=applications, **item)

    def iter_done_targets(self) -> Iterable[tuple[str, str]]:
        for row in self.connection.execute(
            """
            SELECT article, url
            FROM articles
            WHERE status='done' AND data_json IS NOT NULL
            ORDER BY article
            """
        ):
            yield str(row["article"]), str(row["url"])

    def iter_articles(self) -> Iterable[dict[str, object]]:
        for row in self.connection.execute(
            """
            SELECT article, url, status, attempts, error, discovered_from, updated_at
            FROM articles
            ORDER BY article
            """
        ):
            yield dict(row)


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    total = int(round(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}д {hours:02d}ч"
    if hours:
        return f"{hours}ч {minutes:02d}м"
    if minutes:
        return f"{minutes}м {secs:02d}с"
    return f"{secs}с"


class ConsoleStatusBar:
    """Однострочный синхронный прогресс для ручного запуска в терминале."""

    def __init__(
        self,
        store: CrawlStore,
        channel: str,
        enabled: bool,
    ) -> None:
        self.store = store
        self.channel = channel
        self.enabled = enabled
        self.started_at = time.monotonic()
        self.initial_counts = store.status_counts()
        self.phase = "запуск"
        self.article = "—"
        self.wait_seconds: float | None = None
        self.protection = "нет"
        self._last_width = 0
        self._lock = threading.RLock()

    def __enter__(self) -> "ConsoleStatusBar":
        global ACTIVE_STATUS_BAR
        if self.enabled:
            ACTIVE_STATUS_BAR = self
            self.redraw()
        return self

    def __exit__(self, *_: object) -> None:
        global ACTIVE_STATUS_BAR
        if self.enabled:
            self.clear()
            sys.stdout.write("\n")
            sys.stdout.flush()
        if ACTIVE_STATUS_BAR is self:
            ACTIVE_STATUS_BAR = None

    @staticmethod
    def _terminal_count(counts: dict[str, int]) -> int:
        return (
            counts.get("done", 0)
            + counts.get("missing", 0)
            + counts.get("failed", 0)
        )

    def update(
        self,
        phase: str,
        article: str = "",
        wait_seconds: float | None = None,
        protection: str | None = None,
    ) -> None:
        with self._lock:
            self.phase = phase
            if article:
                self.article = article
            self.wait_seconds = wait_seconds
            if protection is not None:
                self.protection = protection
            self.redraw()

    def network_update(
        self,
        phase: str,
        url: str,
        wait_seconds: float | None,
    ) -> None:
        article = clean_text(urlsplit(url).path.rsplit("/", 1)[-1])
        self.update(phase, article=article, wait_seconds=wait_seconds)

    def render(self) -> str:
        counts = self.store.status_counts()
        done = counts.get("done", 0)
        pending = counts.get("pending", 0)
        missing = counts.get("missing", 0)
        failed = counts.get("failed", 0)
        in_progress = counts.get("in_progress", 0)
        total = max(1, sum(counts.values()))
        terminal = self._terminal_count(counts)
        progress = min(1.0, terminal / total)
        bar_width = 20
        filled = min(bar_width, int(progress * bar_width))
        bar = "█" * filled + "░" * (bar_width - filled)

        elapsed = max(0.001, time.monotonic() - self.started_at)
        resolved_this_run = max(
            0,
            terminal - self._terminal_count(self.initial_counts),
        )
        speed_per_minute = resolved_this_run / elapsed * 60.0
        remaining = pending + in_progress
        eta_seconds = (
            remaining / (speed_per_minute / 60.0)
            if speed_per_minute > 0
            else None
        )
        wait = (
            f" | ожидание {format_duration(self.wait_seconds)}"
            if self.wait_seconds is not None and self.wait_seconds > 0
            else ""
        )
        return (
            f"[{bar}] {progress * 100:5.1f}%"
            f" | done {done} | pending {pending} | missing {missing}"
            f" | failed {failed} | active {in_progress}"
            f" | run {resolved_this_run} | {speed_per_minute:.2f}/мин"
            f" | ETA {format_duration(eta_seconds)}"
            f" | {self.channel} | {self.phase} | арт. {self.article}"
            f"{wait} | защита {self.protection}"
        )

    def clear(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            sys.stdout.write("\r" + (" " * self._last_width) + "\r")
            sys.stdout.flush()

    def redraw(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            text = self.render()
            padding = " " * max(0, self._last_width - len(text))
            sys.stdout.write("\r" + text + padding)
            sys.stdout.flush()
            self._last_width = len(text)


class StatusAwareConsoleHandler(logging.StreamHandler):
    """Не даёт обычным логам перемешиваться с живой строкой прогресса."""

    def emit(self, record: logging.LogRecord) -> None:
        status_bar = ACTIVE_STATUS_BAR
        if status_bar is not None:
            status_bar.clear()
        super().emit(record)
        if status_bar is not None:
            status_bar.redraw()


class ProxyHealthStore:
    """Долговременная репутация IP без сохранения логинов и паролей."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.connection = sqlite3.connect(path, timeout=30)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS proxy_health (
                label TEXT PRIMARY KEY,
                subnet TEXT NOT NULL,
                status TEXT NOT NULL,
                failures INTEGER NOT NULL DEFAULT 0,
                blocked_until REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                checked_at TEXT NOT NULL
            )
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def blocked(self, proxy: Proxy) -> tuple[bool, float, str]:
        row = self.connection.execute(
            """
            SELECT blocked_until, last_error
            FROM proxy_health
            WHERE label=?
               OR (subnet=? AND status='domain_blocked')
            ORDER BY blocked_until DESC
            LIMIT 1
            """,
            (proxy.label, proxy_subnet(proxy)),
        ).fetchone()
        if row is None:
            return False, 0.0, ""
        blocked_until = float(row[0])
        return blocked_until > time.time(), blocked_until, str(row[1])

    def record(
        self,
        proxy: Proxy,
        status: str,
        error: str = "",
        cooldown_seconds: int = 0,
    ) -> None:
        blocked_until = time.time() + max(0, cooldown_seconds)
        failure_increment = 0 if status == "ok" else 1
        self.connection.execute(
            """
            INSERT INTO proxy_health(
                label, subnet, status, failures, blocked_until, last_error, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(label) DO UPDATE SET
                subnet=excluded.subnet,
                status=excluded.status,
                failures=CASE
                    WHEN excluded.status='ok' THEN 0
                    ELSE proxy_health.failures + 1
                END,
                blocked_until=excluded.blocked_until,
                last_error=excluded.last_error,
                checked_at=excluded.checked_at
            """,
            (
                proxy.label,
                proxy_subnet(proxy),
                status,
                failure_increment,
                blocked_until,
                clean_text(error)[:500],
                utc_now(),
            ),
        )
        self.connection.commit()

    def block_subnet(
        self,
        source: Proxy,
        proxies: Iterable[Proxy],
        error: str,
        cooldown_seconds: int,
    ) -> None:
        subnet = proxy_subnet(source)
        for proxy in proxies:
            if proxy_subnet(proxy) == subnet:
                self.record(
                    proxy,
                    status="domain_blocked",
                    error=error,
                    cooldown_seconds=cooldown_seconds,
                )

    def next_available_seconds(
        self,
        proxies: Iterable[Proxy],
        include_direct: bool,
    ) -> float:
        waits: list[float] = []
        channels = list(proxies)
        if include_direct:
            channels.append(DIRECT_PROXY_HEALTH)
        now = time.time()
        for proxy in channels:
            is_blocked, blocked_until, _ = self.blocked(proxy)
            if not is_blocked:
                return 0.0
            waits.append(max(1.0, blocked_until - now))
        return min(waits) if waits else 300.0


def select_safe_proxy_candidates(
    proxies: Iterable[Proxy],
    health: ProxyHealthStore,
    max_per_subnet: int,
) -> tuple[list[Proxy], list[tuple[Proxy, float, str]]]:
    selected: list[Proxy] = []
    skipped: list[tuple[Proxy, float, str]] = []
    subnet_counts: dict[str, int] = {}
    for proxy in proxies:
        is_blocked, blocked_until, reason = health.blocked(proxy)
        if is_blocked:
            skipped.append((proxy, blocked_until, reason))
            continue
        subnet = proxy_subnet(proxy)
        count = subnet_counts.get(subnet, 0)
        if count >= max(1, max_per_subnet):
            continue
        subnet_counts[subnet] = count + 1
        selected.append(proxy)
    return selected, skipped

def clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def canonical_url(value: str) -> str:
    split = urlsplit(urljoin(BASE_URL, value))
    return urlunsplit((split.scheme.lower(), split.netloc.lower(), split.path.rstrip("/"), "", ""))


def article_url(article: str) -> str:
    return f"{BASE_URL}{CATALOG_PATH}/{article}"


def load_proxies(path: Path) -> list[Proxy]:
    if not path.is_file():
        raise FileNotFoundError(f"Файл прокси не найден: {path}")
    result: list[Proxy] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        parts = value.split(":", 3)
        if len(parts) not in {2, 4}:
            raise ValueError(
                f"Строка {line_number}: ожидается host:port или host:port:login:password"
            )
        host, port = parts[:2]
        username, password = parts[2:] if len(parts) == 4 else ("", "")
        result.append(Proxy(host, int(port), username, password))
    if not result:
        raise ValueError(f"В файле нет прокси: {path}")
    return result


def load_proxy_pool(primary: Path, reserve: Path | None = None) -> list[Proxy]:
    combined: list[Proxy] = []
    seen: set[tuple[str, int]] = set()
    paths = [primary]
    if reserve and reserve.is_file():
        paths.append(reserve)
    for path in paths:
        for proxy in load_proxies(path):
            identity = (proxy.host.casefold(), proxy.port)
            if identity in seen:
                continue
            seen.add(identity)
            combined.append(proxy)
    return combined


def extract_challenge_cookie(html: str) -> tuple[str, str] | None:
    match = re.search(
        r"""document\.cookie\s*=\s*["']([^=;"']+)=([^;"']+)""",
        html,
        flags=re.I,
    )
    if not match:
        return None
    name = match.group(1).strip()
    value = match.group(2).strip()
    return (name, value) if name and value else None


def looks_like_rate_limit(html: str) -> bool:
    lower = html.lower()
    return "too many requests" in lower or "ratelimitform" in lower


def parse_characteristics(info: Tag, article: str, soup: BeautifulSoup) -> dict[str, str]:
    isolated = BeautifulSoup(str(info), "html.parser")
    for selector in (".c-product__title__main", ".c-product__title__fav", ".c-price"):
        for node in isolated.select(selector):
            node.decompose()
    text = clean_text(isolated.get_text(" ", strip=True))
    result: dict[str, str] = {}
    pattern = re.compile(
        r"\b([A-Za-zА-Яа-я][A-Za-zА-Яа-я0-9]{0,11})\s*[:=]\s*"
        r"(.+?)(?=(?:\s*/\s*)?\b[A-Za-zА-Яа-я][A-Za-zА-Яа-я0-9]{0,11}\s*[:=]|$)"
    )
    for key, raw_value in pattern.findall(text):
        value = clean_text(raw_value.strip(" /;,"))
        if value:
            result[key.upper()] = value

    tooltip_root = soup.find(id=f"product-{article}")
    tooltip = (
        tooltip_root.select_one(".c-product-tooltip__title__text")
        if isinstance(tooltip_root, Tag)
        else None
    )
    if tooltip:
        tooltip_text = clean_text(tooltip.get_text(" ", strip=True))
        old_ref = re.search(
            r"(?:Old\s*ref|Ref\.?\s*antigua)\s*:\s*([A-Za-z0-9._/-]+)",
            tooltip_text,
            flags=re.I,
        )
        if old_ref:
            result.setdefault("OLD_REF", old_ref.group(1))
    return result


def parse_applications(soup: BeautifulSoup) -> list[Application]:
    applications: list[Application] = []
    seen: set[tuple[str, ...]] = set()
    for row in soup.select("tr[aplicacion-id]"):
        values: dict[str, str] = {}
        for cell in row.select("td[label]"):
            label = clean_text(cell.get("label", "")).lower()
            values[label] = clean_text(cell.get_text(" ", strip=True))
        application = Application(
            diameter=values.get("ømm", ""),
            version=values.get("vers", ""),
            brand=values.get("marca", ""),
            model=values.get("modelo", ""),
            type=values.get("tipo", ""),
            date=values.get("fecha", ""),
            notes=values.get("notas", ""),
        )
        key = tuple(asdict(application).values())
        if any(key) and key not in seen:
            seen.add(key)
            applications.append(application)
    return applications


def parse_related_articles(soup: BeautifulSoup, current_article: str) -> list[str]:
    found: set[str] = set()
    path_re = re.compile(
        rf"^{re.escape(CATALOG_PATH)}/([A-Za-z0-9._-]+)(?:[/?#]|$)",
        flags=re.I,
    )
    for link in soup.select("a[href]"):
        href = str(link.get("href", ""))
        path = urlsplit(urljoin(BASE_URL, href)).path
        match = path_re.match(path)
        if match and match.group(1) != current_article:
            found.add(match.group(1))
    return sorted(found)


def parse_article_links(document: str) -> list[str]:
    soup = BeautifulSoup(document, "html.parser")
    found: set[str] = set()
    path_re = re.compile(
        rf"^{re.escape(CATALOG_PATH)}/([A-Za-z0-9._-]+)(?:[/?#]|$)",
        flags=re.I,
    )
    for node in soup.select("a[href], loc"):
        raw = node.get("href") if isinstance(node, Tag) and node.has_attr("href") else node.get_text()
        path = urlsplit(urljoin(BASE_URL, clean_text(str(raw)))).path
        match = path_re.match(path)
        if match:
            found.add(match.group(1))
    return sorted(found)


def load_seed_file(path: Path | None) -> list[str]:
    if path is None:
        return []
    if not path.is_file():
        raise FileNotFoundError(f"Файл стартовых артикулов не найден: {path}")
    result: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        value = clean_text(line)
        if value and not value.startswith("#"):
            result.append(value)
    return result


def load_seed_json(path: Path | None) -> list[str]:
    if path is None:
        return []
    if not path.is_file():
        raise FileNotFoundError(f"JSON со стартовыми артикулами не найден: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Некорректный JSON со стартовыми артикулами {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"Ожидается JSON-массив товаров: {path}")
    result: list[str] = []
    for item in payload:
        if isinstance(item, dict):
            value = clean_text(str(item.get("article", "")))
        else:
            value = clean_text(str(item))
        if value:
            result.append(value)
    return result


def parse_product(html: str, requested_url: str) -> Product | None:
    soup = BeautifulSoup(html, "html.parser")
    card = soup.select_one(".c-product")
    if not card:
        return None
    article_node = card.select_one(".c-product__info__title__id")
    name_node = card.select_one(".c-product__info__title__title")
    if not article_node or not name_node:
        return None
    article = clean_text(article_node.get_text(" ", strip=True))
    name = clean_text(name_node.get_text(" ", strip=True))
    if not article or not name:
        return None

    canonical = soup.select_one('link[rel="canonical"]')
    product_url = canonical_url(canonical.get("href", requested_url) if canonical else requested_url)
    image_urls: list[str] = []
    for image in card.select(".c-product__image img[src], .c-product__image source[srcset]"):
        raw = image.get("src") or image.get("srcset")
        if not raw:
            continue
        raw = str(raw).split(",", 1)[0].strip().split(" ", 1)[0]
        absolute = canonical_url(raw)
        if not urlsplit(absolute).path.startswith("/imgs/"):
            continue
        if absolute not in image_urls:
            image_urls.append(absolute)

    info = card.select_one(".c-product__title__info")
    characteristics = parse_characteristics(info, article, soup) if info else {}
    price_node = card.select_one(".c-price")
    price_text = clean_text(price_node.get_text(" ", strip=True)) if price_node else ""
    price_match = re.search(r"(\d[\d\s.,]*)\s*([€$£])", price_text)
    price = re.sub(r"\s+", "", price_match.group(1)) if price_match else ""
    currency = {"€": "EUR", "$": "USD", "£": "GBP"}.get(
        price_match.group(2), ""
    ) if price_match else ""

    return Product(
        article=article,
        name=name,
        characteristics=characteristics,
        image_urls=image_urls,
        applications=parse_applications(soup),
        related_articles=parse_related_articles(soup, article),
        price=price,
        currency=currency,
        product_url=product_url,
    )


class FrenkitClient:
    def __init__(
        self,
        proxies: list[Proxy],
        timeout: int,
        request_interval: float,
        request_jitter: float,
        global_request_interval: float,
        global_request_jitter: float,
        retries: int,
        quarantine_seconds: int,
        max_quarantine_seconds: int,
        health_store: ProxyHealthStore | None = None,
        all_proxies: Iterable[Proxy] = (),
        domain_block_seconds: int = 86400,
        direct_fallback: bool = False,
        direct_request_interval: float = 60.0,
        direct_request_jitter: float = 30.0,
        direct_request_limit: int = 10,
        direct_rest_seconds: int = 3600,
    ) -> None:
        self.proxies = proxies
        self.timeout = (min(15, timeout), timeout)
        self.request_interval = max(0.0, request_interval)
        self.request_jitter = max(0.0, request_jitter)
        self.global_request_interval = max(0.0, global_request_interval)
        self.global_request_jitter = max(0.0, global_request_jitter)
        self.retries = max(1, retries)
        self.quarantine_seconds = max(10, quarantine_seconds)
        self.max_quarantine_seconds = max(
            self.quarantine_seconds,
            max_quarantine_seconds,
        )
        self.health_store = health_store
        self.all_proxies = list(all_proxies) or list(proxies)
        self.domain_block_seconds = max(3600, domain_block_seconds)
        self.direct_fallback = direct_fallback
        self.direct_request_interval = max(0.0, direct_request_interval)
        self.direct_request_jitter = max(0.0, direct_request_jitter)
        self.direct_request_limit = max(1, direct_request_limit)
        self.direct_rest_seconds = max(60, direct_rest_seconds)
        self.states: list[ProxyState] = []
        self._cursor = 0
        self._cursor_lock = threading.Lock()
        self._global_request_lock = threading.Lock()
        self._global_last_request_at = 0.0
        self._last_pool_wait_log_at = 0.0

    def __enter__(self) -> "FrenkitClient":
        states: list[ProxyState] = []
        targets: list[Proxy | None] = list(self.proxies)
        if self.direct_fallback or not targets:
            targets.append(None)
        for proxy in targets:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                    "Accept-Language": "es-ES,es;q=0.9,en;q=0.7",
                    "Cache-Control": "no-cache",
                }
            )
            if proxy:
                session.proxies.update(
                    {
                        "http": proxy.authenticated_url,
                        "https": proxy.authenticated_url,
                    }
                )
            states.append(
                ProxyState(
                    proxy=proxy,
                    session=session,
                    last_request_at=time.monotonic() if proxy is None else 0.0,
                )
            )
        self.states = states
        return self

    def __exit__(self, *_: object) -> None:
        for state in self.states:
            state.session.close()

    def _next_state(self) -> ProxyState:
        while True:
            wait = 0.0
            with self._cursor_lock:
                now = time.monotonic()
                enabled = [state for state in self.states if not state.disabled]
                if not enabled:
                    reasons = "; ".join(
                        f"{state.label}: {state.disabled_reason or 'disabled'}"
                        for state in self.states
                    )
                    raise ProxyPoolUnavailableError(
                        f"Нет доступных прокси: {reasons}"
                    )
                proxy_candidates = [
                    state
                    for state in enabled
                    if state.proxy is not None and state.quarantine_until <= now
                ]
                direct_candidates = [
                    state
                    for state in enabled
                    if state.proxy is None and state.quarantine_until <= now
                ]
                candidates = proxy_candidates or direct_candidates
                if candidates:
                    state = candidates[self._cursor % len(candidates)]
                    self._cursor += 1
                    return state
                soonest = min(enabled, key=lambda item: item.quarantine_until)
                wait = max(0.1, soonest.quarantine_until - now)
            now = time.monotonic()
            if (
                now - self._last_pool_wait_log_at >= 300
                or wait <= 30
            ):
                LOG.warning("Все прокси в карантине; ожидание %.1f сек.", wait)
                self._last_pool_wait_log_at = now
            time.sleep(min(wait, 30))

    def _wait_interval(self, state: ProxyState) -> None:
        if state.proxy is None:
            target_interval = self.direct_request_interval + random.uniform(
                0.0,
                self.direct_request_jitter,
            )
        else:
            target_interval = self.request_interval + random.uniform(
                0.0,
                self.request_jitter,
            )
        remaining = target_interval - (time.monotonic() - state.last_request_at)
        if remaining > 0:
            time.sleep(remaining)

    def _wait_global_interval(self) -> None:
        with self._global_request_lock:
            target_interval = self.global_request_interval + random.uniform(
                0.0,
                self.global_request_jitter,
            )
            remaining = target_interval - (
                time.monotonic() - self._global_last_request_at
            )
            if remaining > 0:
                time.sleep(remaining)
            self._global_last_request_at = time.monotonic()

    def _single_request(self, state: ProxyState, url: str) -> str:
        with state.lock:
            self._wait_interval(state)
            self._wait_global_interval()
            kwargs: dict[str, object] = {"allow_redirects": True}
            try:
                with state.session.get(url, timeout=self.timeout, **kwargs) as response:
                    state.last_request_at = time.monotonic()
                    html = response.text
                    if response.status_code == 202:
                        cookie = extract_challenge_cookie(html)
                        if cookie:
                            domain = urlsplit(response.url).hostname
                            state.session.cookies.set(
                                cookie[0],
                                cookie[1],
                                domain=domain,
                                path="/",
                            )
                            LOG.info("%s: принята защитная cookie Frenkit", state.label)
                            self._wait_interval(state)
                            self._wait_global_interval()
                            with state.session.get(
                                url,
                                timeout=self.timeout,
                                **kwargs,
                            ) as second:
                                state.last_request_at = time.monotonic()
                                html = second.text
                                response_status = second.status_code
                        else:
                            raise RetryableFetchError("HTTP 202 без защитной cookie")
                    else:
                        response_status = response.status_code

                    if state.proxy is None:
                        state.successful_requests += 1
                        if state.successful_requests >= self.direct_request_limit:
                            state.successful_requests = 0
                            state.quarantine_until = (
                                time.monotonic() + self.direct_rest_seconds
                            )
                            if self.health_store:
                                self.health_store.record(
                                    DIRECT_PROXY_HEALTH,
                                    status="session_rest",
                                    error="Лимит прямой IP-сессии",
                                    cooldown_seconds=self.direct_rest_seconds,
                                )
                            LOG.warning(
                                "DIRECT отдыхает %d сек. после %d запросов",
                                self.direct_rest_seconds,
                                self.direct_request_limit,
                            )
                    if response_status == 407:
                        raise PermanentProxyError("HTTP 407 Proxy Authentication Required")
                    if response_status == 429 or looks_like_rate_limit(html):
                        raise RateLimitError("HTTP 429 / Too many requests")
                    if response_status == 403:
                        raise DomainBlockedError("HTTP 403 Frenkit")
                    if response_status in {408, 425, 500, 502, 503, 504}:
                        raise RetryableFetchError(f"HTTP {response_status}")
                    if response_status == 404:
                        raise FileNotFoundError(url)
                    if response_status >= 400:
                        raise RuntimeError(f"HTTP {response_status}: {url}")
                    state.failures = 0
                    state.rate_limit_streak = 0
                    state.quarantine_until = 0.0
                    return html
            except requests.exceptions.ProxyError as exc:
                state.last_request_at = time.monotonic()
                if "407" in str(exc):
                    raise PermanentProxyError(
                        "HTTP 407 Proxy Authentication Required"
                    ) from exc
                raise RetryableFetchError(
                    f"HTTP proxy {type(exc).__name__}: {clean_text(str(exc))}"
                ) from exc
            except requests.exceptions.RequestException as exc:
                state.last_request_at = time.monotonic()
                detail = clean_text(str(exc))
                raise RetryableFetchError(
                    f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
                ) from exc

    def _neutral_probe(
        self,
        state: ProxyState,
        url: str = "https://api.ipify.org?format=json",
    ) -> None:
        with state.lock:
            kwargs: dict[str, object] = {"allow_redirects": False}
            try:
                with state.session.get(url, timeout=self.timeout, **kwargs) as response:
                    state.last_request_at = time.monotonic()
                    if response.status_code == 407:
                        raise PermanentProxyError(
                            "HTTP 407 Proxy Authentication Required"
                        )
                    if response.status_code != 200:
                        raise RetryableFetchError(
                            f"Нейтральная проверка: HTTP {response.status_code}"
                        )
            except requests.exceptions.ProxyError as exc:
                if "407" in str(exc):
                    raise PermanentProxyError(
                        "HTTP 407 Proxy Authentication Required"
                    ) from exc
                raise RetryableFetchError(
                    f"Нейтральная проверка proxy {type(exc).__name__}: {clean_text(str(exc))}"
                ) from exc
            except requests.exceptions.RequestException as exc:
                detail = clean_text(str(exc))
                raise RetryableFetchError(
                    f"Нейтральная проверка {type(exc).__name__}: {detail}"
                ) from exc

    def fetch(self, url: str) -> str:
        errors: list[str] = []
        for attempt in range(1, self.retries + 1):
            state = self._next_state()
            try:
                html = self._single_request(state, url)
                if state.proxy and self.health_store:
                    self.health_store.record(state.proxy, status="ok")
                return html
            except FileNotFoundError:
                raise
            except PermanentProxyError as exc:
                state.disabled = True
                state.disabled_reason = str(exc)
                errors.append(f"{state.label}: {exc}")
                if state.proxy and self.health_store:
                    if isinstance(exc, DomainBlockedError):
                        self.health_store.block_subnet(
                            state.proxy,
                            self.all_proxies,
                            str(exc),
                            self.domain_block_seconds,
                        )
                    else:
                        self.health_store.record(
                            state.proxy,
                            status="disabled",
                            error=str(exc),
                            cooldown_seconds=self.domain_block_seconds,
                        )
                elif self.health_store:
                    self.health_store.record(
                        DIRECT_PROXY_HEALTH,
                        status="domain_blocked",
                        error=str(exc),
                        cooldown_seconds=self.domain_block_seconds,
                    )
                LOG.error("%s отключён до конца запуска: %s", state.label, exc)
                continue
            except (RetryableFetchError, RuntimeError) as exc:
                state.failures += 1
                errors.append(f"{state.label}: {exc}")
                if isinstance(exc, RateLimitError):
                    state.rate_limit_streak += 1
                    quarantine = min(
                        self.max_quarantine_seconds,
                        self.quarantine_seconds
                        * (2 ** (state.rate_limit_streak - 1)),
                    )
                    state.quarantine_until = time.monotonic() + quarantine
                    if state.proxy and self.health_store:
                        self.health_store.record(
                            state.proxy,
                            status="rate_limited",
                            error=str(exc),
                            cooldown_seconds=quarantine,
                        )
                    elif self.health_store:
                        self.health_store.record(
                            DIRECT_PROXY_HEALTH,
                            status="rate_limited",
                            error=str(exc),
                            cooldown_seconds=quarantine,
                        )
                    LOG.warning(
                        "%s помещён в карантин на %d сек. (429 #%d): %s",
                        state.label,
                        quarantine,
                        state.rate_limit_streak,
                        exc,
                    )
                elif state.failures >= 2:
                    state.quarantine_until = (
                        time.monotonic() + self.quarantine_seconds
                    )
                    if state.proxy and self.health_store:
                        self.health_store.record(
                            state.proxy,
                            status="transport_error",
                            error=str(exc),
                            cooldown_seconds=self.quarantine_seconds,
                        )
                    elif self.health_store:
                        self.health_store.record(
                            DIRECT_PROXY_HEALTH,
                            status="transport_error",
                            error=str(exc),
                            cooldown_seconds=self.quarantine_seconds,
                        )
                    LOG.warning(
                        "%s помещён в карантин на %d сек.: %s",
                        state.label,
                        self.quarantine_seconds,
                        exc,
                    )
                else:
                    LOG.warning(
                        "Попытка %d/%d, %s: %s",
                        attempt,
                        self.retries,
                        state.label,
                        exc,
                    )
                time.sleep(min(2**attempt + random.random(), 15))
        raise RuntimeError(f"Не удалось получить {url}: {'; '.join(errors[-5:])}")

    def check_proxies(
        self,
        url: str = BASE_URL + "/",
        attempts: int = 3,
        delay: float = 0.0,
        delay_jitter: float = 0.0,
    ) -> list[tuple[Proxy, bool, str]]:
        if not self.proxies:
            return []

        def check(state: ProxyState) -> tuple[Proxy, bool, str]:
            assert state.proxy is not None
            errors: list[str] = []
            for attempt in range(1, max(1, attempts) + 1):
                try:
                    self._neutral_probe(state)
                    html = self._single_request(state, url)
                    ok = "<html" in html.lower() and not looks_like_rate_limit(html)
                    if ok and self.health_store:
                        self.health_store.record(state.proxy, status="ok")
                    elif self.health_store:
                        self.health_store.record(
                            state.proxy,
                            status="unexpected_response",
                            error="Нейтральная/целевая проверка вернула неожиданный ответ",
                            cooldown_seconds=self.quarantine_seconds,
                        )
                    return state.proxy, ok, "OK" if ok else "неожиданный ответ"
                except DomainBlockedError as exc:
                    state.disabled = True
                    state.disabled_reason = str(exc)
                    if self.health_store:
                        self.health_store.block_subnet(
                            state.proxy,
                            self.all_proxies,
                            str(exc),
                            self.domain_block_seconds,
                        )
                    return state.proxy, False, str(exc)
                except PermanentProxyError as exc:
                    state.disabled = True
                    state.disabled_reason = str(exc)
                    if self.health_store:
                        self.health_store.record(
                            state.proxy,
                            status="disabled",
                            error=str(exc),
                            cooldown_seconds=self.domain_block_seconds,
                        )
                    return state.proxy, False, str(exc)
                except Exception as exc:  # noqa: BLE001 - диагностируем отдельный прокси
                    detail = str(exc)
                    errors.append(detail)
                    if self.health_store:
                        self.health_store.record(
                            state.proxy,
                            status="transport_error",
                            error=detail,
                            cooldown_seconds=self.quarantine_seconds,
                        )
                    if attempt < max(1, attempts):
                        time.sleep(min(2**attempt + random.random(), 5))
            return state.proxy, False, "; ".join(errors[-2:])

        results: list[tuple[Proxy, bool, str]] = []
        proxy_states = [state for state in self.states if state.proxy is not None]
        for index, state in enumerate(proxy_states):
            if index:
                time.sleep(
                    max(0.0, delay) + random.uniform(0.0, max(0.0, delay_jitter))
                )
            results.append(check(state))
        return results

    def keep_only(self, proxies: Iterable[Proxy]) -> None:
        allowed = set(proxies)
        removed = [
            state
            for state in self.states
            if state.proxy is not None and state.proxy not in allowed
        ]
        for state in removed:
            state.session.close()
        self.states = [
            state
            for state in self.states
            if state.proxy is None or state.proxy in allowed
        ]
        self.proxies = list(allowed)

    @property
    def active_state_count(self) -> int:
        return sum(not state.disabled for state in self.states)


def detect_protection_markers(
    visible_text: str,
    html: str,
    title: str,
    status: int,
) -> list[str]:
    markers: list[str] = []
    lower_text = visible_text.casefold()
    lower_html = html.casefold()
    lower_title = title.casefold()
    if status in {403, 429}:
        markers.append(f"HTTP {status}")
    checks = {
        "Cloudflare challenge": (
            "just a moment",
            "checking your browser",
            "attention required! | cloudflare",
            "cf-chl-",
            "challenge-platform",
        ),
        "Turnstile": ("cf-turnstile", "turnstile"),
        "CAPTCHA": ("captcha", "verify you are human", "подтвердите, что вы человек"),
        "rate limit": ("too many requests", "ratelimitform", "429 too many"),
        "access denied": (
            "access denied",
            "403 forbidden",
            "error 403",
            "доступ запрещен",
        ),
        "DDoS-Guard": ("ddos-guard", "__ddg"),
    }
    for label, needles in checks.items():
        if any(
            needle in lower_text
            or needle in lower_title
            or (
                needle in {"cf-chl-", "challenge-platform", "cf-turnstile", "ratelimitform", "__ddg"}
                and needle in lower_html
            )
            for needle in needles
        ):
            markers.append(label)
    return list(dict.fromkeys(markers))


class FrenkitFirefoxClient:
    def __init__(
        self,
        profile_dir: Path,
        firefox_binary: Path,
        env_file: Path,
        protection_dir: Path,
        timeout: int,
        request_interval: float,
        request_jitter: float,
        direct_request_limit: int,
        direct_rest_seconds: int,
        health_store: ProxyHealthStore | None,
        block_cooldown_seconds: int,
        headless: bool = False,
        status_callback: Callable[[str, str, float | None], None] | None = None,
    ) -> None:
        self.profile_dir = profile_dir.resolve()
        self.firefox_binary = firefox_binary.resolve()
        self.env_file = env_file.resolve()
        self.protection_dir = protection_dir.resolve()
        self.timeout = max(10, timeout)
        self.request_interval = max(0.0, request_interval)
        self.request_jitter = max(0.0, request_jitter)
        self.direct_request_limit = max(1, direct_request_limit)
        self.direct_rest_seconds = max(60, direct_rest_seconds)
        self.health_store = health_store
        self.block_cooldown_seconds = max(3600, block_cooldown_seconds)
        self.headless = headless
        self.status_callback = status_callback
        self.driver: webdriver.Firefox | None = None
        self.last_request_at = 0.0
        self.successful_requests = 0
        self.rest_until = 0.0

    @property
    def active_state_count(self) -> int:
        return 1

    def _wait_for_persisted_direct_cooldown(self) -> None:
        if self.health_store is None:
            return
        blocked, blocked_until, reason = self.health_store.blocked(
            DIRECT_PROXY_HEALTH
        )
        if not blocked:
            return
        wait = max(1.0, blocked_until - time.time())
        if reason != "Лимит прямой Firefox-сессии":
            raise ProxyPoolCoolingDownError(
                wait,
                f"DIRECT находится в карантине Frenkit: {reason}",
            )
        LOG.warning(
            "Firefox DIRECT продолжает сохранённый отдых ещё %.0f сек.",
            wait,
        )
        self._notify_status("отдых DIRECT", BASE_URL, wait)
        time.sleep(wait)

    def __enter__(self) -> "FrenkitFirefoxClient":
        if not self.firefox_binary.is_file():
            raise FileNotFoundError(f"Firefox не найден: {self.firefox_binary}")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.protection_dir.mkdir(parents=True, exist_ok=True)
        self._wait_for_persisted_direct_cooldown()

        options = FirefoxOptions()
        options.binary_location = str(self.firefox_binary)
        options.add_argument("-profile")
        options.add_argument(str(self.profile_dir))
        options.add_argument("--marionette-port")
        options.add_argument(str(reserve_local_port()))
        options.add_argument("--new-instance")
        if self.headless:
            options.add_argument("-headless")
        options.set_preference("browser.shell.checkDefaultBrowser", False)
        options.set_preference("browser.startup.page", 0)
        options.set_preference("browser.startup.homepage", "about:blank")
        options.set_preference("browser.tabs.warnOnClose", False)
        options.set_preference("browser.sessionstore.resume_from_crash", False)
        options.set_preference("signon.rememberSignons", False)

        gecko_log = self.protection_dir.parent / "geckodriver.log"
        service = FirefoxService(log_output=str(gecko_log))
        try:
            self.driver = webdriver.Firefox(service=service, options=options)
            self.driver.set_page_load_timeout(self.timeout)
            self.ensure_authenticated()
            return self
        except Exception:
            if self.driver is not None:
                self.driver.quit()
                self.driver = None
            raise

    def __exit__(self, *_: object) -> None:
        if self.driver is not None:
            self.driver.quit()
            self.driver = None

    def _require_driver(self) -> webdriver.Firefox:
        if self.driver is None:
            raise RuntimeError("Firefox WebDriver не запущен")
        return self.driver

    def _notify_status(
        self,
        phase: str,
        url: str,
        wait_seconds: float | None = None,
    ) -> None:
        if self.status_callback is not None:
            self.status_callback(phase, url, wait_seconds)

    def _wait_before_request(self, url: str) -> None:
        now = time.monotonic()
        if self.rest_until > now:
            wait = self.rest_until - now
            LOG.warning("Firefox DIRECT отдыхает ещё %.0f сек.", wait)
            self._notify_status("отдых DIRECT", url, wait)
            time.sleep(wait)
        interval = self.request_interval + random.uniform(
            0.0,
            self.request_jitter,
        )
        remaining = interval - (time.monotonic() - self.last_request_at)
        if remaining > 0:
            self._notify_status("безопасная пауза", url, remaining)
            time.sleep(remaining)
        self._notify_status("загрузка Firefox", url)

    def _navigation_status(self) -> int:
        driver = self._require_driver()
        try:
            value = driver.execute_script(
                """
                const entry = performance.getEntriesByType('navigation')[0];
                return entry && Number.isFinite(entry.responseStatus)
                    ? entry.responseStatus
                    : 0;
                """
            )
            return int(value or 0)
        except (TypeError, ValueError, WebDriverException):
            return 0

    @staticmethod
    def _timeout_dom_is_usable(
        requested_url: str,
        current_url: str,
        html: str,
    ) -> bool:
        if (
            len(html) < 1000
            or urlsplit(current_url).hostname != urlsplit(requested_url).hostname
        ):
            return False
        requested_path = urlsplit(requested_url).path
        lower_html = html.casefold()
        if CATALOG_PATH in requested_path:
            expected_article = clean_text(requested_path.rsplit("/", 1)[-1])
            return (
                expected_article.casefold() in lower_html
                and "c-product" in lower_html
            )
        if requested_path.endswith("/sitemap.xml"):
            return "<urlset" in lower_html or "<sitemapindex" in lower_html
        return False

    def _visible_text(self) -> str:
        driver = self._require_driver()
        try:
            return driver.find_element(By.TAG_NAME, "body").text
        except WebDriverException:
            return ""

    def _load_page(self, url: str) -> tuple[str, int, str, str]:
        driver = self._require_driver()
        try:
            driver.get(url)
            WebDriverWait(driver, self.timeout).until(
                lambda item: item.execute_script(
                    "return document.readyState"
                )
                in {"interactive", "complete"}
            )
        except TimeoutException as exc:
            try:
                driver.execute_script("window.stop();")
            except WebDriverException:
                pass
            self.last_request_at = time.monotonic()
            try:
                html = driver.page_source
                current_url = driver.current_url
                title = driver.title
            except WebDriverException:
                html = ""
                current_url = ""
                title = ""
            if self._timeout_dom_is_usable(url, current_url, html):
                LOG.warning(
                    "Firefox timeout после получения DOM; продолжаем проверку "
                    "уже загруженного содержимого: %s",
                    url,
                )
                return (
                    html,
                    self._navigation_status(),
                    title,
                    current_url,
                )
            raise ProxyPoolCoolingDownError(
                300,
                "Firefox timeout до получения пригодного DOM; безопасная пауза 5 минут",
            ) from exc
        except WebDriverException as exc:
            self.last_request_at = time.monotonic()
            detail = clean_text(str(exc))
            if "about:neterror" in detail or "dnsNotFound" in detail:
                raise ProxyPoolCoolingDownError(
                    300,
                    "Firefox не может разрешить DNS Frenkit; безопасная пауза 5 минут",
                ) from exc
            raise RetryableFetchError(
                f"Firefox WebDriver: {detail}"
            ) from exc
        self.last_request_at = time.monotonic()
        return (
            driver.page_source,
            self._navigation_status(),
            driver.title,
            driver.current_url,
        )

    def _capture_protection(
        self,
        requested_url: str,
        html: str,
        status: int,
        title: str,
        current_url: str,
        markers: list[str],
    ) -> ProtectionPageDetected:
        driver = self._require_driver()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = safe_artifact_name(urlsplit(requested_url).path.rsplit("/", 1)[-1])
        base = self.protection_dir / f"protection_{stamp}_{target}"
        html_path = base.with_suffix(".html")
        screenshot_path = base.with_suffix(".png")
        metadata_path = base.with_suffix(".json")
        html_path.write_text(html, encoding="utf-8")
        screenshot_saved = False
        try:
            screenshot_saved = bool(driver.save_screenshot(str(screenshot_path)))
        except WebDriverException:
            screenshot_saved = False
        metadata = {
            "captured_at": utc_now(),
            "requested_url": requested_url,
            "current_url": current_url,
            "title": title,
            "status": status,
            "markers": markers,
            "html_path": str(html_path),
            "screenshot_path": str(screenshot_path) if screenshot_saved else "",
        }
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        reason = ", ".join(markers) or f"HTTP {status or 'unknown'}"
        LOG.error(
            "Защитная страница сохранена для просмотра: %s; HTML=%s; PNG=%s; JSON=%s",
            reason,
            html_path,
            screenshot_path if screenshot_saved else "не создан",
            metadata_path,
        )
        if self.health_store:
            self.health_store.record(
                DIRECT_PROXY_HEALTH,
                status="protection_page",
                error=reason,
                cooldown_seconds=self.block_cooldown_seconds,
            )
        return ProtectionPageDetected(
            f"Firefox остановлен на защитной странице: {reason}",
            html_path,
            screenshot_path,
            metadata_path,
        )

    def _inspect_page(
        self,
        requested_url: str,
        html: str,
        status: int,
        title: str,
        current_url: str,
    ) -> None:
        markers = detect_protection_markers(
            self._visible_text(),
            html,
            title,
            status,
        )
        if markers:
            raise self._capture_protection(
                requested_url,
                html,
                status,
                title,
                current_url,
                markers,
            )

    def _first_element(self, selectors: Iterable[str]):
        driver = self._require_driver()
        for selector in selectors:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
            if elements:
                return elements[0]
        return None

    def ensure_authenticated(self) -> None:
        html, status, title, current_url = self._load_page(LOGIN_URL)
        self._inspect_page(LOGIN_URL, html, status, title, current_url)
        password_input = self._first_element(("input[type='password']",))
        if password_input is None:
            LOG.info("Firefox: сохранённая сессия Frenkit активна")
            return

        email, password = load_env_credentials(self.env_file)
        if not email or not password:
            raise RuntimeError(
                f"Сессия Frenkit не активна, а email/password отсутствуют в {self.env_file}"
            )
        email_input = self._first_element(
            (
                "input[type='email']",
                "input[name*='email' i]",
                "input[id*='email' i]",
                "input[name*='user' i]",
            )
        )
        if email_input is None:
            raise RuntimeError("Не найдено поле email на странице входа Frenkit")

        initial_url = self._require_driver().current_url
        email_input.clear()
        email_input.send_keys(email)
        password_input.clear()
        password_input.send_keys(password)
        password_input.send_keys(Keys.ENTER)
        try:
            WebDriverWait(self._require_driver(), self.timeout).until(
                lambda driver: (
                    driver.current_url != initial_url
                    or not driver.find_elements(
                        By.CSS_SELECTOR,
                        "input[type='password']",
                    )
                )
            )
        except TimeoutException:
            pass

        driver = self._require_driver()
        html = driver.page_source
        status = self._navigation_status()
        title = driver.title
        current_url = driver.current_url
        self.last_request_at = time.monotonic()
        self._inspect_page(LOGIN_URL, html, status, title, current_url)
        if driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
            raise RuntimeError(
                "Frenkit не подтвердил авторизацию; проверьте страницу Firefox и данные .env"
            )
        LOG.info("Firefox: авторизация Frenkit выполнена, профиль сохранён")

    def fetch(self, url: str) -> str:
        self._wait_before_request(url)
        html, status, title, current_url = self._load_page(url)
        self._inspect_page(url, html, status, title, current_url)
        self.successful_requests += 1
        if self.successful_requests >= self.direct_request_limit:
            self.successful_requests = 0
            self.rest_until = time.monotonic() + self.direct_rest_seconds
            if self.health_store:
                self.health_store.record(
                    DIRECT_PROXY_HEALTH,
                    status="session_rest",
                    error="Лимит прямой Firefox-сессии",
                    cooldown_seconds=self.direct_rest_seconds,
                )
            LOG.warning(
                "Firefox DIRECT отдыхает %d сек. после %d запросов",
                self.direct_rest_seconds,
                self.direct_request_limit,
            )
        if status == 404:
            raise FileNotFoundError(url)
        if status in {408, 425, 500, 502, 503, 504}:
            raise RetryableFetchError(f"HTTP {status}")
        if status >= 400:
            raise RuntimeError(f"HTTP {status}: {url}")
        return html


def load_existing(path: Path) -> dict[str, Product]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        result: dict[str, Product] = {}
        for raw_item in payload:
            item = dict(raw_item)
            applications = [Application(**app) for app in item.pop("applications", [])]
            product = Product(applications=applications, **item)
            result[product.article] = product
        return result
    except (json.JSONDecodeError, TypeError, KeyError) as exc:
        raise ValueError(f"Нельзя продолжить из файла {path}: {exc}") from exc


def export_json(products: Iterable[Product], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [asdict(product) for product in products]
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def export_articles_json(store: CrawlStore, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(list(store.iter_articles()), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def find_node() -> str:
    configured = shutil.which("node")
    if configured:
        return configured
    bundled = PROJECT_DIR / "node" / "node.exe"
    if bundled.is_file():
        return str(bundled)
    raise FileNotFoundError("Node.js не найден; JSON создан, Excel не сформирован")


def build_xlsx(json_path: Path, xlsx_path: Path, preview_path: Path) -> None:
    from xlsx_export import export_xlsx

    export_xlsx(json_path, xlsx_path)
    return

    command = [
        find_node(),
        str(PROJECT_DIR / "build_xlsx.mjs"),
        str(json_path),
        str(xlsx_path),
        str(preview_path),
    ]
    result = subprocess.run(
        command,
        cwd=PROJECT_DIR,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if result.stdout:
        LOG.info("Excel builder: %s", result.stdout.strip())
    if result.returncode:
        raise RuntimeError(
            f"Ошибка создания Excel ({result.returncode}): {result.stderr.strip()}"
        )


def remove_state_files(path: Path) -> None:
    for candidate in (
        path,
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
    ):
        if candidate.exists():
            candidate.unlink()


def initialize_store(args: argparse.Namespace) -> CrawlStore:
    if args.fresh:
        remove_state_files(args.state)
    store = CrawlStore(
        args.state,
        reset_in_progress=not args.export_only,
    )

    import_paths = list(args.import_json)
    if args.resume and args.json.is_file() and args.json not in import_paths:
        import_paths.append(args.json)
    for path in import_paths:
        products = load_existing(path)
        imported = store.import_products(
            products.values(),
            source=f"import:{path.name}",
        )
        LOG.info("Импортировано из %s: товаров=%d, изменений=%d", path, len(products), imported)

    seeds: list[str] = []
    if not args.export_only and not args.no_default_seeds:
        seeds.extend(DEFAULT_SEEDS)
    seeds.extend(args.seed)
    seeds.extend(load_seed_file(args.seed_file))
    seeds.extend(load_seed_json(args.seed_json))
    added = store.add_articles(seeds, discovered_from="seed", priority=100)
    if seeds:
        LOG.info("Стартовые артикулы: %d, новых в SQLite: %d", len(set(seeds)), added)
    return store


def collect(
    args: argparse.Namespace,
    store: CrawlStore,
    health: ProxyHealthStore | None,
) -> None:
    initial_counts = store.status_counts()
    if (
        not args.check_only
        and args.limit
        and initial_counts.get("done", 0) >= args.limit
    ):
        LOG.info(
            "Лимит %d уже достигнут в SQLite; сетевой этап пропущен",
            args.limit,
        )
        return
    if args.firefox:
        all_proxies = []
        direct_allowed = True
        LOG.info(
            "Firefox-режим: используется DIRECT и постоянный профиль %s; прокси не подключаются",
            args.firefox_profile,
        )
    else:
        all_proxies = (
            []
            if args.no_proxy
            else load_proxy_pool(args.proxy_file, args.reserve_proxy_file)
        )
        direct_allowed = args.direct_fallback or args.no_proxy
    if direct_allowed and health:
        direct_blocked, direct_until, direct_reason = health.blocked(
            DIRECT_PROXY_HEALTH
        )
        if direct_blocked:
            until = datetime.fromtimestamp(direct_until, UTC).isoformat(
                timespec="minutes"
            )
            LOG.info("DIRECT пропущен до %s: %s", until, direct_reason)
            direct_allowed = False
    proxies = list(all_proxies)
    if args.safe_mode and health and proxies:
        proxies, skipped = select_safe_proxy_candidates(
            proxies,
            health,
            max_per_subnet=args.proxies_per_subnet,
        )
        for proxy, blocked_until, reason in skipped:
            until = datetime.fromtimestamp(blocked_until, UTC).isoformat(timespec="minutes")
            LOG.info(
                "Прокси %s пропущен до %s: %s",
                proxy.label,
                until,
                reason,
            )
        LOG.info(
            "Безопасный отбор: кандидатов=%d из %d, не более %d на подсеть",
            len(proxies),
            len(all_proxies),
            args.proxies_per_subnet,
        )
        if not proxies and not direct_allowed:
            retry_after = (
                health.next_available_seconds(
                    all_proxies,
                    include_direct=args.direct_fallback or args.no_proxy,
                )
                if health
                else 300.0
            )
            if args.wait_for_cooldown and not args.check_only:
                raise ProxyPoolCoolingDownError(
                    retry_after,
                    "Все каналы находятся в долговременном карантине Frenkit",
                )
            raise ProxyPoolUnavailableError(
                "Все каналы находятся в долговременном карантине Frenkit"
            )
    counts = initial_counts
    LOG.info(
        "Старт: лимит=%s, прокси=%d, интервал на IP=%.1f+0..%.1f сек., "
        "глобально=%.1f+0..%.1f сек., SQLite=%s, статусы=%s",
        args.limit or "без ограничения",
        len(proxies),
        args.request_interval,
        args.request_jitter,
        args.global_request_interval,
        args.global_request_jitter,
        store.path,
        counts,
    )
    status_bar = ConsoleStatusBar(
        store,
        channel="Firefox/DIRECT" if args.firefox else "requests/proxy",
        enabled=args.status_bar and sys.stdout.isatty(),
    )

    if args.firefox:
        client_context = FrenkitFirefoxClient(
            profile_dir=args.firefox_profile,
            firefox_binary=args.firefox_binary,
            env_file=args.env_file,
            protection_dir=args.protection_dir,
            timeout=args.timeout,
            request_interval=args.direct_delay_min,
            request_jitter=max(
                0.0,
                args.direct_delay_max - args.direct_delay_min,
            ),
            direct_request_limit=args.direct_requests,
            direct_rest_seconds=args.direct_rest,
            health_store=health,
            block_cooldown_seconds=args.proxy_block_cooldown,
            headless=args.firefox_headless,
            status_callback=status_bar.network_update,
        )
    else:
        client_context = FrenkitClient(
            proxies=proxies,
            timeout=args.timeout,
            request_interval=args.request_interval,
            request_jitter=args.request_jitter,
            global_request_interval=args.global_request_interval,
            global_request_jitter=args.global_request_jitter,
            retries=args.retries,
            quarantine_seconds=args.proxy_quarantine,
            max_quarantine_seconds=args.max_proxy_quarantine,
            health_store=health,
            all_proxies=all_proxies,
            domain_block_seconds=args.proxy_block_cooldown,
            direct_fallback=direct_allowed,
            direct_request_interval=args.direct_delay_min,
            direct_request_jitter=max(
                0.0,
                args.direct_delay_max - args.direct_delay_min,
            ),
            direct_request_limit=args.direct_requests,
            direct_rest_seconds=args.direct_rest,
        )

    with status_bar, client_context as client:
        status_bar.update("сессия готова")
        if proxies and args.check_proxies:
            checks = client.check_proxies(
                attempts=args.proxy_check_attempts,
                delay=args.proxy_check_delay if args.safe_mode else 0.0,
                delay_jitter=args.proxy_check_jitter if args.safe_mode else 0.0,
            )
            active: list[Proxy] = []
            for proxy, ok, status in checks:
                LOG.info("Прокси %-22s %s (%s)", proxy.label, "OK" if ok else "FAIL", status)
                if ok:
                    active.append(proxy)
            if not active and not direct_allowed:
                retry_after = (
                    health.next_available_seconds(
                        all_proxies,
                        include_direct=args.direct_fallback or args.no_proxy,
                    )
                    if health
                    else 300.0
                )
                if args.wait_for_cooldown and not args.check_only:
                    raise ProxyPoolCoolingDownError(
                        retry_after,
                        "Ни один канал не прошёл проверку; ожидаем окончание карантина",
                    )
                raise ProxyPoolUnavailableError(
                    "Ни один прокси не прошёл проверку. Обновите список "
                    "или явно используйте --no-proxy для диагностики."
                )
            client.keep_only(active)
            LOG.info(
                "Рабочих прокси: %d из %d; прямой резерв=%s",
                len(active),
                len(proxies),
                "включён" if direct_allowed else "выключен",
            )
        if args.check_only:
            return

        def fetch_product(article: str, url: str) -> Product:
            html = client.fetch(url)
            product = parse_product(html, url)
            if product is None:
                raise RetryableFetchError("Карточка не распознана")
            return product

        if args.safe_mode and args.canary_products > 0:
            status_bar.update("canary-проверка")
            canary_done = 0
            known_targets = iter(store.iter_done_targets())
            while canary_done < args.canary_products:
                claimed_from_queue = False
                try:
                    article, url = next(known_targets)
                except StopIteration:
                    claim = store.claim_next(
                        max_attempts=args.max_product_attempts,
                        limit=args.limit,
                    )
                    if claim is None:
                        break
                    article, url = claim
                    claimed_from_queue = True
                try:
                    product = fetch_product(article, url)
                except FileNotFoundError:
                    if claimed_from_queue:
                        store.fail(
                            article,
                            "HTTP 404",
                            max_attempts=args.max_product_attempts,
                            retryable=False,
                            missing=True,
                        )
                    LOG.warning(
                        "[canary] Карточка не найдена, проверка продолжается: %s",
                        url,
                    )
                    continue
                except ProtectionPageDetected:
                    if claimed_from_queue:
                        store.fail(
                            article,
                            "Защитная страница сохранена для просмотра",
                            max_attempts=args.max_product_attempts,
                            retryable=True,
                        )
                    raise
                except ProxyPoolCoolingDownError as exc:
                    if claimed_from_queue:
                        store.defer(article, f"Canary: {exc}")
                    raise
                except Exception as exc:
                    if claimed_from_queue:
                        store.fail(
                            article,
                            f"Canary: {exc}",
                            max_attempts=args.max_product_attempts,
                            retryable=True,
                        )
                    raise RuntimeError(
                        f"Canary-этап остановлен на {article}: {exc}"
                    ) from exc
                added = store.complete(product) if claimed_from_queue else 0
                canary_done += 1
                status_bar.update("canary готов", article=product.article)
                LOG.info(
                    "[canary=%d/%d] %s | %s | новых ссылок=%d",
                    canary_done,
                    args.canary_products,
                    product.article,
                    product.name,
                    added,
                )
                if canary_done < args.canary_products:
                    time.sleep(
                        args.canary_delay
                        + random.uniform(0.0, args.canary_delay_jitter)
                    )
            if canary_done:
                LOG.info(
                    "Canary-этап пройден: %d карточек; основной сбор разрешён",
                    canary_done,
                )

        if args.sitemap_discovery:
            status_bar.update("проверка sitemap", article="sitemap.xml")
            try:
                sitemap = client.fetch(f"{BASE_URL}/sitemap.xml")
                sitemap_articles = parse_article_links(sitemap)
                added = store.add_articles(
                    sitemap_articles,
                    discovered_from="sitemap",
                    priority=80,
                )
                LOG.info(
                    "Sitemap discovery: найдено=%d, новых=%d",
                    len(sitemap_articles),
                    added,
                )
            except Exception as exc:  # noqa: BLE001 - sitemap дополняет, но не блокирует обход
                LOG.warning("Sitemap discovery пропущен: %s", exc)

        if args.concurrency != 1:
            LOG.info(
                "Синхронный режим: --concurrency=%d сохранён для совместимости, используется 1 worker",
                args.concurrency,
            )
        stop = threading.Event()
        completed_this_run = 0
        progress_lock = threading.Lock()

        def worker(worker_id: int) -> None:
            nonlocal completed_this_run
            while not stop.is_set():
                claim = store.claim_next(
                    max_attempts=args.max_product_attempts,
                    limit=args.limit,
                )
                if claim is None:
                    current = store.status_counts()
                    if args.limit and current.get("done", 0) >= args.limit:
                        stop.set()
                        return
                    if (
                        current.get("in_progress", 0) == 0
                        and store.claimable_count(args.max_product_attempts) == 0
                    ):
                        stop.set()
                        return
                    time.sleep(0.5)
                    continue

                article, url = claim
                status_bar.update("подготовка запроса", article=article)
                try:
                    product = fetch_product(article, url)
                except FileNotFoundError:
                    store.fail(
                        article,
                        "HTTP 404",
                        max_attempts=args.max_product_attempts,
                        retryable=False,
                        missing=True,
                    )
                    status_bar.update("карточка отсутствует", article=article)
                    LOG.warning("Карточка не найдена: %s", url)
                    continue
                except ProxyPoolCoolingDownError as exc:
                    store.defer(article, str(exc))
                    status_bar.update(
                        "временная пауза канала",
                        article=article,
                    )
                    stop.set()
                    raise
                except ProxyPoolUnavailableError:
                    store.fail(
                        article,
                        "Пул прокси недоступен",
                        max_attempts=args.max_product_attempts,
                        retryable=True,
                    )
                    status_bar.update(
                        "канал остановлен",
                        article=article,
                        protection="ОБНАРУЖЕНА",
                    )
                    stop.set()
                    raise
                except Exception as exc:  # noqa: BLE001 - ошибка сохраняется в SQLite
                    store.fail(
                        article,
                        str(exc),
                        max_attempts=args.max_product_attempts,
                        retryable=True,
                    )
                    status_bar.update("ошибка; будет повтор", article=article)
                    LOG.error("Ошибка %s: %s", url, exc)
                    continue

                added = store.complete(product)
                status_bar.update("карточка сохранена", article=product.article)
                with progress_lock:
                    completed_this_run += 1
                    current = store.status_counts()
                    done = current.get("done", 0)
                    if (
                        completed_this_run == 1
                        or completed_this_run % args.checkpoint_every == 0
                        or (args.limit and done >= args.limit)
                    ):
                        LOG.info(
                            "[worker=%d done=%d run=%d] %s | %s | фото=%d | "
                            "характеристики=%d | применения=%d | новых ссылок=%d | статусы=%s",
                            worker_id,
                            done,
                            completed_this_run,
                            product.article,
                            product.name,
                            len(product.image_urls),
                            len(product.characteristics),
                            len(product.applications),
                            added,
                            current,
                        )
                    if args.limit and done >= args.limit:
                        stop.set()

        worker(1)

    LOG.info("Сбор завершён; статусы SQLite: %s", store.status_counts())


def build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Парсер детальных карточек товаров www.frenkit.es"
    )
    parser.add_argument("--limit", type=int, default=50, help="0 = обход до исчерпания графа")
    parser.add_argument(
        "--seed",
        action="append",
        default=[],
        help="стартовый артикул; параметр можно повторять",
    )
    parser.add_argument("--seed-file", type=Path)
    parser.add_argument(
        "--seed-json",
        type=Path,
        help="JSON-массив товаров или артикулов, которые нужно поставить в очередь",
    )
    parser.add_argument("--no-default-seeds", action="store_true")
    parser.add_argument(
        "--import-json",
        type=Path,
        action="append",
        default=[],
        help="импортировать ранее собранные товары в SQLite; можно повторять",
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--fresh", action="store_true", help="создать новое состояние SQLite")
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="не выполнять HTTP-запросы, экспортировать готовые данные из SQLite",
    )
    parser.add_argument(
        "--articles-json",
        type=Path,
        default=DEFAULT_ARTICLES_PATH,
    )
    parser.add_argument(
        "--firefox",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="получать карточки синхронно через настоящий Firefox",
    )
    parser.add_argument(
        "--firefox-login-only",
        action="store_true",
        help="запустить Firefox, проверить/выполнить вход и завершиться без парсинга",
    )
    parser.add_argument(
        "--firefox-profile",
        type=Path,
        default=DEFAULT_FIREFOX_PROFILE,
    )
    parser.add_argument(
        "--firefox-binary",
        type=Path,
        default=DEFAULT_FIREFOX_BINARY,
    )
    parser.add_argument("--firefox-headless", action="store_true")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument(
        "--protection-dir",
        type=Path,
        default=DEFAULT_PROTECTION_DIR,
        help="HTML/PNG/JSON защитной страницы для просмотра перед дальнейшими действиями",
    )
    parser.add_argument("--proxy-file", type=Path, default=DEFAULT_PROXY_FILE)
    parser.add_argument(
        "--reserve-proxy-file",
        type=Path,
        default=DEFAULT_RESERVE_PROXY_FILE,
        help="дополнительный список host:port или host:port:login:password",
    )
    parser.add_argument(
        "--proxy-health",
        type=Path,
        default=DEFAULT_PROXY_HEALTH_PATH,
    )
    parser.add_argument("--no-proxy", action="store_true")
    parser.add_argument(
        "--direct-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="использовать IP компьютера только при недоступности всех прокси",
    )
    parser.add_argument("--direct-delay-min", type=float, default=60.0)
    parser.add_argument("--direct-delay-max", type=float, default=90.0)
    parser.add_argument("--direct-requests", type=int, default=10)
    parser.add_argument("--direct-rest", type=int, default=3600)
    parser.add_argument(
        "--wait-for-cooldown",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="не завершаться при карантине всех каналов, а безопасно ждать",
    )
    parser.add_argument(
        "--safe-mode",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="последовательная проверка, карантин подсетей и canary-карточки",
    )
    parser.add_argument(
        "--check-proxies",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--proxy-check-attempts", type=int, default=1)
    parser.add_argument("--proxy-check-delay", type=float, default=8.0)
    parser.add_argument("--proxy-check-jitter", type=float, default=7.0)
    parser.add_argument("--proxies-per-subnet", type=int, default=1)
    parser.add_argument("--proxy-block-cooldown", type=int, default=86400)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="совместимость со старыми командами; синхронный режим всегда использует 1 worker",
    )
    parser.add_argument("--request-interval", type=float, default=30.0)
    parser.add_argument("--request-jitter", type=float, default=15.0)
    parser.add_argument("--global-request-interval", type=float, default=12.0)
    parser.add_argument("--global-request-jitter", type=float, default=6.0)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--max-product-attempts", type=int, default=3)
    parser.add_argument("--proxy-quarantine", type=int, default=1800)
    parser.add_argument("--max-proxy-quarantine", type=int, default=86400)
    parser.add_argument("--canary-products", type=int, default=2)
    parser.add_argument("--canary-delay", type=float, default=30.0)
    parser.add_argument("--canary-delay-jitter", type=float, default=15.0)
    parser.add_argument("--checkpoint-every", type=int, default=25)
    parser.add_argument(
        "--status-bar",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="показывать живой прогресс, скорость, ETA и состояние защиты в терминале",
    )
    parser.add_argument(
        "--sitemap-discovery",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="совместимость: импортировать существующий --json; SQLite всегда возобновляется",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "frenkit_first_50.json",
    )
    parser.add_argument(
        "--xlsx",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "frenkit_first_50.xlsx",
    )
    parser.add_argument(
        "--preview",
        type=Path,
        default=PROJECT_DIR / ".artifact-verify" / "frenkit_first_50.png",
    )
    parser.add_argument(
        "--skip-xlsx",
        action="store_true",
        help="сохранить только JSON",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "frenkit_parser.log",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def configure_logging(path: Path, verbose: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    console = StatusAwareConsoleHandler(stream=sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=[console, file_handler],
        force=True,
    )


def run(args: argparse.Namespace) -> int:
    if args.firefox_login_only:
        with FrenkitFirefoxClient(
            profile_dir=args.firefox_profile,
            firefox_binary=args.firefox_binary,
            env_file=args.env_file,
            protection_dir=args.protection_dir,
            timeout=args.timeout,
            request_interval=0,
            request_jitter=0,
            direct_request_limit=args.direct_requests,
            direct_rest_seconds=args.direct_rest,
            health_store=None,
            block_cooldown_seconds=args.proxy_block_cooldown,
            headless=args.firefox_headless,
            status_callback=None,
        ):
            LOG.info(
                "Firefox-профиль готов, авторизация Frenkit подтверждена: %s",
                args.firefox_profile,
            )
        return 0

    store = initialize_store(args)
    health = (
        ProxyHealthStore(args.proxy_health)
        if not args.export_only and (not args.no_proxy or args.firefox)
        else None
    )
    try:
        if not args.export_only:
            while True:
                try:
                    collect(args, store, health)
                    break
                except ProxyPoolCoolingDownError as exc:
                    wait = min(exc.retry_after, 300.0)
                    LOG.warning(
                        "%s; следующая проверка через %.0f сек.",
                        exc,
                        wait,
                    )
                    time.sleep(wait)
        if args.check_only:
            return 0

        products = list(store.iter_products(limit=args.limit))
        if not products:
            LOG.error("В SQLite нет готовых карточек")
            return 2
        export_json(products, args.json)
        export_articles_json(store, args.articles_json)
        if not args.skip_xlsx:
            build_xlsx(args.json, args.xlsx, args.preview)
        counts = store.status_counts()
        LOG.info(
            "Готово: товаров=%d; статусы=%s; JSON=%s; XLSX=%s; артикулы=%s",
            len(products),
            counts,
            args.json,
            args.xlsx,
            args.articles_json,
        )
        if args.limit and len(products) < args.limit:
            LOG.warning("Собрано меньше лимита: %d из %d", len(products), args.limit)
            return 2
        return 0
    finally:
        if health:
            health.close()
        store.close()


def main() -> int:
    args = build_args()
    if args.firefox_login_only:
        args.firefox = True
    configure_logging(args.log, args.verbose)
    try:
        lock_path = args.state.with_suffix(args.state.suffix + ".lock")
        with SingleInstanceLock(lock_path):
            return run(args)
    except KeyboardInterrupt:
        LOG.warning(
            "Остановлено пользователем; прогресс сохранён в SQLite и продолжится автоматически"
        )
        return 130
    except ProtectionPageDetected as exc:
        LOG.error(
            "Сбор остановлен до просмотра защиты: HTML=%s; PNG=%s; JSON=%s",
            exc.html_path,
            exc.screenshot_path,
            exc.metadata_path,
        )
        return 3
    except Exception as exc:  # noqa: BLE001 - верхнеуровневое сообщение для CLI
        LOG.exception("Критическая ошибка: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
