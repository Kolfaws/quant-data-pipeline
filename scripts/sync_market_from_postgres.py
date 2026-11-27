#!/usr/bin/env python3
"""Synchronize one fixed PostgreSQL publication into the local DuckDB market DB.

The default ``append`` mode only inserts missing business keys and never
refreshes existing rows.  ``override`` rewrites an explicitly requested range
after taking a full ``COPY FROM DATABASE`` backup.  Range-less dimensions are
never deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import string
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from uuid import uuid4

import duckdb
import pyarrow.parquet as pq
from psycopg import Connection, Error as PostgresError
from quant_schema import constants as names
from quant_schema.postgres_ddl import ADJUSTMENT, CALENDAR, DAILY, PUBLICATION

from data_pipeline.db import ConfigError
from data_pipeline.guards import (
    RESEARCH_LAST_DATE,
    enforce_research_2010_gate,
    require_market_db_path,
)
from data_pipeline.postgres_connection import connect_postgres, postgres_environment
from data_pipeline.postgres_market import EXCHANGES, BatchError
from data_pipeline.postgres_research import ARROW_TYPES, EXPORTS, export_research
from init_market_db import SchemaError, verify_schema

__all__ = ["SyncError", "sync_market"]

#: The export is a historical source snapshot; adjustment factors are not
#: strict point-in-time membership.
SAFE_VISIBILITY = "historical_source_snapshot_not_strict_pit"
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
RESEARCH_FIRST_DATE = RESEARCH_LAST_DATE.replace(month=1, day=1)
_MODES = frozenset(("append", "override"))
_SYNC_TABLES = frozenset(EXPORTS)
_META_TABLES = frozenset((names.META_SCHEMA_VERSION,))
_BACKUP_ALIAS = "sync_market_backup"


class SyncError(RuntimeError):
    """Safe failure for the sync contract.

    ``str(exc)`` is only the stable code; ``details`` contains counts and
    table names, never paths, credentials, or driver messages.
    """

    def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.details = dict(details or {})
        self.stage = "postgresql"
        self.source: dict[str, Any] | None = None


@dataclass(frozen=True)
class _Plan:
    table: str
    dataset: Any
    date_column: str | None
    inserted: int
    unchanged: int
    local_only: int
    conflicts: int


# ---------------------------------------------------------------------------
# Argument / target guards
# ---------------------------------------------------------------------------
def _as_date(value: date | datetime | str | None, *, name: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            raise SyncError("CONFIG_ERROR") from None
    raise SyncError("CONFIG_ERROR")


def _normalise_mode(mode: str) -> str:
    normalised = str(mode).strip().lower()
    if normalised not in _MODES:
        raise SyncError("CONFIG_ERROR")
    return normalised


def _same_file(left: Path, right: Path) -> bool:
    """True for equal paths, symlinks, and hard links; never creates files."""
    try:
        if os.path.normcase(str(left.resolve())) == os.path.normcase(
            str(right.resolve())
        ):
            return True
    except OSError:
        pass
    try:
        left_stat = os.stat(left)
        right_stat = os.stat(right)
    except OSError:
        return False
    if not left_stat.st_ino or not right_stat.st_ino:
        return False
    return (left_stat.st_dev, left_stat.st_ino) == (
        right_stat.st_dev,
        right_stat.st_ino,
    )


def _resolve_target(env: str) -> Path:
    if env not in ("test", "prod"):
        raise SyncError("CONFIG_ERROR")
    try:
        target = require_market_db_path(env=env)
    except ConfigError:
        raise SyncError("CONFIG_ERROR") from None

    other_env = "prod" if env == "test" else "test"
    try:
        other = require_market_db_path(env=other_env)
    except ConfigError:
        other = None
    if other is not None and _same_file(target, other):
        raise SyncError("CONFIG_ERROR")

    # Never let DuckDB create a new target file.
    if not target.exists() or not target.is_file():
        raise SyncError("CONFIG_ERROR")
    return target


def _enforce_gate(target: Path, end: date) -> None:
    try:
        enforce_research_2010_gate(target, end)
    except (ConfigError, TypeError, ValueError):
        raise SyncError("CONFIG_ERROR") from None


# ---------------------------------------------------------------------------
# PostgreSQL extraction
# ---------------------------------------------------------------------------
@contextmanager
def _pg_connection(env_file: Path | None) -> Iterator[Connection[Any]]:
    try:
        if env_file is not None and not env_file.is_file():
            raise SyncError("CONFIG_ERROR")
        environment = postgres_environment(env_file or DEFAULT_ENV_FILE)
        with connect_postgres("READER", environment) as connection:
            yield connection
    except (ConfigError, OSError, UnicodeError):
        raise SyncError("CONFIG_ERROR") from None
    except PostgresError:
        raise SyncError("DATABASE_ERROR") from None


def _publication_scope(connection: Any, version: int | None) -> tuple[int, date, date]:
    """Resolve one fixed version and the common SSE/SZSE calendar interval."""
    if version is None:
        publication_sql = (
            f"SELECT version_id FROM {PUBLICATION} "
            "WHERE source='tushare' AND start_date<=%s AND end_date>=%s "
            "ORDER BY version_id DESC LIMIT 1"
        )
        publication_params: tuple[Any, ...] = (RESEARCH_LAST_DATE, RESEARCH_FIRST_DATE)
    else:
        publication_sql = (
            f"SELECT version_id FROM {PUBLICATION} "
            "WHERE version_id = %s ORDER BY version_id DESC LIMIT 1"
        )
        publication_params = (version,)

    try:
        with connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            row = connection.execute(publication_sql, publication_params).fetchone()
            if row is None:
                raise SyncError("NO_PUBLICATION")
            resolved = int(row[0])
            coverage = connection.execute(
                f"SELECT exchange, min(cal_date), max(cal_date) "
                f"FROM {CALENDAR.table} "
                "WHERE version_id <= %s AND exchange = ANY(%s) "
                "AND cal_date BETWEEN %s AND %s GROUP BY exchange",
                (resolved, list(EXCHANGES), RESEARCH_FIRST_DATE, RESEARCH_LAST_DATE),
            ).fetchall()
    except SyncError:
        raise
    except PostgresError:
        raise SyncError("DATABASE_ERROR") from None

    ranges: dict[str, tuple[date, date]] = {}
    for exchange, first, last in coverage:
        if first is None or last is None:
            continue
        ranges[str(exchange)] = (
            _as_date(first, name="start") or RESEARCH_LAST_DATE,
            _as_date(last, name="end") or RESEARCH_LAST_DATE,
        )
    if not set(EXCHANGES).issubset(ranges):
        raise SyncError("RANGE_ALIGNMENT")
    start = max(ranges[exchange][0] for exchange in EXCHANGES)
    end = min(ranges[exchange][1] for exchange in EXCHANGES)
    if start > end:
        raise SyncError("RANGE_ALIGNMENT")
    return resolved, start, end


def _raise_extraction_error(exc: Exception) -> None:
    message = str(exc).lower()
    if "no bars" in message:
        raise SyncError("SNAPSHOT_CORRUPT") from None
    if "version" in message and ("exist" in message or "publication" in message):
        raise SyncError("NO_PUBLICATION") from None
    if any(word in message for word in ("schema", "unversioned")):
        raise SyncError("SCHEMA_UNAVAILABLE") from None
    if any(word in message for word in ("range", "calendar", "cover", "codes")):
        raise SyncError("RANGE_ALIGNMENT") from None
    raise SyncError("SNAPSHOT_CORRUPT") from None


def _extract(
    env_file: Path | None,
    start: date | None,
    end: date | None,
    version: int | None,
    target: Path,
    directory: Path,
) -> tuple[int, date, date, dict[str, Any]]:
    snapshot = directory / "snapshot"
    with _pg_connection(env_file) as connection:
        if start is None or end is None:
            version, derived_start, derived_end = _publication_scope(
                connection, version
            )
            start, end = derived_start, derived_end
            _enforce_gate(target, end)
        elif version is None:
            version, _, _ = _publication_scope(connection, None)
        try:
            export_research(
                connection,
                snapshot,
                start=start,
                end=end,
                codes=[],
                version=version,
            )
        except SyncError:
            raise
        except BatchError as exc:
            _raise_extraction_error(exc)
        except PostgresError:
            raise SyncError("DATABASE_ERROR") from None

    manifest = _load_manifest(snapshot, version, start, end)
    return int(manifest["publication_version"]), start, end, manifest


# ---------------------------------------------------------------------------
# Manifest / snapshot validation
# ---------------------------------------------------------------------------
def _corrupt(table: str | None = None) -> SyncError:
    return SyncError("SNAPSHOT_CORRUPT", {table: 1} if table else {})


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in string.hexdigits for character in value)
    )


def _load_manifest(
    snapshot: Path,
    expected_version: int | None,
    start: date,
    end: date,
) -> dict[str, Any]:
    manifest_path = snapshot / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        raise _corrupt() from None
    if not isinstance(manifest, dict):
        raise _corrupt()

    version = manifest.get("publication_version")
    if type(version) is not int or version < 1:
        raise _corrupt()
    if expected_version is not None and version != expected_version:
        raise _corrupt()
    if manifest.get("start") != start.isoformat():
        raise _corrupt()
    if manifest.get("end") != end.isoformat():
        raise _corrupt()

    if manifest.get("visibility") != SAFE_VISIBILITY:
        raise _corrupt()

    files = manifest.get("files")
    if not isinstance(files, dict):
        raise _corrupt()
    expected_files = {f"{table}.parquet" for table in EXPORTS}
    if set(files) != expected_files:
        raise _corrupt()

    for table, dataset in EXPORTS.items():
        filename = f"{table}.parquet"
        info = files.get(filename)
        if not isinstance(info, dict):
            raise _corrupt(table)
        rows = info.get("rows")
        digest = info.get("sha256")
        if type(rows) is not int or rows < 0:
            raise _corrupt(table)
        if not _is_sha256(digest):
            raise _corrupt(table)

        path = snapshot / filename
        if not path.is_file():
            raise _corrupt(table)
        try:
            with path.open("rb") as file:
                actual = hashlib.file_digest(file, "sha256").hexdigest()
            if actual.lower() != digest.lower():
                raise _corrupt(table)
            with pq.ParquetFile(path) as parquet:
                parquet_rows = parquet.metadata.num_rows
                columns = {field.name: field.type for field in parquet.schema_arrow}
        except (OSError, ValueError):
            raise _corrupt(table) from None
        expected = {
            name: ARROW_TYPES[kind.removesuffix(" NOT NULL")]
            for name, kind in dataset.columns
        }
        if parquet_rows != rows or columns != expected:
            raise _corrupt(table)
    return manifest


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _parquet_path(snapshot: Path, table: str) -> str:
    return str(snapshot / f"{table}.parquet")


def _date_column(dataset: Any) -> str | None:
    for candidate in ("cal_date", "trade_date"):
        if candidate in dataset.names:
            return candidate
    return None


def _export_table(dataset: Any) -> str:
    for table, candidate in EXPORTS.items():
        if candidate is dataset or candidate.table == dataset.table:
            return table
    raise SyncError("SCHEMA_UNAVAILABLE")


def _scalar(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> int:
    row = con.execute(sql, params).fetchone()
    if row is None:
        raise _corrupt()
    return int(row[0])


def _validate_parquet_shape(
    con: duckdb.DuckDBPyConnection,
    table: str,
    dataset: Any,
    path: str,
    start: date,
    end: date,
) -> None:
    keys = list(dataset.key)
    if not keys:
        raise _corrupt(table)
    selected = ", ".join(_quote(key) for key in keys)
    duplicates = _scalar(
        con,
        f"SELECT count(*) FROM (SELECT {selected} FROM read_parquet(?) "
        f"GROUP BY {selected} HAVING count(*) > 1) duplicate_keys",
        [path],
    )
    if duplicates:
        raise SyncError("DUPLICATE_KEY", {table: duplicates})

    required = [name for name, kind in dataset.columns if "NOT NULL" in kind]
    if required:
        missing = " OR ".join(f"{_quote(name)} IS NULL" for name in required)
        nulls = _scalar(
            con,
            f"SELECT count(*) FROM read_parquet(?) WHERE {missing}",
            [path],
        )
        if nulls:
            raise SyncError("SOURCE_NULL", {table: nulls})

    if "ts_code" in dataset.names:
        blanks = _scalar(
            con,
            "SELECT count(*) FROM read_parquet(?) "
            "WHERE ts_code IS NULL OR length(trim(ts_code)) = 0",
            [path],
        )
        if blanks:
            raise _corrupt(table)

    date_column = _date_column(dataset)
    if date_column is not None:
        outside = _scalar(
            con,
            f"SELECT count(*) FROM read_parquet(?) "
            f"WHERE {_quote(date_column)} < ? OR {_quote(date_column)} > ?",
            [path, start, end],
        )
        if outside:
            raise _corrupt(table)


def _validate_scope(
    con: duckdb.DuckDBPyConnection,
    snapshot: Path,
    start: date,
    end: date,
) -> None:
    exchanges = list(dict.fromkeys(EXCHANGES))
    if not exchanges:
        raise SyncError("CONFIG_ERROR")

    for table, dataset in EXPORTS.items():
        _validate_parquet_shape(
            con,
            table,
            dataset,
            _parquet_path(snapshot, table),
            start,
            end,
        )

    calendar_table = _export_table(CALENDAR)
    daily_table = _export_table(DAILY)
    adjustment_table = _export_table(ADJUSTMENT)
    calendar_path = _parquet_path(snapshot, calendar_table)
    expected_days = (end - start).days + 1
    open_days: dict[str, set[Any]] = {}
    for exchange in exchanges:
        row = con.execute(
            "SELECT count(*), count(*) FILTER (WHERE is_open) "
            "FROM read_parquet(?) WHERE exchange = ? "
            "AND cal_date BETWEEN ? AND ?",
            [calendar_path, exchange, start, end],
        ).fetchone()
        if row is None:
            raise _corrupt(calendar_table)
        if int(row[0]) != expected_days:
            raise SyncError("CALENDAR_MISMATCH")
        open_days[exchange] = {
            item[0]
            for item in con.execute(
                "SELECT cal_date FROM read_parquet(?) "
                "WHERE exchange = ? AND cal_date BETWEEN ? AND ? AND is_open",
                [calendar_path, exchange, start, end],
            ).fetchall()
        }

    base_days = open_days[exchanges[0]]
    for exchange in exchanges[1:]:
        if open_days[exchange] != base_days:
            raise _corrupt(calendar_table)

    daily_path = _parquet_path(snapshot, daily_table)
    adjustment_path = _parquet_path(snapshot, adjustment_table)
    bars_days = {
        row[0]
        for row in con.execute(
            "SELECT DISTINCT trade_date FROM read_parquet(?)", [daily_path]
        ).fetchall()
    }
    if bars_days != base_days:
        raise SyncError(
            "RANGE_ALIGNMENT",
            {
                "open_days_without_bars": len(base_days - bars_days),
                "bar_days_outside_calendar": len(bars_days - base_days),
            },
        )
    for left, right in (
        (daily_path, adjustment_path),
        (adjustment_path, daily_path),
    ):
        difference = _scalar(
            con,
            "SELECT count(*) FROM ("
            "SELECT ts_code, trade_date FROM read_parquet(?) "
            "EXCEPT "
            "SELECT ts_code, trade_date FROM read_parquet(?)) unmatched",
            [left, right],
        )
        if difference:
            raise SyncError("RANGE_ALIGNMENT", {"unpaired_keys": difference})

    open_calendar_sql = (
        "SELECT 1 FROM read_parquet(?) "
        "WHERE exchange = ? AND cal_date = src.trade_date AND is_open"
    )
    for table in (daily_table, adjustment_table):
        path = _parquet_path(snapshot, table)
        off_calendar = _scalar(
            con,
            "SELECT count(*) FROM read_parquet(?) src "
            "WHERE src.trade_date BETWEEN ? AND ? AND NOT EXISTS ("
            f"{open_calendar_sql})",
            [path, start, end, calendar_path, exchanges[0]],
        )
        if off_calendar:
            raise _corrupt(table)


# ---------------------------------------------------------------------------
# Local DuckDB planning / writes
# ---------------------------------------------------------------------------
def _open_duckdb(target: Path, *, read_only: bool) -> duckdb.DuckDBPyConnection:
    try:
        return duckdb.connect(str(target), read_only=read_only)
    except Exception as exc:
        if _is_busy(exc):
            raise SyncError("DUCKDB_BUSY") from None
        raise SyncError("SCHEMA_UNAVAILABLE") from None


def _is_busy(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(
        word in message
        for word in ("lock", "busy", "conflict", "different configuration")
    )


def _verify_target(con: duckdb.DuckDBPyConnection) -> None:
    try:
        verify_schema(con)
    except (SchemaError, duckdb.Error) as exc:
        if _is_busy(exc):
            raise SyncError("DUCKDB_BUSY") from None
        raise SyncError("SCHEMA_UNAVAILABLE") from None
    except Exception:
        raise SyncError("SCHEMA_UNAVAILABLE") from None


def _source_rows(manifest: dict[str, Any], table: str) -> int:
    return int(manifest["files"][f"{table}.parquet"]["rows"])


def _plan_table(
    con: duckdb.DuckDBPyConnection,
    table: str,
    dataset: Any,
    path: str,
    source_rows: int,
    start: date,
    end: date,
) -> _Plan:
    columns = list(dataset.names)
    keys = list(dataset.key)
    date_column = _date_column(dataset)
    if date_column is None:
        local_where = ""
        local_params: list[Any] = []
    else:
        local_where = f"WHERE l.{_quote(date_column)} BETWEEN ? AND ?"
        local_params = [start, end]

    local_count = _scalar(
        con,
        f"SELECT count(*) FROM {_quote(table)} l {local_where}",
        local_params,
    )
    match = " AND ".join(
        f"l.{_quote(key)} IS NOT DISTINCT FROM s.{_quote(key)}" for key in keys
    )
    differences = [
        f"l.{_quote(column)} IS DISTINCT FROM s.{_quote(column)}"
        for column in columns
        if column not in keys
    ]
    difference = " OR ".join(differences) or "FALSE"

    join_where = ""
    params: list[Any] = [path]
    if date_column is not None:
        join_where = f"WHERE l.{_quote(date_column)} BETWEEN ? AND ?"
        params.extend((start, end))
    row = con.execute(
        "SELECT count(*), "
        f"count(*) FILTER (WHERE NOT ({difference})), "
        f"count(*) FILTER (WHERE {difference}) "
        f"FROM read_parquet(?) s JOIN {_quote(table)} l ON {match} "
        f"{join_where}",
        params,
    ).fetchone()
    if row is None:
        raise SyncError("SCHEMA_UNAVAILABLE")
    matched, unchanged, conflicts = (int(value) for value in row)
    inserted = source_rows - matched
    local_only = local_count - matched
    if inserted < 0 or local_only < 0 or matched > source_rows or matched > local_count:
        raise SyncError("SCHEMA_UNAVAILABLE")
    return _Plan(
        table=table,
        dataset=dataset,
        date_column=date_column,
        inserted=inserted,
        unchanged=unchanged,
        local_only=local_only,
        conflicts=conflicts,
    )


def _build_plan(
    con: duckdb.DuckDBPyConnection,
    snapshot: Path,
    manifest: dict[str, Any],
    start: date,
    end: date,
) -> dict[str, _Plan]:
    plan: dict[str, _Plan] = {}
    for table, dataset in EXPORTS.items():
        plan[table] = _plan_table(
            con,
            table,
            dataset,
            _parquet_path(snapshot, table),
            _source_rows(manifest, table),
            start,
            end,
        )
    return plan


def _counts(plan: dict[str, _Plan], mode: str) -> dict[str, dict[str, int]]:
    return {
        table: {
            "inserted": value.inserted,
            "unchanged": value.unchanged,
            "local_only": value.local_only,
            **({"replaced": value.conflicts} if mode == "override" else {}),
        }
        for table, value in plan.items()
    }


def _raise_conflicts(plan: dict[str, _Plan]) -> None:
    conflicts = {
        table: value.conflicts for table, value in plan.items() if value.conflicts
    }
    if conflicts:
        raise SyncError("VALUE_CONFLICT", conflicts)


def _raise_misalignment(plan: dict[str, _Plan]) -> None:
    misaligned = {
        table: value.local_only
        for table, value in plan.items()
        if value.date_column is not None and value.local_only
    }
    if misaligned:
        raise SyncError("RANGE_ALIGNMENT", misaligned)
    _raise_conflicts(
        {table: value for table, value in plan.items() if value.date_column is None}
    )


def _insert_missing(con: duckdb.DuckDBPyConnection, value: _Plan, path: str) -> None:
    columns = list(value.dataset.names)
    keys = list(value.dataset.key)
    insert_columns = ", ".join(_quote(column) for column in columns)
    selected = ", ".join(f"s.{_quote(column)}" for column in columns)
    match = " AND ".join(
        f"l.{_quote(key)} IS NOT DISTINCT FROM s.{_quote(key)}" for key in keys
    )
    con.execute(
        f"INSERT INTO {_quote(value.table)} ({insert_columns}) "
        f"SELECT {selected} FROM read_parquet(?) s "
        f"WHERE NOT EXISTS (SELECT 1 FROM {_quote(value.table)} l "
        f"WHERE {match})",
        [path],
    )


def _replace_range(
    con: duckdb.DuckDBPyConnection,
    value: _Plan,
    path: str,
    start: date,
    end: date,
) -> None:
    if value.date_column is None:  # pragma: no cover - callers guarantee this
        raise SyncError("RANGE_ALIGNMENT")
    columns = list(value.dataset.names)
    insert_columns = ", ".join(_quote(column) for column in columns)
    selected = ", ".join(f"s.{_quote(column)}" for column in columns)
    con.execute(
        f"DELETE FROM {_quote(value.table)} "
        f"WHERE {_quote(value.date_column)} BETWEEN ? AND ?",
        [start, end],
    )
    con.execute(
        f"INSERT INTO {_quote(value.table)} ({insert_columns}) "
        f"SELECT {selected} FROM read_parquet(?) s",
        [path],
    )


def _rollback(con: duckdb.DuckDBPyConnection) -> bool:
    try:
        con.execute("ROLLBACK")
        return True
    except Exception:
        return False


def _apply_transaction(
    con: duckdb.DuckDBPyConnection,
    snapshot: Path,
    manifest: dict[str, Any],
    start: date,
    end: date,
    mode: str,
) -> dict[str, dict[str, int]]:
    try:
        con.execute("BEGIN TRANSACTION")
    except Exception as exc:
        if _is_busy(exc):
            raise SyncError("DUCKDB_BUSY") from None
        raise SyncError("SCHEMA_UNAVAILABLE") from None

    try:
        plan = _build_plan(con, snapshot, manifest, start, end)
        if mode == "append":
            _raise_conflicts(plan)
            for value in plan.values():
                _insert_missing(con, value, _parquet_path(snapshot, value.table))
        else:
            blocked = _local_research_tables(con)
            if blocked:
                raise SyncError("LOCAL_RESEARCH_BLOCKED", {"tables": blocked})
            _raise_misalignment(plan)
            for value in plan.values():
                path = _parquet_path(snapshot, value.table)
                if value.date_column is None:
                    _insert_missing(con, value, path)
                else:
                    _replace_range(con, value, path, start, end)

        try:
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise SyncError("WRITE_STATE_UNKNOWN") from None
        return _counts(plan, mode)
    except SyncError:
        if not _rollback(con):
            raise SyncError("WRITE_STATE_UNKNOWN") from None
        raise
    except Exception as exc:
        if not _rollback(con):
            raise SyncError("WRITE_STATE_UNKNOWN") from None
        if _is_busy(exc):
            raise SyncError("DUCKDB_BUSY") from None
        raise SyncError("SCHEMA_UNAVAILABLE") from None


# ---------------------------------------------------------------------------
# Research protection / full backup
# ---------------------------------------------------------------------------
def _user_tables(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    database = str(con.execute("SELECT current_database()").fetchone()[0])
    rows = con.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() "
        "WHERE database_name = ? "
        "AND schema_name NOT IN ('information_schema', 'pg_catalog') "
        "ORDER BY schema_name, table_name",
        [database],
    ).fetchall()
    return [(str(schema), str(table)) for schema, table in rows]


def _table_label(schema: str, table: str) -> str:
    return table if schema == "main" else f"{schema}.{table}"


def _local_research_tables(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Non-empty tables outside the four synced market tables."""
    allowed = {("main", table) for table in _SYNC_TABLES | _META_TABLES}
    blocked: list[str] = []
    for schema, table in _user_tables(con):
        if (schema, table) in allowed:
            continue
        exists = con.execute(
            f"SELECT 1 FROM {_quote(schema)}.{_quote(table)} LIMIT 1"
        ).fetchone()
        if exists is not None:
            blocked.append(_table_label(schema, table))
    return blocked


