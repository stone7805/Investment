---
name: benchmark-checklist
description: >-
  Audit any reported financial metric, backtest, factor/indicator evaluation, or
  scraper performance number before trusting or acting on it. Use when running
  benchmarks, comparing data sources, auditing indicator formulas, or asking to
  "审计回测", "核查指标", "benchmark-checklist", or "验证评测结果".
---

# Benchmark Checklist（金融口径与性能评测 7 问审计）

Use before trusting, reporting, or acting on **any measured number** — financial indicator/backtest metrics or scraper/pipeline performance claims. Answer each question with evidence from a real run, never a guess.

> **Quick ballpark rule**: One run is allowed only when the user explicitly asks for a rough estimate, and you must still verify **Errors (Q4)** and **Did it happen (Q7)** and label it as a single ballpark run. Never choose a strategy or implementation from a ballpark.

## Before Running

1. **State the exact claim first** (including what decision it changes).
2. **Read the evaluation script**: note what it times, filters, aligns, fills, or silently drops.

## The 7 Audit Questions

1. **What is the limiter / source of gain?（瓶颈或收益来源是什么）**
   - *Scraper/Code*: Measure the actual bottleneck (network latency, API rate limit, parsing, disk I/O).
   - *Financial*: Attribute where the indicator/return shift comes from (a few extreme dates? one regime? an alignment bug?).
2. **Fair & realistic production assumptions?（口径是否一致且贴近真实环境）**
   - *Scraper/Code*: Compare options under identical data, batching, and cache state.
   - *Financial*: Check adjustment mode (前复权/后复权), next-bar execution (no filling at the same bar's close used for the signal), realistic fees/slippage, and survivorship bias.
3. **Did it break physical or logical limits?（是否违背常识边界）**
   - *Scraper/Code*: Sanity-check against network/disk limits and Amdahl's law.
   - *Financial*: Suspiciously smooth curves or extreme Sharpe/win rates usually signal **look-ahead bias (未来函数)**, overlapping window leakage, or unadjusted split jumps.
4. **Did it error or silently drop data?（是否计数并核查了失败与缺数）**
   - Count non-200 responses, timeouts, retries, `NaN` rows, missing dates, and skipped symbols.
5. **Does it reproduce?（是否可复现且跨区间稳健）**
   - *Scraper/Code*: Run alternating trials (≥5) and report median and range.
   - *Financial*: Verify determinism on a fixed snapshot and stability across bull/bear/sideways sub-periods.
6. **Does it matter end-to-end?（对最终目标是否有实质影响）**
   - Measure total workflow runtime or net decision impact after turnover and costs.
7. **Did the work actually happen?（目标动作是否真的执行了）**
   - Confirm rows were actually written, API payloads parsed, signals computed, and stale caches not silently reused.

## Report Format

Lead with **`verified` / `regression` / `no measurable difference` / `inconclusive`**. Always state: **number + unit**, **sample/run count + spread**, **limiter/attribution**, and **any unchecked gaps** (missing Q4/Q7 or unverified adjustment/costs forces `inconclusive`).
