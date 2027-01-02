#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恐慌贪心指标：校验 sentiment/snapshot.csv，计算统计量并注入模板生成 docs/sentiment.html。

校验规则：日期严格递增；占比 0-100；“3天及以上”合计 >= 恰3/4/5天分项之和（含6天以上尾部，
不得按相等断言）；行数 >= 700。sh 允许为空（历史回填前），空值在页面断线显示、不补零。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
from pathlib import Path

import pandas as pd

LOG = logging.getLogger("sentiment-build")
MARKER = "/*__SENTIMENT__*/{}"
MIN_ROWS = 700
REQUIRED = ["date", "total", "up3", "up4", "up5", "up3p",
            "dn3", "dn4", "dn5", "dn3p", "sh"]


def quantile_linear(sorted_values: list[float], q: float) -> float:
    """线性插值分位数：位置 (N-1)*q，与 risk_indicator 同范式。"""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("空样本无法求分位数")
    pos = (n - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac)


def load_snapshot(source: Path) -> dict:
    df = pd.read_csv(source, encoding="utf-8-sig", dtype={"date": str})
    missing = set(REQUIRED) - set(df.columns)
    if missing:
        raise ValueError(f"快照缺少列：{sorted(missing)}")
    if len(df) < MIN_ROWS:
        raise ValueError(f"快照行数 {len(df)} < {MIN_ROWS}")
    dates = df["date"].tolist()
    if any(b <= a for a, b in zip(dates, dates[1:])):
        raise ValueError("日期必须严格递增且无重复")
    for col in ("up3p", "dn3p"):
        vals = pd.to_numeric(df[col], errors="raise")
        if not vals.map(math.isfinite).all() or ((vals < 0) | (vals > 100)).any():
            raise ValueError(f"{col} 存在非有限数或超出 0-100")
    total = pd.to_numeric(df["total"], errors="raise")
    if (total <= 0).any():
        raise ValueError("当日A股总数必须为正")
    rows = []
    for r in df.itertuples(index=False):
        counts = (int(r.up3), int(r.up4), int(r.up5), int(r.dn3), int(r.dn4), int(r.dn5))
        if any(c < 0 for c in counts):
            raise ValueError(f"{r.date} 连涨/连跌分档家数不得为负：{counts}")
        up_parts = counts[0] + counts[1] + counts[2]
        dn_parts = counts[3] + counts[4] + counts[5]
        # 合计占比换算回家数（两位小数舍入容差 0.01% * total + 1）
        tol = total.iloc[len(rows)] * 0.0001 + 1
        if r.up3p / 100 * total.iloc[len(rows)] + tol < up_parts:
            raise ValueError(f"{r.date} 连涨合计小于恰3/4/5天之和")
        if r.dn3p / 100 * total.iloc[len(rows)] + tol < dn_parts:
            raise ValueError(f"{r.date} 连跌合计小于恰3/4/5天之和")
        sh = None if pd.isna(r.sh) else float(r.sh)
        if sh is not None and (not math.isfinite(sh) or sh <= 0):
            raise ValueError(f"{r.date} 上证指数非法：{r.sh}")
        rows.append({
            "date": r.date, "total": int(r.total),
            "up3": counts[0], "up4": counts[1], "up5": counts[2],
            "up3p": float(r.up3p),
            "dn3": counts[3], "dn4": counts[4], "dn5": counts[5],
            "dn3p": float(r.dn3p), "sh": sh,
        })

    def stats(key: str) -> dict:
        values = [row[key] for row in rows]
        ordered = sorted(values)
        latest = values[-1]
        mx = max(values)
        mx_date = rows[values.index(mx)]["date"]
        return {
            "latest": latest,
            "p10": quantile_linear(ordered, .1),
            "p50": quantile_linear(ordered, .5),
            "p90": quantile_linear(ordered, .9),
            "latest_rank_pct": 100.0 * sum(v <= latest for v in values) / len(values),
            "max": mx, "max_date": mx_date,
        }

    return {
        "start": dates[0], "end": dates[-1], "count": len(rows),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "panic": stats("dn3p"),   # 恐慌 = 连跌3天及以上占比
        "greed": stats("up3p"),   # 贪心 = 连涨3天及以上占比
        "rows": rows,
    }


def build(source: Path, target: Path, template: Path | None = None) -> dict:
    import os
    import tempfile

    payload = load_snapshot(source)
    template = template or Path(__file__).resolve().parent / "template.html"
    html = template.read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise ValueError("模板缺少唯一数据占位符 /*__SENTIMENT__*/{}")
    inline = (json.dumps(payload, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":"))
              .replace("<", "\\u003c").replace(">", "\\u003e"))
    rendered = html.replace(MARKER, inline)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="sentiment-page-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    LOG.info("已生成恐慌贪心页 %s；样本 %d 个交易日（%s ~ %s）",
             target, payload["count"], payload["start"], payload["end"])
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="构建恐慌贪心指标页面")
    parser.add_argument("--input", type=Path,
                        default=Path("sentiment/snapshot.csv"))
    parser.add_argument("--output", type=Path, default=Path("docs/sentiment.html"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler("run.log", encoding="utf-8")])
    try:
        build(args.input, args.output)
        return 0
    except Exception:
        LOG.exception("恐慌贪心页生成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())