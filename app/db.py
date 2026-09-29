"""Supabase Postgres connection (psycopg2 + DATABASE_URL)."""

from __future__ import annotations

import logging
import os
import socket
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


def connect_database(database_url: str | None = None):
    """Connect the way Supabase documents: psycopg2 + DATABASE_URL.

    Direct db.*.supabase.co hosts are IPv6-only. This machine cannot route
    IPv6, so we fall back to the IPv4 session pooler when needed.
    """
    import psycopg2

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

    kwargs = {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": user,
        "password": password,
        "sslmode": "require",
        "connect_timeout": 15,
    }
    try:
        kwargs["hostaddr"] = _ipv4_hostaddr(host, port)
    except OSError as exc:
        log.warning("IPv4 lookup failed (%s)", exc)
    return _open(psycopg2, kwargs)


def _open(psycopg2, kwargs):
    conn = psycopg2.connect(**kwargs)
    conn.autocommit = True
    return conn
