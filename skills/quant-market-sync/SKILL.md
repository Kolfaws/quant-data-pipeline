---
name: quant-market-sync
description: 从 PostgreSQL 固定发布版本追加同步 2010 年 A 股量价到本地 DuckDB，支持只读预览和受保护的区间覆盖。
---

# 行情本地同步

从 `quant-data-pipeline` 调用：

```powershell
uv run --extra postgres python scripts/market_data.py sync
uv run --extra postgres python scripts/market_data.py sync --apply
```

- 默认 test、append。仅传 `--apply` 才写。append 按主键补缺，保留本地独有记录，同键异值整批拒绝。按固定版本重试时传 `--version`，有日期区间时带同一对 `--start`、`--end`。
- `--mode override` 须同时给出区间与 `--apply`。现有本地因子、派生数据或研究表会阻断覆盖，通过检查后先备份。正式库写入还须 `--env prod --confirm-prod`。
- 读 JSON 中两个阶段的状态、版本、区间、分表计数和原因。用 `market_data.py reasons <code>` 查词典，`REVIEW_REQUIRED` 请用户核查原始原因码。提交结果未知时先核对库。
- 默认由有授权本地执行能力的 DS 子 Agent 调用现有程序、核查数值与行数。主 Agent 审 PIT 与区间对齐并汇总，由 DS 调用 `market_data.py report <run_id> --write` 写入 logs。DS 不可用时主 Agent 调用同一程序。
