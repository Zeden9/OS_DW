"""Upload local daily Parquet files to the 'raw' container; each upload ends with a _SUCCESS marker.
For flights the marker starts the Azure Data Factory load of that day.

Blob layout (same as local, relative to DATA_DIR/raw):
  flights/year=YYYY/month=MM/day=DD/flights.parquet + _SUCCESS
  positions/region=NAME/year=YYYY/month=MM/day=DD/positions.parquet + _SUCCESS   (--kind positions)
A day whose marker is already in the container is skipped (unless --force).
Authentication: your az CLI login (role "Storage Blob Data Contributor").

Usage:
  python src/upload_flights.py                          # every local flight day not uploaded yet
  python src/upload_flights.py 2026-12-01 [2026-12-05] [--force]
  python src/upload_flights.py --dates 2022-02-17,2022-02-24
  python src/upload_flights.py --kind positions [--region world]
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pyarrow.parquet as pq
from azure.identity import AzureCliCredential
from azure.storage.blob import ContainerClient

from common import setup_logging

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
LOCAL_ROOT = DATA_DIR / "raw"
STORAGE_URL = os.environ.get("STORAGE_URL", "https://osdw.blob.core.windows.net")
CONTAINER = "raw"
MARKER = "_SUCCESS"

log = setup_logging("upload_flights")


def dataset(kind, region):
    """(folder prefix relative to raw, file name) of a dataset."""
    if kind == "flights":
        return "flights", "flights.parquet"
    return f"positions/region={region}", "positions.parquet"


def blob_dir(prefix, day):
    return f"{prefix}/year={day:%Y}/month={day:%m}/day={day:%d}"


def local_days(prefix, fname):
    """Days that have a local file, read from the folder names year=/month=/day=."""
    days = {}
    for path in (LOCAL_ROOT / prefix).glob(f"year=*/month=*/day=*/{fname}"):
        y, m, d = (int(p.name.split("=")[1]) for p in (path.parents[2], path.parents[1], path.parent))
        days[date(y, m, d)] = path
    return days


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def parse_args():
    p = argparse.ArgumentParser(description="Upload daily flight Parquet files to Azure Blob Storage.")
    p.add_argument("start", type=parse_date, nargs="?", help="first day, YYYY-MM-DD")
    p.add_argument("end", type=parse_date, nargs="?", help="last day, YYYY-MM-DD (default: start)")
    p.add_argument("--dates", help="comma-separated list of days instead of a range")
    p.add_argument("--kind", choices=["flights", "positions"], default="flights", help="dataset (default flights)")
    p.add_argument("--region", default="world", help="positions region folder (default world)")
    p.add_argument("--force", action="store_true", help="upload again even if the day is already uploaded")
    args = p.parse_args()
    if args.dates and args.start:
        p.error("use either a range or --dates, not both")
    if args.dates:
        args.wanted = {parse_date(s.strip()) for s in args.dates.split(",") if s.strip()}
    elif args.start:
        end = args.end or args.start
        if end < args.start:
            p.error("end is before start")
        args.wanted = {args.start + timedelta(days=i) for i in range((end - args.start).days + 1)}
    else:
        args.wanted = None  # everything local
    return args


def main():
    args = parse_args()
    prefix, fname = dataset(args.kind, args.region)
    local = local_days(prefix, fname)
    if args.wanted is not None:
        missing = sorted(args.wanted - local.keys())
        if missing:
            log.warning(f"No local {args.kind} file for: {', '.join(map(str, missing))} (download it first)")
        local = {d: p for d, p in local.items() if d in args.wanted}

    container = ContainerClient(STORAGE_URL, CONTAINER, credential=AzureCliCredential())
    uploaded = {b.name for b in container.list_blobs(name_starts_with=f"{prefix}/") if b.name.endswith(MARKER)}
    todo = sorted(d for d in local if args.force or f"{blob_dir(prefix, d)}/{MARKER}" not in uploaded)
    log.info(f"{args.kind} ({prefix}): {len(local)} local days selected, {len(local) - len(todo)} already uploaded, {len(todo)} to upload")

    failed = []
    for day in todo:
        path = local[day]
        try:
            rows = pq.read_metadata(path).num_rows
            with open(path, "rb") as f:
                container.upload_blob(f"{blob_dir(prefix, day)}/{fname}", f, overwrite=True)
            # Marker last: an ADF trigger fires on it, so the Parquet file is complete by then.
            # Not empty on purpose (ADF event triggers can ignore empty blobs).
            marker = json.dumps({"day": str(day), "rows": rows,
                                 "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            container.upload_blob(f"{blob_dir(prefix, day)}/{MARKER}", marker, overwrite=True)
            log.info(f"{day}: uploaded {rows} {args.kind} rows ({path.stat().st_size / 1e6:.1f} MB)")
        except Exception:
            log.exception(f"ERROR uploading {day}")
            failed.append(str(day))

    log.info(f"Finished. Failed days: {failed if failed else 'none'}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
