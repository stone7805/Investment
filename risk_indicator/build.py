#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从已核验的五年同日样本生成风险指标静态页面；绝不以总/自由流通市值替代分母。"""
from __future__ import annotations

import argparse
import csv
from datetime import date
import hashlib
import json
import logging
import math
from pathlib import Path
import re

LOG = logging.getLogger("etf-risk")
CODES = ("510300", "510310", "510330", "159919")
FIELDS = ("date", "csi300_close", *(f"aum_{code}_yuan" for code in CODES),
          "complete_fund_count", "total_aum_yuan", "csi300_circulating_cap_yuan", "ratio_pct")
MARKER = "/*__RISK_DATA__*/{}"
ROOT = Path(__file__).resolve().parent


def finite_positive(text: str, field: str, line: int) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"第{line}行 {field} 无法解析") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"第{line}行 {field} 不是有限正数")
    return value


def quantile_linear(sorted_values: list[float], q: float) -> float:
    # pandas/numpy 默认 linear 插值：从零开始的秩 (n-1)*q。
    pos = (len(sorted_values) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (pos - low)


def load_snapshot(source: Path) -> dict:
    rows = []
    hasher = hashlib.sha256(source.read_bytes()).hexdigest()
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("数据列名/顺序与预期不符，不可构建风险指标页")
        seen = set()
        last = ""
        for line, raw in enumerate(reader, 2):
            if None in raw or any(value is None or not value.strip() for value in raw.values()):
                raise ValueError(f"第{line}行字段缺失或多余")
            d = raw["date"].strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or date.fromisoformat(d).weekday() > 4:
                raise ValueError(f"第{line}行交易日期无效：{d}")
            if d in seen or d <= last:
                raise ValueError(f"第{line}行交易日期重复或乱序：{d}")
            seen.add(d)
            last = d
            if raw["complete_fund_count"].strip() != "4":
                raise ValueError(f"第{line}行四只ETF未齐，不用缺口生成连续曲线")
            aum = [finite_positive(raw[f"aum_{code}_yuan"], f"aum_{code}_yuan", line) for code in CODES]
            total = finite_positive(raw["total_aum_yuan"], "total_aum_yuan", line)
            cap = finite_positive(raw["csi300_circulating_cap_yuan"], "csi300_circulating_cap_yuan", line)
            ratio = finite_positive(raw["ratio_pct"], "ratio_pct", line)
            close = finite_positive(raw["csi300_close"], "csi300_close", line)
            if not math.isclose(math.fsum(aum), total, rel_tol=1e-12, abs_tol=0.005):
                raise ValueError(f"第{line}行四只ETF净资产合计不一致")
            if not math.isclose(total / cap * 100, ratio, rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError(f"第{line}行流通市值比例不一致")
            rows.append({"date": d, "ratio_pct": ratio, "csi300_close": close})
    if len(rows) < 30:
        raise ValueError("有效样本不足30日，不计算参考分位")
    values = sorted(row["ratio_pct"] for row in rows)
    latest = rows[-1]
    result = {"rows": rows, "count": len(rows), "start": rows[0]["date"],
              "end": latest["date"], "latest": latest["ratio_pct"],
              "latest_rank_pct": 100 * sum(v <= latest["ratio_pct"] for v in values) / len(values),
              "p10": quantile_linear(values, .1), "p50": quantile_linear(values, .5),
              "p90": quantile_linear(values, .9), "source_sha256": hasher,
              "source_note": "2022-01-04—2026-12-25使用用户核验的同花顺沪深300流通市值（float_mv，人民币元）；此后交易日自动快照中证官网成分股（000300cons.xls）盘后A股流通市值并交叉核验指数流通市值，支持同花顺CSV校准；ETF为交易所份额×公布单位净值。"}
    LOG.info("校验 %d 日 %s—%s；P10=%.8f%% P50=%.8f%% P90=%.8f%%；最新=%.8f%%",
             result["count"], result["start"], result["end"], result["p10"], result["p50"], result["p90"], result["latest"])
    return result


def build(source: Path, target: Path, template: Path | None = None) -> dict:
    import os
    import tempfile

    payload = load_snapshot(source)
    html = (template or ROOT / "template.html").read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise ValueError("模板中缺少唯一风险数据标记")
    embedded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    embedded = (embedded.replace("<", "\\u003c").replace(">", "\\u003e")
                .replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    rendered = html.replace(MARKER, embedded)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="risk-page-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    LOG.info("已输出 %s（%d 字节；输入 SHA256=%s）", target, target.stat().st_size, payload["source_sha256"])
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="生成ETF占沪深300流通市值风险指标页及固定五年分位线")
    parser.add_argument("--input", type=Path, default=ROOT / "ratio_snapshot.csv", help="已核验的同日ETF及流通市值CSV")
    parser.add_argument("--output", type=Path, default=ROOT.parent / "docs" / "risk.html", help="目标静态页")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "run.log", encoding="utf-8")])
    try:
        build(args.input, args.output)
        return 0
    except Exception:
        LOG.exception("风险指标页生成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
