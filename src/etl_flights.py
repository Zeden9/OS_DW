import io
import os
import sys
from datetime import datetime, timedelta, timezone
import time
import logging


import pandas as pd
import psycopg2
from pyopensky.trino import Trino

# Sprawdź w flights.columns, czy nazwy się zgadzają
DEP_COL, ARR_COL = "departure", "arrival"
JAPAN = ("RJ", "RO")  # prefiksy ICAO lotnisk Japonii


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(), logging.FileHandler("etl_log.txt", encoding="utf-8")],
)
log = logging.getLogger("etl")


def connect():
    return psycopg2.connect(
        host=os.environ["DW_HOST"], dbname="warehouse",
        user=os.environ["DW_USER"], password=os.environ["DW_PASSWORD"],
        sslmode="require",
    )


def fetch_day(trino, day):
    t = time.time()
    log.info(f"Trino: pobieram loty z całego świata za {day.date()}...")
    df = trino.flightlist(day, day + timedelta(days=1))
    log.info(f"Trino: pobrano {len(df)} lotów ({time.time() - t:.0f} s)")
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
    log.info(f"Filtr Japonii: zostało {len(out)} lotów")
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
        log.info(f"Baza: wczytuję {len(flights)} lotów do tabeli tymczasowej...")
        cur.execute(SQL_STAGE)
        cur.copy_expert("COPY stg_flights FROM STDIN WITH (FORMAT csv)", buf)
        log.info("Baza: usuwam poprzednie loty tego dnia...")
        cur.execute(SQL_CLEAR, {"dk": dk})
        log.info(f"Baza: usunięto {cur.rowcount} wierszy")
        cur.execute(SQL_ROUTES)
        log.info(f"Baza: nowe trasy w dim_route: {cur.rowcount}")
        cur.execute(SQL_FACT, {"dk": dk})
        log.info(f"Baza: wstawiono {cur.rowcount} lotów do fact_flight")
        cur.execute(SQL_DAILY, {"dk": dk})
        log.info("Baza: zaktualizowano fact_daily_traffic")


def main():
    start = datetime.strptime(sys.argv[1], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(sys.argv[2], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    force = "--force" in sys.argv
    total = (end - start).days + 1
    if total > 30:
        sys.exit("Maksymalnie 30 dni")
    log.info(f"Start: {start.date()} - {end.date()} ({total} dni), force={force}")
    trino, conn = Trino(), connect()
    log.info("Połączono z Trino i z bazą")
    t0 = time.time()
    failed = []
    for i in range(total):
        day = start + timedelta(days=i)
        dk = int(day.strftime("%Y%m%d"))
        log.info(f"=== Dzień {i + 1}/{total}: {day.date()} ===")
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT 1 FROM fact_daily_traffic WHERE date_key = %s", (dk,))
                done = cur.fetchone() is not None
            if done and not force:
                log.info("Już w bazie, pomijam")
            else:
                t = time.time()
                flights = fetch_day(trino, day)
                load_day(conn, day, flights)
                log.info(f"Gotowe: {len(flights)} lotów w {time.time() - t:.0f} s")
        except Exception as e:
            log.exception(f"BŁĄD dnia {day.date()}")
            failed.append(str(day.date()))
            try:
                conn.rollback()
            except Exception:
                conn = connect()
        elapsed = time.time() - t0
        left = elapsed / (i + 1) * (total - i - 1)
        log.info(f"Postęp: {i + 1}/{total}, upłynęło {elapsed / 60:.1f} min, zostało ok. {left / 60:.1f} min")
    log.info(f"Koniec. Dni z błędem: {failed if failed else 'brak'}")


main()