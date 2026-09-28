"""Batching writer for the InfluxDB Cloud /api/v2/write endpoint.

Points are queued from the serial thread, batched by a background thread and
POSTed as line protocol, e.g.

    air_quality,item=coffee,session=20260921-101530 temp=30.21,co2=11267i 1758...
"""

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

        self.enabled = settings.influx_configured
        self.written = 0
        self.failed = 0
        self.last_error: Optional[str] = None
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
