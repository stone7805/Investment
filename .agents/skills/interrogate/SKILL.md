---
name: interrogate
description: >-
  Run an adversarial, evidence-only review to break financial scrapers, indicator
  pipelines, static-site builders, or GitHub Actions workflows. Use when the user
  asks to "interrogate", "adversarial review", "challenge this", "stress test",
  "find blind spots", "找茬", "挑刺", or "对抗式审查". Only findings proven by an
  executable run or verification script survive.
---

# Interrogate（对抗式实证审查）

Try to break the target scripts, data pipeline, or diff. **A finding survives only when a real run proves it.** Report verified findings clearly. Do **not** apply fixes unless the user asks afterward.

## 1. Frame Scope & Intent

1. Identify the scope named by the user (specific modules, diff against `main`, or entire scraping/indicator pipeline).
2. Restate the intended behavior in 2–4 plain sentences before probing. Ask if unclear.

## 2. Adversarial Attack Angles

For multi-module audits, fan out 2 independent reviewers in parallel via `invoke_subagent` (`TypeName: "self"`, `Workspace: "inherit"`). Attack the silent failure modes that corrupt investment signals without crashing:

- **Empty & malformed upstream data**: missing trading days, holidays, suspended tickers, empty API responses, HTTP 200 error HTML/JSON, rate limits/timeouts, silent `NaN`/`0` fill, duplicate dates.
- **Financial & statistical correctness**: unadjusted vs. split/dividend-adjusted prices (前复权/后复权), timezone/date alignment, **look-ahead bias (未来函数)**, percentile window leakage, unit mismatches (亿元 vs 元, % vs 小数), division by zero.
- **Idempotency & GitHub Actions**: running the same job twice on the same day or restarting after a mid-run crash — does it duplicate rows, overwrite history with partial data, or break static HTML generation?
- **Operational hygiene**: missing usage manual or silent/uninformative logging (`print` swallowing tracebacks).

## 3. Prove Every Finding

Run each probe against real code using real or edge-case fixture inputs (keep throwaway repro scripts out of tracked git files).

Every surviving finding MUST include:
1. **Title & root cause** (merge findings sharing one root cause).
2. **Exact command or repro snippet run**.
3. **Observed output** (traceback, wrong value, duplicated row, or silent zero).
4. **Expected behavior** required by the intent.

**Drop rule**: Drop anything you did not execute and prove (style nitpicks, unverified hunches). **"No verified findings" is a valid outcome.**

## 4. Output Format

- **Intent**：简明复述审查目标。
- **Verified Findings（已证实缺陷）**：按严重程度列出标题、`file:line`、复现命令、实际输出、预期结果；全部通过则写“未发现可复现缺陷”。
- **Dropped（已丢弃项）**：简述丢弃数量与原因。
