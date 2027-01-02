#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大盘拥挤度风险观测指标：严格校验快照、计算缺口感知均线与分位，并注入交互静态页。

核心校验与计算原则：
- 日期严格递增、无重复、无未来日期；拥挤度在 (0, 100] 有限数范围内；
- 前5%成交额 <= 总成交额，且两者比值与拥挤度交叉核验偏差 <= 0.50 个百分点；
- 交易日历中的缺失日（如乐咕 API 滞后与网页表之间的待回填缺口）保持 null：
  移动平均要求窗口内全部交易日均有效，绝不跨缺口计算假均线，绘图绝不连线或补零；
- P10 / P50 / P90 使用线性插值 (N - 1) * q（与 risk_indicator / sentiment 模块一致）。
"""
from __future__ import annotations

import argparse
import csv
from datetime import date
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
from statistics import fmean
import tempfile

try:
    from .fetch import (
        CROSS_CHECK_TOL_PP,
        INDEX_CODES,
        INDEX_COLS,
        INDEX_META,
        MARKET_FIELDS,
        MARKET_KEYS,
        MARKETS,
        SNAPSHOT_COLS,
        bj_today,
        to_float,
    )
except ImportError:
    from fetch import (
        CROSS_CHECK_TOL_PP,
        INDEX_CODES,
        INDEX_COLS,
        INDEX_META,
        MARKET_FIELDS,
        MARKET_KEYS,
        MARKETS,
        SNAPSHOT_COLS,
        bj_today,
        to_float,
    )

LOG = logging.getLogger("congestion-build")
ROOT = Path(__file__).resolve().parent
MARKER = "/*__CONGESTION_DATA__*/{}"
MIN_VALID_ROWS = 500
WARN_LEVEL = 50.0
WATCH_LEVEL = 40.0


def quantile_linear(sorted_values: list[float], q: float) -> float:
    """线性插值分位数：位置 (N - 1) * q，与本仓库其他风险模块一致。"""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("空样本无法求分位数")
    pos = (n - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def gap_aware_ma(values: list[float | None], window: int) -> list[float | None]:
    """缺口感知简单移动平均：窗口内只要存在任一 None，对应日即输出 None，绝不跨缺口计算。"""
    w = max(1, int(window))
    n = len(values)
    out: list[float | None] = [None] * n
    acc = 0.0
    valid_run = 0
    for i, v in enumerate(values):
        if v is None:
            acc = 0.0
            valid_run = 0
            continue
        acc += v
        valid_run += 1
        if valid_run > w:
            prev = values[i - w]
            assert prev is not None
            acc -= prev
            valid_run = w
        if valid_run == w:
            out[i] = acc / w
    return out


def find_gap_ranges(dates: list[str], values: list[float | None]) -> list[dict[str, object]]:
    """找出单个市场首尾有效交易日之间的连续缺失区间。"""
    valid_indices = [i for i, v in enumerate(values) if v is not None]
    if not valid_indices:
        return []
    lo, hi = valid_indices[0], valid_indices[-1]
    gaps: list[dict[str, object]] = []
    run_start: int | None = None
    for i in range(lo, hi + 1):
        if values[i] is None:
            if run_start is None:
                run_start = i
        elif run_start is not None:
            gaps.append({
                "start": dates[run_start],
                "end": dates[i - 1],
                "count": i - run_start,
            })
            run_start = None
    return gaps


def classify_status(value: float) -> tuple[str, str]:
    """按原指标定义划分风险观测状态（仅供研究观察，不作为单独择时信号）。"""
    if value >= WARN_LEVEL:
        return "warning", "触及警戒线（≥50% · 结构拥挤风险提示）"
    if value >= WATCH_LEVEL:
        return "elevated", "交易集中度偏高（40%–50% · 关注局部过热）"
    return "normal", "交易分散（<40% · 微观结构正常）"


def _load_index_csv(path: Path, *, today: date) -> tuple[dict[str, dict[str, float]], str]:
    """读取并校验八只宽基指数快照 CSV。"""
    if not path.exists():
        return {code: {} for code in INDEX_CODES}, ""
    raw_bytes = path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    result: dict[str, dict[str, float]] = {code: {} for code in INDEX_CODES}

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if list(reader.fieldnames or ()) != INDEX_COLS:
            raise ValueError(f"指数快照列名/顺序不符：{reader.fieldnames} != {INDEX_COLS}")
        prev_day = ""
        for line_no, raw in enumerate(reader, 2):
            if None in raw:
                raise ValueError(f"指数快照第 {line_no} 行存在多余列")
            d = (raw.get("date") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                raise ValueError(f"指数快照第 {line_no} 行日期格式非法：{d!r}")
            date.fromisoformat(d)
            if d > today.isoformat():
                raise ValueError(f"指数快照第 {line_no} 行出现未来日期：{d}")
            if d <= prev_day:
                raise ValueError(f"指数快照第 {line_no} 行日期重复或乱序：{d}")
            prev_day = d
            for code in INDEX_CODES:
                cell = (raw.get(code) or "").strip()
                if not cell:
                    continue
                val = to_float(cell)
                if val is None or val <= 0:
                    raise ValueError(f"指数快照第 {line_no} 行 {code} 收盘价非法：{cell!r}")
                result[code][d] = round(val, 4)
    return result, sha


def load_payload(
    snapshot_path: Path,
    index_snapshot_path: Path,
    *,
    min_valid_rows: int = MIN_VALID_ROWS,
    today: date | None = None,
) -> dict:
    """全量校验拥挤度与宽基指数快照，计算统计量并返回可嵌入模板的字典。"""
    today = today or bj_today()
    snap_bytes = snapshot_path.read_bytes()
    snap_sha = hashlib.sha256(snap_bytes).hexdigest()

    dates: list[str] = []
    per_market_pct: dict[str, list[float | None]] = {m: [] for m in MARKET_KEYS}
    per_market_top5: dict[str, list[float | None]] = {m: [] for m in MARKET_KEYS}
    per_market_total: dict[str, list[float | None]] = {m: [] for m in MARKET_KEYS}
    per_market_close: dict[str, list[float | None]] = {m: [] for m in MARKET_KEYS}

    with snapshot_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if list(reader.fieldnames or ()) != SNAPSHOT_COLS:
            raise ValueError(f"拥挤度快照列名/顺序不符：{reader.fieldnames} != {SNAPSHOT_COLS}")
        prev_day = ""
        for line_no, raw in enumerate(reader, 2):
            if None in raw:
                raise ValueError(f"快照第 {line_no} 行存在多余列")
            d = (raw.get("date") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                raise ValueError(f"快照第 {line_no} 行日期格式非法：{d!r}")
            date.fromisoformat(d)
            if d > today.isoformat():
                raise ValueError(f"快照第 {line_no} 行出现未来日期：{d}")
            if d <= prev_day:
                raise ValueError(f"快照第 {line_no} 行日期重复或乱序：{d}")
            prev_day = d
            dates.append(d)

            for m in MARKET_KEYS:
                raw_cells = {fld: (raw.get(f"{m}_{fld}") or "").strip() for fld in MARKET_FIELDS}
                if not any(raw_cells.values()):
                    # 交易日历缺口骨架行：全空允许，显式存 None
                    per_market_pct[m].append(None)
                    per_market_top5[m].append(None)
                    per_market_total[m].append(None)
                    per_market_close[m].append(None)
                    continue

                pct = to_float(raw_cells["pct"])
                close = to_float(raw_cells["close"])
                if pct is None or not (0.0 < pct <= 100.0):
                    raise ValueError(f"快照第 {line_no} 行 {m}_pct 非法：{raw_cells['pct']!r}")
                if close is None or close <= 0:
                    raise ValueError(f"快照第 {line_no} 行 {m}_close 非法：{raw_cells['close']!r}")

                top5 = to_float(raw_cells["top5_yi"]) if raw_cells["top5_yi"] else None
                total = to_float(raw_cells["total_yi"]) if raw_cells["total_yi"] else None
                if raw_cells["top5_yi"] and (top5 is None or top5 <= 0):
                    raise ValueError(f"快照第 {line_no} 行 {m}_top5_yi 非法：{raw_cells['top5_yi']!r}")
                if raw_cells["total_yi"] and (total is None or total <= 0):
                    raise ValueError(f"快照第 {line_no} 行 {m}_total_yi 非法：{raw_cells['total_yi']!r}")
                if top5 is not None and total is not None:
                    if top5 > total * 1.005:
                        raise ValueError(f"快照第 {line_no} 行 {m} 前5%成交额大于总成交额")
                    calc = top5 / total * 100.0
                    if abs(calc - pct) > CROSS_CHECK_TOL_PP:
                        raise ValueError(
                            f"快照第 {line_no} 行 {m} 成交额比值({calc:.2f}%)与拥挤度({pct:.2f}%)不一致"
                        )

                per_market_pct[m].append(round(pct, 4))
                per_market_top5[m].append(round(top5, 2) if top5 is not None else None)
                per_market_total[m].append(round(total, 2) if total is not None else None)
                per_market_close[m].append(round(close, 2))

    if not dates:
        raise ValueError("拥挤度快照为空")

    idx_maps, idx_sha = _load_index_csv(index_snapshot_path, today=today)

    # 校验并计算三市场统计量
    markets_payload: dict[str, dict] = {}
    for m in MARKET_KEYS:
        meta = MARKETS[m]
        pcts = per_market_pct[m]
        top5s = per_market_top5[m]
        totals = per_market_total[m]
        closes = per_market_close[m]

        valid_pairs = [(i, v) for i, v in enumerate(pcts) if v is not None]
        if len(valid_pairs) < min_valid_rows:
            raise ValueError(
                f"{meta['name']} 有效交易日数 {len(valid_pairs)} < 最低要求 {min_valid_rows}"
            )
        first_i, last_i = valid_pairs[0][0], valid_pairs[-1][0]
        valid_vals = [v for _, v in valid_pairs]
        ordered = sorted(valid_vals)

        ma5 = gap_aware_ma(pcts, 5)
        ma10 = gap_aware_ma(pcts, 10)
        ma20 = gap_aware_ma(pcts, 20)
        valid_ma5 = [v for v in ma5 if v is not None]

        latest_raw = float(pcts[last_i])  # type: ignore[arg-type]
        raw_latest_ma5 = ma5[last_i]
        latest_ma5 = round(raw_latest_ma5, 4) if raw_latest_ma5 is not None else None
        latest_ma10 = round(ma10[last_i], 4) if ma10[last_i] is not None else None
        latest_ma20 = round(ma20[last_i], 4) if ma20[last_i] is not None else None

        max_val = max(valid_vals)
        min_val = min(valid_vals)
        max_date = dates[next(i for i, v in valid_pairs if v == max_val)]
        min_date = dates[next(i for i, v in valid_pairs if v == min_val)]

        gap_ranges = find_gap_ranges(dates, pcts)
        gap_count = sum(int(g["count"]) for g in gap_ranges)

        eval_val = latest_ma5 if latest_ma5 is not None else latest_raw
        status_code, status_label = classify_status(eval_val)

        latest_rank_pct = 100.0 * sum(v <= latest_raw for v in valid_vals) / len(valid_vals)
        latest_ma5_rank_pct = (
            100.0 * sum(v <= raw_latest_ma5 for v in valid_ma5) / len(valid_ma5)
            if raw_latest_ma5 is not None and valid_ma5
            else None
        )

        # 用乐咕自带基准收盘价补齐 index_maps 中对应基准指数仍缺失的日期
        bcode = meta["benchmark_code"]
        bmap = idx_maps.setdefault(bcode, {})
        for d, c in zip(dates, closes):
            if c is not None and d not in bmap:
                bmap[d] = c

        markets_payload[m] = {
            "key": m,
            "name": meta["name"],
            "short_name": meta["short_name"],
            "benchmark_code": bcode,
            "benchmark_name": meta["benchmark_name"],
            "desc": meta["desc"],
            "stats": {
                "start": dates[first_i],
                "end": dates[last_i],
                "valid_count": len(valid_vals),
                "gap_count": gap_count,
                "gap_ranges": gap_ranges,
                "latest_raw": round(latest_raw, 2),
                "latest_ma5": round(latest_ma5, 2) if latest_ma5 is not None else None,
                "latest_ma10": round(latest_ma10, 2) if latest_ma10 is not None else None,
                "latest_ma20": round(latest_ma20, 2) if latest_ma20 is not None else None,
                "latest_top5_yi": top5s[last_i],
                "latest_total_yi": totals[last_i],
                "latest_close": closes[last_i],
                "latest_rank_pct": round(latest_rank_pct, 2),
                "latest_ma5_rank_pct": round(latest_ma5_rank_pct, 2) if latest_ma5_rank_pct is not None else None,
                "p10": round(quantile_linear(ordered, 0.10), 2),
                "p50": round(quantile_linear(ordered, 0.50), 2),
                "p90": round(quantile_linear(ordered, 0.90), 2),
                "mean": round(fmean(valid_vals), 2),
                "min": round(min_val, 2),
                "min_date": min_date,
                "max": round(max_val, 2),
                "max_date": max_date,
                "over_warn_raw_days": sum(1 for v in valid_vals if v >= WARN_LEVEL),
                "over_warn_ma5_days": sum(1 for v in valid_ma5 if v >= WARN_LEVEL),
                "status_code": status_code,
                "status_label": status_label,
            },
            "pct": [round(v, 2) if v is not None else None for v in pcts],
            "top5_yi": top5s,
            "total_yi": totals,
        }

    # 对齐八只宽基指数到同一交易日历 dates
    indexes_payload: dict[str, dict] = {}
    for code in INDEX_CODES:
        imeta = INDEX_META[code]
        cmap = idx_maps.get(code, {})
        aligned = [round(cmap[d], 2) if d in cmap else None for d in dates]
        valid_idx = [(dates[i], v) for i, v in enumerate(aligned) if v is not None]
        indexes_payload[code] = {
            "code": code,
            "name": imeta["name"],
            "valid_count": len(valid_idx),
            "start": valid_idx[0][0] if valid_idx else None,
            "latest_date": valid_idx[-1][0] if valid_idx else None,
            "latest_close": valid_idx[-1][1] if valid_idx else None,
            "closes": aligned,
        }

    # 汇总三市场公共展示区间
    latest_valid_end = max(markets_payload[m]["stats"]["end"] for m in MARKET_KEYS)
    earliest_valid_start = min(markets_payload[m]["stats"]["start"] for m in MARKET_KEYS)

    payload = {
        "schema": 1,
        "warn_level": WARN_LEVEL,
        "watch_level": WATCH_LEVEL,
        "start": earliest_valid_start,
        "end": latest_valid_end,
        "calendar_count": len(dates),
        "snapshot_sha256": snap_sha,
        "index_sha256": idx_sha,
        "dates": dates,
        "market_order": list(MARKET_KEYS),
        "markets": markets_payload,
        "index_order": list(INDEX_CODES),
        "indexes": indexes_payload,
    }
    LOG.info(
        "校验完成：%s ~ %s（日历 %d 行）；全A最新=%.2f%%(MA5=%s) 深市=%.2f%%(MA5=%s) 创业板=%.2f%%(MA5=%s)",
        earliest_valid_start,
        latest_valid_end,
        len(dates),
        markets_payload["ashares"]["stats"]["latest_raw"],
        markets_payload["ashares"]["stats"]["latest_ma5"],
        markets_payload["szshares"]["stats"]["latest_raw"],
        markets_payload["szshares"]["stats"]["latest_ma5"],
        markets_payload["cyshares"]["stats"]["latest_raw"],
        markets_payload["cyshares"]["stats"]["latest_ma5"],
    )
    return payload


def build(
    snapshot_path: Path,
    index_snapshot_path: Path,
    target: Path,
    *,
    template: Path | None = None,
    min_valid_rows: int = MIN_VALID_ROWS,
    today: date | None = None,
) -> dict:
    """校验快照并原子生成 docs/congestion.html。"""
    payload = load_payload(
        snapshot_path,
        index_snapshot_path,
        min_valid_rows=min_valid_rows,
        today=today,
    )
    tpl_path = template or ROOT / "template.html"
    html = tpl_path.read_text(encoding="utf-8")
    if html.count(MARKER) != 1:
        raise ValueError(f"模板缺少唯一数据占位符 {MARKER}")

    inline = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    inline = (
        inline.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    rendered = html.replace(MARKER, inline)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="congestion-page-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    LOG.info("已生成大盘拥挤度页面 %s（%d 字节）", target, target.stat().st_size)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建大盘拥挤度风险观测指标静态页")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "snapshot.csv")
    parser.add_argument("--index-snapshot", type=Path, default=ROOT / "index_snapshot.csv")
    parser.add_argument("--output", type=Path, default=ROOT.parent / "docs" / "congestion.html")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("run.log", encoding="utf-8")],
    )
    try:
        build(args.snapshot, args.index_snapshot, args.output)
        return 0
    except Exception:
        LOG.exception("大盘拥挤度页面生成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
