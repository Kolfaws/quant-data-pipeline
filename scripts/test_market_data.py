"""Regression tests for the shared command using the real publisher contract."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import market_data as cli

pytest.importorskip("psycopg")

import sync_market_from_postgres as local  # noqa: E402
import validate_publish_market as pg  # noqa: E402

DAY = date(2010, 1, 4)
VERSION = 7
SOURCE = {
    "publication_version": VERSION,
    "start": "2010-01-01",
    "end": "2010-01-08",
    "visibility": cli.PIT_VISIBILITY,
}


@pytest.fixture(autouse=True)
def logs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "results"
    monkeypatch.setattr(cli, "LOG_ROOT", root)
    return root


@pytest.fixture
def sync_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def sync_market(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            **SOURCE,
            "mode": kwargs["mode"],
            "backup": None,
            "counts": {"fact_daily": {"inserted": 2, "unchanged": 1, "local_only": 0}},
        }

    monkeypatch.setattr(local, "sync_market", sync_market)
    return calls


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    exit_code = cli.main(list(args))
    return exit_code, json.loads(capsys.readouterr().out)


def publish(config: pg.RunConfig, state: pg.ReportState) -> None:
    assert config.publish
    state.status = "PUBLISHED"
    state.start = state.end = DAY
    state.publication.update(
        state="verified", version=VERSION, inserted={"market.fact_daily": 1}
    )


def already_published(config: pg.RunConfig, state: pg.ReportState) -> None:
    state.status = "UP_TO_DATE"
    state.start = state.end = DAY
    state.coverage = {"publication_versions": [4, VERSION, 2]}


def test_postgres_history_never_syncs_duckdb(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import market_duckdb_cutover
    import market_rebuild
    import market_vendor_qfq
    from data_pipeline.sources import tushare_src

    first = date(2011, 1, 1)
    last = date(2011, 1, 31)
    revisions: list[tuple[date, date, int]] = []

    def publish_month(config: pg.RunConfig, state: pg.ReportState) -> None:
        assert (config.scope, config.start, config.end) == ("2010+", first, last)
        publish(config, state)

    def publish_vendor(
        environment: dict[str, str],
        source: object,
        start: date,
        end: date,
        raw_version: int,
    ) -> tuple[int, int]:
        revisions.append((start, end, raw_version))
        return VERSION + 1, 1

    def reject_local(*args: Any, **kwargs: Any) -> None:
        pytest.fail("PostgreSQL history must not touch any local DuckDB")

    monkeypatch.setattr(pg, "execute", publish_month)
    monkeypatch.setattr(tushare_src, "TushareSource", lambda **kwargs: object())
    monkeypatch.setattr(
        market_duckdb_cutover, "ensure_retention_schema", lambda env: None
    )
    monkeypatch.setattr(market_vendor_qfq, "publish_vendor_month", publish_vendor)
    monkeypatch.setattr(market_rebuild, "resolve_source", reject_local)
    monkeypatch.setattr(market_rebuild, "sync_recent", reject_local)

    exit_code, report = run(
        capsys,
        "update",
        "--scope",
        "2010+",
        "--start",
        first.isoformat(),
        "--end",
        last.isoformat(),
        "--publish",
        "--sync-env",
        "prod",
    )
    assert exit_code == 0
    assert report["postgresql"]["status"] == report["vendor_qfq"]["status"] == "PASS"
    assert report["duckdb"]["reason"] == "POSTGRES_HISTORY_ONLY"
    assert revisions == [(first, last, VERSION)]


def test_update_publishes_then_appends_the_full_fixed_version(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sync_calls: list,
) -> None:
    monkeypatch.setattr(pg, "execute", publish)
    code, report = run(capsys, "update", "--publish")
    assert code == 0
    assert report["status"] == "PASS"
    assert report["postgresql"]["counts"] == {"market.fact_daily": 1}
    assert report["duckdb"]["counts"]["fact_daily"]["inserted"] == 2
    assert sync_calls == [
        {
            "env": "test",
            "start": None,
            "end": None,
            "version": VERSION,
            "apply": True,
            "mode": "append",
            "env_file": None,
        }
    ]


@pytest.mark.parametrize(
    ("flags", "pg_reason", "local_reason"),
    [
        ([], "UP_TO_DATE", "NOT_PUBLISHED"),
        (["--publish", "--no-sync"], "UP_TO_DATE", "SYNC_DISABLED"),
        (["--publish", "--strict-pit"], "PIT_NOT_PROVABLE", "PG_BLOCKED"),
    ],
)
def test_up_to_date_respects_requested_write_and_pit_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sync_calls: list,
    flags: list[str],
    pg_reason: str,
    local_reason: str,
) -> None:
    monkeypatch.setattr(pg, "execute", already_published)
    code, report = run(capsys, "update", *flags)
    assert code == int(pg_reason == "PIT_NOT_PROVABLE")
    assert report["postgresql"]["reason"] == pg_reason
    assert report["duckdb"]["reason"] == local_reason
    assert sync_calls == []


def test_up_to_date_can_still_repair_the_local_database(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sync_calls: list,
) -> None:
    monkeypatch.setattr(pg, "execute", already_published)
    code, report = run(capsys, "update", "--publish")
    assert code == 0
    assert report["postgresql"]["version"] == VERSION
    assert sync_calls[0]["version"] == VERSION


class NewFailure(pg.PublicationError):
    code = "NEW_PROVIDER_STATUS"


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (pg.NullDataError, "SOURCE_NULL"),
        (pg.DuplicateDataError, "DUPLICATE_KEY"),
        (pg.FutureLeakageError, "INFO_LEAKAGE"),
        (NewFailure, "REVIEW_REQUIRED"),
    ],
)
def test_failed_acceptance_stops_before_sync(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sync_calls: list,
    failure: type[pg.PublicationError],
    reason: str,
) -> None:
    def reject(config: pg.RunConfig, state: pg.ReportState) -> None:
        raise failure("test-only sensitive provider detail")

    monkeypatch.setattr(pg, "execute", reject)
    code, report = run(capsys, "update", "--publish")
    assert code == 1
    assert report["status"] == "FAILALL"
    assert report["postgresql"]["reason"] == reason
    assert report["duckdb"]["status"] == "SKIPPED"
    assert sync_calls == []
    assert "sensitive provider detail" not in json.dumps(report)
    if reason == "REVIEW_REQUIRED":
        assert report["postgresql"]["reason_detail"]["reported_code"] == failure.code


@pytest.mark.parametrize("command", [("sync", "--apply"), ("update", "--publish")])
def test_local_conflict_reports_verified_pg_and_no_partial_writes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
) -> None:
    monkeypatch.setattr(pg, "execute", publish)

    def conflict(**kwargs: Any) -> None:
        error = local.SyncError("VALUE_CONFLICT", {"fact_daily": 3})
        error.stage = "duckdb"
        error.source = SOURCE
        raise error

    monkeypatch.setattr(local, "sync_market", conflict)
    code, report = run(capsys, *command)
    assert code == 1
    assert report["status"] == "FAILPART"
    assert report["postgresql"]["status"] == "PASS"
    assert report["duckdb"]["status"] == "FAILALL"
    assert report["duckdb"]["reason"] == "VALUE_CONFLICT"
    assert "counts" not in report["duckdb"]
    assert report["retry"]["version"] == VERSION


def test_sync_preview_reports_both_stages(
    capsys: pytest.CaptureFixture[str], sync_calls: list
) -> None:
    code, report = run(capsys, "sync")
    assert code == 0
    assert report["postgresql"]["reason"] == "SNAPSHOT_VERIFIED"
    assert report["duckdb"]["reason"] == "PREVIEW"
    assert not sync_calls[0]["apply"]
    assert report["duckdb"]["counts"]["fact_daily"]["inserted"] == 2


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["sync", "--mode", "override"], "INVALID_ARGUMENT"),
        (["sync", "--apply", "--env", "prod"], "UNAUTHORIZED_WRITE"),
        (["update", "--publish", "--sync-env", "prod"], "UNAUTHORIZED_WRITE"),
        (["update", "--dataset", "macro"], "UNSUPPORTED_DATASET"),
    ],
)
def test_guards_precede_database_access(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    reason: str,
) -> None:
    def forbidden(name: str) -> None:
        pytest.fail(f"Unexpected database module import {name}")

    monkeypatch.setattr(cli, "import_module", forbidden)
    _, report = run(capsys, *args)
    assert report["duckdb"]["reason"] == reason


def test_fixed_reason_catalog_and_log_replay(
    capsys: pytest.CaptureFixture[str], logs: Path, sync_calls: list
) -> None:
    assert cli.main(["reasons", "NULL_DATA", "NEW_CODE"]) == 0
    catalog = capsys.readouterr().out
    assert "SOURCE_NULL" in catalog
    assert "REVIEW_REQUIRED (NEW_CODE)" in catalog
    _, report = run(capsys, "sync")
    run_id = report["run_id"]
    assert json.loads((logs / f"{run_id}.json").read_text(encoding="utf-8")) == report
    assert cli.main(["report", run_id, "--write"]) == 0
    assert (logs / f"{run_id}.md").read_text(
        encoding="utf-8"
    ) == capsys.readouterr().out
    assert cli.main(["report", "../escape", "--write"]) == 2


def test_log_failure_preserves_commit_evidence(
    capsys: pytest.CaptureFixture[str], logs: Path, sync_calls: list
) -> None:
    logs.write_text("Not a directory", encoding="utf-8")
    code, report = run(capsys, "sync", "--apply")
    assert code == 1
    assert report["status"] == "FAILPART"
    assert report["log_error"] == "LOG_WRITE_FAILED"
    assert report["duckdb"]["applied"]
    assert len(sync_calls) == 1
