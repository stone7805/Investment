#!/usr/bin/env python3
"""将已获取的指数 PE 缓存嵌入静态估值页面。"""
import argparse
import json
import logging
from pathlib import Path

LOG = logging.getLogger("valuation-build")


def build(source: Path, target: Path, template: Path | None = None):
    import math
    import os
    import tempfile
    from datetime import date

    payload = json.loads(source.read_text(encoding="utf-8"))
    indexes = payload.get("indexes")
    if not isinstance(indexes, dict) or not indexes:
        raise ValueError("估值缓存无指数")
    end_str = payload.get("end")
    end_date = date.fromisoformat(end_str) if isinstance(end_str, str) and end_str else None
    for code, item in indexes.items():
        rows = item.get("rows", [])
        if not rows:
            raise ValueError(f"{code} 无有效数据")
        dates = [r["date"] for r in rows]
        if len(dates) != len(set(dates)):
            raise ValueError(f"{code} 存在重复日期")
        if rows != sorted(rows, key=lambda x: x["date"]):
            raise ValueError(f"{code} 日期顺序不正确")
        valid_dates = []
        for r in rows:
            pe = r.get("pe")
            if pe is not None:
                if not isinstance(pe, (int, float)) or isinstance(pe, bool) or not math.isfinite(pe) or pe <= 0:
                    raise ValueError(f"{code} 在 {r['date']} 含非正或无效 PE：{pe!r}")
                valid_dates.append(r["date"])
        if not valid_dates:
            raise ValueError(f"{code} 无有效正值 PE")
        if end_date is not None and (end_date - date.fromisoformat(valid_dates[-1])).days > 14:
            raise ValueError(f"{code} 最新有效 PE 日期 {valid_dates[-1]} 滞后超过 14 天")
    template = template or Path(__file__).resolve().parent / "template.html"
    html = template.read_text(encoding="utf-8")
    marker = "/*__VALUATION__*/{}"
    if html.count(marker) != 1:
        raise ValueError("估值模板缺少唯一数据占位符")
    inline = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    rendered = html.replace(marker, inline)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="valuation-page-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    LOG.info("已生成估值页 %s；指数 %d 个", target, len(indexes))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=Path("data/valuation.json"))
    parser.add_argument("--output", type=Path, default=Path("docs/valuation.html"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")])
    try:
        build(args.input, args.output)
        return 0
    except Exception:
        LOG.exception("估值页生成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
