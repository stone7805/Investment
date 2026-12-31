#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""指数 5 年市盈率分位筛选核心：清洗、统计校验、分位计算与多格式导出（无网络依赖）。

统计与校验口径：
1. 五年窗口：[end - 5 个日历年, end]（含首尾），跨闰年按 DateOffset(years=5) 对齐；
2. 原始 PE 为空、NaN、非有限或 <= 0（亏损/缺失）的记录显式剔除并计入审计字段，绝不填零或前值填充；
3. 同一日期完全重复记录去重，同日数值冲突或出现未来日期直接报错；
4. 近五年历史分位采用经验分布口径：`count(PE <= 最新有效 PE) / 有效样本数 * 100`（与 relative_valuation 模块一致）；
5. P10 / P20 / P50 / P80 / P90 采用线性插值位置 `(N - 1) * q`（与本仓库其余风险/估值模块一致）；
6. 筛选条件默认为严格低于阈值（`percentile < 20.0`），且最新有效 PE 日期滞后不超过 14 天。
"""
from __future__ import annotations

import csv
import json
import math
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

BJ_TZ = ZoneInfo("Asia/Shanghai")

GROUPS: tuple[str, ...] = ("中证指数", "深证系列", "国证跨市场")

CATEGORIES: tuple[str, ...] = ("规模", "行业", "主题", "策略", "风格", "综合", "定制")

CNI_TYPE_MAP: dict[str, tuple[str, str, str]] = {
    # indextype -> (group, normalized_category, official_label)
    "100": ("深证系列", "规模", "深证指数-规模指数"),
    "101": ("深证系列", "行业", "深证指数-行业指数"),
    "102": ("深证系列", "风格", "深证指数-风格指数"),
    "103": ("深证系列", "主题", "深证指数-主题指数"),
    "104": ("深证系列", "策略", "深证指数-策略指数"),
    "105": ("深证系列", "综合", "深证指数-综合指数"),
    "108": ("深证系列", "定制", "深证指数-定制指数"),
    "200": ("国证跨市场", "规模", "国证指数-规模指数"),
    "201": ("国证跨市场", "行业", "国证指数-行业指数"),
    "202": ("国证跨市场", "风格", "国证指数-风格指数"),
    "203": ("国证跨市场", "主题", "国证指数-主题指数"),
    "204": ("国证跨市场", "策略", "国证指数-策略指数"),
    "205": ("国证跨市场", "综合", "国证指数-综合指数"),
    "208": ("国证跨市场", "定制", "国证指数-定制指数"),
    "210": ("国证跨市场", "主题", "国证指数-跨境指数"),
}

CSI_CLASSIFY_SET: frozenset[str] = frozenset({"规模", "行业", "主题", "策略", "风格", "综合"})

DEFAULT_YEARS = 5
DEFAULT_THRESHOLD = 20.0
MIN_SAMPLES_DAILY = 60
MIN_SAMPLES_WEEKLY = 30
MAX_STALE_DAYS = 14
SCHEMA_VERSION = 1


def bj_today(now: datetime | None = None) -> date:
    """返回北京时间（Asia/Shanghai）的当日日期。"""
    dt = now if now is not None else datetime.now(BJ_TZ)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ).date()


def window_bounds(end: date, years: int = DEFAULT_YEARS) -> tuple[date, date]:
    """计算 [end - years, end] 日历窗口（含首尾）。"""
    if not 1 <= years <= 30:
        raise ValueError(f"回看年数须在 1 至 30 之间，收到：{years}")
    start = (pd.Timestamp(end) - pd.DateOffset(years=years)).date()
    return start, end


def quantile_linear(sorted_values: list[float], q: float) -> float:
    """线性插值分位数：位置 (N - 1) * q。"""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("空样本无法求分位数")
    if not 0.0 <= q <= 1.0:
        raise ValueError(f"分位点须在 [0, 1]，收到：{q}")
    pos = (n - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def normalize_pe_series(
    rows: list[tuple[str, float | None]] | pd.DataFrame,
    code: str,
    start: date,
    end: date,
    *,
    today: date | None = None,
) -> tuple[list[tuple[str, float]], dict[str, int]]:
    """清洗并校验单个指数的 PE 序列。

    返回 `(valid_rows, audit)`：
    - `valid_rows`: 按日期严格升序排列的 `(YYYY-MM-DD, pe_float)` 列表（仅含有限正值 PE 且位于 `[start, end]`）；
    - `audit`: `{"total_rows": ..., "valid_count": ..., "missing_count": ...}`。
    """
    ref_today = today or bj_today()
    if isinstance(rows, pd.DataFrame):
        if not {"date", "pe"}.issubset(rows.columns):
            raise ValueError(f"{code} 缺少 date / pe 列")
        pairs: list[tuple[Any, Any]] = list(zip(rows["date"].tolist(), rows["pe"].tolist()))
    else:
        pairs = list(rows)

    if not pairs:
        raise ValueError(f"{code} 原始序列为空")

    by_date: dict[date, float | None] = {}
    for raw_date, raw_pe in pairs:
        ts = pd.to_datetime(raw_date, errors="raise")
        if pd.isna(ts):
            raise ValueError(f"{code} 存在空日期")
        d = ts.date()
        if d > ref_today:
            raise ValueError(f"{code} 存在未来日期：{d.isoformat()}")
        if raw_pe is None or (isinstance(raw_pe, float) and math.isnan(raw_pe)) or pd.isna(raw_pe):
            val: float | None = None
        else:
            if isinstance(raw_pe, bool):
                raise ValueError(f"{code} 的 PE 值非法：{raw_pe!r}")
            val = float(raw_pe)
            if not math.isfinite(val):
                raise ValueError(f"{code} 在 {d.isoformat()} 存在非有限 PE：{val!r}")
        if d in by_date:
            prev = by_date[d]
            if prev != val and not (
                prev is not None and val is not None and math.isclose(prev, val, abs_tol=1e-9, rel_tol=1e-9)
            ):
                raise ValueError(f"{code} 在 {d.isoformat()} 存在冲突的重复 PE：{prev} vs {val}")
            continue
        by_date[d] = val

    in_window = sorted((d, v) for d, v in by_date.items() if start <= d <= end)
    if not in_window:
        raise ValueError(f"{code} 在窗口 [{start}, {end}] 内无记录")

    valid_rows: list[tuple[str, float]] = []
    missing_count = 0
    for d, v in in_window:
        if v is None or v <= 0:
            missing_count += 1
        else:
            valid_rows.append((d.isoformat(), round(float(v), 6)))

    audit = {
        "total_rows": len(in_window),
        "valid_count": len(valid_rows),
        "missing_count": missing_count,
    }
    return valid_rows, audit


def compute_pe_stats(
    valid_rows: list[tuple[str, float]],
    audit: dict[str, int],
    *,
    end: date,
    freq: str = "daily",
    threshold: float = DEFAULT_THRESHOLD,
    min_samples: int | None = None,
    max_stale_days: int = MAX_STALE_DAYS,
) -> dict[str, Any]:
    """根据清洗后的有效正值 PE 序列计算 5 年分位与关键统计量。"""
    min_req = min_samples if min_samples is not None else (
        MIN_SAMPLES_WEEKLY if freq == "weekly" else MIN_SAMPLES_DAILY
    )
    n = len(valid_rows)
    if n < min_req:
        raise ValueError(f"有效 PE 样本不足 {min_req} 条（实际 {n} 条）")

    values = [v for _, v in valid_rows]
    sorted_vals = sorted(values)
    first_date, _ = valid_rows[0]
    latest_date, latest_pe = valid_rows[-1]

    le_count = sum(1 for v in values if v <= latest_pe)
    percentile = (le_count / n) * 100.0

    p10 = quantile_linear(sorted_vals, 0.10)
    p20 = quantile_linear(sorted_vals, 0.20)
    p50 = quantile_linear(sorted_vals, 0.50)
    p80 = quantile_linear(sorted_vals, 0.80)
    p90 = quantile_linear(sorted_vals, 0.90)
    mean_pe = sum(values) / n

    latest_d = date.fromisoformat(latest_date)
    first_d = date.fromisoformat(first_date)
    lag_days = (end - latest_d).days
    span_years = round((latest_d - first_d).days / 365.25, 2)
    is_stale = lag_days > max_stale_days
    under_threshold = (not is_stale) and (percentile < threshold)

    return {
        "latest_date": latest_date,
        "first_date": first_date,
        "latest_pe": round(latest_pe, 4),
        "percentile": round(percentile, 2),
        "p10": round(p10, 4),
        "p20": round(p20, 4),
        "p50": round(p50, 4),
        "p80": round(p80, 4),
        "p90": round(p90, 4),
        "min_pe": round(sorted_vals[0], 4),
        "max_pe": round(sorted_vals[-1], 4),
        "mean_pe": round(mean_pe, 4),
        "gap_to_p20_pct": round((latest_pe / p20 - 1.0) * 100.0, 2),
        "gap_to_p50_pct": round((latest_pe / p50 - 1.0) * 100.0, 2),
        "valid_count": n,
        "missing_count": int(audit["missing_count"]),
        "total_rows": int(audit["total_rows"]),
        "span_years": span_years,
        "lag_days": lag_days,
        "is_stale": is_stale,
        "under_threshold": under_threshold,
    }


def downsample_series(valid_rows: list[tuple[str, float]], *, max_points: int = 300) -> list[list[Any]]:
    """压缩静态网页内嵌曲线点数：周频保持原样，日频按 ISO 周末抽样并严格保留首尾精确点。

    注意：所有分位数与统计 KPI 均基于完整原始序列计算，不由此抽样结果重算。
    """
    if len(valid_rows) <= max_points:
        return [[d, round(v, 3)] for d, v in valid_rows]

    weekly: dict[tuple[int, int], tuple[str, float]] = {}
    for d_str, v in valid_rows:
        iso = date.fromisoformat(d_str).isocalendar()
        weekly[(iso.year, iso.week)] = (d_str, v)

    sampled = sorted(weekly.values(), key=lambda item: item[0])
    # 确保首点与最新点精确存在
    if sampled[0][0] != valid_rows[0][0]:
        sampled.insert(0, valid_rows[0])
    if sampled[-1][0] != valid_rows[-1][0]:
        sampled.append(valid_rows[-1])
    else:
        sampled[-1] = valid_rows[-1]
    return [[d, round(v, 3)] for d, v in sampled]


def build_snapshot_payload(
    records: list[dict[str, Any]],
    *,
    start: date,
    end: date,
    years: int = DEFAULT_YEARS,
    threshold: float = DEFAULT_THRESHOLD,
    universe_mode: str = "curated",
    catalog_summary: dict[str, Any] | None = None,
    failures: list[dict[str, str]] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """组装标准化快照 payload 并执行完整性门禁校验。"""
    if not records:
        raise ValueError("筛选结果为空，拒绝生成快照")

    # 排序：先按体系顺序、再按 5 年 PE 分位升序、再按代码升序
    group_order = {g: i for i, g in enumerate(GROUPS)}
    ordered = sorted(
        records,
        key=lambda r: (
            r["stats"]["percentile"],
            group_order.get(r["group"], 99),
            r["code"],
        ),
    )

    under_list = [r for r in ordered if r["stats"]["under_threshold"]]
    latest_dates = [r["stats"]["latest_date"] for r in ordered if not r["stats"]["is_stale"]]
    latest_data_date = max(latest_dates) if latest_dates else max(r["stats"]["latest_date"] for r in ordered)

    by_group: dict[str, dict[str, Any]] = {}
    for g in GROUPS:
        g_all = [r for r in ordered if r["group"] == g]
        g_under = [r for r in g_all if r["stats"]["under_threshold"]]
        cats: dict[str, dict[str, int]] = {}
        for r in g_all:
            cat = r["category"]
            entry = cats.setdefault(cat, {"total": 0, "under": 0})
            entry["total"] += 1
            if r["stats"]["under_threshold"]:
                entry["under"] += 1
        by_group[g] = {
            "total": len(g_all),
            "under": len(g_under),
            "categories": cats,
        }

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "generated_at": generated_at or datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M CST"),
        "universe_mode": universe_mode,
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "years": years,
            "threshold": threshold,
        },
        "summary": {
            "total_screened": len(ordered),
            "under_threshold_count": len(under_list),
            "stale_count": sum(1 for r in ordered if r["stats"]["is_stale"]),
            "failed_count": len(failures or []),
            "latest_data_date": latest_data_date,
            "by_group": by_group,
        },
        "catalog": catalog_summary or {},
        "items": ordered,
        "failures": failures or [],
    }
    check_snapshot(payload)
    return payload


def check_snapshot(payload: dict[str, Any]) -> None:
    """发布前严格校验快照结构、数值有限性、日期合法性与汇总一致性。"""
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"快照 schema 不匹配：{payload.get('schema') if isinstance(payload, dict) else None}")

    window = payload.get("window")
    if not isinstance(window, dict):
        raise ValueError("快照缺少 window")
    start = date.fromisoformat(window["start"])
    end = date.fromisoformat(window["end"])
    threshold = float(window["threshold"])
    if end < start or not 0 < threshold <= 100:
        raise ValueError("窗口日期或分位阈值不合法")

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("快照 items 为空")

    seen_keys: set[tuple[str, str]] = set()
    under_count = 0
    stale_count = 0
    for item in items:
        code = str(item.get("code", "")).strip()
        group = item.get("group")
        category = item.get("category")
        if not code or group not in GROUPS or not isinstance(category, str) or not category.strip():
            raise ValueError(f"指数元数据非法：{code!r} / {group!r} / {category!r}")
        key = (group, code)
        if key in seen_keys:
            raise ValueError(f"同体系下指数代码重复：{key}")
        seen_keys.add(key)

        stats = item.get("stats")
        if not isinstance(stats, dict):
            raise ValueError(f"{code} 缺少 stats")
        for num_field in ("latest_pe", "percentile", "p10", "p20", "p50", "p80", "p90", "min_pe", "max_pe", "mean_pe"):
            v = stats.get(num_field)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                raise ValueError(f"{code} 的 {num_field} 非有限数值：{v!r}")
        if stats["latest_pe"] <= 0 or not 0.0 <= stats["percentile"] <= 100.0:
            raise ValueError(f"{code} 的 PE 或分位越界")
        if not (stats["min_pe"] <= stats["p20"] <= stats["p50"] <= stats["p80"] <= stats["max_pe"] + 1e-6):
            raise ValueError(f"{code} 分位数顺序异常")
        first_d = date.fromisoformat(stats["first_date"])
        latest_d = date.fromisoformat(stats["latest_date"])
        if not (start <= first_d <= latest_d <= end):
            raise ValueError(f"{code} 样本日期超出窗口 [{start}, {end}]")

        expected_stale = (end - latest_d).days > MAX_STALE_DAYS
        if bool(stats.get("is_stale")) != expected_stale:
            raise ValueError(f"{code} 过期标记不一致")
        expected_under = (not expected_stale) and (stats["percentile"] < threshold)
        if bool(stats.get("under_threshold")) != expected_under:
            raise ValueError(f"{code} 低于阈值标记不一致")
        if expected_under:
            under_count += 1
        if expected_stale:
            stale_count += 1

        series = item.get("series")
        if not isinstance(series, list) or len(series) < 2:
            raise ValueError(f"{code} 缺少有效曲线 series")
        prev_d = ""
        for pt in series:
            if not isinstance(pt, list) or len(pt) != 2:
                raise ValueError(f"{code} 曲线点格式错误")
            pt_d, pt_pe = pt[0], pt[1]
            if pt_d <= prev_d:
                raise ValueError(f"{code} 曲线日期未严格递增：{prev_d} -> {pt_d}")
            if not isinstance(pt_pe, (int, float)) or not math.isfinite(pt_pe) or pt_pe <= 0:
                raise ValueError(f"{code} 曲线含非法 PE：{pt_pe!r}")
            prev_d = pt_d
        if series[-1][0] != stats["latest_date"]:
            raise ValueError(f"{code} 曲线末日与 stats.latest_date 不一致")

    summary = payload.get("summary") or {}
    if summary.get("total_screened") != len(items):
        raise ValueError("summary.total_screened 与 items 数量不一致")
    if summary.get("under_threshold_count") != under_count:
        raise ValueError("summary.under_threshold_count 与逐项重算不一致")
    if summary.get("stale_count") != stale_count:
        raise ValueError("summary.stale_count 与逐项重算不一致")


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """原子写回文本文件，避免半写入损坏已有快照。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        Path(tmp).replace(path)
    finally:
        if Path(tmp).exists():
            Path(tmp).unlink()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    atomic_write_text(path, text, encoding="utf-8")


