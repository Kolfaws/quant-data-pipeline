"""Offline regression tests for the PostgreSQL publication sync core."""

# ruff: noqa: E402 -- psycopg is optional and must be skipped before consumer imports.

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager, nullcontext
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

pytest.importorskip("psycopg")

import sync_market_from_postgres as sync
from data_pipeline.guards import RESEARCH_LAST_DATE
from data_pipeline.postgres_market import BatchError
from data_pipeline.postgres_research import ARROW_TYPES, EXPORTS
from init_market_db import init_schema

VERSION = 7
DAY1 = date(2010, 1, 4)
DAY2 = date(2010, 1, 5)
DAY3 = date(2010, 1, 6)
DAYS = (DAY1, DAY2, DAY3)
OLD_DAY = date(2009, 12, 31)
EXCHANGES = ("SSE", "SZSE")


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _coerce(value: Any, arrow_type: pa.DataType) -> Any:
    if value is None:
        return None
    if pa.types.is_decimal(arrow_type):
        scale = int(getattr(arrow_type, "scale", 0) or 0)
        return Decimal(str(value)).quantize(Decimal(1).scaleb(-scale))
    if pa.types.is_floating(arrow_type):
        return float(value)
    if pa.types.is_integer(arrow_type):
        return int(value)
    if pa.types.is_boolean(arrow_type):
        return bool(value)
    if pa.types.is_string(arrow_type):
        return str(value)
    return value


def _default_value(name: str, kind: str, spec: dict[str, Any]) -> Any:
    required = "NOT NULL" in kind
    base = kind.removesuffix(" NOT NULL").strip().lower()
    if name == "ts_code":
        return spec["code"]
    if name in ("trade_date", "cal_date"):
        return spec["day"]
    if name == "exchange":
        return spec.get("exchange", "SSE")
    if name == "is_open":
        return True
    if name == "list_status":
        return "L"
    if base == "text":
        return "x" if required else None
    if base == "date":
        return spec["day"] if required else None
    if base == "boolean":
        return True
    if base == "double precision":
        return 1.0
    if base == "numeric(20,4)":
        return Decimal("1.0000")
    raise AssertionError(f"unsupported column type {name}: {kind}")


def _frame(table: str, specs: list[dict[str, Any]]) -> pa.Table:
    dataset = EXPORTS[table]
    fields = [
        pa.field(name, ARROW_TYPES[kind.removesuffix(" NOT NULL")])
        for name, kind in dataset.columns
    ]
    schema = pa.schema(fields)
    types = {field.name: field.type for field in fields}
    rows: list[list[Any]] = []
    for spec in specs:
        row = []
        for name, kind in dataset.columns:
            raw = spec[name] if name in spec else _default_value(name, kind, spec)
            row.append(_coerce(raw, types[name]))
        rows.append(row)
    arrays = [
        pa.array([row[index] for row in rows], type=field.type)
        for index, field in enumerate(fields)
    ]
    return pa.Table.from_arrays(arrays, schema=schema)


def _source_frames(*, close_day1: float = 10.0) -> dict[str, pa.Table]:
    return {
        "dim_stock_basic": _frame(
            "dim_stock_basic",
            [{"code": "000001.SZ", "exchange": "SZSE", "day": DAY1}],
        ),
        "dim_trade_cal": _frame(
            "dim_trade_cal",
            [
                {"exchange": exchange, "day": day}
                for exchange in EXCHANGES
                for day in DAYS
            ],
        ),
        "fact_daily": _frame(
            "fact_daily",
            [
                {"code": "000001.SZ", "day": day, "close": close}
                for day, close in zip(DAYS, (close_day1, 20.0, 30.0), strict=True)
            ],
        ),
        "fact_adj_factor": _frame(
            "fact_adj_factor",
            [{"code": "000001.SZ", "day": day, "adj_factor": 1.0} for day in DAYS],
        ),
    }


