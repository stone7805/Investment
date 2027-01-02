---
name: unslop
description: >-
  Remove AI writing tells, filler, vague hype, and bloated formatting from Chinese
  or English financial reports, READMEs, script manuals, and PR descriptions. Use
  for "unslop", "去AI味", "精简文字", or "润色报告/文档".
---

# Unslop（金融报告与技术文档去 AI 味）

Edit text to remove AI patterns while keeping every metric, date range, formula, and caveat intact.

## Rules

- **Delete filler & stock openers**: cut “值得一提的是”“值得注意的是”“综上所述”“显著提升”“赋能/抓手/闭环/生态”, and English buzzwords (*crucial, delve, leverage, utilize, landscape, pivotal, vibrant*).
- **One name per metric**: use one consistent name for each financial indicator or data field throughout.
- **Numbers over adjectives**: replace “表现亮眼 / 风险显著降低” with exact metric, sample period, adjustment mode, and cost basis.
- **One idea per sentence**: split stacked clauses; drop forced “three-bullet” padding and decorative emojis.
- **Explicit caveats**: state exact data boundaries (e.g., “2018–2025 日频后复权样本，未计融资利息”) instead of stacking vague hedges.
- **Direct output**: deliver the cleaned text directly without chatbot wrap-up filler.
