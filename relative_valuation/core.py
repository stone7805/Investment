#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""相对估值的清洗、同日对齐、分位计算与发布前校验（无网络）。"""
from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

BJ_TZ = ZoneInfo("Asia/Shanghai")


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def bj_today() -> date:
    return _bj_now().date()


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
    if (d["date"].dt.date > bj_today()).any():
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


def normalize_treasury(frame: pd.DataFrame, start: date, end: date) -> tuple[pd.DataFrame, dict]:
    """严格校验国债收益率日频记录；源字段单位为百分比，不是小数。"""
    if not isinstance(frame, pd.DataFrame) or frame.empty or not {"date", "cn_10y"}.issubset(frame.columns):
        raise ValueError("10年期国债收益率无日期或数值")
    d = frame[["date", "cn_10y"]].copy()
    d["date"] = pd.to_datetime(d["date"], errors="raise")
    if d["date"].isna().any() or d["date"].duplicated().any() or (d["date"] != d["date"].dt.normalize()).any():
        raise ValueError("10年期国债收益率日期缺失、重复或含时间")
    if (d["date"].dt.date > bj_today()).any():
        raise ValueError("10年期国债收益率含未来日期")
    # 原接口在休市日也返回日期，收益率字段为 null；先校验全部原始记录，再显式排除这些空值。
    d["cn_10y"] = pd.to_numeric(d["cn_10y"], errors="raise")
    valid = d["cn_10y"].dropna()
    if not valid.map(math.isfinite).all() or not valid.between(0, 100, inclusive="neither").all():
        raise ValueError("10年期国债收益率非有限或不在 0%—100% 之间")
    d = d.loc[d["date"].dt.date.between(start, end)].sort_values("date")
    source_count, missing_count = len(d), int(d["cn_10y"].isna().sum())
    d = d.dropna(subset=["cn_10y"])
    if d.empty:
        raise ValueError("五年窗口内无有效10年期国债收益率")
    d = d.set_index("date")
    d.index.name = "date"
    meta = {"count": int(len(d)), "source_rows": source_count, "missing_yield": missing_count,
            "first": d.index[0].date().isoformat(), "last": d.index[-1].date().isoformat()}
    if (end - d.index[-1].date()).days > MAX_STALE_DAYS:
        raise ValueError("10年期国债收益率最新数据超过14天")
    return d, meta


def _erp_rows(absolute_rows: list[dict], yield_by_date: dict[str, float]) -> list[dict]:
    """ERP（百分点）= 100/PE(TTM) - 当日10年期国债收益率（%）；不填补不同日数据。"""
    out = []
    for row in absolute_rows:
        pe, y = row["pe"], yield_by_date.get(row["date"])
        value = None if pe is None or y is None else 100.0 / pe - y
        if value is not None and not math.isfinite(value):
            raise ValueError(f"ERP 含非有限值：{row['date']}")
        out.append({"date": row["date"], "erp": value})
    return out


def with_erp(base: dict, treasury_frame: pd.DataFrame, *, source: str) -> dict:
    """对已校验的 schema 2 快照增补 ERP；可复用可信缓存而不重复抓取九只指数。"""
    if not isinstance(base, dict) or base.get("schema") != 2 or not isinstance(source, str) or not source.strip():
        raise ValueError("ERP 需要完整旧快照与明确国债数据来源")
    check_snapshot(base, allow_legacy=True)
    start, end = (date.fromisoformat(base["window"][key]) for key in ("start", "end"))
    y, meta = normalize_treasury(treasury_frame, start, end)
    yield_rows = [{"date": stamp.date().isoformat(), "cn_10y": float(rate)}
                  for stamp, rate in y["cn_10y"].items()]
    by_date = {row["date"]: row["cn_10y"] for row in yield_rows}
    result = json.loads(json.dumps(base, ensure_ascii=False, allow_nan=False))
    result["schema"] = 3
    # 内嵌快照只保留有效收益率；同时记录原始空值数量，便于核对接口日历缺口。
    result["treasury"] = {"source": source, "unit": "%", "rows": yield_rows,
                          **{**meta, "source_rows": len(yield_rows), "missing_yield": 0},
                          "fetch_audit": {"raw_rows": meta["source_rows"], "null_yield_rows": meta["missing_yield"]}}
    for code in EXPECTED_CODES:
        own = result["indexes"][code]["absolute"]["rows"]
        erp_rows = _erp_rows(own, by_date)
        stat = _summary(erp_rows, "erp", label="ERP")
        stat["lag_days"] = (end - date.fromisoformat(stat["date"])).days
        if stat["lag_days"] > MAX_STALE_DAYS:
            raise ValueError(f"{code} ERP最后有效日过期")
        source_row = next(row for row in reversed(own) if row["date"] == stat["date"])
        stat["pe"] = source_row["pe"]
        stat["cn_10y"] = by_date[stat["date"]]
        result["indexes"][code]["erp"] = stat
    check_snapshot(result)
    return result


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