CSV_COLUMNS: tuple[str, ...] = (
    "指数体系",
    "官方分类",
    "细分类别",
    "指数代码",
    "指数简称",
    "最新PE(TTM)",
    "5年PE百分位(%)",
    "低于20%分位",
    "5年P20",
    "5年中位数(P50)",
    "5年P80",
    "5年最低PE",
    "5年最高PE",
    "距P20幅度(%)",
    "距中位数幅度(%)",
    "有效样本数",
    "数据跨度(年)",
    "起始日期",
    "最新有效日",
    "数据频率",
    "数据来源",
    "接口代码",
)


def item_to_row(item: dict[str, Any]) -> dict[str, Any]:
    s = item["stats"]
    return {
        "指数体系": item["group"],
        "官方分类": item["category"],
        "细分类别": item.get("official_label") or item["category"],
        "指数代码": item["code"],
        "指数简称": item["name"],
        "最新PE(TTM)": s["latest_pe"],
        "5年PE百分位(%)": s["percentile"],
        "低于20%分位": "是" if s["under_threshold"] else "否",
        "5年P20": s["p20"],
        "5年中位数(P50)": s["p50"],
        "5年P80": s["p80"],
        "5年最低PE": s["min_pe"],
        "5年最高PE": s["max_pe"],
        "距P20幅度(%)": s["gap_to_p20_pct"],
        "距中位数幅度(%)": s["gap_to_p50_pct"],
        "有效样本数": s["valid_count"],
        "数据跨度(年)": s["span_years"],
        "起始日期": s["first_date"],
        "最新有效日": s["latest_date"],
        "数据频率": "日频" if item.get("freq") == "daily" else "周频",
        "数据来源": item.get("source", ""),
        "接口代码": item.get("api_code", ""),
    }


