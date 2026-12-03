"""ETL: aircraft positions (state vectors) inside the Japan bounding box into fact_flight_position.

Usage: python src/etl_positions.py DAY [--from H] [--hours N]
Sampling interval: SAMPLE_S environment variable (seconds, default 300).
"""
import argparse
import io
import sys
import time
from datetime import datetime, timezone

import pandas as pd
from pyopensky.trino import Trino

from common import LAT_MAX, LAT_MIN, LON_MAX, LON_MIN, SAMPLE_S, connect, setup_logging

WINDOW_S = 20  # window at the start of each slot from which the first reading is taken

log = setup_logging("etl_positions")


def fetch_positions(trino, day, start_hour, hours):
    t0 = int(day.timestamp()) + start_hour * 3600
    t1 = t0 + hours * 3600
    sql = f"""
        SELECT time, icao24, lat, lon, baroaltitude, velocity, heading, vertrate, onground
        FROM state_vectors_data4
        WHERE hour >= {t0} AND hour < {t1}
          AND time % {SAMPLE_S} < {WINDOW_S}
          AND lat BETWEEN {LAT_MIN} AND {LAT_MAX}
          AND lon BETWEEN {LON_MIN} AND {LON_MAX}
    """
    log.info(f"Trino: fetching positions for {day.date()} from {start_hour:02d}:00 UTC ({hours} h), this may take a while...")
    t = time.time()
    df = trino.query(sql)
    if df is None or df.empty:
        log.warning("Trino returned 0 rows")
        return pd.DataFrame()
    log.info(f"Trino: fetched {len(df)} rows ({time.time() - t:.0f} s)")

    if pd.api.types.is_numeric_dtype(df["time"]):
        ts = pd.to_datetime(df["time"], unit="s", utc=True)
    else:
        ts = pd.to_datetime(df["time"], utc=True)
    df = df.assign(time=ts.dt.tz_convert(None), icao24=df["icao24"].str.lower())
    df["slot"] = df["time"].dt.floor(f"{SAMPLE_S}s")
    df = df.sort_values("time").drop_duplicates(["icao24", "slot"])
    log.info(f"After sampling every {SAMPLE_S // 60} min: {len(df)} positions, {df['icao24'].nunique()} aircraft")
    return df[["icao24", "time", "lat", "lon", "baroaltitude", "velocity", "heading", "vertrate", "onground"]]


SQL_STAGE = """
CREATE TEMP TABLE stg_positions (
  icao24 text, time timestamp, lat double precision, lon double precision,
  baroaltitude double precision, velocity double precision, heading real,
  vertrate double precision, onground boolean) ON COMMIT DROP"""

SQL_CLEAR = "DELETE FROM fact_flight_position WHERE date_key = %(dk)s"

SQL_POS = """
INSERT INTO fact_flight_position (flight_key, date_key, time, latitude, longitude,
  baro_altitude_m, velocity_ms, heading, vertical_rate, on_ground)
SELECT m.flight_key, %(dk)s, s.time, s.lat, s.lon, s.baroaltitude, s.velocity,
       s.heading, s.vertrate, s.onground
FROM stg_positions s
LEFT JOIN LATERAL (
  SELECT f.flight_key
  FROM dim_aircraft a
  JOIN fact_flight f ON f.aircraft_key = a.aircraft_key
  WHERE a.icao24 = s.icao24 AND s.time BETWEEN f.first_seen AND f.last_seen
  ORDER BY f.first_seen DESC LIMIT 1
) m ON true"""


def load_positions(conn, day, df):
    dk = int(day.strftime("%Y%m%d"))
    buf = io.StringIO(df.to_csv(index=False, header=False))
    with conn, conn.cursor() as cur:
        log.info(f"DB: loading {len(df)} positions into the staging table...")
        cur.execute(SQL_STAGE)
        cur.copy_expert("COPY stg_positions FROM STDIN WITH (FORMAT csv)", buf)
        cur.execute(SQL_CLEAR, {"dk": dk})
        log.info(f"DB: removed {cur.rowcount} previous positions of this day")
        cur.execute(SQL_POS, {"dk": dk})
        log.info(f"DB: inserted {cur.rowcount} positions")
        cur.execute("SELECT count(*), count(flight_key) FROM fact_flight_position WHERE date_key = %s", (dk,))
        total, linked = cur.fetchone()
        log.info(f"Linked to a flight: {linked} of {total}")


def parse_args():
    p = argparse.ArgumentParser(description="Load aircraft positions over Japan for one day.")
    p.add_argument("day", type=lambda s: datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc),
                   help="day, YYYY-MM-DD (UTC)")
    p.add_argument("--from", dest="start_hour", type=int, default=0, help="start hour UTC, 0-23 (default 0)")
    p.add_argument("--hours", type=int, default=24, help="number of hours (default 24)")
    args = p.parse_args()
    if not 0 <= args.start_hour <= 23:
        p.error("--from must be between 0 and 23 (UTC hour)")
    if args.hours < 1:
        p.error("--hours must be at least 1")
    args.hours = min(args.hours, 24 - args.start_hour)  # the window does not go past the day
    return args


def main():
    args = parse_args()
    log.info(f"Start: positions for {args.day.date()}, from {args.start_hour:02d}:00 UTC, hours: {args.hours}, "
             f"sampling: {SAMPLE_S} s")
    df = fetch_positions(Trino(), args.day, args.start_hour, args.hours)
    if df.empty:
        sys.exit("No data, nothing loaded")  # exit code 1
    conn = connect()
    try:
        load_positions(conn, args.day, df)
    finally:
        conn.close()
    log.info("Finished")


if __name__ == "__main__":
    main()
