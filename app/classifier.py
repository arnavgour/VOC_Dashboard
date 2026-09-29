"""Train a RandomForest smell classifier from labelled recordings.

Local CSVs are the primary source (they are written immediately when a session
stops). If InfluxDB is configured, those points are merged in as well so a
bucket filled from another machine still trains the same model.
"""

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import Settings
from .labels import unify_item_labels, unify_ranking
from .influx import InfluxWriter, _clean_tag, make_influx_client, numeric_field_predicate

log = logging.getLogger(__name__)


def _pandas():
    import pandas as pd
    return pd


def _joblib():
    import joblib
    return joblib


def _try_sklearn():
    """Return sklearn symbols, or None if Windows policy blocked the DLLs."""
    try:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.metrics import classification_report
        from sklearn.model_selection import train_test_split
        return RandomForestClassifier, classification_report, train_test_split
    except Exception as exc:
        log.warning("sklearn unavailable (%s) — using nearest-centroid fallback", exc)
        return None


class NearestCentroid:
    """Tiny classifier that does not load sklearn's compiled tree DLLs.

    Windows Application Control often blocks sklearn/tree/_criterion*.pyd.
    Class means in pure Python still let live prediction work.
    """

    def __init__(self):
        self.classes_ = []
        self.centroids_ = []

    def fit(self, X, y):
        grouped = {}
        for row, label in zip(X, y):
            grouped.setdefault(str(label), []).append([float(v) for v in row])
        self.classes_ = sorted(grouped)
        self.centroids_ = []
        for label in self.classes_:
            rows = grouped[label]
            n = len(rows)
            width = len(rows[0])
            self.centroids_.append([sum(r[i] for r in rows) / n for i in range(width)])
        return self

    def _distances(self, row):
        dists = []
        for center in self.centroids_:
            dists.append(sum((a - b) ** 2 for a, b in zip(row, center)) ** 0.5)
        return dists

    def predict(self, X):
        out = []
        for row in X:
            dists = self._distances([float(v) for v in row])
            out.append(self.classes_[dists.index(min(dists))])
        return out

    def predict_proba(self, X):
        out = []
        for row in X:
            dists = self._distances([float(v) for v in row])
            inv = [1.0 / (d + 1e-9) for d in dists]
            total = sum(inv) or 1.0
            out.append([v / total for v in inv])
        return out


def _rows(frame, columns):
    return frame[columns].astype(float).values.tolist()

DEFAULT_FEATURES = ["co", "co2", "eth", "humd", "no2", "pres", "temp", "voc1", "voc2"]
MIN_CLASSES = 2
MIN_SAMPLES = 8

PREP_DROP = -1
PREP_NONE = 0
PREP_STD = 1
PREP_NORM = 2

MODE_NAMES = {
    PREP_DROP: "drop",
    PREP_NONE: "none",
    PREP_STD: "standardize",
    PREP_NORM: "normalize",
}

# Same choices as the ai-nose curation notebook: min-max normalize the
# non-Gaussian sensor channels; drop pressure (weak smell signal, huge range).
DEFAULT_PREPROCESS = {
    "temp": PREP_NORM,
    "humd": PREP_NORM,
    "pres": PREP_DROP,
    "co2": PREP_NORM,
    "voc1": PREP_NORM,
    "voc2": PREP_NORM,
    "no2": PREP_NORM,
    "eth": PREP_NORM,
    "co": PREP_NORM,
}

HUMAN_ENV_FIELDS = ("temp", "humd", "pres")


def preprocess_modes(human_dataset: bool) -> Dict[str, int]:
    modes = dict(DEFAULT_PREPROCESS)
    if human_dataset:
        for name in HUMAN_ENV_FIELDS:
            modes[name] = PREP_DROP
    return modes


def _col_floats(group, name) -> Optional[List[float]]:
    if name not in group.columns:
        return None
    out: List[float] = []
    for value in group[name].tolist():
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number != number:
            return None
        out.append(number)
    return out


