#!/usr/bin/env python3
"""Validate one bounded A-share batch and optionally publish it to PostgreSQL.

The script has two code-first modes:

* without ``--publish`` it only resolves/collects/validates and reports;
* with ``--publish`` it runs the same acceptance gate and only then opens the
  production WRITER role and calls the existing ``publish_market`` contract.

The production schema is never initialized or altered here.  All acceptance
work happens in a throw-away DuckDB file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

import duckdb
import polars as pl

from data_pipeline.core.errors import ConfigError, FetchError
from data_pipeline.guards import RECENT_SCOPE, market_scope_bounds
from data_pipeline.postgres_connection import connect_postgres, postgres_environment
from data_pipeline.postgres_market import (
    ADJUSTMENT,
    CALENDAR,
    DAILY,
    DATASETS,
    EXCHANGES,
    PUBLICATION,
    STOCK,
    HISTORICAL_STOCK_CODE,
    REPLACEMENT_STOCK_CODE,
    STOCK_CODE_CHANGE_DATE,
    STOCK_CODE_CHANGE_NOTICE,
    BatchError,
    MarketBatch,
    collect_market,
    publish_market,
)
from data_pipeline.sources.tushare_src import TushareSource

TOOL_NAME = "validate_publish_market"
TOOL_VERSION = "1.0.0"
REPORT_VERSION = 1

SHANGHAI = ZoneInfo("Asia/Shanghai")
RESEARCH_FIRST_DATE = date(2010, 1, 1)
RESEARCH_LAST_DATE = date(2010, 12, 31)
MAX_RANGE_DAYS = 31
SUPPORTED_DATASETS = frozenset({"price-volume"})
KNOWN_UNSUPPORTED_DATASETS = (
    "fundamental",
    "macro",
    "capital-flow",
    "alternative",
    "factor",
)
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

FUTURE_LINEAGE_CAVEAT = (
    "Historical source snapshot, not strict PIT: observed_at is the fetch time, "
    "not the contemporaneous decision timestamp; the stock reference and "
    "adjustment factors are retrospective. Publication archives quotes with an "
    "explicit retrospective status and does not assert point-in-time "
    "availability of listings or adjustments."
)

# Exit codes are part of the CLI contract and deliberately distinguish the
# three data-contract classes null, duplicate and future/listing leakage.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_DATA_CONTRACT = 3
EXIT_FUTURE_LEAKAGE = 4
EXIT_PIT_NOT_PROVABLE = 5
EXIT_PUBLISH = 6
EXIT_VERIFICATION = 7


# --------------------------------------------------------------------------- errors
class PublicationError(Exception):
    """A safe, stable error surfaced in the JSON report."""

    code = "INTERNAL_ERROR"
    exit_code = EXIT_ERROR
    status = "ERROR"
    safe_message = "Publication operation failed"

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.safe_message = message or self.safe_message
        self.details = dict(details or {})
        super().__init__(self.safe_message)


class UsageError(PublicationError):
    code = "INVALID_ARGUMENT"
    exit_code = EXIT_USAGE
    status = "ERROR"
    safe_message = "Invalid command arguments"


class UnsupportedDatasetError(PublicationError):
    code = "UNSUPPORTED_DATASET"
    exit_code = EXIT_USAGE
    status = "UNSUPPORTED_DATASET"
    safe_message = "The requested dataset is not supported"


class RangeError(PublicationError):
    code = "INVALID_RANGE"
    exit_code = EXIT_USAGE
    status = "REJECTED"
    safe_message = "The requested date range is outside the publication contract"


class SchemaError(PublicationError):
    code = "SCHEMA_UNAVAILABLE"
    exit_code = EXIT_ERROR
    status = "ERROR"
    safe_message = "PostgreSQL market relations are unavailable or malformed"


class CalendarError(PublicationError):
    code = "CALENDAR_MISMATCH"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "The exchange calendar does not cover the requested range"


class NullDataError(PublicationError):
    code = "NULL_DATA"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "A required market field is null"


class DuplicateDataError(PublicationError):
    code = "DUPLICATE_DATA"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "A business key is duplicated"


class NoDataError(PublicationError):
    code = "NO_DATA"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "Expected market data is missing for an open exchange day"


class MarketDataError(PublicationError):
    code = "INVALID_MARKET_DATA"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "Market values violate the acceptance contract"


class IdentityConflictError(MarketDataError):
    code = "INSTRUMENT_IDENTITY_CONFLICT"
    safe_message = "The source stock codes do not give an unambiguous history"


class ValidationError(PublicationError):
    code = "VALIDATION_FAILED"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "The batch failed isolated DuckDB acceptance"


class SourceVolumeError(PublicationError):
    code = "SOURCE_ROW_LIMIT"
    exit_code = EXIT_DATA_CONTRACT
    status = "REJECTED"
    safe_message = "A source response reached its row limit"


class FutureLeakageError(PublicationError):
    code = "FUTURE_LEAKAGE"
    exit_code = EXIT_FUTURE_LEAKAGE
    status = "REJECTED"
    safe_message = "The batch contains a future date or listing-bound violation"


class PITNotProvableError(PublicationError):
    code = "PIT_NOT_PROVABLE"
    exit_code = EXIT_PIT_NOT_PROVABLE
    status = "REJECTED"
    safe_message = "Strict PIT is not provable for this historical source snapshot"


class PublishError(PublicationError):
    code = "PUBLISH_FAILED"
    exit_code = EXIT_PUBLISH
    status = "PUBLISH_FAILED"
    safe_message = "PostgreSQL publication failed before a verified commit"


class PublicationVerificationError(PublicationError):
    code = "PUBLICATION_VERIFICATION_FAILED"
    exit_code = EXIT_VERIFICATION
    status = "PUBLICATION_VERIFICATION_FAILED"
    safe_message = "Publication committed but post-commit verification failed"


__all__ = [
    "CalendarError",
    "Coverage",
    "DuplicateDataError",
    "EXIT_DATA_CONTRACT",
    "EXIT_ERROR",
    "EXIT_FUTURE_LEAKAGE",
    "EXIT_OK",
    "EXIT_PIT_NOT_PROVABLE",
    "EXIT_PUBLISH",
    "EXIT_USAGE",
    "EXIT_VERIFICATION",
    "FutureLeakageError",
    "MarketBatch",
    "MarketDataError",
    "NoDataError",
    "NullDataError",
    "PITNotProvableError",
    "PublicationError",
    "PublicationVerificationError",
    "PublishError",
    "RangeError",
    "SchemaError",
    "SourceVolumeError",
    "UnsupportedDatasetError",
    "UsageError",
    "ValidationError",
    "ValidatingSource",
    "accept_batch",
    "main",
    "parser",
    "read_coverage",
    "resolve_range",
]


# --------------------------------------------------------------------------- config
@dataclass(frozen=True)
class RunConfig:
    dataset: str
    start: date | None
    end: date | None
    publish: bool
    strict_pit: bool
    env_file: Path | None
    scope: str = "2010"

    @property
    def mode(self) -> str:
        return "explicit" if self.start is not None else "auto"


def _parse_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("dates must use YYYY-MM-DD") from exc
    return parsed


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - argparse hook
        raise UsageError(message)


def parser() -> argparse.ArgumentParser:
    root = _Parser(
        description=(
            "Validate a bounded A-share 2010 price-volume batch in an isolated "
            "DuckDB file and optionally publish it through the production "
            "PostgreSQL transaction."
        )
    )
    root.add_argument(
        "--dataset",
        default="price-volume",
        help="dataset selector; only price-volume is implemented",
    )
    root.add_argument(
        "--start",
        type=_parse_date,
        help="inclusive first day (requires --end)",
    )
    root.add_argument(
        "--end",
        type=_parse_date,
        help="inclusive last day (requires --start)",
    )
    root.add_argument("--scope", choices=("2010", RECENT_SCOPE), default="2010")
    root.add_argument(
        "--publish",
        action="store_true",
        help="explicitly authorize publication after isolated acceptance",
    )
    root.add_argument(
        "--strict-pit",
        action="store_true",
        help="reject a historical source snapshot as PIT_NOT_PROVABLE",
    )
    root.add_argument(
        "--env-file",
        type=Path,
        help="explicit PostgreSQL/Tushare environment file",
    )
    return root


# --------------------------------------------------------------------------- report
@dataclass
class ReportState:
    dataset: str
    publish_requested: bool = False
    strict_pit: bool = False
    mode: str | None = None
    start: date | None = None
    end: date | None = None
    status: str = "ERROR"
    coverage: dict[str, Any] | None = None
    tested: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    lineage: dict[str, Any] = field(default_factory=dict)
    publication: dict[str, Any] = field(
        default_factory=lambda: {
            "state": "not_attempted",
            "version": None,
            "inserted": None,
            "inserted_total": None,
            "idempotent": None,
        }
    )
    writer_used: bool = False
    source_calls: int = 0
    error: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        span = None
        if self.start is not None and self.end is not None:
            span = {
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
                "inclusive_days": (self.end - self.start).days + 1,
            }
        error = self.error
        inserted = self.publication.get("inserted")
        return {
            "report_version": REPORT_VERSION,
            "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
            "ok": self.status
            in {"UP_TO_DATE", "VALIDATED", "PUBLISHED", "NO_TRADING_DAYS"},
            "status": self.status,
            "dataset": self.dataset,
            "dataset_supported": self.dataset in SUPPORTED_DATASETS,
            "mode": self.mode,
            "range": span,
            "coverage": self.coverage,
            "tested": self.tested,
            "tested_counts": self.tested,
            "validation": self.validation,
            "lineage": self.lineage,
            "future_lineage_caveat": FUTURE_LINEAGE_CAVEAT,
            "authorization": {
                "publish_requested": self.publish_requested,
                "writer_used": self.writer_used,
            },
            "version": self.publication.get("version"),
            "inserted": inserted,
            "inserted_counts": inserted,
            "publication": self.publication,
            "publication_state": self.publication.get("state"),
            "source_calls": self.source_calls,
            "error": error,
            "error_code": error.get("code") if error else None,
            "error_class": error.get("class") if error else None,
        }


def _emit(report: Mapping[str, Any]) -> None:
    text = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
    try:
        print(text)
    except UnicodeEncodeError:  # pragma: no cover - Windows console fallback
        data = (text + "\n").encode("utf-8")
        buffer = getattr(__import__("sys").stdout, "buffer", None)
        if buffer is None:
            raise
        buffer.write(data)


def _safe_external_error(exc: BaseException) -> dict[str, Any]:
    """Return a report-safe error without provider or driver text."""
    name = type(exc).__name__
    module = type(exc).__module__
    details: dict[str, Any] = {}
    if isinstance(exc, FetchError):
        code = "SOURCE_ERROR"
        message = "External market data request failed; provider details are withheld"
    elif isinstance(exc, ConfigError):
        code = "CONFIG_ERROR"
        message = "Required configuration is unavailable or invalid"
    elif module.startswith("psycopg"):
        code = "DATABASE_ERROR"
        message = "PostgreSQL operation failed; driver details are withheld"
        sqlstate = getattr(exc, "sqlstate", None)
        if sqlstate:
            details["sqlstate"] = str(sqlstate)
    elif module.startswith("duckdb"):
        code = "ACCEPTANCE_FAILED"
        message = "Isolated DuckDB acceptance failed; driver details are withheld"
    else:
        code = "INTERNAL_ERROR"
        message = "Unexpected internal failure"
    return {
        "code": code,
        "class": name,
        "message": message,
        "details": details,
    }


def _apply_error(report: ReportState, exc: BaseException) -> None:
    if isinstance(exc, PublicationError):
        report.status = exc.status
        report.error = {
            "code": exc.code,
            "class": type(exc).__name__,
            "message": exc.safe_message,
            "details": exc.details,
        }
        return
    report.status = "ERROR"
    report.error = _safe_external_error(exc)


# --------------------------------------------------------------------------- time
def _shanghai_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _normalise_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise SchemaError("PostgreSQL returned a non-date calendar value")


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "t", "true", "y", "yes"}
    return False


# --------------------------------------------------------------------------- pg coverage
def _relation(dataset: Any) -> str:
    table = getattr(dataset, "table", None)
    return str(table) if table else str(dataset)


@dataclass(frozen=True)
class Coverage:
    calendar_days: dict[str, frozenset[date]]
    open_days: tuple[date, ...]
    publications: tuple[tuple[int, date, date], ...]
    covered_open_days: frozenset[date]
    missing_calendar_days: frozenset[date]

    def open_in(self, start: date, end: date) -> list[date]:
        return [day for day in self.open_days if start <= day <= end]

    def missing_in(self, start: date, end: date) -> list[date]:
        return [
            day for day in self.open_in(start, end) if day not in self.covered_open_days
        ]

    def summary(self, start: date, end: date) -> dict[str, Any]:
        in_range = self.open_in(start, end)
        covered = [day for day in in_range if day in self.covered_open_days]
        return {
            "source": "postgresql",
            "read_only": True,
            "calendar_days": {
                exchange: len(days) for exchange, days in self.calendar_days.items()
            },
            "missing_calendar_days": len(self.missing_calendar_days),
            "open_days_total": len(self.open_days),
            "open_days_in_range": len(in_range),
            "covered_open_days_in_range": len(covered),
            "missing_open_days_in_range": len(in_range) - len(covered),
            "first_open_day": in_range[0].isoformat() if in_range else None,
            "last_open_day": in_range[-1].isoformat() if in_range else None,
            "publication_versions": [row[0] for row in self.publications],
        }


def read_coverage(connection: Any, start: date, end: date) -> Coverage:
    """Read calendar and publication watermarks with SELECT-only SQL."""
    calendar = _relation(CALENDAR)
    try:
        rows = connection.execute(
            f"SELECT cal_date, exchange, is_open FROM {calendar} "
            "WHERE exchange IN ('SSE', 'SZSE') AND cal_date >= %s AND cal_date <= %s "
            "ORDER BY cal_date, exchange",
            (start, end),
        ).fetchall()
    except Exception as exc:
        raise SchemaError(
            "PostgreSQL trade calendar cannot be read; run the schema check/import first"
        ) from exc
    calendar_days: dict[str, set[date]] = {exchange: set() for exchange in EXCHANGES}
    open_days: set[date] = set()
    open_pairs: set[tuple[date, str]] = set()
    for raw_day, exchange, is_open in rows:
        if exchange not in calendar_days:
            continue
        day = _normalise_date(raw_day)
        calendar_days[exchange].add(day)
        if _as_bool(is_open):
            open_days.add(day)
            open_pairs.add((day, exchange))
    expected = {start + timedelta(days=i) for i in range((end - start).days + 1)}
    missing_calendar = set.union(*(expected - days for days in calendar_days.values()))
    publication = _relation(PUBLICATION)
    try:
        publication_rows = connection.execute(
            f"SELECT version_id, start_date, end_date FROM {publication} "
            "WHERE source = 'tushare' AND start_date <= %s AND end_date >= %s "
            "ORDER BY version_id",
            (end, start),
        ).fetchall()
    except Exception as exc:
        raise SchemaError(
            "PostgreSQL publication watermarks cannot be read; run the schema check first"
        ) from exc

    publications: list[tuple[int, date, date]] = []
    for version, raw_start, raw_end in publication_rows:
        publications.append(
            (int(version), _normalise_date(raw_start), _normalise_date(raw_end))
        )
    daily, adj = DAILY.table, ADJUSTMENT.table
    facts = connection.execute(
        f"""SELECT d.trade_date, CASE right(d.ts_code, 3)
               WHEN '.SH' THEN 'SSE' WHEN '.SZ' THEN 'SZSE' END AS exchange,
               count(*), count(a.ts_code)
            FROM {daily} d
            JOIN {publication} p ON p.version_id = d.version_id AND p.source = 'tushare'
              AND d.trade_date BETWEEN p.start_date AND p.end_date
            LEFT JOIN {adj} a ON a.ts_code = d.ts_code AND a.trade_date = d.trade_date
              AND a.version_id = d.version_id AND a.adj_factor > 0
            WHERE d.trade_date BETWEEN %s AND %s
            GROUP BY d.trade_date, exchange""",
        (start, end),
    ).fetchall()
    matched = {
        (day, exchange)
        for day, exchange, bars, factors in facts
        if bars and bars == factors
    }
    missing = {day for day, _exchange in open_pairs - matched}
    covered = open_days - missing
    return Coverage(
        calendar_days={key: frozenset(value) for key, value in calendar_days.items()},
        open_days=tuple(sorted(open_days)),
        publications=tuple(publications),
        covered_open_days=frozenset(covered),
        missing_calendar_days=frozenset(missing_calendar),
    )


@dataclass(frozen=True)
class RangeResolution:
    kind: str  # "collect" or "up_to_date"
    start: date
    end: date
    reason: str


def resolve_range(
    config: RunConfig, coverage: Coverage, *, today: date
) -> RangeResolution:
    """Choose an explicit range or the first uncovered day in the scope."""
    floor, ceiling = market_scope_bounds(config.scope, today)
    if ceiling < floor:
        raise RangeError("No finished day in the selected scope")

    if config.start is not None and config.end is not None:
        start, end = config.start, config.end
        if (
            config.scope == RECENT_SCOPE
            and coverage.publications
            and not coverage.missing_calendar_days
            and set(coverage.open_days) <= coverage.covered_open_days
        ):
            return RangeResolution(
                "up_to_date",
                start,
                end,
                "calendar and every open day already published",
            )
        return RangeResolution(
            "collect",
            start,
            end,
            "explicit bounds override watermark resolution",
        )

    open_days = [day for day in coverage.open_days if floor <= day <= ceiling]
    missing = [day for day in open_days if day not in coverage.covered_open_days]
    missing.extend(day for day in coverage.missing_calendar_days if day <= ceiling)
    if not missing and not open_days:
        raise CalendarError("PostgreSQL calendar has no finished open day")
    if not missing:
        return RangeResolution(
            "up_to_date",
            open_days[0],
            open_days[-1],
            "all finished open exchange-days have published bars and matching adjustment factors",
        )
    start = min(missing)
    # Do not re-collect open days that already have a later publication row.
    # Filling the first contiguous gap keeps the next run focused and avoids
    # overlapping a covered batch.
    next_covered = next(
        (day for day in open_days if day > start and day in coverage.covered_open_days),
        None,
    )
    end_ceiling = (
        ceiling
        if next_covered is None
        else min(ceiling, next_covered - timedelta(days=1))
    )
    end = min(start + timedelta(days=MAX_RANGE_DAYS - 1), end_ceiling)
    if end < start:
        raise RangeError("Resolved publication window is empty")
    return RangeResolution(
        "collect",
        start,
        end,
        f"first uncovered open day is {start.isoformat()}",
    )


# --------------------------------------------------------------------------- source proxy
def _required_columns(dataset: Any) -> list[str]:
    return [
        name for name, kind in dataset.columns if str(kind).upper().endswith("NOT NULL")
    ]


def _numeric_columns(dataset: Any) -> list[str]:
    return [
        name
        for name, kind in dataset.columns
        if str(kind).lower().startswith(("double precision", "numeric"))
    ]


class ValidatingSource:
    """Proxy that turns raw source frames into typed failures before collect.

    ``collect_market`` deliberately raises generic ``BatchError`` values.  The
    proxy inspects each returned frame first, so null keys, duplicated keys,
    cross-status overlap, future dates and listing-bound failures keep their
    own exception class and CLI exit code.
    """

    def __init__(
        self,
        source: Any,
        *,
        start: date,
        end: date,
        today: date,
        defer_listing_check: bool = False,
    ) -> None:
        self._source = source
        self.start = start
        self.end = end
        self.today = today
        self.defer_listing_check = defer_listing_check
        self.calls = 0
        self._stock_codes: set[str] = set()
        self._stock_bounds: dict[str, tuple[date | None, date | None]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def fetch_trade_cal(
        self, start: str, end: str, exchange: str = "SSE"
    ) -> pl.DataFrame:
        self.calls += 1
        frame = self._source.fetch_trade_cal(start, end, exchange)
        return self._inspect(frame, CALENDAR)

    def fetch_stock_snapshot(self, exchange: str, status: str) -> pl.DataFrame:
        self.calls += 1
        frame = self._source.fetch_stock_snapshot(exchange, status)
        if frame.is_empty() and status == "P":
            return frame
        self._inspect(frame, STOCK, exchange=exchange, status=status)
        self._remember_stock(frame)
        return frame

    def fetch_daily_cross_section(self, day: str) -> pl.DataFrame:
        self.calls += 1
        frame = self._source.fetch_daily_cross_section(day)
        requested = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
        return self._inspect(frame, DAILY, requested_day=requested)

    def fetch_adjustment_cross_section(self, day: str) -> pl.DataFrame:
        self.calls += 1
        frame = self._source.fetch_adjustment_cross_section(day)
        requested = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
        return self._inspect(frame, ADJUSTMENT, requested_day=requested)

    # ------------------------------------------------------------------ checks
    def _inspect(
        self,
        frame: Any,
        dataset: Any,
        *,
        requested_day: date | None = None,
        exchange: str | None = None,
        status: str | None = None,
    ) -> pl.DataFrame:
        if not isinstance(frame, pl.DataFrame):
            raise MarketDataError("Source returned a non-DataFrame response")
        if frame.is_empty():
            raise NoDataError(
                f"Source returned no rows for {_relation(dataset)}"
                f"{f' ({exchange}/{status})' if exchange else ''}"
            )
        missing = set(dataset.names) - set(frame.columns)
        if missing:
            raise MarketDataError(
                f"{_relation(dataset)} response is missing required columns",
                details={"columns": sorted(missing)},
            )

        # Future/date/listing checks run before null and duplicate rejects.
        if dataset is CALENDAR:
            self._check_calendar_dates(frame)
        elif requested_day is not None:
            self._check_requested_date(frame, dataset, requested_day)
            if not self.defer_listing_check:
                self._check_bar_listing(frame, dataset)
        if dataset is STOCK:
            self._check_stock_metadata(frame)

        self._check_required_nulls(frame, dataset)
        self._check_duplicate_keys(frame, dataset)
        if dataset is STOCK:
            self._check_cross_status_overlap(frame)
        self._check_finite(frame, dataset)
        return frame

    def _check_calendar_dates(self, frame: pl.DataFrame) -> None:
        for raw in frame["cal_date"].drop_nulls().to_list():
            day = raw.date() if isinstance(raw, datetime) else raw
            if not isinstance(day, date):
                raise MarketDataError("Calendar contains a non-date value")
            if day > self.end:
                raise FutureLeakageError(
                    "Calendar contains a day after the requested batch end"
                )
            if day < self.start:
                raise MarketDataError(
                    "Calendar contains a day before the requested batch start"
                )

    def _check_requested_date(
        self, frame: pl.DataFrame, dataset: Any, requested_day: date
    ) -> None:
        if "trade_date" not in frame.columns:
            raise MarketDataError(
                f"{_relation(dataset)} response does not contain trade_date"
            )
        for raw in frame["trade_date"].drop_nulls().to_list():
            day = raw.date() if isinstance(raw, datetime) else raw
            if not isinstance(day, date):
                raise MarketDataError("Market data contains a non-date value")
            if day > requested_day:
                raise FutureLeakageError(
                    "Source returned a trade date after the requested day"
                )
            if day != requested_day:
                raise MarketDataError(
                    "Source returned a trade date different from the requested day"
                )

    def _check_stock_metadata(self, frame: pl.DataFrame) -> None:
        for list_date, delist_date in frame.select(
            "list_date", "delist_date"
        ).iter_rows():
            if isinstance(list_date, datetime):
                list_date = list_date.date()
            if isinstance(delist_date, datetime):
                delist_date = delist_date.date()
            if list_date is not None and list_date > self.today:
                raise FutureLeakageError(
                    "Stock reference contains a listing date in the future"
                )
            if (
                list_date is not None
                and delist_date is not None
                and list_date > delist_date
            ):
                raise MarketDataError("Stock reference has list_date after delist_date")

    def _remember_stock(self, frame: pl.DataFrame) -> None:
        for ts_code, list_date, delist_date in frame.select(
            "ts_code", "list_date", "delist_date"
        ).iter_rows():
            self._stock_bounds[str(ts_code)] = (list_date, delist_date)

    def _check_bar_listing(self, frame: pl.DataFrame, dataset: Any) -> None:
        if "ts_code" not in frame.columns or "trade_date" not in frame.columns:
            return
        for ts_code, raw_day in frame.select("ts_code", "trade_date").iter_rows():
            if raw_day is None:
                continue
            day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
            bounds = self._stock_bounds.get(str(ts_code))
            if bounds is None:
                continue
            list_date, delist_date = bounds
            if isinstance(list_date, datetime):
                list_date = list_date.date()
            if isinstance(delist_date, datetime):
                delist_date = delist_date.date()
            if isinstance(day, date) and list_date is not None and day < list_date:
                raise FutureLeakageError(
                    f"{_relation(dataset)} contains a bar before its listing date"
                )
            if isinstance(day, date) and delist_date is not None and day > delist_date:
                raise FutureLeakageError(
                    f"{_relation(dataset)} contains a bar after its delisting date"
                )

    def _check_required_nulls(self, frame: pl.DataFrame, dataset: Any) -> None:
        required = [
            name for name in _required_columns(dataset) if name in frame.columns
        ]
        if not required:
            return
        mask = pl.any_horizontal([pl.col(name).is_null() for name in required])
        bad_rows = int(frame.filter(mask).height)
        if bad_rows:
            columns = [name for name in required if int(frame[name].null_count()) > 0]
            raise NullDataError(
                f"{_relation(dataset)} has {bad_rows} row(s) with required nulls",
                details={"columns": columns, "rows": bad_rows},
            )

    def _check_duplicate_keys(self, frame: pl.DataFrame, dataset: Any) -> None:
        keys = [name for name in dataset.key if name in frame.columns]
        if len(keys) != len(dataset.key):
            raise MarketDataError(
                f"{_relation(dataset)} response is missing a business key column"
            )
        duplicated = frame.select(keys).is_duplicated()
        count = int(duplicated.sum())
        if count:
            raise DuplicateDataError(
                f"{_relation(dataset)} has {count} duplicate business key row(s)",
                details={"keys": list(dataset.key), "rows": count},
            )

    def _check_cross_status_overlap(self, frame: pl.DataFrame) -> None:
        codes = {str(code) for code in frame["ts_code"].drop_nulls().to_list()}
        overlap = self._stock_codes & codes
        if overlap:
            raise DuplicateDataError(
                "Stock status classes contain overlapping codes",
                details={"overlap_rows": len(overlap)},
            )
        self._stock_codes.update(codes)

    def _check_finite(self, frame: pl.DataFrame, dataset: Any) -> None:
        numeric = [name for name in _numeric_columns(dataset) if name in frame.columns]
        if not numeric:
            return
        mask = pl.any_horizontal(
            [
                pl.col(name).cast(pl.Float64, strict=False).is_finite().not_()
                for name in numeric
            ]
        )
        if frame.filter(mask).height:
            raise MarketDataError(
                f"{_relation(dataset)} contains nonfinite numeric values",
                details={"columns": numeric},
            )


def _translate_batch_error(exc: BatchError) -> PublicationError:
    """Map collect_market's generic messages to typed, safe categories."""
    message = str(exc).lower()
    if "stock alias" in message or "old stock code" in message:
        return IdentityConflictError(
            "Stock code transition has inconsistent observations", details=exc.details
        )
    if "duplicate" in message or "overlapping" in message:
        return DuplicateDataError("A business key or stock class is duplicated")
    if "missing required" in message:
        return NullDataError("A required market field is null")
    if "nonfinite" in message:
        return MarketDataError("Market data contains nonfinite values")
    if "outside its known listing" in message:
        return FutureLeakageError("A bar falls outside its known listing history")
    if "source row limit" in message:
        return SourceVolumeError("A source response reached its row limit")
    if "range" in message or "finished calendar" in message:
        return RangeError("The requested range is outside the publication contract")
    if "calendar" in message:
        return CalendarError("Exchange calendar does not cover the requested day")
    if "missing columns" in message:
        return MarketDataError("A source response is missing required columns")
    if (
        "no daily bars" in message
        or "no adjustment factor" in message
        or "incomplete or unexpected" in message
    ):
        return NoDataError(
            "Expected market data is missing for an open exchange day",
            details=exc.details,
        )
    return ValidationError("collect_market rejected the batch")


