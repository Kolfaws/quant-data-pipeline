---
name: quant-market-publish
description: 验收并发布 A 股日频量价到 PostgreSQL，发布成功后默认追加同步测试 DuckDB。
---

# 量价更新

从 `quant-data-pipeline` 调用：

```powershell
uv run --extra postgres python scripts/market_data.py update --publish
```

- 省略 `--publish` 只验收。默认范围为 2010 年。指定区间须成对传 `--start`、`--end`。当前支持 `price-volume`。
- 通过隔离 DuckDB 验收后发布同一批数据。按已确认的发布版本自动追加 test DuckDB，自动区间会补齐该版本覆盖的历史缺口。用 `--no-sync` 跳过同步。写正式 DuckDB 须显式传 `--sync-env prod --confirm-prod`。
- 用 `--strict-pit` 要求严格时点证据。历史快照因证据不足会返回 `PIT_NOT_PROVABLE`。
- 读 stdout JSON 的 `postgresql`、`duckdb`、版本、日期、计数和原因。用 `market_data.py reasons <code>` 查来源与解释。遇 `REVIEW_REQUIRED` 报原始原因码，请用户核查。提交状态未知时先核对库。
- 默认由有授权本地执行能力的 DS 子 Agent 调用现有程序、核查数值和行数。主 Agent 审 PIT 与区间对齐并汇总，由 DS 调用 `market_data.py report <run_id> --write` 写入 logs。DS 不可用时主 Agent 调用同一程序。

## 现代区间与复权

现代区间用 `update --scope 2020+ --start YYYY-MM-DD --end YYYY-MM-DD --publish`。逐月验收并发布原始量价、复权因子和 `stk_factor` 前复权，读回已确认版本后同步 DuckDB。正式库切换按同步 Skill 的归档与验收规则执行。

供应商前复权单独保存来源、观察时间和可用时间。历史快照仅从观察时点可用。原始 OHLCV 和复权因子保留，前复权用 `P(t) × F(t) / F(T)`，后复权用 `P(t) × F(t)`。时点计算还需输入版本的可用证据。 [Tushare 前复权快照](https://tushare.pro/document/2?doc_id=296) · [复权公式](https://tushare.pro/document/2?doc_id=146)

## 宏观数据接入规则

宏观日频序列须保存原始发布时间、精度、可用交易日和修订版本。盘后或缺少时刻的发布从下一开放交易日起向后沿用，直到下一次可用发布、修订或超期。最早可用日前保持空值。验收通过后落库供研究直接读取。
