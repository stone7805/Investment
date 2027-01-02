---
name: correct
description: >-
  Turn recurring AI mistakes in this repository into permanent structural guards —
  code fixes, regression tests, CI checks, or concise rules in AGENTS.md / skills —
  so the same mistake cannot happen again. Use for "correct", "记住这个坑",
  "踩坑沉淀", or "写进规则".
---

# Correct（踩坑沉淀与硬约束固化）

When the user corrects a recurring mistake in this repository, fix the instance **and** make the mistake hard or impossible to repeat.

## Escalation Ladder (Pick the Highest Level That Works)

1. **Code / Architecture**: centralize atomic file writes, date-alignment helpers, or schema validation so bad usage cannot slip in.
2. **Test / CI Check**: add a focused regression test in `tests/` or workflow check, and **prove it fails on the past broken case** before passing on the fix.
3. **Skill Update**: add the specific check to `.agents/skills/interrogate/SKILL.md` or `.agents/skills/my-mode/SKILL.md`.
4. **Always-On Rule (Last Resort, Ultra-Short)**: only for repo-wide hard invariants not catchable by a single test, append 1–2 crisp lines to `AGENTS.md`.

Report: **mistake class → chosen guard level & changed files → proof the guard catches the failure**.