# --------------------------------------------------------------------------- acceptance
@dataclass(frozen=True)
class Acceptance:
    open_days: tuple[date, ...]
    period_kind: str
    tested: dict[str, Any]
    validation: dict[str, Any]


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _qualified(dataset: Any) -> tuple[str, str, str]:
    table = _relation(dataset)
    schema, _, name = table.rpartition(".")
    if not schema:
        schema, name = "main", table
    return schema, name, f"{_quote(schema)}.{_quote(name)}"


def _decimal_parts(dtype: pl.DataType) -> tuple[int, int] | None:
    if type(dtype).__name__ != "Decimal" and not str(dtype).lower().startswith(
        "decimal"
    ):
        return None
    precision = int(getattr(dtype, "precision", 38) or 38)
    scale = int(getattr(dtype, "scale", 0) or 0)
    return min(max(precision, scale), 38), min(max(scale, 0), 38)


def _duckdb_type(dtype: pl.DataType, kind: str) -> str:
    decimal = _decimal_parts(dtype)
    if decimal is not None:
        precision, scale = decimal
        return f"DECIMAL({precision}, {scale})"
    if dtype == pl.Boolean:
        return "BOOLEAN"
    if dtype == pl.Date:
        return "DATE"
    if str(dtype).startswith("Datetime"):
        return "TIMESTAMP"
    if dtype == pl.Float32:
        return "REAL"
    if dtype == pl.Float64:
        return "DOUBLE"
    if dtype in (pl.Int8, pl.Int16, pl.Int32, pl.Int64):
        return "BIGINT"
    if dtype in (pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64):
        return "UBIGINT"
    if dtype in (pl.Utf8, getattr(pl, "String", pl.Utf8)):
        return "VARCHAR"
    lowered = str(dtype).lower()
    if "decimal" in lowered:
        return "DECIMAL(38, 18)"
    if "float" in lowered:
        return "DOUBLE"
    if "int" in lowered or "uint" in lowered:
        return "BIGINT"
    if "bool" in lowered:
        return "BOOLEAN"
    if "date" in lowered and "time" not in lowered:
        return "DATE"
    if "timestamp" in lowered or "datetime" in lowered:
        return "TIMESTAMP"
    if "string" in lowered or "utf8" in lowered or "categorical" in lowered:
        return "VARCHAR"
    kind_lower = kind.lower()
    if "numeric" in kind_lower:
        return "DECIMAL(38, 18)"
    if "double" in kind_lower:
        return "DOUBLE"
    if "int" in kind_lower:
        return "BIGINT"
    if "bool" in kind_lower:
        return "BOOLEAN"
    if "date" in kind_lower and "time" not in kind_lower:
        return "DATE"
    if "timestamp" in kind_lower:
        return "TIMESTAMP"
    return "VARCHAR"


