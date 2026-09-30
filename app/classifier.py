"""Train a RandomForest smell classifier from labelled recordings.

Local CSVs are the primary source (they are written immediately when a session
is saved). If Supabase is configured, those points are merged in as well so a
database filled from another machine still trains the same model.

What this version does differently from the first one
-----------------------------------------------------
1. Honest evaluation. Rows recorded one second apart are almost identical, so a
   random 80/20 row split puts near-copies of every test row into the training
   set and reports ~100 % no matter what the model learned. Accuracy is now
   measured out-of-fold with either
     * session hold-out  (whole recording sessions are left out) when every
       label has >= 2 sessions, or
     * blocked time CV   (contiguous chunks of each session are left out, with
       a purge gap around them) when a label has only one session.
2. No environment fingerprint. Temperature / humidity / pressure identify the
   *room and moment* of a recording, not the smell. They are excluded from the
   features by default (see INCLUDE_ENVIRONMENT) and a probe reports how well
   they would have "predicted" the label on their own.
3. Better features. Gas channels are heavy-tailed (voc1 ranges 200..10000), so
   they are log-transformed, and log-ratios between channels are added because
   the *shape* of the gas mixture is less dependent on how hard someone blows.
4. Duplicate rows that exist both in a local CSV and in Supabase are removed
   before training (they used to be counted twice, and leaked across splits).
5. Scaler statistics are fit on training folds only; class imbalance is handled
   with balanced class weights; chronological ordering is parsed as real
   timestamps instead of being compared as strings.
6. The no-sklearn fallback is a shrinkage LDA written in pure Python (real
   probabilities), evaluated with the same protocol as the forest.
7. Baseline-relative features (the fix for "arnav is detected as mudrika/aainaa").
   The sensor's resting values (voc1, eth, no2, voc2 ...) differ from one
   recording session to the next because the sensor warms up and drifts, and
   they are far larger than the breath-induced changes. A model trained on the
   absolute values learns "which sensor state was this?" rather than "whose
   breath is this?", so a new recording of the same person looks like somebody
   else. The model now trains on CHANGE FROM THE RESTING BASELINE of each
   session, and live prediction subtracts the most recent resting baseline the
   same way.
8. Live predictions are averaged over the last few samples of a breath, because
   the first samples of every blow look alike for every person.
9. The algorithm is selectable: "random_forest", "lda" (shrinkage linear
   discriminant, pure Python, works even when Windows blocks sklearn) or "auto"
   (random forest when sklearn loads, LDA otherwise).
     SmellClassifier(settings).train(model_type="lda")
     SmellClassifier(settings).train_async(model_type="random_forest")
   The default can also come from settings.model_type or the VOC_MODEL_TYPE
   environment variable. The choice is remembered and saved with the model.
"""

import logging
import math
import os
import threading
import time
from collections import Counter, deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import Settings
from .labels import unify_item_labels, unify_ranking
from .store import CloudStore

log = logging.getLogger(__name__)

MODEL_FORMAT = 3  # bump when the pickle layout / features change -> old pickles retrain

def _pandas():
    import pandas as pd
    return pd

def _joblib():
    import joblib
    return joblib

def _try_sklearn():
    """Return RandomForestClassifier, or None if Windows policy blocked the DLLs."""
    try:
        from sklearn.ensemble import RandomForestClassifier
        return RandomForestClassifier
    except Exception as exc:
        log.warning("sklearn unavailable (%s) — using LDA instead", exc)
        return None

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------
DEFAULT_FEATURES = ["co", "co2", "eth", "humd", "no2", "pres", "temp", "voc1", "voc2"]
MIN_CLASSES = 2
MIN_SAMPLES = 8
MIN_PER_CLASS = 8          # labels with fewer rows are left out (and reported)

CV_FOLDS = 5
CV_PURGE = 3               # rows removed around each test block (autocorrelation)

# Temperature / humidity / pressure describe the room, not the smell.
ENV_FIELDS = ("temp", "humd", "pres")
INCLUDE_ENVIRONMENT = False

GAS_CHANNELS = ("co", "co2", "eth", "no2", "voc1", "voc2")
# log-ratios between channels: mixture "shape", less sensitive to blow strength
RATIO_PAIRS = (("voc1", "co2"), ("co", "no2"), ("eth", "voc2"), ("no2", "co2"))

# --- baseline handling -------------------------------------------------------
# A row is "quiet" (sensor at rest, nobody blowing) when eCO2 is at its floor.
QUIET_CO2 = 450.0
BASELINE_ROWS = 3          # resting baseline = median of the first/last few quiet rows
SMOOTH_WINDOW = 5          # live: average probabilities over this many samples of a breath

RF_PARAMS = dict(
    n_estimators=300,
    min_samples_leaf=2,
    class_weight="balanced_subsample",
    random_state=42,
    n_jobs=1,  # n_jobs>1 spawns processes; slow / blocked on locked-down Windows
)

# --- selectable algorithms ---------------------------------------------------
MODEL_AUTO = "auto"
MODEL_RF = "random_forest"
MODEL_LDA = "lda"
MODEL_CHOICES = (MODEL_AUTO, MODEL_RF, MODEL_LDA)
MODEL_LABELS = {
    MODEL_AUTO: "Automatic (random forest if available, otherwise LDA)",
    MODEL_RF: "Random forest",
    MODEL_LDA: "Linear discriminant analysis (LDA)",
}
_MODEL_ALIASES = {
    "": MODEL_AUTO, "auto": MODEL_AUTO, "automatic": MODEL_AUTO, "default": MODEL_AUTO,
    "rf": MODEL_RF, "forest": MODEL_RF, "randomforest": MODEL_RF, "random_forest": MODEL_RF,
    "random-forest": MODEL_RF, "random forest": MODEL_RF,
    "lda": MODEL_LDA, "linear_discriminant": MODEL_LDA, "linear discriminant": MODEL_LDA,
    "linear-discriminant": MODEL_LDA, "discriminant": MODEL_LDA,
}

