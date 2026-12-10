"""Download worldwide flights from OpenSky Trino into local Parquet files (one file per UTC day).

Layout: DATA_DIR/raw/flights/year=YYYY/month=MM/day=DD/flights.parquet
A day whose file already exists is skipped (unless --force), so an interrupted run can be resumed.

Usage:
  python src/download_flights.py                        # missing days of the last 7 days up to yesterday
  python src/download_flights.py --catchup 30           # same, but looks 30 days back
  python src/download_flights.py 2026-12-01 [2026-12-05] [--force]
  python src/download_flights.py --dates 2022-02-17,2022-02-24
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from pyopensky.trino import Trino

from common import setup_logging

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
RETRIES = 3          # Trino attempts per day
RETRY_WAIT_S = 60    # wait before the 2nd attempt, doubled before each next one
MAX_DAYS = 400       # guard against a mistyped range

# Explicit schema: every file has the same column types, even on days when a column is all NULL.
# Column names match the warehouse staging table (stg_flights) used by the load step.
SCHEMA = pa.schema([
    pa.field("icao24", pa.string(), nullable=False),
    pa.field("callsign", pa.string()),
    pa.field("first_seen", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("last_seen", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("dep_icao", pa.string()),
    pa.field("arr_icao", pa.string()),
    pa.field("day", pa.date32(), nullable=False),  # UTC day of first_seen
])

log = setup_logging("download_flights")


def day_path(day):
    return (DATA_DIR / "raw" / "flights" / f"year={day:%Y}" / f"month={day:%m}"
            / f"day={day:%d}" / "flights.parquet")


def clean_text(s):
    """Strip spaces; empty strings become NULL."""
    s = s.astype("string").str.strip()
    return s.mask(s == "")


def normalize(df, day):
    """Light cleaning only (no warehouse keys): the transformation happens in the load step."""
    out = pd.DataFrame({
        "icao24": clean_text(df["icao24"]).str.lower(),
        "callsign": clean_text(df["callsign"]),
        "first_seen": pd.to_datetime(df["firstseen"], utc=True),
        "last_seen": pd.to_datetime(df["lastseen"], utc=True),
        "dep_icao": clean_text(df["departure"]).str.upper(),
        "arr_icao": clean_text(df["arrival"]).str.upper(),
    })
    out = out.dropna(subset=["icao24", "first_seen", "last_seen"])
    # A flight belongs to the UTC day it was LAST seen: that is how OpenSky partitions the flights
    # table and how flightlist() selects a day, so every flight is in exactly one daily file
    # (filtering on first_seen would drop flights that cross midnight UTC).
    out = out[out["last_seen"].dt.date == day.date()].copy()
    out["day"] = day.date()
    return out.sort_values("first_seen").reset_index(drop=True)


def write_parquet(df, path):
    """Write to a temporary file, then rename: a half-written file never looks like a finished day."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    table = pa.Table.from_pandas(df, schema=SCHEMA, preserve_index=False)
    pq.write_table(table, tmp, compression="snappy")  # ADF Copy reads none, gzip, snappy (not zstd)
    os.replace(tmp, path)


def fetch_day(trino, day):
    for attempt in range(1, RETRIES + 1):
        try:
            t = time.time()
            log.info(f"Trino: fetching worldwide flights for {day.date()} (attempt {attempt}/{RETRIES})...")
            # cached=False: we keep our own Parquet copy, no need for a second one in pyopensky's cache
            df = trino.flightlist(day, day + timedelta(days=1), cached=False)
            if df is None or df.empty:
                # No flights worldwide means missing data, not a quiet day
                raise RuntimeError("Trino returned no flights")
            log.info(f"Trino: fetched {len(df)} flights ({time.time() - t:.0f} s)")
            return df
        except Exception as e:
            if attempt == RETRIES:
                raise
            wait = RETRY_WAIT_S * 2 ** (attempt - 1)
            log.warning(f"Trino error: {e}; retrying in {wait} s")
            time.sleep(wait)


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def parse_args():
    p = argparse.ArgumentParser(description="Download worldwide OpenSky flights to local Parquet files.")
    p.add_argument("start", type=parse_date, nargs="?", help="first day, YYYY-MM-DD (UTC)")
    p.add_argument("end", type=parse_date, nargs="?", help="last day, YYYY-MM-DD (default: start)")
    p.add_argument("--dates", help="comma-separated list of days instead of a range")
    p.add_argument("--catchup", type=int, default=7,
                   help="without dates: check this many days back up to yesterday (default 7)")
    p.add_argument("--force", action="store_true", help="download again even if the file exists")
    args = p.parse_args()

    if args.dates and args.start:
        p.error("use either a range or --dates, not both")
    if args.dates:
        days = sorted({parse_date(s.strip()) for s in args.dates.split(",") if s.strip()})
    elif args.start:
        end = args.end or args.start
        if end < args.start:
            p.error("end is before start")
        days = [args.start + timedelta(days=i) for i in range((end - args.start).days + 1)]
    else:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        days = [today - timedelta(days=i) for i in range(args.catchup, 0, -1)]

    today = datetime.now(timezone.utc).date()
    if any(d.date() >= today for d in days):
        p.error("days must be before today (UTC): today's data is not complete yet")
    if len(days) > MAX_DAYS:
        p.error(f"maximum {MAX_DAYS} days per run")
    args.days = days
    return args


def main():
    args = parse_args()
    todo = [d for d in args.days if args.force or not day_path(d).exists()]
    log.info(f"{len(args.days)} days requested, {len(args.days) - len(todo)} already downloaded, "
             f"{len(todo)} to download; output: {DATA_DIR.resolve()}")
    if not todo:
        return

    trino = Trino()
    t0 = time.time()
    failed = []
    for i, day in enumerate(todo):
        log.info(f"=== Day {i + 1}/{len(todo)}: {day.date()} ===")
        try:
            df = normalize(fetch_day(trino, day), day)
            path = day_path(day)
            write_parquet(df, path)
            log.info(f"Saved {len(df)} flights, {path.stat().st_size / 1e6:.1f} MB -> {path}")
        except Exception:
            log.exception(f"ERROR on {day.date()}")
            failed.append(str(day.date()))
        elapsed = time.time() - t0
        left = elapsed / (i + 1) * (len(todo) - i - 1)
        log.info(f"Progress: {i + 1}/{len(todo)}, elapsed {elapsed / 60:.1f} min, about {left / 60:.1f} min left")

    log.info(f"Finished. Failed days: {failed if failed else 'none'}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