def _full_digest(rows_by_dataset: Mapping[Any, Sequence[Sequence[Any]]]) -> str:
    digest = hashlib.sha256()
    for dataset in DATASETS:
        digest.update(_relation(dataset).encode())
        for row in rows_by_dataset[dataset]:
            digest.update(
                json.dumps(tuple(row), default=str, allow_nan=False).encode("utf-8")
            )
            digest.update(b"\n")
    return digest.hexdigest()


def _key_positions(dataset: Any) -> list[int]:
    names = list(dataset.names)
    return [names.index(key) for key in dataset.key]


def _rows_by_key(
    dataset: Any, rows: Iterable[Sequence[Any]]
) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    positions = _key_positions(dataset)
    mapped: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for row in rows:
        row_tuple = tuple(row)
        key = tuple(row_tuple[index] for index in positions)
        if key in mapped:
            raise DuplicateDataError(
                f"{_relation(dataset)} has duplicate business keys during staging"
            )
        mapped[key] = row_tuple
    return mapped


def _sorted_rows(dataset: Any, rows: Iterable[Sequence[Any]]) -> list[tuple[Any, ...]]:
    positions = _key_positions(dataset)
    return sorted(
        (tuple(row) for row in rows),
        key=lambda row: tuple(row[index] for index in positions),
    )


