"""Supabase Postgres connection (psycopg2 or pure-Python pg8000 + DATABASE_URL).

Windows Application Control often blocks psycopg2's compiled _psycopg.pyd
("DLL load failed ... An Application Control policy has blocked this file").
pg8000 has no compiled parts, so it is used automatically when psycopg2
cannot load. Force one with DATABASE_DRIVER=psycopg2 | pg8000.
"""

from __future__ import annotations

import logging
import os
import socket
import ssl
from contextlib import closing
from typing import Iterable, List, Sequence
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

DATABASE_HOST = os.getenv("DATABASE_HOST", "db.vatdjncvtcwqfpuhysqp.supabase.co")
DATABASE_PORT = int(os.getenv("DATABASE_PORT", "5432"))
DATABASE_NAME = os.getenv("DATABASE_NAME", "postgres")
DATABASE_USER = os.getenv("DATABASE_USER", "postgres")
DATABASE_POOLER_HOST = os.getenv(
    "DATABASE_POOLER_HOST", "aws-0-ap-southeast-1.pooler.supabase.com"
)
DATABASE_POOLER_PORT = int(os.getenv("DATABASE_POOLER_PORT", "5432"))


def _ipv4_hostaddr(host: str, port: int) -> str:
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"no IPv4 address for {host}")
    return infos[0][4][0]


def _has_ipv4(host: str, port: int) -> bool:
    try:
        _ipv4_hostaddr(host, port)
        return True
    except OSError:
        return False


def _project_ref(host: str) -> str:
    # db.<project-ref>.supabase.co
    parts = (host or "").split(".")
    if len(parts) >= 3 and parts[0] == "db":
        return parts[1]
    return ""


_driver_name: str | None = None
_driver_error: str | None = None


def _load_psycopg2():
    import psycopg2

    return psycopg2


def driver_name() -> str:
    """'psycopg2' or 'pg8000' — picked once per process."""
    global _driver_name, _driver_error
    if _driver_name:
        return _driver_name
    wanted = os.getenv("DATABASE_DRIVER", "auto").strip().lower()
    if wanted in ("", "auto", "psycopg2"):
        try:
            _load_psycopg2()
            _driver_name = "psycopg2"
            return _driver_name
        except (ImportError, OSError) as exc:
            _driver_error = str(exc)
            if wanted == "psycopg2":
                raise
            log.warning("psycopg2 unavailable (%s) — using pure-Python pg8000", exc)
    try:
        import pg8000.dbapi  # noqa: F401
    except ImportError as exc:
        hint = f" (psycopg2 failed: {_driver_error})" if _driver_error else ""
        raise ImportError(f"no Postgres driver: pip install pg8000{hint}") from exc
    _driver_name = "pg8000"
    return _driver_name


def connect_database(database_url: str | None = None):
    """Connect the way Supabase documents: DATABASE_URL.

    Direct db.*.supabase.co hosts are IPv6-only. This machine cannot route
    IPv6, so we fall back to the IPv4 session pooler when needed.
    """
    url = (database_url or os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise ValueError("DATABASE_URL is not set")
    parsed = urlparse(url)
    host = parsed.hostname or DATABASE_HOST
    port = parsed.port or DATABASE_PORT
    dbname = (parsed.path or "/postgres").lstrip("/") or DATABASE_NAME
    user = unquote(parsed.username or DATABASE_USER)
    password = unquote(parsed.password or os.getenv("DATABASE_PASSWORD") or "")

    if not _has_ipv4(host, port):
        project = _project_ref(host)
        host = DATABASE_POOLER_HOST
        port = DATABASE_POOLER_PORT
        if project and "." not in (user or ""):
            user = f"{user}.{project}"
        log.info("using IPv4 session pooler %s:%s (direct db host has no IPv4)", host, port)

    try:
        hostaddr = _ipv4_hostaddr(host, port)
    except OSError as exc:
        log.warning("IPv4 lookup failed (%s)", exc)
        hostaddr = None

    if driver_name() == "pg8000":
        conn = _open_pg8000(host, hostaddr, port, dbname, user, password)
    else:
        kwargs = {
            "host": host,
            "port": port,
            "dbname": dbname,
            "user": user,
            "password": password,
            "sslmode": "require",
            "connect_timeout": 15,
        }
        if hostaddr:
            kwargs["hostaddr"] = hostaddr
        conn = _load_psycopg2().connect(**kwargs)
    conn.autocommit = True
    return conn


def _open_pg8000(host, hostaddr, port, dbname, user, password):
    import pg8000.dbapi

    # Same as libpq sslmode=require: encrypted, certificate not verified.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return pg8000.dbapi.connect(
        host=hostaddr or host,
        port=port,
        database=dbname,
        user=user,
        password=password,
        ssl_context=context,
        timeout=15,
    )


# -- driver-neutral helpers (both drivers use %s placeholders) --------------
def fetch_dicts(conn, sql: str, params: Sequence = ()) -> List[dict]:
    with closing(conn.cursor()) as cur:
        cur.execute(sql, tuple(params))
        if cur.description is None:
            return []
        names = [col[0] for col in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def execute(conn, sql: str, params: Sequence = ()) -> int:
    with closing(conn.cursor()) as cur:
        cur.execute(sql, tuple(params))
        return cur.rowcount


def insert_rows(conn, sql: str, rows: Iterable[Sequence], page_size: int = 500) -> int:
    """Multi-row INSERT. `sql` contains a single 'VALUES %s' placeholder."""
    rows = [tuple(r) for r in rows]
    if not rows:
        return 0
    head, tail = sql.split("VALUES %s", 1)
    width = len(rows[0])
    group = "(" + ", ".join(["%s"] * width) + ")"
    inserted = 0
    with closing(conn.cursor()) as cur:
        for start in range(0, len(rows), page_size):
            page = rows[start:start + page_size]
            statement = f"{head}VALUES {', '.join([group] * len(page))}{tail}"
            cur.execute(statement, tuple(v for row in page for v in row))
            inserted += max(cur.rowcount, 0)
    return inserted