def _local_frames(
    *,
    include_extra: bool,
    out_of_range: bool,
    close_day1: float = 10.0,
) -> dict[str, pa.Table]:
    stock_specs = [
        {"code": "000001.SZ", "exchange": "SZSE", "day": DAY1},
        {"code": "999999.SZ", "exchange": "SZSE", "day": DAY1},
    ]
    calendar_days = [DAY1, DAY3]
    if out_of_range:
        calendar_days.append(OLD_DAY)
    daily_specs = [
        {"code": "000001.SZ", "day": DAY1, "close": close_day1},
        {"code": "000001.SZ", "day": DAY3, "close": 30.0},
    ]
    adjustment_specs = [
        {"code": "000001.SZ", "day": DAY1, "adj_factor": 1.0},
        {"code": "000001.SZ", "day": DAY3, "adj_factor": 1.0},
    ]
    if include_extra:
        daily_specs.append({"code": "000002.SZ", "day": DAY1, "close": 5.0})
        adjustment_specs.append({"code": "000002.SZ", "day": DAY1, "adj_factor": 1.0})
    if out_of_range:
        daily_specs.append({"code": "000001.SZ", "day": OLD_DAY, "close": 9.0})
        adjustment_specs.append(
            {"code": "000001.SZ", "day": OLD_DAY, "adj_factor": 1.0}
        )
    return {
        "dim_stock_basic": _frame("dim_stock_basic", stock_specs),
        "dim_trade_cal": _frame(
            "dim_trade_cal",
            [
                {"exchange": exchange, "day": day}
                for exchange in EXCHANGES
                for day in calendar_days
            ],
        ),
        "fact_daily": _frame("fact_daily", daily_specs),
        "fact_adj_factor": _frame("fact_adj_factor", adjustment_specs),
    }


def _insert(con: duckdb.DuckDBPyConnection, table: str, table_data: pa.Table) -> None:
    if table_data.num_rows == 0:
        return
    columns = list(EXPORTS[table].names)
    selected = ", ".join(_quote(column) for column in columns)
    con.register("_sync_local_frame", table_data)
    try:
        con.execute(
            f"INSERT INTO {_quote(table)} ({selected}) "
            f"SELECT {selected} FROM _sync_local_frame"
        )
    finally:
        con.unregister("_sync_local_frame")


@pytest.fixture()
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    database = tmp_path / "market.duckdb"
    with duckdb.connect(str(database)) as con:
        init_schema(con)
    for key in ("DUCKDB_PATH", "DUCKDB_TEST_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MARKET_TEST_DB_PATH", str(database))
    monkeypatch.delenv("MARKET_DB_PATH", raising=False)
    return database


