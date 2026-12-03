import io
import logging
import os
import sys
import time
from datetime import datetime, timezone

import pandas as pd
import psycopg2
from pyopensky.trino import Trino

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(), logging.FileHandler("etl_log.txt", encoding="utf-8")],
)
log = logging.getLogger("etl_pos")

LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 24, 46, 122, 146  # prostokąt Japonii
SAMPLE_S = 300   # jeden odczyt na samolot co 30 minut
WINDOW_S = 20     # okno na początku każdego slotu, z którego bierzemy pierwszy odczyt


def connect():
    return psycopg2.connect(
        host=os.environ["DW_HOST"], dbname="warehouse",
        user=os.environ["DW_USER"], password=os.environ["DW_PASSWORD"],
        sslmode="require",
    )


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
    log.info(f"Trino: pobieram pozycje za {day.date()} od {start_hour:02d}:00 UTC ({hours} h), to może potrwać...")
    t = time.time()
    df = trino.query(sql)
    if df is None or df.empty:
        log.warning("Trino zwróciło 0 wierszy")
        return pd.DataFrame()
    log.info(f"Trino: pobrano {len(df)} wierszy ({time.time() - t:.0f} s)")

    if pd.api.types.is_numeric_dtype(df["time"]):
        ts = pd.to_datetime(df["time"], unit="s", utc=True)
    else:
        ts = pd.to_datetime(df["time"], utc=True)
    df = df.assign(time=ts.dt.tz_convert(None), icao24=df["icao24"].str.lower())
    df["slot"] = df["time"].dt.floor(f"{SAMPLE_S}s")
    df = df.sort_values("time").drop_duplicates(["icao24", "slot"])
    log.info(f"Po próbkowaniu co {SAMPLE_S // 60} min: {len(df)} pozycji, {df['icao24'].nunique()} samolotów")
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
        log.info(f"Baza: wczytuję {len(df)} pozycji do tabeli tymczasowej...")
        cur.execute(SQL_STAGE)
        cur.copy_expert("COPY stg_positions FROM STDIN WITH (FORMAT csv)", buf)
        cur.execute(SQL_CLEAR, {"dk": dk})
        log.info(f"Baza: usunięto {cur.rowcount} starych pozycji tego dnia")
        cur.execute(SQL_POS, {"dk": dk})
        log.info(f"Baza: wstawiono {cur.rowcount} pozycji")
        cur.execute("SELECT count(*), count(flight_key) FROM fact_flight_position WHERE date_key = %s", (dk,))
        total, linked = cur.fetchone()
        log.info(f"Powiązanych z lotem: {linked} z {total}")


def main():
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start_hour = int(sys.argv[sys.argv.index("--from") + 1]) if "--from" in sys.argv else 0
    hours = int(sys.argv[sys.argv.index("--hours") + 1]) if "--hours" in sys.argv else 24
    if not 0 <= start_hour <= 23:
        sys.exit("--from musi być z zakresu 0-23 (godzina UTC)")
    hours = min(hours, 24 - start_hour)  # okno nie wychodzi poza dzień
    log.info(f"Start: pozycje za {day.date()}, od {start_hour:02d}:00 UTC, godzin: {hours}")
    df = fetch_positions(Trino(), day, start_hour, hours)
    if df.empty:
        sys.exit("Brak danych, nic nie ładuję")
    load_positions(connect(), day, df)
    log.info("Koniec")


main()