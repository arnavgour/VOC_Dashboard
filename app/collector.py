"""Ties a sample source, the label/session state, the CSV archive and the
cloud database together.

Samples always stream to the dashboard. A labelled session only buffers them in
memory. CSV and Supabase writes happen after the user clicks Save; Reject (or
starting over without saving) drops the take.
"""

import csv
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .config import Settings
from .store import CloudStore, build_point
from .labels import canonical_item, pick_display_name
from .wio_lcd import PING_INTERVAL_S, WioLcd

log = logging.getLogger(__name__)

SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]+")


def is_cloud_recording(filename: str) -> bool:
    name = os.path.basename(filename or "")
    return name.startswith("cloud.") and name.endswith(".csv")


def cloud_session_id(filename: str) -> str:
    name = os.path.basename(filename)
    return name[len("cloud."):-len(".csv")]


def slugify(label: str) -> str:
    return SAFE_LABEL.sub("_", label.strip()).strip("_") or "_unknown"


@dataclass
class Session:
    item: str
    session_id: str
    version: str = ""
    notes: str = ""
    started_at: float = field(default_factory=time.time)
    stopped_at: Optional[float] = None
    duration_s: Optional[float] = None
    samples: int = 0
    csv_path: Optional[str] = None
    columns: List[str] = field(default_factory=list)
    rows: List[Tuple[int, Dict[str, float]]] = field(default_factory=list)

    @property
    def elapsed(self) -> float:
        end = self.stopped_at if self.stopped_at is not None else time.time()
        return end - self.started_at

    @property
    def expired(self) -> bool:
        return self.duration_s is not None and self.elapsed >= self.duration_s

    def as_dict(self) -> dict:
        return {
            "item": self.item,
            "session_id": self.session_id,
            "version": self.version,
            "notes": self.notes,
            "started_at": self.started_at,
            "elapsed_s": round(self.elapsed, 1),
            "duration_s": self.duration_s,
            "samples": self.samples,
            "csv_path": self.csv_path,
        }


