"""Read verified PostgreSQL releases into DuckDB and switch the legacy file."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import duckdb
from quant_schema import constants as names
from quant_schema.market_retention_ddl import (
    DUCKDB_QFQ_VENDOR,
    DUCKDB_QFQ_VENDOR_DDL,
    QFQ_VENDOR_COLUMNS,
    QFQ_VENDOR_SOURCE,
)
from quant_schema.postgres_ddl import PUBLICATION

import sync_market_from_postgres as legacy
import validate_publish_market as publisher
from data_pipeline.guards import RECENT_FIRST_DATE
from data_pipeline.postgres_connection import connect_postgres
from data_pipeline.postgres_research import EXPORTS, export_research
from init_factor_db import init_schema as init_factor_schema
from init_market_db import init_schema, verify_schema
from market_duckdb_cutover import (
    backup_legacy,
    market_target,
    publish_archive,
    replace_market,
)
from market_history import HistoryError, check_range, month_spans
from market_vendor_qfq import export_vendor, load_vendor


@dataclass(frozen=True)
class SourceSnapshot:
    start: date
    end: date
    raw_version: int
    vendor_versions: tuple[int, ...]


def resolve_source(
    environment: Mapping[str, str], start: date, end: date, version: int | None
) -> SourceSnapshot:
    """Resolve published monthly ranges to immutable source versions."""
    start, end = check_range(start, end)
    try:
        with connect_postgres("READER", environment) as con, con.transaction():
            con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            coverage = publisher.read_coverage(con, start, end)
            if (
                coverage.missing_calendar_days
                or set(coverage.open_days) - coverage.covered_open_days
            ):
                raise HistoryError("RANGE_ALIGNMENT", "postgresql")
            available = {item[0] for item in coverage.publications}
            raw = max(available, default=None) if version is None else version
            if raw not in available:
                raise HistoryError("NO_PUBLICATION", "postgresql")
            versions: dict[tuple[date, date], int] = {}
            for publication, first, last in con.execute(
                f"SELECT version_id,start_date,end_date FROM {PUBLICATION} "
                "WHERE source=%s AND start_date >= %s AND end_date <= %s ORDER BY version_id",
                (QFQ_VENDOR_SOURCE, start, end),
            ):
                versions[(first, last)] = int(publication)
            windows = list(month_spans(start, end))
            missing = [
                first.isoformat()
                for first, last in windows
                if (first, last) not in versions
            ]
            if missing:
                raise HistoryError(
                    "QFQ_COVERAGE_GAP", "vendor_qfq", {"missing_months": missing}
                )
            return SourceSnapshot(
                start, end, raw, tuple(versions[span] for span in windows)
            )
    except HistoryError:
        raise
    except Exception:
        raise HistoryError("DATABASE_ERROR", "postgresql") from None


def _export(
    environment: Mapping[str, str], snapshot: SourceSnapshot, root: Path
) -> tuple[dict[str, Any], Path, int]:
    source = root / "base"
    try:
        with connect_postgres("READER", environment) as con:
            export_research(
                con,
                source,
                start=snapshot.start,
                end=snapshot.end,
                codes=[],
                version=snapshot.raw_version,
            )
        manifest = legacy._load_manifest(
            source, snapshot.raw_version, snapshot.start, snapshot.end
        )
        vendor = root / "qfq.parquet"
        count = export_vendor(environment, list(snapshot.vendor_versions), vendor)
        if count != manifest["files"][f"{names.FACT_DAILY}.parquet"]["rows"]:
            raise HistoryError("QFQ_COVERAGE_GAP", "vendor_qfq")
        return manifest, vendor, count
    except HistoryError:
        raise
    except legacy.SyncError as exc:
        raise HistoryError(exc.code, "postgresql", exc.details) from None
    except Exception:
        raise HistoryError("SNAPSHOT_CORRUPT", "postgresql") from None


def _verify_pairing(
    con: duckdb.DuckDBPyConnection, start: date, end: date, count: int
) -> dict[str, Any]:
    day_rows, first, last = con.execute(
        f"SELECT count(*),min(trade_date),max(trade_date) FROM {names.FACT_DAILY} "
        "WHERE trade_date BETWEEN ? AND ?",
        [start, end],
    ).fetchone()
    adj_rows = con.execute(
        f"SELECT count(*) FROM {names.FACT_ADJ_FACTOR} WHERE trade_date BETWEEN ? AND ?",
        [start, end],
    ).fetchone()[0]
    matches = con.execute(
        f"""SELECT count(*), count(DISTINCT (d.ts_code,d.trade_date))
        FROM {names.FACT_DAILY} d JOIN {DUCKDB_QFQ_VENDOR} q USING (ts_code,trade_date)
        WHERE d.trade_date BETWEEN ? AND ?""",
        [start, end],
    ).fetchone()
    if not count or day_rows != count or adj_rows != count or matches[1] != count:
        raise HistoryError("RANGE_ALIGNMENT", "duckdb")
    return {
        "daily_rows": day_rows,
        "adjustment_rows": adj_rows,
        "vendor_qfq_keys": matches[1],
        "vendor_qfq_rows": matches[0],
        "first_trade_date": first.isoformat(),
        "last_trade_date": last.isoformat(),
    }


def _load(
    con: duckdb.DuckDBPyConnection,
    snapshot: SourceSnapshot,
    root: Path,
    manifest: dict[str, Any],
    vendor: Path,
    count: int,
    *,
    fresh: bool,
    apply: bool,
) -> dict[str, Any]:
    base = root / "base"
    if fresh:
        init_schema(con)
        init_factor_schema(con)
    else:
        verify_schema(con)
        outside = con.execute(
            f"SELECT min(trade_date) FROM {names.FACT_DAILY}"
        ).fetchone()[0]
        if outside is not None and outside < RECENT_FIRST_DATE:
            raise HistoryError("ARCHIVE_REQUIRED", "duckdb")
    legacy._validate_scope(con, base, snapshot.start, snapshot.end)
    con.execute("BEGIN TRANSACTION")
    try:
        if fresh:
            for table, dataset in EXPORTS.items():
                columns = ",".join(legacy._quote(name) for name in dataset.names)
                con.execute(
                    f"INSERT INTO {legacy._quote(table)} ({columns}) SELECT {columns} FROM read_parquet(?)",
                    [legacy._parquet_path(base, table)],
                )
            load_vendor(con, vendor, count)
        else:
            plan = legacy._build_plan(con, base, manifest, snapshot.start, snapshot.end)
            legacy._raise_conflicts(plan)
            existing_vendor = con.execute(
                "SELECT 1 FROM duckdb_tables() WHERE database_name=current_database() AND table_name=?",
                [DUCKDB_QFQ_VENDOR],
            ).fetchone()
            if existing_vendor:
                differences = " OR ".join(
                    f"old.{name} IS DISTINCT FROM incoming.{name}"
                    for name in QFQ_VENDOR_COLUMNS[3:]
                )
                conflicts = con.execute(
                    f"SELECT count(*) FROM {DUCKDB_QFQ_VENDOR} old JOIN read_parquet(?) incoming "
                    f"USING (ts_code,trade_date,publication_id) WHERE {differences}",
                    [str(vendor)],
                ).fetchone()[0]
                if conflicts:
                    raise HistoryError(
                        "VALUE_CONFLICT", "duckdb", {DUCKDB_QFQ_VENDOR: conflicts}
                    )
            if not apply:
                con.execute("ROLLBACK")
                return {
                    "counts": legacy._counts(plan, "append"),
                    "proposed_vendor_keys": count,
                }
            for table, entry in plan.items():
                legacy._insert_missing(con, entry, legacy._parquet_path(base, table))
            con.execute(DUCKDB_QFQ_VENDOR_DDL)
            con.execute(
                f"INSERT INTO {DUCKDB_QFQ_VENDOR} SELECT * FROM read_parquet(?) "
                "ON CONFLICT (ts_code,trade_date,publication_id) DO NOTHING",
                [str(vendor)],
            )
        result = _verify_pairing(con, snapshot.start, snapshot.end, count)
        con.execute("COMMIT")
        return result
    except Exception:
        legacy._rollback(con)
        raise


def sync_recent(
    environment: Mapping[str, str],
    snapshot: SourceSnapshot,
    *,
    env: str,
    apply: bool,
    replace: bool,
) -> dict[str, Any]:
    if replace and (env != "prod" or not apply or snapshot.start != RECENT_FIRST_DATE):
        raise HistoryError("INVALID_ARGUMENT", "duckdb")
    target = market_target(environment, env)
    work = environment.get("MARKET_CUTOVER_WORK_DIR")
    staging_root = Path(work).resolve() if work else None
    if staging_root is not None and (
        not staging_root.is_dir()
        or (replace and staging_root.stat().st_dev != target.stat().st_dev)
    ):
        raise HistoryError("CONFIG_ERROR", "duckdb")
    try:
        with TemporaryDirectory(prefix="quant-history-", dir=staging_root) as directory:
            root = Path(directory)
            manifest, vendor, count = _export(environment, snapshot, root)
            if replace:
                archive = backup_legacy(target, staging_root)
                publish_archive(environment, archive)
                candidate = (
                    staging_root or target.parent
                ) / f".{target.stem}.stage-{uuid4().hex}.duckdb"
                ready = False
                try:
                    with duckdb.connect(
                        str(candidate), config={"threads": 4, "memory_limit": "4GB"}
                    ) as con:
                        result = _load(
                            con,
                            snapshot,
                            root,
                            manifest,
                            vendor,
                            count,
                            fresh=True,
                            apply=True,
                        )
                    with duckdb.connect(str(candidate), read_only=True) as con:
                        if (
                            _verify_pairing(con, snapshot.start, snapshot.end, count)
                            != result
                        ):
                            raise HistoryError(
                                "CANDIDATE_VERIFICATION_FAILED", "duckdb"
                            )
                    ready = True
                    replace_market(candidate, archive, environment)
                except HistoryError as exc:
                    if ready and candidate.is_file():
                        exc.evidence.update(
                            {"candidate": candidate.name, "checked_rows": count}
                        )
                    raise
                finally:
                    if not ready:
                        candidate.unlink(missing_ok=True)
                try:
                    with duckdb.connect(str(target), read_only=True) as con:
                        result = _verify_pairing(
                            con, snapshot.start, snapshot.end, count
                        )
                except Exception:
                    raise HistoryError(
                        "CUTOVER_STATE_UNKNOWN", "duckdb", archive.report()
                    ) from None
                result["archive"] = archive.report()
            else:
                with duckdb.connect(str(target), read_only=not apply) as con:
                    result = _load(
                        con,
                        snapshot,
                        root,
                        manifest,
                        vendor,
                        count,
                        fresh=False,
                        apply=apply,
                    )
    except HistoryError:
        raise
    except legacy.SyncError as exc:
        raise HistoryError(exc.code, "duckdb", exc.details) from None
    except duckdb.IOException as exc:
        code = (
            "DUCKDB_BUSY" if legacy._is_busy(exc) else "CANDIDATE_VERIFICATION_FAILED"
        )
        raise HistoryError(code, "duckdb") from None
    except Exception:
        raise HistoryError("CANDIDATE_VERIFICATION_FAILED", "duckdb") from None
    return result
