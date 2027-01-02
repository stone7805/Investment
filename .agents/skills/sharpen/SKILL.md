---
name: sharpen
description: >-
  Make a financial analysis or engineering task deeper rather than bigger, define
  external verifiable proof criteria, and rewrite the prompt before execution.
  Use when the user asks to "sharpen", "深化需求", "收紧方案", or "明确验收标准".
---

# Sharpen（需求深化与验收收敛）

Make the task **deeper, not bigger**. Before rewriting the prompt or writing code, answer four concrete questions:

1. **Expert gap（资深量化/数据工程师会多做什么）**：指出该场景下专家一定会做、但当前需求尚未提到的关键动作（例如先核对数据源复权与缺失日、先做幂等落盘与异常降级、先验样本外稳健性）。
2. **Rawest source（最原始的一手输入）**：点出应直接检查的原始材料（如原始 API 响应样本、异常交易日数据、历史归档 CSV 与 GitHub Actions 日志），而不是依赖二手摘要或猜测。
3. **Specific methods & tools（具体方法与工具）**：点出应直接调用的脚本、回归测试、口径核对或 GitHub Actions 检查工具。
4. **External proof（独立于双方口头判断的外部证明）**：明确什么客观输出能证明结果正确（例如重复运行两次文件哈希一致、测试覆盖空数据与超时用例全绿、指标与基准数据源误差在阈值内）。

## Rewrite the Prompt

Output a ready-to-run rewritten prompt that:
- Incorporates all four points concisely.
- Instructs the agent to prototype/test any technical choice an experiment can settle and recommend an option based on observed evidence.
- Leaves risk-tolerance or product-preference choices for the user to decide.
