---
name: quant-market-publish
description: 一键验收并发布 A 股量价到 PostgreSQL。程序先在隔离 DuckDB 验收同一批数据，再按授权自动发布或报告拒绝。
---

# 量价更新与发布

从 Quant 工作区的 `quant-data-pipeline` 子项目运行。用户请求更新 PostgreSQL 时直接调用程序并读取 stdout 的 JSON，不需要浏览实现、手工发 SQL 或委派 DSH。

```powershell
uv run --extra postgres python scripts/validate_publish_market.py --publish
```

省略 `--publish` 只校验。可传成对的 `--start YYYY-MM-DD --end YYYY-MM-DD` 重验指定区间，最多 31 个自然日。当前研究版本固定在 2010 年。默认检查两所日历及每日行情和复权配对，定位首个缺口。已齐则返回 `UP_TO_DATE`，无需请求数据源。批次只采集一次，在临时 DuckDB 验收后将同一批提交给 PostgreSQL。

- `--dataset price-volume` 为已实现的数据范围，包含日线、复权因子、交易日历和股票资料快照。
- `fundamental`、`macro`、`capital-flow`、`alternative`、`factor` 当前返回 `UNSUPPORTED_DATASET`。
- `NULL_DATA`、`DUPLICATE_DATA`、`FUTURE_LEAKAGE` 分别表示必填空值、业务键重复、未来日期或超上市区间等问题。报告其它失败时用 `error.code`。
- 历史快照可用于归档，报告会注明可见性限制。要求严格 PIT 时传 `--strict-pit`，无法证明的批次返回 `PIT_NOT_PROVABLE`。
- 用 `status`、`coverage`、`tested`、`publication.version` 和 `publication.inserted` 汇报。数据库本来就有相同行时返回 `NO_CHANGES`。提交状态无法确认时先核对发布记录，再决定是否重跑。

## 前后复权契约

当前量价更新保存未复权日线和每日复权因子。后续单独物化前复权与后复权价格表，沿用 [Tushare A 股复权说明](https://tushare.pro/document/2?doc_id=146) 的公式。令 `F(t)` 为当日复权因子，`F(T)` 为固定截止日范围内最后可取的同股票因子。前复权为 `P(t) × F(t) / F(T)`，后复权为 `P(t) × F(t)`。记录输入发布版本、算法版本、字段与精度、请求基准日、实际基准日和因子。成交量、成交额保留原始语义。缺因子时拒绝，研究输入按决策时点过滤锚点与版本可见性。

## 宏观数据接入契约

`--dataset macro` 当前返回 `UNSUPPORTED_DATASET`。接入时以下规则由程序预先生成并验收日频结果，研究直接查询版本化结果表。

1. 保存指标、报告期、实际发布时间及精度、观测时间、来源版本与修订。原始发布序列保留不覆盖。
2. 按目标市场交易日历映射可用时点。盘后发布、只有发布日期或无法证明盘中可用的记录，从下一开放交易日的决策时点起才可使用。
3. 从首个可用交易日起，将最近已可用的值按交易日向后沿用，直到下一发布、修订或预设时效上限。首个可用日之前及超期后保留缺失。后来的修订只影响其自身可用时点及之后。
4. 验收覆盖发布当日不可见、跨周末节假日、次交易日生效、历史修订与无旧值。验收通过后将日频序列连同输入版本与可用时间发布，调用方按交易日和快照读取。
