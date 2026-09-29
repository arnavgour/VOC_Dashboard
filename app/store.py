"""Postgres (Supabase) cloud store for labelled VOC samples.

Keeps the same dashboard behaviour Influx used to provide: batched writes after
Save, session/item listing, previews, deletes, and training pulls. Measurement
names still isolate datasets the way Influx measurements did.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Union
from urllib.parse import urlparse, urlunparse

from .config import Settings

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS voc_samples (
  measurement text NOT NULL,
  timestamp_ns bigint NOT NULL,
  ts timestamptz NOT NULL,
  item text NOT NULL,
  session text NOT NULL,
  version text NOT NULL DEFAULT '',
  fields jsonb NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (measurement, session, timestamp_ns)
);
CREATE INDEX IF NOT EXISTS voc_samples_item_idx
  ON voc_samples (measurement, lower(item));
CREATE INDEX IF NOT EXISTS voc_samples_session_idx
  ON voc_samples (measurement, session);
CREATE INDEX IF NOT EXISTS voc_samples_ts_idx
  ON voc_samples (measurement, ts DESC);
"""

INSERT_SQL = """
INSERT INTO voc_samples (measurement, timestamp_ns, ts, item, session, version, fields)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (measurement, session, timestamp_ns) DO UPDATE SET
  item = EXCLUDED.item,
  version = EXCLUDED.version,
  fields = EXCLUDED.fields,
  ts = EXCLUDED.ts
"""


def _clean_tag(value) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text in ("", "nan", "None", "<NA>") else text


