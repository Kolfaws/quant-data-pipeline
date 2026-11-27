"""Run the existing market publisher and synchronize its verified snapshot."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import uuid4

DATASET = "price-volume"
DATASET_LABELS = {
    DATASET: "量价数据-Daily",
    "fundamental": "基本面数据",
    "macro": "宏观数据",
    "capital-flow": "资金流数据",
    "alternative": "另类数据",
    "factor": "因子数据",
}
LOG_ROOT = Path(__file__).resolve().parents[1] / "logs" / "market-data"
PIT_VISIBILITY = "historical_source_snapshot_not_strict_pit"

# This catalog also supplies the human reference printed by "reasons".
REASONS = {
    "REVIEW_REQUIRED": ("流程", "原因尚未登记。请按 run_id 核查阶段和原始原因码。"),
    "INVALID_ARGUMENT": ("参数", "起止日期须成对，区间覆盖还须显式应用。"),
    "INVALID_RANGE": ("更新", "更新区间超出当前研究库或单批日期限制。"),
    "UNSUPPORTED_DATASET": ("参数", "该数据集尚未接入更新和同步。"),
    "SOURCE_NULL": ("数据验收", "主键或必填字段出现空值。"),
    "DUPLICATE_KEY": ("数据验收", "同一业务主键出现多条记录。"),
    "INFO_LEAKAGE": ("更新验收", "记录含未来日期或超出标的上市区间。"),
    "PIT_NOT_PROVABLE": ("可见性", "历史快照缺少严格时点可用性证据。"),
    "RANGE_ALIGNMENT": ("同步验收", "日期、日线与复权键或覆盖范围无法对齐。"),
    "CALENDAR_MISMATCH": ("交易日历", "沪深日历缺失或开市状态不一致。"),
    "VALUE_CONFLICT": ("DuckDB", "本地与发布快照同键不同值。"),
    "LOCAL_RESEARCH_BLOCKED": ("DuckDB", "区间覆盖遇到本地因子、派生数据或研究表。"),
    "NO_DATA": ("更新验收", "开市日行情缺失或缺少配对的复权因子。"),
    "INVALID_MARKET_DATA": ("更新验收", "量价、复权因子或参考数据不符合字段约束。"),
    "VALIDATION_FAILED": ("更新验收", "隔离 DuckDB 的读回结果未通过核对。"),
    "ACCEPTANCE_FAILED": ("更新验收", "隔离 DuckDB 验收过程失败。"),
    "SOURCE_ROW_LIMIT": ("Tushare", "响应命中行数上限，批次完整性无法确认。"),
    "SOURCE_ERROR": ("Tushare", "行情源请求失败。"),
    "CONFIG_ERROR": ("配置", "运行环境、数据库角色或目标路径缺失或不符合约束。"),
    "DATABASE_ERROR": ("PostgreSQL", "数据库连接或读取失败。"),
    "SCHEMA_UNAVAILABLE": ("数据契约", "数据库缺少所需的表、列或契约版本。"),
    "PUBLISH_FAILED": ("PostgreSQL", "发布事务失败。按返回的提交状态核对后再重试。"),
    "PUBLICATION_VERIFICATION_FAILED": (
        "PostgreSQL",
        "提交后的版本或行数未通过读回核对。",
    ),
    "NO_PUBLICATION": ("PostgreSQL", "指定版本记录不存在或没有已发布版本。"),
    "NO_PUBLISHED_VERSION": ("PostgreSQL", "更新结果未提供可用于同步的已确认版本。"),
    "SNAPSHOT_CORRUPT": ("Parquet 快照", "清单、哈希、列类型或行数校验失败。"),
    "DUCKDB_BUSY": ("DuckDB", "目标库有冲突的连接或事务。"),
    "BACKUP_FAILED": ("DuckDB", "覆盖前的备份创建或核对失败。"),
    "WRITE_STATE_UNKNOWN": ("DuckDB", "事务提交或回滚结果未确认。先核对目标库。"),
    "UNAUTHORIZED_WRITE": ("参数", "正式 DuckDB 写入缺少 --confirm-prod。"),
    "LOG_WRITE_FAILED": (
        "日志",
        "结果日志写入失败。先按 stdout 核对结果，再决定是否重试。",
    ),
    "DEPENDENCY_UNAVAILABLE": ("运行环境", "脚本依赖无法导入，请检查 postgres extra。"),
    "NOT_ATTEMPTED": ("流程", "该阶段尚未执行。"),
    "PG_BLOCKED": ("流程", "PostgreSQL 或输入验收失败，跳过本地同步。"),
    "SYNC_DISABLED": ("流程", "已使用 --no-sync 跳过本地同步。"),
    "NOT_PUBLISHED": ("流程", "仅验收模式，跳过发布后的写入。"),
    "UP_TO_DATE": ("PostgreSQL", "请求区间已经发布。"),
    "VALIDATED": ("更新验收", "隔离 DuckDB 验收通过。"),
    "PUBLISHED": ("PostgreSQL", "发布与读回核对完成。"),
    "NO_CHANGES": ("PostgreSQL", "相同行已发布，确认版本后未新增数据。"),
    "NO_TRADING_DAYS": ("交易日历", "请求区间没有交易日。"),
    "SNAPSHOT_VERIFIED": ("PostgreSQL", "固定发布版本的研究快照已通过验收。"),
    "SYNCED": ("DuckDB", "同步事务完成。"),
    "PREVIEW": ("DuckDB", "只读差异检查完成。"),
}
ALIASES = {
    "NULL_DATA": "SOURCE_NULL",
    "DUPLICATE_DATA": "DUPLICATE_KEY",
    "FUTURE_LEAKAGE": "INFO_LEAKAGE",
    "INTERNAL_ERROR": "REVIEW_REQUIRED",
}
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
DETAIL_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}\Z")
RUN_ID = re.compile(r"[a-f0-9]{32}\Z")


def reason_for(value: str | None) -> dict[str, str]:
    raw = value if isinstance(value, str) and CODE.fullmatch(value) else None
    canonical = ALIASES.get(raw, raw)
    if canonical not in REASONS:
        canonical = "REVIEW_REQUIRED"
    source, meaning = REASONS[canonical]
    result = {"code": canonical, "source": source, "meaning": meaning}
    if raw and raw != canonical:
        result["reported_code"] = raw
    return result


def stage(status: str, code: str | None, **data: Any) -> dict[str, Any]:
    reason = reason_for(code)
    return {"status": status, "reason": reason["code"], "reason_detail": reason, **data}


def error_details(details: Any) -> dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    result = {
        key: value
        for key, value in details.items()
        if isinstance(key, str)
        and DETAIL_KEY.fullmatch(key)
        and type(value) is int
        and value >= 0
    }
    tables = details.get("tables")
    if isinstance(tables, list):
        result["tables"] = [
            t for t in tables if isinstance(t, str) and DETAIL_KEY.fullmatch(t)
        ]
    return result


def source_identity(result: dict[str, Any]) -> dict[str, Any]:
    version = result["publication_version"]
    start = date.fromisoformat(result["start"])
    end = date.fromisoformat(result["end"])
    if (
        type(version) is not int
        or version < 1
        or start > end
        or result["visibility"] != PIT_VISIBILITY
    ):
        raise ValueError("Invalid verified snapshot")
    return {
        "version": version,
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "visibility": PIT_VISIBILITY,
    }


def sync(
    report: dict[str, Any],
    *,
    env: str,
    start: date | None,
    end: date | None,
    version: int | None,
    apply: bool,
    mode: str,
    env_file: Path | None,
) -> None:
    target = {"env": env, "mode": mode, "applied": False}
    identity: dict[str, Any] = {}
    try:
        module = import_module("sync_market_from_postgres")
    except ImportError:
        report["duckdb"] = stage("FAILALL", "DEPENDENCY_UNAVAILABLE", **target)
        return

    try:
        result = module.sync_market(
            env=env,
            start=start,
            end=end,
            version=version,
            apply=apply,
            mode=mode,
            env_file=env_file,
        )
    except module.SyncError as exc:
        if exc.source is not None:
            identity = source_identity(exc.source)
        failure = stage("FAILALL", exc.code, details=error_details(exc.details))
        if report["command"] == "sync" and exc.stage == "postgresql":
            report["postgresql"] = failure
            report["duckdb"] = stage("SKIPPED", "PG_BLOCKED", **target)
            return
        report["duckdb"] = {**failure, **target, **identity}
        if exc.code != "WRITE_STATE_UNKNOWN":
            retry_version = identity.get("version", version)
            if retry_version is not None:
                report["retry"] = {
                    "version": retry_version,
                    "range": identity.get("range") or date_range(start, end),
                    "env": env,
                    "mode": mode,
                    "apply": apply,
                }
    except Exception:
        report["duckdb"] = stage("FAILALL", "REVIEW_REQUIRED", **target)
    else:
        try:
            identity = source_identity(result)
            counts = result["counts"]
            if mode != result["mode"] or (
                version is not None and identity["version"] != version
            ):
                raise ValueError("Unexpected sync result")
            if not isinstance(counts, dict) or not counts:
                raise ValueError("Missing per-table counts")
            backup = result["backup"]
        except (KeyError, TypeError, ValueError):
            report["duckdb"] = stage("FAILALL", "REVIEW_REQUIRED", **target)
            return
        report["duckdb"] = stage(
            "PASS",
            "SYNCED" if apply else "PREVIEW",
            **{**target, "applied": apply},
            **identity,
            counts=counts,
            backup=Path(backup).name if backup else None,
        )

    if report["command"] == "sync" and identity:
        report["postgresql"] = stage("PASS", "SNAPSHOT_VERIFIED", **identity)


def date_range(start: date | None, end: date | None) -> dict[str, str] | None:
    if start is None or end is None:
        return None
    return {"start": start.isoformat(), "end": end.isoformat()}


def update(args: argparse.Namespace, report: dict[str, Any]) -> None:
    try:
        publisher = import_module("validate_publish_market")
    except ImportError:
        report["postgresql"] = stage("FAILALL", "DEPENDENCY_UNAVAILABLE")
        report["duckdb"] = stage("SKIPPED", "PG_BLOCKED")
        return

    config = publisher.RunConfig(
        DATASET, args.start, args.end, args.publish, args.strict_pit, args.env_file
    )
    state = publisher.ReportState(
        DATASET, publish_requested=args.publish, strict_pit=args.strict_pit
    )
    try:
        publisher.execute(config, state)
    except Exception as exc:
        publisher._apply_error(state, exc)
        payload = state.error or {}
        report["postgresql"] = stage(
            "FAILALL",
            payload.get("code"),
            range=date_range(state.start, state.end),
            publication_state=state.publication["state"],
            version=state.publication["version"],
            details=error_details(payload.get("details")),
        )
        report["duckdb"] = stage("SKIPPED", "PG_BLOCKED")
        return

    status = state.status
    span = date_range(state.start, state.end)
    if state.tested:
        report["validation"] = {
            "tested": state.tested,
            "checks": state.validation,
            "lineage": state.lineage,
        }
    if status in {"VALIDATED", "NO_TRADING_DAYS"}:
        report["postgresql"] = stage("SKIPPED", status, range=span)
        report["duckdb"] = stage("SKIPPED", "NOT_PUBLISHED")
        return
    if status == "UP_TO_DATE":
        if args.strict_pit:
            report["postgresql"] = stage("FAILALL", "PIT_NOT_PROVABLE", range=span)
            report["duckdb"] = stage("SKIPPED", "PG_BLOCKED")
            return
        version = max(
            (state.coverage or {}).get("publication_versions", []), default=None
        )
        counts = None
    elif status in {"PUBLISHED", "NO_CHANGES"} and state.publication["state"] in {
        "verified",
        "verified_no_change",
    }:
        version = state.publication["version"]
        counts = state.publication["inserted"]
    else:
        report["postgresql"] = stage("FAILALL", "REVIEW_REQUIRED")
        report["duckdb"] = stage("SKIPPED", "PG_BLOCKED")
        return
    if type(version) is not int or version < 1:
        report["postgresql"] = stage("FAILALL", "NO_PUBLISHED_VERSION", range=span)
        report["duckdb"] = stage("SKIPPED", "PG_BLOCKED")
        return

    report["postgresql"] = stage(
        "PASS",
        status,
        version=version,
        counts=counts,
        range=span,
        visibility=PIT_VISIBILITY,
    )
    if not args.publish or args.no_sync:
        report["duckdb"] = stage(
            "SKIPPED", "SYNC_DISABLED" if args.no_sync else "NOT_PUBLISHED"
        )
        return

    # An automatic update can publish one missing segment. Let sync resolve the
    # full calendar span of that same version to repair earlier local gaps too.
    sync(
        report,
        env=args.sync_env,
        start=args.start,
        end=args.end,
        version=version,
        apply=True,
        mode="append",
        env_file=args.env_file,
    )


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="验收、发布与同步 A 股日频量价")
    commands = root.add_subparsers(dest="command", required=True)
    update_parser = commands.add_parser("update", help="验收并按授权发布和同步")
    sync_parser = commands.add_parser("sync", help="从已发布版本核对或补齐 DuckDB")
    for sub in (update_parser, sync_parser):
        sub.add_argument("--dataset", default=DATASET)
        sub.add_argument("--start", type=date.fromisoformat)
        sub.add_argument("--end", type=date.fromisoformat)
        sub.add_argument("--env-file", type=Path)
        sub.add_argument("--confirm-prod", action="store_true")
    update_parser.add_argument("--publish", action="store_true")
    update_parser.add_argument("--strict-pit", action="store_true")
    update_parser.add_argument("--no-sync", action="store_true")
    update_parser.add_argument("--sync-env", choices=("test", "prod"), default="test")
    sync_parser.add_argument("--env", choices=("test", "prod"), default="test")
    sync_parser.add_argument("--mode", choices=("append", "override"), default="append")
    sync_parser.add_argument("--version", type=int)
    sync_parser.add_argument("--apply", action="store_true")
    commands.add_parser("reasons", help="查询失败原因词典").add_argument(
        "codes", nargs="*"
    )
    report_parser = commands.add_parser("report", help="呈现已记录的运行结果")
    report_parser.add_argument("run_id")
    report_parser.add_argument("--write", action="store_true")
    return root


def print_reasons(codes: list[str]) -> int:
    print("| 简称 | 来源 | 解释 |")
    print("| --- | --- | --- |")
    for code in codes or sorted(REASONS):
        reason = reason_for(code)
        shown = (
            f"{reason['code']} ({reason['reported_code']})"
            if "reported_code" in reason
            else reason["code"]
        )
        print(f"| {shown} | {reason['source']} | {reason['meaning']} |")
    return 0


def write_log(path: Path, content: str) -> None:
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def render_report(report: dict[str, Any]) -> str:
    rows = [
        "| 数据 | 目标 | 状态 | 版本 | 日期 | 原因 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    pg = report["postgresql"]
    local = report["duckdb"]
    dataset = DATASET_LABELS.get(report["dataset"], report["dataset"])
    for label, value in (
        ("PostgreSQL", pg),
        (f"market.duckdb({local.get('mode', 'append')})", local),
    ):
        span = value.get("range") or {}
        dates = f"{span['start']} 至 {span['end']}" if span else "—"
        reason = value["reason_detail"]
        code = reason.get("reported_code", reason["code"])
        rows.append(
            f"| {dataset} | {label} | {value['status']} | {value.get('version') or '—'} "
            f"| {dates} | {code} · {reason['meaning']} |"
        )
        if value.get("counts"):
            rows.append(
                f"|  | {label} 行数 |  |  |  | {json.dumps(value['counts'], ensure_ascii=False)} |"
            )
    rows.extend(["", f"批次 {report['run_id']} · {report['status']}"])
    if report.get("log_error"):
        rows.append(reason_for(report["log_error"])["meaning"])
    return "\n".join(rows) + "\n"


def saved_report(run_id: str, write: bool) -> int:
    if not RUN_ID.fullmatch(run_id):
        print("run_id 格式无效。", file=sys.stderr)
        return 2
    path = LOG_ROOT / f"{run_id}.json"
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        if content["run_id"] != run_id:
            raise ValueError("Mismatched run")
        rendered = render_report(content)
        if write:
            write_log(path.with_suffix(".md"), rendered)
    except (OSError, TypeError, KeyError, ValueError):
        print("日志读取或写入失败，请核对 run_id 和日志目录。", file=sys.stderr)
        return 1
    print(rendered, end="")
    return 0


def execute(args: argparse.Namespace) -> dict[str, Any]:
    dataset = args.dataset if args.dataset in DATASET_LABELS else "unknown"
    report: dict[str, Any] = {
        "run_id": uuid4().hex,
        "dataset": dataset,
        "command": args.command,
        "postgresql": stage("SKIPPED", "NOT_ATTEMPTED"),
        "duckdb": stage("SKIPPED", "NOT_ATTEMPTED"),
    }
    updating = args.command == "update"
    env = args.sync_env if updating else args.env
    apply = (args.publish and not args.no_sync) if updating else args.apply
    if dataset != DATASET:
        report["postgresql"] = report["duckdb"] = stage(
            "SKIPPED", "UNSUPPORTED_DATASET"
        )
    elif (args.start is None) != (args.end is None) or (
        not updating and args.mode == "override" and (not apply or args.start is None)
    ):
        report["duckdb"] = stage("FAILALL", "INVALID_ARGUMENT")
    elif env == "prod" and apply and not args.confirm_prod:
        report["duckdb"] = stage("FAILALL", "UNAUTHORIZED_WRITE")
    elif updating:
        update(args, report)
    else:
        sync(
            report,
            env=env,
            start=args.start,
            end=args.end,
            version=args.version,
            apply=apply,
            mode=args.mode,
            env_file=args.env_file,
        )
    pg, local = report["postgresql"], report["duckdb"]
    statuses = {pg["status"], local["status"]}
    if "FAILALL" in statuses:
        report["status"] = "FAILPART" if "PASS" in statuses else "FAILALL"
    elif "PASS" in statuses or pg["reason"] == "VALIDATED":
        report["status"] = "PASS"
    else:
        report["status"] = "SKIPPED"
    return report


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "reasons":
        return print_reasons(args.codes)
    if args.command == "report":
        return saved_report(args.run_id, args.write)
    report = execute(args)
    try:
        LOG_ROOT.mkdir(parents=True, exist_ok=True)
        write_log(
            LOG_ROOT / f"{report['run_id']}.json",
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError:
        report["log_error"] = "LOG_WRITE_FAILED"
        if report["status"] == "PASS":
            report["status"] = "FAILPART"
        print(reason_for("LOG_WRITE_FAILED")["meaning"], file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report["status"] in {"FAILPART", "FAILALL"} or "log_error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
