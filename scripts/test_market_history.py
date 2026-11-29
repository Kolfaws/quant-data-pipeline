"""Offline regression checks for the long-history and archive boundaries."""

from datetime import UTC, date, datetime

import duckdb
import polars as pl
import pytest

import market_duckdb_cutover as cutover
from data_pipeline.postgres_market import (
    STOCK_CODE_CHANGES,
    StockCodeChange,
    _align_stock_alias,
)
from init_market_db import init_schema
from market_history import HistoryError, month_spans
from market_vendor_qfq import _accept_vendor, vendor_day


def test_month_spans_include_leap_day_and_partial_month() -> None:
    assert list(month_spans(date(2020, 2, 27), date(2020, 4, 4))) == [
        (date(2020, 2, 27), date(2020, 2, 29)),
        (date(2020, 3, 1), date(2020, 3, 31)),
        (date(2020, 4, 1), date(2020, 4, 4)),
    ]


@pytest.mark.parametrize("change", STOCK_CODE_CHANGES)
def test_alias_only_removes_identical_vendor_duplicates(
    change: StockCodeChange,
) -> None:
    day = date(2010, 1, 4)
    bars = pl.DataFrame(
        {
            "ts_code": [change.historical_code, change.replacement_code],
            "trade_date": [day, day],
            "close": [1.5, 1.5],
        }
    )
    factors = pl.DataFrame(
        {"ts_code": [change.replacement_code], "trade_date": [day], "adj_factor": [2.0]}
    )
    actual, adjustments, changed = _align_stock_alias(day, bars, factors, change)
    assert changed
    assert actual["ts_code"].to_list() == [change.historical_code]
    assert adjustments.filter(pl.col("ts_code") == change.historical_code)[
        "adj_factor"
    ].to_list() == [2.0]
    new_code_only = bars.filter(pl.col("ts_code") == change.replacement_code)
    rekeyed, _, changed = _align_stock_alias(day, new_code_only, factors, change)
    assert changed and rekeyed.equals(actual)
    conflict = bars.with_columns(pl.Series("close", [1.5, 1.6]))
    with pytest.raises(ValueError, match="alias price"):
        _align_stock_alias(day, conflict, factors, change)


class VendorSource:
    def __init__(self, dates: list[str]) -> None:
        self.dates = dates

    def _call(self, endpoint: str, **kwargs: str) -> pl.DataFrame:
        assert endpoint == "stk_factor"
        assert kwargs["trade_date"] == "20200102"
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * len(self.dates),
                "trade_date": self.dates,
                "open_qfq": [1.0] * len(self.dates),
                "high_qfq": [2.0] * len(self.dates),
                "low_qfq": [1.0] * len(self.dates),
                "close_qfq": [1.5] * len(self.dates),
                "pre_close_qfq": [None] * len(self.dates),
            }
        )


def test_vendor_day_separates_future_duplicates_and_missing() -> None:
    day = date(2020, 1, 2)
    assert vendor_day(VendorSource(["20200102"]), day, {"000001.SZ"}).height == 1
    for dates, expected, code in (
        (["20200103"], {"000001.SZ"}, "INFO_LEAKAGE"),
        (["20200102", "20200102"], {"000001.SZ"}, "DUPLICATE_KEY"),
        (["20200102"], {"000001.SZ", "000002.SZ"}, "QFQ_COVERAGE_GAP"),
    ):
        with pytest.raises(HistoryError, match=code):
            vendor_day(VendorSource(dates), day, expected)


def test_vendor_acceptance_can_stage_multiple_days() -> None:
    observed = datetime(2026, 11, 28, tzinfo=UTC)
    first = vendor_day(VendorSource(["20200102"]), date(2020, 1, 2), {"000001.SZ"})
    following = first.with_columns(pl.lit(date(2020, 1, 3)).alias("trade_date"))
    _accept_vendor([(observed, first), (observed, following)], 13, 2)


