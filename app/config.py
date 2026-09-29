"""Configuration loaded from environment / .env."""

import os
from dataclasses import dataclass, field
from typing import List
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dotenv import load_dotenv

load_dotenv()

try:
    import certifi

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except Exception:
    certifi = None


def _csv_env(name: str, default: str) -> List[str]:
    return [part.strip() for part in os.getenv(name, default).split(",") if part.strip()]


def _with_ssl(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("sslmode", "require")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


_PLACEHOLDER_PASSWORDS = ("YOUR_PASSWORD", "YOUR-PASSWORD", "[YOUR-PASSWORD]", "YOUR_API_TOKEN")


@dataclass
class Settings:
    serial_port: str = os.getenv("SERIAL_PORT", "")
    serial_baud: int = int(os.getenv("SERIAL_BAUD", "115200"))
    field_names: List[str] = field(
        default_factory=lambda: _csv_env(
            "FIELD_NAMES", "temp,humd,pres,co2,voc1,voc2,no2,eth,co"
        )
    )
    int_fields: List[str] = field(
        default_factory=lambda: _csv_env("INT_FIELDS", "co2,voc1")
    )

    database_url: str = field(
        default_factory=lambda: _with_ssl(
            os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL") or ""
        )
    )
    measurement: str = os.getenv("VOC_MEASUREMENT") or os.getenv("INFLUX_MEASUREMENT", "air_quality")

    data_dir: str = os.getenv("DATA_DIR", "./data")
    batch_size: int = int(os.getenv("BATCH_SIZE", "100"))
    flush_interval_s: float = float(os.getenv("FLUSH_INTERVAL_S", "2.0"))
    train_lookback: str = os.getenv("TRAIN_LOOKBACK", "30d")
    data_lookback: str = os.getenv("DATA_LOOKBACK", "365d")

    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))

    @property
    def database_configured(self) -> bool:
        url = self.database_url
        if not url:
            return False
        return not any(token in url for token in _PLACEHOLDER_PASSWORDS)

    # Older call sites used these Influx names.
    @property
    def influx_configured(self) -> bool:
        return self.database_configured

    @property
    def influx_measurement(self) -> str:
        return self.measurement


settings = Settings()