def _install_export(
    monkeypatch: pytest.MonkeyPatch,
    frames: dict[str, pa.Table],
    *,
    mutate: Any = None,
    error: Exception | None = None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    @contextmanager
    def fake_pg(env_file: Path | None) -> Iterator[Any]:
        yield object()

    def fake_export(
        connection: Any,
        destination: Path,
        *,
        start: date,
        end: date,
        codes: list[str],
        version: int | None = None,
    ) -> dict[str, Any]:
        calls.append({"start": start, "end": end, "version": version})
        if error is not None:
            raise error
        destination.mkdir(parents=True)
        files: dict[str, dict[str, Any]] = {}
        for table, table_data in frames.items():
            path = destination / f"{table}.parquet"
            pq.write_table(table_data, path)
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            files[path.name] = {
                "rows": table_data.num_rows,
                "sha256": digest,
            }
        manifest: dict[str, Any] = {
            "publication_version": VERSION if version is None else version,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "visibility": "historical_source_snapshot_not_strict_pit",
            "files": files,
        }
        if mutate is not None:
            mutate(manifest)
        (destination / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        return manifest

    monkeypatch.setattr(sync, "_pg_connection", fake_pg)
    monkeypatch.setattr(sync, "export_research", fake_export)
    return calls


def _run(
    monkeypatch: pytest.MonkeyPatch,
    frames: dict[str, pa.Table],
    *,
    mode: str = "append",
    apply: bool = True,
    start: date | None = DAY1,
    end: date | None = DAY3,
    version: int | None = VERSION,
    mutate: Any = None,
    error: Exception | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    calls = _install_export(monkeypatch, frames, mutate=mutate, error=error)
    result = sync.sync_market(
        env="test",
        start=start,
        end=end,
        version=version,
        apply=apply,
        mode=mode,
        env_file=None,
    )
    return result, calls


def _load_local(target: Path, frames: dict[str, pa.Table]) -> None:
    with duckdb.connect(str(target)) as con:
        for table, table_data in frames.items():
            _insert(con, table, table_data)


def _assert_no_middle_day(target: Path) -> None:
    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT count(*) FROM fact_daily "
            "WHERE trade_date = ? AND ts_code = '000001.SZ'",
            [DAY2],
        ).fetchone() == (0,)
        assert con.execute(
            "SELECT count(*) FROM dim_trade_cal WHERE cal_date = ?",
            [DAY2],
        ).fetchone() == (0,)


def test_append_preview_apply_and_idempotent_rerun(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(
        target,
        _local_frames(include_extra=True, out_of_range=True),
    )
    preview, preview_calls = _run(monkeypatch, _source_frames(), apply=False)
    assert preview_calls == [{"start": DAY1, "end": DAY3, "version": VERSION}]
    assert preview["counts"] == {
        "dim_stock_basic": {
            "inserted": 0,
            "unchanged": 1,
            "local_only": 1,
        },
        "dim_trade_cal": {
            "inserted": 2,
            "unchanged": 4,
            "local_only": 0,
        },
        "fact_daily": {
            "inserted": 1,
            "unchanged": 2,
            "local_only": 1,
        },
        "fact_adj_factor": {
            "inserted": 1,
            "unchanged": 2,
            "local_only": 1,
        },
    }
    assert preview["backup"] is None
    _assert_no_middle_day(target)

    applied, applied_calls = _run(monkeypatch, _source_frames())
    assert applied_calls == [{"start": DAY1, "end": DAY3, "version": VERSION}]
    assert applied["publication_version"] == VERSION
    assert applied["start"] == DAY1.isoformat()
    assert applied["end"] == DAY3.isoformat()
    assert applied["mode"] == "append"
    assert applied["visibility"] == ("historical_source_snapshot_not_strict_pit")
    assert applied["backup"] is None
    assert applied["counts"] == preview["counts"]

    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY2],
        ).fetchone() == (20.0,)
        assert con.execute(
            "SELECT count(*) FROM fact_daily " "WHERE ts_code = '000001.SZ'"
        ).fetchone() == (4,)
        assert con.execute(
            "SELECT count(*) FROM fact_daily " "WHERE ts_code = '000002.SZ'"
        ).fetchone() == (1,)
        assert con.execute(
            "SELECT count(*) FROM fact_daily WHERE trade_date = ?",
            [OLD_DAY],
        ).fetchone() == (1,)
        assert con.execute(
            "SELECT count(*) FROM dim_stock_basic " "WHERE ts_code = '999999.SZ'"
        ).fetchone() == (1,)

    rerun, _ = _run(monkeypatch, _source_frames())
    assert rerun["counts"] == {
        "dim_stock_basic": {
            "inserted": 0,
            "unchanged": 1,
            "local_only": 1,
        },
        "dim_trade_cal": {
            "inserted": 0,
            "unchanged": 6,
            "local_only": 0,
        },
        "fact_daily": {
            "inserted": 0,
            "unchanged": 3,
            "local_only": 1,
        },
        "fact_adj_factor": {
            "inserted": 0,
            "unchanged": 3,
            "local_only": 1,
        },
    }


def test_append_value_conflict_rolls_back_every_table(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(
        target,
        _local_frames(include_extra=True, out_of_range=False, close_day1=9.0),
    )
    with pytest.raises(sync.SyncError) as raised:
        _run(monkeypatch, _source_frames(close_day1=10.0))
    assert raised.value.code == "VALUE_CONFLICT"
    assert raised.value.details == {"fact_daily": 1}
    assert str(target) not in str(raised.value)
    assert all(isinstance(value, int) for value in raised.value.details.values())
    _assert_no_middle_day(target)
    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY1],
        ).fetchone() == (9.0,)
        assert con.execute("SELECT count(*) FROM dim_stock_basic").fetchone() == (2,)