def _frame(frame: Any, dataset: Any) -> pl.DataFrame:
    if not isinstance(frame, pl.DataFrame):
        raise MarketDataError(
            f"{_relation(dataset)} frame is not an Arrow/Polars frame"
        )
    missing = set(dataset.names) - set(frame.columns)
    if missing:
        raise MarketDataError(
            f"{_relation(dataset)} frame is missing columns",
            details={"columns": sorted(missing)},
        )
    extra = set(frame.columns) - set(dataset.names)
    if extra:
        raise MarketDataError(
            f"{_relation(dataset)} frame has unexpected columns",
            details={"columns": sorted(extra)},
        )
    return frame.select(list(dataset.names))


def _check_frame_contract(frame: pl.DataFrame, dataset: Any) -> None:
    required = [name for name in _required_columns(dataset) if name in frame.columns]
    if required:
        mask = pl.any_horizontal([pl.col(name).is_null() for name in required])
        if frame.filter(mask).height:
            columns = [name for name in required if int(frame[name].null_count()) > 0]
            raise NullDataError(
                f"{_relation(dataset)} has required nulls",
                details={"columns": columns},
            )
    if frame.select(list(dataset.key)).is_duplicated().any():
        raise DuplicateDataError(
            f"{_relation(dataset)} has duplicate business keys",
            details={"keys": list(dataset.key)},
        )
    numeric = [name for name in _numeric_columns(dataset) if name in frame.columns]
    if (
        numeric
        and frame.filter(
            pl.any_horizontal(
                [
                    pl.col(name).cast(pl.Float64, strict=False).is_finite().not_()
                    for name in numeric
                ]
            )
        ).height
    ):
        raise MarketDataError(
            f"{_relation(dataset)} has nonfinite numeric values",
            details={"columns": numeric},
        )


