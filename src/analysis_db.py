"""Flight analysis from the warehouse: charts for a date range.

Usage: python src/analysis_db.py START [END] [--profile] [--show]
Charts are saved in RESULTS_DIR (default ./results)/flights_<start>_<end>/.
"""
import argparse
import sys
from datetime import datetime

import matplotlib

SHOW = "--show" in sys.argv
if not SHOW:
    matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import FuncFormatter
from sqlalchemy import text

from common import get_engine, results_dir

THOUSANDS = FuncFormatter(lambda x, _: f"{x:,.0f}")

SQL_FLIGHTS = """
SELECT f.icao24, f.callsign,
       f.first_seen AS firstseen, f.last_seen AS lastseen,
       da.icao AS departure, aa.icao AS arrival,
       da.name AS dep_name, dc.country_code AS dep_country, dc.continent_code AS dep_continent,
       aa.name AS arr_name, ac.country_code AS arr_country, ac.continent_code AS arr_continent
FROM fact_flight f
JOIN dim_airport da ON da.airport_key = f.dep_airport_key
JOIN dim_airport aa ON aa.airport_key = f.arr_airport_key
JOIN dim_country dc ON dc.country_code = da.country_code
JOIN dim_country ac ON ac.country_code = aa.country_code
WHERE f.date_key BETWEEN :d0 AND :d1
"""


def load_flights(engine, start, end):
    d0, d1 = int(start.strftime("%Y%m%d")), int(end.strftime("%Y%m%d"))
    df = pd.read_sql(text(SQL_FLIGHTS), engine, params={"d0": d0, "d1": d1})
    for c in ("firstseen", "lastseen"):
        df[c] = pd.to_datetime(df[c]).dt.tz_localize("UTC")
    df["duration_h"] = (df["lastseen"] - df["firstseen"]).dt.total_seconds() / 3600
    df["dep_hour"] = df["firstseen"].dt.hour
    df["domestic"] = df["dep_country"] == df["arr_country"]
    df["intercontinental"] = df["dep_continent"] != df["arr_continent"]
    return df


def save_figure(fig, out, filename):
    fig.savefig(out / filename, dpi=150, bbox_inches="tight")
    if not SHOW:
        plt.close(fig)


def hourly_distribution(df, out, period):
    departures = df.groupby("dep_hour").size().reindex(range(24), fill_value=0)
    arrivals = (df.assign(h=df["lastseen"].dt.hour)
                  .groupby("h").size().reindex(range(24), fill_value=0))
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(departures.index, departures.values, marker="o", label="departures")
    ax.plot(arrivals.index, arrivals.values, marker="o", label="arrivals")
    ax.set_title(f"Hourly distribution of flights ({period}, UTC)")
    ax.set_xlabel("Hour (UTC)"); ax.set_ylabel("Number of flights")
    ax.yaxis.set_major_formatter(THOUSANDS)
    ax.set_xticks(range(24)); ax.legend(); ax.grid(alpha=0.3)
    save_figure(fig, out, "flights_1_hourly.png")


def duration_cdf(df, out, period):
    duration = df["duration_h"].dropna().sort_values().to_numpy()
    if len(duration) == 0:
        return
    pct = np.arange(1, len(duration) + 1) / len(duration) * 100
    median = np.median(duration)
    p99 = np.percentile(duration, 99)
    print(f"\nMedian flight duration: {median:.2f} h")
    print(f"99th percentile: {p99:.2f} h")
    print(f"Flights longer than the 99th percentile: {(duration > p99).sum()}")
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(duration, pct, color="steelblue")
    ax.axhline(50, color="grey", linestyle="--", linewidth=1)
    ax.axvline(median, color="crimson", linestyle="--", linewidth=1, label=f"median: {median:.1f} h")
    ax.set_title(f"Cumulative distribution of flight duration ({period})")
    ax.set_xlabel("Duration [h]")
    ax.set_ylabel("Share of flights with this duration or shorter [%]")
    ax.set_xlim(0, p99)
    ax.set_ylim(0, 100)
    ax.grid(alpha=0.3); ax.legend()
    save_figure(fig, out, "flights_2_duration_cdf.png")


def top_airports(df, out, period):
    jp = pd.concat([df.loc[df["dep_country"] == "JP", "dep_name"],
                    df.loc[df["arr_country"] == "JP", "arr_name"]])
    top = jp.value_counts().head(15)
    print("\nTop Japanese airports (departures + arrivals):\n", top)
    fig, ax = plt.subplots(figsize=(12, 6))
    top.plot.barh(ax=ax, color="seagreen").invert_yaxis()
    ax.set_title(f"Top 15 Japanese airports: departures and arrivals ({period})")
    ax.set_xlabel("Number of operations")
    ax.xaxis.set_major_formatter(THOUSANDS)
    save_figure(fig, out, "flights_3_top_airports.png")


def intercontinental_pairs(df, out, period):
    pairs = (df[df["intercontinental"]]
             .groupby(["dep_country", "arr_country"]).size()
             .sort_values(ascending=False).head(15))
    print("\nTop country pairs (intercontinental):\n", pairs)
    labels = [f"{a} → {b}" for a, b in pairs.index]
    fig, ax = plt.subplots(figsize=(12, 7))
    ax.barh(labels, pairs.values, color="darkorange"); ax.invert_yaxis()
    ax.set_title(f"Top 15 country pairs: intercontinental flights ({period})")
    ax.set_xlabel("Number of flights")
    ax.xaxis.set_major_formatter(THOUSANDS)
    save_figure(fig, out, "flights_4_intercontinental_pairs.png")


