"""Contract tests for the validated A-share PostgreSQL publication CLI.

Every test uses a real temporary DuckDB acceptance file and mocked
PostgreSQL/source objects.  No test opens a network connection or a shared
production/test database.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest

pytest.importorskip("psycopg")

from data_pipeline.postgres_market import DATASETS, MarketBatch  # noqa: E402


def _load_script() -> Any:
    path = Path(__file__).with_name("validate_publish_market.py")
    name = "validate_publish_market_under_test"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


validate = _load_script()

DAY = date(2010, 1, 4)
LAST_DAY = date(2010, 12, 31)


class FixtureSource:
    """Small deterministic source with one open or holiday day."""

    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed
        self.trade_cal_calls = 0
        self.stock_calls = 0
        self.daily_calls = 0
        self.adjustment_calls = 0

    def fetch_trade_cal(
        self, start: str, end: str, exchange: str = "SSE"
    ) -> pl.DataFrame:
        self.trade_cal_calls += 1
        first = date(int(start[:4]), int(start[4:6]), int(start[6:8]))
        last = date(int(end[:4]), int(end[4:6]), int(end[6:8]))
        days = [
            first + timedelta(days=offset) for offset in range((last - first).days + 1)
        ]
        return pl.DataFrame(
            {
                "exchange": [exchange] * len(days),
                "cal_date": days,
                "is_open": [not self.closed] * len(days),
                "pretrade_date": [day - timedelta(days=1) for day in days],
            }
        )

    def fetch_stock_snapshot(self, exchange: str, status: str) -> pl.DataFrame:
        self.stock_calls += 1
        if status == "P":
            return pl.DataFrame()
        suffix = "SH" if exchange == "SSE" else "SZ"
        number = "000001" if status == "L" else "000002"
        return pl.DataFrame(
            {
                "ts_code": [f"{number}.{suffix}"],
                "symbol": [None],
                "name": ["sample"],
                "area": [None],
                "industry": [None],
                "market": [None],
                "exchange": [exchange],
                "list_status": [status],
                "list_date": [date(2000, 1, 1)],
                "delist_date": [date(2009, 1, 1) if status == "D" else None],
                "is_hs": [None],
            }
        )

    def fetch_daily_cross_section(self, day: str) -> pl.DataFrame:
        self.daily_calls += 1
        return pl.DataFrame(
            {
                "ts_code": ["000001.SH", "000001.SZ"],
                "trade_date": [DAY, DAY],
                "open": [10.0, 11.0],
                "high": [11.0, 12.0],
                "low": [9.0, 10.0],
                "close": [10.0, 11.0],
                "pre_close": [10.0, 11.0],
                "chg": [0.0, 0.0],
                "pct_chg": [0.0, 0.0],
                "vol": [350.0, 400.0],
                "amount": [91.1234, 1000000000.0],
            }
        )

    def fetch_adjustment_cross_section(self, day: str) -> pl.DataFrame:
        self.adjustment_calls += 1
        return pl.DataFrame(
            {
                "ts_code": ["000001.SH", "000001.SZ"],
                "trade_date": [DAY, DAY],
                "adj_factor": [1.0, 1.5],
            }
        )


class Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeConnection:
    """SELECT-only fake covering the two SQL shapes used by the CLI."""

    def __init__(
        self,
        calendar_rows: list[tuple[date, str, bool]],
        publications: list[tuple[int, date, date]] | None = None,
    ) -> None:
        self.calendar_rows = calendar_rows
        self.publications = publications or []
        self.publication_row: Any = None
        self.queries: list[str] = []

    def transaction(self):
        return self

    def execute(self, sql: str, params: Any = None) -> Result:
        self.queries.append(sql)
        if sql.startswith("SET TRANSACTION"):
            return Result([])
        if "GROUP BY d.trade_date" in sql:
            start, end = params
            return Result(
                [
                    (day, exchange, 1, 1)
                    for day, exchange, opened in self.calendar_rows
                    if opened
                    and start <= day <= end
                    and any(a <= day <= b for _, a, b in self.publications)
                ]
            )
        if sql.startswith("SELECT version_id, start_date, end_date, content_sha256"):
            return Result([self.publication_row] if self.publication_row else [])
        batch = getattr(self, "stored_batch", None)
        for dataset in DATASETS:
            if batch is not None and f"FROM {dataset.table} WHERE version_id" in sql:
                rows = batch.frames[dataset]
                return Result(
                    [(rows.height,)]
                    if sql.startswith("SELECT count")
                    else list(rows.iter_rows())
                )
        if "trade_calendar" in sql:
            start, end = params
            return Result([row for row in self.calendar_rows if start <= row[0] <= end])
        if "publication" in sql:
            start, end = params
            return Result(
                [row for row in self.publications if row[1] <= end and row[2] >= start]
            )
        raise AssertionError(f"Unexpected fake SQL: {sql}")

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


class Connections:
    def __init__(self, reader: FakeConnection, writer: FakeConnection | None = None):
        self.reader = reader
        self.writer = writer
        self.roles: list[str] = []

    def __call__(self, role: str, environment: Any) -> FakeConnection:
        self.roles.append(role)
        if role == "READER":
            return self.reader
        if self.writer is None:
            raise AssertionError("WRITER connection must not be opened")
        return self.writer


def _all_calendar_rows(start: date, end: date, *, is_open: bool = True) -> list[Any]:
    rows = []
    day = start
    while day <= end:
        for exchange in ("SSE", "SZSE"):
            rows.append((day, exchange, is_open))
        day += timedelta(days=1)
    return rows


def _counts(batch: MarketBatch) -> dict[str, int]:
    return {dataset.table: batch.frames[dataset].height for dataset in DATASETS}


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: FixtureSource,
    connections: Connections,
) -> dict[str, Any]:
    created: dict[str, Any] = {"source": None, "publish": []}

    def source_factory(**_: Any) -> FixtureSource:
        created["source"] = source
        return source

    monkeypatch.setattr(validate, "postgres_environment", lambda _path: {})
    monkeypatch.setattr(validate, "connect_postgres", connections)
    monkeypatch.setattr(validate, "TushareSource", source_factory)
    return created


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, Any]:
    code = validate.main(argv)
    output = capsys.readouterr().out
    return code, json.loads(output)


def _explicit_argv(*, publish: bool = False, strict: bool = False) -> list[str]:
    argv = [
        "--dataset",
        "price-volume",
        "--start",
        DAY.isoformat(),
        "--end",
        DAY.isoformat(),
    ]
    if publish:
        argv.append("--publish")
    if strict:
        argv.append("--strict-pit")
    return argv


def test_unsupported_dataset_is_rejected_before_any_io(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("I/O must not run for an unsupported dataset")

    monkeypatch.setattr(validate, "postgres_environment", forbidden)
    monkeypatch.setattr(validate, "connect_postgres", forbidden)
    monkeypatch.setattr(validate, "TushareSource", forbidden)

    code, report = _run(capsys, ["--dataset", "fundamental", "--publish"])

    assert code == validate.EXIT_USAGE
    assert report["status"] == "UNSUPPORTED_DATASET"
    assert report["error"]["code"] == "UNSUPPORTED_DATASET"
    assert report["authorization"]["writer_used"] is False


def test_full_2010_coverage_is_up_to_date_without_source_or_writer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reader = FakeConnection(
        _all_calendar_rows(date(2010, 1, 1), DAY - timedelta(days=1), is_open=False)
        + _all_calendar_rows(DAY, LAST_DAY)
    )
    reader.publications = [(1, DAY, LAST_DAY)]
    connections = Connections(reader)
    created: dict[str, Any] = {}

    def source_factory(**_: Any) -> FixtureSource:
        created["called"] = True
        return FixtureSource()

    monkeypatch.setattr(validate, "postgres_environment", lambda _path: {})
    monkeypatch.setattr(validate, "connect_postgres", connections)
    monkeypatch.setattr(validate, "TushareSource", source_factory)

    code, report = _run(capsys, ["--dataset", "price-volume"])

    assert code == validate.EXIT_OK
    assert report["status"] == "UP_TO_DATE"
    assert report["coverage"]["fully_covered"] is True
    assert report["coverage"]["resolved_start"] == DAY.isoformat()
    assert report["coverage"]["resolved_end"] == LAST_DAY.isoformat()
    assert report["publication"]["state"] == "not_attempted"
    assert report["source_calls"] == 0
    assert "called" not in created
    assert connections.roles == ["READER"]


def _validate_with_source(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: FixtureSource,
    *,
    publish: bool = False,
    strict: bool = False,
    closed_calendar: bool = False,
) -> tuple[int, Any, Connections]:
    reader = FakeConnection(_all_calendar_rows(DAY, DAY, is_open=not closed_calendar))
    connections = Connections(reader)
    _wire(monkeypatch, source=source, connections=connections)
    code, report = _run(capsys, _explicit_argv(publish=publish, strict=strict))
    return code, report, connections


def test_nullable_stock_fields_pass_acceptance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    code, report, connections = _validate_with_source(monkeypatch, capsys, source)

    assert code == validate.EXIT_OK
    assert report["status"] == "VALIDATED"
    assert report["validation"]["nullable_schema_fields_allowed"] is True
    assert report["validation"]["period_kind"] == "TRADING"
    assert report["validation"]["digest"]["rows_match"] is True
    assert report["validation"]["digest"]["digest_matches_batch"] is True
    amount_key = f"{validate.DAILY.table}.amount"
    assert report["validation"]["decimal_types"][amount_key].startswith("DECIMAL")
    assert report["lineage"]["status"] == "RETROSPECTIVE_SOURCE_SNAPSHOT"
    assert report["lineage"]["strict_pit_provable"] is False
    assert report["future_lineage_caveat"]
    assert connections.roles == ["READER"]
    assert source.daily_calls == 1


def test_required_null_is_a_distinct_error_and_blocks_writer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    original = source.fetch_daily_cross_section

    def null_daily(day: str) -> pl.DataFrame:
        return original(day).with_columns(pl.lit(None, dtype=pl.Float64).alias("close"))

    source.fetch_daily_cross_section = null_daily  # type: ignore[method-assign]
    code, report, connections = _validate_with_source(
        monkeypatch, capsys, source, publish=True
    )

    assert code == validate.EXIT_DATA_CONTRACT
    assert report["status"] == "REJECTED"
    assert report["error"]["code"] == "NULL_DATA"
    assert report["error"]["class"] == "NullDataError"
    assert report["authorization"]["writer_used"] is False
    assert connections.roles == ["READER"]


def test_duplicate_business_key_is_a_distinct_error_and_blocks_writer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    original = source.fetch_daily_cross_section

    def duplicate_daily(day: str) -> pl.DataFrame:
        frame = original(day)
        return pl.concat([frame, frame.head(1)], how="vertical_relaxed")

    source.fetch_daily_cross_section = duplicate_daily  # type: ignore[method-assign]
    code, report, connections = _validate_with_source(
        monkeypatch, capsys, source, publish=True
    )

    assert code == validate.EXIT_DATA_CONTRACT
    assert report["error"]["code"] == "DUPLICATE_DATA"
    assert report["error"]["class"] == "DuplicateDataError"
    assert connections.roles == ["READER"]


def test_future_leakage_precedes_other_rejects_and_has_own_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    original = source.fetch_daily_cross_section

    def future_daily(day: str) -> pl.DataFrame:
        return original(day).with_columns(
            pl.lit(DAY + timedelta(days=1), dtype=pl.Date).alias("trade_date"),
            pl.lit(None, dtype=pl.Float64).alias("close"),
        )

    source.fetch_daily_cross_section = future_daily  # type: ignore[method-assign]
    code, report, connections = _validate_with_source(
        monkeypatch, capsys, source, publish=True
    )

    assert code == validate.EXIT_FUTURE_LEAKAGE
    assert report["error"]["code"] == "FUTURE_LEAKAGE"
    assert report["error"]["class"] == "FutureLeakageError"
    assert connections.roles == ["READER"]


def test_full_holiday_period_is_distinguished_from_empty_open_day(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource(closed=True)
    code, report, connections = _validate_with_source(
        monkeypatch,
        capsys,
        source,
        closed_calendar=True,
    )

    assert code == validate.EXIT_OK
    assert report["status"] == "NO_TRADING_DAYS"
    assert report["validation"]["period_kind"] == "FULL_HOLIDAY"
    assert report["tested"]["open_days"] == 0
    assert connections.roles == ["READER"]


class PublishSpy:
    def __init__(
        self,
        *,
        version: int = 11,
        zero_counts: bool = False,
        publish_row_counts: dict[str, int] | None = None,
        set_publication_row: bool = True,
    ) -> None:
        self.version = version
        self.zero_counts = zero_counts
        self.publish_row_counts = publish_row_counts
        self.set_publication_row = set_publication_row
        self.calls: list[MarketBatch] = []

    def __call__(
        self, connection: FakeConnection, batch: MarketBatch
    ) -> tuple[int, dict[str, int]]:
        self.calls.append(batch)
        connection.stored_batch = batch
        counts = (
            dict.fromkeys(_counts(batch), 0) if self.zero_counts else _counts(batch)
        )
        if self.set_publication_row:
            stored = self.publish_row_counts if self.publish_row_counts else counts
            connection.publication_row = (
                self.version,
                batch.start
                if not self.zero_counts
                else batch.start + timedelta(days=1),
                batch.end if not self.zero_counts else batch.end + timedelta(days=1),
                batch.digest() if not self.zero_counts else "a" * 64,
                stored,
            )
        return self.version, counts


def test_publish_collects_once_validates_same_content_and_verifies_readback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    reader = FakeConnection(_all_calendar_rows(DAY, DAY))
    writer = FakeConnection(_all_calendar_rows(DAY, DAY))
    connections = Connections(reader, writer)
    _wire(monkeypatch, source=source, connections=connections)
    spy = PublishSpy()
    monkeypatch.setattr(validate, "publish_market", spy)

    code, report = _run(capsys, _explicit_argv(publish=True))

    assert code == validate.EXIT_OK
    assert report["status"] == "PUBLISHED"
    assert report["publication"]["state"] == "verified"
    assert report["publication"]["version"] == 11
    assert report["publication"]["idempotent"] is False
    assert report["publication"]["inserted_total"] > 0
    assert report["authorization"]["writer_used"] is True
    assert connections.roles == ["READER", "WRITER"]
    assert source.trade_cal_calls == 2
    assert source.stock_calls == 6
    assert source.daily_calls == 1
    assert source.adjustment_calls == 1
    assert report["source_calls"] == 10
    assert len(spy.calls) == 1
    assert spy.calls[0].digest() == report["validation"]["digest"]["batch"]
    assert any("publication" in query for query in writer.queries)


def test_publish_marks_zero_row_replay_as_idempotent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    reader = FakeConnection(_all_calendar_rows(DAY, DAY))
    writer = FakeConnection(_all_calendar_rows(DAY, DAY))
    connections = Connections(reader, writer)
    _wire(monkeypatch, source=source, connections=connections)
    spy = PublishSpy(
        zero_counts=True,
        publish_row_counts={
            "market.stock_snapshot": 4,
            "market.trade_calendar": 2,
            "market.stock_daily": 2,
            "market.stock_adjustment": 2,
        },
    )
    monkeypatch.setattr(validate, "publish_market", spy)

    code, report = _run(capsys, _explicit_argv(publish=True))

    assert code == validate.EXIT_OK
    assert report["status"] == "NO_CHANGES"
    assert report["publication"]["idempotent"] is True
    assert report["publication"]["inserted_total"] == 0
    assert len(spy.calls) == 1


def test_post_commit_verification_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    reader = FakeConnection(_all_calendar_rows(DAY, DAY))
    writer = FakeConnection(_all_calendar_rows(DAY, DAY))
    connections = Connections(reader, writer)
    _wire(monkeypatch, source=source, connections=connections)
    spy = PublishSpy(set_publication_row=False)
    monkeypatch.setattr(validate, "publish_market", spy)

    code, report = _run(capsys, _explicit_argv(publish=True))

    assert code == validate.EXIT_VERIFICATION
    assert report["status"] == "PUBLICATION_VERIFICATION_FAILED"
    assert report["publication"]["state"] == "committed_unknown"
    assert report["publication"]["version"] == 11
    assert report["error"]["code"] == "PUBLICATION_VERIFICATION_FAILED"
    assert len(spy.calls) == 1


def test_strict_pit_rejects_before_writer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FixtureSource()
    reader = FakeConnection(_all_calendar_rows(DAY, DAY))
    connections = Connections(reader)
    _wire(monkeypatch, source=source, connections=connections)
    spy = PublishSpy()
    monkeypatch.setattr(validate, "publish_market", spy)

    code, report = _run(capsys, _explicit_argv(publish=True, strict=True))

    assert code == validate.EXIT_PIT_NOT_PROVABLE
    assert report["status"] == "REJECTED"
    assert report["error"]["code"] == "PIT_NOT_PROVABLE"
    assert report["lineage"]["historical_snapshot"] is True
    assert report["authorization"]["writer_used"] is False
    assert connections.roles == ["READER"]
    assert spy.calls == []