def _median(values: List[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _breath_window(group) -> tuple:
    """Return [onset, offset) for the in-blow samples of one session.

    Breath takes look like your v3 export: a few quiet rows at co2≈400, a sharp
    gas rise while the person blows, then a recovery tail after they stop.
    Ambient / background sessions never leave the floor, so they are kept whole.
    """
    n = len(group)
    if n < 6:
        return 0, n, "short"

    co2 = _col_floats(group, "co2")
    voc1 = _col_floats(group, "voc1")

    def rise(values: List[float]) -> tuple:
        base = _median(values[: min(3, len(values))])
        peak = max(values)
        return base, peak, peak - base

    sig: Optional[List[float]] = None
    kind = "co2"
    if co2:
        base, peak, amount = rise(co2)
        if amount >= 80:
            sig = co2
    if sig is None and voc1:
        base, peak, amount = rise(voc1)
        if amount >= max(40.0, 0.12 * (base + 1)):
            sig = voc1
            kind = "voc1"
    if sig is None:
        return 0, n, "ambient"

    base, peak, amount = rise(sig)
    on_delta = 40.0 if kind == "co2" else max(15.0, 0.06 * (base + 1))
    thresh_on = base + on_delta
    onset = 0
    found = False
    for i in range(n - 1):
        if sig[i] >= thresh_on and sig[i + 1] >= thresh_on:
            onset = i
            found = True
            break
    if not found:
        return 0, n, "ambient"

    peak_i = max(range(n), key=lambda i: sig[i])
    if peak_i < onset:
        peak_i = onset

    thresh_off = base + 0.42 * amount
    offset = n
    for i in range(peak_i + 1, n - 1):
        if sig[i] <= thresh_off and sig[i + 1] <= thresh_off:
            offset = i
            break
    if offset - onset < 4:
        offset = n
    return onset, offset, "blow"


def trim_breath_windows(raw) -> tuple:
    """Drop pre-blow quiet rows and post-blow recovery per session."""
    pd = _pandas()
    empty = {"dropped": 0, "kept": 0 if raw is None else int(len(raw)), "sessions_trimmed": 0, "sessions_full": 0}
    if raw is None or raw.empty or "session" not in raw.columns:
        return raw, empty

    time_col = next((c for c in ("_time", "time", "timestamp_ns", "timestamp") if c in raw.columns), None)
    keep_idx: List[Any] = []
    dropped = 0
    trimmed = 0
    full = 0
    for _, group in raw.groupby(raw["session"].astype(str), sort=False, dropna=False):
        ordered = group.sort_values(time_col, kind="mergesort") if time_col else group
        onset, offset, kind = _breath_window(ordered)
        n = len(ordered)
        if kind == "blow" and (onset > 0 or offset < n):
            trimmed += 1
        else:
            full += 1
        chosen = ordered.iloc[onset:offset]
        dropped += n - len(chosen)
        keep_idx.extend(chosen.index.tolist())
    if not keep_idx:
        return raw.iloc[0:0], {**empty, "dropped": int(len(raw)), "kept": 0}
    out = raw.loc[keep_idx]
    return out, {
        "dropped": int(dropped),
        "kept": int(len(out)),
        "sessions_trimmed": int(trimmed),
        "sessions_full": int(full),
    }


class ColumnScaler:
    """Per-column normalize / standardize, then reuse the same stats at inference."""

    def __init__(self, modes: Optional[Dict[str, int]] = None):
        self.modes = dict(modes or DEFAULT_PREPROCESS)
        self.features: List[str] = []
        self.kept_modes: List[int] = []
        self.means: List[float] = []
        self.std_devs: List[float] = []
        self.mins: List[float] = []
        self.ranges: List[float] = []

    def fit(self, rows: List[List[float]], names: List[str]) -> "ColumnScaler":
        if not rows:
            raise ValueError("no rows to fit scaler")
        columns = list(zip(*([float(v) for v in row] for row in rows)))
        kept_names: List[str] = []
        kept_modes: List[int] = []
        means: List[float] = []
        stds: List[float] = []
        mins: List[float] = []
        ranges: List[float] = []
        for i, name in enumerate(names):
            mode = int(self.modes.get(name, PREP_NORM))
            if mode == PREP_DROP:
                continue
            col = list(columns[i])
            n = len(col)
            mean = sum(col) / n
            std = (sum((x - mean) ** 2 for x in col) / n) ** 0.5
            lo = min(col)
            hi = max(col)
            kept_names.append(name)
            kept_modes.append(mode)
            means.append(mean)
            stds.append(std)
            mins.append(lo)
            ranges.append(hi - lo)
        self.features = kept_names
        self.kept_modes = kept_modes
        self.means = means
        self.std_devs = stds
        self.mins = mins
        self.ranges = ranges
        return self

    def transform_row(self, sample: Dict[str, float]) -> Optional[List[float]]:
        out: List[float] = []
        for i, name in enumerate(self.features):
            value = sample.get(name)
            if value is None:
                return None
            raw = float(value)
            mode = self.kept_modes[i]
            if mode == PREP_STD:
                denom = self.std_devs[i] or 1.0
                out.append((raw - self.means[i]) / denom)
            elif mode == PREP_NORM:
                denom = self.ranges[i] or 1.0
                out.append((raw - self.mins[i]) / denom)
            else:
                out.append(raw)
        return out

    def transform_rows(self, rows: List[List[float]], names: List[str]) -> List[List[float]]:
        index = {name: i for i, name in enumerate(names)}
        scaled = []
        for row in rows:
            sample = {name: float(row[index[name]]) for name in self.features}
            values = self.transform_row(sample)
            if values is None:
                raise ValueError("scaled row is missing a feature")
            scaled.append(values)
        return scaled

    def to_dict(self) -> dict:
        return {
            "modes": self.modes,
            "features": self.features,
            "kept_modes": self.kept_modes,
            "means": self.means,
            "std_devs": self.std_devs,
            "mins": self.mins,
            "ranges": self.ranges,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "ColumnScaler":
        scaler = cls(payload.get("modes"))
        scaler.features = list(payload.get("features") or [])
        scaler.kept_modes = [int(m) for m in payload.get("kept_modes") or []]
        scaler.means = [float(x) for x in payload.get("means") or []]
        scaler.std_devs = [float(x) for x in payload.get("std_devs") or []]
        scaler.mins = [float(x) for x in payload.get("mins") or []]
        scaler.ranges = [float(x) for x in payload.get("ranges") or []]
        return scaler

    def summary(self) -> dict:
        return {
            "features": list(self.features),
            "dropped": [name for name, mode in self.modes.items() if mode == PREP_DROP],
            "modes": {
                name: MODE_NAMES.get(mode, str(mode))
                for name, mode in zip(self.features, self.kept_modes)
            },
            "means": [round(x, 4) for x in self.means],
            "std_devs": [round(x, 4) for x in self.std_devs],
            "mins": [round(x, 4) for x in self.mins],
            "ranges": [round(x, 4) for x in self.ranges],
        }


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
        self.backend = "pending"
        self.scaler: Optional[ColumnScaler] = None
        self.trained_version: Optional[str] = None
        self.human_dataset = False
        self.trim_stats: Dict[str, int] = {}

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
                self.trained_version = payload.get("trained_version")
                self.human_dataset = bool(payload.get("human_dataset"))
                self.trim_stats = dict(payload.get("trim_stats") or {})
                scaler_payload = payload.get("scaler")
                self.scaler = ColumnScaler.from_dict(scaler_payload) if scaler_payload else None
            else:
                self.model = payload
                self.scaler = None
            # Old pickles have no scaler; leave them unloaded so startup retrains.
            self.ready = self.model is not None and self.scaler is not None
            if self.ready:
                self.backend = type(self.model).__name__
                if self.scaler.features:
                    self.features = list(self.scaler.features)
        except Exception as exc:
            # A RandomForest pickle cannot be loaded if sklearn DLLs are blocked.
            self.ready = False
            self.model = None
            log.warning("could not load %s: %s", self.model_path, exc)

    def _save(self) -> None:
        os.makedirs(self.settings.data_dir, exist_ok=True)
        _joblib().dump(
            {
                "model": self.model,
                "features": self.features,
                "metrics": self.metrics,
                "trained_at": self.last_trained_at,
                "trained_version": self.trained_version,
                "human_dataset": self.human_dataset,
                "trim_stats": self.trim_stats,
                "scaler": self.scaler.to_dict() if self.scaler else None,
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

    def list_versions(self) -> List[str]:
        if not self.settings.influx_configured:
            return []
        query = (
            f"from(bucket: {json.dumps(self.settings.influx_bucket)})\n"
            f"  |> range(start: -{self.settings.data_lookback})\n"
            f'  |> filter(fn: (r) => r._measurement == {json.dumps(self.settings.influx_measurement)} and r._field == "version")\n'
            '  |> keep(columns: ["_value"])\n'
            '  |> distinct(column: "_value")\n'
        )
        try:
            with make_influx_client(self.settings) as client:
                result = client.query_api().query_data_frame(query)
        except Exception as exc:
            log.warning("influx version query failed: %s", exc)
            return []

        pd = _pandas()
        if isinstance(result, list):
            result = pd.concat(result, ignore_index=True) if result else pd.DataFrame()
        if result is None or result.empty or "_value" not in result.columns:
            return []
        return sorted({str(value).strip() for value in result["_value"] if pd.notna(value) and str(value).strip()})

    def _load_influx(self, version: Optional[str] = None):
        if not self.settings.influx_configured:
            return _pandas().DataFrame()

        lookback = self.settings.train_lookback
        fields = numeric_field_predicate(self.settings.field_names)
        query = (
            f"from(bucket: {json.dumps(self.settings.influx_bucket)})\n"
            f"  |> range(start: -{lookback})\n"
            f"  |> filter(fn: (r) => r._measurement == {json.dumps(self.settings.influx_measurement)} and {fields})\n"
            "  |> toFloat()\n"
            '  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
        )
        writer = InfluxWriter(self.settings)
        result = writer.query_data_frame(query)
        if result is None:
            log.warning("influx query for training failed: %s", writer.last_query_error)
            return _pandas().DataFrame()
        if getattr(result, "empty", True):
            return _pandas().DataFrame()

        versions = writer.session_versions(lookback)
        if versions and "session" in result.columns:
            result = result.copy()
            result["version"] = [versions.get(_clean_tag(s), "") for s in result["session"]]
        if version:
            if "version" not in result.columns:
                return _pandas().DataFrame()
            result = result[result["version"].astype(str).str.strip() == version]
        return result

    def _prepare(self, raw, version: Optional[str] = None):
        if raw is None or raw.empty or "item" not in raw.columns:
            return None, []
        if version:
            if "version" not in raw.columns:
                return None, []
            version_values = raw["version"].fillna("").astype(str).str.strip()
            raw = raw[version_values == version]
            if raw.empty:
                return None, []
        base = list(self.settings.field_names) or list(DEFAULT_FEATURES)
        features = [name for name in base if name in raw.columns]
        if len(features) < 3:
            return None, []
        frame = raw[features + ["item"]].copy()
        frame["item"] = unify_item_labels(frame["item"].tolist())
        frame = frame[frame["item"] != ""]
        frame = frame.dropna()
        if frame.empty:
            return None, []
        return frame, features

    # -- train / predict ---------------------------------------------------
    def train(self, version: Optional[str] = None, human_dataset: bool = False) -> dict:
        with self._lock:
            if self.training:
                return self.status()
            self.training = True
            self.last_error = None

        try:
            return self._train_unlocked(version, human_dataset=bool(human_dataset))
        finally:
            with self._lock:
                self.training = False

    def _train_unlocked(self, version: Optional[str] = None, human_dataset: bool = False) -> dict:
        pd = _pandas()
        csv_df = self._load_csv()
        influx_df = self._load_influx(version)
        parts = [p for p in (csv_df, influx_df) if p is not None and not p.empty]
        raw = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        trim_stats = {"dropped": 0, "kept": 0 if raw is None else int(len(raw)), "sessions_trimmed": 0, "sessions_full": 0}
        if human_dataset and raw is not None and not raw.empty:
            raw, trim_stats = trim_breath_windows(raw)
        frame, candidates = self._prepare(raw, version)
        if frame is None:
            self.ready = False
            self.model = None
            self.scaler = None
            self.source_rows = 0
            self.source_classes = {}
            self.trained_version = version
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = "no labelled samples yet — record at least two different smells"
            return self.status()

        counts = frame["item"].value_counts().to_dict()
        self.source_rows = int(len(frame))
        self.source_classes = {str(k): int(v) for k, v in counts.items()}

        if len(counts) < MIN_CLASSES:
            self.ready = False
            self.model = None
            self.scaler = None
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = (
                f"need at least {MIN_CLASSES} different labels to train "
                f"(have {len(counts)}: {', '.join(counts)})"
            )
            return self.status()
        if len(frame) < MIN_SAMPLES:
            self.ready = False
            self.model = None
            self.scaler = None
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = f"need at least {MIN_SAMPLES} labelled samples (have {len(frame)})"
            return self.status()

        y = frame["item"].astype(str).tolist()
        X_raw = _rows(frame, candidates)
        scaler = ColumnScaler(preprocess_modes(human_dataset))
        scaler.fit(X_raw, candidates)
        if len(scaler.features) < 3:
            self.ready = False
            self.model = None
            self.scaler = None
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = "not enough sensor channels left after scaling / drop"
            return self.status()
        X = scaler.transform_rows(X_raw, candidates)
        features = list(scaler.features)
        n = len(X)
        split = max(1, int(n * 0.2))
        X_test, y_test = X[:split], y[:split]
        X_train, y_train = X[split:], y[split:]
        if not X_train:
            X_train, y_train = X, y

        sklearn = _try_sklearn()
        report = None
        importances = {}
        if sklearn:
            RandomForestClassifier, classification_report, train_test_split = sklearn
            scaled_frame = pd.DataFrame(X, columns=features)
            y_series = frame["item"].astype(str)
            try:
                stratify = y_series if y_series.value_counts().min() >= 2 else None
                X_tr, X_te, y_tr, y_te = train_test_split(
                    scaled_frame, y_series, test_size=0.2, random_state=42, stratify=stratify
                )
            except ValueError:
                X_tr, X_te, y_tr, y_te = scaled_frame, scaled_frame, y_series, y_series
            model = RandomForestClassifier(n_estimators=100, random_state=42, n_jobs=1)
            model.fit(X_tr, y_tr)
            y_pred = model.predict(X_te)
            report = classification_report(y_te, y_pred, output_dict=True, zero_division=0)
            accuracy = float(report.get("accuracy", 0.0))
            if hasattr(model, "feature_importances_"):
                importances = {
                    name: round(float(score), 4)
                    for name, score in zip(features, model.feature_importances_)
                }
            backend = "random_forest"
        else:
            model = NearestCentroid()
            model.fit(X_train, y_train)
            y_pred = model.predict(X_test)
            accuracy = sum(a == b for a, b in zip(y_pred, y_test)) / max(len(y_test), 1)
            backend = "nearest_centroid"

        with self._lock:
            self.model = model
            self.features = features
            self.scaler = scaler
            self.backend = backend
            self.ready = True
            self.last_trained_at = time.time()
            self.trained_version = version
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = None
            self.metrics = {
                "samples": self.source_rows,
                "classes": self.source_classes,
                "accuracy": accuracy,
                "report": report,
                "importances": importances,
                "features": list(features),
                "backend": backend,
                "scaling": scaler.summary(),
                "csv_rows": int(len(csv_df)) if csv_df is not None and not csv_df.empty else 0,
                "influx_rows": int(len(influx_df)) if influx_df is not None and not influx_df.empty else 0,
                "human_dataset": human_dataset,
                "trim": trim_stats,
            }
            try:
                self._save()
            except Exception as exc:
                log.warning("could not save model: %s", exc)

        log.info(
            "trained (%s) on %s samples / %s classes (accuracy=%s, human=%s, trimmed=%s)",
            backend,
            self.source_rows,
            len(counts),
            f"{accuracy:.3f}" if accuracy is not None else "n/a",
            human_dataset,
            trim_stats.get("dropped", 0),
        )
        return self.status()

    def train_async(
        self, on_done: Optional[Callable[[dict], None]] = None,
        version: Optional[str] = None,
        human_dataset: Optional[bool] = None,
    ) -> None:
        if human_dataset is None:
            human_dataset = self.human_dataset

        def run() -> None:
            result = self.train(version, human_dataset=bool(human_dataset))
            if on_done:
                on_done(result)

        threading.Thread(target=run, name="voc-train", daemon=True).start()

    def predict(self, sample: Dict[str, float]) -> Optional[dict]:
        with self._lock:
            model = self.model
            features = list(self.features)
            ready = self.ready
            scaler = self.scaler
        if not ready or model is None:
            return None
        if scaler is not None:
            scaled = scaler.transform_row(sample)
            if scaled is None:
                return None
            values = [scaled]
        else:
            row = {name: sample.get(name) for name in features}
            if any(value is None for value in row.values()):
                return None
            values = [[row[name] for name in features]]
        try:
            if hasattr(model, "predict_proba") and not isinstance(model, NearestCentroid):
                frame = _pandas().DataFrame(values, columns=features)
                label = model.predict(frame)[0]
                proba = model.predict_proba(frame)[0]
                classes = model.classes_
            else:
                label = model.predict(values)[0]
                proba = model.predict_proba(values)[0]
                classes = model.classes_
        except Exception as exc:
            log.warning("predict failed: %s", exc)
            return None
        ranking = sorted(
            (
                {"item": str(cls), "confidence": round(float(p) * 100, 1)}
                for cls, p in zip(classes, proba)
            ),
            key=lambda item: item["confidence"],
            reverse=True,
        )
        item, confidence, ranking = unify_ranking(ranking, str(label))
        result = {
            "item": item,
            "confidence": confidence,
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
                "backend": self.backend,
                "trained_version": self.trained_version,
                "human_dataset": self.human_dataset,
            }