def _suffix_exchange() -> dict[str, str]:
    return {suffix.upper(): exchange for exchange, suffix in EXCHANGES.items()}


def _check_ohlc(frame: pl.DataFrame) -> None:
    fields = [name for name in ("open", "high", "low", "close", "pre_close")]
    present = [name for name in fields if name in frame.columns]
    for name in present:
        values = frame[name].cast(pl.Float64, strict=False)
        if bool(values.is_null().any()) or bool((values <= 0).any()):
            raise MarketDataError(f"OHLC field {name} must be finite and positive")
    if {"high", "low"} <= set(present):
        if frame.filter(pl.col("high") < pl.col("low")).height:
            raise MarketDataError("high is below low")
    if {"high", "open", "close"} <= set(present):
        if frame.filter(
            (pl.col("high") < pl.col("open")) | (pl.col("high") < pl.col("close"))
        ).height:
            raise MarketDataError("high is below open or close")
    if {"low", "open", "close"} <= set(present):
        if frame.filter(
            (pl.col("low") > pl.col("open")) | (pl.col("low") > pl.col("close"))
        ).height:
            raise MarketDataError("low is above open or close")


def _check_nonnegative(frame: pl.DataFrame) -> None:
    for name in ("vol", "amount"):
        if name not in frame.columns:
            continue
        if frame.filter(pl.col(name).cast(pl.Float64, strict=False) < 0).height:
            raise MarketDataError(f"{name} must be nonnegative")


def _check_bar_dates(frame: pl.DataFrame, dataset: Any, start: date, end: date) -> None:
    for raw in frame["trade_date"].drop_nulls().to_list():
        day = raw.date() if isinstance(raw, datetime) else raw
        if not isinstance(day, date):
            raise MarketDataError("Market data contains a non-date trade_date")
        if day > end:
            raise FutureLeakageError(
                f"{_relation(dataset)} contains a future trade date"
            )
        if day < start:
            raise MarketDataError(
                f"{_relation(dataset)} contains a trade date before the range"
            )


def _check_listing_bounds(
    frame: pl.DataFrame,
    dataset: Any,
    bounds: Mapping[str, tuple[date | None, date | None]],
) -> None:
    unknown = 0
    unknown_codes: set[str] = set()
    for ts_code, raw_day in frame.select("ts_code", "trade_date").iter_rows():
        day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
        known = bounds.get(str(ts_code))
        if known is None:
            unknown += 1
            unknown_codes.add(str(ts_code))
            continue
        list_date, delist_date = known
        if isinstance(list_date, datetime):
            list_date = list_date.date()
        if isinstance(delist_date, datetime):
            delist_date = delist_date.date()
        if not isinstance(day, date):
            continue
        if list_date is not None and day < list_date:
            raise FutureLeakageError(
                f"{_relation(dataset)} contains a bar before its listing date"
            )
        if delist_date is not None and day > delist_date:
            raise FutureLeakageError(
                f"{_relation(dataset)} contains a bar after its delisting date"
            )
    if unknown:
        raise MarketDataError(
            f"{_relation(dataset)} contains codes absent from the stock reference",
            details={"rows": unknown, "codes": sorted(unknown_codes)[:20]},
        )


def _preflight_future(
    frames: Mapping[Any, pl.DataFrame], batch: MarketBatch, today: date
) -> None:
    """Reject future dates/listing bounds before null or duplicate rejects."""
    for dataset, date_column in (
        (CALENDAR, "cal_date"),
        (DAILY, "trade_date"),
        (ADJUSTMENT, "trade_date"),
    ):
        frame = frames[dataset]
        if date_column not in frame.columns:
            continue
        for raw in frame[date_column].drop_nulls().to_list():
            day = raw.date() if isinstance(raw, datetime) else raw
            if isinstance(day, date) and day > batch.end:
                raise FutureLeakageError(f"{_relation(dataset)} contains a future date")

    stock = frames[STOCK]
    if not {"ts_code", "list_date", "delist_date"} <= set(stock.columns):
        return
    bounds: dict[str, tuple[date | None, date | None]] = {}
    for ts_code, list_date, delist_date in stock.select(
        "ts_code", "list_date", "delist_date"
    ).iter_rows():
        if isinstance(list_date, datetime):
            list_date = list_date.date()
        if isinstance(delist_date, datetime):
            delist_date = delist_date.date()
        if isinstance(list_date, date) and list_date > today:
            raise FutureLeakageError(
                "Stock reference contains a listing date in the future"
            )
        if isinstance(list_date, date):
            bounds[str(ts_code)] = (
                list_date,
                delist_date if isinstance(delist_date, date) else None,
            )
    for dataset in (DAILY, ADJUSTMENT):
        frame = frames[dataset]
        if not {"ts_code", "trade_date"} <= set(frame.columns):
            continue
        for ts_code, raw_day in frame.select("ts_code", "trade_date").iter_rows():
            day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
            known = bounds.get(str(ts_code))
            if known is None or not isinstance(day, date):
                continue
            list_date, delist_date = known
            if list_date is not None and day < list_date:
                raise FutureLeakageError(
                    f"{_relation(dataset)} contains a bar before its listing date"
                )
            if delist_date is not None and day > delist_date:
                raise FutureLeakageError(
                    f"{_relation(dataset)} contains a bar after its delisting date"
                )


