-- Load step for Azure Data Factory: Parquet (raw) -> stg_flights_raw (ADF Copy) -> star schema (load_flights_day).
-- Run once in the warehouse database (pgAdmin). Safe to run again.

-- 1. Staging table: columns of the Parquet files from src/download_flights.py.
--    ADF Copy passes Parquet timestamps as integers (microseconds since 1970-01-01 UTC),
--    so they are staged as bigint and converted in load_flights_day.
--    Staging only holds rows in transit, so it is recreated freely.
DROP TABLE IF EXISTS stg_flights_raw;
CREATE TABLE stg_flights_raw (
  icao24      text NOT NULL,
  callsign    text,
  first_seen  bigint NOT NULL,       -- microseconds since epoch, UTC
  last_seen   bigint NOT NULL,
  dep_icao    text,
  arr_icao    text,
  -- UTC day of last_seen (OpenSky partition), computed here instead of copied from the file
  day         date GENERATED ALWAYS AS ((to_timestamp(last_seen / 1000000.0) AT TIME ZONE 'UTC')::date) STORED
);
CREATE INDEX ix_stg_flights_raw_day ON stg_flights_raw(day);

-- 2. Control table: one row per loaded day (what was loaded and when)
CREATE TABLE IF NOT EXISTS etl_load_log (
  day           date PRIMARY KEY,
  rows_staged   int NOT NULL,
  rows_loaded   int NOT NULL,
  routes_added  int NOT NULL,
  loaded_at     timestamptz NOT NULL DEFAULT now()
);

-- 3. Transform one staged day into the star schema; replaces that day if it was loaded before.
--    date_key = UTC day of last_seen, so every flight belongs to exactly one day.
CREATE OR REPLACE FUNCTION load_flights_day(p_day date)
RETURNS int
LANGUAGE plpgsql
AS $$
DECLARE
  v_dk      int := to_char(p_day, 'YYYYMMDD')::int;
  v_staged  int;
  v_routes  int;
  v_loaded  int;
BEGIN
  -- Staged rows of this day, timestamps converted to naive UTC like the rest of the warehouse
  CREATE TEMP TABLE t_day ON COMMIT DROP AS
  SELECT lower(icao24) AS icao24, callsign,
         to_timestamp(first_seen / 1000000.0) AT TIME ZONE 'UTC' AS first_seen,
         to_timestamp(last_seen  / 1000000.0) AT TIME ZONE 'UTC' AS last_seen,
         dep_icao, arr_icao
  FROM stg_flights_raw
  WHERE day = p_day;

  GET DIAGNOSTICS v_staged = ROW_COUNT;
  IF v_staged = 0 THEN
    -- No flights worldwide means missing data, not a quiet day
    RAISE EXCEPTION 'No staged flights for %', p_day;
  END IF;

  -- Remove the previous load of this day (positions keep their rows, only lose the link)
  UPDATE fact_flight_position SET flight_key = NULL
   WHERE flight_key IN (SELECT flight_key FROM fact_flight WHERE date_key = v_dk);
  DELETE FROM fact_flight WHERE date_key = v_dk;

  -- New routes (both airports known)
  INSERT INTO dim_route (dep_airport_key, arr_airport_key, dep_country_code, arr_country_code, flight_scope)
  SELECT DISTINCT da.airport_key, aa.airport_key, da.country_code, aa.country_code,
    CASE WHEN da.country_code = aa.country_code THEN 'domestic'
         WHEN dc.continent_code = ac.continent_code THEN 'same_continent'
         ELSE 'intercontinental' END
  FROM t_day s
  JOIN dim_airport da ON da.icao = s.dep_icao
  JOIN dim_airport aa ON aa.icao = s.arr_icao
  JOIN dim_country dc ON dc.country_code = da.country_code
  JOIN dim_country ac ON ac.country_code = aa.country_code
  ON CONFLICT (dep_airport_key, arr_airport_key) DO NOTHING;
  GET DIAGNOSTICS v_routes = ROW_COUNT;

  INSERT INTO fact_flight (date_key, dep_hour_key, arr_hour_key, aircraft_key, route_key,
    dep_airport_key, arr_airport_key, icao24, callsign, first_seen, last_seen, duration_h)
  SELECT v_dk, extract(hour FROM s.first_seen)::int, extract(hour FROM s.last_seen)::int,
    ac.aircraft_key, r.route_key, da.airport_key, aa.airport_key,
    s.icao24, s.callsign, s.first_seen, s.last_seen,
    round(extract(epoch FROM (s.last_seen - s.first_seen)) / 3600.0, 3)
  FROM t_day s
  LEFT JOIN dim_aircraft ac ON ac.icao24 = s.icao24
  LEFT JOIN dim_airport da ON da.icao = s.dep_icao
  LEFT JOIN dim_airport aa ON aa.icao = s.arr_icao
  LEFT JOIN dim_route r ON r.dep_airport_key = da.airport_key AND r.arr_airport_key = aa.airport_key;
  GET DIAGNOSTICS v_loaded = ROW_COUNT;

  INSERT INTO fact_daily_traffic (date_key, flights_count, unique_aircraft, domestic_count,
    same_continent_count, intercontinental_count, avg_duration_h)
  SELECT v_dk, count(*), (SELECT count(DISTINCT icao24) FROM t_day),
    count(*) FILTER (WHERE r.flight_scope = 'domestic'),
    count(*) FILTER (WHERE r.flight_scope = 'same_continent'),
    count(*) FILTER (WHERE r.flight_scope = 'intercontinental'),
    round(avg(f.duration_h), 3)
  FROM fact_flight f LEFT JOIN dim_route r ON r.route_key = f.route_key
  WHERE f.date_key = v_dk
  ON CONFLICT (date_key) DO UPDATE SET
    flights_count = EXCLUDED.flights_count, unique_aircraft = EXCLUDED.unique_aircraft,
    domestic_count = EXCLUDED.domestic_count, same_continent_count = EXCLUDED.same_continent_count,
    intercontinental_count = EXCLUDED.intercontinental_count, avg_duration_h = EXCLUDED.avg_duration_h;

  -- Staging is only a passage: clear the day, record the load
  DELETE FROM stg_flights_raw WHERE day = p_day;

  INSERT INTO etl_load_log (day, rows_staged, rows_loaded, routes_added)
  VALUES (p_day, v_staged, v_loaded, v_routes)
  ON CONFLICT (day) DO UPDATE SET
    rows_staged = EXCLUDED.rows_staged, rows_loaded = EXCLUDED.rows_loaded,
    routes_added = EXCLUDED.routes_added, loaded_at = now();

  RETURN v_loaded;
END;
$$;
