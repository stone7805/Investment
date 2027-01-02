---
name: tdd
description: >-
  Fix bugs with a focused failing-before regression test built from a real broken
  input or anomaly payload before changing production code. Use for TDD, regression
  tests, "先写测试再修", or fixing parsing, indicator, and data-cleaning bugs.
---

# TDD Bug Fix（故障样本驱动的回归修复）

When fixing a bug with a clear, cheap local test path, make the broken behavior executable **before** changing production code so the test **fails before the fix** and **passes after it**.

> Skip adding a unit test only if it would require live network calls or brittle heavy mocks; in that case, capture the failing payload as a small local fixture and run the narrowest executable regression check instead.

## Workflow

1. **Pin down the bug**: intended behavior, actual broken behavior, code path, and smallest real failing input (e.g., saved malformed API payload, holiday/empty DataFrame, split-date slice).
2. **Write the failing test first** in `tests/` (asserting intended contract, never internal implementation details; zero live network calls).
3. **Run before fixing**: confirm it fails for the exact intended reason.
4. **Apply the minimal fix** preserving nearby contracts.
5. **Rerun the regression test and nearby tests**: confirm green.

## Guardrails & Final Report

- Never weaken existing assertions to match broken behavior.
- Report exact command + **failing-before** output and **passing-after** output (or explain why a failing-before test was impractical and show the regression check used).
