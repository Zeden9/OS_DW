import os
import sys
from datetime import datetime
from pathlib import Path

import matplotlib
SHOW = "--show" in sys.argv
if not SHOW:
    matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import FuncFormatter
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

TYS = FuncFormatter(lambda x, _: f"{x / 1000:g} tys.")

SQL_FLIGHTS = """
SELECT f.icao24, f.callsign,
       f.first_seen AS firstseen, f.last_seen AS lastseen,
       da.icao AS departure, aa.icao AS arrival,
       da.name AS dep_nazwa, dc.country_code AS dep_kraj, dc.continent_code AS dep_kontynent,
       aa.name AS arr_nazwa, ac.country_code AS arr_kraj, ac.continent_code AS arr_kontynent
FROM fact_flight f
JOIN dim_airport da ON da.airport_key = f.dep_airport_key
JOIN dim_airport aa ON aa.airport_key = f.arr_airport_key
JOIN dim_country dc ON dc.country_code = da.country_code
JOIN dim_country ac ON ac.country_code = aa.country_code
WHERE f.date_key BETWEEN :d0 AND :d1
"""


def get_engine():
    return create_engine(URL.create(
        "postgresql+psycopg2",
        username=os.environ["DW_USER"], password=os.environ["DW_PASSWORD"],
        host=os.environ["DW_HOST"], database="warehouse",
        query={"sslmode": "require"},
    ))


def load_flights(engine, start, end):
    d0, d1 = int(start.strftime("%Y%m%d")), int(end.strftime("%Y%m%d"))
    df = pd.read_sql(text(SQL_FLIGHTS), engine, params={"d0": d0, "d1": d1})
    for c in ("firstseen", "lastseen"):
        df[c] = pd.to_datetime(df[c]).dt.tz_localize("UTC")
    df["czas_h"] = (df["lastseen"] - df["firstseen"]).dt.total_seconds() / 3600
    df["godzina"] = df["firstseen"].dt.hour
    df["krajowy"] = df["dep_kraj"] == df["arr_kraj"]
    df["miedzykontynentalny"] = df["dep_kontynent"] != df["arr_kontynent"]
    return df


def zapisz(fig, out, nazwa):
    fig.savefig(out / nazwa, dpi=150, bbox_inches="tight")
    if not SHOW:
        plt.close(fig)


def wykres_1(df, out, okres):
    starty = df.groupby("godzina").size().reindex(range(24), fill_value=0)
    ladowania = (df.assign(g=df["lastseen"].dt.hour)
                   .groupby("g").size().reindex(range(24), fill_value=0))
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(starty.index, starty.values, marker="o", label="starty")
    ax.plot(ladowania.index, ladowania.values, marker="o", label="lądowania")
    ax.set_title(f"Rozkład godzinowy lotów ({okres}, UTC)")
    ax.set_xlabel("Godzina"); ax.set_ylabel("Liczba lotów")
    ax.yaxis.set_major_formatter(TYS)
    ax.set_xticks(range(24)); ax.legend(); ax.grid(alpha=0.3)
    zapisz(fig, out, "wykres_1_godziny.png")


def wykres_2(df, out, okres):
    czas = df["czas_h"].dropna().sort_values().to_numpy()
    if len(czas) == 0:
        return
    proc = np.arange(1, len(czas) + 1) / len(czas) * 100
    mediana = np.median(czas)
    p99 = np.percentile(czas, 99)
    print(f"\nMediana czasu trwania: {mediana:.2f} h")
    print(f"99. percentyl: {p99:.2f} h")
    print(f"Loty dłuższe niż 99. percentyl: {(czas > p99).sum()}")
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(czas, proc, color="steelblue")
    ax.axhline(50, color="grey", linestyle="--", linewidth=1)
    ax.axvline(mediana, color="crimson", linestyle="--", linewidth=1,
               label=f"mediana: {mediana:.1f} h")
    ax.set_title(f"Dystrybuanta czasu trwania lotów ({okres})")
    ax.set_xlabel("Czas trwania [h]")
    ax.set_ylabel("Procent lotów krótszych lub równych [%]")
    ax.set_xlim(0, p99)
    ax.set_ylim(0, 100)
    ax.grid(alpha=0.3); ax.legend()
    zapisz(fig, out, "wykres_2_czas_lotow.png")


def wykres_5(df, out, okres):
    jp = pd.concat([df.loc[df["dep_kraj"] == "JP", "dep_nazwa"],
                    df.loc[df["arr_kraj"] == "JP", "arr_nazwa"]])
    top = jp.value_counts().head(15)
    print("\nTop japońskie lotniska (starty + lądowania):\n", top)
    fig, ax = plt.subplots(figsize=(12, 6))
    top.plot.barh(ax=ax, color="seagreen").invert_yaxis()
    ax.set_title(f"Top 15 japońskich lotnisk: starty i lądowania ({okres})")
    ax.set_xlabel("Liczba operacji")
    ax.xaxis.set_major_formatter(TYS)
    zapisz(fig, out, "wykres_5_lotniska.png")


