"""Download hourly snapshots of aircraft positions (state vectors) from OpenSky Trino into local Parquet.

One snapshot per full hour: every aircraft seen in the first WINDOW_S seconds of the hour, one row each
(so about 24 positions per aircraft per day while it is visible). One Trino query per hour, run one after
another, each restricted to a single `hour` partition.

Layout: DATA_DIR/raw/positions/region=NAME/year=YYYY/month=MM/day=DD/positions.parquet
Finished hours are kept in a _parts folder, so an interrupted day continues where it stopped; the day file
is written once all 24 hours are there.

Usage:
  python src/download_positions.py 2026-12-07 --hours 12          # one hour only: measure query time first
  python src/download_positions.py 2026-12-07                     # whole day, worldwide
  python src/download_positions.py --dates 2024-04-13,2024-04-06 --region mideast --bbox 12,42,25,63
"""
import argparse
import os
import shutil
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
WINDOW_S = 20        # seconds after the full hour in which each aircraft is looked for
RETRIES = 3
RETRY_WAIT_S = 60

# Same rules as the flight files: fixed types, snappy compression (ADF Copy cannot read zstd)
SCHEMA = pa.schema([
    pa.field("icao24", pa.string(), nullable=False),
    pa.field("callsign", pa.string()),
    pa.field("time", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("lat", pa.float64()),
    pa.field("lon", pa.float64()),
    pa.field("baroaltitude", pa.float64()),
    pa.field("velocity", pa.float64()),
    pa.field("heading", pa.float64()),
    pa.field("vertrate", pa.float64()),
    pa.field("onground", pa.bool_()),
    pa.field("day", pa.date32(), nullable=False),
])

log = setup_logging("download_positions")


def day_dir(region, day):
    return (DATA_DIR / "raw" / "positions" / f"region={region}" / f"year={day:%Y}"
            / f"month={day:%m}" / f"day={day:%d}")


def build_sql(hour_ts, bbox):
    where_bbox = ""
    if bbox:
        lat_min, lat_max, lon_min, lon_max = bbox
        where_bbox = f"AND lat BETWEEN {lat_min} AND {lat_max} AND lon BETWEEN {lon_min} AND {lon_max}"
    return f"""
        SELECT time, icao24, callsign, lat, lon, baroaltitude, velocity, heading, vertrate, onground
        FROM state_vectors_data4
        WHERE hour = {hour_ts}
          AND time >= {hour_ts} AND time < {hour_ts + WINDOW_S}
          AND lat IS NOT NULL AND lon IS NOT NULL
          {where_bbox}
    """


def fetch_hour(trino, hour_ts, bbox):
    sql = build_sql(hour_ts, bbox)
    for attempt in range(1, RETRIES + 1):
        try:
            return trino.query(sql, cached=False)
        except Exception as e:
            if attempt == RETRIES:
                raise
            wait = RETRY_WAIT_S * 2 ** (attempt - 1)
            log.warning(f"Trino error: {e}; retrying in {wait} s")
            time.sleep(wait)


def snapshot(df, day):
    """One row per aircraft: its first reading inside the window."""
    if df is None or df.empty:
        return pd.DataFrame(columns=SCHEMA.names)
    ts = (pd.to_datetime(df["time"], unit="s", utc=True) if pd.api.types.is_numeric_dtype(df["time"])
          else pd.to_datetime(df["time"], utc=True))
    callsign = df["callsign"].astype("string").str.strip()
    out = pd.DataFrame({
        "icao24": df["icao24"].astype("string").str.strip().str.lower(),
        "callsign": callsign.mask(callsign == ""),
        "time": ts,
        **{c: pd.to_numeric(df[c], errors="coerce").astype("float64")
           for c in ["lat", "lon", "baroaltitude", "velocity", "heading", "vertrate"]},
        "onground": df["onground"].astype("boolean"),
    })
    out = out.dropna(subset=["icao24"]).sort_values("time").drop_duplicates("icao24")
    out["day"] = day.date()
    return out.reset_index(drop=True)


def write_parquet(table_or_df, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    table = (table_or_df if isinstance(table_or_df, pa.Table)
             else pa.Table.from_pandas(table_or_df, schema=SCHEMA, preserve_index=False))
    pq.write_table(table, tmp, compression="snappy")
    os.replace(tmp, path)


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def parse_hours(s):
    """'12' or '0-5' or '0,6,12,18'."""
    hours = set()
    for part in s.split(","):
        a, _, b = part.partition("-")
        hours.update(range(int(a), int(b or a) + 1))
    if not hours or min(hours) < 0 or max(hours) > 23:
        raise argparse.ArgumentTypeError("hours must be between 0 and 23")
    return sorted(hours)


def parse_args():
    p = argparse.ArgumentParser(description="Download hourly position snapshots to local Parquet files.")
    p.add_argument("start", type=parse_date, nargs="?", help="first day, YYYY-MM-DD (UTC)")
    p.add_argument("end", type=parse_date, nargs="?", help="last day, YYYY-MM-DD (default: start)")
    p.add_argument("--dates", help="comma-separated list of days instead of a range")
    p.add_argument("--hours", type=parse_hours, default=list(range(24)),
                   help="UTC hours to download, e.g. 12, 0-5 or 0,12 (default: all 24)")
    p.add_argument("--region", default="world", help="name used in the folder path (default: world)")
    p.add_argument("--bbox", help="lat_min,lat_max,lon_min,lon_max (default: whole world)")
    p.add_argument("--force", action="store_true", help="download hours again even if they exist")
    args = p.parse_args()

    if args.dates and args.start:
        p.error("use either a range or --dates, not both")
    if args.dates:
        args.days = sorted({parse_date(s.strip()) for s in args.dates.split(",") if s.strip()})
    elif args.start:
        end = args.end or args.start
        if end < args.start:
            p.error("end is before start")
        args.days = [args.start + timedelta(days=i) for i in range((end - args.start).days + 1)]
    else:
        p.error("give a day, a range or --dates")
    if any(d.date() >= datetime.now(timezone.utc).date() for d in args.days):
        p.error("days must be before today (UTC)")

    args.bbox = [float(x) for x in args.bbox.split(",")] if args.bbox else None
    if args.bbox and len(args.bbox) != 4:
        p.error("--bbox needs 4 numbers: lat_min,lat_max,lon_min,lon_max")
    if args.bbox and args.region == "world":
        p.error("give --region a name when using --bbox")
    return args


def main():
    args = parse_args()
    jobs = []  # (day, hour) still to download
    for day in args.days:
        ddir = day_dir(args.region, day)
        if (ddir / "positions.parquet").exists() and not args.force:
            continue
        for h in args.hours:
            if args.force or not (ddir / "_parts" / f"hour={h:02d}.parquet").exists():
                jobs.append((day, h))
    log.info(f"{len(args.days)} days, hours {args.hours[0]}-{args.hours[-1]} ({len(args.hours)} per day), "
             f"region {args.region}: {len(jobs)} hourly queries to run; output: {DATA_DIR.resolve()}")

    trino = Trino() if jobs else None
    t0 = time.time()
    failed = []
    for i, (day, h) in enumerate(jobs):
        hour_ts = int(day.timestamp()) + h * 3600
        try:
            t = time.time()
            df = snapshot(fetch_hour(trino, hour_ts, args.bbox), day)
            write_parquet(df, day_dir(args.region, day) / "_parts" / f"hour={h:02d}.parquet")
            log.info(f"{day.date()} {h:02d}:00 UTC: {len(df)} aircraft ({time.time() - t:.0f} s)")
        except Exception:
            log.exception(f"ERROR on {day.date()} {h:02d}:00")
            failed.append(f"{day.date()} {h:02d}h")
        elapsed = time.time() - t0
        left = elapsed / (i + 1) * (len(jobs) - i - 1)
        log.info(f"Progress: {i + 1}/{len(jobs)} queries, elapsed {elapsed / 60:.1f} min, "
                 f"about {left / 60:.1f} min left")

    # Combine days that have all 24 hours into one file
    for day in args.days:
        ddir = day_dir(args.region, day)
        parts = sorted((ddir / "_parts").glob("hour=*.parquet")) if (ddir / "_parts").exists() else []
        if len(parts) == 24:
            table = pa.concat_tables([pq.read_table(p, schema=SCHEMA) for p in parts])
            write_parquet(table, ddir / "positions.parquet")
            shutil.rmtree(ddir / "_parts")
            log.info(f"{day.date()}: day file written, {table.num_rows} positions")
        elif parts:
            log.info(f"{day.date()}: {len(parts)}/24 hours downloaded, day file not written yet")

    log.info(f"Finished. Failed: {failed if failed else 'none'}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
