"""Shared voc_readings table — same layout as upload.py."""

from datetime import datetime, timezone
from typing import Dict, Union

TABLE = "voc_readings"

# File/source column -> (db column, converter) — matches upload.py
COLUMNS = [
    ("time", "recorded_at", None),
    ("timestamp", "device_ms", None),
    ("item", "item", None),
    ("session", "session", None),
    ("version", "version", None),
    ("co", "co", None),
    ("co2", "co2", None),
    ("eth", "eth", None),
    ("humd", "humd", None),
    ("no2", "no2", None),
    ("pres", "pres", None),
    ("temp", "temp", None),
    ("voc1", "voc1", None),
    ("voc2", "voc2", None),
]

DB_COLUMNS = [db for _, db, _ in COLUMNS]
SENSOR_COLUMNS = ["co", "co2", "eth", "humd", "no2", "pres", "temp", "voc1", "voc2"]
INT_COLUMNS = {"co2", "voc1"}

CREATE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id           BIGSERIAL PRIMARY KEY,
    recorded_at  TIMESTAMPTZ      NOT NULL,
    device_ms    BIGINT,
    item         TEXT             NOT NULL,
    session      TEXT             NOT NULL,
    version      TEXT,
    co           DOUBLE PRECISION,
    co2          INTEGER,
    eth          DOUBLE PRECISION,
    humd         DOUBLE PRECISION,
    no2          DOUBLE PRECISION,
    pres         DOUBLE PRECISION,
    temp         DOUBLE PRECISION,
    voc1         INTEGER,
    voc2         DOUBLE PRECISION,
    UNIQUE (session, recorded_at)
);
"""

INDEX_SQL = [
    f"CREATE INDEX IF NOT EXISTS voc_readings_item_idx ON {TABLE} (lower(item))",
    f"CREATE INDEX IF NOT EXISTS voc_readings_session_idx ON {TABLE} (session)",
    f"CREATE INDEX IF NOT EXISTS voc_readings_time_idx ON {TABLE} (recorded_at DESC)",
]

INSERT_SQL = (
    f"INSERT INTO {TABLE} ({', '.join(DB_COLUMNS)}) VALUES %s "
    f"ON CONFLICT (session, recorded_at) DO NOTHING"
)


def _sensor_value(sample: Dict, name: str):
    value = sample.get(name)
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return int(round(number)) if name in INT_COLUMNS else number


def sample_to_row(
    item: str,
    session: str,
    version: str,
    sample: Dict[str, Union[float, int, str]],
    timestamp_ns: int,
) -> tuple:
    recorded_at = datetime.fromtimestamp(int(timestamp_ns) / 1e9, tz=timezone.utc)
    return (
        recorded_at,
        int(timestamp_ns) // 1_000_000,
        str(item),
        str(session),
        (version or "").strip() or None,
        *(_sensor_value(sample, name) for name in SENSOR_COLUMNS),
    )