def _catalog(
    con: duckdb.DuckDBPyConnection,
) -> tuple[
    tuple[tuple[str, str], ...],
    tuple[tuple[str, str, str, str], ...],
    dict[tuple[str, str], int],
]:
    database = str(con.execute("SELECT current_database()").fetchone()[0])
    tables = tuple(
        (str(schema), str(table))
        for schema, table in con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() "
            "WHERE database_name = ? "
            "AND schema_name NOT IN ('information_schema', 'pg_catalog') "
            "ORDER BY schema_name, table_name",
            [database],
        ).fetchall()
    )
    columns = tuple(
        (str(schema), str(table), str(column), str(kind))
        for schema, table, column, kind in con.execute(
            "SELECT schema_name, table_name, column_name, data_type "
            "FROM duckdb_columns() WHERE database_name = ? "
            "AND schema_name NOT IN ('information_schema', 'pg_catalog') "
            "ORDER BY schema_name, table_name, column_name",
            [database],
        ).fetchall()
    )
    counts = {
        (schema, table): _scalar(
            con, f"SELECT count(*) FROM {_quote(schema)}.{_quote(table)}", []
        )
        for schema, table in tables
    }
    return tables, columns, counts


def _verify_backup(con: duckdb.DuckDBPyConnection, backup: Path) -> None:
    try:
        source_catalog = _catalog(con)
        with duckdb.connect(str(backup), read_only=True) as copy:
            backup_catalog = _catalog(copy)
    except Exception:
        raise SyncError("BACKUP_FAILED") from None
    if source_catalog != backup_catalog:
        raise SyncError("BACKUP_FAILED")


