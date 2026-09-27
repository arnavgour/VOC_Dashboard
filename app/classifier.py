"""Train a RandomForest smell classifier from labelled recordings.

Local CSVs are the primary source (they are written immediately when a session
stops). If InfluxDB is configured, those points are merged in as well so a
bucket filled from another machine still trains the same model.
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import Settings


def _pandas():
    import pandas as pd
    return pd


def _joblib():
    import joblib
    return joblib

log = logging.getLogger(__name__)

DEFAULT_FEATURES = ["co", "co2", "eth", "humd", "no2", "pres", "temp", "voc1", "voc2"]
MIN_CLASSES = 2
MIN_SAMPLES = 8


class SmellClassifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.features: List[str] = list(settings.field_names) or list(DEFAULT_FEATURES)
        self.model_path = os.path.join(settings.data_dir, "breath_model.pkl")

        self._lock = threading.Lock()
        self.model: Any = None
        self.ready = False
        self.training = False
        self.last_trained_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self.metrics: Optional[dict] = None
        self.last_prediction: Optional[dict] = None
        self.source_rows = 0
        self.source_classes: Dict[str, int] = {}

        # Load off the main thread — importing sklearn/joblib on Windows can
        # sit silent for a minute and looks like the app is frozen.
        threading.Thread(target=self._load, name="voc-model-load", daemon=True).start()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.model_path):
            return
        try:
            payload = _joblib().load(self.model_path)
            if isinstance(payload, dict):
                self.model = payload.get("model")
                self.features = payload.get("features") or self.features
                self.metrics = payload.get("metrics")
                self.last_trained_at = payload.get("trained_at")
            else:
                self.model = payload
            self.ready = self.model is not None
        except Exception as exc:
            self.last_error = f"could not load {self.model_path}: {exc}"
            log.warning(self.last_error)

    def _save(self) -> None:
        os.makedirs(self.settings.data_dir, exist_ok=True)
        _joblib().dump(
            {
                "model": self.model,
                "features": self.features,
                "metrics": self.metrics,
                "trained_at": self.last_trained_at,
            },
            self.model_path,
        )

    # -- data --------------------------------------------------------------
    def _load_csv(self):
        pd = _pandas()
        directory = self.settings.data_dir
        if not os.path.isdir(directory):
            return pd.DataFrame()
        frames = []
        for name in os.listdir(directory):
            if not name.endswith(".csv"):
                continue
            path = os.path.join(directory, name)
            try:
                frame = pd.read_csv(path)
            except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError) as exc:
                log.warning("skip %s: %s", name, exc)
                continue
            if "item" not in frame.columns:
                continue
            frames.append(frame)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _load_influx(self):
        if not self.settings.influx_configured:
            return _pandas().DataFrame()
        try:
            from influxdb_client import InfluxDBClient
        except ImportError:
            return _pandas().DataFrame()

        lookback = self.settings.train_lookback
        query = (
            f'from(bucket: "{self.settings.influx_bucket}")\n'
            f"  |> range(start: -{lookback})\n"
            f'  |> filter(fn: (r) => r._measurement == "{self.settings.influx_measurement}")\n'
            f'  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
        )
        try:
            with InfluxDBClient(
                url=self.settings.influx_url,
                token=self.settings.influx_token,
                org=self.settings.influx_org,
                timeout=20_000,
            ) as client:
                result = client.query_api().query_data_frame(query)
        except Exception as exc:
            log.warning("influx query for training failed: %s", exc)
            return _pandas().DataFrame()

        if isinstance(result, list):
            pd = _pandas()
            if not result:
                return pd.DataFrame()
            return pd.concat(result, ignore_index=True)
        if result is None or result.empty:
            return _pandas().DataFrame()
        return result

    def _prepare(self, raw):
        if raw is None or raw.empty or "item" not in raw.columns:
            return None
        features = [f for f in self.features if f in raw.columns]
        if len(features) < 3:
            return None
        frame = raw[features + ["item"]].copy()
        frame["item"] = frame["item"].astype(str).str.strip()
        frame = frame[frame["item"] != ""]
        frame = frame.dropna()
        if frame.empty:
            return None
        self.features = features
        return frame

    # -- train / predict ---------------------------------------------------
    def train(self) -> dict:
        with self._lock:
            if self.training:
                return self.status()
            self.training = True
            self.last_error = None

        try:
            return self._train_unlocked()
        finally:
            with self._lock:
                self.training = False

    def _train_unlocked(self) -> dict:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.metrics import classification_report
        from sklearn.model_selection import train_test_split

        pd = _pandas()
        csv_df = self._load_csv()
        influx_df = self._load_influx()
        parts = [p for p in (csv_df, influx_df) if p is not None and not p.empty]
        raw = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        frame = self._prepare(raw)
        if frame is None:
            self.ready = False
            self.model = None
            self.source_rows = 0
            self.source_classes = {}
            self.last_error = "no labelled samples yet — record at least two different smells"
            return self.status()

        counts = frame["item"].value_counts().to_dict()
        self.source_rows = int(len(frame))
        self.source_classes = {str(k): int(v) for k, v in counts.items()}

        if len(counts) < MIN_CLASSES:
            self.ready = False
            self.model = None
            self.last_error = (
                f"need at least {MIN_CLASSES} different labels to train "
                f"(have {len(counts)}: {', '.join(counts)})"
            )
            return self.status()
        if len(frame) < MIN_SAMPLES:
            self.ready = False
            self.model = None
            self.last_error = f"need at least {MIN_SAMPLES} labelled samples (have {len(frame)})"
            return self.status()

        X = frame[self.features]
        y = frame["item"]
        report = None
        accuracy = None
        try:
            stratify = y if y.value_counts().min() >= 2 else None
            X_train, X_test, y_train, y_test = train_test_split(
                X, y, test_size=0.2, random_state=42, stratify=stratify
            )
        except ValueError:
            X_train, X_test, y_train, y_test = X, X, y, y

        model = RandomForestClassifier(n_estimators=100, random_state=42, n_jobs=-1)
        model.fit(X_train, y_train)
        if len(X_test) > 0:
            y_pred = model.predict(X_test)
            report = classification_report(y_test, y_pred, output_dict=True, zero_division=0)
            accuracy = float(report.get("accuracy", 0.0))

        importances = {}
        if hasattr(model, "feature_importances_"):
            importances = {
                name: round(float(score), 4)
                for name, score in zip(self.features, model.feature_importances_)
            }

        with self._lock:
            self.model = model
            self.ready = True
            self.last_trained_at = time.time()
            self.last_error = None
            self.metrics = {
                "samples": self.source_rows,
                "classes": self.source_classes,
                "accuracy": accuracy,
                "report": report,
                "importances": importances,
                "features": list(self.features),
                "csv_rows": int(len(csv_df)) if csv_df is not None and not csv_df.empty else 0,
                "influx_rows": int(len(influx_df)) if influx_df is not None and not influx_df.empty else 0,
            }
            self._save()

        log.info(
            "trained on %s samples / %s classes (accuracy=%s)",
            self.source_rows,
            len(counts),
            f"{accuracy:.3f}" if accuracy is not None else "n/a",
        )
        return self.status()

    def train_async(self, on_done: Optional[Callable[[dict], None]] = None) -> None:
        def run() -> None:
            result = self.train()
            if on_done:
                on_done(result)

        threading.Thread(target=run, name="voc-train", daemon=True).start()

    def predict(self, sample: Dict[str, float]) -> Optional[dict]:
        with self._lock:
            model = self.model
            features = list(self.features)
            ready = self.ready
        if not ready or model is None:
            return None
        row = {name: sample.get(name) for name in features}
        if any(value is None for value in row.values()):
            return None
        frame = _pandas().DataFrame([row], columns=features)
        try:
            label = model.predict(frame)[0]
            proba = model.predict_proba(frame)[0]
        except Exception as exc:
            log.warning("predict failed: %s", exc)
            return None
        ranking = sorted(
            (
                {"item": str(cls), "confidence": round(float(p) * 100, 1)}
                for cls, p in zip(model.classes_, proba)
            ),
            key=lambda item: item["confidence"],
            reverse=True,
        )
        result = {
            "item": str(label),
            "confidence": ranking[0]["confidence"] if ranking else 0.0,
            "ranking": ranking,
        }
        with self._lock:
            self.last_prediction = result
        return result

    def status(self) -> dict:
        with self._lock:
            return {
                "ready": self.ready,
                "training": self.training,
                "last_trained_at": self.last_trained_at,
                "last_error": self.last_error,
                "metrics": self.metrics,
                "last_prediction": self.last_prediction,
                "model_path": self.model_path if self.ready else None,
                "features": list(self.features),
            }
