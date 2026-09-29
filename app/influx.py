"""Compatibility aliases. Cloud storage is Postgres (Supabase)."""

from .store import CloudStore as InfluxWriter
from .store import _clean_tag, build_point