def _cleanup_backup(con: duckdb.DuckDBPyConnection, backup: Path) -> None:
    try:
        con.execute(f"DETACH DATABASE IF EXISTS {_quote(_BACKUP_ALIAS)}")
    except Exception:
        pass
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        pass


def _backup_database(con: duckdb.DuckDBPyConnection, target: Path) -> str:
    backup = target.with_name(f"{target.stem}.sync-backup-{uuid4().hex}.duckdb")
    attach_sql = f"ATTACH DATABASE ? AS {_quote(_BACKUP_ALIAS)}"
    try:
        try:
            con.execute(attach_sql, [str(backup)])
        except Exception:
            con.execute(
                f"ATTACH DATABASE {_sql_string(str(backup))} "
                f"AS {_quote(_BACKUP_ALIAS)}"
            )
        source_name = str(con.execute("SELECT current_database()").fetchone()[0])
        con.execute(
            f"COPY FROM DATABASE {_quote(source_name)} " f"TO {_quote(_BACKUP_ALIAS)}"
        )
        con.execute(f"DETACH DATABASE {_quote(_BACKUP_ALIAS)}")
        _verify_backup(con, backup)
    except SyncError:
        _cleanup_backup(con, backup)
        raise
    except Exception:
        _cleanup_backup(con, backup)
        raise SyncError("BACKUP_FAILED") from None
    return str(backup)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def sync_market(
    *,
    env: str,
    start: date | None,
    end: date | None,
    version: int | None,
    apply: bool,
    mode: str,
    env_file: Path | None,
) -> dict[str, Any]:
    """Sync a fixed publication into the target DuckDB database.

    Raises:
        SyncError: stable ``code`` plus count/table-only ``details``.
    """
    mode = _normalise_mode(mode)
    start = _as_date(start, name="start")
    end = _as_date(end, name="end")
    if (start is None) != (end is None):
        raise SyncError("RANGE_ALIGNMENT")
    if (
        start is not None
        and end is not None
        and (start < RESEARCH_FIRST_DATE or end < start)
    ):
        raise SyncError("RANGE_ALIGNMENT")
    if mode == "override" and (start is None or not apply):
        raise SyncError("RANGE_ALIGNMENT")
    if version is not None and (
        not isinstance(version, int) or isinstance(version, bool) or version < 1
    ):
        raise SyncError("NO_PUBLICATION")

    try:
        target = _resolve_target(env)
    except SyncError as exc:
        exc.stage = "duckdb"
        raise
    if start is not None and end is not None:
        _enforce_gate(target, end)

    with TemporaryDirectory(prefix="quant-market-sync-") as directory:
        resolved_version, start, end, manifest = _extract(
            env_file, start, end, version, target, Path(directory)
        )
        snapshot = Path(directory) / "snapshot"
        try:
            with duckdb.connect(":memory:") as validator:
                _validate_scope(validator, snapshot, start, end)
        except duckdb.Error:
            raise _corrupt() from None
        source = {
            "publication_version": resolved_version,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "visibility": manifest["visibility"],
        }
        try:
            counts, backup = _sync_target(
                target, snapshot, manifest, start, end, mode, apply
            )
        except SyncError as exc:
            exc.stage = "duckdb"
            exc.source = source
            raise

    return {**source, "mode": mode, "counts": counts, "backup": backup}


