"""ETL: flights to/from Japan from OpenSky Trino into fact_flight (one transaction per day).

Usage: python src/etl_flights.py START [END] [--force]
"""
import argparse
import io
import sys
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
from pyopensky.trino import Trino

from common import connect, setup_logging

DEP_COL, ARR_COL = "departure", "arrival"
JAPAN = ("RJ", "RO")  # ICAO prefixes of Japanese airports
MAX_DAYS = 30

log = setup_logging("etl_flights")


def fetch_day(trino, day):
    t = time.time()
    log.info(f"Trino: fetching worldwide flights for {day.date()}...")
    df = trino.flightlist(day, day + timedelta(days=1))
    if df is None or df.empty:
        # No flights worldwide means missing data, not a quiet day: fail so the day is not marked as done
        raise RuntimeError("Trino returned no flights")
    log.info(f"Trino: fetched {len(df)} flights ({time.time() - t:.0f} s)")
    dep = df[DEP_COL].fillna("")
    arr = df[ARR_COL].fillna("")
    df = df[dep.str.startswith(JAPAN) | arr.str.startswith(JAPAN)]
    out = pd.DataFrame({
        "icao24": df["icao24"].str.lower(),
        "callsign": df["callsign"].str.strip(),
        "first_seen": pd.to_datetime(df["firstseen"], utc=True).dt.tz_convert(None),
        "last_seen": pd.to_datetime(df["lastseen"], utc=True).dt.tz_convert(None),
        "dep_icao": df[DEP_COL],
        "arr_icao": df[ARR_COL],
    })
    out = out[out["first_seen"].dt.date == day.date()]
    log.info(f"Japan filter: {len(out)} flights left")
    return out


SQL_STAGE = """
CREATE TEMP TABLE stg_flights (
  icao24 text, callsign text, first_seen timestamp, last_seen timestamp,
  dep_icao text, arr_icao text) ON COMMIT DROP"""

SQL_CLEAR = """
UPDATE fact_flight_position SET flight_key = NULL
 WHERE flight_key IN (SELECT flight_key FROM fact_flight WHERE date_key = %(dk)s);
DELETE FROM fact_flight WHERE date_key = %(dk)s;"""

SQL_ROUTES = """
INSERT INTO dim_route (dep_airport_key, arr_airport_key, dep_country_code, arr_country_code, flight_scope)
SELECT DISTINCT da.airport_key, aa.airport_key, da.country_code, aa.country_code,
  CASE WHEN da.country_code = aa.country_code THEN 'domestic'
       WHEN dc.continent_code = ac.continent_code THEN 'same_continent'
       ELSE 'intercontinental' END
FROM stg_flights s
JOIN dim_airport da ON da.icao = s.dep_icao
JOIN dim_airport aa ON aa.icao = s.arr_icao
JOIN dim_country dc ON dc.country_code = da.country_code
JOIN dim_country ac ON ac.country_code = aa.country_code
ON CONFLICT (dep_airport_key, arr_airport_key) DO NOTHING"""

SQL_FACT = """
INSERT INTO fact_flight (date_key, dep_hour_key, arr_hour_key, aircraft_key, route_key,
  dep_airport_key, arr_airport_key, icao24, callsign, first_seen, last_seen, duration_h)
SELECT %(dk)s, extract(hour from s.first_seen)::int, extract(hour from s.last_seen)::int,
  ac.aircraft_key, r.route_key, da.airport_key, aa.airport_key,
  s.icao24, s.callsign, s.first_seen, s.last_seen,
  round(extract(epoch from (s.last_seen - s.first_seen)) / 3600.0, 3)
FROM stg_flights s
LEFT JOIN dim_aircraft ac ON ac.icao24 = s.icao24
LEFT JOIN dim_airport da ON da.icao = s.dep_icao
LEFT JOIN dim_airport aa ON aa.icao = s.arr_icao
LEFT JOIN dim_route r ON r.dep_airport_key = da.airport_key AND r.arr_airport_key = aa.airport_key"""