def _check_bars_against_calendar(
    frame: pl.DataFrame,
    dataset: Any,
    open_by_exchange: Mapping[str, set[date]],
) -> set[tuple[date, str]]:
    suffix_map = _suffix_exchange()
    seen: set[tuple[date, str]] = set()
    for ts_code, raw_day in frame.select("ts_code", "trade_date").iter_rows():
        day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
        code = str(ts_code).upper()
        exchange = suffix_map.get(code[-3:])
        if exchange is None:
            raise MarketDataError(
                f"{_relation(dataset)} has a code with an unknown exchange suffix"
            )
        if not isinstance(day, date) or day not in open_by_exchange[exchange]:
            raise MarketDataError(
                f"{_relation(dataset)} has a bar on a closed exchange day"
            )
        seen.add((day, exchange))
    return seen


def _stage_and_verify(
    batch: MarketBatch, frames: Mapping[Any, pl.DataFrame]
) -> tuple[dict[str, Any], dict[str, Any]]:
    batch_digest = batch.digest()
    rows_by_dataset: dict[Any, list[tuple[Any, ...]]] = {}
    staged_counts: dict[str, int] = {}
    decimal_types: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="market-publish-accept-") as temporary:
        acceptance_file = Path(temporary) / "acceptance.duckdb"
        with duckdb.connect(str(acceptance_file)) as database:
            for dataset in DATASETS:
                frame = frames[dataset]
                schema, table_name, qualified = _qualified(dataset)
                if schema != "main":
                    database.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote(schema)}")
                kinds = dict(dataset.columns)
                definitions = ", ".join(
                    f"{_quote(name)} {_duckdb_type(dtype, kinds.get(name, ''))}"
                    for name, dtype in zip(frame.columns, frame.dtypes, strict=True)
                )
                database.execute(f"CREATE TABLE {qualified} ({definitions})")
                if frame.height:
                    # All-null Polars columns have the Null dtype; cast only the
                    # registered staging copy so Arrow/DuckDB can materialize
                    # them as VARCHAR.  Values remain None.
                    null_columns = [
                        name
                        for name, dtype in zip(frame.columns, frame.dtypes, strict=True)
                        if type(dtype).__name__ == "Null"
                    ]
                    staging_frame = (
                        frame.with_columns(
                            [
                                pl.col(name).cast(pl.Utf8).alias(name)
                                for name in null_columns
                            ]
                        )
                        if null_columns
                        else frame
                    )
                    alias = f"incoming_{table_name}"
                    database.register(alias, staging_frame)
                    columns = ", ".join(_quote(name) for name in dataset.names)
                    database.execute(
                        f"INSERT INTO {qualified} ({columns}) "
                        f"SELECT {columns} FROM {alias}"
                    )
                    database.unregister(alias)
                staged_counts[_relation(dataset)] = int(
                    database.execute(f"SELECT count(*) FROM {qualified}").fetchone()[0]
                )
                if staged_counts[_relation(dataset)] != frame.height:
                    raise ValidationError(
                        f"Staged row count for {_relation(dataset)} differs from batch"
                    )
                for name, kind in dataset.columns:
                    if not str(kind).lower().startswith("numeric") or not frame.height:
                        continue
                    actual = database.execute(
                        f"SELECT typeof({_quote(name)}) FROM {qualified} LIMIT 1"
                    ).fetchone()[0]
                    decimal_types[f"{_relation(dataset)}.{name}"] = str(actual)
                    if _decimal_parts(frame.schema[name]) is not None and not str(
                        actual
                    ).upper().startswith("DECIMAL"):
                        raise ValidationError(
                            f"Decimal column {_relation(dataset)}.{name} was not "
                            "preserved in acceptance staging"
                        )

                columns = ", ".join(_quote(name) for name in dataset.names)
                keys = ", ".join(_quote(name) for name in dataset.key)
                staged = database.execute(
                    f"SELECT {columns} FROM {qualified} ORDER BY {keys}"
                ).fetchall()
                batch_rows = list(frame.iter_rows())
                if _rows_by_key(dataset, staged) != _rows_by_key(dataset, batch_rows):
                    raise ValidationError(
                        f"Staged rows for {_relation(dataset)} differ from batch rows"
                    )
                rows_by_dataset[dataset] = staged

    staged_digest = _full_digest(rows_by_dataset)
    sorted_batch_rows = {
        dataset: _sorted_rows(dataset, frames[dataset].iter_rows())
        for dataset in DATASETS
    }
    sorted_batch_digest = _full_digest(sorted_batch_rows)
    tested = {
        "batch_rows": {
            _relation(dataset): frames[dataset].height for dataset in DATASETS
        },
        "staged_rows": staged_counts,
    }
    validation = {
        "isolated_duckdb": True,
        "temporary_file": "acceptance.duckdb",
        "digest": {
            "algorithm": "sha256",
            "batch": batch_digest,
            "staged_business_key_sorted": staged_digest,
            "batch_business_key_sorted": sorted_batch_digest,
            "rows_match": True,
            "digest_matches_batch": staged_digest == batch_digest,
        },
        "decimal_types": decimal_types,
    }
    return tested, validation