def export_csv(items: list[dict[str, Any]], path: Path) -> None:
    """导出 UTF-8-BOM CSV（Excel 双击不乱码）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(CSV_COLUMNS))
            writer.writeheader()
            for item in items:
                writer.writerow(item_to_row(item))
        os.chmod(tmp, 0o644)
        Path(tmp).replace(path)
    finally:
        if Path(tmp).exists():
            Path(tmp).unlink()


def export_excel(payload: dict[str, Any], path: Path) -> None:
    """导出多工作表 Excel 分析报告（低于阈值清单 / 分类统计 / 全量指数）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    items = payload["items"]
    under = [it for it in items if it["stats"]["under_threshold"]]
    threshold = payload["window"]["threshold"]

    df_under = pd.DataFrame([item_to_row(it) for it in under], columns=list(CSV_COLUMNS))
    df_all = pd.DataFrame([item_to_row(it) for it in items], columns=list(CSV_COLUMNS))

    summary_rows = []
    for g in GROUPS:
        g_meta = payload["summary"]["by_group"].get(g, {})
        for cat, counts in sorted((g_meta.get("categories") or {}).items()):
            ratio = round(counts["under"] / counts["total"] * 100.0, 1) if counts["total"] else 0.0
            summary_rows.append({
                "指数体系": g,
                "官方分类": cat,
                "筛查指数数": counts["total"],
                f"低于{threshold:g}%分位数": counts["under"],
                "低估占比(%)": ratio,
            })
    df_summary = pd.DataFrame(summary_rows)

    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".xlsx", dir=path.parent)
    os.close(fd)
    try:
        with pd.ExcelWriter(tmp, engine="openpyxl") as writer:
            df_under.to_excel(writer, sheet_name=f"低于{threshold:g}%分位指数", index=False)
            df_summary.to_excel(writer, sheet_name="体系与分类汇总", index=False)
            df_all.to_excel(writer, sheet_name="全量筛选池明细", index=False)
        os.chmod(tmp, 0o644)
        Path(tmp).replace(path)
    finally:
        if Path(tmp).exists():
            Path(tmp).unlink()