SQL_DAILY = """
INSERT INTO fact_daily_traffic (date_key, flights_count, unique_aircraft, domestic_count,
  same_continent_count, intercontinental_count, avg_duration_h)
SELECT %(dk)s, count(*), (SELECT count(DISTINCT icao24) FROM stg_flights),
  count(*) FILTER (WHERE r.flight_scope = 'domestic'),
  count(*) FILTER (WHERE r.flight_scope = 'same_continent'),
  count(*) FILTER (WHERE r.flight_scope = 'intercontinental'),
  round(avg(f.duration_h), 3)
FROM fact_flight f LEFT JOIN dim_route r ON r.route_key = f.route_key
WHERE f.date_key = %(dk)s
ON CONFLICT (date_key) DO UPDATE SET
  flights_count = EXCLUDED.flights_count, unique_aircraft = EXCLUDED.unique_aircraft,
  domestic_count = EXCLUDED.domestic_count, same_continent_count = EXCLUDED.same_continent_count,
  intercontinental_count = EXCLUDED.intercontinental_count, avg_duration_h = EXCLUDED.avg_duration_h"""


def load_day(conn, day, flights):
    dk = int(day.strftime("%Y%m%d"))
    buf = io.StringIO(flights.to_csv(index=False, header=False))
    with conn, conn.cursor() as cur:
        log.info(f"DB: loading {len(flights)} flights into the staging table...")
        cur.execute(SQL_STAGE)
        cur.copy_expert("COPY stg_flights FROM STDIN WITH (FORMAT csv)", buf)
        cur.execute(SQL_CLEAR, {"dk": dk})
        log.info(f"DB: removed {cur.rowcount} previous flights of this day")
        cur.execute(SQL_ROUTES)
        log.info(f"DB: new routes in dim_route: {cur.rowcount}")
        cur.execute(SQL_FACT, {"dk": dk})
        log.info(f"DB: inserted {cur.rowcount} flights into fact_flight")
        cur.execute(SQL_DAILY, {"dk": dk})
        log.info("DB: fact_daily_traffic updated")


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def parse_args():
    p = argparse.ArgumentParser(description="Load flights to/from Japan into the warehouse.")
    p.add_argument("start", type=parse_date, help="first day, YYYY-MM-DD (UTC)")
    p.add_argument("end", type=parse_date, nargs="?", help="last day, YYYY-MM-DD (default: start)")
    p.add_argument("--force", action="store_true", help="reload days that are already in the database")
    args = p.parse_args()
    args.end = args.end or args.start
    if args.end < args.start:
        p.error("end is before start")
    if (args.end - args.start).days + 1 > MAX_DAYS:
        p.error(f"maximum {MAX_DAYS} days per run")
    return args


def main():
    args = parse_args()
    total = (args.end - args.start).days + 1
    log.info(f"Start: {args.start.date()} - {args.end.date()} ({total} days), force={args.force}")
    trino, conn = Trino(), connect()
    log.info("Connected to Trino and the database")
    t0 = time.time()
    failed = []
    for i in range(total):
        day = args.start + timedelta(days=i)
        dk = int(day.strftime("%Y%m%d"))
        log.info(f"=== Day {i + 1}/{total}: {day.date()} ===")
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT 1 FROM fact_daily_traffic WHERE date_key = %s", (dk,))
                done = cur.fetchone() is not None
            if done and not args.force:
                log.info("Already in the database, skipping")
            else:
                t = time.time()
                flights = fetch_day(trino, day)
                load_day(conn, day, flights)
                log.info(f"Done: {len(flights)} flights in {time.time() - t:.0f} s")
        except Exception:
            log.exception(f"ERROR on {day.date()}")
            failed.append(str(day.date()))
            try:
                conn.rollback()
            except Exception:
                conn = connect()
        elapsed = time.time() - t0
        left = elapsed / (i + 1) * (total - i - 1)
        log.info(f"Progress: {i + 1}/{total}, elapsed {elapsed / 60:.1f} min, about {left / 60:.1f} min left")
    conn.close()
    log.info(f"Finished. Failed days: {failed if failed else 'none'}")
    if failed:
        sys.exit(1)  # non-zero exit code -> Azure marks the job execution as failed


if __name__ == "__main__":
    main()