def normalize_model_type(value: Any) -> Optional[str]:
    """Map a user-supplied name to 'auto' | 'random_forest' | 'lda'; None if unknown."""
    if value is None:
        return MODEL_AUTO
    return _MODEL_ALIASES.get(str(value).strip().lower())

def available_models() -> List[dict]:
    """Choices for a model picker in the UI."""
    return [{"id": key, "label": MODEL_LABELS[key]} for key in MODEL_CHOICES]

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

# Legacy per-raw-channel table (kept so other modules importing it still work).
# The trainer itself now builds modes for the engineered feature names.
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

# ---------------------------------------------------------------------------
# feature engineering (identical code path for training and live prediction)
# ---------------------------------------------------------------------------
def _num(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number

def _slog(value: float) -> float:
    """Signed log: keeps the sign of a change, compresses its size."""
    return math.copysign(math.log1p(abs(value)), value)

def engineer_sample(sample: Dict[str, Any], baseline: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Return the raw sample plus baseline-relative features.

    d_<channel>      signed-log change of the channel from its resting baseline
    r_<channel>_co2  d_<channel> - d_co2: the *direction* of the change relative
                     to the CO2 rise, i.e. the gas mixture, which depends less
                     on how hard the person blew.
    Without a baseline no d_/r_ features are produced (the scaler then rejects
    the sample instead of guessing).
    """
    out: Dict[str, Any] = dict(sample)
    if not baseline:
        return out
    changes: Dict[str, float] = {}
    for name in GAS_CHANNELS:
        value = _num(sample.get(name))
        rest = _num(baseline.get(name))
        if value is None or rest is None:
            continue
        changes[name] = _slog(value - rest)
        out["d_" + name] = changes[name]
    if "co2" in changes:
        for name, change in changes.items():
            if name != "co2":
                out[f"r_{name}_co2"] = change - changes["co2"]
    return out

def model_feature_names(base: List[str]) -> List[str]:
    """Names of the engineered features the model trains on for these raw columns."""
    names: List[str] = []
    gas = [c for c in base if c in GAS_CHANNELS]
    for column in gas:
        names.append("d_" + column)
    if "co2" in gas:
        names.extend(f"r_{c}_co2" for c in gas if c != "co2")
    if INCLUDE_ENVIRONMENT:
        names.extend(c for c in base if c in ENV_FIELDS)
    names.extend(c for c in base if c not in GAS_CHANNELS and c not in ENV_FIELDS)
    return names

def _median_of(values: List[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2

def add_session_baselines(raw) -> tuple:
    """Add base_<channel> columns: each session's resting values.

    The baseline is the median of the session's first BASELINE_ROWS quiet rows
    (eCO2 <= QUIET_CO2). `raw` must already be in chronological order. Returns
    (frame, sessions whose first rows were not quiet, so their baseline is a guess).
    """
    pd = _pandas()
    if raw is None or raw.empty:
        return raw, []
    frame = raw.copy()
    key_col = "session" if "session" in frame.columns else "item"
    keys = frame[key_col].astype(str)
    channels = [c for c in GAS_CHANNELS if c in frame.columns]
    for name in channels:
        frame[name] = pd.to_numeric(frame[name], errors="coerce")
    unsure: List[str] = []
    baselines: Dict[str, Dict[str, float]] = {}
    for key, group in frame.groupby(keys, sort=False):
        quiet = group[group["co2"] <= QUIET_CO2] if "co2" in group.columns else group.iloc[0:0]
        rows = quiet.iloc[:BASELINE_ROWS]
        if rows.empty:
            rows = group.iloc[:BASELINE_ROWS]
            unsure.append(str(key))
        baselines[str(key)] = {
            name: float(rows[name].dropna().median()) if rows[name].notna().any() else float("nan")
            for name in channels
        }
    for name in channels:
        frame["base_" + name] = keys.map(lambda k, n=name: baselines[k][n])
    return frame, unsure

# ---------------------------------------------------------------------------
# fallback classifier (pure Python, no compiled tree DLLs)
# ---------------------------------------------------------------------------
class PureLDA:
    """Shrinkage linear discriminant analysis in pure Python (no sklearn, no DLLs).

    Windows Application Control often blocks sklearn/tree/_criterion*.pyd, so
    this is the model that actually runs on such machines. All classes share one
    covariance matrix (shrunk toward a diagonal so it stays invertible with few
    rows), which handles the strong correlation between the gas channels far
    better than per-class centroids. Class priors are uniform, so a label with
    fewer recordings is not disadvantaged. Probabilities are a softmax of the
    linear scores.
    """

    SHRINKAGE = 0.2

    def __init__(self, shrinkage: Optional[float] = None):
        self.shrinkage = self.SHRINKAGE if shrinkage is None else shrinkage
        self.classes_: List[str] = []
        self.means_: List[List[float]] = []
        self.coef_: List[List[float]] = []
        self.intercept_: List[float] = []

    @staticmethod
    def _invert(matrix: List[List[float]]) -> List[List[float]]:
        size = len(matrix)
        work = [list(row) + [1.0 if i == j else 0.0 for j in range(size)] for i, row in enumerate(matrix)]
        for col in range(size):
            pivot = max(range(col, size), key=lambda r: abs(work[r][col]))
            if abs(work[pivot][col]) < 1e-12:
                work[pivot][col] = 1e-12
            work[col], work[pivot] = work[pivot], work[col]
            scale = work[col][col]
            work[col] = [v / scale for v in work[col]]
            for r in range(size):
                if r != col and work[r][col] != 0.0:
                    factor = work[r][col]
                    work[r] = [v - factor * w for v, w in zip(work[r], work[col])]
        return [row[size:] for row in work]

    def fit(self, X, y):
        grouped: Dict[str, List[List[float]]] = {}
        for row, label in zip(X, y):
            grouped.setdefault(str(label), []).append([float(v) for v in row])
        self.classes_ = sorted(grouped)
        width = len(next(iter(grouped.values()))[0])
        total = sum(len(rows) for rows in grouped.values())
        self.means_ = []
        cov = [[0.0] * width for _ in range(width)]
        for label in self.classes_:
            rows = grouped[label]
            mean = [sum(r[i] for r in rows) / len(rows) for i in range(width)]
            self.means_.append(mean)
            for r in rows:
                diff = [r[i] - mean[i] for i in range(width)]
                for i in range(width):
                    for j in range(width):
                        cov[i][j] += diff[i] * diff[j]
        denominator = max(total - len(self.classes_), 1)
        cov = [[v / denominator for v in row] for row in cov]
        spread = sum(cov[i][i] for i in range(width)) / width
        alpha = min(max(self.shrinkage, 0.0), 1.0)
        for i in range(width):
            for j in range(width):
                cov[i][j] *= (1.0 - alpha)
            cov[i][i] += alpha * spread + 1e-9
        inverse = self._invert(cov)
        self.coef_, self.intercept_ = [], []
        for mean in self.means_:
            weights = [sum(inverse[i][j] * mean[j] for j in range(width)) for i in range(width)]
            self.coef_.append(weights)
            self.intercept_.append(-0.5 * sum(m * w for m, w in zip(mean, weights)))
        return self

    @property
    def feature_importances_(self) -> List[float]:
        """How much each (standardized) feature differs between classes, sums to 1."""
        if not self.coef_:
            raise AttributeError("not fitted")
        width = len(self.coef_[0])
        spread = [max(c[i] for c in self.coef_) - min(c[i] for c in self.coef_) for i in range(width)]
        total = sum(spread) or 1.0
        return [v / total for v in spread]

    def _scores(self, row) -> List[float]:
        return [
            sum(w * v for w, v in zip(weights, row)) + bias
            for weights, bias in zip(self.coef_, self.intercept_)
        ]

    def predict(self, X):
        out = []
        for row in X:
            scores = self._scores([float(v) for v in row])
            out.append(self.classes_[scores.index(max(scores))])
        return out

    def predict_proba(self, X):
        out = []
        for row in X:
            scores = self._scores([float(v) for v in row])
            top = max(scores)
            exps = [math.exp(max(s - top, -700.0)) for s in scores]
            total = sum(exps) or 1.0
            out.append([e / total for e in exps])
        return out

NearestCentroid = PureLDA  # old name, kept so other modules that import it keep working

# ---------------------------------------------------------------------------
# time ordering + breath-window trimming
# ---------------------------------------------------------------------------
_WALL_CLOCK_COLUMNS = ("_time", "time", "recorded_at")
_COUNTER_COLUMNS = ("timestamp_ns", "timestamp", "device_ms", "time", "_time", "recorded_at")

def _timeline(frame):
    """Sortable float per row (epoch seconds, or a device counter); NaN if unknown."""
    pd = _pandas()
    key = pd.Series(float("nan"), index=frame.index, dtype="float64")
    epoch = pd.Timestamp("1970-01-01", tz="UTC")
    for name in _WALL_CLOCK_COLUMNS:
        if name not in frame.columns or pd.api.types.is_numeric_dtype(frame[name]):
            continue
        try:
            stamps = pd.to_datetime(frame[name], utc=True, errors="coerce", format="ISO8601")
        except (TypeError, ValueError):
            stamps = pd.to_datetime(frame[name], utc=True, errors="coerce")
        key = key.fillna((stamps - epoch).dt.total_seconds())
    if key.isna().all():
        for name in _COUNTER_COLUMNS:
            if name in frame.columns and pd.api.types.is_numeric_dtype(frame[name]):
                key = pd.to_numeric(frame[name], errors="coerce").astype("float64")
                break
    return key

def _sort_chronological(raw):
    """Order rows by session, then by real time, so 'position in session' is meaningful."""
    if raw is None or raw.empty:
        return raw
    frame = raw.reset_index(drop=True)
    frame = frame.assign(_sess=(frame["session"].astype(str) if "session" in frame.columns else ""),
                         _key=_timeline(frame))
    frame = frame.sort_values(["_sess", "_key"], kind="mergesort", na_position="last")
    return frame.drop(columns=["_sess", "_key"]).reset_index(drop=True)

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
    """Return (onset, offset, kind) for the in-blow samples of one session.

    Breath takes look like: a few quiet rows at co2≈400, a sharp gas rise while
    the person blows, then a recovery tail after they stop. Ambient / background
    sessions never leave the floor, so they are kept whole.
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
        _, _, amount = rise(co2)
        if amount >= 80:
            sig = co2
    if sig is None and voc1:
        base, _, amount = rise(voc1)
        if amount >= max(40.0, 0.12 * (base + 1)):
            sig = voc1
            kind = "voc1"
    if sig is None:
        return 0, n, "ambient"

    base, _, amount = rise(sig)
    on_delta = 40.0 if kind == "co2" else max(15.0, 0.06 * (base + 1))
    thresh_on = base + on_delta
    onset = None
    for i in range(n - 1):
        if sig[i] >= thresh_on and sig[i + 1] >= thresh_on:
            onset = i
            break
    if onset is None:
        return 0, n, "ambient"

    peak_i = max(range(n), key=lambda i: sig[i])
    peak_i = max(peak_i, onset)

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
    total = 0 if raw is None else int(len(raw))
    empty = {"dropped": 0, "kept": total, "sessions_trimmed": 0, "sessions_full": 0}
    if raw is None or raw.empty or "session" not in raw.columns:
        return raw, empty

    ordered_all = _sort_chronological(raw)
    keep_idx: List[Any] = []
    dropped = trimmed = full = 0
    for _, group in ordered_all.groupby(ordered_all["session"].astype(str), sort=False, dropna=False):
        onset, offset, kind = _breath_window(group)
        n = len(group)
        if kind == "blow" and (onset > 0 or offset < n):
            trimmed += 1
        else:
            full += 1
        chosen = group.iloc[onset:offset]
        dropped += n - len(chosen)
        keep_idx.extend(chosen.index.tolist())
    if not keep_idx:
        return ordered_all.iloc[0:0], {**empty, "dropped": total, "kept": 0}
    out = ordered_all.loc[keep_idx]
    return out, {
        "dropped": int(dropped),
        "kept": int(len(out)),
        "sessions_trimmed": int(trimmed),
        "sessions_full": int(full),
    }

# ---------------------------------------------------------------------------
# scaler
# ---------------------------------------------------------------------------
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
            mode = int(self.modes.get(name, PREP_STD))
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
            value = _num(sample.get(name))
            if value is None:
                return None
            mode = self.kept_modes[i]
            if mode == PREP_STD:
                denom = self.std_devs[i] or 1.0
                out.append((value - self.means[i]) / denom)
            elif mode == PREP_NORM:
                denom = self.ranges[i] or 1.0
                out.append((value - self.mins[i]) / denom)
            else:
                out.append(value)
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

# ---------------------------------------------------------------------------
# honest evaluation helpers
# ---------------------------------------------------------------------------
def _make_folds(labels: List[str], groups: List[str]) -> Tuple[str, List[tuple], dict]:
    """Build leakage-aware train/test index splits.

    groups[i] is the recording session of row i. Rows are assumed to be in
    chronological order inside each session.
    """
    n = len(labels)
    gids = [f"{g}|{l}" for g, l in zip(groups, labels)]
    sessions_by_label: Dict[str, List[str]] = {}
    for gid, label in zip(gids, labels):
        bucket = sessions_by_label.setdefault(label, [])
        if gid not in bucket:
            bucket.append(gid)
    per_label = {label: len(v) for label, v in sessions_by_label.items()}
    fewest = min(per_label.values())

    if fewest >= 2:  # hold out whole sessions -> measures generalisation to new sessions
        splits = min(CV_FOLDS, fewest)
        fold_of: Dict[str, int] = {}
        for gid_list in sessions_by_label.values():
            for j, gid in enumerate(sorted(gid_list)):
                fold_of[gid] = j % splits
        row_fold = [fold_of[g] for g in gids]
        folds = [
            ([i for i in range(n) if row_fold[i] != f], [i for i in range(n) if row_fold[i] == f])
            for f in range(splits)
        ]
        return "session_holdout", folds, {"folds": splits, "purge_rows": 0, "sessions_per_label": per_label}

    # one session for some label -> blocked CV inside each session with a purge gap
    sizes = Counter(gids)
    smallest = min(sizes.values())
    k = max(2, min(CV_FOLDS, smallest // 6))
    purge = min(CV_PURGE, smallest // 10)
    position: List[int] = []
    seen: Dict[str, int] = {}
    for gid in gids:
        position.append(seen.get(gid, 0))
        seen[gid] = position[-1] + 1
    block = [position[i] * k // sizes[gids[i]] for i in range(n)]
    where = {(gids[i], position[i]): i for i in range(n)}
    folds = []
    for f in range(k):
        test = [i for i in range(n) if block[i] == f]
        if not test:
            continue
        banned = set(test)
        for i in test:
            for d in range(-purge, purge + 1):
                j = where.get((gids[i], position[i] + d))
                if j is not None:
                    banned.add(j)
        folds.append(([i for i in range(n) if i not in banned], test))
    return "blocked_time", folds, {"folds": len(folds), "purge_rows": purge, "sessions_per_label": per_label}

def _cv_predict(X, y, names, folds, modes, make_model) -> List[Optional[str]]:
    """Out-of-fold predictions; the scaler is refit on each training fold."""
    oof: List[Optional[str]] = [None] * len(y)
    for train_idx, test_idx in folds:
        if not test_idx or len({y[i] for i in train_idx}) < 2:
            continue
        scaler = ColumnScaler(modes).fit([X[i] for i in train_idx], names)
        if not scaler.features:
            continue
        x_train = scaler.transform_rows([X[i] for i in train_idx], names)
        x_test = scaler.transform_rows([X[i] for i in test_idx], names)
        model = make_model()
        model.fit(x_train, [y[i] for i in train_idx])
        for i, label in zip(test_idx, model.predict(x_test)):
            oof[i] = str(label)
    return oof

def _classification_report(y_true: List[str], y_pred: List[str]) -> dict:
    """Same layout as sklearn's classification_report(output_dict=True)."""
    labels = sorted(set(y_true) | set(y_pred))
    report: Dict[str, Any] = {}
    total = len(y_true)
    rows = []
    for label in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == label and p != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        rows.append((precision, recall, f1, tp + fn))
        report[label] = {"precision": precision, "recall": recall, "f1-score": f1, "support": tp + fn}
    report["accuracy"] = sum(1 for t, p in zip(y_true, y_pred) if t == p) / total if total else 0.0
    count = len(rows) or 1
    report["macro avg"] = {
        "precision": sum(r[0] for r in rows) / count,
        "recall": sum(r[1] for r in rows) / count,
        "f1-score": sum(r[2] for r in rows) / count,
        "support": total,
    }
    weight = sum(r[3] for r in rows) or 1
    report["weighted avg"] = {
        "precision": sum(r[0] * r[3] for r in rows) / weight,
        "recall": sum(r[1] * r[3] for r in rows) / weight,
        "f1-score": sum(r[2] * r[3] for r in rows) / weight,
        "support": total,
    }
    return report

def _confusion(y_true: List[str], y_pred: List[str]) -> Dict[str, Dict[str, int]]:
    table: Dict[str, Dict[str, int]] = {}
    for t, p in zip(y_true, y_pred):
        row = table.setdefault(t, {})
        row[p] = row.get(p, 0) + 1
    return table

def _session_time_keys(frame):
    """'session|epoch-ms' per row, or None when the frame has no usable timestamps.

    Local CSVs carry timestamp_ns, cloud rows carry _time (recorded_at); both come
    from the same sample, and (session, recorded_at) is unique in voc_readings.
    Sensor values can't be compared directly: the database stores co2/voc1 as integers.
    """
    pd = _pandas()
    if "session" not in frame.columns:
        return None
    if "timestamp_ns" in frame.columns:
        ms = (pd.to_numeric(frame["timestamp_ns"], errors="coerce") / 1e6).round()
    elif "_time" in frame.columns:
        stamps = pd.to_datetime(frame["_time"], utc=True, errors="coerce")
        ms = ((stamps - pd.Timestamp("1970-01-01", tz="UTC")) / pd.Timedelta(milliseconds=1)).round()
    else:
        return None
    if ms.isna().all():
        return None
    return frame["session"].astype(str) + "|" + ms.astype("Int64").astype(str)


def _row_keys(frame, columns: List[str]):
    """One string key per row (values rounded) plus an occurrence counter."""
    pd = _pandas()
    key = None
    for column in columns:
        if column in ("session", "item"):
            part = frame[column].astype(str)
        else:
            part = pd.to_numeric(frame[column], errors="coerce").round(4).astype(str)
        key = part if key is None else key + "|" + part
    return key + "#" + key.groupby(key).cumcount().astype(str)

# ---------------------------------------------------------------------------
# the classifier
# ---------------------------------------------------------------------------
class SmellClassifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.features: List[str] = model_feature_names(self._base_features())
        self.model_path = os.path.join(settings.data_dir, "breath_model.pkl")

        # Re-entrant: status() is called from code paths that may already hold it.
        self._lock = threading.RLock()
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
        requested = getattr(settings, "model_type", None) or os.getenv("VOC_MODEL_TYPE")
        self.model_type: str = normalize_model_type(requested) or MODEL_AUTO
        self.scaler: Optional[ColumnScaler] = None
        self.trained_version: Optional[str] = None
        self.human_dataset = False
        self.trim_stats: Dict[str, int] = {}

        # live prediction state: resting baseline + short probability history
        self._quiet_rows: deque = deque(maxlen=BASELINE_ROWS)
        self._baseline: Optional[Dict[str, float]] = None
        self._recent: deque = deque(maxlen=SMOOTH_WINDOW)
        self._recent_classes: Optional[List[str]] = None
        self.live_note: Optional[str] = None

        # Load off the main thread — importing sklearn/joblib on Windows can
        # sit silent for a minute and looks like the app is frozen.
        self._loader = threading.Thread(target=self._load, name="voc-model-load", daemon=True)
        self._loader.start()

    def wait_loaded(self, timeout: Optional[float] = None) -> None:
        """Block until the saved model (if any) has been loaded from disk."""
        self._loader.join(timeout)

    def _base_features(self) -> List[str]:
        return list(self.settings.field_names) or list(DEFAULT_FEATURES)

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.model_path):
            return
        try:
            payload = _joblib().load(self.model_path)
            # Only the current dict layout is accepted. Older pickles (no scaler, or
            # trained on the old features / with the leaky evaluation) are left
            # unloaded so the app retrains at startup.
            if not isinstance(payload, dict) or int(payload.get("format", 1)) < MODEL_FORMAT:
                return
            scaler_payload = payload.get("scaler")
            model = payload.get("model")
            if model is None or not scaler_payload:
                return
            scaler = ColumnScaler.from_dict(scaler_payload)
            with self._lock:
                self.model = model
                self.scaler = scaler
                self.features = list(scaler.features) or self.features
                self.metrics = payload.get("metrics")
                self.last_trained_at = payload.get("trained_at")
                self.trained_version = payload.get("trained_version")
                self.human_dataset = bool(payload.get("human_dataset"))
                self.trim_stats = dict(payload.get("trim_stats") or {})
                self.backend = payload.get("backend") or type(model).__name__
                chosen = normalize_model_type(payload.get("model_type"))
                if chosen:
                    self.model_type = chosen
                self.ready = True
        except Exception as exc:
            # A RandomForest pickle cannot be loaded if sklearn DLLs are blocked.
            with self._lock:
                self.ready = False
                self.model = None
            log.warning("could not load %s: %s", self.model_path, exc)

    def _save(self) -> None:
        os.makedirs(self.settings.data_dir, exist_ok=True)
        _joblib().dump(
            {
                "format": MODEL_FORMAT,
                "model_type": self.model_type,
                "backend": self.backend,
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
        for name in sorted(os.listdir(directory)):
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
        return CloudStore(self.settings).list_versions()

    def _load_cloud(self, version: Optional[str] = None):
        store = CloudStore(self.settings)
        result = store.load_training_frame(version)
        if result is None or getattr(result, "empty", True):
            if store.last_query_error:
                log.warning("cloud query for training failed: %s", store.last_query_error)
            return _pandas().DataFrame()
        if version:
            if "version" not in result.columns:
                return _pandas().DataFrame()
            result = result[result["version"].astype(str).str.strip() == version]
        return result

    def _merge_sources(self, csv_df, cloud_df) -> tuple:
        """Concatenate CSV + cloud rows, dropping cloud rows already present locally."""
        pd = _pandas()
        have_csv = csv_df is not None and not csv_df.empty
        have_cloud = cloud_df is not None and not cloud_df.empty
        duplicates = 0
        if have_csv and have_cloud:
            csv_keys = _session_time_keys(csv_df)
            cloud_keys = _session_time_keys(cloud_df)
            if csv_keys is not None and cloud_keys is not None:
                fresh = ~cloud_keys.isin(set(csv_keys))
                duplicates = int((~fresh).sum())
                cloud_df = cloud_df[fresh]
            else:
                cols = [c for c in ("session", "item", *self._base_features())
                        if c in csv_df.columns and c in cloud_df.columns]
                if "item" in cols and len(cols) >= 3:
                    local = set(_row_keys(csv_df, cols))
                    fresh = ~_row_keys(cloud_df, cols).isin(local)
                    duplicates = int((~fresh).sum())
                    cloud_df = cloud_df[fresh]
        parts = [p for p in (csv_df if have_csv else None, cloud_df if have_cloud else None)
                 if p is not None and not p.empty]
        raw = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        return raw, duplicates

    def _prepare(self, raw, version: Optional[str] = None):
        """Return (frame[base features + item (+ session)], base feature names)."""
        pd = _pandas()
        if raw is None or raw.empty or "item" not in raw.columns:
            return None, []
        if version:
            if "version" not in raw.columns:
                return None, []
            version_values = raw["version"].fillna("").astype(str).str.strip()
            raw = raw[version_values == version]
            if raw.empty:
                return None, []
        features = [name for name in self._base_features() if name in raw.columns]
        if len(features) < 3:
            return None, []
        base_cols = [c for c in raw.columns if c.startswith("base_") and c[5:] in GAS_CHANNELS]
        keep = features + base_cols + ["item"] + (["session"] if "session" in raw.columns else [])
        frame = raw[keep].copy()
        frame[features + base_cols] = frame[features + base_cols].apply(pd.to_numeric, errors="coerce")
        frame = frame.replace([float("inf"), float("-inf")], float("nan"))
        frame["item"] = unify_item_labels(frame["item"].tolist())
        frame = frame[frame["item"] != ""]
        frame = frame.dropna(subset=features + base_cols + ["item"])
        if "session" in frame.columns:
            frame["session"] = frame["session"].fillna("unknown").astype(str)
        if frame.empty:
            return None, []
        return frame.reset_index(drop=True), features

    # -- train / predict ---------------------------------------------------
    def _fail(self, message: str, version, human_dataset: bool, trim_stats: dict,
              rows: int = 0, classes: Optional[Dict[str, int]] = None) -> dict:
        with self._lock:
            self.ready = False
            self.model = None
            self.scaler = None
            self.source_rows = rows
            self.source_classes = classes or {}
            self.trained_version = version
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = message
        return self.status()

    @staticmethod
    def _model_factory(model_type: str, forest: Any) -> Tuple[str, Callable[[], Any], Optional[str]]:
        """Return (backend id, model factory, note about a fallback or None)."""
        if model_type == MODEL_LDA:
            return MODEL_LDA, PureLDA, None
        if forest is not None:
            return MODEL_RF, lambda: forest(**RF_PARAMS), None
        if model_type == MODEL_RF:
            note = "random forest is unavailable (sklearn is blocked or missing) — LDA was used instead"
        else:
            note = "sklearn is unavailable — the automatic choice fell back to LDA"
        return MODEL_LDA, PureLDA, note

    def train(self, version: Optional[str] = None, human_dataset: bool = False,
              model_type: Optional[str] = None) -> dict:
        """Train. `model_type` is 'auto' | 'random_forest' | 'lda'; None keeps the last choice."""
        requested = self.model_type if model_type is None else normalize_model_type(model_type)
        if requested is None:
            with self._lock:
                self.last_error = (
                    f"unknown model_type {model_type!r}; choose one of: {', '.join(MODEL_CHOICES)}"
                )
            return self.status()
        with self._lock:
            busy = self.training
            if not busy:
                self.training = True
                self.last_error = None
        if busy:  # already training: report, don't wait and don't start a second run
            return self.status()

        try:
            return self._train_unlocked(version, human_dataset=bool(human_dataset), model_type=requested)
        except Exception as exc:  # never leave the UI stuck on "training"
            log.exception("training failed")
            with self._lock:
                self.last_error = f"training failed: {exc}"
            return self.status()
        finally:
            with self._lock:
                self.training = False

    def _train_unlocked(self, version: Optional[str] = None, human_dataset: bool = False,
                        model_type: str = MODEL_AUTO) -> dict:
        csv_df = self._load_csv()
        cloud_df = self._load_cloud(version)
        raw, duplicates = self._merge_sources(csv_df, cloud_df)
        raw = _sort_chronological(raw)
        # resting baseline per session, computed on the FULL recording (before trimming)
        raw, unsure_baselines = add_session_baselines(raw)

        trim_stats = {"dropped": 0, "kept": int(len(raw)), "sessions_trimmed": 0, "sessions_full": 0}
        if human_dataset and raw is not None and not raw.empty:
            raw, trim_stats = trim_breath_windows(raw)

        frame, base = self._prepare(raw, version)
        if frame is None:
            return self._fail("no labelled samples yet — record at least two different smells",
                              version, human_dataset, trim_stats)

        counts = Counter(frame["item"].tolist())
        if len(counts) < MIN_CLASSES:
            return self._fail(
                f"need at least {MIN_CLASSES} different labels to train "
                f"(have {len(counts)}: {', '.join(counts)})",
                version, human_dataset, trim_stats, len(frame), dict(counts))

        warnings: List[str] = []
        if unsure_baselines:
            warnings.append(
                "these sessions did not start at rest (eCO2 > %d in the first rows), so their baseline is "
                "a guess: %s" % (QUIET_CO2, ", ".join(sorted(unsure_baselines)[:5]))
            )
        dropped_classes = {label: c for label, c in counts.items() if c < MIN_PER_CLASS}
        if dropped_classes:
            frame = frame[~frame["item"].isin(dropped_classes)].reset_index(drop=True)
            warnings.append(
                "labels left out (fewer than %d samples): %s"
                % (MIN_PER_CLASS, ", ".join(f"{k} ({v})" for k, v in sorted(dropped_classes.items())))
            )
            counts = Counter(frame["item"].tolist())
        source_classes = {str(k): int(v) for k, v in counts.items()}
        if len(counts) < MIN_CLASSES:
            return self._fail(
                f"need at least {MIN_CLASSES} labels with {MIN_PER_CLASS}+ samples each "
                f"(have {source_classes})", version, human_dataset, trim_stats, len(frame), source_classes)
        if len(frame) < MIN_SAMPLES:
            return self._fail(f"need at least {MIN_SAMPLES} labelled samples (have {len(frame)})",
                              version, human_dataset, trim_stats, len(frame), source_classes)

        names = model_feature_names(base)
        if len(names) < 3:
            return self._fail("not enough sensor channels left after excluding environment fields",
                              version, human_dataset, trim_stats, len(frame), source_classes)

        y = frame["item"].astype(str).tolist()
        groups = frame["session"].tolist() if "session" in frame.columns else list(y)
        records = frame.to_dict("records")
        engineered = [
            engineer_sample(r, {c: r.get("base_" + c) for c in GAS_CHANNELS})
            for r in records
        ]
        if any(name not in engineered[0] for name in names):
            return self._fail("baseline features could not be built (missing gas channels)",
                              version, human_dataset, trim_stats, len(frame), source_classes)
        X = [[row[name] for name in names] for row in engineered]
        modes = {name: PREP_STD for name in names}

        # ---- honest evaluation (out-of-fold) --------------------------------
        # sklearn is only imported when the random forest could be used, so choosing
        # LDA never touches (and is never blocked by) the compiled sklearn files.
        forest = None if model_type == MODEL_LDA else _try_sklearn()
        backend, make_model, model_note = self._model_factory(model_type, forest)
        if model_note:
            warnings.append(model_note)
        strategy, folds, split_info = _make_folds(y, groups)
        oof = _cv_predict(X, y, names, folds, modes, make_model)
        scored = [(t, p) for t, p in zip(y, oof) if p is not None]
        if not scored:
            return self._fail("could not evaluate the model (too little data per fold)",
                              version, human_dataset, trim_stats, len(frame), source_classes)
        y_true = [t for t, _ in scored]
        y_pred = [p for _, p in scored]
        report = _classification_report(y_true, y_pred)
        accuracy = float(report["accuracy"])
        baseline = max(counts.values()) / len(y)

        # Score every algorithm that is cheap to run here, so the choice can be made on evidence.
        comparison: Dict[str, dict] = {
            backend: {"accuracy": accuracy, "macro_f1": float(report["macro avg"]["f1-score"]),
                      "selected": True},
        }
        if backend == MODEL_RF:
            other = _cv_predict(X, y, names, folds, modes, PureLDA)
            pairs = [(t, p) for t, p in zip(y, other) if p is not None]
            if pairs:
                other_report = _classification_report([t for t, _ in pairs], [p for _, p in pairs])
                comparison[MODEL_LDA] = {"accuracy": float(other_report["accuracy"]),
                                         "macro_f1": float(other_report["macro avg"]["f1-score"]),
                                         "selected": False}

        # Would temperature / humidity alone have "predicted" the label?
        env_cols = [c for c in base if c in ENV_FIELDS]
        env_accuracy = None
        if env_cols and not INCLUDE_ENVIRONMENT:
            env_rows = [[float(r.get(c, 0.0)) for c in env_cols] for r in engineered]
            env_oof = _cv_predict(env_rows, y, env_cols, folds, {c: PREP_STD for c in env_cols}, make_model)
            pairs = [(t, p) for t, p in zip(y, env_oof) if p is not None]
            if pairs:
                env_accuracy = sum(1 for t, p in pairs if t == p) / len(pairs)
                if env_accuracy >= 0.6 and env_accuracy > baseline + 0.2:
                    warnings.append(
                        f"{', '.join(env_cols)} alone identify the label {env_accuracy:.0%} of the time — "
                        "they fingerprint the recording session, so they are excluded from the model"
                    )
        if strategy == "blocked_time":
            warnings.append(
                "some labels have a single recording session, so accuracy only shows consistency inside "
                "that session; record >= 2 sessions per label (different days/rooms) for a real "
                "generalisation estimate"
            )
        if max(counts.values()) > 3 * min(counts.values()):
            warnings.append("classes are imbalanced (>3x); balanced class weights are used")

        # ---- final model on all data ---------------------------------------
        scaler = ColumnScaler(modes).fit(X, names)
        model = make_model()
        model.fit(scaler.transform_rows(X, names), y)
        features = list(scaler.features)
        importances: Dict[str, float] = {}
        if hasattr(model, "feature_importances_"):
            importances = {
                name: round(float(score), 4)
                for name, score in zip(features, model.feature_importances_)
            }

        csv_rows = int(len(csv_df)) if csv_df is not None and not csv_df.empty else 0
        cloud_rows = int(len(cloud_df)) if cloud_df is not None and not cloud_df.empty else 0
        with self._lock:
            self.model = model
            self.features = features
            self.scaler = scaler
            self.backend = backend
            self.model_type = model_type
            self.ready = True
            self.last_trained_at = time.time()
            self.trained_version = version
            self.human_dataset = human_dataset
            self.trim_stats = trim_stats
            self.last_error = None
            self.source_rows = int(len(frame))
            self.source_classes = source_classes
            self._recent.clear()
            self.metrics = {
                "samples": self.source_rows,
                "classes": source_classes,
                "accuracy": accuracy,                      # out-of-fold, NOT a random split
                "macro_f1": float(report["macro avg"]["f1-score"]),
                "baseline_accuracy": baseline,             # always guessing the biggest class
                "report": report,
                "confusion": _confusion(y_true, y_pred),
                "importances": importances,
                "features": list(features),
                "backend": backend,
                "model_type": model_type,
                "model_note": model_note,
                "comparison": comparison,
                "scaling": scaler.summary(),
                "split": {"strategy": strategy, "evaluated_rows": len(scored), **split_info},
                "warnings": warnings,
                "environment_only_accuracy": env_accuracy,
                "excluded_features": [] if INCLUDE_ENVIRONMENT else list(ENV_FIELDS),
                "baseline": {"quiet_co2": QUIET_CO2, "rows": BASELINE_ROWS,
                             "smooth_window": SMOOTH_WINDOW, "unsure_sessions": len(unsure_baselines)},
                "dropped_classes": dropped_classes,
                "duplicates_removed": duplicates,
                "csv_rows": csv_rows,
                "cloud_rows": cloud_rows,
                "influx_rows": cloud_rows,
                "human_dataset": human_dataset,
                "trim": trim_stats,
            }
        # Disk write outside the lock so live predictions / status polls never wait on it.
        try:
            self._save()
        except Exception as exc:
            log.warning("could not save model: %s", exc)

        log.info(
            "trained (%s, requested %s) on %d samples / %d classes: %s accuracy=%.3f macroF1=%.3f "
            "(baseline %.3f, human=%s, trimmed=%s, duplicates=%d)",
            backend, model_type, self.source_rows, len(counts), strategy, accuracy,
            self.metrics["macro_f1"], baseline, human_dataset, trim_stats.get("dropped", 0), duplicates,
        )
        for message in warnings:
            log.warning("training note: %s", message)
        return self.status()

    def train_async(
        self, on_done: Optional[Callable[[dict], None]] = None,
        version: Optional[str] = None,
        human_dataset: Optional[bool] = None,
        model_type: Optional[str] = None,
    ) -> None:
        if human_dataset is None:
            human_dataset = self.human_dataset

        def run() -> None:
            result = self.train(version, human_dataset=bool(human_dataset), model_type=model_type)
            if on_done:
                on_done(result)

        threading.Thread(target=run, name="voc-train", daemon=True).start()

    # -- live baseline -----------------------------------------------------
    def reset_baseline(self) -> None:
        """Forget the resting baseline (call when the sensor is moved / re-warmed)."""
        with self._lock:
            self._quiet_rows.clear()
            self._baseline = None
            self._recent.clear()
            self.live_note = "waiting for a resting baseline"

    def set_baseline(self, sample: Dict[str, Any]) -> bool:
        """Use this sample's gas values as the resting baseline."""
        values = {name: _num(sample.get(name)) for name in GAS_CHANNELS}
        values = {k: v for k, v in values.items() if v is not None}
        if not values:
            return False
        with self._lock:
            self._quiet_rows.clear()
            self._quiet_rows.append(values)
            self._baseline = dict(values)
            self._recent.clear()
        return True

    def _track_baseline(self, sample: Dict[str, Any]) -> None:
        """Called with the lock held. Quiet rows update the baseline and start a new breath."""
        row = {name: _num(sample.get(name)) for name in GAS_CHANNELS}
        self._quiet_rows.append({k: v for k, v in row.items() if v is not None})
        baseline: Dict[str, float] = {}
        for name in GAS_CHANNELS:
            values = [r[name] for r in self._quiet_rows if name in r]
            if values:
                baseline[name] = _median_of(values)
        self._baseline = baseline or None
        self._recent.clear()

    def predict(self, sample: Dict[str, float], baseline: Optional[Dict[str, float]] = None) -> Optional[dict]:
        """Classify one live reading.

        Gas values are compared with the resting baseline. Unless a `baseline`
        dict is passed, it is tracked automatically from quiet readings
        (eCO2 <= QUIET_CO2), so the sensor should rest for a few seconds before
        each blow. Returns None until a baseline and a model exist.
        """
        with self._lock:
            model = self.model
            ready = self.ready
            scaler = self.scaler
        if not ready or model is None or scaler is None:
            return None

        co2 = _num(sample.get("co2"))
        quiet = co2 is not None and co2 <= QUIET_CO2
        with self._lock:
            if baseline is not None:
                self._baseline = {k: v for k, v in ((n, _num(baseline.get(n))) for n in GAS_CHANNELS) if v is not None}
            elif quiet:
                self._track_baseline(sample)
            active = dict(self._baseline) if self._baseline else None
            if active is None:
                self.live_note = "waiting for a resting baseline (keep the sensor at rest for a few seconds)"
        if active is None:
            return None

        values = scaler.transform_row(engineer_sample(sample, active))
        if values is None:
            return None
        try:
            proba = [float(p) for p in model.predict_proba([values])[0]]
            classes = [str(c) for c in model.classes_]
        except Exception as exc:
            log.warning("predict failed: %s", exc)
            return None

        with self._lock:
            if self._recent_classes != classes:
                self._recent.clear()
                self._recent_classes = classes
            self._recent.append(proba)
            count = len(self._recent)
            averaged = [sum(p[i] for p in self._recent) / count for i in range(len(classes))]
            self.live_note = None
        label = classes[averaged.index(max(averaged))]
        ranking = sorted(
            ({"item": cls, "confidence": round(p * 100, 1)} for cls, p in zip(classes, averaged)),
            key=lambda item: item["confidence"],
            reverse=True,
        )
        item, confidence, ranking = unify_ranking(ranking, label)
        result = {"item": item, "confidence": confidence, "ranking": ranking,
                  "samples_averaged": count, "at_rest": quiet}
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
                "model_type": self.model_type,
                "available_models": available_models(),
                "trained_version": self.trained_version,
                "human_dataset": self.human_dataset,
                "baseline": dict(self._baseline) if self._baseline else None,
                "live_note": self.live_note,
            }
