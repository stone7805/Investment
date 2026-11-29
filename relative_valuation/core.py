#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""相对估值的清洗、同日对齐、分位计算与发布前校验（无网络）。"""
from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import pandas as pd

EXPECTED_CODES = (
    "932000.CSI", "399006.SZ", "000688.SH", "000905.SH",
    "000852.SH", "399001.SZ", "000922.CSI", "399975.SZ",
)
BENCHMARK_CODE = "000300.SH"
COLUMNS = ("date", "close", "pe", "pb", "roe")
MIN_OBSERVATIONS = 60
MAX_STALE_DAYS = 14


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or set(config) != {"benchmark", "targets"}:
        raise ValueError("配置需要 benchmark 和 targets")
    bench = config["benchmark"]
    if not isinstance(bench, dict) or bench.get("code") != BENCHMARK_CODE or not bench.get("name"):
        raise ValueError("基准必须是沪深300（000300.SH）")
    targets = config["targets"]
    if not isinstance(targets, list) or [t.get("code") for t in targets if isinstance(t, dict)] != list(EXPECTED_CODES):
        raise ValueError("配置的目标指数及顺序必须与八项约定一致")
    if any(not isinstance(t, dict) or set(t) != {"code", "name", "alias"}
           or not all(isinstance(t[k], str) and t[k].strip() for k in t) for t in targets):
        raise ValueError("每个指数必须有非空 code/name/alias")
    return config


def normalize_index(frame: pd.DataFrame, code: str, start: date, end: date) -> tuple[pd.DataFrame, dict]:
    """完整检查原始数据，再裁剪五年；非正 PE/PB 不参与比值，不伪造。"""
    if not set(COLUMNS).issubset(frame.columns) or frame.empty:
        raise ValueError(f"{code} 缺少日期/收盘/PE/PB/ROE 或原始数据为空")
    d = frame[list(COLUMNS)].copy()
    d["date"] = pd.to_datetime(d["date"], format="%Y-%m-%d", errors="raise")
    if d["date"].isna().any() or d["date"].duplicated().any():
        raise ValueError(f"{code} 日期缺失或重复")
    if (d["date"].dt.date > date.today()).any():
        raise ValueError(f"{code} 包含未来日期")
    for field in COLUMNS[1:]:
        d[field] = pd.to_numeric(d[field], errors="raise")
        if d[field].notna().any() and not d[field].dropna().map(math.isfinite).all():
            raise ValueError(f"{code} 的 {field} 存在无穷数")
    if d["close"].isna().any() or (d["close"] <= 0).any():
        raise ValueError(f"{code} 收盘值缺失或非正")
    d = d.loc[d["date"].dt.date.between(start, end)].sort_values("date")
    if d.empty:
        raise ValueError(f"{code} 在所选五年区间无记录")
    missing = {field: int((d[field].isna() | (d[field] <= 0)).sum()) for field in ("pe", "pb")}
    for field in ("pe", "pb"):
        d.loc[d[field] <= 0, field] = float("nan")
    d = d.set_index("date")
    d.index.name = "date"
    return d, {"rows": int(len(d)), "missing_pe": missing["pe"], "missing_pb": missing["pb"],
               "first_raw": d.index[0].date().isoformat(), "last_raw": d.index[-1].date().isoformat()}


def _summary(rows: list[dict], field: str, *, label: str = "相对") -> dict:
    # 与所附原程序 percentile_of_last 一致：小于或等于当前值的样本占比。
    valid = [(r["date"], r[field]) for r in rows if r[field] is not None]
    if len(valid) < MIN_OBSERVATIONS:
        raise ValueError(f"{label}{field.upper()}有效样本不足 {MIN_OBSERVATIONS} 条：{len(valid)}")
    values = pd.Series([v for _, v in valid], dtype="float64")
    latest = float(valid[-1][1])
    q = values.quantile([0.2, 0.5, 0.8])
    return {"first": valid[0][0], "date": valid[-1][0], "count": len(valid),
            "latest": latest, "percentile": float((values <= latest).mean() * 100),
            "p20": float(q.loc[0.2]), "p50": float(q.loc[0.5]), "p80": float(q.loc[0.8])}