def accept_batch(
    batch: MarketBatch, *, today: date | None = None, scope: str = "2010"
) -> Acceptance:
    """Run the complete isolated acceptance gate on exactly one MarketBatch."""
    today = today or _shanghai_today()
    if batch.end < batch.start:
        raise RangeError("Batch end precedes batch start")
    if (batch.end - batch.start).days >= MAX_RANGE_DAYS:
        raise RangeError("Batch range exceeds 31 inclusive calendar days")
    floor, ceiling = market_scope_bounds(scope, today)
    if batch.start < floor or batch.end > ceiling:
        raise RangeError("Publication batch is outside the selected research scope")
    if batch.end >= today:
        raise RangeError("Only Shanghai-finished days are eligible for publication")

    frames = {
        dataset: _frame(batch.frames.get(dataset), dataset) for dataset in DATASETS
    }
    _preflight_future(frames, batch, today)
    for dataset in DATASETS:
        _check_frame_contract(frames[dataset], dataset)

    calendar = frames[CALENDAR]
    expected_days = {
        batch.start + timedelta(days=offset)
        for offset in range((batch.end - batch.start).days + 1)
    }
    open_by_exchange: dict[str, set[date]] = {}
    for exchange in EXCHANGES:
        selected = calendar.filter(pl.col("exchange") == exchange)
        days = {
            raw.date() if isinstance(raw, datetime) else raw
            for raw in selected["cal_date"].to_list()
        }
        open_by_exchange[exchange] = {
            raw.date() if isinstance(raw, datetime) else raw
            for raw in selected.filter(
                pl.col("is_open").cast(pl.Boolean, strict=False)
            )["cal_date"].to_list()
        }
        if days != expected_days:
            missing = expected_days - days
            extra = days - expected_days
            if any(isinstance(day, date) and day > batch.end for day in extra):
                raise FutureLeakageError(f"{exchange} calendar contains a future day")
            raise CalendarError(
                f"{exchange} calendar does not exactly cover the requested range",
                details={"missing": len(missing), "extra": len(extra)},
            )
    open_days = tuple(sorted(set().union(*open_by_exchange.values())))

    stock = frames[STOCK]
    if stock.is_empty():
        raise NoDataError("Stock reference snapshot is empty")
    if not set(stock["list_status"].unique().to_list()) <= {"L", "D", "P"}:
        raise MarketDataError("Stock reference has an unknown list_status")
    if not set(stock["exchange"].unique().to_list()) <= set(EXCHANGES):
        raise MarketDataError("Stock reference has an unknown exchange")
    bounds: dict[str, tuple[date | None, date | None]] = {}
    for ts_code, list_date, delist_date in stock.select(
        "ts_code", "list_date", "delist_date"
    ).iter_rows():
        if isinstance(list_date, datetime):
            list_date = list_date.date()
        if isinstance(delist_date, datetime):
            delist_date = delist_date.date()
        if list_date is None:
            raise NullDataError("Stock reference has a null listing date")
        if delist_date is not None and list_date > delist_date:
            raise MarketDataError("Stock reference has list_date after delist_date")
        bounds[str(ts_code)] = (list_date, delist_date)

    daily = frames[DAILY]
    adjustments = frames[ADJUSTMENT]
    if (
        scope == RECENT_SCOPE
        and HISTORICAL_STOCK_CODE not in bounds
        and REPLACEMENT_STOCK_CODE in bounds
    ):
        # The issuer retained the same security at the code change. Keep the
        # source reference table intact and bound the historical trading key.
        listed, _ = bounds[REPLACEMENT_STOCK_CODE]
        bounds[HISTORICAL_STOCK_CODE] = (
            listed,
            STOCK_CODE_CHANGE_DATE - timedelta(days=1),
        )
    _check_bar_dates(daily, DAILY, batch.start, batch.end)
    _check_bar_dates(adjustments, ADJUSTMENT, batch.start, batch.end)
    if not open_days:
        if not daily.is_empty() or not adjustments.is_empty():
            raise MarketDataError("Bars exist on a day with no open exchange")
        period_kind = "FULL_HOLIDAY"
        seen: set[tuple[date, str]] = set()
    else:
        if daily.is_empty():
            raise NoDataError("Every open day is empty in stock_daily")
        period_kind = "TRADING"
        _check_ohlc(daily)
        _check_nonnegative(daily)
        _check_listing_bounds(daily, DAILY, bounds)
        seen = _check_bars_against_calendar(daily, DAILY, open_by_exchange)
        _check_listing_bounds(adjustments, ADJUSTMENT, bounds)
        _check_bars_against_calendar(adjustments, ADJUSTMENT, open_by_exchange)
        if "adj_factor" in adjustments.columns:
            factors = adjustments["adj_factor"].cast(pl.Float64, strict=False)
            if bool(((factors <= 0) | factors.is_null()).any()):
                raise MarketDataError("adj_factor must be finite and positive")

    for day in open_days:
        for exchange in EXCHANGES:
            if day in open_by_exchange[exchange] and (day, exchange) not in seen:
                raise NoDataError(
                    f"Open exchange {exchange} has no daily bars on {day.isoformat()}"
                )

    daily_keys = set(daily.select(list(DAILY.key)).iter_rows())
    adjustment_keys = set(adjustments.select(list(ADJUSTMENT.key)).iter_rows())
    missing_adjustments = daily_keys - adjustment_keys
    orphan_adjustments = adjustment_keys - daily_keys
    if missing_adjustments:
        raise NoDataError(
            "Some daily bars have no adjustment factor",
            details={"rows": len(missing_adjustments)},
        )
    if orphan_adjustments:
        raise MarketDataError(
            "Some adjustment factors have no daily bar",
            details={"rows": len(orphan_adjustments)},
        )

    tested, validation = _stage_and_verify(batch, frames)
    tested.update(
        {
            "open_days": len(open_days),
            "closed_days": len(expected_days) - len(open_days),
            "exchange_open_days": {
                exchange: len(open_by_exchange[exchange]) for exchange in EXCHANGES
            },
            "daily_keys": len(daily_keys),
            "adjustment_keys": len(adjustment_keys),
        }
    )
    validation.update(
        {
            "period_kind": period_kind,
            "required_nulls_checked": True,
            "business_keys_checked": True,
            "nullable_schema_fields_allowed": True,
            "listing_bounds_checked": True,
            "bars_adj_anti_join_checked": True,
            "ohlc_finite_positive": True,
            "volume_amount_nonnegative": True,
        }
    )
    return Acceptance(
        open_days=open_days,
        period_kind=period_kind,
        tested=tested,
        validation=validation,
    )


# --------------------------------------------------------------------------- lineage
def _historical_snapshot(batch: MarketBatch) -> bool:
    observed = batch.observed_at
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    return observed.astimezone(SHANGHAI).date() > batch.end


def _lineage(batch: MarketBatch, *, strict: bool) -> dict[str, Any]:
    historical = _historical_snapshot(batch)
    return {
        "status": (
            "RETROSPECTIVE_SOURCE_SNAPSHOT"
            if historical
            else "SAME_DAY_SOURCE_SNAPSHOT"
        ),
        "historical_snapshot": historical,
        "historical_source_snapshot": historical,
        "classification": "RETROSPECTIVE_SOURCE_SNAPSHOT",
        "strict_pit": strict,
        "strict_pit_provable": False,
        "decision_cutoff": batch.end.isoformat(),
        "source_observed_at": batch.observed_at.isoformat(),
        **(
            {
                "stock_code_reconciliation": {
                    "historical_code": HISTORICAL_STOCK_CODE,
                    "replacement_code": REPLACEMENT_STOCK_CODE,
                    "effective_date": STOCK_CODE_CHANGE_DATE.isoformat(),
                    "notice": STOCK_CODE_CHANGE_NOTICE,
                    "trade_dates": [
                        day.isoformat() for day in batch.resolved_alias_days
                    ],
                }
            }
            if batch.resolved_alias_days
            else {}
        ),
        "retrospective_fields": [
            "stock_reference.list_date",
            "stock_reference.delist_date",
            "stock_reference.list_status",
            "adjustment.adj_factor",
        ],
        "caveat": FUTURE_LINEAGE_CAVEAT,
    }


# --------------------------------------------------------------------------- publishing
def _publication_counts(value: Any) -> dict[str, int]:
    if hasattr(value, "obj"):
        value = value.obj
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise PublicationVerificationError(
                "Publication counts are unreadable",
                details={"state": "committed_unknown"},
            ) from exc
    if not isinstance(value, Mapping):
        raise PublicationVerificationError(
            "Publication counts have an unexpected shape",
            details={"state": "committed_unknown"},
        )
    return {str(key): int(count) for key, count in value.items()}


def _verify_publication(
    connection: Any,
    *,
    batch: MarketBatch,
    version: int,
    inserted: Mapping[str, int],
) -> dict[str, int]:
    row = connection.execute(
        f"SELECT version_id, start_date, end_date, content_sha256, counts "
        f"FROM {_relation(PUBLICATION)} WHERE version_id = %s",
        (version,),
    ).fetchone()
    if row is None:
        raise PublicationVerificationError(
            "Publication row is missing after commit",
            details={"state": "committed_unknown", "version": version},
        )
    if isinstance(row, Mapping):
        row_version = row["version_id"]
        row_start = row["start_date"]
        row_end = row["end_date"]
        row_digest = row["content_sha256"]
        row_counts = row["counts"]
    else:
        row_version, row_start, row_end, row_digest, row_counts = row
    if int(row_version) != int(version):
        raise PublicationVerificationError(
            "Read-back publication version differs",
            details={"state": "committed_unknown", "version": version},
        )
    if any(inserted.values()) and (
        _normalise_date(row_start) != batch.start
        or _normalise_date(row_end) != batch.end
        or str(row_digest) != batch.digest()
    ):
        raise PublicationVerificationError(
            "Read-back publication identity differs from the accepted batch",
            details={"state": "committed_unknown", "version": version},
        )
    actual_counts = _publication_counts(row_counts)
    if any(inserted.values()):
        if actual_counts != dict(inserted):
            raise PublicationVerificationError(
                "Read-back publication counts differ from inserted counts",
                details={"state": "committed_unknown", "version": version},
            )
        for dataset in DATASETS:
            count = connection.execute(
                f"SELECT count(*) FROM {dataset.table} WHERE version_id = %s",
                (version,),
            ).fetchone()[0]
            if count != inserted[dataset.table]:
                raise PublicationVerificationError(
                    "Stored rows differ from the publication counts",
                    details={"version": version, "dataset": dataset.table},
                )
    else:
        # A no-op may return the previous latest publication, even if it was
        # created for another date window. Verify candidate content, not its header.
        for dataset in DATASETS:
            columns = ", ".join(dataset.names)
            if dataset == STOCK:
                query = (
                    f"SELECT DISTINCT ON (ts_code) {columns} FROM {dataset.table} "
                    "WHERE version_id <= %s ORDER BY ts_code, version_id DESC"
                )
                params = (version,)
            else:
                day = "cal_date" if dataset == CALENDAR else "trade_date"
                query = (
                    f"SELECT {columns} FROM {dataset.table} WHERE version_id <= %s "
                    f"AND {day} BETWEEN %s AND %s"
                )
                params = (version, batch.start, batch.end)
            stored = set(connection.execute(query, params).fetchall())
            if any(
                values not in stored for values in batch.frames[dataset].iter_rows()
            ):
                raise PublicationVerificationError(
                    "Existing published rows differ from the accepted candidate",
                    details={
                        "state": "no_change_unverified",
                        "version": version,
                        "dataset": dataset.table,
                    },
                )
    return actual_counts


