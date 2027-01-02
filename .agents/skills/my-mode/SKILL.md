---
name: my-mode
description: >-
  Financial engineering master router skill for the Investment repository:
  (1) Python scraping/indicator/static-site development & bug fixing with TDD,
  idempotency, usage manual & logging, (2) data & metric accuracy auditing,
  (3) financial report/README unslop editing, and (4) encoding recurring mistakes
  into tests or rules. Use when the user invokes "my-mode", "按我的工作流", or
  requests a structured audit or feature in this repo.
---

# My Mode（Investment 仓库金融开发与审计总控）

Evaluate the user's request, select the matching playbook below, break its steps into a visible checklist (`update_steps`), and execute in strict order without skipping verification. Never declare done without concrete run evidence.

---

## 剧本 1：Python 数据抓取、指标计算与排错

**触发场景**：抓取脚本、估值/情绪/风险/拥挤度指标计算、静态站点构建（`build_site.py` / `build_portal.py`）、GitHub Actions 定时任务开发或排查 Bug。

1. **分流起步**：
   - **新功能 / 模块重构**：先跑 `architect`，划清 **抓取 → 清洗与 Schema 校验 → 指标计算 → 落盘/静态页生成** 四层边界，明确重跑幂等策略。
   - **排查与修 Bug**：先跑 `tdd`（保存真实异常响应或边界行情切片写必败回归测试）或只读复现脚本，确认根因后再改代码。
2. **风险与影响面审查**：
   - 跑 `interrogate` 重点排查：**空数据、网络超时、限流、复权口径、未来函数、以及定时任务重复运行两次的幂等性**；
   - 涉及改动共享字段、CSV/JSON Schema、模板或 `.github/workflows/*.yml` 时，跑 `blast-radius` 追踪下游影响并实跑验证。
3. **硬性配套检查**：确认新增或修改的脚本具备**详细使用说明书**与**清晰的 `logging` 运行日志**。
4. **实证交付**：报告实跑命令、关键输出与测试结果；重大策略或口径调整用 `show-me-your-work` 记入 TSV 决策日志。

---

## 剧本 2：金融指标与回测口径审计

**触发场景**：新增估值/拥挤度/风险指标、调整阈值、对比数据源或评估策略有效性。

1. 需求模糊时先跑 `sharpen`，明确一手原始数据源与独立于口头判断的外部核验标准。
2. 跑 `benchmark-checklist` 逐项核查数据口径、复权方式、未来函数、交易成本/滑点、缺数计数与分段稳健性。
3. 用 `show-me-your-work` 记录本次指标调整的依据、证据路径与结论。

---

## 剧本 3：文档、PR 说明与决策简报去 AI 味

**触发场景**：更新 README、脚本说明书、指标解读报告或 PR 描述。

- 调用 `unslop` 清理 AI 套话与虚浮修饰，确保指标名称统一、数据区间与口径清晰、每句话只表达一个事实。

---

## 剧本 4：踩坑沉淀（固化到测试与规则）

**触发场景**：用户纠正了某个重复出现的错误，或要求“记住这个坑 / 写进规则”。

- 调用 `correct`，按 **自动化测试/校验脚本 > Skill 清单 > 仓库 `AGENTS.md`（保持精简）** 的优先级直接固化，并用真实错误样本验证新检查能够拦截该问题。