def absolute_series(index: pd.DataFrame) -> dict:
    """仅用目标指数自身的五年原始交易日，不受基准缺失日期影响。"""
    rows = [{"date": stamp.date().isoformat(),
             "pe": None if pd.isna(row["pe"]) else float(row["pe"]),
             "pb": None if pd.isna(row["pb"]) else float(row["pb"])}
            for stamp, row in index[["pe", "pb"]].iterrows()]
    return {"rows": rows,
            "stats": {field: _summary(rows, field, label="自身") for field in ("pe", "pb")}}


def relative_pair(main: pd.DataFrame, bench: pd.DataFrame) -> dict:
    common = main[["pe", "pb"]].join(bench[["pe", "pb"]], how="inner", lsuffix="_main", rsuffix="_bench")
    if common.empty:
        raise ValueError("主指数和沪深300没有同日记录")
    rows = []
    for stamp, r in common.iterrows():
        row = {"date": stamp.date().isoformat()}
        for field in ("pe", "pb"):
            a, b = r[f"{field}_main"], r[f"{field}_bench"]
            row[field] = round(float(a / b), 8) if pd.notna(a) and pd.notna(b) and a > 0 and b > 0 else None
        rows.append(row)
    stats = {field: _summary(rows, field) for field in ("pe", "pb")}
    for field in ("pe", "pb"):
        at = pd.Timestamp(stats[field]["date"])
        stats[field]["target_value"] = float(common.loc[at, f"{field}_main"])
        stats[field]["benchmark_value"] = float(common.loc[at, f"{field}_bench"])
    return {"rows": rows, "stats": stats}


def build_snapshot(frames: dict[str, pd.DataFrame], config: dict, end: date,
                   sources: dict[str, str] | None = None) -> dict:
    start = (pd.Timestamp(end) - pd.DateOffset(years=5)).date()
    codes = {BENCHMARK_CODE, *EXPECTED_CODES}
    if set(frames) != codes:
        raise ValueError(f"缺少/多余指数数据：{sorted(codes ^ set(frames))}")
    cleaned, metadata = {}, {}
    for code in (BENCHMARK_CODE, *EXPECTED_CODES):
        cleaned[code], metadata[code] = normalize_index(frames[code], code, start, end)
    result = {}
    for target in config["targets"]:
        code = target["code"]
        pair = relative_pair(cleaned[code], cleaned[BENCHMARK_CODE])
        absolute = absolute_series(cleaned[code])
        for kind, group in (("相对", pair), ("自身", absolute)):
            for field, stat in group["stats"].items():
                lag = (end - date.fromisoformat(stat["date"])).days
                if lag > MAX_STALE_DAYS:
                    raise ValueError(f"{code} {kind}{field.upper()}最后有效日 {stat['date']} 滞后 {lag} 天，本次停止部署")
                stat["lag_days"] = lag
        result[code] = {**target, **pair, "absolute": absolute, "raw": metadata[code],
                        "source": (sources or {}).get(code, "公开接口")}
    return {"schema": 2, "benchmark": {**config["benchmark"], "raw": metadata[BENCHMARK_CODE],
                                      "source": (sources or {}).get(BENCHMARK_CODE, "公开接口")},
            "window": {"start": start.isoformat(), "end": end.isoformat()},
            "source_note": "韭圈儿 index-data；PE(TTM)/PB 日频；按相同交易日对齐",
            "indexes": result}