def _json_cell(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if value is None or (isinstance(value, float) and value != value):
        return ""
    if hasattr(value, "item") and not isinstance(value, (bytes, str)):
        try:
            return value.item()
        except (ValueError, AttributeError):
            pass
    return value


def parse_lookback(spec: str) -> timedelta:
    text = (spec or "365d").strip().lower()
    if text.endswith("ms") and text[:-2].isdigit():
        return timedelta(milliseconds=int(text[:-2]))
    amount = text[:-1]
    unit = text[-1:] if text else "d"
    try:
        number = float(amount) if amount else 365.0
    except ValueError:
        return timedelta(days=365)
    if unit == "s":
        return timedelta(seconds=number)
    if unit == "m":
        return timedelta(minutes=number)
    if unit == "h":
        return timedelta(hours=number)
    if unit == "w":
        return timedelta(weeks=number)
    return timedelta(days=number)


def lookback_start(spec: str) -> datetime:
    return datetime.now(timezone.utc) - parse_lookback(spec)


def redacted_url(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    if parsed.username:
        host = f"{parsed.username}:***@{host}"
    return urlunparse((parsed.scheme, host, parsed.path, "", parsed.query, ""))


def ns_to_datetime(timestamp_ns: int) -> datetime:
    return datetime.fromtimestamp(int(timestamp_ns) / 1e9, tz=timezone.utc)


def build_point(
    measurement: str,
    item: str,
    session: str,
    version: str,
    sample: Dict[str, Union[float, int, str]],
    int_fields: Iterable[str],
    timestamp_ns: int,
) -> dict:
    ints = set(int_fields)
    fields = {}
    for name, value in (sample or {}).items():
        if value is None or name == "version":
            continue
        if isinstance(value, str):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number != number:
            continue
        fields[name] = int(round(number)) if name in ints else number
    if not fields:
        raise ValueError("sample has no numeric fields")
    return {
        "measurement": measurement,
        "timestamp_ns": int(timestamp_ns),
        "item": item,
        "session": session,
        "version": (version or "").strip(),
        "fields": fields,
    }


class CloudStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._queue: "queue.Queue[dict]" = queue.Queue(maxsize=50_000)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._schema_lock = threading.Lock()
        self._schema_ready = False

        self.enabled = settings.database_configured
        self.written = 0
        self.failed = 0
        self.last_error: Optional[str] = None
        self.last_query_error: Optional[str] = None
        self.last_write_at: Optional[float] = None
        self._failed_path = os.path.join(settings.data_dir, "cloud_failed.log")

    def start(self) -> None:
        if not self.enabled or self._thread:
            return
        try:
            self._ensure_schema()
        except Exception as exc:
            self.last_error = str(exc)
            log.error("supabase schema setup failed: %s", exc)
        self._thread = threading.Thread(target=self._run, name="cloud-writer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def enqueue(self, point: dict) -> None:
        if not self.enabled:
            return
        try:
            self._queue.put_nowait(point)
        except queue.Full:
            self.failed += 1
            self.last_error = "local queue full, dropping points"

    def delete_session(self, session_id: str) -> dict:
        session_id = (session_id or "").strip()
        if not session_id:
            return {"ok": False, "skipped": True, "reason": "no session id"}
        return self._delete("session = %s", (session_id,), f"session={session_id}")

    def delete_item(self, item: str) -> dict:
        item = (item or "").strip()
        if not item:
            return {"ok": False, "skipped": True, "reason": "no item"}
        return self._delete("lower(item) = %s", (item.casefold(),), f"item={item}")

    def _delete(self, where: str, params: tuple, label: str) -> dict:
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "database not configured"}
        sql = (
            f"DELETE FROM voc_samples WHERE measurement = %s AND {where}"
        )
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(sql, (self.settings.measurement, *params))
                    deleted = cur.rowcount
            self.last_error = None
            log.info("supabase delete ok (%s, %s rows)", label, deleted)
            return {"ok": True, "deleted": deleted, "predicate": label}
        except Exception as exc:
            self.last_error = f"delete {type(exc).__name__}: {exc}"
            log.error("supabase delete failed: %s", self.last_error)
            return {"ok": False, "error": self.last_error, "predicate": label}

    def session_versions(self, lookback: Optional[str] = None) -> Dict[str, str]:
        if not self.enabled:
            return {}
        start = lookback_start(lookback or self.settings.data_lookback)
        sql = """
            SELECT session, MAX(version) AS version
            FROM voc_samples
            WHERE measurement = %s AND ts >= %s AND version <> ''
            GROUP BY session
        """
        try:
            rows = self._fetch(sql, (self.settings.measurement, start))
            self.last_query_error = None
        except Exception as exc:
            self.last_query_error = str(exc)
            log.warning("supabase version query failed: %s", exc)
            return {}
        return {row["session"]: row["version"] for row in rows if row.get("session") and row.get("version")}

    def list_versions(self) -> List[str]:
        if not self.enabled:
            return []
        start = lookback_start(self.settings.data_lookback)
        sql = """
            SELECT DISTINCT version
            FROM voc_samples
            WHERE measurement = %s AND ts >= %s AND version <> ''
            ORDER BY version
        """
        try:
            rows = self._fetch(sql, (self.settings.measurement, start))
            self.last_query_error = None
        except Exception as exc:
            self.last_query_error = str(exc)
            log.warning("supabase versions failed: %s", exc)
            return []
        return [row["version"] for row in rows if row.get("version")]

    def list_sessions(self) -> List[dict]:
        if not self.enabled:
            return []
        start = lookback_start(self.settings.data_lookback)
        sql = """
            SELECT item, session,
                   COUNT(*)::int AS samples,
                   COALESCE(MAX(NULLIF(version, '')), '') AS version,
                   EXTRACT(EPOCH FROM MAX(ts)) AS modified
            FROM voc_samples
            WHERE measurement = %s AND ts >= %s
            GROUP BY item, session
            ORDER BY MAX(ts) DESC
        """
        try:
            records = self._fetch(sql, (self.settings.measurement, start))
            self.last_query_error = None
        except Exception as exc:
            self.last_query_error = str(exc)
            log.warning("supabase list failed: %s", exc)
            return []
        rows = []
        for rec in records:
            session_id = _clean_tag(rec.get("session"))
            if not session_id:
                continue
            modified = rec.get("modified")
            try:
                modified = float(modified) if modified is not None else None
            except (TypeError, ValueError):
                modified = None
            rows.append(
                {
                    "file": f"cloud.{session_id}.csv",
                    "source": "cloud",
                    "item": _clean_tag(rec.get("item")) or "unlabelled",
                    "session": session_id,
                    "version": _clean_tag(rec.get("version")),
                    "samples": int(rec.get("samples") or 0),
                    "size": 0,
                    "modified": modified,
                }
            )
        return rows

    def preview_session(self, session_id: str, limit: int = 200) -> dict:
        session_id = (session_id or "").strip()
        if not session_id:
            raise ValueError("session id is required")
        preview = self._preview("session = %s", (session_id,), limit)
        preview["file"] = f"cloud.{session_id}.csv"
        preview["version"] = self.session_versions().get(session_id, "")
        return preview

    def preview_item(self, item: str, limit: int = 200, aliases: Optional[List[str]] = None) -> dict:
        item = (item or "").strip()
        names = [str(name).strip() for name in (aliases or [item]) if str(name).strip()]
        if not names:
            raise ValueError("item name is required")
        folded = [name.casefold() for name in names]
        preview = self._preview("lower(item) = ANY(%s)", (folded,), limit)
        preview["item"] = item
        return preview

    def load_training_frame(self, version: Optional[str] = None):
        pd = _pandas()
        if not self.enabled:
            return pd.DataFrame()
        start = lookback_start(self.settings.train_lookback)
        sql = """
            SELECT ts, item, session, version, fields
            FROM voc_samples
            WHERE measurement = %s AND ts >= %s
        """
        params: list = [self.settings.measurement, start]
        if version:
            sql += " AND version = %s"
            params.append(version)
        sql += " ORDER BY ts"
        try:
            records = self._fetch(sql, tuple(params))
            self.last_query_error = None
        except Exception as exc:
            self.last_query_error = str(exc)
            log.warning("supabase training query failed: %s", exc)
            return pd.DataFrame()
        if not records:
            return pd.DataFrame()
        rows = []
        for rec in records:
            fields = rec.get("fields") or {}
            if isinstance(fields, str):
                try:
                    fields = json.loads(fields)
                except json.JSONDecodeError:
                    fields = {}
            row = {
                "_time": rec.get("ts"),
                "item": rec.get("item"),
                "session": rec.get("session"),
                "version": rec.get("version") or "",
            }
            if isinstance(fields, dict):
                row.update(fields)
            rows.append(row)
        return pd.DataFrame(rows)

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "backend": "supabase",
            "queued": self._queue.qsize(),
            "written": self.written,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_query_error": self.last_query_error,
            "last_write_at": self.last_write_at,
            "url": redacted_url(self.settings.database_url) if self.enabled else None,
            "measurement": self.settings.measurement,
        }

    def _preview(self, where: str, params: tuple, limit: int) -> dict:
        if not self.enabled:
            raise RuntimeError("database not configured")
        start = lookback_start(self.settings.data_lookback)
        sql = f"""
            SELECT ts, timestamp_ns, item, session, version, fields
            FROM voc_samples
            WHERE measurement = %s AND ts >= %s AND {where}
            ORDER BY ts
            LIMIT %s
        """
        try:
            records = self._fetch(sql, (self.settings.measurement, start, *params, int(limit)))
            self.last_query_error = None
        except Exception as exc:
            self.last_query_error = str(exc)
            raise RuntimeError(self.last_query_error) from exc
        field_names = list(self.settings.field_names)
        extra = []
        for rec in records:
            fields = rec.get("fields") or {}
            if isinstance(fields, dict):
                for key in fields:
                    if key not in field_names and key not in extra and key != "version":
                        extra.append(key)
        columns = ["_time", "_measurement", "item", "session", "version"] + field_names + extra
        rows = []
        for rec in records:
            fields = rec.get("fields") or {}
            if not isinstance(fields, dict):
                fields = {}
            mapped = {
                "_time": _json_cell(rec.get("ts")),
                "_measurement": self.settings.measurement,
                "item": rec.get("item") or "",
                "session": rec.get("session") or "",
                "version": rec.get("version") or "",
            }
            for name in field_names + extra:
                mapped[name] = _json_cell(fields.get(name, ""))
            rows.append([mapped[col] for col in columns])
        return {
            "source": "cloud",
            "columns": columns,
            "rows": rows,
            "total": len(rows),
            "limit": limit,
        }

    def _connect(self):
        from .db import connect_database

        return connect_database(self.settings.database_url)

    def _ensure_schema(self, conn=None) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            owned = conn is None
            if owned:
                conn = self._connect()
            try:
                with conn.cursor() as cur:
                    for statement in SCHEMA_SQL.split(";"):
                        stmt = statement.strip()
                        if stmt:
                            cur.execute(stmt)
                self._schema_ready = True
            finally:
                if owned:
                    conn.close()

    def _fetch(self, sql: str, params: tuple) -> List[dict]:
        from psycopg2.extras import RealDictCursor

        conn = self._connect()
        try:
            self._ensure_schema(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def _run(self) -> None:
        batch: List[dict] = []
        deadline = time.monotonic() + self.settings.flush_interval_s
        while not self._stop.is_set() or not self._queue.empty():
            timeout = max(0.0, deadline - time.monotonic())
            try:
                batch.append(self._queue.get(timeout=timeout or 0.05))
            except queue.Empty:
                pass
            due = time.monotonic() >= deadline or len(batch) >= self.settings.batch_size
            if batch and due:
                self._post(batch)
                batch = []
            if due:
                deadline = time.monotonic() + self.settings.flush_interval_s
        if batch:
            self._post(batch)

    def _post(self, batch: List[dict]) -> None:
        from psycopg2.extras import Json

        rows = []
        for point in batch:
            try:
                rows.append(
                    (
                        point["measurement"],
                        int(point["timestamp_ns"]),
                        ns_to_datetime(point["timestamp_ns"]),
                        point["item"],
                        point["session"],
                        point.get("version") or "",
                        Json(point.get("fields") or {}),
                    )
                )
            except Exception as exc:
                log.warning("skipping cloud point: %s", exc)
        if not rows:
            return
        for attempt in range(3):
            conn = None
            try:
                conn = self._connect()
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.executemany(INSERT_SQL, rows)
                self.written += len(rows)
                self.last_write_at = time.time()
                self.last_error = None
                return
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(2**attempt)
            finally:
                if conn is not None:
                    conn.close()
        self.failed += len(rows)
        log.error("supabase write failed: %s", self.last_error)
        self._spool_to_disk(batch)

    def _spool_to_disk(self, batch: List[dict]) -> None:
        try:
            os.makedirs(self.settings.data_dir, exist_ok=True)
            with open(self._failed_path, "a", encoding="utf-8") as handle:
                for point in batch:
                    handle.write(json.dumps(point, default=str) + "\n")
        except OSError as exc:
            log.error("could not spool failed points: %s", exc)


def _pandas():
    import pandas as pd
    return pd
