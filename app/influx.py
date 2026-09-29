"""Batching writer for the InfluxDB Cloud /api/v2/write endpoint.

Points are queued from the serial thread, batched by a background thread and
POSTed as line protocol, e.g.

    air_quality,item=coffee,session=20260921-101530 temp=30.21,co2=11267i 1758...
"""

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Union

import requests

from .config import Settings

log = logging.getLogger(__name__)

PRECISION_DIVISOR = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000}


def ssl_ca_cert() -> Optional[str]:
    try:
        import certifi
        return certifi.where()
    except Exception:
        return None


def make_influx_client(settings: Settings, timeout: int = 20_000):
    from influxdb_client import InfluxDBClient

    kwargs = {
        "url": settings.influx_url,
        "token": settings.influx_token,
        "org": settings.influx_org,
        "timeout": timeout,
    }
    ca = ssl_ca_cert()
    if ca:
        kwargs["ssl_ca_cert"] = ca
    return InfluxDBClient(**kwargs)


def escape_predicate_value(value: str) -> str:
    """Escape a tag/measurement value for the InfluxDB v2 delete predicate."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def tag_predicate(measurement: str, tag: str, value: str) -> str:
    return (
        f'_measurement="{escape_predicate_value(measurement)}" '
        f'AND {tag}="{escape_predicate_value(value)}"'
    )


def escape_key(value: str) -> str:
    """Escape a measurement name, tag key, tag value or field key."""
    return value.replace("\\", "\\\\").replace(",", r"\,").replace("=", r"\=").replace(" ", r"\ ")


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


def numeric_field_predicate(field_names: Iterable[str]) -> str:
    """Flux predicate that keeps only numeric sensor fields.

    Version is stored as a string field. Passing it through toFloat() fails with
    'cannot convert string "v1" to Float' on InfluxDB Cloud.
    """
    names = [name for name in field_names if name and name != "version"]
    if not names:
        return 'r._field != "version"'
    inner = " or ".join(f"r._field == {json.dumps(name)}" for name in names)
    return f"({inner})"


def build_line(
    measurement: str,
    tags: Dict[str, str],
    fields: Dict[str, Union[float, str]],
    int_fields: Iterable[str],
    timestamp_ns: int,
    precision: str = "ns",
) -> str:
    int_fields = set(int_fields)

    key = escape_key(measurement)
    for tag_key, tag_value in tags.items():
        if tag_value is None or tag_value == "":
            continue
        key += f",{escape_key(str(tag_key))}={escape_key(str(tag_value))}"

    parts = []
    for name, value in fields.items():
        if value is None:
            continue
        if isinstance(value, str):
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'{escape_key(name)}="{escaped}"')
        elif name in int_fields:
            parts.append(f"{escape_key(name)}={int(round(value))}i")
        else:
            parts.append(f"{escape_key(name)}={value}")
    if not parts:
        raise ValueError("line protocol requires at least one field")

    ts = timestamp_ns // PRECISION_DIVISOR.get(precision, 1)
    return f"{key} {','.join(parts)} {ts}"


class InfluxWriter:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=50_000)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._session = requests.Session()
        ca = ssl_ca_cert()
        if ca:
            self._session.verify = ca

        self.enabled = settings.influx_configured
        self.written = 0
        self.failed = 0
        self.last_error: Optional[str] = None
        self.last_query_error: Optional[str] = None
        self.last_write_at: Optional[float] = None

        self._failed_path = os.path.join(settings.data_dir, "influx_failed.log")

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="influx-writer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    # -- producer side -----------------------------------------------------
    def enqueue(self, line: str) -> None:
        if not self.enabled:
            return
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            self.failed += 1
            self.last_error = "local queue full, dropping points"

    def delete_session(self, session_id: str) -> dict:
        session_id = (session_id or "").strip()
        if not session_id:
            return {"ok": False, "skipped": True, "reason": "no session id"}
        return self.delete_predicate(
            tag_predicate(self.settings.influx_measurement, "session", session_id)
        )

    def delete_item(self, item: str) -> dict:
        item = (item or "").strip()
        if not item:
            return {"ok": False, "skipped": True, "reason": "no item"}
        return self.delete_predicate(
            tag_predicate(self.settings.influx_measurement, "item", item)
        )

    def delete_predicate(self, predicate: str) -> dict:
        """POST /api/v2/delete for every point matching the tag predicate."""
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "influx not configured"}
        start, stop = self._delete_window()
        payload = {"start": start, "stop": stop, "predicate": predicate}
        headers = {
            "Authorization": f"Token {self.settings.influx_token}",
            "Content-Type": "application/json",
        }
        try:
            resp = self._session.post(
                self.settings.delete_url, json=payload, headers=headers, timeout=30
            )
        except requests.RequestException as exc:
            self.last_error = f"delete {type(exc).__name__}: {exc}"
            log.error("influx delete failed: %s", self.last_error)
            return {"ok": False, "error": self.last_error, "predicate": predicate}
        if resp.status_code in (200, 204):
            log.info("influx delete ok (%s)", predicate)
            return {"ok": True, "predicate": predicate, "start": start, "stop": stop}
        self.last_error = f"delete HTTP {resp.status_code}: {resp.text[:300]}"
        log.error("influx delete failed: %s", self.last_error)
        return {"ok": False, "error": self.last_error, "predicate": predicate}

    def query_data_frame(self, query: str):
        if not self.enabled:
            return None
        try:
            import warnings
            from influxdb_client.client.warnings import MissingPivotFunction

            warnings.simplefilter("ignore", MissingPivotFunction)
            with make_influx_client(self.settings) as client:
                result = client.query_api().query_data_frame(query)
        except Exception as exc:
            self.last_query_error = str(exc)
            log.warning("influx query failed: %s", exc)
            return None
        self.last_query_error = None
        if isinstance(result, list):
            import pandas as pd

            if not result:
                return pd.DataFrame()
            return pd.concat(result, ignore_index=True)
        return result

    def session_versions(self, lookback: Optional[str] = None) -> Dict[str, str]:
        """Map session id -> version string from the version *field* (not a tag).

        InfluxDB Cloud serverless only indexes tags `item` and `session`. Version
        is written as a string field, so it must be queried separately.
        """
        if not self.enabled:
            return {}
        bucket = json.dumps(self.settings.influx_bucket)
        meas = json.dumps(self.settings.influx_measurement)
        window = lookback or self.settings.data_lookback
        query = (
            f"from(bucket: {bucket})\n"
            f"  |> range(start: -{window})\n"
            f'  |> filter(fn: (r) => r._measurement == {meas} and r._field == "version")\n'
            '  |> group(columns: ["session"])\n'
            "  |> last()\n"
        )
        frame = self.query_data_frame(query)
        if frame is None or getattr(frame, "empty", True) or "_value" not in frame.columns:
            return {}
        out: Dict[str, str] = {}
        for _, rec in frame.iterrows():
            session_id = _clean_tag(rec.get("session"))
            version = _clean_tag(rec.get("_value"))
            if session_id and version:
                out[session_id] = version
        return out

    def list_sessions(self) -> List[dict]:
        """One row per item+session in the cloud bucket."""
        if not self.enabled:
            return []
        bucket = json.dumps(self.settings.influx_bucket)
        meas = json.dumps(self.settings.influx_measurement)
        lookback = self.settings.data_lookback
        query = (
            f"from(bucket: {bucket})\n"
            f"  |> range(start: -{lookback})\n"
            f"  |> filter(fn: (r) => r._measurement == {meas} and r._field == \"temp\")\n"
            '  |> group(columns: ["item", "session"])\n'
            "  |> count()\n"
        )
        frame = self.query_data_frame(query)
        if frame is None or getattr(frame, "empty", True):
            return []
        versions = self.session_versions(lookback)
        rows = []
        for _, rec in frame.iterrows():
            item = _clean_tag(rec.get("item"))
            session_id = _clean_tag(rec.get("session"))
            if not session_id:
                continue
            samples = rec.get("_value")
            try:
                samples = int(samples)
            except (TypeError, ValueError):
                samples = 0
            rows.append(
                {
                    "file": f"cloud.{session_id}.csv",
                    "source": "cloud",
                    "item": item or "unlabelled",
                    "session": session_id,
                    "version": versions.get(session_id, ""),
                    "samples": samples,
                    "size": 0,
                    "modified": None,
                }
            )
        rows.sort(key=lambda r: r["session"], reverse=True)
        return rows

    def _preview_tagged(self, tag_filter: str, limit: int = 200) -> dict:
        bucket = json.dumps(self.settings.influx_bucket)
        meas = json.dumps(self.settings.influx_measurement)
        lookback = self.settings.data_lookback
        fields = numeric_field_predicate(self.settings.field_names)
        query = (
            f"from(bucket: {bucket})\n"
            f"  |> range(start: -{lookback})\n"
            f"  |> filter(fn: (r) => r._measurement == {meas} and {tag_filter} and {fields})\n"
            "  |> toFloat()\n"
            '  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
            "  |> group()\n"
            '  |> sort(columns: ["_time"])\n'
            f"  |> limit(n: {int(limit)})\n"
        )
        frame = self.query_data_frame(query)
        if frame is None:
            raise RuntimeError(self.last_query_error or "could not query samples")
        versions = self.session_versions(lookback)
        skip = {"result", "table", "_start", "_stop"}
        columns = [c for c in frame.columns if c not in skip]
        if "version" not in columns:
            columns.append("version")
        rows = []
        for _, rec in frame.iterrows():
            session_id = _clean_tag(rec["session"] if "session" in rec.index else "")
            row = []
            for col in columns:
                if col == "version":
                    value = versions.get(session_id, "")
                    if not value and col in rec.index:
                        value = _clean_tag(rec[col])
                else:
                    value = _json_cell(rec[col])
                row.append(value)
            rows.append(row)
        return {
            "source": "cloud",
            "columns": columns,
            "rows": rows,
            "total": len(rows),
            "limit": limit,
        }

    def preview_session(self, session_id: str, limit: int = 200) -> dict:
        session_id = (session_id or "").strip()
        if not session_id:
            raise ValueError("session id is required")
        preview = self._preview_tagged(f"r.session == {json.dumps(session_id)}", limit)
        preview["file"] = f"cloud.{session_id}.csv"
        preview["version"] = self.session_versions().get(session_id, "")
        return preview

    def preview_item(self, item: str, limit: int = 200, aliases: Optional[List[str]] = None) -> dict:
        item = (item or "").strip()
        names = [str(name).strip() for name in (aliases or [item]) if str(name).strip()]
        if not names:
            raise ValueError("item name is required")
        if len(names) == 1:
            tag_filter = f"r.item == {json.dumps(names[0])}"
        else:
            inner = " or ".join(f"r.item == {json.dumps(name)}" for name in names)
            tag_filter = f"({inner})"
        preview = self._preview_tagged(tag_filter, limit)
        preview["item"] = item
        return preview

    @staticmethod
    def _delete_window() -> tuple:
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=3650)
        stop = now + timedelta(days=1)
        return (
            start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            stop.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "queued": self._queue.qsize(),
            "written": self.written,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_query_error": self.last_query_error,
            "last_write_at": self.last_write_at,
            "url": self.settings.write_url if self.enabled else None,
        }

    # -- consumer side -----------------------------------------------------
    def _run(self) -> None:
        batch: List[str] = []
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

    def _post(self, batch: List[str]) -> None:
        body = "\n".join(batch).encode("utf-8")
        headers = {
            "Authorization": f"Token {self.settings.influx_token}",
            "Content-Type": "text/plain; charset=utf-8",
        }

        for attempt in range(3):
            try:
                resp = self._session.post(
                    self.settings.write_url, data=body, headers=headers, timeout=15
                )
            except requests.RequestException as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code in (200, 204):
                    self.written += len(batch)
                    self.last_write_at = time.time()
                    self.last_error = None
                    return
                self.last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                # 4xx other than rate limiting will fail identically on retry.
                if 400 <= resp.status_code < 500 and resp.status_code != 429:
                    break
            time.sleep(2**attempt)

        self.failed += len(batch)
        log.error("influx write failed: %s", self.last_error)
        self._spool_to_disk(batch)

    def _spool_to_disk(self, batch: List[str]) -> None:
        """Keep rejected points so a session is never silently lost."""
        try:
            os.makedirs(self.settings.data_dir, exist_ok=True)
            with open(self._failed_path, "a", encoding="utf-8") as handle:
                handle.write("\n".join(batch) + "\n")
        except OSError as exc:
            log.error("could not spool failed points: %s", exc)
