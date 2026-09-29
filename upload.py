"""
Load the VOC sensor dataset (v3_dataset.numbers or an exported .csv)
into the voc_readings table used by the dashboard.

Usage:
    python upload.py v3_dataset.numbers
    python upload.py v3_dataset.csv
    python upload.py v3_dataset.numbers --dry-run
"""
import argparse
import csv
import os
import sys
from datetime import datetime

from dotenv import load_dotenv
from psycopg2.extras import execute_values

from app.db import connect_database
from app.readings import CREATE_SQL, INSERT_SQL, TABLE

# source column -> (db column, python converter)
COLUMNS = [
    ("time", "recorded_at", lambda v: datetime.fromisoformat(str(v).replace("Z", "+00:00"))),
    ("timestamp", "device_ms", lambda v: int(float(v))),
    ("item", "item", str),
    ("session", "session", str),
    ("version", "version", str),
    ("co", "co", float),
    ("co2", "co2", int),
    ("eth", "eth", float),
    ("humd", "humd", float),
    ("no2", "no2", float),
    ("pres", "pres", float),
    ("temp", "temp", float),
    ("voc1", "voc1", int),
    ("voc2", "voc2", float),
]


def read_rows(path):
    """Return (header, data_rows). Skips InfluxDB '#group/#datatype/#default' lines."""
    ext = os.path.splitext(path)[1].lower()

    if ext == ".numbers":
        from numbers_parser import Document  # pip install numbers-parser
        table = Document(path).sheets[0].tables[0]
        raw = table.rows(values_only=True)
    else:
        with open(path, newline="", encoding="utf-8-sig") as f:
            raw = list(csv.reader(f))

    header, data = None, []
    for r in raw:
        first = "" if r[0] is None else str(r[0])
        if first.startswith("#"):
            continue
        cells = [None if c in ("", None) else c for c in r]
        if header is None:
            header = [str(c).strip() if c is not None else "" for c in cells]
            continue
        if all(c is None for c in cells):
            continue
        # repeated header block (Influx exports can contain several)
        if [str(c) for c in cells if c is not None] == [h for h in header if h]:
            continue
        data.append(dict(zip(header, cells)))
    return header, data


def convert(rows):
    out, bad = [], 0
    for i, row in enumerate(rows, start=1):
        try:
            out.append(tuple(
                None if row.get(src) is None else conv(row[src])
                for src, _, conv in COLUMNS
            ))
        except (ValueError, TypeError) as e:
            bad += 1
            print(f"  skipping row {i}: {e}", file=sys.stderr)
    return out, bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", default="v3_dataset.numbers")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    header, rows = read_rows(args.file)
    missing = [c for c, _, _ in COLUMNS if c not in header]
    if missing:
        sys.exit(f"Missing columns in file: {missing}")

    records, bad = convert(rows)
    print(f"Parsed {len(records)} rows ({bad} skipped) from {args.file}")

    if args.dry_run:
        print("Dry run - first row:", records[0])
        return

    load_dotenv()
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        sys.exit("DATABASE_URL is not set (check your .env file)")

    connection = connect_database(database_url)
    try:
        with connection:
            with connection.cursor() as cur:
                cur.execute(CREATE_SQL)
                execute_values(cur, INSERT_SQL, records, page_size=500)
                print(f"Inserted {cur.rowcount} new rows into {TABLE} (duplicates ignored)")
    finally:
        connection.close()


if __name__ == "__main__":
    main()