CREATE TABLE dim_continent (
  continent_code  varchar(2) PRIMARY KEY,
  continent_name  varchar(50) NOT NULL
);

CREATE TABLE dim_country (
  country_code    varchar(2) PRIMARY KEY,
  country_name    varchar(100) NOT NULL,
  continent_code  varchar(2) REFERENCES dim_continent(continent_code)
);

CREATE TABLE dim_airport (
  airport_key   int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  icao          varchar(4) NOT NULL UNIQUE,
  name          varchar(200),
  municipality  varchar(100),
  country_code  varchar(2) REFERENCES dim_country(country_code),
  latitude      double precision,
  longitude     double precision,
  elevation_ft  int,
  airport_type  varchar(30)
);

CREATE TABLE dim_aircraft (
  aircraft_key  int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  icao24        varchar(6) NOT NULL UNIQUE,
  registration  varchar(20),
  model         varchar(100)
);

CREATE TABLE dim_date (
  date_key    int PRIMARY KEY,
  date        date NOT NULL UNIQUE,
  year        int NOT NULL,
  month       int NOT NULL,
  day         int NOT NULL,
  weekday     int NOT NULL,
  is_weekend  boolean NOT NULL
);

CREATE TABLE dim_hour (
  hour_key  int PRIMARY KEY,
  hour      int NOT NULL,
  day_part  varchar(20)
);

CREATE TABLE dim_route (
  route_key         int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  dep_airport_key   int REFERENCES dim_airport(airport_key),
  arr_airport_key   int REFERENCES dim_airport(airport_key),
  dep_country_code  varchar(2),
  arr_country_code  varchar(2),
  flight_scope      varchar(30),
  corridor_name     varchar(100),
  UNIQUE (dep_airport_key, arr_airport_key)
);

CREATE TABLE fact_flight (
  flight_key       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  date_key         int NOT NULL REFERENCES dim_date(date_key),
  dep_hour_key     int REFERENCES dim_hour(hour_key),
  arr_hour_key     int REFERENCES dim_hour(hour_key),
  aircraft_key     int REFERENCES dim_aircraft(aircraft_key),
  route_key        int REFERENCES dim_route(route_key),
  dep_airport_key  int REFERENCES dim_airport(airport_key),
  arr_airport_key  int REFERENCES dim_airport(airport_key),
  callsign         varchar(20),
  first_seen       timestamp,
  last_seen        timestamp,
  duration_h       numeric(8,3)
);

CREATE TABLE fact_flight_position (
  position_key     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  flight_key       bigint REFERENCES fact_flight(flight_key),
  date_key         int NOT NULL REFERENCES dim_date(date_key),
  time             timestamp NOT NULL,
  latitude         double precision,
  longitude        double precision,
  baro_altitude_m  double precision,
  velocity_ms      double precision,
  heading          real,
  vertical_rate    double precision,
  on_ground        boolean
);

CREATE TABLE fact_daily_traffic (
  date_key                int PRIMARY KEY REFERENCES dim_date(date_key),
  flights_count           int,
  unique_aircraft         int,
  domestic_count          int,
  same_continent_count    int,
  intercontinental_count  int,
  avg_duration_h          numeric(8,3)
);

CREATE INDEX ix_flight_date      ON fact_flight(date_key);
CREATE INDEX ix_flight_aircraft  ON fact_flight(aircraft_key);
CREATE INDEX ix_flight_route     ON fact_flight(route_key);
CREATE INDEX ix_pos_date         ON fact_flight_position(date_key);
CREATE INDEX ix_pos_flight       ON fact_flight_position(flight_key);