def check_snapshot(payload: dict, expected: tuple[str, ...] = EXPECTED_CODES,
                   *, allow_legacy: bool = False) -> None:
    version = payload.get("schema") if isinstance(payload, dict) else None
    if version not in ((2, 3) if allow_legacy else (3,)) or set(payload.get("indexes", {})) != set(expected):
        raise ValueError("相对估值缓存缺少完整的八个指数或版本不匹配")
    window = payload.get("window", {})
    start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
    if end < start or payload.get("benchmark", {}).get("code") != BENCHMARK_CODE:
        raise ValueError("窗口或基准有误")
    yield_by_date: dict[str, float] = {}
    if version == 3:
        t = payload.get("treasury", {})
        yrows = t.get("rows") if isinstance(t, dict) else None
        if not isinstance(yrows, list) or not yrows or t.get("unit") != "%" or not t.get("source"):
            raise ValueError("缺少10年期国债收益率来源或日频数据")
        if yrows != sorted(yrows, key=lambda r: r["date"]):
            raise ValueError("10年期国债收益率日期无序")
        yframe = pd.DataFrame(yrows)
        norm, meta = normalize_treasury(yframe, start, end)
        if (len(norm) != len(yrows) or any(t.get(k) != meta[k] for k in ("count", "source_rows", "missing_yield", "first", "last"))):
            raise ValueError("10年期国债收益率元数据或窗口不一致")
        audit = t.get("fetch_audit", {})
        if (not isinstance(audit, dict) or not isinstance(audit.get("raw_rows"), int)
                or not isinstance(audit.get("null_yield_rows"), int)
                or audit["raw_rows"] != len(yrows) + audit["null_yield_rows"]
                or audit["null_yield_rows"] < 0):
            raise ValueError("10年期国债收益率原始空值审计不一致")
        for row in yrows:
            value = row["cn_10y"]
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
                raise ValueError("10年期国债收益率数值不合法")
            yield_by_date[row["date"]] = float(value)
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
        if version == 3:
            erp_rows = _erp_rows(absolute_rows, yield_by_date)
            erp = payload["indexes"][code].get("erp")
            if not isinstance(erp, dict):
                raise ValueError(f"{code} 缺少 ERP 分位")
            recalc_erp = _summary(erp_rows, "erp", label="ERP")
            for key in ("first", "date", "count"):
                if recalc_erp[key] != erp.get(key):
                    raise ValueError(f"{code} ERP {key} 与原始序列不一致")
            for key in ("latest", "percentile", "p20", "p50", "p80"):
                if not isinstance(erp.get(key), (int, float)) or not math.isclose(recalc_erp[key], erp[key], abs_tol=1e-8, rel_tol=1e-8):
                    raise ValueError(f"{code} ERP {key} 与原始序列不一致")
            valid_date = erp["date"]
            source_pe = next(row["pe"] for row in reversed(absolute_rows) if row["date"] == valid_date)
            source_yield = yield_by_date[valid_date]
            if (source_pe is None or not math.isclose(erp["pe"], source_pe, abs_tol=1e-8)
                    or not math.isclose(erp["cn_10y"], source_yield, abs_tol=1e-8)
                    or erp.get("lag_days") != (end - date.fromisoformat(valid_date)).days
                    or erp["lag_days"] > MAX_STALE_DAYS):
                raise ValueError(f"{code} ERP 来源字段或数据日期不一致")