# --------------------------------------------------------------------------- execution
def _validate_explicit_range(config: RunConfig, *, today: date) -> None:
    floor, ceiling = market_scope_bounds(config.scope, today)
    if (config.start is None) != (config.end is None):
        raise UsageError("--start and --end must be provided together")
    if config.start is None or config.end is None:
        return
    if config.start > config.end:
        raise RangeError("--start must not be after --end")
    if (config.end - config.start).days >= MAX_RANGE_DAYS:
        raise RangeError("Choose an inclusive range of one to 31 calendar days")
    if config.start < floor or config.end > ceiling:
        raise RangeError("Explicit bounds must lie within the selected research scope")
    if config.end >= today:
        raise RangeError("Only Shanghai-finished days are eligible for publication")


def execute(config: RunConfig, report: ReportState) -> None:
    # Dataset selection is rejected before any environment, PG, source or
    # DuckDB I/O.
    if config.dataset not in SUPPORTED_DATASETS:
        raise UnsupportedDatasetError(
            "Only the price-volume dataset is implemented; "
            "fundamental/macro/capital-flow/alternative/factor are unsupported",
            details={
                "requested": config.dataset,
                "supported": sorted(SUPPORTED_DATASETS),
                "known_unsupported": list(KNOWN_UNSUPPORTED_DATASETS),
            },
        )

    if config.env_file is not None and not config.env_file.is_file():
        raise UsageError("The requested --env-file is not a file")

    today = _shanghai_today()
    _validate_explicit_range(config, today=today)
    floor, ceiling = market_scope_bounds(config.scope, today)
    recent = config.scope == RECENT_SCOPE
    report.mode = config.mode
    report.start = config.start
    report.end = config.end

    environment = postgres_environment(config.env_file or DEFAULT_ENV_FILE)
    with connect_postgres("READER", environment) as reader, reader.transaction():
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        coverage_start = config.start or floor
        coverage_end = config.end or ceiling
        coverage = read_coverage(reader, coverage_start, coverage_end)
        report.coverage = coverage.summary(coverage_start, coverage_end)
        resolution = resolve_range(config, coverage, today=today)
        if config.mode == "auto":
            report.start = resolution.start
            report.end = resolution.end
        report.coverage.update(
            {
                "resolved_start": resolution.start.isoformat(),
                "resolved_end": resolution.end.isoformat(),
                "fully_covered": resolution.kind == "up_to_date",
                "reason": resolution.reason,
            }
        )
        if resolution.kind == "up_to_date":
            report.status = "UP_TO_DATE"
            return
        start, end = resolution.start, resolution.end

    # A source is constructed only after the READER watermark check has
    # established that work remains.
    logging.getLogger("data_pipeline.tushare").disabled = True
    source = TushareSource(token=environment.get("TUSHARE_TOKEN"))
    proxy = ValidatingSource(
        source, start=start, end=end, today=today, defer_listing_check=recent
    )
    try:
        batch = (
            collect_market(proxy, start, end, reconcile_stock_code=True)
            if recent
            else collect_market(proxy, start, end)
        )
    except BatchError as exc:
        raise _translate_batch_error(exc) from exc
    finally:
        report.source_calls = proxy.calls
    if batch.start != start or batch.end != end:
        raise MarketDataError("Collected batch bounds differ from the resolved range")
    if batch.end >= today:
        raise RangeError("Collected batch contains a day that is not finished")

    acceptance = accept_batch(batch, today=today, scope=config.scope)
    report.tested = acceptance.tested
    report.validation = acceptance.validation
    report.lineage = _lineage(batch, strict=config.strict_pit)

    if config.strict_pit:
        raise PITNotProvableError(
            "Strict PIT cannot be proven for the historical Tushare source snapshot",
            details={
                "decision_cutoff": batch.end.isoformat(),
                "source_observed_at": batch.observed_at.isoformat(),
                "lineage": "RETROSPECTIVE_SOURCE_SNAPSHOT",
            },
        )

    if acceptance.period_kind == "FULL_HOLIDAY":
        report.status = "NO_TRADING_DAYS"
        report.publication["state"] = "not_attempted"
        return

    if not config.publish:
        report.status = "VALIDATED"
        return

    # Explicit authorization has now been combined with a successful isolated
    # acceptance.  Only this branch opens a WRITER role.
    report.writer_used = True
    try:
        with connect_postgres("WRITER", environment) as writer:
            try:
                result = publish_market(writer, batch)
            except BatchError as exc:
                report.publication["state"] = "not_committed"
                raise PublishError(
                    "PostgreSQL publication was rejected by the production contract"
                ) from exc
            except Exception as exc:
                report.publication["state"] = "unknown"
                raise PublishError(
                    "PostgreSQL publication failed; committed state is unknown",
                    details={"state": "unknown"},
                ) from exc
            if result is None or len(result) != 2:
                report.publication["state"] = "unknown"
                raise PublicationVerificationError(
                    "Publication returned no verified version/count result",
                    details={"state": "unknown"},
                )
            version, counts = result
            inserted = {str(key): int(value) for key, value in counts.items()}
            inserted_total = sum(inserted.values())
            report.publication.update(
                {
                    "state": "committed_pending_verification",
                    "version": int(version),
                    "inserted": inserted,
                    "inserted_total": inserted_total,
                    "idempotent": inserted_total == 0,
                }
            )
            try:
                publication_counts = _verify_publication(
                    writer,
                    batch=batch,
                    version=int(version),
                    inserted=inserted,
                )
            except PublicationVerificationError:
                report.publication["state"] = "committed_unknown"
                raise
            except Exception as exc:
                report.publication["state"] = "committed_unknown"
                raise PublicationVerificationError(
                    "Publication committed but read-back verification failed",
                    details={"state": "committed_unknown", "version": int(version)},
                ) from exc
            report.publication.update(
                {
                    "state": "verified" if inserted_total else "verified_no_change",
                    "verified_counts": publication_counts,
                }
            )
    except PublicationError:
        raise
    except Exception as exc:
        report.publication["state"] = "unknown"
        raise PublishError(
            "PostgreSQL writer operation failed; committed state is unknown",
            details={"state": "unknown"},
        ) from exc
    report.status = "PUBLISHED" if inserted_total else "NO_CHANGES"


def main(argv: list[str] | None = None) -> int:
    report = ReportState(dataset="unknown")
    try:
        args = parser().parse_args(argv)
        report.dataset = args.dataset
        report.publish_requested = bool(args.publish)
        report.strict_pit = bool(args.strict_pit)
        config = RunConfig(
            dataset=args.dataset,
            start=args.start,
            end=args.end,
            publish=bool(args.publish),
            strict_pit=bool(args.strict_pit),
            env_file=args.env_file,
            scope=args.scope,
        )
        execute(config, report)
    except PublicationError as exc:
        _apply_error(report, exc)
        _emit(report.as_dict())
        return exc.exit_code
    except Exception as exc:
        _apply_error(report, exc)
        _emit(report.as_dict())
        return EXIT_ERROR
    _emit(report.as_dict())
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