def check_snapshot(payload: dict, expected: tuple[str, ...] = EXPECTED_CODES) -> None:
    if not isinstance(payload, dict) or payload.get("schema") != 2 or set(payload.get("indexes", {})) != set(expected):
        raise ValueError("相对估值缓存缺少完整的八个指数或版本不匹配")
    window = payload.get("window", {})
    start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
    if end < start or payload.get("benchmark", {}).get("code") != BENCHMARK_CODE:
        raise ValueError("窗口或基准有误")
    for code in expected:
        item = payload["indexes"][code]
        if item.get("code") != code or not item.get("name") or not item.get("alias"):
            raise ValueError(f"{code} 指数代码或名称不匹配")
        rows = item["rows"]
        if not isinstance(rows, list) or not rows or len(rows) != len({r["date"] for r in rows}):
            raise ValueError(f"{code} 空样本或重复日期")
        if rows != sorted(rows, key=lambda r: r["date"]):
            raise ValueError(f"{code} 样本无序")
        for r in rows:
            if not start <= date.fromisoformat(r["date"]) <= end:
                raise ValueError(f"{code} 样本日期不在五年窗口")
            for field in ("pe", "pb"):
                v = r[field]
                if v is not None and (not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0):
                    raise ValueError(f"{code} 无效相对{field.upper()}比值")
        absolute_rows = item["absolute"]["rows"]
        if (not isinstance(absolute_rows, list) or not absolute_rows
                or len(absolute_rows) != len({r["date"] for r in absolute_rows})
                or absolute_rows != sorted(absolute_rows, key=lambda r: r["date"])):
            raise ValueError(f"{code} 自身估值样本为空、重复或无序")
        for r in absolute_rows:
            if not start <= date.fromisoformat(r["date"]) <= end:
                raise ValueError(f"{code} 自身估值日期不在五年窗口")
            for field in ("pe", "pb"):
                v = r[field]
                if v is not None and (not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0):
                    raise ValueError(f"{code} 自身{field.upper()}包含无效值")
        source_by_date = {r["date"]: r for r in absolute_rows}
        for r in rows:
            own_row = source_by_date.get(r["date"])
            if own_row is None:
                raise ValueError(f"{code} 相对比值日期不属于自身原始样本")
            for field in ("pe", "pb"):
                if r[field] is not None and own_row[field] is None:
                    raise ValueError(f"{code} 相对{field.upper()}比值引用了缺失的自身估值")
        for field in ("pe", "pb"):
            stat = item["stats"][field]
            recalc = _summary(rows, field)
            for key in ("first", "date", "count"):
                if recalc[key] != stat[key]:
                    raise ValueError(f"{code} 相对{field.upper()}的 {key} 不一致")
            for key in ("latest", "percentile", "p20", "p50", "p80"):
                if not math.isclose(recalc[key], stat[key], abs_tol=1e-8, rel_tol=1e-8):
                    raise ValueError(f"{code} 相对{field.upper()}的 {key} 不一致")
            a, b = stat["target_value"], stat["benchmark_value"]
            if not all(math.isfinite(v) and v > 0 for v in (a, b)) or not math.isclose(a / b, recalc["latest"], abs_tol=1e-7):
                raise ValueError(f"{code} {field.upper()}比值与源值不一致")
            if stat["lag_days"] != (end - date.fromisoformat(stat["date"])).days or stat["lag_days"] > MAX_STALE_DAYS:
                raise ValueError(f"{code} 相对{field.upper()}数据过期或滞后天数不一致")
            own = item["absolute"]["stats"][field]
            own_recalc = _summary(absolute_rows, field, label="自身")
            for key in ("first", "date", "count"):
                if own_recalc[key] != own[key]:
                    raise ValueError(f"{code} 自身{field.upper()}的 {key} 不一致")
            for key in ("latest", "percentile", "p20", "p50", "p80"):
                if not math.isclose(own_recalc[key], own[key], abs_tol=1e-8, rel_tol=1e-8):
                    raise ValueError(f"{code} 自身{field.upper()}的 {key} 不一致")
            if own["lag_days"] != (end - date.fromisoformat(own["date"])).days or own["lag_days"] > MAX_STALE_DAYS:
                raise ValueError(f"{code} 自身{field.upper()}数据过期或滞后天数不一致")
            source_value = source_by_date[stat["date"]][field]
            if source_value is None or not math.isclose(source_value, stat["target_value"], abs_tol=1e-8, rel_tol=1e-8):
                raise ValueError(f"{code} 相对{field.upper()}的自身源值与原始序列不一致")
