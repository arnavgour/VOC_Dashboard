"""Configuration loaded from environment / .env."""

import os
from dataclasses import dataclass, field
from typing import List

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

    influx_url: str = os.getenv("INFLUX_URL", "").rstrip("/")
    influx_org: str = os.getenv("INFLUX_ORG", "")
    influx_bucket: str = os.getenv("INFLUX_BUCKET", "")
    influx_token: str = os.getenv("INFLUX_TOKEN", "")
    influx_measurement: str = os.getenv("INFLUX_MEASUREMENT", "air_quality")
    influx_precision: str = os.getenv("INFLUX_PRECISION", "ns")

    data_dir: str = os.getenv("DATA_DIR", "./data")
    batch_size: int = int(os.getenv("BATCH_SIZE", "100"))
    flush_interval_s: float = float(os.getenv("FLUSH_INTERVAL_S", "2.0"))
    train_lookback: str = os.getenv("TRAIN_LOOKBACK", "30d")
    data_lookback: str = os.getenv("DATA_LOOKBACK", "365d")

    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))

    @property
    def influx_configured(self) -> bool:
        return bool(
            self.influx_url
            and self.influx_token
            and self.influx_org
            and self.influx_bucket
            and self.influx_token != "YOUR_API_TOKEN"
        )

    @property
    def write_url(self) -> str:
        return (
            f"{self.influx_url}/api/v2/write"
            f"?org={self.influx_org}&bucket={self.influx_bucket}"
            f"&precision={self.influx_precision}"
        )

    @property
    def delete_url(self) -> str:
        from urllib.parse import urlencode

        query = urlencode({"org": self.influx_org, "bucket": self.influx_bucket})
        return f"{self.influx_url}/api/v2/delete?{query}"


settings = Settings()
