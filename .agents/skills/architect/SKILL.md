---
name: architect
description: >-
  Sketch data schemas, module boundaries, idempotency guarantees, logging/manual
  contracts, and minimal-state interfaces before writing code. Use for "architect this",
  "design this", "设计架构", "划分模块", or non-trivial scraping, indicator, static-site,
  and GitHub Actions pipeline work.
---

# Architect（先定边界与 Schema，再写代码）

Before writing code, trace every module, data file, template, and `.github/workflows/*.yml` file the change touches. Sketch **two distinct candidate designs** and pick the one with:

1. **Single owner per state**: every data file or cache has one writer.
2. **One clear way per task**: collapse one-caller pass-through wrappers.
3. **Minimal reader load**: prefer pure transforms returning derived values over mutating globals; validate invariants once at the data boundary.
4. **Redesign over patching**: reshape the abstraction when special-case workarounds repeat.

## Mandatory Financial Pipeline Checks

- **Layer separation**: separate **Fetch（抓取/重试/限流）** → **Normalize & Validate（清洗/复权/Schema 断言）** → **Analyze（指标/分位数/信号计算）** → **Publish / Persist（原子落盘/静态页构建）**.
- **Idempotency（幂等性）**: running the job twice on the same date or restarting after a mid-run crash must converge to the exact same files with no duplicate rows (write to temp path, then atomic replace).
- **Failure visibility**: distinguish "no new market data (holiday)" from "upstream fetch failed". Fail loud on broken schemas instead of emitting dirty signals.
- **Manual & logging contract**: include `logging` structure and the script's usage manual as part of the design.

Present the two candidate shapes, chosen schemas/signatures, and idempotency/failure plan before coding when the design is non-trivial.