class Collector:
    def __init__(self, settings: Settings, cloud: CloudStore):
        self.settings = settings
        self.cloud = cloud
        self.influx = cloud
        self.broadcast: Optional[Callable[[dict], None]] = None

        self._lock = threading.Lock()
        self.session: Optional[Session] = None
        self.pending: Optional[Session] = None
        self.item: str = ""          # label staged for the next recording
        self.notes: str = ""
        self.columns: List[str] = list(settings.field_names)
        self.last_sample: Optional[Dict[str, float]] = None
        self.last_sample_at: Optional[float] = None
        self.total_samples = 0
        self.source_state = "starting"
        self.source_mode = "serial"   # "serial" | "simulate"
        self.source_error: Optional[str] = None
        self.raw_tail: List[str] = []

        self._csv_file = None
        self._csv_writer: Optional[csv.writer] = None
        self.predict_fn: Optional[Callable[[Dict[str, float]], Optional[dict]]] = None
        self.on_session_end: Optional[Callable[[Session], None]] = None
        self.device_write: Optional[Callable[[str], bool]] = None
        self.lcd = WioLcd()
        self.lcd_enabled = False
        self._lcd_ping_stop = threading.Event()
        self._lcd_ping_thread: Optional[threading.Thread] = None

    # -- label & session control ------------------------------------------
    def set_label(self, item: str, notes: Optional[str] = None) -> None:
        with self._lock:
            self.item = item.strip()
            if notes is not None:
                self.notes = notes.strip()
            target = self.session or self.pending
            if target:
                target.item = self.item
                if notes is not None:
                    target.notes = self.notes

    def start_session(
        self, item: Optional[str] = None, notes: Optional[str] = None,
        duration_s: Optional[float] = None, version: Optional[str] = None,
    ) -> Session:
        label = (item or self.item).strip()
        if not label:
            raise ValueError("an item/smell label is required before recording")

        self.abandon_unsaved()
        with self._lock:
            self.item = label
            if notes is not None:
                self.notes = notes.strip()
            session = Session(
                item=label,
                session_id=time.strftime("%Y%m%d-%H%M%S"),
                version=(version or "").strip(),
                notes=self.notes,
                duration_s=duration_s,
                columns=list(self.columns),
            )
            self.session = session
            return session

    def finish_recording(self) -> Optional[Session]:
        """Stop capturing and hold the take until Save or Reject."""
        with self._lock:
            session = self.session
            self.session = None
            if session:
                session.stopped_at = time.time()
                if self.pending is not None and self.pending is not session:
                    log.info(
                        "discarding previous unsaved recording '%s' (%s samples)",
                        self.pending.item, self.pending.samples,
                    )
                self.pending = session
            else:
                session = self.pending
        if session and self.broadcast:
            self.broadcast(
                {
                    "type": "session",
                    "session": None,
                    "recording": False,
                    "pending": session.as_dict(),
                }
            )
        return session

    def commit_pending(
        self,
        item: Optional[str] = None,
        notes: Optional[str] = None,
        version: Optional[str] = None,
    ) -> Optional[Session]:
        with self._lock:
            session = self.pending
            if session is None:
                return None
            if item is not None and item.strip():
                session.item = item.strip()
                self.item = session.item
            if notes is not None:
                session.notes = notes.strip()
                self.notes = session.notes
            if version is not None:
                session.version = version.strip()
        try:
            if session.rows:
                self._persist_session(session)
        except Exception:
            log.exception("failed to save recording '%s'", session.item)
            raise
        with self._lock:
            if self.pending is session:
                self.pending = None
        log.info(
            "saved recording '%s' (%s samples, session %s) -> %s",
            session.item, session.samples, session.session_id, session.csv_path,
        )
        if self.on_session_end:
            self.on_session_end(session)
        return session

    def reject_pending(self) -> Optional[Session]:
        with self._lock:
            session = self.pending
            self.pending = None
        if session:
            log.info(
                "rejected recording '%s' (%s samples, session %s)",
                session.item, session.samples, session.session_id,
            )
            if self.broadcast:
                self.broadcast(
                    {
                        "type": "session",
                        "session": None,
                        "recording": False,
                        "pending": None,
                        "discarded": session.as_dict(),
                    }
                )
        return session

    def abandon_unsaved(self) -> None:
        """Drop an in-progress take and any unsaved review (new start, source change, shutdown)."""
        with self._lock:
            live = self.session
            pending = self.pending
            self.session = None
            self.pending = None
            self._close_csv()
        dropped = live or pending
        if live:
            log.info("discarded in-progress recording '%s' (%s samples)", live.item, live.samples)
        if pending:
            log.info("discarded unsaved recording '%s' (%s samples)", pending.item, pending.samples)
        if dropped and self.broadcast:
            self.broadcast(
                {
                    "type": "session",
                    "session": None,
                    "recording": False,
                    "pending": None,
                    "discarded": dropped.as_dict(),
                }
            )

    def stop_session(self) -> Optional[Session]:
        """Compatibility: end without saving (source switch / shutdown)."""
        self.abandon_unsaved()
        return None

    # -- sample ingestion --------------------------------------------------
    def on_sample(self, sample: Dict[str, float]) -> None:
        timestamp_ns = time.time_ns()
        recording = False
        item = None
        expired = False

        with self._lock:
            self.total_samples += 1
            self.last_sample = sample
            self.last_sample_at = timestamp_ns / 1e9
            if list(sample.keys()) != self.columns:
                self.columns = list(sample.keys())
            session = self.session
            if session:
                session.samples += 1
                session.rows.append((timestamp_ns, dict(sample)))
                recording = True
                item = session.item
                expired = session.expired

        if expired:
            self.finish_recording()
            recording = False

        prediction = self.predict_fn(sample) if self.predict_fn else None
        if self.lcd_enabled:
            self.lcd.show_prediction(prediction)

        if self.broadcast:
            self.broadcast(
                {
                    "type": "sample",
                    "t": timestamp_ns / 1e9,
                    "values": sample,
                    "recording": recording,
                    "item": item,
                    "prediction": prediction,
                }
            )

    def reset_stream(self) -> None:
        """Clear per-source state so a new source starts from a clean slate."""
        with self._lock:
            self.last_sample = None
            self.last_sample_at = None
            self.raw_tail.clear()

    def on_raw(self, line: str) -> None:
        with self._lock:
            self.raw_tail.append(line)
            del self.raw_tail[:-50]

    def on_status(self, state: str, error: Optional[str]) -> None:
        with self._lock:
            self.source_state = state
            self.source_error = error
        if state == "connected" and self.lcd_enabled:
            self._sync_lcd()
        if self.broadcast:
            self.broadcast({"type": "status", "state": state, "error": error})

    def bind_device_write(self, write_fn: Optional[Callable[[str], bool]]) -> None:
        self.device_write = write_fn
        self.lcd.bind(write_fn)

    def set_lcd(self, enabled: bool) -> dict:
        self.lcd_enabled = bool(enabled)
        sent = self._sync_lcd()
        return {"enabled": self.lcd_enabled, "sent": sent}

    def _sync_lcd(self) -> bool:
        if self.lcd_enabled:
            sent = self.lcd.enable_classify()
            self._start_lcd_ping()
            return sent
        self._stop_lcd_ping()
        return self.lcd.disable()

    def push_lcd_prediction(self, prediction: Optional[dict]) -> bool:
        if not self.lcd_enabled:
            return False
        return self.lcd.show_prediction(prediction)

    def _start_lcd_ping(self) -> None:
        self._stop_lcd_ping()
        self._lcd_ping_stop = threading.Event()

        def run() -> None:
            while not self._lcd_ping_stop.wait(PING_INTERVAL_S):
                if self.lcd_enabled:
                    self.lcd.ping()

        self._lcd_ping_thread = threading.Thread(target=run, name="lcd-ping", daemon=True)
        self._lcd_ping_thread.start()

    def _stop_lcd_ping(self) -> None:
        self._lcd_ping_stop.set()
        self._lcd_ping_thread = None

    # -- CSV archive -------------------------------------------------------
    def _persist_session(self, session: Session) -> None:
        columns = list(session.columns or self.columns)
        for _, sample in session.rows:
            for key in sample:
                if key not in columns:
                    columns.append(key)
        self._open_csv(session, columns)
        try:
            for timestamp_ns, sample in session.rows:
                self._write_csv_row(timestamp_ns, session, sample, columns)
        finally:
            self._close_csv()
        for timestamp_ns, sample in session.rows:
            try:
                self.influx.enqueue(
                    build_point(
                        self.settings.measurement,
                        session.item,
                        session.session_id,
                        session.version,
                        sample,
                        self.settings.int_fields,
                        timestamp_ns,
                    )
                )
            except ValueError as exc:
                log.warning("skipping sample: %s", exc)

    def _open_csv(self, session: Session, columns: Optional[List[str]] = None) -> None:
        os.makedirs(self.settings.data_dir, exist_ok=True)
        filename = f"{slugify(session.item)}.{session.session_id}.csv"
        path = os.path.join(self.settings.data_dir, filename)
        cols = list(columns or session.columns or self.columns)
        try:
            self._csv_file = open(path, "w", newline="", encoding="utf-8")
        except OSError as exc:
            log.error("could not open %s: %s", path, exc)
            self._csv_file = None
            raise
        self._csv_writer = csv.writer(self._csv_file)
        self._csv_writer.writerow(["timestamp_ns", "item", "session", "version"] + cols)
        session.csv_path = path

    def _write_csv_row(
        self, timestamp_ns: int, session: Session, sample: Dict, columns: Optional[List[str]] = None,
    ) -> None:
        if not self._csv_writer:
            return
        cols = columns or session.columns or self.columns
        row = [timestamp_ns, session.item, session.session_id, session.version]
        row += [sample.get(col, "") for col in cols]
        self._csv_writer.writerow(row)

    def _close_csv(self) -> None:
        if self._csv_file:
            self._csv_file.close()
        self._csv_file = None
        self._csv_writer = None

    # -- introspection -----------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            return {
                "source": {
                    "state": self.source_state,
                    "mode": self.source_mode,
                    "error": self.source_error,
                    "port": self.settings.serial_port,
                    "silent_for_s": (
                        round(time.time() - self.last_sample_at, 1)
                        if self.last_sample_at else None
                    ),
                },
                "columns": self.columns,
                "item": self.item,
                "notes": self.notes,
                "total_samples": self.total_samples,
                "last_sample": self.last_sample,
                "recording": self.session is not None,
                "session": self.session.as_dict() if self.session else None,
                "pending": self.pending.as_dict() if self.pending else None,
                "cloud": self.cloud.status(),
                "influx": self.cloud.status(),
                "measurement": self.settings.measurement,
                "int_fields": self.settings.int_fields,
                "raw_tail": self.raw_tail[-15:],
                "lcd": {"enabled": self.lcd_enabled, "protocol": "takeover"},
            }

    def list_recordings(self) -> List[dict]:
        directory = self.settings.data_dir
        if not os.path.isdir(directory):
            return []
        out = []
        for name in sorted(os.listdir(directory), reverse=True):
            if not name.endswith(".csv"):
                continue
            path = os.path.join(directory, name)
            stat = os.stat(path)
            item, session_id, version, samples = self._inspect_csv(path, name)
            out.append(
                {
                    "file": name,
                    "item": item,
                    "session": session_id,
                    "version": version,
                    "samples": samples,
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                    "source": "local",
                }
            )
        return out

    def dataset_summary(self, version: Optional[str] = None, unversioned: bool = False) -> dict:
        all_recordings = self.list_recordings()
        local_sessions = {row["session"] for row in all_recordings if row.get("session")}
        influx_error = None
        if self.cloud.enabled:
            cloud = self.cloud.list_sessions()
            influx_error = self.cloud.last_query_error
            for row in cloud:
                if row["session"] in local_sessions:
                    continue
                all_recordings.append(row)
        versions = sorted({row["version"] for row in all_recordings if row["version"]})
        has_unversioned = any(not row["version"] for row in all_recordings)
        if unversioned:
            recordings = [row for row in all_recordings if not row["version"]]
        elif version is not None:
            recordings = [row for row in all_recordings if row["version"] == version]
        else:
            recordings = all_recordings
        classes: Dict[str, dict] = {}
        for row in recordings:
            raw_item = (row.get("item") or "").strip() or "unlabelled"
            key = canonical_item(raw_item)
            bucket = classes.setdefault(
                key,
                {
                    "spellings": {},
                    "recordings": 0,
                    "samples": 0,
                    "last_modified": 0.0,
                    "versions": [],
                    "sources": set(),
                },
            )
            bucket["spellings"][raw_item] = bucket["spellings"].get(raw_item, 0) + int(row.get("samples") or 0)
            bucket["recordings"] += 1
            bucket["samples"] += row["samples"]
            bucket["last_modified"] = max(bucket["last_modified"], row["modified"] or 0.0)
            if row.get("version") and row["version"] not in bucket["versions"]:
                bucket["versions"].append(row["version"])
            bucket["sources"].add(row.get("source") or "local")
        class_list = []
        for bucket in classes.values():
            sources = sorted(bucket["sources"])
            class_list.append(
                {
                    "item": pick_display_name(bucket["spellings"]),
                    "recordings": bucket["recordings"],
                    "samples": bucket["samples"],
                    "last_modified": bucket["last_modified"],
                    "versions": bucket["versions"],
                    "source": "cloud" if sources == ["cloud"] else ("mixed" if len(sources) > 1 else (sources[0] if sources else "local")),
                }
            )
        class_list.sort(key=lambda c: c["samples"], reverse=True)
        return {
            "recordings": recordings,
            "items": class_list,
            "versions": versions,
            "has_unversioned": has_unversioned,
            "classes": class_list,
            "total_recordings": len(recordings),
            "total_items": len(class_list),
            "total_samples": sum(r["samples"] for r in recordings),
            "influx_error": influx_error,
            "cloud_error": influx_error,
        }

    def preview_recording(self, filename: str, limit: int = 200) -> dict:
        if is_cloud_recording(filename):
            return self.influx.preview_session(cloud_session_id(filename), limit)
        safe = os.path.basename(filename)
        if safe != filename or not safe.endswith(".csv"):
            raise ValueError("invalid recording name")
        path = os.path.join(self.settings.data_dir, safe)
        if not os.path.isfile(path):
            raise FileNotFoundError(safe)
        with open(path, newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            try:
                header = next(reader)
            except StopIteration:
                return {"file": safe, "columns": [], "rows": [], "total": 0}
            rows = []
            total = 0
            for row in reader:
                total += 1
                if len(rows) < limit:
                    rows.append(row)
        return {"file": safe, "columns": header, "rows": rows, "total": total, "limit": limit}

    def item_spellings(self, item: str) -> dict:
        key = canonical_item(item)
        spellings = {}
        local = self.list_recordings()
        local_sessions = {row["session"] for row in local if row.get("session")}
        for row in local:
            name = (row.get("item") or "").strip()
            if canonical_item(name) == key:
                spellings[name] = spellings.get(name, 0) + int(row.get("samples") or 0)
        if self.influx.enabled:
            for row in self.influx.list_sessions():
                if row.get("session") in local_sessions:
                    continue
                name = (row.get("item") or "").strip()
                if canonical_item(name) == key:
                    spellings[name] = spellings.get(name, 0) + int(row.get("samples") or 0)
        label = (item or "").strip()
        if label and not spellings:
            spellings[label] = 1
        elif label:
            spellings.setdefault(label, 0)
        return spellings

    def item_aliases(self, item: str) -> List[str]:
        return sorted(self.item_spellings(item))

    def preview_item(self, item: str, limit: int = 200) -> dict:
        label = (item or "").strip()
        if not label:
            raise ValueError("item name is required")
        spellings = self.item_spellings(label)
        aliases = sorted(spellings)
        display = pick_display_name(spellings) or label
        if self.influx.enabled:
            preview = self.influx.preview_item(label, limit, aliases=aliases)
            if preview.get("rows"):
                preview["item"] = display
                self._rewrite_preview_item(preview, display)
                return preview
        matches = [
            row for row in self.list_recordings()
            if canonical_item(row.get("item") or "") == canonical_item(label)
        ]
        if not matches:
            raise FileNotFoundError(label)
        columns = None
        rows = []
        total = 0
        for rec in matches:
            chunk = self.preview_recording(rec["file"], limit=20_000)
            if columns is None:
                columns = list(chunk.get("columns") or [])
            for row in chunk.get("rows") or []:
                total += 1
                if len(rows) < limit:
                    aligned = list(row[: len(columns)])
                    if len(aligned) < len(columns):
                        aligned.extend([""] * (len(columns) - len(aligned)))
                    rows.append(aligned)
        preview = {
            "item": display,
            "source": "local",
            "columns": columns or [],
            "rows": rows,
            "total": total,
            "limit": limit,
        }
        self._rewrite_preview_item(preview, display)
        return preview

    @staticmethod
    def _rewrite_preview_item(preview: dict, display: str) -> None:
        columns = preview.get("columns") or []
        if "item" not in columns:
            return
        idx = columns.index("item")
        for row in preview.get("rows") or []:
            if idx < len(row):
                row[idx] = display

    def delete_recording(self, filename: str) -> dict:
        if is_cloud_recording(filename):
            session_id = cloud_session_id(filename)
            influx = self.influx.delete_session(session_id)
            if not influx.get("ok") and not influx.get("skipped"):
                raise ValueError(influx.get("error") or "database delete failed")
            return {
                "deleted": filename,
                "kind": "session",
                "session": session_id,
                "influx": influx,
                "cloud": influx,
            }
        path = self.recording_path(filename)
        with self._lock:
            if self.session and self.session.csv_path:
                current = os.path.abspath(self.session.csv_path)
                if os.path.abspath(path) == current:
                    raise ValueError("cannot delete the session that is recording now — stop it first")
            if self.pending and self.pending.csv_path:
                current = os.path.abspath(self.pending.csv_path)
                if os.path.abspath(path) == current:
                    raise ValueError("cannot delete a recording that is waiting to be saved")
        item, session_id, _, _ = self._inspect_csv(path, os.path.basename(path))
        influx = self.influx.delete_session(session_id)
        os.remove(path)
        return {
            "deleted": os.path.basename(path),
            "kind": "session",
            "item": item,
            "session": session_id,
            "influx": influx,
            "cloud": influx,
        }

    def delete_item(self, item: str) -> dict:
        label = (item or "").strip()
        if not label:
            raise ValueError("item name is required")
        key = canonical_item(label)
        with self._lock:
            if self.session and canonical_item(self.session.item) == key:
                raise ValueError("cannot delete the item that is recording now — stop it first")
            if self.pending and canonical_item(self.pending.item) == key:
                raise ValueError("cannot delete a name that is waiting to be saved — save or reject first")
        aliases = self.item_aliases(label)
        display = pick_display_name(self.item_spellings(label)) or label
        matches = [
            row for row in self.list_recordings()
            if canonical_item(row.get("item") or "") == key
        ]
        influx_results = []
        last_influx = {"ok": False, "skipped": True}
        for alias in aliases or [label]:
            last_influx = self.influx.delete_item(alias)
            influx_results.append(last_influx)
        influx_ok = any(result.get("ok") for result in influx_results)
        removed = []
        for row in matches:
            path = os.path.join(self.settings.data_dir, row["file"])
            os.remove(path)
            removed.append(row["file"])
        if not removed and not influx_ok:
            raise FileNotFoundError(label)
        return {
            "deleted": removed,
            "item": display,
            "aliases": aliases,
            "kind": "item",
            "count": len(removed),
            "influx": last_influx,
            "cloud": last_influx,
        }

    def recording_path(self, filename: str) -> str:
        if is_cloud_recording(filename):
            raise ValueError("cloud recordings download as generated CSV")
        safe = os.path.basename(filename)
        if safe != filename or not safe.endswith(".csv"):
            raise ValueError("invalid recording name")
        path = os.path.join(self.settings.data_dir, safe)
        if not os.path.isfile(path):
            raise FileNotFoundError(safe)
        return path

    @staticmethod
    def _inspect_csv(path: str, name: str) -> tuple:
        item = name.split(".")[0]
        session_id = name.split(".")[1] if name.count(".") >= 2 else ""
        version = ""
        samples = 0
        try:
            with open(path, newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    samples += 1
                    if samples == 1:
                        item = (row.get("item") or item).strip() or item
                        session_id = (row.get("session") or session_id).strip() or session_id
                        version = (row.get("version") or "").strip()
        except OSError:
            pass
        return item, session_id, version, samples