def test_append_treats_matching_nulls_as_unchanged(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = EXPORTS["dim_stock_basic"]
    nullable = next(
        (
            name
            for name, kind in dataset.columns
            if "NOT NULL" not in kind and name not in dataset.key
        ),
        None,
    )
    if nullable is None:
        pytest.skip("fixture schema has no nullable stock column")
    source_spec = {
        "code": "000001.SZ",
        "exchange": "SZSE",
        "day": DAY1,
        nullable: None,
    }
    local_spec = {
        "code": "999999.SZ",
        "exchange": "SZSE",
        "day": DAY1,
        nullable: None,
    }
    source = _source_frames()
    source["dim_stock_basic"] = _frame("dim_stock_basic", [source_spec])
    local = _local_frames(include_extra=False, out_of_range=False)
    local["dim_stock_basic"] = _frame("dim_stock_basic", [source_spec, local_spec])
    assert local["dim_stock_basic"].column(nullable).null_count == 2
    _load_local(target, local)

    result, _ = _run(monkeypatch, source)
    assert result["counts"]["dim_stock_basic"] == {
        "inserted": 0,
        "unchanged": 1,
        "local_only": 1,
    }


def test_override_requires_explicit_range_and_apply_is_bounded(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_export(monkeypatch, _source_frames())
    with pytest.raises(sync.SyncError) as one_sided:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=None,
            version=VERSION,
            apply=False,
            mode="append",
            env_file=None,
        )
    assert one_sided.value.code == "RANGE_ALIGNMENT"

    with pytest.raises(sync.SyncError) as implicit:
        sync.sync_market(
            env="test",
            start=None,
            end=None,
            version=VERSION,
            apply=True,
            mode="override",
            env_file=None,
        )
    assert implicit.value.code == "RANGE_ALIGNMENT"

    with pytest.raises(sync.SyncError) as bad_mode:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=True,
            mode="replace",
            env_file=None,
        )
    assert bad_mode.value.code == "CONFIG_ERROR"


def test_research_2010_gate_rejects_post_2010_before_extraction(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_export(monkeypatch, _source_frames())
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=date(2011, 1, 3),
            end=date(2011, 1, 3),
            version=VERSION,
            apply=False,
            mode="append",
            env_file=None,
        )
    assert raised.value.code == "CONFIG_ERROR"
    assert calls == []


def test_test_and_prod_hardlinks_are_rejected(
    target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod = tmp_path / "prod.duckdb"
    try:
        os.link(target, prod)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    monkeypatch.setenv("MARKET_DB_PATH", str(prod))
    calls = _install_export(monkeypatch, _source_frames())
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=True,
            mode="append",
            env_file=None,
        )
    assert raised.value.code == "CONFIG_ERROR"
    assert calls == []


def test_missing_publication_maps_to_no_publication(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(sync.SyncError) as raised:
        _run(
            monkeypatch,
            _source_frames(),
            version=999,
            error=BatchError("Requested publication version does not exist"),
        )
    assert raised.value.code == "NO_PUBLICATION"
    assert raised.value.details == {}


def test_schema_mismatch_maps_to_schema_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_database = tmp_path / "not-a-market.duckdb"
    with duckdb.connect(str(bad_database)) as con:
        con.execute("CREATE TABLE unrelated (value INTEGER)")
    monkeypatch.setenv("MARKET_TEST_DB_PATH", str(bad_database))
    monkeypatch.delenv("MARKET_DB_PATH", raising=False)
    calls = _install_export(monkeypatch, _source_frames())
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=False,
            mode="append",
            env_file=None,
        )
    assert raised.value.code == "SCHEMA_UNAVAILABLE"
    assert len(calls) == 1


