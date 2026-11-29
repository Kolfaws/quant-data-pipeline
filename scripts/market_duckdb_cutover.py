"""Archive the original warehouse and safely replace it with a verified snapshot."""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb
from psycopg import sql
from psycopg.types.json import Jsonb
from quant_schema import constants as names
from quant_schema.market_retention_ddl import (
    PG_DUCKDB_ARCHIVE,
    PG_DUCKDB_ARCHIVE_CHUNK,
    PG_MARKET_RETENTION_DDL,
    PG_QFQ_VENDOR,
)

from data_pipeline.postgres_connection import connect_postgres
from init_market_db import verify_schema
from market_history import HistoryError

BLOCK_SIZE = 1024 * 1024
LEGACY_YEAR = 2010


@dataclass(frozen=True)
class ArchiveReceipt:
    target: Path
    backup: Path
    sha256: str
    size: int
    first: date
    last: date
    counts: dict[str, int]

    def report(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "backup": self.backup.name,
            "byte_count": self.size,
            "range": [self.first.isoformat(), self.last.isoformat()],
            "table_counts": self.counts,
        }


def ensure_retention_schema(environment: Mapping[str, str]) -> None:
    """Deploy the additive schema and grant the configured pipeline roles access."""
    try:
        with connect_postgres("ADMIN", environment) as con, con.transaction():
            con.execute("SET LOCAL lock_timeout = '5s'")
            for statement in PG_MARKET_RETENTION_DDL:
                con.execute(statement)
            if environment.get("QUANTDATA_POSTGRES_DSN"):
                return
            reader = environment["READER_NAME"]
            writer = environment["WRITER_NAME"]
            all_roles = sql.SQL(", ").join(
                sql.Identifier(name) for name in dict.fromkeys((reader, writer))
            )
            tables = sql.SQL(", ").join(
                sql.Identifier(*name.split("."))
                for name in (PG_QFQ_VENDOR, PG_DUCKDB_ARCHIVE, PG_DUCKDB_ARCHIVE_CHUNK)
            )
            con.execute(
                sql.SQL("GRANT USAGE ON SCHEMA archive TO {}").format(all_roles)
            )
            con.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(tables, all_roles))
            con.execute(
                sql.SQL("GRANT INSERT ON {} TO {}").format(
                    tables, sql.Identifier(writer)
                )
            )
    except Exception:
        raise HistoryError("RETENTION_SCHEMA_UNAVAILABLE", "postgresql") from None


def market_target(environment: Mapping[str, str], env: str) -> Path:
    paths = {
        "prod": environment.get("MARKET_DB_PATH") or environment.get("DUCKDB_PATH"),
        "test": environment.get("MARKET_TEST_DB_PATH")
        or environment.get("DUCKDB_TEST_PATH"),
    }
    value = paths.get(env)
    if not value:
        raise HistoryError("CONFIG_ERROR", "duckdb")
    configured = Path(value)
    try:
        target = configured.resolve(strict=True)
        other = paths["test" if env == "prod" else "prod"]
        if (
            configured.is_symlink()
            or not target.is_file()
            or (other and Path(other).is_file() and target.samefile(other))
        ):
            raise HistoryError("CONFIG_ERROR", "duckdb")
    except OSError:
        raise HistoryError("CONFIG_ERROR", "duckdb") from None
    return target


def file_sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _has_wal(path: Path) -> bool:
    return path.with_name(f"{path.name}.wal").exists()


