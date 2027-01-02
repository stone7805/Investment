#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""复核九只指数与派生数值，再把完整快照嵌入单文件 ECharts 页。"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

try:
    from .core import check_snapshot
except ImportError:
    from core import check_snapshot

LOG = logging.getLogger("relative-valuation-build")
MARKER = "/*__RELATIVE_VALUATION__*/{}"


def build(source: Path, target: Path, template: Path | None = None) -> None:
    payload = json.loads(source.read_text(encoding="utf-8"))
    check_snapshot(payload)
    template = template or Path(__file__).resolve().parent / "template.html"
    html = template.read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise ValueError("模板必须包含唯一的相对估值数据标记")
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # 防止原始来源文本闭合 script；数据只用 textContent 写入页面。
    raw = (raw.replace("<", "\\u003c").replace(">", "\\u003e")
              .replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    html = html.replace(MARKER, raw)
    if len(html.encode("utf-8")) >= 2_000_000:
        raise ValueError("单页超过 2 MB，请检查数据或按需要处理")
    import os
    import tempfile

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="relative-page-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(html)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    LOG.info("生成 %s：八只指数，大小 %d 字节", target, target.stat().st_size)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成八指数五年相对估值页面")
    parser.add_argument("--input", type=Path, default=Path("data/relative_valuation.json"))
    parser.add_argument("--output", type=Path, default=Path("docs/relative_valuation.html"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")])
    try:
        build(args.input, args.output)
        return 0
    except Exception:
        LOG.exception("相对估值页生成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