def test_manifest_hash_corruption_is_rejected_without_writes(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(target, _local_frames(include_extra=False, out_of_range=False))

    def mutate(manifest: dict[str, Any]) -> None:
        manifest["files"]["fact_daily.parquet"]["sha256"] = "0" * 64

    with pytest.raises(sync.SyncError) as raised:
        _run(
            monkeypatch,
            _source_frames(),
            apply=True,
            mutate=mutate,
        )
    assert raised.value.code == "SNAPSHOT_CORRUPT"
    assert raised.value.details == {"fact_daily": 1}
    _assert_no_middle_day(target)


def test_backup_failure_prevents_any_write(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(
        target,
        _local_frames(include_extra=False, out_of_range=False, close_day1=10.0),
    )
    _install_export(monkeypatch, _source_frames(close_day1=11.0))

    def fail_backup(con: Any, path: Path) -> str:
        raise sync.SyncError("BACKUP_FAILED")

    monkeypatch.setattr(sync, "_backup_database", fail_backup)
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=True,
            mode="override",
            env_file=None,
        )
    assert raised.value.code == "BACKUP_FAILED"
    assert list(target.parent.glob("*.sync-backup-*.duckdb")) == []
    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY1],
        ).fetchone() == (10.0,)
    _assert_no_middle_day(target)


def test_override_blocks_nonempty_local_research_tables(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with duckdb.connect(str(target)) as con:
        con.execute("CREATE TABLE factor_values (value INTEGER)")
        con.execute("INSERT INTO factor_values VALUES (1)")
    _load_local(
        target,
        _local_frames(include_extra=False, out_of_range=False, close_day1=10.0),
    )
    _install_export(monkeypatch, _source_frames(close_day1=11.0))
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=True,
            mode="override",
            env_file=None,
        )
    assert raised.value.code == "LOCAL_RESEARCH_BLOCKED"
    assert raised.value.details == {"tables": ["factor_values"]}
    assert list(target.parent.glob("*.sync-backup-*.duckdb")) == []
    _assert_no_middle_day(target)


def test_override_rejects_local_range_keys_missing_from_source(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(target, _local_frames(include_extra=True, out_of_range=False))
    _install_export(monkeypatch, _source_frames())
    with pytest.raises(sync.SyncError) as raised:
        sync.sync_market(
            env="test",
            start=DAY1,
            end=DAY3,
            version=VERSION,
            apply=True,
            mode="override",
            env_file=None,
        )
    assert raised.value.code == "RANGE_ALIGNMENT"
    assert raised.value.details == {
        "fact_daily": 1,
        "fact_adj_factor": 1,
    }
    assert list(target.parent.glob("*.sync-backup-*.duckdb")) == []
    _assert_no_middle_day(target)


def test_override_backs_up_full_database_and_preserves_outside_range(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(
        target,
        _local_frames(include_extra=False, out_of_range=True, close_day1=10.0),
    )
    result, calls = _run(monkeypatch, _source_frames(close_day1=11.0), mode="override")
    assert calls == [{"start": DAY1, "end": DAY3, "version": VERSION}]
    assert result["mode"] == "override"
    assert result["counts"] == {
        "dim_stock_basic": {
            "inserted": 0,
            "unchanged": 1,
            "local_only": 1,
            "replaced": 0,
        },
        "dim_trade_cal": {
            "inserted": 2,
            "unchanged": 4,
            "local_only": 0,
            "replaced": 0,
        },
        "fact_daily": {
            "inserted": 1,
            "unchanged": 1,
            "local_only": 0,
            "replaced": 1,
        },
        "fact_adj_factor": {
            "inserted": 1,
            "unchanged": 2,
            "local_only": 0,
            "replaced": 0,
        },
    }
    backup = Path(result["backup"])
    assert backup.is_file()

    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY1],
        ).fetchone() == (11.0,)
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY2],
        ).fetchone() == (20.0,)
        assert con.execute(
            "SELECT count(*) FROM fact_daily WHERE trade_date = ?",
            [OLD_DAY],
        ).fetchone() == (1,)
        assert con.execute(
            "SELECT count(*) FROM dim_trade_cal WHERE cal_date = ?",
            [OLD_DAY],
        ).fetchone() == (len(EXCHANGES),)
        assert con.execute(
            "SELECT count(*) FROM dim_stock_basic " "WHERE ts_code = '999999.SZ'"
        ).fetchone() == (1,)

    with duckdb.connect(str(backup), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY1],
        ).fetchone() == (10.0,)
        assert con.execute(
            "SELECT count(*) FROM fact_daily WHERE trade_date = ?",
            [OLD_DAY],
        ).fetchone() == (1,)
        assert con.execute(
            "SELECT count(*) FROM dim_stock_basic " "WHERE ts_code = '999999.SZ'"
        ).fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM meta_schema_version").fetchone() == (
            1,
        )