def _sync_target(
    target: Path,
    snapshot: Path,
    manifest: dict[str, Any],
    start: date,
    end: date,
    mode: str,
    apply: bool,
) -> tuple[dict[str, dict[str, int]], str | None]:
    con: duckdb.DuckDBPyConnection | None = None
    backup: str | None = None
    try:
        con = _open_duckdb(target, read_only=not apply)
        _verify_target(con)
        latest_day = con.execute(
            f"SELECT max(trade_date) FROM {names.FACT_DAILY}"
        ).fetchone()[0]
        if latest_day is not None and latest_day > RESEARCH_LAST_DATE:
            raise SyncError("SCOPE_MISMATCH")

        if mode == "override":
            blocked = _local_research_tables(con)
            if blocked:
                raise SyncError("LOCAL_RESEARCH_BLOCKED", {"tables": blocked})

        if apply:
            if mode == "override":
                preflight = _build_plan(con, snapshot, manifest, start, end)
                _raise_misalignment(preflight)
                backup = _backup_database(con, target)
            counts = _apply_transaction(con, snapshot, manifest, start, end, mode)
        else:
            plan = _build_plan(con, snapshot, manifest, start, end)
            _raise_conflicts(plan)
            counts = _counts(plan, mode)
        return counts, backup
    except SyncError:
        raise
    except duckdb.Error as exc:
        if _is_busy(exc):
            raise SyncError("DUCKDB_BUSY") from None
        raise SyncError("SCHEMA_UNAVAILABLE") from None
    except Exception:
        raise SyncError("SCHEMA_UNAVAILABLE") from None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