def wykres_6(df, out, okres):
    miedzy = (df[df["miedzykontynentalny"]]
              .groupby(["dep_kraj", "arr_kraj"]).size()
              .sort_values(ascending=False).head(15))
    print("\nTop pary krajów (międzykontynentalne):\n", miedzy)
    etykiety = [f"{a} → {b}" for a, b in miedzy.index]
    fig, ax = plt.subplots(figsize=(12, 7))
    ax.barh(etykiety, miedzy.values, color="darkorange"); ax.invert_yaxis()
    ax.set_title(f"Top 15 par krajów: loty międzykontynentalne ({okres})")
    ax.set_xlabel("Liczba lotów")
    ax.xaxis.set_major_formatter(TYS)
    zapisz(fig, out, "wykres_6_miedzykontynentalne.png")


def wykres_7(df, out, okres):
    udzial = pd.Series({
        "krajowe": df["krajowy"].sum(),
        "międzynarodowe (ten sam kontynent)": ((~df["krajowy"]) & (~df["miedzykontynentalny"])).sum(),
        "międzykontynentalne": df["miedzykontynentalny"].sum(),
    })
    print("\nPodział ruchu:\n", udzial)
    if udzial.sum() == 0:
        return
    fig, ax = plt.subplots(figsize=(8, 8))
    ax.pie(udzial.values, labels=udzial.index, autopct="%1.1f%%", startangle=90)
    ax.set_title(f"Podział ruchu lotniczego ({okres})")
    zapisz(fig, out, "wykres_7_podzial_ruchu.png")


def wykres_8(df, out, okres):
    liczba = df.groupby("icao24").size()
    wielokrotne = liczba[liczba >= 3].index
    trasy = (df[df["icao24"].isin(wielokrotne)]
             .assign(trasa=lambda d: d["dep_nazwa"] + " → " + d["arr_nazwa"])
             .groupby(["icao24", "trasa"]).size().reset_index(name="loty"))
    typowa = (trasy.sort_values("loty", ascending=False)
                   .drop_duplicates("icao24")
                   .merge(liczba.rename("wszystkie_loty").reset_index(), on="icao24")
                   .sort_values("wszystkie_loty", ascending=False)
                   .head(20))
    print("\nSamoloty z wieloma lotami i typowa trasa:\n", typowa.to_string(index=False))


def wykres_9(df, out, okres):
    from pyopensky.trino import Trino  # tylko dla tego wykresu
    trino = Trino()
    hist_csv = out / "history_top5.csv"
    probki = df.nlargest(5, "czas_h").reset_index(drop=True)
    probki["etykieta"] = probki["callsign"].fillna("?") + " (" + probki["icao24"] + ")"
    if hist_csv.exists():
        hist = pd.read_csv(hist_csv, parse_dates=["time"])
    else:
        parts = []
        for _, lot in probki.iterrows():
            sv = trino.history(lot["firstseen"], lot["lastseen"], icao24=lot["icao24"])
            if sv is None or sv.empty:
                continue
            parts.append(sv.assign(etykieta=lot["etykieta"]))
        if not parts:
            print("Brak profili lotów w Trino")
            return
        hist = pd.concat(parts, ignore_index=True)
        hist.to_csv(hist_csv, index=False)

    fig, axes = plt.subplots(len(probki), 1, figsize=(12, 3.2 * len(probki)), squeeze=False)
    for ax, (_, lot) in zip(axes[:, 0], probki.iterrows()):
        sv = hist[hist["etykieta"] == lot["etykieta"]].sort_values("time")
        sv = sv[(sv["time"] >= lot["firstseen"]) & (sv["time"] <= lot["lastseen"])]
        sv = sv[sv["baroaltitude"].between(0, 15000)]
        seg = (sv["time"].diff() > pd.Timedelta(seconds=60)).astype(int).cumsum()
        ax2 = ax.twinx()
        for _, s in sv.groupby(seg):
            ax.plot(s["time"], s["baroaltitude"], color="tab:blue")
            ax2.plot(s["time"], s["velocity"], color="tab:red")
        ax.set_title(lot["etykieta"])
        ax.set_ylabel("Wysokość [m]", color="tab:blue")
        ax2.set_ylabel("Prędkość [m/s]", color="tab:red")
        ax.grid(alpha=0.3)
    axes[-1, 0].set_xlabel("Czas (UTC)")
    fig.tight_layout()
    zapisz(fig, out, "wykres_9_profil_lotu.png")


def main():
    if len(sys.argv) < 3:
        sys.exit("Użycie: python analysis_db.py RRRR-MM-DD RRRR-MM-DD [--profile] [--show]")
    start = datetime.strptime(sys.argv[1], "%Y-%m-%d")
    end = datetime.strptime(sys.argv[2], "%Y-%m-%d")
    okres = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m.%Y}-{end:%d.%m.%Y}"
    out = Path("wyniki") / f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
    out.mkdir(parents=True, exist_ok=True)

    df = load_flights(get_engine(), start, end)
    print(f"Załadowano {len(df)} lotów z bazy za {okres}")
    if df.empty:
        sys.exit("Brak lotów w tym okresie, najpierw uruchom etl_flights.py")

    for f in (wykres_1, wykres_2, wykres_5, wykres_6, wykres_7, wykres_8):
        f(df, out, okres)
    if "--profile" in sys.argv:
        wykres_9(df, out, okres)

    print(f"\nWykresy zapisano w: {out}")
    if SHOW:
        plt.show()


main()