def test_override_preview_does_not_write_or_back_up(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load_local(
        target,
        _local_frames(include_extra=False, out_of_range=True, close_day1=10.0),
    )
    with pytest.raises(sync.SyncError) as raised:
        _run(monkeypatch, _source_frames(close_day1=11.0), mode="override", apply=False)
    assert raised.value.code == "RANGE_ALIGNMENT"
    assert list(target.parent.glob("*.sync-backup-*.duckdb")) == []
    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT close FROM fact_daily "
            "WHERE ts_code = '000001.SZ' AND trade_date = ?",
            [DAY1],
        ).fetchone() == (10.0,)
    _assert_no_middle_day(target)


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class _FakePostgres:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _Rows:
        self.calls.append((sql, params))
        if "publication" in sql.lower():
            return _Rows([(VERSION,)])
        return _Rows(
            [
                ("SSE", date(2010, 1, 1), date(2010, 12, 31)),
                ("SZSE", date(2010, 1, 4), date(2011, 1, 5)),
            ]
        )


def test_publication_scope_uses_common_market_interval() -> None:
    connection = _FakePostgres()
    version, start, end = sync._publication_scope(connection, None)
    assert version == VERSION
    assert start == date(2010, 1, 4)
    assert end == date(2010, 12, 31)
    assert connection.calls[0][0].endswith("REPEATABLE READ, READ ONLY")
    assert "ORDER BY version_id DESC" in connection.calls[1][0]
    assert connection.calls[1][1] == (RESEARCH_LAST_DATE, date(2010, 1, 1))
    assert connection.calls[2][1][-1] == RESEARCH_LAST_DATE


def test_sync_uses_postgres_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def reader(role: str, environment: dict[str, str]) -> Iterator[object]:
        assert role == "READER"
        assert environment == {"test_only": "configured"}
        yield connection

    connection = object()
    monkeypatch.setattr(
        sync, "postgres_environment", lambda path: {"test_only": "configured"}
    )
    monkeypatch.setattr(sync, "connect_postgres", reader)
    with sync._pg_connection(None) as actual:
        assert actual is connection


def test_sync_rejects_an_open_day_missing_from_both_fact_tables(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frames = _source_frames()
    frames["fact_daily"] = frames["fact_daily"].take([0, 2])
    frames["fact_adj_factor"] = frames["fact_adj_factor"].take([0, 2])
    with pytest.raises(sync.SyncError) as raised:
        _run(monkeypatch, frames)
    assert raised.value.code == "RANGE_ALIGNMENT"
    assert raised.value.details["open_days_without_bars"] == 1
    _assert_no_middle_day(target)


def test_shared_cli_reports_the_real_duckdb_write(
    target: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import market_data

    _load_local(target, _local_frames(include_extra=False, out_of_range=False))
    _install_export(monkeypatch, _source_frames())
    monkeypatch.setattr(market_data, "LOG_ROOT", target.parent / "logs")
    code = market_data.main(
        [
            "sync",
            "--version",
            str(VERSION),
            "--start",
            DAY1.isoformat(),
            "--end",
            DAY3.isoformat(),
            "--apply",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["postgresql"]["version"] == VERSION
    assert report["duckdb"]["counts"]["fact_daily"]["inserted"] == 1
    assert report["duckdb"]["applied"]
    with duckdb.connect(str(target), read_only=True) as con:
        assert con.execute(
            "SELECT count(*) FROM fact_daily WHERE trade_date = ?", [DAY2]
        ).fetchone() == (1,)