def _replace_file(candidate: Path, target: Path) -> None:
    if os.name != "nt":
        os.replace(candidate, target)
        return

    import ctypes
    from ctypes import wintypes

    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    )
    replace.restype = wintypes.BOOL
    if not replace(str(target), str(candidate), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def backup_legacy(target: Path, directory: Path | None = None) -> ArchiveReceipt:
    """Create a checked local copy while a read-only DuckDB session holds the file."""
    if _has_wal(target):
        raise HistoryError("DUCKDB_BUSY", "archive")
    directory = directory or target.parent
    copy = directory / f".market-archive-{uuid4().hex}.partial"
    try:
        with duckdb.connect(str(target), read_only=True) as con:
            verify_schema(con)
            first, last = con.execute(
                f"SELECT min(trade_date), max(trade_date) FROM {names.FACT_DAILY}"
            ).fetchone()
            if (
                first is None
                or last is None
                or (first.year, last.year) != (LEGACY_YEAR, LEGACY_YEAR)
            ):
                raise HistoryError("ARCHIVE_RANGE_MISMATCH", "archive")
            counts = {}
            for schema, name in con.execute(
                "SELECT schema_name, table_name FROM duckdb_tables() "
                "WHERE database_name=current_database() AND NOT internal ORDER BY 1, 2"
            ).fetchall():
                relation = ".".join(
                    '"' + part.replace('"', '""') + '"' for part in (schema, name)
                )
                counts[f"{schema}.{name}"] = con.execute(
                    f"SELECT count(*) FROM {relation}"
                ).fetchone()[0]
            with target.open("rb") as source, copy.open("xb") as destination:
                shutil.copyfileobj(source, destination, BLOCK_SIZE)
                destination.flush()
                os.fsync(destination.fileno())
            size = copy.stat().st_size
            digest = file_sha256(copy)
            if _has_wal(target) or file_sha256(target) != digest:
                raise HistoryError("ARCHIVE_SOURCE_CHANGED", "archive")
            backup = directory / f"{target.stem}.archive-2010-{digest[:16]}.duckdb"
            if backup.exists():
                if not backup.is_file() or file_sha256(backup) != digest:
                    raise HistoryError("BACKUP_FAILED", "archive")
            else:
                os.replace(copy, backup)
    except HistoryError:
        raise
    except duckdb.IOException:
        raise HistoryError("DUCKDB_BUSY", "archive") from None
    except Exception:
        raise HistoryError("BACKUP_FAILED", "archive") from None
    finally:
        if copy.is_file():
            copy.unlink(missing_ok=True)
    return ArchiveReceipt(target, backup, digest, size, first, last, counts)


def _verify_archive(environment: Mapping[str, str], receipt: ArchiveReceipt) -> None:
    with connect_postgres("READER", environment) as con, con.transaction():
        con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        metadata = con.execute(
            f"SELECT scope_start, scope_end, byte_count, table_counts FROM {PG_DUCKDB_ARCHIVE} WHERE sha256=%s",
            (receipt.sha256,),
        ).fetchone()
        if metadata != (receipt.first, receipt.last, receipt.size, receipt.counts):
            raise HistoryError("ARCHIVE_VERIFICATION_FAILED", "archive")
        total = 0
        digest = hashlib.sha256()
        with con.cursor(name="verify_archive_chunks") as cursor:
            cursor.execute(
                f"SELECT chunk_index,data FROM {PG_DUCKDB_ARCHIVE_CHUNK} WHERE sha256=%s ORDER BY chunk_index",
                (receipt.sha256,),
            )
            for expected, (index, data) in enumerate(cursor):
                if index != expected:
                    raise HistoryError("ARCHIVE_VERIFICATION_FAILED", "archive")
                total += len(data)
                digest.update(data)
        if total != receipt.size or digest.hexdigest() != receipt.sha256:
            raise HistoryError("ARCHIVE_VERIFICATION_FAILED", "archive")


def publish_archive(environment: Mapping[str, str], receipt: ArchiveReceipt) -> None:
    try:
        if file_sha256(receipt.backup) != receipt.sha256:
            raise HistoryError("BACKUP_FAILED", "archive")
        with connect_postgres("WRITER", environment) as con, con.transaction():
            inserted = con.execute(
                f"INSERT INTO {PG_DUCKDB_ARCHIVE} "
                "(sha256,observed_at,scope_start,scope_end,byte_count,table_counts) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (sha256) DO NOTHING RETURNING sha256",
                (
                    receipt.sha256,
                    datetime.now(UTC),
                    receipt.first,
                    receipt.last,
                    receipt.size,
                    Jsonb(receipt.counts),
                ),
            ).fetchone()
            if inserted is not None:
                with (
                    con.cursor() as cursor,
                    cursor.copy(
                        f"COPY {PG_DUCKDB_ARCHIVE_CHUNK} (sha256,chunk_index,data) FROM STDIN"
                    ) as copy,
                    receipt.backup.open("rb") as file,
                ):
                    for index, data in enumerate(
                        iter(lambda: file.read(BLOCK_SIZE), b"")
                    ):
                        copy.write_row((receipt.sha256, index, data))
        _verify_archive(environment, receipt)
    except HistoryError:
        raise
    except Exception:
        raise HistoryError("ARCHIVE_VERIFICATION_FAILED", "archive") from None


def replace_market(
    candidate: Path, receipt: ArchiveReceipt, environment: Mapping[str, str]
) -> None:
    """Recheck the archive and original file, then rename once on the same volume."""
    original = receipt.target
    if (
        not candidate.is_file()
        or candidate.is_symlink()
        or candidate == original
        or candidate.samefile(original)
        or candidate.stat().st_dev != original.stat().st_dev
        or _has_wal(candidate)
    ):
        raise HistoryError("CUTOVER_FAILED", "duckdb")
    try:
        _verify_archive(environment, receipt)
        if (
            not receipt.backup.is_file()
            or file_sha256(receipt.backup) != receipt.sha256
        ):
            raise HistoryError("BACKUP_FAILED", "archive")
        if _has_wal(original) or original.stat().st_size != receipt.size:
            raise HistoryError("ARCHIVE_SOURCE_CHANGED", "duckdb")
        with duckdb.connect(str(original), read_only=True):
            original_stat = original.stat()
            if _has_wal(original) or file_sha256(original) != receipt.sha256:
                raise HistoryError("ARCHIVE_SOURCE_CHANGED", "duckdb")
        live = original.stat()
        if _has_wal(original) or (live.st_size, live.st_mtime_ns, live.st_ino) != (
            original_stat.st_size,
            original_stat.st_mtime_ns,
            original_stat.st_ino,
        ):
            raise HistoryError("ARCHIVE_SOURCE_CHANGED", "duckdb")
        _replace_file(candidate, original)
    except HistoryError:
        raise
    except PermissionError as exc:
        code = (
            "DUCKDB_BUSY"
            if getattr(exc, "winerror", None) in (32, 33)
            else "CUTOVER_ACCESS_DENIED"
        )
        raise HistoryError(code, "duckdb") from None
    except duckdb.IOException:
        raise HistoryError("DUCKDB_BUSY", "duckdb") from None
    except OSError as exc:
        # ReplaceFileW can move the old file before reporting these failures.
        if getattr(exc, "winerror", None) in (1176, 1177):
            raise HistoryError(
                "CUTOVER_STATE_UNKNOWN", "duckdb", receipt.report()
            ) from None
        raise HistoryError("CUTOVER_FAILED", "duckdb") from None
    except Exception:
        raise HistoryError("CUTOVER_FAILED", "duckdb") from None
