"""Shared helpers: configuration from environment variables, logging, database connections."""
import logging
import os
import sys
from pathlib import Path

import psycopg2
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

# Bounding box around Japan (positions ETL and analysis)
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 24, 46, 122, 146

# Position sampling interval in seconds: one position per aircraft per interval.
# The positions ETL and analysis must use the same value.
SAMPLE_S = int(os.environ.get("SAMPLE_S", "300"))


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None:
        sys.exit(f"Missing environment variable: {name}")
    return value


def db_params():
    return {
        "host": env("DW_HOST"),
        "port": int(env("DW_PORT", "5432")),
        "dbname": env("DW_DB", "warehouse"),
        "user": env("DW_USER"),
        "password": env("DW_PASSWORD"),
    }


def setup_logging(name):
    """Log to stdout (collected by Azure); optionally also to a file given in LOG_FILE."""
    handlers = [logging.StreamHandler(sys.stdout)]
    if os.environ.get("LOG_FILE"):
        handlers.append(logging.FileHandler(os.environ["LOG_FILE"], encoding="utf-8"))
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    return logging.getLogger(name)


def connect():
    """psycopg2 connection for the ETL scripts."""
    return psycopg2.connect(sslmode="require", connect_timeout=30, **db_params())


def get_engine():
    """SQLAlchemy engine for pandas.read_sql in the analysis scripts."""
    p = db_params()
    return create_engine(URL.create(
        "postgresql+psycopg2",
        username=p["user"], password=p["password"],
        host=p["host"], port=p["port"], database=p["dbname"],
        query={"sslmode": "require"},
    ))


def results_dir(*parts):
    """Output folder for charts: RESULTS_DIR (default ./results)/<parts>."""
    out = Path(os.environ.get("RESULTS_DIR", "results")).joinpath(*parts)
    out.mkdir(parents=True, exist_ok=True)
    return out