def render_markdown_report(payload: dict[str, Any]) -> str:
    """生成可直接阅读或嵌入文档的 Markdown 筛选报告。"""
    w = payload["window"]
    s = payload["summary"]
    threshold = w["threshold"]
    items = payload["items"]
    under = [it for it in items if it["stats"]["under_threshold"]]

    lines = [
        f"# 指数近 {w['years']} 年市盈率低于 {threshold:g}% 百分位筛选报告",
        "",
        f"- **统计窗口**：`{w['start']}` 至 `{w['end']}`（最新有效交易日：`{s['latest_data_date']}`）",
        f"- **筛选结果**：共评估 **{s['total_screened']}** 只指数，筛选出 **{s['under_threshold_count']}** 只近 {w['years']} 年 PE 低于 **{threshold:g}%** 百分位",
        f"- **口径说明**：涵盖中证指数官方分类（规模/行业/主题/策略/风格/综合）、深证系列（国证官网 1xx）及国证跨市场（国证官网 2xx）；历史分位按有效正值 PE 的 `<= 最新值` 占比计算。",
        "",
        "## 各体系命中概览",
        "",
        f"| 指数体系 | 评估指数数 | 低于 {threshold:g}% 百分位数 | 占比 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for g in GROUPS:
        gm = s["by_group"].get(g, {"total": 0, "under": 0})
        ratio = (gm["under"] / gm["total"] * 100.0) if gm["total"] else 0.0
        lines.append(f"| {g} | {gm['total']} | {gm['under']} | {ratio:.1f}% |")

    for g in GROUPS:
        g_under = [it for it in under if it["group"] == g]
        lines.extend(["", f"## {g}（命中 {len(g_under)} 只）", ""])
        if not g_under:
            lines.append(f"当前无近 {w['years']} 年 PE 低于 {threshold:g}% 百分位的指数。")
            continue
        lines.extend([
            "| 官方分类 | 代码 | 指数简称 | 最新 PE | 5年分位 | 5年 P20 | 5年中位数 | 有效样本 | 最新有效日 | 数据源 |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
        ])
        for it in sorted(g_under, key=lambda x: (x["category"], x["stats"]["percentile"])):
            st = it["stats"]
            freq_tag = "日" if it.get("freq") == "daily" else "周"
            lines.append(
                f"| {it['category']} | `{it['code']}` | {it['name']} | {st['latest_pe']:.2f} | "
                f"**{st['percentile']:.2f}%** | {st['p20']:.2f} | {st['p50']:.2f} | "
                f"{st['valid_count']}({freq_tag}) | {st['latest_date']} | {it.get('source', '')} |"
            )
    lines.append("")
    return "\n".join(lines)
