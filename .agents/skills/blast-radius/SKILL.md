---
name: blast-radius
description: >-
  Trace what a code, schema, or workflow change could break downstream beyond the
  diff, and prove the core safety assumption by running real code. Use for "blast radius",
  "what could this break", "改动影响面", or "检查连锁影响".
---

# Blast Radius（改动影响面与实证安全检查）

Find what a change could break downstream **before it merges or runs in GitHub Actions**, and prove the core safety assumption by running real code.

## Evidence Ladder (State Which Level You Reached)

1. Assertion only — worthless alone.
2. Code pointer — real `file:line`.
3. Trace — walked the path showing why failure cannot reach.
4. **Executed check (target minimum)** — ran a script/test calling the real function/data that fails loud if wrong.
5. End-to-end repro — verified in the full pipeline run.

## Steps

1. Read the full diff, including implicit changes (defaults, column names/dtypes, date formats, adjustment mode, exit codes).
2. Identify the **one or two core safety facts** the change relies on.
3. Look where grep stops: API JSON keys, CSV/JSON/Parquet columns read by `build_site.py` / `build_portal.py`, HTML templates, historical archives, and `.github/workflows/*.yml` env vars/secrets/paths.
4. Separate **confirmed risks** (with `file:line`, likelihood, impact, and proof) from **checked & cleared** items.
5. Execute a focused script or test proving the core safety fact and paste actual output.

## Output

- **What changed**（含隐含行为变化）
- **Core safety fact**（一句话 + 证据等级 1–5 + 实跑输出；未跑出则标 `unproven`）
- **Confirmed risks** / **Checked & cleared**
- **Cheapest pre-merge guard**（最值得保留的一条自动化检查）
