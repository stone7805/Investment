---
name: show-me-your-work
description: >-
  Maintain a single append-only TSV decision and evidence log for financial strategy
  iterations, indicator changes, or multi-step refactors. Use for "show-me-your-work",
  "记录决策日志", "留下复盘记录", or auditable multi-phase runs.
---

# Show Me Your Work（可复盘的 TSV 决策与证据日志）

Keep one canonical, append-only TSV log (`decisions.tsv` or `.audit/<task>.tsv`) with single-line cells and pointer-based evidence (commit SHA, `file:line`, test/script output path).

Template: [references/decision-log-template.tsv](./references/decision-log-template.tsv)

Columns: `ts` (ISO8601 UTC) | `phase` | `decision` | `why` | `evidence` | `result`

## Appending a Row

Run the bundled cross-platform script from the repository root:

```bash
python .agents/skills/show-me-your-work/scripts/log_decision.py decisions.tsv "<phase>" "<decision>" "<why>" "<evidence>" "<result>"
```

## Rules

- Log real decision points (data-source switches, formula/threshold changes, reverted attempts, verified fixes), not trivial steps.
- Append-only: never edit or delete old rows; append a superseding row if a past decision was wrong or reverted.
- Keep `decisions.tsv` local by default; commit only when long-term auditability in git is desired.
- Before wrapping up a multi-phase run, verify every logged `evidence` pointer resolves and matches what actually ran.