def test_vendor_alias_preserves_the_source_and_checks_unadjusted_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    change = STOCK_CODE_CHANGES[0]
    source = VendorSource(["20200102"])
    day = date(2011, 1, 4)
    frame = source._call("stk_factor", trade_date="20200102").with_columns(
        pl.lit(change.replacement_code).alias("ts_code"),
        pl.lit("20110104").alias("trade_date"),
        pl.lit(2.0).alias("open"),
        pl.lit(3.0).alias("high"),
        pl.lit(1.0).alias("low"),
        pl.lit(2.5).alias("close"),
    )
    monkeypatch.setattr(source, "_call", lambda *_args, **_kwargs: frame)
    codes = {change.historical_code}
    result = vendor_day(
        source, day, codes, {change.historical_code: [2.0, 3.0, 1.0, 2.5]}
    )
    assert result.select("ts_code", "source_ts_code").row(0) == (
        change.historical_code,
        change.replacement_code,
    )
    with pytest.raises(HistoryError, match="QFQ_COVERAGE_GAP"):
        vendor_day(source, day, codes, {change.historical_code: [2.0, 3.0, 1.0, 2.4]})


def test_cutover_requires_verified_archive_and_unchanged_original(
    tmp_path, monkeypatch
) -> None:
    original = tmp_path / "market.duckdb"
    candidate = tmp_path / "candidate.duckdb"
    with duckdb.connect(str(original)) as con:
        init_schema(con)
        con.execute(
            "INSERT INTO fact_daily (ts_code,trade_date,close) VALUES ('000001.SZ',DATE '2010-01-04',12)"
        )
    receipt = cutover.backup_legacy(original)
    assert receipt.backup.read_bytes() == original.read_bytes()
    candidate.write_bytes(b"test-only candidate")

    def reject(*args) -> None:
        raise HistoryError("ARCHIVE_VERIFICATION_FAILED", "archive")

    monkeypatch.setattr(cutover, "_verify_archive", reject)
    with pytest.raises(HistoryError, match="ARCHIVE_VERIFICATION_FAILED"):
        cutover.replace_market(candidate, receipt, {})
    assert original.read_bytes() == receipt.backup.read_bytes()
    monkeypatch.setattr(cutover, "_verify_archive", lambda *args: None)
    with original.open("ab") as file:
        file.write(b"changed after archival")
    fresh = original.read_bytes()
    with pytest.raises(HistoryError, match="ARCHIVE_SOURCE_CHANGED"):
        cutover.replace_market(candidate, receipt, {})
    assert original.read_bytes() == fresh


def test_cutover_keeps_readable_legacy_backup(tmp_path, monkeypatch) -> None:
    original = tmp_path / "market.duckdb"
    candidate = tmp_path / "candidate.duckdb"
    for path, day in ((original, date(2010, 1, 4)), (candidate, date(2020, 1, 2))):
        with duckdb.connect(str(path)) as con:
            init_schema(con)
            con.execute(
                "INSERT INTO fact_daily (ts_code,trade_date,close) VALUES ('000001.SZ',?,12)",
                [day],
            )
    receipt = cutover.backup_legacy(original)
    monkeypatch.setattr(cutover, "_verify_archive", lambda *args: None)
    cutover.replace_market(candidate, receipt, {})
    assert cutover.file_sha256(receipt.backup) == receipt.sha256
    with duckdb.connect(str(original), read_only=True) as con:
        assert con.execute("SELECT trade_date FROM fact_daily").fetchall() == [
            (date(2020, 1, 2),)
        ]


def test_native_replacement_failure_preserves_recovery_receipt(
    tmp_path, monkeypatch
) -> None:
    original = tmp_path / "market.duckdb"
    candidate = tmp_path / "candidate.duckdb"
    with duckdb.connect(str(original)) as con:
        init_schema(con)
        con.execute(
            "INSERT INTO fact_daily (ts_code,trade_date,close) "
            "VALUES ('000001.SZ',DATE '2010-01-04',12)"
        )
    receipt = cutover.backup_legacy(original)
    candidate.write_bytes(b"test candidate")
    monkeypatch.setattr(cutover, "_verify_archive", lambda *args: None)

    def partial_replacement(*args):
        failure = OSError("native replacement failed partway")
        failure.winerror = 1176
        raise failure

    monkeypatch.setattr(cutover, "_replace_file", partial_replacement)
    with pytest.raises(HistoryError, match="CUTOVER_STATE_UNKNOWN") as caught:
        cutover.replace_market(candidate, receipt, {})
    assert caught.value.evidence["sha256"] == cutover.file_sha256(receipt.backup)