def traffic_split(df, out, period):
    split = pd.Series({
        "domestic": df["domestic"].sum(),
        "international (same continent)": ((~df["domestic"]) & (~df["intercontinental"])).sum(),
        "intercontinental": df["intercontinental"].sum(),
    })
    print("\nTraffic split:\n", split)
    if split.sum() == 0:
        return
    fig, ax = plt.subplots(figsize=(8, 8))
    ax.pie(split.values, labels=split.index, autopct="%1.1f%%", startangle=90)
    ax.set_title(f"Air traffic split ({period})")
    save_figure(fig, out, "flights_5_traffic_split.png")


def frequent_aircraft(df, out, period):
    counts = df.groupby("icao24").size()
    frequent = counts[counts >= 3].index
    routes = (df[df["icao24"].isin(frequent)]
              .assign(route=lambda d: d["dep_name"] + " → " + d["arr_name"])
              .groupby(["icao24", "route"]).size().reset_index(name="flights"))
    typical = (routes.sort_values("flights", ascending=False)
                     .drop_duplicates("icao24")
                     .merge(counts.rename("all_flights").reset_index(), on="icao24")
                     .sort_values("all_flights", ascending=False)
                     .head(20))
    print("\nAircraft with multiple flights and their typical route:\n", typical.to_string(index=False))


def flight_profiles(df, out, period):
    from pyopensky.trino import Trino  # only needed for this chart
    hist_csv = out / "history_top5.csv"
    samples = df.nlargest(5, "duration_h").reset_index(drop=True)
    samples["label"] = samples["callsign"].fillna("?") + " (" + samples["icao24"] + ")"
    if hist_csv.exists():
        hist = pd.read_csv(hist_csv, parse_dates=["time"])
    else:
        trino = Trino()
        parts = []
        for _, flight in samples.iterrows():
            sv = trino.history(flight["firstseen"], flight["lastseen"], icao24=flight["icao24"])
            if sv is None or sv.empty:
                continue
            parts.append(sv.assign(label=flight["label"]))
        if not parts:
            print("No flight profiles in Trino")
            return
        hist = pd.concat(parts, ignore_index=True)
        hist.to_csv(hist_csv, index=False)

    fig, axes = plt.subplots(len(samples), 1, figsize=(12, 3.2 * len(samples)), squeeze=False)
    for ax, (_, flight) in zip(axes[:, 0], samples.iterrows()):
        sv = hist[hist["label"] == flight["label"]].sort_values("time")
        sv = sv[(sv["time"] >= flight["firstseen"]) & (sv["time"] <= flight["lastseen"])]
        sv = sv[sv["baroaltitude"].between(0, 15000)]
        seg = (sv["time"].diff() > pd.Timedelta(seconds=60)).astype(int).cumsum()
        ax2 = ax.twinx()
        for _, s in sv.groupby(seg):
            ax.plot(s["time"], s["baroaltitude"], color="tab:blue")
            ax2.plot(s["time"], s["velocity"], color="tab:red")
        ax.set_title(flight["label"])
        ax.set_ylabel("Altitude [m]", color="tab:blue")
        ax2.set_ylabel("Speed [m/s]", color="tab:red")
        ax.grid(alpha=0.3)
    axes[-1, 0].set_xlabel("Time (UTC)")
    fig.suptitle(f"Altitude and speed profiles of the 5 longest flights ({period})")
    fig.tight_layout()
    save_figure(fig, out, "flights_6_flight_profiles.png")


def parse_args():
    p = argparse.ArgumentParser(description="Flight charts for a date range from the warehouse.")
    p.add_argument("start", type=lambda s: datetime.strptime(s, "%Y-%m-%d"), help="first day, YYYY-MM-DD")
    p.add_argument("end", type=lambda s: datetime.strptime(s, "%Y-%m-%d"), nargs="?",
                   help="last day, YYYY-MM-DD (default: start)")
    p.add_argument("--profile", action="store_true", help="also draw flight profiles (queries Trino)")
    p.add_argument("--show", action="store_true", help="show charts in a window (local use only)")
    args = p.parse_args()
    args.end = args.end or args.start
    if args.end < args.start:
        p.error("end is before start")
    return args


def main():
    args = parse_args()
    start, end = args.start, args.end
    period = f"{start:%Y-%m-%d}" if start == end else f"{start:%Y-%m-%d} to {end:%Y-%m-%d}"
    out = results_dir(f"flights_{start:%Y-%m-%d}_{end:%Y-%m-%d}")

    df = load_flights(get_engine(), start, end)
    print(f"Loaded {len(df)} flights from the database for {period}")
    if df.empty:
        sys.exit("No flights in this period, run etl_flights.py first")

    for chart in (hourly_distribution, duration_cdf, top_airports, intercontinental_pairs,
                  traffic_split, frequent_aircraft):
        chart(df, out, period)
    if args.profile:
        flight_profiles(df, out, period)

    print(f"\nCharts saved in: {out}")
    if SHOW:
        plt.show()


if __name__ == "__main__":
    main()
