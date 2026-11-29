"""Backfill a continuous date window through the existing isolated publisher."""

from __future__ import annotations

import calendar
import json
import sys
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import validate_publish_market as publisher
from data_pipeline.guards import RECENT_SCOPE, market_scope_bounds

Evidence = dict[str, Any]


class HistoryError(RuntimeError):
    def __init__(self, code: str, stage: str, evidence: Evidence | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.stage = stage
        self.evidence = evidence or {}


def month_spans(start: date, end: date) -> Iterator[tuple[date, date]]:
    while start <= end:
        last_day = calendar.monthrange(start.year, start.month)[1]
        last = min(start.replace(day=last_day), end)
        yield start, last
        start = last + timedelta(days=1)


def check_range(
    start: date | None, end: date | None, *, scope: str = RECENT_SCOPE
) -> tuple[date, date]:
    floor, ceiling = market_scope_bounds(scope, publisher._shanghai_today())
    if start is None or end is None or not floor <= start <= end <= ceiling:
        raise HistoryError("INVALID_RANGE", "postgresql")
    return start, end


def print_progress(event: Evidence) -> None:
    print(
        json.dumps(event, ensure_ascii=False, default=str), file=sys.stderr, flush=True
    )


def publish_raw_history(
    start: date,
    end: date,
    *,
    env_file: Path | None,
    publish: bool,
    scope: str = RECENT_SCOPE,
    strict_pit: bool = False,
    progress: Callable[[Evidence], None] = print_progress,
) -> list[Evidence]:
    start, end = check_range(start, end, scope=scope)
    if strict_pit:
        raise HistoryError("PIT_NOT_PROVABLE", "postgresql")
    confirmed: list[Evidence] = []
    for first, last in month_spans(start, end):
        state = publisher.ReportState("price-volume", publish_requested=publish)
        config = publisher.RunConfig(
            "price-volume", first, last, publish, False, env_file, scope
        )
        try:
            publisher.execute(config, state)
        except Exception as exc:
            publisher._apply_error(state, exc)
            error = state.error or {}
            evidence = {
                "range": [first.isoformat(), last.isoformat()],
                "publication_state": state.publication["state"],
                "error": error,
                "confirmed_months": len(confirmed),
            }
            raise HistoryError(
                error.get("code", "REVIEW_REQUIRED"), "postgresql", evidence
            ) from None
        if state.status == "UP_TO_DATE":
            version = max(
                (state.coverage or {}).get("publication_versions", ()), default=None
            )
        elif state.publication["state"] in {"verified", "verified_no_change"}:
            version = state.publication["version"]
        else:
            version = None
        if publish and (type(version) is not int or version < 1):
            raise HistoryError(
                "NO_PUBLISHED_VERSION",
                "postgresql",
                {
                    "range": [first.isoformat(), last.isoformat()],
                    "confirmed_months": len(confirmed),
                },
            )
        event = {
            "stage": "postgresql",
            "start": first.isoformat(),
            "end": last.isoformat(),
            "status": state.status,
            "version": version,
            "counts": state.publication["inserted"]
            if version
            else state.tested.get("batch_rows"),
        }
        if alias := state.lineage.get("stock_code_reconciliation"):
            event["stock_code_reconciliation"] = alias
        confirmed.append(event)
        progress(event)
    return confirmed
