"""Publish Tushare's supplied forward-adjusted OHLC as dated snapshots."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg.types.json import Jsonb
from quant_schema import constants as names
from quant_schema.market_retention_ddl import (
    DUCKDB_QFQ_VENDOR,
    DUCKDB_QFQ_VENDOR_DDL,
    PG_QFQ_VENDOR,
    QFQ_VENDOR_COLUMNS,
    QFQ_VENDOR_SOURCE,
)
from quant_schema.postgres_ddl import DAILY, PUBLICATION

from data_pipeline.postgres_connection import connect_postgres
from data_pipeline.postgres_market import PUBLICATION_LOCK, STOCK_CODE_CHANGES
from data_pipeline.sources.tushare_src import TushareSource
from market_history import HistoryError

ENDPOINT = "stk_factor"
ROW_LIMIT = 10_000
PRICE_COLUMNS = QFQ_VENDOR_COLUMNS[-5:]
SOURCE_COLUMNS = ("ts_code", "trade_date", *PRICE_COLUMNS)
RAW_PRICE_COLUMNS = ("open", "high", "low", "close")
PARQUET_SCHEMA = pa.schema(
    [("ts_code", pa.string()), ("trade_date", pa.date32())]
    + [(key, pa.int64()) for key in ("publication_id", "input_version_id")]
    + [(key, pa.string()) for key in ("source_ts_code", "source_endpoint")]
    + [(key, pa.timestamp("us", tz="UTC")) for key in ("observed_at", "available_at")]
    + [("anchor_date", pa.date32())]
    + [(key, pa.float64()) for key in PRICE_COLUMNS]
)


def vendor_day(
    source: TushareSource,
    day: date,
    expected: set[str],
    historical_prices: Mapping[str, list[float]] | None = None,
) -> pl.DataFrame:
    aliases = {
        change.historical_code: change.replacement_code
        for change in STOCK_CODE_CHANGES
        if day < change.effective_date and change.historical_code in expected
    }
    fields = (*SOURCE_COLUMNS, *RAW_PRICE_COLUMNS) if aliases else SOURCE_COLUMNS
    data = source._call(
        ENDPOINT, trade_date=day.strftime("%Y%m%d"), fields=",".join(fields)
    )
    if not set(SOURCE_COLUMNS) <= set(data.columns):
        raise HistoryError("NO_DATA", "vendor_qfq", {"trade_date": day.isoformat()})
    if data.height >= ROW_LIMIT:
        raise HistoryError(
            "SOURCE_ROW_LIMIT", "vendor_qfq", {"trade_date": day.isoformat()}
        )
    vendor = data.filter(
        pl.col("ts_code").is_in(sorted(expected | set(aliases.values())))
    ).with_columns(
        pl.col("trade_date")
        .cast(pl.String)
        .str.replace_all("-", "")
        .str.strptime(pl.Date, "%Y%m%d", strict=False),
        pl.col(PRICE_COLUMNS).cast(pl.Float64, strict=False),
        pl.col("ts_code").alias("source_ts_code"),
    )
    output_columns = ("ts_code", "trade_date", "source_ts_code", *PRICE_COLUMNS)
    data = vendor.filter(pl.col("ts_code").is_in(sorted(expected))).select(
        output_columns
    )
    metadata = {"trade_date": day.isoformat()}
    for historical in sorted(expected - set(data["ts_code"])):
        replacement = aliases.get(historical)
        reference = (historical_prices or {}).get(historical)
        if (
            replacement is None
            or reference is None
            or not set(RAW_PRICE_COLUMNS) <= set(vendor.columns)
        ):
            continue
        alias = vendor.filter(pl.col("ts_code") == replacement)
        if alias.height > 1:
            raise HistoryError("DUPLICATE_KEY", "vendor_qfq", metadata)
        if alias.height == 1 and alias.select(
            pl.col(RAW_PRICE_COLUMNS).cast(pl.Float64, strict=False)
        ).row(0) == tuple(reference):
            data = pl.concat(
                [
                    data,
                    alias.with_columns(pl.lit(historical).alias("ts_code")).select(
                        output_columns
                    ),
                ]
            )
    if set(data["trade_date"].drop_nulls()) - {day}:
        raise HistoryError("INFO_LEAKAGE", "vendor_qfq", metadata)
    if data.select(
        pl.any_horizontal(pl.col(("trade_date", *PRICE_COLUMNS[:-1])).is_null()).any()
    ).item():
        raise HistoryError("SOURCE_NULL", "vendor_qfq", metadata)
    if data.select("ts_code", "trade_date").is_duplicated().any():
        raise HistoryError("DUPLICATE_KEY", "vendor_qfq", metadata)
    missing = expected - set(data["ts_code"])
    if missing:
        raise HistoryError(
            "QFQ_COVERAGE_GAP",
            "vendor_qfq",
            {**metadata, "missing": len(missing), "codes": sorted(missing)[:20]},
        )
    invalid = data.filter(
        pl.any_horizontal(~pl.col(PRICE_COLUMNS).is_finite().fill_null(True))
        | (pl.col("low_qfq") < 0)
        | (pl.col("high_qfq") < pl.max_horizontal("low_qfq", "open_qfq", "close_qfq"))
        | (pl.col("low_qfq") > pl.min_horizontal("open_qfq", "close_qfq"))
    )
    if invalid.height:
        raise HistoryError(
            "INVALID_MARKET_DATA", "vendor_qfq", {**metadata, "rows": invalid.height}
        )
    return data.sort("ts_code")


def _existing(con: Any, first: date, last: date, input_version: int) -> int | None:
    row = con.execute(
        f"SELECT p.version_id FROM {PUBLICATION} p "
        "WHERE p.source=%s AND p.start_date=%s AND p.end_date=%s "
        f"AND EXISTS (SELECT 1 FROM {PG_QFQ_VENDOR} v "
        "WHERE v.publication_id=p.version_id AND v.input_version_id=%s) "
        "ORDER BY p.version_id DESC LIMIT 1",
        (QFQ_VENDOR_SOURCE, first, last, input_version),
    ).fetchone()
    return None if row is None else int(row[0])


def _verify_month(
    con: Any, first: date, last: date, raw_version: int, version: int
) -> int:
    row = con.execute(
        "WITH base AS ("
        f" SELECT ts_code,trade_date FROM {DAILY.table} WHERE trade_date BETWEEN %s AND %s AND version_id<=%s"
        "), vendor AS ("
        f" SELECT ts_code,trade_date FROM {PG_QFQ_VENDOR} WHERE publication_id=%s AND input_version_id=%s"
        ") SELECT (SELECT count(*) FROM base),(SELECT count(*) FROM vendor),"
        "(SELECT count(*) FROM (SELECT * FROM base EXCEPT SELECT * FROM vendor) missing)",
        (first, last, raw_version, version, raw_version),
    ).fetchone()
    if not row or row[0] == 0 or row[0] != row[1] or row[2]:
        raise HistoryError("QFQ_COVERAGE_GAP", "vendor_qfq")
    return int(row[0])


def find_vendor_month(
    environment: Mapping[str, str], first: date, last: date, raw_version: int
) -> tuple[int, int] | None:
    with connect_postgres("READER", environment) as con, con.transaction():
        con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        version = _existing(con, first, last, raw_version)
        if version is None:
            return None
        return version, _verify_month(con, first, last, raw_version, version)


def _accept_vendor(
    frames: list[tuple[datetime, pl.DataFrame]], raw_version: int, count: int
) -> None:
    try:
        with duckdb.connect(":memory:") as test:
            test.execute(DUCKDB_QFQ_VENDOR_DDL)
            for observed, frame in frames:
                test.register("vendor_day", frame)
                try:
                    test.execute(
                        f"INSERT INTO {DUCKDB_QFQ_VENDOR} SELECT ts_code,trade_date,1,?,source_ts_code,'stk_factor',"
                        f"?,?,NULL,{','.join(PRICE_COLUMNS)} FROM vendor_day",
                        [raw_version, observed, observed],
                    )
                finally:
                    test.unregister("vendor_day")
            if (
                test.execute(f"SELECT count(*) FROM {DUCKDB_QFQ_VENDOR}").fetchone()[0]
                != count
            ):
                raise HistoryError("VALIDATION_FAILED", "vendor_qfq")
    except duckdb.Error:
        raise HistoryError("VALIDATION_FAILED", "vendor_qfq") from None


def publish_vendor_month(
    environment: Mapping[str, str],
    source: TushareSource,
    first: date,
    last: date,
    raw_version: int,
) -> tuple[int, int]:
    logging.getLogger("data_pipeline.tushare").disabled = True
    try:
        prior = find_vendor_month(environment, first, last, raw_version)
        if prior is not None:
            return prior
        with connect_postgres("READER", environment) as con, con.transaction():
            con.execute("SET TRANSACTION READ ONLY")
            by_day = con.execute(
                "SELECT trade_date,array_agg(ts_code ORDER BY ts_code),"
                "jsonb_object_agg(ts_code,jsonb_build_array(open,high,low,close)) "
                f"FILTER (WHERE ts_code=ANY(%s)) FROM {DAILY.table} "
                "WHERE trade_date BETWEEN %s AND %s AND version_id<=%s GROUP BY trade_date ORDER BY trade_date",
                (
                    [change.historical_code for change in STOCK_CODE_CHANGES],
                    first,
                    last,
                    raw_version,
                ),
            ).fetchall()
    except HistoryError:
        raise
    except Exception:
        raise HistoryError("DATABASE_ERROR", "vendor_qfq") from None
    if not by_day:
        raise HistoryError("NO_DATA", "vendor_qfq")

    frames: list[tuple[datetime, pl.DataFrame]] = []
    digest = hashlib.sha256()
    count = 0
    try:
        for day, codes, historical_prices in by_day:
            frame = vendor_day(source, day, set(codes), historical_prices)
            observed = datetime.now(UTC)
            frames.append((observed, frame))
            count += frame.height
            digest.update(frame.write_csv().encode("utf-8"))
    except HistoryError:
        raise
    except Exception:
        raise HistoryError("SOURCE_ERROR", "vendor_qfq") from None
    _accept_vendor(frames, raw_version, count)

    try:
        with connect_postgres("WRITER", environment) as con, con.transaction():
            con.execute("SELECT pg_advisory_xact_lock(%s)", (PUBLICATION_LOCK,))
            version = _existing(con, first, last, raw_version)
            if version is None:
                version = int(
                    con.execute(
                        f"INSERT INTO {PUBLICATION} (source,observed_at,start_date,end_date,content_sha256,counts) "
                        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING version_id",
                        (
                            QFQ_VENDOR_SOURCE,
                            frames[-1][0],
                            first,
                            last,
                            digest.hexdigest(),
                            Jsonb({PG_QFQ_VENDOR: count}),
                        ),
                    ).fetchone()[0]
                )
                with con.cursor() as cursor, cursor.copy(
                    f"COPY {PG_QFQ_VENDOR} ({','.join(QFQ_VENDOR_COLUMNS)}) FROM STDIN"
                ) as copy:
                    for observed, frame in frames:
                        for code, day, source_code, *prices in frame.iter_rows():
                            copy.write_row(
                                (
                                    code,
                                    day,
                                    version,
                                    raw_version,
                                    source_code,
                                    ENDPOINT,
                                    observed,
                                    observed,
                                    None,
                                    *prices,
                                )
                            )
            if _verify_month(con, first, last, raw_version, version) != count:
                raise HistoryError("PUBLICATION_VERIFICATION_FAILED", "vendor_qfq")
        verified = find_vendor_month(environment, first, last, raw_version)
        if verified != (version, count):
            raise HistoryError("PUBLICATION_VERIFICATION_FAILED", "vendor_qfq")
        return version, count
    except HistoryError:
        raise
    except Exception:
        raise HistoryError("WRITE_STATE_UNKNOWN", "vendor_qfq") from None


def export_vendor(
    environment: Mapping[str, str], versions: list[int], output: Path
) -> int:
    count = 0
    with (
        connect_postgres("READER", environment) as con,
        con.transaction(),
        pq.ParquetWriter(output, PARQUET_SCHEMA) as writer,
    ):
        con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        with con.cursor(name="export_vendor_qfq") as cursor:
            cursor.execute(
                f"SELECT {','.join(QFQ_VENDOR_COLUMNS)} FROM {PG_QFQ_VENDOR} "
                "WHERE publication_id=ANY(%s) ORDER BY trade_date,ts_code",
                (versions,),
            )
            while rows := cursor.fetchmany(20_000):
                columns = [
                    pa.array(values, type=field.type)
                    for values, field in zip(zip(*rows), PARQUET_SCHEMA, strict=True)
                ]
                writer.write_batch(pa.record_batch(columns, schema=PARQUET_SCHEMA))
                count += len(rows)
    return count


def load_vendor(con: duckdb.DuckDBPyConnection, parquet: Path, count: int) -> None:
    con.execute(DUCKDB_QFQ_VENDOR_DDL)
    columns = ",".join(QFQ_VENDOR_COLUMNS)
    con.execute(
        f"INSERT INTO {DUCKDB_QFQ_VENDOR} ({columns}) SELECT {columns} FROM read_parquet(?)",
        [str(parquet)],
    )
    actual, duplicates, unpaired = con.execute(
        f"""SELECT count(*), count(*)-count(DISTINCT (v.ts_code,v.trade_date)),
        count(*) FILTER (WHERE d.ts_code IS NULL)
        FROM {DUCKDB_QFQ_VENDOR} v LEFT JOIN {names.FACT_DAILY} d USING (ts_code, trade_date)"""
    ).fetchone()
    if actual != count or duplicates or unpaired:
        raise HistoryError("QFQ_COVERAGE_GAP", "duckdb")
