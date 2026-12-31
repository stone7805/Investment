#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验指数 5 年 PE 分位筛选快照并生成静态交互网页 docs/pe_screener.html。"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

try:
    from .core import atomic_write_text, check_snapshot
except ImportError:
    from core import atomic_write_text, check_snapshot

LOG = logging.getLogger("pe-screener-build")
ROOT = Path(__file__).resolve().parent
MARKER = "/*__PE_SCREENER__*/{}"


def build(
    source: Path,
    target: Path,
    template: Path | None = None,
) -> dict:
    """读取并严格校验快照，注入静态交互模板后原子写入目标 HTML。"""
    payload = json.loads(source.read_text(encoding="utf-8"))
    check_snapshot(payload)

    tpl_path = template or (ROOT / "template.html")
    html = tpl_path.read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise ValueError(f"模板 {tpl_path} 缺少唯一数据占位符 {MARKER}")

    inline = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")

    rendered = html.replace(MARKER, inline, 1)
    atomic_write_text(target, rendered, encoding="utf-8")
    s = payload["summary"]
    LOG.info(
        "已生成指数 PE 筛选页 %s：共 %d 只，低于 %g%% 分位 %d 只，最新日 %s",
        target,
        s["total_screened"],
        payload["window"]["threshold"],
        s["under_threshold_count"],
        s["latest_data_date"],
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建指数 5 年 PE 分位筛选交互页面")
    parser.add_argument("--input", type=Path, default=ROOT / "snapshot.json", help="筛选快照 JSON 路径")
    parser.add_argument("--output", type=Path, default=Path("docs/pe_screener.html"), help="输出 HTML 路径")
    parser.add_argument("--template", type=Path, default=None, help="可选自定义模板路径")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")],
    )
    try:
        build(args.input, args.output, args.template)
        return 0
    except Exception:
        LOG.exception("指数 PE 筛选页生成失败；保留原有页面")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
