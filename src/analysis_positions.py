"""Position analysis from the warehouse: charts for one day (or part of a day).

Usage: python src/analysis_positions.py DAY [--from H] [--hours N] [--show]
Charts are saved in RESULTS_DIR (default ./results)/positions_<day>/.
"""
import argparse
import sys
from datetime import datetime, timedelta

import matplotlib

SHOW = "--show" in sys.argv
if not SHOW:
    matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.colors import LogNorm
from sqlalchemy import text

from common import LAT_MAX, LAT_MIN, LON_MAX, LON_MIN, SAMPLE_S, get_engine, results_dir

# The ETL keeps one position per aircraft per SAMPLE_S slot, so counting rows per slot of the
# same length gives the number of aircraft.
SLOT = f"{SAMPLE_S}s"

SQL_POS = """
SELECT p.time, p.latitude, p.longitude, p.baro_altitude_m, p.velocity_ms,
       p.on_ground, r.flight_scope
FROM fact_flight_position p
LEFT JOIN fact_flight f ON f.flight_key = p.flight_key
LEFT JOIN dim_route r ON r.route_key = f.route_key
WHERE p.time >= :t0 AND p.time < :t1
"""

SQL_AIRPORTS = """
SELECT icao, latitude, longitude, airport_type
FROM dim_airport
WHERE country_code = 'JP' AND airport_type IN ('large_airport', 'medium_airport')
"""


def save_figure(fig, out, filename):
    fig.savefig(out / filename, dpi=150, bbox_inches="tight")
    if not SHOW:
        plt.close(fig)


def density_map(df, airports, out, title):
    fig, ax = plt.subplots(figsize=(30, 27))
    ax.set_facecolor("#111111")
    h = ax.hist2d(df["longitude"], df["latitude"], bins=[250, 200],
                  range=[[LON_MIN, LON_MAX], [LAT_MIN, LAT_MAX]],
                  cmin=1, norm=LogNorm(), cmap="inferno")
    fig.colorbar(h[3], ax=ax, label="Number of positions (log scale)")
    ax.scatter(airports["longitude"], airports["latitude"], s=8, c="cyan", alpha=0.7)
    for _, a in airports[airports["airport_type"] == "large_airport"].iterrows():
        ax.annotate(a["icao"], (a["longitude"], a["latitude"]), fontsize=7,
                    color="white", xytext=(3, 3), textcoords="offset points")
    ax.set_xlim(LON_MIN, LON_MAX); ax.set_ylim(LAT_MIN, LAT_MAX)
    ax.set_aspect(1 / np.cos(np.radians(35)))
    ax.set_xlabel("Longitude"); ax.set_ylabel("Latitude")
    ax.set_title(f"Traffic density over Japan ({title})")
    save_figure(fig, out, "positions_1_density_map.png")


def aircraft_count_over_time(df, out, title):
    g = (df.assign(slot=df["time"].dt.floor(SLOT))
           .groupby(["slot", "on_ground"]).size().unstack(fill_value=0)
           .reindex(columns=[False, True], fill_value=0))
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(g.index, g.sum(axis=1), marker="o", label="total")
    ax.plot(g.index, g[False], marker="o", label="in the air")
    ax.plot(g.index, g[True], marker="o", label="on the ground")
    ax.set_title(f"Number of aircraft over Japan over time ({title}, UTC)")
    ax.set_xlabel("Time (UTC)"); ax.set_ylabel("Number of aircraft")
    ax.legend(); ax.grid(alpha=0.3)
    fig.autofmt_xdate()
    save_figure(fig, out, "positions_2_count_over_time.png")


def altitude_distribution(df, out, title):
    air = df[(~df["on_ground"]) & df["baro_altitude_m"].between(0, 15000)]
    print(f"\nAltitude (in the air): median {air['baro_altitude_m'].median():.0f} m, "
          f"90th percentile {air['baro_altitude_m'].quantile(0.9):.0f} m")
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.hist(air["baro_altitude_m"], bins=np.arange(0, 15500, 500), color="steelblue")
    ax.set_title(f"Altitude distribution ({title})")
    ax.set_xlabel("Barometric altitude [m]"); ax.set_ylabel("Number of positions")
    ax.grid(alpha=0.3)
    save_figure(fig, out, "positions_3_altitude.png")


def by_flight_type(df, out, title):
    names = {"domestic": "Domestic", "same_continent": "Same continent",
             "intercontinental": "Intercontinental"}
    counts = df["flight_scope"].dropna().map(names).value_counts()
    print("\nPositions by flight type:\n", counts)
    fig, ax = plt.subplots(figsize=(10, 5))
    ax.bar(counts.index, counts.values, color="darkorange")
    ax.set_title(f"Positions by flight type ({title})")
    ax.set_ylabel("Number of positions")
    ax.grid(axis="y", alpha=0.3)
    save_figure(fig, out, "positions_4_flight_type.png")


def parse_args():
    p = argparse.ArgumentParser(description="Position charts for one day from the warehouse.")
    p.add_argument("day", type=lambda s: datetime.strptime(s, "%Y-%m-%d"), help="day, YYYY-MM-DD (UTC)")
    p.add_argument("--from", dest="start_hour", type=int, default=0, help="start hour UTC, 0-23 (default 0)")
    p.add_argument("--hours", type=int, default=24, help="number of hours (default 24)")
    p.add_argument("--show", action="store_true", help="show charts in a window (local use only)")
    args = p.parse_args()
    if not 0 <= args.start_hour <= 23:
        p.error("--from must be between 0 and 23 (UTC hour)")
    args.hours = max(1, min(args.hours, 24 - args.start_hour))
    return args


def main():
    args = parse_args()
    day, start_hour, hours = args.day, args.start_hour, args.hours
    t0 = day + timedelta(hours=start_hour)
    t1 = t0 + timedelta(hours=hours)
    title = f"{day:%Y-%m-%d}, {start_hour:02d}:00-{start_hour + hours:02d}:00 UTC"
    out = results_dir(f"positions_{day:%Y-%m-%d}")

    engine = get_engine()
    df = pd.read_sql(text(SQL_POS), engine, params={"t0": t0, "t1": t1})
    if df.empty:
        sys.exit("No positions in this window. Run etl_positions.py first.")
    df["time"] = pd.to_datetime(df["time"])
    df["on_ground"] = df["on_ground"].fillna(False).astype(bool)
    airports = pd.read_sql(text(SQL_AIRPORTS), engine)

    covered = df["time"].dt.floor("h").nunique()
    print(f"Positions: {len(df)}, from {df['time'].min()} to {df['time'].max()}")
    print(f"Hours with data: {covered} out of {hours} in the requested window")

    density_map(df, airports, out, title)
    aircraft_count_over_time(df, out, title)
    altitude_distribution(df, out, title)
    by_flight_type(df, out, title)
    print(f"\nCharts saved in: {out}")
    if SHOW:
        plt.show()


if __name__ == "__main__":
    main()
